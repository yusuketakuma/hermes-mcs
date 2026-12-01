"""Slack native client への1回の書き込みと、その失敗分類を担う wire 層。

送信用 client の複製（SDK の再試行を外す）、429 の Retry-After を待つ1回だけの
再送、Slack 応答の失敗を not_sent / unknown へ分ける処理をまとめる。
"""
from __future__ import annotations

import asyncio
import contextvars
import copy
import re
from collections.abc import Mapping

from adapters.common import ratelimit
from adapters.common.worker import SendNotAdmitted, err_code

_TS = re.compile(r"^[0-9]+\.[0-9]{6}$")
_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _payload(response):
    if isinstance(response, Mapping):
        return response
    data = getattr(response, "data", None)
    return data if isinstance(data, Mapping) else {}


def single_attempt(client):
    # Snapshot the native SDK client without a new token or HTTP session.
    # Its default connection retry can duplicate a post whose response was
    # lost; changing retry_handlers on the shared client races Hermes sends.
    handlers = getattr(client, "retry_handlers", None)
    if not isinstance(handlers, list | tuple):
        return None
    sender = copy.copy(client)
    sender.retry_handlers = []
    # The SDK upload helper makes several requests. Check current sealed
    # authority before each request, including the binary upload step.
    for edge in ("api_call", "_upload_file"):
        native = getattr(sender, edge, None)
        if native is None:
            continue
        async def checked(*args, _native=native, **kwargs):
            allowed = RETRY_ALLOWED.get()
            if allowed is not None and not await allowed():
                raise SendNotAdmitted()     # refused before this request
            try:
                result = await _native(*args, **kwargs)
            except SendNotAdmitted:
                raise                       # an inner gate refused before HTTP
            except BaseException:
                sender._mcs_wired = True
                raise
            sender._mcs_wired = True        # a composite upload may have begun
            return result
        setattr(sender, edge, checked)
    return sender


RATE_WAIT_MAX_S = 60.0   # cap on one Retry-After wait (LINE WORKS uses 60 s too)


def _rate_wait(exc) -> float | None:
    """Seconds to wait before the single retry a Slack 429 earns, else
    None. A rate-limit rejection proves nothing was written, so one
    resend cannot duplicate; any other failure is never retried here."""
    response = getattr(exc, "response", None)
    if _payload(response).get("error") == "invalid_blocks":
        return None
    if getattr(response, "status_code", None) != 429 \
            and _payload(response).get("error") != "ratelimited":
        return None
    headers = getattr(response, "headers", None)
    raw = (headers.get("Retry-After", headers.get("retry-after"))
           if isinstance(headers, Mapping) else None)
    return ratelimit.wait_seconds(raw, missing=1.0, cap=RATE_WAIT_MAX_S, nonpositive=0.0)


# The caller's current send authority (an async () -> bool), set around
# each card/part send: the wait can outlive a kill switch, route epoch
# change or restore hold that the pre-send check passed.
RETRY_ALLOWED = contextvars.ContextVar("slack_retry_allowed", default=None)


async def call_native(fn, *, retry_allowed=None, retry=True, **kwargs):
    """One Slack write; a 429 waits out Retry-After and resends once,
    only if RETRY_ALLOWED still allows it — otherwise the 429 stands as
    the not_sent outcome. A second failure propagates for _failed() to
    classify as before."""
    try:
        return await fn(**kwargs)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        wait = _rate_wait(exc)
        if wait is None or not retry:
            raise
        rejected = exc
    await asyncio.sleep(wait)
    allowed = retry_allowed if retry_allowed is not None else RETRY_ALLOWED.get()
    if allowed is not None and not await allowed():
        raise rejected
    return await fn(**kwargs)


# first chunk of one MCS post in a thread card (notify_parts._body_groups):
# its summary/stamps header when the post is header/body-split, else
# its first source-text chunk
# chat.update rejections that prove the prior reply cannot be edited
_REPOST_ON_UPDATE = frozenset({"message_not_found", "cant_update_message",
                               "edit_window_closed"})
# Slack: "it's possible some aspect of the operation succeeded"
_MAY_HAVE_APPLIED = frozenset({"internal_error", "fatal_error"})


def _failed(exc, op, message_id):
    if isinstance(exc, SendNotAdmitted):
        # The current authority refused before the request: provably unsent.
        return {"result": "not_sent", "error_code": err_code(exc)}
    response = getattr(exc, "response", None)
    data = _payload(response)
    status = getattr(response, "status_code", None)
    code = data.get("error")
    code = code if isinstance(code, str) and _CODE.fullmatch(code) \
        else type(exc).__name__.lower()
    if data.get("error") == "message_not_found" and op == "revoke":
        return {"result": "delivered", "message_id": message_id}
    if code in _MAY_HAVE_APPLIED:   # normalised: a non-str error must not raise
        return {"result": "unknown", "error_code": code}
    if (isinstance(status, int) and 400 <= status < 500) \
            or (data.get("ok") is False
                and isinstance(status, int) and status < 500):
        return {"result": "not_sent", "error_code": code}
    return {"result": "unknown", "error_code": code}

"""Deliver LINE WORKS cards and sealed parts through the shared grant journal."""
from __future__ import annotations

import asyncio
import fcntl
import functools
import hashlib
import json
import math
import os
import re
import time
from contextlib import contextmanager

from adapters.common import paths, routes
from adapters.common.spec import token_map
from adapters.common.worker import WorkspaceDeliveryWorker as BaseWorker

from . import cards
from .client import ClientError


def _card_prior(spec):
    """The delivered card's remote id when the runner proved it reusable; validated
    specs carry at most one card, always first."""
    return next((p.get("prior_remote_id") for p in spec["parts"].get("manifest", [])
                 if p["kind"] == "card"), None)


def _part_remote_id(spec, part) -> str:
    """Deterministic id for a part LINE WORKS posts without returning one."""
    return "lw:" + hashlib.sha256((spec["delivery_id"] + part["part_id"]).encode()).hexdigest()[:32]


def notify_dirs(root):
    dirs = paths.notify_dirs(root)
    dirs.update(render=os.path.join(root, "lineworks_render"),
                state=os.path.join(root, "lineworks_state"))
    return dirs


@contextmanager
def api_lock(root):
    """Serialize all adapter and text-CLI writes to the configured resource."""
    state = notify_dirs(root)["state"]
    os.makedirs(state, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(state, "api.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ClientError("sender_busy") from None
        cooldown = os.path.join(state, "rate-limit.json")
        try:
            with open(cooldown) as stream:
                until = json.load(stream)["until"]
            if not isinstance(until, int | float) or isinstance(until, bool) or not math.isfinite(until):
                raise ValueError
            now = time.time()
            if until > now:
                if until > now + 60:
                    # A backward clock step or an old forward jump must never clear an
                    # active cooldown: clamp to the official 60 s cap and still refuse.
                    until = now + 60
                    paths.atomic_write(cooldown, json.dumps({"until": until}).encode(), mode=0o600)
                exc = ClientError("rate_limited", 429)
                exc.until = until  # local preflight: nothing went on the wire
                raise exc
            os.unlink(cooldown)
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
            raise ClientError("rate_state_invalid") from None
        try:
            yield
        except ClientError as exc:
            if exc.status == 429:
                # Cross-process CLI/worker cooldown; the official maximum reset is 60 s.
                exc.until = time.time() + 60
                paths.atomic_write(cooldown, json.dumps({"until": exc.until}).encode(), mode=0o600)
            raise
    finally:
        os.close(fd)


SENDER_BUSY_TRIES, SENDER_BUSY_WAIT = 10, 0.5
COOLDOWN_TRIES = 5  # each wait is at most the 60 s official reset
# A part outwaits text-CLI holds (notify_flush caps one CLI call at <=180 s via
# send_budget; back-to-back or direct multi-file CLI runs can hold longer) while
# bounding how long a wedged lock holder can stall delivery without an outcome.
PART_BUSY_LIMIT = 1800


async def _wait(seconds, retry_allowed):
    """Sleep in 1 s slices, rechecking authority so a stop ends the wait promptly."""
    while True:
        step = min(seconds, 1.0)
        await asyncio.sleep(step)
        seconds -= step
        if retry_allowed is not None and not await retry_allowed():
            return False
        if seconds <= 0:
            return True


async def locked(fn, *args, wait_cooldown=False, retry_allowed=None,
                 busy_tries=SENDER_BUSY_TRIES, cooldown_tries=COOLDOWN_TRIES):
    """Run a lock-taking Sender call, waiting out an api.lock hold.

    sender_busy is a local preflight (nothing sent), so retrying cannot duplicate;
    a journaled part result is terminal, so failing at once would drop the part.
    With wait_cooldown (parts), a 429 — the shared cooldown preflight or a wire
    rejection, both proving nothing committed — is waited out and retried too.
    busy_tries=None (parts) waits sender_busy out up to PART_BUSY_LIMIT seconds
    instead of a number of tries.
    A worker borrows its current authority for each retry; losing it (stop,
    route, withdrawn spec) preserves the original rejection, never turns a
    known not_sent into unknown."""
    busy = cooled = 0
    busy_since = None
    while True:
        try:
            return await asyncio.to_thread(fn, *args)
        except ClientError as exc:
            until = getattr(exc, "until", None)
            if wait_cooldown and until is not None and cooled < cooldown_tries - 1:
                cooled += 1
                if not await _wait(min(max(until - time.time(), 0), 60) + 0.05, retry_allowed):
                    raise
                continue
            busy += 1
            if exc.error_code != "sender_busy":
                raise
            if busy_tries is None:
                busy_since = time.monotonic() if busy_since is None else busy_since
                if time.monotonic() - busy_since >= PART_BUSY_LIMIT:
                    raise
            elif busy == busy_tries:
                raise
            if not await _wait(SENDER_BUSY_WAIT, retry_allowed):
                raise


def failure(exc):
    if isinstance(exc, ClientError):
        # A rejection or local preflight failure proves no message committed.
        local = {"sender_busy", "validation_invalid", "credentials_invalid",
                 "private_key_permissions", "signature_failed", "upload_url_invalid",
                 "rate_state_invalid", "scope_mismatch"}
        rejected = isinstance(exc.status, int) and 400 <= exc.status < 500
        # pre_send: the token or upload stage failed before any room post was made.
        pre_send = getattr(exc, "pre_send", False) is True
        code = exc.error_code
        # A token endpoint 5xx is an outage, not a verdict: keep it transient.
        if pre_send and getattr(exc, "stage", "token") == "token" \
                and isinstance(exc.status, int) and exc.status >= 500:
            code = "lineworks_token_unavailable"
        return {"result": "not_sent" if rejected or pre_send or exc.error_code in local
                else "unknown",
                "error_code": code}
    return {"result": "unknown", "error_code": type(exc).__name__.lower()}


POST_PART = re.compile(r"([ms]:[^#]+)#([1-9][0-9]*)")


def chunk_text(spec, name, chunk):
    """A body chunk as posted: thread posts carry their own ↳ line, so only
    multi-chunk posts get （k/n）; card overflow is marked as continuation."""
    if ":header#" in name and spec.get("op") == "update":
        group = name.split(":header#", 1)[0]
        bodies = [p for p in spec["parts"].get("manifest", [])
                  if str(p.get("name") or "").startswith(group + "#")]
        suffix = "\n（本文は変更なし）" if bodies and all(p.get("prior_remote_id") for p in bodies) else ""
        return "↳ 更新 " + chunk.removeprefix("↳ ") + suffix
    if name.startswith("display#"):
        return "↳ 続き\n" + chunk
    post = POST_PART.fullmatch(name)
    if not post:
        return chunk
    n = sum(1 for p in spec["parts"].get("manifest") or []
            if str(p.get("name") or "").startswith(post[1] + "#"))
    k = int(post[2])
    if n <= 1:
        return chunk
    if k > 1:
        return f"↳ 続き（{k}/{n}）\n" + chunk
    first, sep, rest = chunk.partition("\n")
    return f"{first}（{k}/{n}）{sep}{rest}"


# the configured route identity every card, token and followup must match
SCOPE_KEYS = ("transport", "profile", "application_id", "team_id", "channel_id")


class Sender:
    def __init__(self, client, settings, root):
        self.client, self.settings, self.root = client, settings, root

    def send(self, content, *, user_id=None, channel_id=None, verify_scope=None, route_epoch=None):
        if user_id is not None and (not isinstance(user_id, str) or not user_id.strip()):
            raise ClientError("validation_invalid")
        if channel_id is not None and channel_id not in routes.channel_ids(self.settings, "lineworks"):
            raise ClientError("scope_mismatch")
        with api_lock(self.root):
            scope_channel = channel_id if user_id is None else None
            if not self.route_current({"delivery": {"route_epoch": route_epoch or self.settings["route_epoch"]}},
                                      channel_id=scope_channel):
                raise ClientError("scope_mismatch")
            if verify_scope is not None:
                try:
                    verified = verify_scope() is True
                except Exception:
                    verified = False
                if not verified:
                    raise ClientError("scope_mismatch")
            result = self.client.send_message(
                content, user_id=user_id,
                channel_id=None if user_id else channel_id or self.settings["channel_id"])
            if result != {"status": 201}:
                raise ClientError("response_invalid")

    def route_current(self, spec, *, channel_id=None):
        flags = paths.read_flags(self.root)
        scope = dict(self.settings)
        delivery = spec.get("delivery") if isinstance(spec, dict) else None
        if isinstance(delivery, dict) and delivery.get("channel_id"):
            scope.update({key: delivery.get(key) for key in SCOPE_KEYS})
        elif channel_id:
            scope["channel_id"] = channel_id
        return paths.route_open(flags, "lineworks",
                                spec["delivery"]["route_epoch"], scope=scope)

    async def perform(self, spec, *, retry_allowed=None):
        if not routes.owns(self.settings, "lineworks", spec["delivery"]) \
                or not self.route_current(spec):
            return {"result": "not_sent", "error_code": "scope_mismatch"}
        reused = _card_prior(spec)
        if reused:
            return {"result": "delivered", "message_id": reused}
        try:
            content = ({"type": "text",
                        "text": "\n".join(filter(None, ("⛔ 取り下げ済み", cards.heading(spec))))}
                       if spec["op"] == "revoke" else cards.render(spec))
            await locked(functools.partial(self.send, content, channel_id=spec["delivery"].get("channel_id"),
                                               route_epoch=spec["delivery"]["route_epoch"]),
                             retry_allowed=retry_allowed)
        except ValueError:
            return {"result": "not_sent", "error_code": "bad_render"}
        except Exception as exc:
            return failure(exc)
        return {"result": "delivered", "message_id": cards.logical_message_id(spec)}

    def attachment(self, blob, name, *, channel_id=None, route_epoch=None):
        if channel_id is not None and channel_id not in routes.channel_ids(self.settings, "lineworks"):
            raise ClientError("scope_mismatch")
        with api_lock(self.root):
            route = {"delivery": {"route_epoch": route_epoch or self.settings["route_epoch"]}}
            if not self.route_current(route, channel_id=channel_id):
                raise ClientError("scope_mismatch")
            # Same rule as notify_flush: client.valid_filename rejects / \\ " and controls.
            fid = self.client.upload_file(
                blob, re.sub(r'[\x00-\x1f\x7f"\\/]', "_", os.path.basename(name or "")) or "file")
            if not self.route_current(route, channel_id=channel_id):
                raise ClientError("scope_mismatch")
            result = self.client.send_message(
                {"type": "file", "fileId": fid}, channel_id=channel_id or self.settings["channel_id"])
            if result != {"status": 201}:
                raise ClientError("response_invalid")
            return fid


class DeliveryWorker(BaseWorker):
    transport = "lineworks"
    _notify_dirs = staticmethod(notify_dirs)

    def __init__(self, *, sender, settings, root, reg, worker_id, log):
        super().__init__(bot=sender, settings=settings, root=root, reg=reg,
                         worker_id=worker_id, log=log)
        self._sender = sender

    def _validate_spec(self, spec):
        cards.validate(spec)

    async def _perform(self, claim):
        spec = claim["spec"]
        if not self._ours(spec["delivery"]) or not self._sender.route_current(spec):
            return {"result": "not_sent", "error_code": "scope_mismatch"}
        # A replaced/revoked post and its already-open DM previews share the old pin.
        # Retire before HTTP even if the replacement later has an unknown outcome.
        if spec["op"] == "revoke":
            self._reg.retire_card_tokens(spec["card_key"])
        outcome = await self._sender.perform(spec, retry_allowed=self._retry_gate(spec))
        if outcome["result"] == "delivered" and claim["spec"]["op"] != "revoke":
            if _card_prior(spec):
                return outcome  # keep the original token lifetime and confirmation state
            self._reg.retire_card_tokens(spec["card_key"])
            tokens = {token: {**context, **{key: spec["delivery"].get(key) for key in SCOPE_KEYS},
                              "route_epoch": spec["delivery"]["route_epoch"],
                              "message_id": outcome["message_id"]}
                      for token, context in token_map(spec).items()}
            if any(c["action"] == "more" for c in tokens.values()):
                # 「操作を選ぶ…」 offers the card operations in the presser's 1:1 talk.
                menu = [{"token": b["token"], "label": b["label"]} for b in cards.secondary(spec)]
                for token, context in tokens.items():
                    if context["action"] == "more":
                        context.update(menu=menu, heading=cards.heading(spec))
                    elif any(item["token"] == token for item in menu):
                        context["via_more"] = True
            self._reg.put_tokens(tokens, durable=True)  # durable before the receipt
        return outcome

    async def _perform_part(self, claim, part, ctx):
        spec = claim["spec"]
        if not self._sender.route_current(spec):
            return {"result": "not_sent", "error_code": "scope_mismatch"}
        if part["kind"] == "thread":
            # Logical grouping only: LINE WORKS offers no Bot thread API.
            return {"result": "delivered", "remote_id": ctx["card_message_id"]}
        try:
            if part["kind"] == "body_part":
                if part.get("prior_remote_id"):
                    # The runner proved this post byte-identical to the delivered one.
                    return {"result": "delivered", "remote_id": part["prior_remote_id"]}
                index = int(part["part_id"].rsplit(":", 1)[1]) - 1
                chunks = spec["parts"].get("thread_body_parts") or []
                if not 0 <= index < len(chunks):
                    return {"result": "not_sent", "error_code": "body_part_missing"}
                text = chunk_text(spec, part.get("name") or "", chunks[index])
                await locked(functools.partial(self._sender.send, {"type": "text", "text": text},
                                                         channel_id=spec["delivery"].get("channel_id"),
                                                         route_epoch=spec["delivery"]["route_epoch"]),
                             wait_cooldown=True, busy_tries=None,
                             retry_allowed=self._retry_gate(spec))
                rid = _part_remote_id(spec, part)
            elif part["kind"] == "attachment_part":
                if part.get("unavailable"):
                    if not part.get("caption"):
                        return {"result": "not_sent", "error_code": "attachment_unavailable"}
                    if part.get("prior_remote_id"):
                        # Its 取得失敗 line is already in the room — never repeat it.
                        return {"result": "delivered", "remote_id": part["prior_remote_id"]}
                    await locked(functools.partial(self._sender.send, {"type": "text", "text": part["caption"]},
                                                             channel_id=spec["delivery"].get("channel_id"),
                                                             route_epoch=spec["delivery"]["route_epoch"]),
                                 wait_cooldown=True, busy_tries=None,
                                 retry_allowed=self._retry_gate(spec))
                    return {"result": "delivered", "remote_id": _part_remote_id(spec, part)}
                if part.get("prior_remote_id"):
                    return {"result": "delivered", "remote_id": part["prior_remote_id"]}
                blob = await asyncio.to_thread(paths.read_verified_attachment,
                                               part.get("path"), part, self._root)
                if blob is None:
                    return {"result": "not_sent", "error_code": "attachment_mismatch"}
                rid = await locked(functools.partial(self._sender.attachment, blob, part.get("name") or "file",
                                                                      channel_id=spec["delivery"].get("channel_id"),
                                                                      route_epoch=spec["delivery"]["route_epoch"]),
                                   wait_cooldown=True, busy_tries=None,
                                   retry_allowed=self._retry_gate(spec))
            else:
                return {"result": "not_sent", "error_code": "unsupported_part"}
        except Exception as exc:
            return failure(exc)
        return {"result": "delivered", "remote_id": rid}

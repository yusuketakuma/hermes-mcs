"""MCS (MedicalCare Station) adapter — API-first, CDP token bootstrap.

Verified contract (live session, 2026-09):
  auth    : Authorization: Bearer <36char> from localStorage['ngStorage-lastSessionToken']
            (ngStorage JSON-encodes values -> must JSON.parse)
  unread  : GET /api/v2t/projects?include_meta=1&per_page=N&page=P&include_paginate_totals=0
            -> {paginate:{timestamp,...}, projects:[{id,type,karte,is_unread,last_message}]}
            (the dedicated /projects/unread route went 403 server-side while
            every sibling stayed 200 — the web app enumerates unread this way)
  messages: GET /api/v2t/projects/{id}/messages?unread=1&timestamp={ts}&keep_read_status=1
            &include_meta=1&exclude_terminated_ex_application=1&include_paginate_totals=1
  threads : GET /api/v2t/projects/{pid}/messages/{mid}/messages  (full reply bodies)
  latest  : GET /api/v2t/projects/{id}/messages/latest -> {is_self_only,message{id}}
  files   : GET {files[].url} with Bearer; /files/* 302s to a signed URL on
            files.medical-care.net, followed WITHOUT Authorization
  mark    : GET /api/v2t/projects/{id}/messages?unread=1&timestamp={ts}
            without keep_read_status, followed by project-detail confirmation.
            The adapter requires the collection snapshot timestamp.
  session : ~30min sliding expiry observed via file_access_token cookie rolling;
            whether Bearer itself slides the same way is UNPROVEN (see C03).

Safety rules enforced here (post-review):
  - no redirects on API calls (Bearer must never leak off-origin)
  - no proxy auto-detection, scheme+host pinned to www.medical-care.net
  - errors carry structured info only — response bodies never enter exceptions/logs
  - fetch completeness is explicit (complete / incomplete / schema_error)
  - message ids must be positive ints before they reach the ledger
  - downloads are allowlist-checked, size-capped, streamed, atomic-renamed
"""
from __future__ import annotations

import base64
from mcs_util import HOME as HOME
from mcs_util import env_value as env_value
import hashlib as hashlib
from mcs_util import load_config as load_config
import re as re
import json
import os
import tempfile
import time
import urllib.parse
from contextlib import suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass

from mcs_util import RETRY_LATER_4XX
from safe_io import atomic_write, fsync_dir
from mcs_worker import WorkerError, bounded_call
from mcs_authentication import (
    MCSAuthenticationMixin,
    KeychainLocked as KeychainLocked,
    HUNG_PROBE_S as HUNG_PROBE_S,
    LOGIN_BACKOFF_BASE_S as LOGIN_BACKOFF_BASE_S,
    LOGIN_BACKOFF_MAX_S as LOGIN_BACKOFF_MAX_S,
    _MCS_HOST as _MCS_HOST,
    _is_mcs_page as _is_mcs_page,
    _login_accounts as _login_accounts,
    _other_login_accounts as _other_login_accounts,
)

from mcs_download import disk_error_kind, validate_download_url

from mcs_contract import (API, BASE, BootstrapError, MCSError as MCSError, SessionExpired as SessionExpired, SchemaError as SchemaError, Attachment as Attachment, Message as Message,
                          UnreadPatient as UnreadPatient, UnreadSnapshot as UnreadSnapshot, MessageBatch as MessageBatch, ReplyBatch as ReplyBatch, project_url as project_url, valid_id)
from mcs_payload import normalize_threads
from mcs_read_api import MCSReadMixin, _thread_has_next
from stamp_contract import REACTION_LABELS

# cheap authenticated read used to tell an expired session from a
# route-level 403 (see _request)
SESSION_PROBE_PATH = "/users/self/count"
LS_TOKEN_KEY = "ngStorage-lastSessionToken"
# H5: a login form submitted with the stored credential that never
# validated is not retried with the SAME credential until this backoff
# (1h, 2h, 4h ... capped at 24h) passes — a changed password must not be
# re-sent ~430 times a day towards an account lock. A changed credential
# (its Keychain item or .env changed since) is tried at once. Form-free
# session recovery is never gated. No function of the password is stored.
LOGIN_STATE_NAME = "login_state.json"


RATE_LIMIT_STOP = 2      # 429 responses per run before API reads stop
RETRY_AFTER_MAX_S = 60   # longest honored Retry-After wait


def _retry_after(headers, default: float) -> float:
    """Bounded Retry-After delay in seconds; ``default`` when absent or not delta-seconds."""
    value = next((v for k, v in (headers or {}).items()
                  if str(k).lower() == "retry-after"), None)
    try:
        return min(RETRY_AFTER_MAX_S, max(0.0, float(str(value).strip())))
    except ValueError:
        return default


class MCSAdapter(MCSReadMixin, MCSAuthenticationMixin):
    def __init__(self, cdp_url: str = "http://127.0.0.1:9333",
                 token_cache: str | None = None, timeout: int = 20, *,
                 worker=None):
        self.cdp_url = cdp_url
        self.timeout = timeout
        self._token: str | None = None
        self._token_cache = token_cache
        self._deadline: float | None = None
        # one adapter per run: after RATE_LIMIT_STOP 429s every later API
        # request of this run is refused locally, so the next tick retries
        self._rate_limited = 0
        self._worker = bounded_call if worker is None else worker
        # per-attempt browser repair facts, journaled by run_check
        self.healed_tabs, self.chrome_restarted = 0, False
        self.chrome_error = ""
        self.chrome_singleton_lock = False
        self.keychain_locked = False
        # submitted-but-rejected login outcomes persist across runs next to
        # the token cache (outside the sandbox-mounted data/)
        self._login_state = (os.path.join(os.path.dirname(
            os.path.abspath(token_cache)), LOGIN_STATE_NAME)
            if token_cache else None)

    def set_deadline(self, monotonic_deadline: float | None):
        """Absolute run budget enforced by reaped I/O workers (F13)."""
        self._deadline = monotonic_deadline

    def _remaining_timeout(self, maximum: float) -> float:
        if self._deadline is None:
            return maximum
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise MCSError("deadline_exceeded", retryable=True)
        return min(maximum, remaining)

    def _io(self, operation: str, maximum: float, **payload) -> dict:
        timeout = self._remaining_timeout(maximum)
        try:
            return self._worker(dict(payload, operation=operation),
                                timeout=timeout, deadline=self._deadline)
        except TimeoutError:
            kind = "deadline_exceeded" if (self._deadline is not None
                       and time.monotonic() >= self._deadline) else "network_error"
            raise MCSError(kind, retryable=True) from None
        except WorkerError as error:
            raise MCSError(error.kind, status=error.status,
                           retryable=error.retryable) from None

    # ---------- session ----------

    def load_cached_session(self) -> bool:
        """Explicitly load only the configured token cache; never log in or contact CDP."""
        self._token = self._read_cache()
        return bool(self._token)

    def bootstrap_token(self) -> str:
        self._remaining_timeout(5)
        cached = self._read_cache()
        try:
            tok = self._token_via_cdp()
            self._token = tok
            self._write_cache(tok)
            return tok
        except Exception as e:
            self._remaining_timeout(5)
            if cached:
                self._token = cached
                return cached
            raise BootstrapError(f"token bootstrap failed: {type(e).__name__}") from e

    def _read_cache(self) -> str | None:
        if not self._token_cache:
            return None
        try:
            with open(self._token_cache, encoding="utf-8") as f:
                raw = json.load(f)
            tok = raw.get("token") if isinstance(raw, dict) else None
            if type(tok) is str and 8 <= len(tok) <= 128:
                return tok
        except (OSError, ValueError, RecursionError):
            pass
        return None

    def _write_cache(self, token: str):
        if not self._token_cache:
            return
        with suppress(OSError):
            d = os.path.dirname(self._token_cache)
            if d:
                os.makedirs(d, mode=0o700, exist_ok=True)
                os.chmod(d, 0o700)
            atomic_write(self._token_cache, lambda f: json.dump(
                {"token": token, "fetched_at": time.time()}, f), mode=0o600)

    def _token_via_cdp(self) -> str:
        targets = self._cdp_json("/json/list")
        page = next((t for t in targets if _is_mcs_page(t)), None)
        if not page:
            page = self._cdp_json(f"/json/new?{BASE}/unreads", method="PUT")
            self._sleep_bounded(3)

        raw = self._cdp_eval(page["webSocketDebuggerUrl"],
                            f"localStorage.getItem('{LS_TOKEN_KEY}')", 15)
        if not raw:
            raise BootstrapError("no session token in localStorage")
        try:
            tok = json.loads(raw)
        except json.JSONDecodeError:
            tok = raw.strip('"')
        if type(tok) is not str or not (8 <= len(tok) <= 128):
            raise BootstrapError("session token failed shape check")
        return tok

    def _probe_session_ok(self) -> bool:
        """check_session for the 403 classifier — a probe that itself
        fails (network, 5xx, deadline) keeps the pre-existing expiry
        classification instead of replacing the 403 with its own error."""
        try:
            return self.check_session()
        except MCSError:
            return False

    def check_session(self) -> bool:
        try:
            self._get(SESSION_PROBE_PATH, {"targets": "unread_groups"},
                      extend_session=False)
            return True
        except SessionExpired:
            return False

    # ---------- auto login ----------


    # ---------- http ----------

    def _request(self, method: str, path: str, params: dict | None = None,
                 data: bytes | None = None, headers: dict | None = None,
                 extend_session: bool = True, retries: int = 2, *,
                 _cached_session_only: bool = False) -> tuple[int, bytes, dict]:
        self._remaining_timeout(self.timeout)
        if _cached_session_only and (not isinstance(self._token, str)
                or not self._token.strip() or any(c in self._token for c in "\r\n")):
            raise MCSError("no_token")
        if not self._token:
            self.bootstrap_token()
        q = dict(params or {})
        if not extend_session:
            q["no_extend_session"] = "1"
        url = API + path + ("?" + urllib.parse.urlencode(q) if q else "")
        h = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        h.update(headers or {})
        last: Exception | None = None
        for attempt in range(retries + 1):
            # a human-approved stamp POST is never refused locally: a refusal
            # after its witness would read as an unknown, never-resent effect
            if self._rate_limited >= RATE_LIMIT_STOP and not _cached_session_only:
                raise MCSError("rate_limited", f"{method} {path}", status=429,
                               retryable=True)
            try:
                result = self._io(
                    "api", self.timeout, url=url, method=method, headers=h,
                    data=None if data is None else base64.b64encode(data).decode("ascii"))
            except MCSError as e:
                if e.kind != "network_error":
                    raise
                last = e
                if attempt < retries:
                    self._sleep_bounded(1.5 * (attempt + 1))
                continue
            status = result["status"]
            if status == 403 and not _cached_session_only and path != SESSION_PROBE_PATH \
                    and self._probe_session_ok():
                # the session is fine — a route/project-level denial
                # (retired route, revoked project) is a per-request
                # error, never a re-login trigger that aborts the run
                raise MCSError("forbidden", f"{method} {path}",
                               status=status)
            if status in (401, 403):
                raise SessionExpired(f"{method} {path}", status=status)
            if status >= 300:
                if status == 429:
                    self._rate_limited += 1
                if status in (429, 500, 502, 503, 504) and attempt < retries \
                        and self._rate_limited < RATE_LIMIT_STOP:
                    delay = 1.5 * (attempt + 1)
                    self._sleep_bounded(_retry_after(result.get("headers"), delay)
                                        if status == 429 else delay)
                    continue
                raise MCSError("http_error", f"{method} {path}", status=status,
                               retryable=status >= 500 or status in RETRY_LATER_4XX)
            return status, base64.b64decode(result["body"], validate=True), result["headers"]
        raise MCSError("network_error", f"{method} {path}", retryable=True) from last

    def write_reaction(self, message_id: int, reaction_type: str | None = None, *,
                       cancel: bool = False) -> int:
        """Attempt one authenticated own-stamp mutation; the caller owns its durable fence.

        Never log in, probe the session, or retry a possible remote effect.
        A response status is transport evidence only; callers must verify the
        exact post before reporting the requested reaction state as observed.
        """
        if (not valid_id(message_id) or type(cancel) is not bool
                or (cancel and reaction_type is not None)
                or (not cancel and (not isinstance(reaction_type, str)
                                    or reaction_type not in REACTION_LABELS))):
            raise ValueError("invalid reaction arguments")
        path = f"/messages/{message_id}/reactions"
        data, headers = None, None
        if cancel:
            path += "/delete"
        else:
            data = urllib.parse.urlencode({"reaction_type": reaction_type}).encode("utf-8")
            headers = {"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"}
        try:
            status, _body, _headers = self._request(
                "POST", path, data=data, headers=headers,
                extend_session=False, retries=0, _cached_session_only=True)
            return status
        except SessionExpired as error:
            raise SessionExpired(status=error.status) from None
        except MCSError as error:
            raise MCSError(error.kind, status=error.status, retryable=False) from None
        except Exception:
            # Neither server bodies nor worker diagnostics belong in receipts.
            raise MCSError("reaction_request_failed", retryable=False) from None

    def _sleep_bounded(self, seconds: float):
        """Retry backoff never sleeps past the propagated deadline — the
        next loop iteration then raises deadline_exceeded (F13)."""
        if self._deadline is not None:
            seconds = min(seconds,
                          max(0.0, self._deadline - time.monotonic()))
        time.sleep(seconds)

    def _get(self, path: str, params: dict | None = None,
             extend_session: bool = True) -> dict:
        status, body, _ = self._request("GET", path, params,
                                      extend_session=extend_session)
        try:
            out = json.loads(body)
        except json.JSONDecodeError as e:
            raise SessionExpired(
                f"{path} non-json (login redirect?)") from e
        except (ValueError, RecursionError):
            raise SchemaError("invalid json payload") from None
        if not isinstance(out, dict):
            raise SchemaError(f"{path} -> non-object json")
        return out

    # ---------- reads ----------

    def fetch_cross_list(self, dataset: str, *, unread_only: bool = False,
                         max_pages: int = 5, per_page: int = 20,
                         max_rows: int = 100, deadline_s: float = 25):
        """Read one bounded cached-session cross-list snapshot without login, probe or retries."""
        from cross_lists import (CrossListFetch, normalize_entry, parse_page,
                                 validate_fetch_options, validate_page_rows,
                                 validate_page_total)
        validate_fetch_options(dataset, unread_only, max_pages=max_pages,
                               per_page=per_page, max_rows=max_rows, deadline_s=deadline_s)
        result = CrossListFetch()
        if not self._token:
            result.reason = "cached_session_required"
            return result
        previous_deadline = self._deadline
        end = time.monotonic() + deadline_s
        self.set_deadline(min(end, previous_deadline) if previous_deadline is not None else end)
        entries, seen = [], set()
        total, total_pages = None, None
        try:
            for page in range(1, max_pages + 1):
                params = {"page": page, "per_page": per_page, "include_paginate_totals": 0}
                if dataset == "mentioned":
                    params["unread"] = int(unread_only)
                    if page == 1:
                        params["include_meta"] = 1
                if result.timestamp is not None:
                    params["timestamp"] = result.timestamp
                # Ordinary _request can probe/retry/sleep when classifying 403.
                # Use its existing bounded worker: no login, retry or extra probe.
                params["no_extend_session"] = 1
                response = self._io(
                    "api", self.timeout,
                    url=f"{API}/messages/{dataset}?{urllib.parse.urlencode(params)}",
                    method="GET", data=None,
                    headers={"Authorization": f"Bearer {self._token}",
                             "Accept": "application/json"})
                status = response["status"]
                if status == 401:
                    raise SessionExpired(status=status)
                if status >= 300:
                    raise MCSError("http_error", status=status)
                body = base64.b64decode(response["body"], validate=True)
                self._remaining_timeout(self.timeout)
                try:
                    raw = json.loads(body)
                except (ValueError, RecursionError):
                    raise SchemaError("cross list: json invalid") from None
                result.pages += 1
                parsed = parse_page(raw, page=page, per_page=per_page,
                                    previous_timestamp=result.timestamp, total_pages=total_pages)
                total_pages = parsed.total_pages
                if page == 1:
                    result.timestamp = parsed.timestamp
                reason, total = validate_page_rows(
                    parsed, entry_count=len(entries), max_rows=max_rows, total=total)
                if reason:
                    result.reason = reason
                    break
                rows, has_next = parsed.rows, parsed.has_next
                for row in rows:
                    self._remaining_timeout(self.timeout)
                    entry = normalize_entry(row, seen)
                    identity = (entry.message.project_id, entry.message.message_id)
                    seen.add(identity)
                    entries.append(entry)
                validate_page_total(has_next=has_next, entry_count=len(entries), total=total)
                self._remaining_timeout(self.timeout)
                if not has_next:
                    result.complete = True
                    result.entries = entries
                    break
            else:
                result.reason = "page_limit"
        except MCSError as error:
            result.reason = error.kind
            result.http_status = error.status
        finally:
            self.set_deadline(previous_deadline)
        return result


    def download(self, url: str, dest: str) -> dict:
        validate_download_url(url)
        if not self._token:
            self.bootstrap_token()
        try:
            fd, tmp = tempfile.mkstemp(prefix=".download-", suffix=".part",
                                       dir=os.path.dirname(dest) or ".")
            os.close(fd)
        except OSError as e:
            raise MCSError(disk_error_kind(e), retryable=True) from None
        try:
            result = self._io("download", 60, url=url, token=self._token,
                              partial=tmp)
            self._remaining_timeout(60)
            os.replace(tmp, dest)
            fsync_dir(os.path.dirname(dest) or ".")
            return result
        except BaseException:
            # _io has already killed and reaped any timed-out writer.
            with suppress(OSError):
                os.unlink(tmp)
            raise


    # ---------- write (guarded) ----------

    def thread_unread(self, project_id: int, parent_id: int) -> bool:
        """Whether the server still holds an unread reply in this
        thread. Reply read state is tracked per thread, not by the
        project flag or the reply rows (verified live 2026-10-06: the
        thread route carries no per-reply flag and the project detail
        stays clear while the root reports ``oldest_unread_thread_
        message``). A root missing from the answer is a SchemaError,
        never 'read'."""
        r = self._get("/messages", {
            "message_ids": parent_id,
            "include_oldest_unread_thread_message_id": 1})
        items = r.get("messages")
        if not isinstance(items, list):
            raise SchemaError("messages: list invalid")
        root = next((m for m in items if isinstance(m, dict)
                     and m.get("id") == parent_id), None)
        if root is None:
            raise SchemaError(f"messages[{project_id}]: root missing")
        oldest = root.get("oldest_unread_thread_message")
        if oldest is not None and not isinstance(oldest, dict):
            raise SchemaError("messages: oldest_unread_thread_message invalid")
        return oldest is not None

    def read_thread(self, project_id: int, parent_id: int,
                    max_pages: int = 10) -> set[int]:
        """Read thread pages to acknowledge replies and return observed reply ids."""
        # Owner authorized thread acknowledgement without a snapshot gate
        # on 2026-10-06. New replies can also be acknowledged; callers queue
        # any newly observed ids for durable acquisition.
        seen: set[int] = set()
        try:
            for page in range(1, max_pages + 1):
                r = self._get(
                    f"/projects/{project_id}/messages/{parent_id}/messages",
                    {"page": page})
                seen.update(m.message_id for m in normalize_threads(
                    r.get("messages"), project_id, parent_id))
                if not _thread_has_next(r):
                    return seen
            raise MCSError("thread_incomplete", retryable=True)
        except MCSError as error:
            # Successful pages have already changed server read state.
            # Preserve their IDs without certifying the failed walk, and
            # keep the original exception's type and diagnostic fields.
            error.observed_reply_ids = frozenset(seen)
            raise

    def mark_patient_read(self, project_id: int, snapshot_ts: int,
                          fallback_plain: bool = False) -> dict:
        """snapshot_ts is still mandatory and still sent — but the POST
        /projects/{id}/mark_as_read route was retired server-side (403
        while every GET stayed 200). Read state now clears as a SIDE
        EFFECT of reading the message list: a GET without
        keep_read_status marks the project's unread messages read
        (verified live — per_page=1 clears the whole flag). The
        timestamp-gated mark is gone server-side; sending the same
        unread=1&timestamp= filters is the closest equivalent — the
        residual window is a post landing between the collection fetch
        and this read (sub-second inside the tick).

        CONFIRMED only when the project detail positively reports no
        oldest_unread_message; anything else (missing project, the key
        still present, odd shapes) is mark_result_unknown — never
        confirmed (Oracle B02)."""
        if not valid_id(snapshot_ts):
            raise MCSError("bad_snapshot_ts")
        try:
            self._get(f"/projects/{project_id}/messages", {
                "unread": 1, "timestamp": snapshot_ts,
                "per_page": 1, "page": 1, "include_paginate_totals": 0})
        except MCSError as e:
            # F-5 fallback: the unread-filtered route can fail once a
            # project holds more unread rows than the screen cap. Only a
            # caller that verified ledger.unread_cap_cleared may clear
            # through the plain list read (same side effect, verified
            # live) — everything else keeps the strict route. The
            # snapshot timestamp still rides along so the read stays
            # gated to the collection snapshot wherever the server
            # honors it.
            if not (fallback_plain and e.kind == "http_error"):
                raise
            self._get(f"/projects/{project_id}/messages", {
                "timestamp": snapshot_ts,
                "per_page": 1, "page": 1, "include_paginate_totals": 0})
        r, proj = self._project_detail(project_id)
        if proj is not None and proj.get("oldest_unread_message") is None:
            return r
        raise MCSError("mark_result_unknown")

"""Authenticate and durably queue bounded LINE WORKS callbacks before acknowledgement."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from contextlib import suppress
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socket import SHUT_RDWR

from adapters.common import eventlog, routes
from adapters.common.paths import atomic_write, fsync_dir

from .client import verify_signature

# Fixed codes only; never callback contents, user IDs or secrets.
_log = eventlog.make_logger("mcs.lineworks")

ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}\Z")
MAX_BODY = 65536
CONNECTION_TIMEOUT_S = 5
# A content-free "unknown" receipt stays visible to `status` for this long.
# Replay dedup never needs it: accept() rejects any body issued >600 s ago.
UNKNOWN_DONE_TTL_S = 30 * 86400


def callback_result(path):
    """Read a bounded receipt; damaged or unreadable state remains unknown."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(257)
        if len(raw) > 256:
            return "unknown"
        value = json.loads(raw)
        if isinstance(value, dict) and value.get("result") in ("processed", "unknown"):
            return value["result"]
    except (OSError, ValueError, RecursionError):
        pass
    return "unknown"


class CallbackInbox:
    def __init__(self, directory, settings, bot_secret, *, clock=time.time):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.settings, self.bot_secret, self.clock = settings, bot_secret, clock
        self._lock = threading.Lock()

    def accept(self, body, signature, bot_id):
        if not isinstance(body, bytes) or not 0 < len(body) <= MAX_BODY:
            return 400
        if bot_id != self.settings["application_id"] or not verify_signature(
                body, signature, self.bot_secret):
            return 403
        from mcs_util import unique_pairs        # adapters import core helpers inside functions
        try:
            event = json.loads(body.decode("utf-8"), object_pairs_hook=unique_pairs)
            if not isinstance(event, dict):
                return 400
            source = event.get("source")
            if not isinstance(source, dict):
                return 400
            domain = source.get("domainId")
            if type(domain) not in (int, str) or str(domain) != self.settings["team_id"]:
                return 403
            user = source.get("userId")
            if not isinstance(user, str) or not ID.fullmatch(user) \
                    or user not in self.settings["allowed_user_ids"]:
                return 403
            channel = source.get("channelId")
            if channel is not None and channel not in routes.channel_ids(self.settings, "lineworks"):
                return 403
            issued = event.get("issuedTime")
            if not isinstance(issued, str) or len(issued) > 40:
                return 400
            stamp = datetime.fromisoformat(issued.replace("Z", "+00:00"))
            if stamp.tzinfo is None or not -60 <= self.clock() - stamp.timestamp() <= 600:
                return 403
            if event.get("type") not in ("message", "postback"):
                return 200
            content = event.get("content")
            if event["type"] == "message" and (
                    not isinstance(content, dict) or content.get("type") != "text"
                    or not isinstance(content.get("text"), str)
                    or len(content["text"]) > 2000):
                return 400
        except (ValueError, RecursionError, UnicodeError, OverflowError):
            return 400
        digest = hashlib.sha256(body).hexdigest()
        with self._lock:
            try:
                if any((self.directory / (digest + suffix)).exists()
                       for suffix in (".json", ".working", ".done")):
                    return 200
                if sum(1 for _ in self.directory.glob("*.json")) >= 250:
                    code = "callback_inbox_full"
                else:
                    atomic_write(str(self.directory / (digest + ".json")), body, mode=0o600)
                    return 200
            except OSError:
                code = "callback_persist_failed"
            # LINE WORKS never resends: record the refusal as a fixed code and a
            # content-free unknown receipt `status` counts. A distinct name keeps a
            # resend of the same body from being deduplicated as already handled.
            _log(code)
            with suppress(OSError):
                atomic_write(str(self.directory / (digest + ".refused.done")),
                             json.dumps({"result": "unknown"}).encode(), mode=0o600)
        return 503

    def pending(self):
        return sorted(self.directory.glob("*.json"), key=lambda p: p.stat().st_mtime)[:32]

    def take(self, path):
        working = path.with_suffix(".working")
        with self._lock:
            os.replace(path, working)
            fsync_dir(str(self.directory))
        return working, json.loads(working.read_bytes().decode("utf-8"))

    def finish(self, working, result):
        # Persist only status after processing; do not retain patient input.
        atomic_write(str(working.with_suffix(".done")),
                     json.dumps({"result": result}).encode(), mode=0o600)
        working.unlink()

    def expire(self):
        with self._lock:
            for path in self.directory.iterdir():
                if self.clock() - path.stat().st_mtime <= 1200:
                    continue
                if path.suffix == ".working":
                    # Crash-fenced input: discard contents, retain a content-free unknown.
                    self.finish(path, "unknown")
                elif path.suffix == ".done":
                    if callback_result(path) != "unknown" \
                            or self.clock() - path.stat().st_mtime > UNKNOWN_DONE_TTL_S:
                        path.unlink()
                elif path.suffix == ".json":
                    self.finish(path, "unknown")
                elif path.suffix == ".tmp" and path.name.startswith(".atomic-"):
                    # A write a hard stop interrupted may hold a plaintext
                    # body: remove it unread, like the inputs above.
                    path.unlink()


def callback_server(inbox, *, host="127.0.0.1", port=8788):
    """Loopback HTTP behind a separately configured public HTTPS reverse proxy."""
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("callback_bind_must_be_loopback")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Never log request contents or callback metadata.

        def setup(self):
            super().setup()
            self.connection.settimeout(CONNECTION_TIMEOUT_S)

        def _expire_connection(self):
            with suppress(OSError):
                self.connection.shutdown(SHUT_RDWR)
            with suppress(OSError):
                self.connection.close()

        def handle(self):
            # Socket timeouts reset per recv; bound trickled headers/body too.
            deadline = threading.Timer(CONNECTION_TIMEOUT_S, self._expire_connection)
            deadline.daemon = True
            deadline.start()
            try:
                with suppress(OSError):
                    super().handle()
            finally:
                deadline.cancel()
                deadline.join()

        def do_POST(self):
            status = 400
            try:
                lengths = self.headers.get_all("Content-Length") or []
                signatures = self.headers.get_all("X-WORKS-Signature") or []
                bots = self.headers.get_all("X-WORKS-BotId") or []
                length = int(lengths[0]) if len(lengths) == 1 else 0
                if self.path != "/lineworks/callback":
                    status = 404
                elif (self.headers.get("Transfer-Encoding") or len(signatures) != 1
                      or len(bots) != 1 or not 0 < length <= MAX_BODY
                      or self.headers.get_content_type() != "application/json"):
                    status = 400
                else:
                    body = self.rfile.read(length)
                    status = inbox.accept(body, signatures[0], bots[0]) \
                        if len(body) == length else 400
            except (ValueError, OSError, TimeoutError):
                status = 503
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

    return HTTPServer((host, port), Handler)

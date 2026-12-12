#!/usr/bin/env python3
"""MCS 訪問薬剤管理で指定した患者の投稿を閲覧し、台帳を指定した場合は訪問記録を読み書きする。"""
import argparse
import base64
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import stat
import struct
from socketserver import TCPServer
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _mcs_path  # noqa: F401
from mcs_config import TAILNET_HOST, remote_access
from mcs_util import ProviderSettingsUnreadable, strict_json
from mcs_view import View
import access_log
import local_chat_homecare as hc
import local_chat_files
import local_chat_requests
import local_chat_closing
import local_chat_rounds
import local_chat_stamps
import local_chat_system
import local_chat_view
import local_chat_vocabulary
import periodic_summary_view
import homecare_api
import homecare_catalog
import homecare_route
import homecare_store

ASSETS = Path(__file__).resolve().parents[1] / "views" / "local_chat"
MAX_BODY = 64 * 1024
# Resident mode sits behind `tailscale serve`, which strips any copy a client sends and sets this for tailnet users.
IDENTITY = "Tailscale-User-Login"
SERVE_PROBE_PATH = "mcs-setup-probe"
RESIDENT_SOCKET_NAME = "local-chat.sock"
UNREGISTERED = "このTailscaleのアカウントは職員として登録されていません。管理者に職員の登録を頼んでください。".encode()
# Without a valid staff session only the enrollment exchange and its page answer at all:
# the static assets, the APIs and every patient record stay closed.
UNAUTHENTICATED_ROUTES = frozenset({"enroll", "api/hc/enroll", "api/session"})
# One access-log line per login and reason in this window: every tailnet identity can cause refusals, and an
# unbounded log would fill the disk that every staff read must append to before it is answered.
DENIED_RECORD_WINDOW_S = 60
DENIED_RECORD_KEYS = 256
ENROLL_SCRIPT = '\nconst q=new URLSearchParams(location.search);if(q.get("t"))document.getElementById("t").value=q.get("t");\ndocument.getElementById("f").onsubmit=async e=>{e.preventDefault();\nconst r=await fetch("api/hc/enroll",{method:"POST",headers:{"Content-Type":"application/json"},\nbody:JSON.stringify({token:document.getElementById("t").value.trim(),name:document.getElementById("n").value.trim()})});\nif(r.ok){location.href="./"}else{const j=await r.json().catch(()=>({}));\ndocument.getElementById("m").textContent="登録できませんでした（"+(j.error||r.status)+"）。トークンの期限・利用回数と、Tailscaleのログイン名を確かめてください。"}};\n'
ENROLL_CSP_HASH = "sha256-" + base64.b64encode(hashlib.sha256(ENROLL_SCRIPT.encode()).digest()).decode()
ENROLL_PAGE = ("""<!doctype html><html lang=ja><head><meta charset=utf-8><title>職員の登録 - MCS</title>
<meta name=viewport content="width=device-width,initial-scale=1"></head>
<body style="font-family:sans-serif;max-width:34em;margin:3em auto;padding:0 1em">
<h1>職員の登録</h1>
<p>管理者が発行した登録用トークンを入力してください。最初の1人は名前も入力します。</p>
<form id=f><p>トークン: <input id=t size=50 autocomplete=off></p>
<p>名前（最初の登録だけ）: <input id=n size=30 autocomplete=off></p>
<p><button>登録する</button></p></form>
<p id=m></p>
""" + "<script>" + ENROLL_SCRIPT + "</script>" + """</body></html>""").encode()
FILES = {"": ("index.html", "text/html; charset=utf-8"),
         "ui_kit.js": ("ui_kit.js", "text/javascript; charset=utf-8"),
         "app.js": ("app.js", "text/javascript; charset=utf-8"),
         "panels.js": ("panels.js", "text/javascript; charset=utf-8"),
         "ops.js": ("ops.js", "text/javascript; charset=utf-8"),
         "boot.js": ("boot.js", "text/javascript; charset=utf-8"),
         "homecare.js": ("homecare.js", "text/javascript; charset=utf-8"),
         "pharmacy.js": ("pharmacy.js", "text/javascript; charset=utf-8"),
         "summary.js": ("summary.js", "text/javascript; charset=utf-8"),
         "style.css": ("style.css", "text/css; charset=utf-8"),
         "mcs.css": ("mcs.css", "text/css; charset=utf-8"),
         "homecare.css": ("homecare.css", "text/css; charset=utf-8")}


# The views of one patient's room; local_chat_view serves the last six through read().
# Only these fixed, non-clinical MCS read refusals reach the browser; every other one is bad_request.
MCS_ERRORS = frozenset({"cursor_scope_or_generation_changed", "project_not_allowed", "bad_search_filter",
                        "search_cursor_invalid", "search_query_empty", "bad_scope", "actor_required", "item_not_found"})
REQUEST_OPS = {"api/ops/request.preview": local_chat_requests.preview,
               "api/ops/request.confirm": local_chat_requests.confirm,
               "api/ops/round.preview": local_chat_rounds.preview,
               "api/ops/round.confirm": local_chat_rounds.confirm,
               "api/ops/closing.preview": local_chat_closing.preview,
               "api/ops/closing.confirm": local_chat_closing.confirm,
               "api/ops/external.preview": local_chat_requests.external_preview,
               "api/ops/external.confirm": local_chat_requests.confirm}
_NO_BODY = object()
ROOM_ROUTES = frozenset({"counts", "registered", "sources", "brief", "panel", "context",
                         "timeline", "search", "thread", "senders", "attachments", "evidence"})


def resident_socket_path(root):
    """The private Unix socket Tailscale proxies to in resident mode."""
    return Path(root) / "data" / RESIDENT_SOCKET_NAME


def _peer_uid(connection):
    """The effective uid of a Unix-domain peer on macOS, or None when unproven."""
    try:
        raw = connection.getsockopt(0, socket.LOCAL_PEERCRED, struct.calcsize("@II"))
        version, uid = struct.unpack("@II", raw)
    except (OSError, struct.error, TypeError, AttributeError):
        # AttributeError: a platform without LOCAL_PEERCRED is unproven, hence refused.
        return None
    # macOS xucred starts with cr_version==0, then cr_uid.  Any other layout is unproven.
    return uid if version == 0 else None


def _prepare_unix_socket(path):
    """Make ``path`` available for a private listener without replacing foreign files."""
    path = Path(path)
    parent = path.parent
    try:
        parent_stat = parent.stat()
    except OSError:
        raise ValueError("resident_socket_parent_unavailable") from None
    if (not stat.S_ISDIR(parent_stat.st_mode) or parent_stat.st_uid != os.getuid()
            or parent_stat.st_mode & 0o022):
        raise ValueError("resident_socket_parent_unsafe")
    try:
        before = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid() or before.st_nlink != 1:
        raise ValueError("resident_socket_path_in_use")
    path.unlink()


def response(snapshot, allowed, route, query, *, homecare_path=None):
    params = parse_qs(query, keep_blank_values=True, max_num_fields=10)
    cursor = hc.one_param(params, "cursor") or None
    text = hc.one_param(params, "q", "")
    if len(text) > local_chat_view.QUERY_LIMIT:
        raise ValueError("bad_query")
    project = hc.one_param(params, "project")
    message = hc.one_param(params, "message")
    item = hc.one_param(params, "item")
    section = hc.one_param(params, "section")
    page = int(hc.one_param(params, "page", "0"))
    role = hc.one_param(params, "role", "")
    since = hc.one_param(params, "since")
    sort = hc.one_param(params, "sort", "activity")
    kinds = hc.one_param(params, "kinds")
    filter_value = hc.one_param(params, "filter", "")
    station = hc.one_param(params, "station", "")
    item_id = hc.one_param(params, "id")
    scope = hc.one_param(params, "scope", "all")
    actor = hc.one_param(params, "actor", "")
    if params or route != "panel" and (section is not None or page or role) \
            or since is not None and (route not in ("brief", "panel") or not (since.isascii() and since.isdigit())):
        raise ValueError("bad_arguments")
    if scope != "all" and route not in ("patients", "followups", "summaries") or actor and scope == "all"             or item_id is not None and route != "item":
        raise ValueError("bad_arguments")
    since = None if since is None else int(since)
    filters = [part for part in filter_value.split(",") if part]
    if item is not None and route != "item":
        raise ValueError("bad_arguments")
    if route != "patients" and sort != "activity" or kinds is not None and route != "followups" \
            or (filter_value or station) and route != "patients":
        raise ValueError("bad_arguments")
    if route in ("sections", "drugs"):
        if project is not None or message is not None or cursor:
            raise ValueError("bad_arguments")
        return local_chat_view.sections() if route == "sections" else local_chat_view.drugs(text)
    if route == "generation":
        if project is not None or message is not None or cursor or text:
            raise ValueError("bad_arguments")
        view = View(snapshot)
        try:
            return dict(view.meta)
        finally:
            view.close()
    if route in ("summaries", "followups", "board"):
        if project is not None or message is not None or text:
            raise ValueError("bad_arguments")
    elif route == "item":
        if project is not None or message is not None or text or cursor:
            raise ValueError("bad_arguments")
    elif route == "people":
        if project is not None or message is not None:
            raise ValueError("bad_arguments")
    elif route != "patients":
        if route not in ROOM_ROUTES:
            raise ValueError("unknown_view")    # before the room check, so a refusal is recorded under a real view
        # Plain ASCII digits only, so the room that is read is always the room read_subject records.
        if not (project and project.isascii() and project.isdigit()):
            raise ValueError("bad_arguments")
        project = int(project)
        local_chat_view.require_project(project, allowed)
    view = View(snapshot)
    try:
        if route == "patients":
            return local_chat_view.patients(view, allowed, query=text, cursor=cursor, sort=sort,
                                             filters=filters, station=station)
        if route == "followups":
            return local_chat_view.followups(view, allowed, cursor=cursor,
                                             kinds=None if kinds is None else kinds.split(","))
        if route == "summaries":
            return periodic_summary_view.summaries(view, allowed, cursor=cursor)
        if route == "board":
            import patient_board
            db = homecare_store.connect_readonly(homecare_path) if homecare_path is not None else None
            try:
                return patient_board.board(view, allowed, homecare_db=db)
            finally:
                if db is not None:
                    db.close()
        if route == "item" and item_id is not None:
            if cursor:
                raise ValueError("bad_arguments")
            import followup_items
            return followup_items.detail(view, allowed, item_id)
        if route == "item":
            if not (item and item.isascii() and len(item) == 32
                    and all(char in "0123456789abcdef" for char in item)):
                raise ValueError("bad_arguments")
            row = view.db.execute(
                "SELECT project_id,message_id FROM followup_items WHERE item_id=?", (item,)).fetchone()
            if row is None or row["message_id"] is None:
                raise ValueError("bad_request")
            local_chat_view.require_project(row["project_id"], allowed)
            return {"snapshot": view.meta, "project_id": row["project_id"],
                    "message_id": row["message_id"], "item_id": item}
        if route == "people":
            if homecare_path is None:
                raise ValueError("bad_request")
            db = homecare_store.connect_readonly(homecare_path)
            try:
                import patient_directory
                return patient_directory.people(view, allowed, db, query=text)
            finally:
                db.close()
        if route in ("counts", "registered"):
            if text or cursor or message:
                raise ValueError("bad_arguments")
            return getattr(local_chat_view, route)(view, allowed, project)
        if route == "sources":
            if message:
                raise ValueError("bad_arguments")
            return local_chat_view.source_search(view, allowed, project, text, cursor=cursor)
        if route == "brief":
            if text or cursor or message:
                raise ValueError("bad_arguments")
            return local_chat_view.brief(view, allowed, project, since=since)
        if route == "panel":
            if text or cursor:
                raise ValueError("bad_arguments")
            return local_chat_view.panel(view, allowed, project, section, page=page, role=role,
                                         message_id=int(message) if message else None, since=since)
        return local_chat_view.read(view, allowed, route, project, query=text,
                                   cursor=cursor, message_id=int(message) if message else None)
    finally:
        view.close()


def read_subject(route, query, result=None):
    """``(project_id, patient ids, searched)`` of an MCS read, for its access record: the room the request
    names or, for the patient list, every room the answer showed, and whether it carried a search term."""
    params = parse_qs(query, max_num_fields=10)
    searched = bool(params.get("q"))
    if route == "patients":
        return None, [row["project_id"] for row in (result or {}).get("items", ())], searched
    if route == "summaries":
        return None, periodic_summary_view.listed_projects(result), searched
    if route in ("followups", "board", "people"):
        result = result or {}
        rows = [*result.get("items", ()), *result.get("not_counted", ())]
        return None, list(dict.fromkeys(row["project_id"] for row in rows)), searched
    if route == "item":
        project = (result or {}).get("project_id") or (result or {}).get("item", {}).get("project_id")
        return project, [] if project is None else [project], searched
    asked = params.get("project", [])
    project = int(asked[0]) if len(asked) == 1 and asked[0].isascii() and asked[0].isdigit() else None
    return project, [] if project is None else [project], searched


class DenialRecords:
    """Which refusals of one launch still go to the access log: one per login and reason in each window."""

    def __init__(self):
        self._lock, self._recorded = threading.Lock(), {}

    def due(self, login, reason, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            last = self._recorded.get((login, reason))
            if last is not None and now - last < DENIED_RECORD_WINDOW_S:
                return False
            if len(self._recorded) >= DENIED_RECORD_KEYS:
                self._recorded = {key: at for key, at in self._recorded.items()
                                  if now - at < DENIED_RECORD_WINDOW_S}
                if len(self._recorded) >= DENIED_RECORD_KEYS:
                    # More distinct refused logins within one window than the table holds: stay bounded.
                    return False
            self._recorded[(login, reason)] = now
            return True

    def forget(self, login, reason):
        """The record was not written after all: the next refusal tries again."""
        with self._lock:
            self._recorded.pop((login, reason), None)


class ChatServer(ThreadingHTTPServer):
    """Serves one launch: on this computer behind a per-launch capability URL, or resident behind
    ``tailscale serve`` (``tailnet_host``), where each request is a registered staff member's Tailscale login
    and every MCS read is first written to the access log under ``access_log_dir`` (the site's data directory)."""

    def __init__(self, snapshot, allowed, port=0, homecare=None, modules=None, route_settings=None,
                 tailnet_host=None, access_log_dir=None, socket_path=None, cmd_int=None,
                 command_inbox=None, live_ledger=None):
        resident = tailnet_host is not None
        if resident and (homecare is None or socket_path is None or not TAILNET_HOST.match(tailnet_host)
                         or access_log_dir is None):
            raise ValueError("resident mode needs a home-care ledger, a private socket, a *.ts.net name and "
                             "an access log directory")
        if socket_path is not None and not resident:
            raise ValueError("socket_path needs resident mode")
        self.tailnet_host = tailnet_host
        self.socket_path = None if socket_path is None else Path(socket_path)
        self._socket_identity = None
        self.access_log_dir = None if access_log_dir is None else Path(access_log_dir)
        self.snapshot = Path(snapshot)
        self.allowed = None if allowed is None else frozenset(allowed)
        self.token = secrets.token_urlsafe(32)
        # Writes carry this per-launch value in a header that a cross-site page cannot read or set.
        self.csrf = secrets.token_urlsafe(32)
        self.denials = DenialRecords()
        self.homecare = None if homecare is None else Path(homecare)
        # None is the catalog's default list; main() passes the configured list or the --homecare-module override.
        self.homecare_registry = homecare_catalog.registry(homecare_catalog.configured(None) if modules is None else modules)
        self.route_settings = route_settings
        self.cmd_int = None if cmd_int is None else Path(cmd_int)
        self.command_inbox = None if command_inbox is None else Path(command_inbox)
        self.live_ledger = None if live_ledger is None else Path(live_ledger)
        if self.homecare is not None:
            homecare_store.connect(self.homecare, self.homecare_registry.modules).close()
        if resident:
            self.address_family = socket.AF_UNIX
            _prepare_unix_socket(self.socket_path)
            super().__init__(str(self.socket_path), ChatHandler)
        else:
            super().__init__(("127.0.0.1", port), ChatHandler)

    def server_bind(self):
        TCPServer.server_bind(self)
        if self.socket_path is None:
            self.server_name, self.server_port = self.server_address
        else:
            os.chmod(self.socket_path, 0o600)
            bound = self.socket_path.stat()
            self._socket_identity = (bound.st_dev, bound.st_ino)
            self.server_name, self.server_port = self.tailnet_host, 0

    def server_close(self):
        super().server_close()
        if self.socket_path is not None and self._socket_identity is not None:
            try:
                current = self.socket_path.lstat()
                if stat.S_ISSOCK(current.st_mode) and (current.st_dev, current.st_ino) == self._socket_identity:
                    self.socket_path.unlink()
            except OSError:
                pass

    @property
    def url(self):
        if self.tailnet_host:
            return f"https://{self.tailnet_host}/"
        return f"http://127.0.0.1:{self.server_port}/{self.token}/"

    def handle_error(self, request, client_address):
        # No request paths, patient data or exceptions in console logs.
        pass


def etag_matches(header, etag):
    """Whether one If-None-Match header matches this strong tag under GET semantics."""
    if not header:
        return False
    return any(part.strip() in ("*", etag, "W/" + etag) for part in header.split(","))


class ChatHandler(BaseHTTPRequestHandler):
    """Transport, authentication and dispatch of one request; each feature answers through the helpers below."""

    def setup(self):
        self.request.settimeout(10)
        self.serve_peer = (self.server.tailnet_host is not None and _peer_uid(self.request) == 0)
        super().setup()

    # URLs contain a per-launch capability; never write them or clinical queries to logs.
    def log_message(self, *_args):
        pass

    def _send(self, status, data=b"", mime="text/plain; charset=utf-8", headers=()):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        # a served PDF stays inline but runs in an opaque origin: no script or form reaches this site
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self' '" + ENROLL_CSP_HASH + "'; "
                         "style-src 'self'; connect-src 'self'; img-src 'self'; "
                         "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
                         + ("; sandbox" if mime == "application/pdf" else ""))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status, data, headers=()):
        body = json.dumps(data, ensure_ascii=False).encode()
        if headers:
            self._send(status, body, "application/json", headers)
        else:
            self._send(status, body, "application/json")

    def _error(self, status, code):
        """A JSON error carrying one fixed code."""
        self._json(status, {"error": code})

    def _csrf_ok(self):
        """Whether this write carries the per-launch CSRF token as JSON, which a cross-site page cannot do."""
        return self.headers.get("Content-Type") == "application/json" and hmac.compare_digest(
            self.headers.get("X-MCS-CSRF", "").encode(), self.server.csrf.encode())

    @contextmanager
    def _view(self):
        view = View(self.server.snapshot)
        try:
            yield view
        finally:
            view.close()

    def _audit(self, op, kind, **fields):
        """Whether this staff member's operation was appended to the access log (no names, text or bodies)."""
        try:
            access_log.record(self.server.access_log_dir, via="local_chat", actor=f"tailscale:{self.login}",
                              op=op, kind=kind, **fields)
        except (access_log.AccessLogError, OSError, ValueError):
            return False
        return True

    def _denied(self, login, reason):
        """A security audit of a refused resident request: no patient data, only the fixed reason."""
        if getattr(self.server, "access_log_dir", None) is None or not self.server.denials.due(login, reason):
            return
        try:
            access_log.record(self.server.access_log_dir, via="local_chat",
                              actor=f"tailscale:{login}" if login else "tailscale:unknown",
                              op="denied", kind=reason, outcome="denied")
        except (access_log.AccessLogError, OSError, ValueError):
            self.server.denials.forget(login, reason)

    def _route(self, *, write=False):
        """The route after the capability prefix, or None once a refusal was sent.

        Resident mode has no capability: the page is the tailnet name's root, and every request must carry one
        Tailscale login that belongs to active staff (``self.user``), except the very first registration."""
        local, resident = f"127.0.0.1:{self.server.server_port}", self.server.tailnet_host
        hosts, page_origin = ([resident], "https://" + resident) if resident else ([local], "http://" + local)
        origin = self.headers.get("Origin")
        host = self.headers.get_all("Host") or []
        if len(host) != 1 or host[0] not in hosts or origin not in (None, page_origin) \
                or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none") \
                or write and (origin is None or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin")):
            self._send(403)
            return None
        if len(self.path) > 8192:
            self._send(414)
            return None
        parts = urlsplit(self.path)
        prefix = "/" if resident else "/" + self.server.token + "/"
        if not hmac.compare_digest(parts.path[:len(prefix)].encode(), prefix.encode()):
            self._send(404)
            return None
        route = parts.path[len(prefix):]
        self.user, self.login = None, None
        if resident:
            # The setup probe proves the workspace without clinical data.  Owner-local direct
            # clients may reach only this proof; tailnet traffic arrives through the root-owned
            # Tailscale daemon over the private Unix socket, so a direct process cannot assert
            # a Tailscale login by choosing headers itself.
            if route == SERVE_PROBE_PATH:
                self._send(403, UNREGISTERED)
                return None
            if not self.serve_peer:
                self._send(403)
                return None
            logins = self.headers.get_all(IDENTITY) or []
            if len(logins) != 1 or not logins[0].strip():
                self._denied(None, "header_invalid")
                self._send(403)
                return None
            self.login = logins[0].strip().lower()
            try:
                self.user = hc.session_user(self.server, hc.session_cookie(self.headers.get("Cookie")), self.login)
            except (OSError, sqlite3.Error, RuntimeError):
                self._send(503)
                return None
            # Without a live session only the enrollment exchange answers.  A Tailscale
            # login by itself — even one belonging to staff — never opens anything.
            if self.user is None and route not in UNAUTHENTICATED_ROUTES:
                self._denied(self.login, "session_required")
                self._send(403, UNREGISTERED)
                return None
        return route, parts.query

    def _session(self):
        if self.server.tailnet_host and self.user is None:
            # pre-authentication the answer carries neither the CSRF token nor any record
            return {"authenticated": False, "resident": True}
        return {"csrf": self.server.csrf, "homecare": self.server.homecare is not None,
                "vocabulary": local_chat_vocabulary.payload(),
                "stamps": local_chat_stamps.available(self),
                "routes": self.server.route_settings is not None,
                "summary": periodic_summary_view.enabled(),
                "resident": bool(self.server.tailnet_host), "login": self.login,
                "user": self.user and {"staff_id": self.user["staff_id"], "name": self.user["name"]}}

    def do_GET(self):
        found = self._route()
        if found is None:
            return
        route, query = found
        if route in FILES:
            if self.server.tailnet_host and self.user is None:
                # static assets are part of the authenticated surface in resident mode
                self._send(403)
                return
            name, mime = FILES[route]
            self._send(200, (ASSETS / name).read_bytes(), mime)
        elif route == "enroll" and self.server.tailnet_host:
            self._send(200, ENROLL_PAGE, "text/html; charset=utf-8")
        elif route == "api/session":
            self._json(200, self._session())
        elif route == "api/hc/stamp-status":
            local_chat_stamps.status(self, query)
        elif route == "api/ops/receipt":
            local_chat_requests.receipt(self, query)
        elif route == "api/ops/round.marks":
            local_chat_rounds.marks(self, query)
        elif route == "api/ops/closing.history":
            local_chat_closing.history(self, query)
        elif route == "api/ops/closing.carryover":
            local_chat_closing.carryover(self, query)
        elif route == "api/ops/system.status":
            local_chat_system.status(self, query)
        elif route == "api/requests":
            local_chat_requests.read(self, query)
        elif route == "api/hc/file":
            # files have no existence outside the resident mode: a normal launch cannot even probe them
            if not self.server.tailnet_host:
                self._send(404)
            elif self.user is None:
                self._send(403)
            else:
                hc.handle(self, "GET", route[7:], query)
        elif route.startswith("api/hc/"):
            hc.handle(self, "GET", route[7:], query)
        elif route.startswith("api/"):
            self._mcs(route[4:], query)
        else:
            self._send(404)

    def _recorded(self, route, query, result=None, outcome="ok"):
        """Whether this MCS read may be answered: a resident read is first appended to the access log under the
        Tailscale login (no names, query text or bodies), and one that cannot be recorded is withheld."""
        if not self.server.tailnet_host:
            return True
        try:
            project, patients, searched = read_subject(route, query, result)
        except ValueError:
            return False
        return self._audit("view", route, project_id=project, patients=patients, outcome=outcome, query=searched)

    def _scoped_allowed(self, route, query, allowed):
        """The launch scope narrowed to a ledger scope and patient-list assignment filters."""
        values = parse_qs(query, max_num_fields=10)
        scope = values.get("scope", ["all"])[0]
        filter_values = {part for part in values.get("filter", [""])[0].split(",") if part}
        needs_ledger = scope != "all" or filter_values & {"mine", "unlinked"}
        if not needs_ledger or route not in ("patients", "followups", "summaries"):
            return allowed
        if self.server.homecare is None:
            raise ValueError("bad_scope")
        actor_values = values.get("actor", [])
        actor = self.user and self.user.get("staff_id")
        assignment_scope = scope == "mine" or "mine" in filter_values
        if assignment_scope:
            if actor is None and actor_values and actor_values[0]:
                # A query parameter never supplies assignment authority. 担当の絞り込みは
                # 職員セッション本人だけが使える。
                raise ValueError("bad_scope")
            if actor_values and actor_values[0] and str(actor) != actor_values[0]:
                raise ValueError("bad_scope")
        # ``actor`` is meaningless for home/facility/unit scopes. ローカル画面が選択中の
        # 操作者IDを添えても、担当者に関係しない範囲の読み取りを拒否しない。
        projects = None
        db = homecare_store.connect_readonly(self.server.homecare)
        try:
            if scope != "all":
                params = {"scope": scope}
                if scope == "mine" and actor is not None:
                    params["actor"] = str(actor)
                resolved = homecare_api.read(
                    db, "scope", params, registry=self.server.homecare_registry,
                    mcs_patients=lambda: hc.mcs_patients(self.server.snapshot, allowed))
                projects = set(resolved["projects"])
            if "mine" in filter_values:
                if type(actor) is not int:
                    raise ValueError("actor_required")
                resolved = homecare_api.read(
                    db, "scope", {"scope": "mine", "actor": str(actor)},
                    registry=self.server.homecare_registry,
                    mcs_patients=lambda: hc.mcs_patients(self.server.snapshot, allowed))
                mine = set(resolved["projects"])
                projects = mine if projects is None else projects & mine
            if "unlinked" in filter_values:
                import homecare_links
                candidates = {row["project_id"] for row in hc.mcs_patients(self.server.snapshot, allowed)}
                unlinked = candidates - set(homecare_links.current(db).values())
                projects = unlinked if projects is None else projects & unlinked
        finally:
            db.close()
        if projects is None:
            return allowed
        if allowed is not None:
            projects &= set(allowed)
        # Positive ids only: one impossible id keeps the shared SQL scope valid when the ledger scope is empty.
        return projects or {-1}

    def _mcs(self, route, query):
        try:
            allowed = self._scoped_allowed(route, query, self.server.allowed)
            result = response(self.server.snapshot, allowed, route, query,
                              homecare_path=self.server.homecare)
        except ValueError as exc:
            code = str(exc)
            if code in {"snapshot_upgrade_required", "published_snapshot_required"}:
                self._error(503, "snapshot_unavailable")
                return
            # Only fixed, non-clinical codes reach the browser.
            code = code if code in MCS_ERRORS else "bad_request"
            if code == "project_not_allowed":
                # A refused room is worth a record too; the refusal itself never depends on it.
                self._recorded(route, query, outcome=code)
            self._error(400, code)
        except OverflowError:
            # An id beyond SQLite's integer range names no room.
            self._error(400, "bad_request")
        except ProviderSettingsUnreadable:
            # The settings file exists but cannot be read: not the same as "not configured".
            self._error(503, "config_unreadable")
        except (OSError, sqlite3.Error):
            self._error(503, "snapshot_unavailable")
        else:
            # The catalogue routes and the generation probe carry no patient record.
            if route in ("sections", "drugs", "generation") or self._recorded(route, query, result):
                if route == "generation":
                    etag = '"' + result["generation_id"] + '"'
                    if etag_matches(self.headers.get("If-None-Match"), etag):
                        self._send(304, b"", "text/plain; charset=utf-8", (("ETag", etag),))
                    else:
                        self._json(200, result, headers=(("ETag", etag),))
                else:
                    self._json(200, result)
            else:
                self._error(503, "access_log_unavailable")

    def _read_json(self):
        """The JSON request body, or ``_NO_BODY`` once a refusal was sent."""
        length = self.headers.get("Content-Length", "")
        if not length.isdigit():
            self._send(411)
            return _NO_BODY
        if int(length) > MAX_BODY:
            self._send(413)
            return _NO_BODY
        try:
            return strict_json(self.rfile.read(int(length)) or b"null")
        except (ValueError, RecursionError):
            self._error(400, "bad_request")
            return _NO_BODY

    def do_POST(self):
        found = self._route(write=True)
        if found is None:
            return
        route, _query = found
        if route not in REQUEST_OPS and not route.startswith("api/hc/"):
            self._send(404)
            return
        if route == "api/hc/file.upload":
            local_chat_files.upload(self, _query)
            return
        body = self._read_json()
        if body is _NO_BODY:
            return
        if route in REQUEST_OPS:
            REQUEST_OPS[route](self, body)
        elif route == "api/hc/enroll" and self.server.tailnet_host:
            # Pre-authentication by design: the single-use token is the authority here, so
            # no CSRF token exists yet.  Success sets the session cookie and nothing else.
            hc.enroll(self, body)
        elif route == "api/hc/stamp":
            local_chat_stamps.queue(self, body)
        elif not self._csrf_ok():
            self._send(403)
        else:
            if self.server.tailnet_host and isinstance(body, dict):
                # Who writes is the authenticated staff member, never what the page says.
                body = {**body, "actor": self.user and self.user["staff_id"]}
                if route == "api/hc/session.signout":
                    # the token being revoked is the one this request was authenticated with,
                    # never one the page supplies — the cookie is HttpOnly for a reason
                    body["session"] = hc.session_cookie(self.headers.get("Cookie"))
            hc.handle(self, "POST", route[7:], body=body)


def resident_argv(cfg, root):
    """The arguments of the resident workspace that `mcs setup remote` saved under ``remote_access``:
    this Mac's published snapshot, all its patients and its ledger, behind its tailnet name."""
    remote = remote_access(cfg)
    if remote is None:
        raise ValueError("remote_access_not_configured")
    argv = ["--snapshot", str(Path(root) / "data" / "snapshots" / "ledger-snapshot.db"), "--all-patients",
            "--homecare-db", str(homecare_store.default_path(root)),
            "--socket", str(resident_socket_path(root)), "--tailnet-host", remote["tailnet_host"],
            "--access-log-dir", str(Path(root) / "data"),
            "--cmd-int", str(Path(root) / "data" / "cmd_int"),
            "--command-inbox", str(Path(root) / "data" / "cmd"),
            "--live-ledger", str(Path(root) / "data" / "ledger.db")]
    for module in homecare_catalog.configured(cfg):
        argv += ["--homecare-module", module]
    return argv + (["--route-settings", remote["route_settings"]] if "route_settings" in remote else [])


def configured_modules():
    """The modules ``config.json`` enables, for a start without ``--homecare-module``; exits when it cannot be used."""
    import mcs_util
    cfg = mcs_util.load_config_checked(missing_ok=True)
    if cfg is None:
        sys.exit("config.json を読めないため、有効にするモジュールが分かりません。サーバーは起動していません。")
    try:
        return homecare_catalog.configured(cfg)
    except ValueError:
        sys.exit(homecare_catalog.refusal(cfg) + "サーバーは起動していません。")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv == ["--resident"]:
        # The LaunchAgent form: every setting comes from config.json, so the agent's plist stays fixed.
        import mcs_util
        cfg = mcs_util.load_config_checked()
        try:
            argv = resident_argv(cfg or {}, mcs_util.HOME)
        except ValueError as exc:
            if str(exc) == "remote_access_not_configured":
                sys.exit("remote_access is not configured; run `mcs setup remote` first. No server started.")
            sys.exit(homecare_catalog.refusal(cfg) + "サーバーは起動していません。")
    parser = argparse.ArgumentParser(description=__doc__ + "現時点では利用を推奨していません。",
                                     epilog="--resident は `mcs setup remote` に保存した設定で常駐起動します。")
    parser.add_argument("--snapshot", type=Path, required=True,
                        help="Published ledger-snapshot.db only; never the live ledger")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--project", type=int, action="append", help="Explicitly authorized patient project ID; repeatable")
    scope.add_argument("--all-patients", action="store_true", help="Explicitly authorize all patients in this local snapshot")
    parser.add_argument("--port", type=int, default=0, help="Loopback port (default: choose an available port)")
    parser.add_argument("--homecare-db", type=Path,
                        help="訪問記録を読み書きする専用の台帳（初回利用時に作成）")
    parser.add_argument("--homecare-module", action="append", choices=sorted(homecare_catalog.AVAILABLE),
                        help="Occupation module to enable with --homecare-db; repeatable. Overrides "
                             "homecare.modules in config.json (default: that list)")
    parser.add_argument("--route-settings", type=Path,
                        help="Private JSON (chmod 600) enabling visit routes; sends addresses only, when asked")
    parser.add_argument("--socket", type=Path,
                        help="Private Unix socket for --tailnet-host; only the root-owned Tailscale daemon may proxy to it")
    parser.add_argument("--tailnet-host", metavar="NAME.ts.net",
                        help="Resident mode behind `tailscale serve` on this name: staff sign in with their Tailscale "
                             "login (needs --homecare-db, --socket and --access-log-dir)")
    parser.add_argument("--access-log-dir", type=Path,
                        help="The site's data directory, where --tailnet-host records who read which patient "
                             "(the access_log/ that `mcs_compliance.py` reviews)")
    parser.add_argument("--cmd-int", type=Path,
                        help="The install's validated command intake (data/cmd_int); resident stamp operations "
                             "are published here. Given explicitly — never guessed from the snapshot location")
    parser.add_argument("--command-inbox", type=Path,
                        help="The install's human-command inbox (data/cmd); resident request operations are "
                             "published here. Given explicitly — never guessed from the snapshot location")
    parser.add_argument("--live-ledger", type=Path,
                        help="The install's live ledger.db, opened read-only only for command receipt lookup. "
                             "Given explicitly — never guessed from the snapshot location")
    args = parser.parse_args(argv)
    if args.tailnet_host and (not args.homecare_db or args.socket is None
                              or not TAILNET_HOST.match(args.tailnet_host) or not args.access_log_dir):
        parser.error("--tailnet-host needs --homecare-db, --socket, a *.ts.net name and --access-log-dir")
    if (args.access_log_dir or args.socket or args.cmd_int or args.command_inbox or args.live_ledger) and not args.tailnet_host:
        parser.error("--access-log-dir, --socket, --cmd-int, --command-inbox and --live-ledger are for --tailnet-host")
    if args.project and any(pid <= 0 for pid in args.project) or not 0 <= args.port <= 65535:
        parser.error("invalid project or port")
    snapshot_ready = True
    try:
        view = View(args.snapshot)
        view.close()
    except (ValueError, OSError, sqlite3.Error):
        if not args.tailnet_host:
            parser.exit(2, "Published snapshot unavailable; no server started.\n")
        # Resident enrollment and the staff register do not depend on the first
        # collection snapshot. Every MCS read still fails closed with 503 until
        # the published snapshot exists, while home-care enrollment can finish.
        snapshot_ready = False
    if args.route_settings and not args.homecare_db:
        parser.error("--route-settings needs --homecare-db")
    try:
        routes = None if args.route_settings is None else homecare_route.RouteSettings(args.route_settings)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Route settings unavailable ({type(exc).__name__}); no server started.\n")
    # Without a home-care ledger no module is used, so an unusable config.json does not stop the chat viewer.
    modules = args.homecare_module or (configured_modules() if args.homecare_db else None)
    try:
        server = ChatServer(args.snapshot, args.project, args.port, homecare=args.homecare_db,
                            modules=modules, route_settings=routes,
                            tailnet_host=args.tailnet_host, access_log_dir=args.access_log_dir,
                            socket_path=args.socket, cmd_int=args.cmd_int,
                            command_inbox=args.command_inbox, live_ledger=args.live_ledger)
    except ValueError as exc:
        parser.exit(2, f"Resident socket unavailable ({exc}); no server started.\n")
    except (OSError, sqlite3.Error, RuntimeError):
        parser.exit(2, "Home-care database unavailable; no server started.\n")
    with server:
        print("MCS 訪問薬剤管理は現時点では利用を推奨していません。", flush=True)
        if server.tailnet_host:
            print("常駐モードです。自分の tailnet にだけ公開するには次のコマンドを使ってください。Funnel は使わないでください。", flush=True)
            if not snapshot_ready:
                print("初回収集のsnapshotができるまでMCSの閲覧APIは503を返しますが、職員登録は進められます。", flush=True)
            print(f"  tailscale serve --bg unix:{server.socket_path}", flush=True)
            print(f"職員は登録リンク（mcs setup remote-enroll）で {server.url} へ登録してください。"
                  "セッションを持つ職員だけが使えます。", flush=True)
        else:
            print("この Mac で次の専用 URL を開いてください。この URL は共有しないでください。", flush=True)
            print(server.url, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""MCS 訪問薬剤管理で指定した患者の投稿を閲覧し、台帳を指定した場合は訪問記録を読み書きする。"""
import argparse
import base64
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
import time
from socketserver import TCPServer
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _mcs_path  # noqa: F401
from mcs_config import TAILNET_HOST, remote_access
from mcs_util import ProviderSettingsUnreadable
from mcs_view import View
import access_log
import local_chat_view
import homecare_api
import homecare_catalog
import homecare_route
import homecare_sessions
import homecare_store

ASSETS = Path(__file__).resolve().parents[1] / "views" / "local_chat"
MAX_BODY = 64 * 1024
# Resident mode sits behind `tailscale serve`, which strips any copy a client sends and sets this for tailnet users.
IDENTITY = "Tailscale-User-Login"
SERVE_PROBE_PATH = "mcs-setup-probe"
RESIDENT_SOCKET_NAME = "local-chat.sock"
UNREGISTERED = "このTailscaleのアカウントは職員として登録されていません。管理者に職員の登録を頼んでください。".encode()
SESSION_COOKIE = "mcs_staff_session"
# Without a valid staff session only the enrollment exchange and its page answer at all:
# the static assets, the APIs and every patient record stay closed.
UNAUTHENTICATED_ROUTES = frozenset({"enroll", "api/hc/enroll", "api/session"})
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
         "app.js": ("app.js", "text/javascript; charset=utf-8"),
         "homecare.js": ("homecare.js", "text/javascript; charset=utf-8"),
         "pharmacy.js": ("pharmacy.js", "text/javascript; charset=utf-8"),
         "style.css": ("style.css", "text/css; charset=utf-8"),
         "mcs.css": ("mcs.css", "text/css; charset=utf-8"),
         "homecare.css": ("homecare.css", "text/css; charset=utf-8")}


# The views of one patient's room; local_chat_view serves the last six through read().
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


def _one(params, name, default=None):
    values = params.pop(name, [default])
    if len(values) != 1:
        raise ValueError("bad_arguments")
    return values[0]


def response(snapshot, allowed, route, query):
    params = parse_qs(query, keep_blank_values=True, max_num_fields=10)
    cursor = _one(params, "cursor") or None
    text = _one(params, "q", "")
    if len(text) > local_chat_view.QUERY_LIMIT:
        raise ValueError("bad_query")
    project = _one(params, "project")
    message = _one(params, "message")
    section = _one(params, "section")
    page = int(_one(params, "page", "0"))
    role = _one(params, "role", "")
    since = _one(params, "since")
    if params or route != "panel" and (section is not None or page or role) \
            or since is not None and (route not in ("brief", "panel") or not (since.isascii() and since.isdigit())):
        raise ValueError("bad_arguments")
    since = None if since is None else int(since)
    if route in ("sections", "drugs"):
        if project is not None or message is not None or cursor:
            raise ValueError("bad_arguments")
        return local_chat_view.sections() if route == "sections" else local_chat_view.drugs(text)
    if route != "patients":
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
            return local_chat_view.patients(view, allowed, query=text, cursor=cursor)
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
    asked = params.get("project", [])
    project = int(asked[0]) if len(asked) == 1 and asked[0].isascii() and asked[0].isdigit() else None
    return project, [] if project is None else [project], searched


def mcs_patients(snapshot, allowed):
    view = View(snapshot)
    try:
        return local_chat_view.patient_names(view, allowed)
    finally:
        view.close()


def _homecare_id(value):
    """The same positive-id interpretation as the ledger routes, or None."""
    from homecare_records import record_id
    try:
        return record_id(value)
    except (TypeError, ValueError):
        return None


def homecare_mcs_subject(method, route, query, body, result):
    """``(project, patient ids)`` whose MCS room data a home-care answer used, or None.

    Only the routes that resolve MCS rooms are recorded here; pure ledger lists do not
    become MCS reads merely because they sit under api/hc/.
    """
    if method == "GET" and route == "patients":
        ids = []
        for row in (result or {}).get("items") or ():
            project = _homecare_id(row.get("project_id"))
            if project is not None:
                ids.append(project)
        ids = list(dict.fromkeys(ids))
        return (None, ids) if ids else None
    if method == "GET" and route in ("patient", "sheet"):
        mcs = (result or {}).get("mcs") or {}
        ids = []
        project = _homecare_id(mcs.get("project_id"))
        # A linked room outside the current MCS scope carries no name, but the link itself
        # still tells the reader which MCS room belongs to this patient.
        if project is not None:
            ids.append(project)
        for row in (result or {}).get("candidates") or ():
            candidate = _homecare_id(row.get("project_id"))
            if candidate is not None:
                ids.append(candidate)
        if route == "patient":
            for row in (result or {}).get("history") or ():
                historical = _homecare_id(row.get("project_id"))
                if historical is not None:
                    ids.append(historical)
        ids = list(dict.fromkeys(ids))
        return ((ids[0] if len(ids) == 1 else None), ids) if ids else None
    if method == "GET" and route == "linked":
        values = parse_qs(query or "", max_num_fields=5).get("project") or []
        project = _homecare_id(values[0]) if len(values) == 1 else None
        return (project, [project]) if project is not None else None
    if method == "POST" and route in ("link", "unlink"):
        project = _homecare_id((body or {}).get("project")) if isinstance(body, dict) else None
        if project is not None:
            return project, [project]
    return None


def homecare_response(server, method, route, query=None, body=None):
    """The pharmacy records under api/hc/; a fresh connection per request keeps threads apart."""
    if server.homecare is None:
        raise ValueError("bad_request")
    registry = server.homecare_registry
    db = homecare_store.connect(server.homecare, registry.modules)
    try:
        if method == "GET":
            params = parse_qs(query, keep_blank_values=True, max_num_fields=5)
            params = {key: _one(params, key) for key in list(params)}
            return homecare_api.read(db, route, params, registry=registry,
                                     mcs_patients=lambda: mcs_patients(server.snapshot, server.allowed))
        return homecare_api.write(db, route, body, registry=registry, allowed=server.allowed,
                                  mcs_patients=lambda: mcs_patients(server.snapshot, server.allowed),
                                  route_settings=server.route_settings)
    finally:
        db.close()


def session_user(server, raw_cookie, login):
    """The active staff member this session cookie authenticates for this Tailscale login, or None.

    A Tailscale header alone never authenticates: the cookie must be a live server-side session
    whose registered login is this request's login."""
    if not raw_cookie:
        return None
    db = homecare_store.connect(server.homecare, server.homecare_registry.modules)
    try:
        return homecare_sessions.resolve(db, raw_cookie, login)
    finally:
        db.close()


def _session_cookie(header):
    """The session token of the Cookie header, never logged or echoed."""
    if not header:
        return None
    for part in header.split(";"):
        name, _, value = part.strip().partition("=")
        if name == SESSION_COOKIE and value:
            return value
    return None


class ChatServer(ThreadingHTTPServer):
    """Serves one launch: on this computer behind a per-launch capability URL, or resident behind
    ``tailscale serve`` (``tailnet_host``), where each request is a registered staff member's Tailscale login
    and every MCS read is first written to the access log under ``access_log_dir`` (the site's data directory)."""

    def __init__(self, snapshot, allowed, port=0, homecare=None, modules=("pharmacy",), route_settings=None,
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
        self.homecare = None if homecare is None else Path(homecare)
        self.homecare_registry = homecare_catalog.registry(modules)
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


class ChatHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        self.serve_peer = (self.server.tailnet_host is not None and _peer_uid(self.request) == 0)
        super().setup()

    # URLs contain a per-launch capability; never write them or clinical queries to logs.
    def log_message(self, *_args):
        pass

    def _send(self, status, data=b"", mime="text/plain; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self' '" + ENROLL_CSP_HASH + "'; "
                         "style-src 'self'; connect-src 'self'; img-src 'self'; "
                         "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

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
                self.user = session_user(self.server, _session_cookie(self.headers.get("Cookie")), self.login)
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

    def _denied(self, login, reason):
        """A security audit of a refused resident request: no patient data, only the fixed reason."""
        if getattr(self.server, "access_log_dir", None) is None:
            return
        try:
            access_log.record(self.server.access_log_dir, via="local_chat",
                              actor=f"tailscale:{login}" if login else "tailscale:unknown",
                              op="denied", kind=reason, outcome="denied")
        except (access_log.AccessLogError, OSError, ValueError):
            pass

    def _recorded(self, route, query, result=None, outcome="ok"):
        """Whether this MCS read may be answered: a resident read is first appended to the access log under the
        Tailscale login (no names, query text or bodies), and one that cannot be recorded is withheld."""
        if not self.server.tailnet_host:
            return True
        try:
            project, patients, searched = read_subject(route, query, result)
            access_log.record(self.server.access_log_dir, via="local_chat", actor=f"tailscale:{self.login}",
                              op="view", kind=route, project_id=project, patients=patients, outcome=outcome,
                              query=searched)
        except (access_log.AccessLogError, OSError, ValueError):
            return False
        return True

    def _json(self, status, data):
        self._send(status, json.dumps(data, ensure_ascii=False).encode(), "application/json")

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
            if self.server.tailnet_host and self.user is None:
                # pre-authentication the answer carries neither the CSRF token nor any record
                self._json(200, {"authenticated": False, "resident": True})
            else:
                self._json(200, {"csrf": self.server.csrf, "homecare": self.server.homecare is not None,
                                 "stamps": self._stamps_available(),
                                 "routes": self.server.route_settings is not None,
                                 "resident": bool(self.server.tailnet_host), "login": self.login,
                                 "user": self.user and {"staff_id": self.user["staff_id"], "name": self.user["name"]}})
        elif route == "api/hc/stamp-status":
            self._stamp_status(query)
        elif route == "api/ops/receipt":
            self._ops_receipt(query)
        elif route == "api/requests":
            self._requests_read(query)
        elif route.startswith("api/hc/"):
            self._homecare("GET", route[7:], query)
        elif route.startswith("api/"):
            self._mcs(route[4:], query)
        else:
            self._send(404)

    def _mcs(self, route, query):
        try:
            result = response(self.server.snapshot, self.server.allowed, route, query)
        except ValueError as exc:
            if str(exc) in {"snapshot_upgrade_required", "published_snapshot_required"}:
                self._send(503, b'{"error":"snapshot_unavailable"}', "application/json")
                return
            code = str(exc)
            # Only fixed, non-clinical codes reach the browser.
            code = code if code in {"cursor_scope_or_generation_changed", "project_not_allowed",
                                    "bad_search_filter", "search_cursor_invalid",
                                    "search_query_empty"} else "bad_request"
            if code == "project_not_allowed":
                # A refused room is worth a record too; the refusal itself never depends on it.
                self._recorded(route, query, outcome=code)
            self._json(400, {"error": code})
        except ProviderSettingsUnreadable:
            # The settings file exists but cannot be read: not the same as "not configured".
            self._send(503, b'{"error":"config_unreadable"}', "application/json")
        except (OSError, sqlite3.Error):
            self._send(503, b'{"error":"snapshot_unavailable"}', "application/json")
        else:
            # The catalogue routes carry no patient record.
            if route in ("sections", "drugs") or self._recorded(route, query, result):
                self._json(200, result)
            else:
                self._send(503, b'{"error":"access_log_unavailable"}', "application/json")

    def do_POST(self):
        found = self._route(write=True)
        if found is None:
            return
        route, _query = found
        length = self.headers.get("Content-Length", "")
        if route in ("api/ops/request.preview", "api/ops/request.confirm"):
            if not length.isdigit():
                self._send(411)
                return
            if int(length) > MAX_BODY:
                self._send(413)
                return
            try:
                ops_body = json.loads(self.rfile.read(int(length)) or b"null")
            except (ValueError, RecursionError):
                self._json(400, {"error": "bad_request"})
                return
            if route == "api/ops/request.preview":
                self._ops_preview(ops_body)
            else:
                self._ops_confirm(ops_body)
            return
        if not route.startswith("api/hc/") or not length.isdigit():
            self._send(404 if not route.startswith("api/hc/") else 411)
            return
        if int(length) > MAX_BODY:
            self._send(413)
            return
        try:
            body = json.loads(self.rfile.read(int(length)) or b"null")
        except (ValueError, RecursionError):
            self._json(400, {"error": "bad_request"})
            return
        if route == "api/hc/enroll" and self.server.tailnet_host:
            # Pre-authentication by design: the single-use token is the authority here, so
            # no CSRF token exists yet.  Success sets the session cookie and nothing else.
            self._enroll(body)
            return
        if route == "api/hc/stamp":
            self._stamp_local(body)
            return
        if self.headers.get("Content-Type") != "application/json" or not hmac.compare_digest(
                self.headers.get("X-MCS-CSRF", "").encode(), self.server.csrf.encode()):
            self._send(403)
            return
        if self.server.tailnet_host and isinstance(body, dict):
            # Who writes is the authenticated staff member, never what the page says.
            body = {**body, "actor": self.user and self.user["staff_id"]}
            if route == "api/hc/session.signout":
                # the token being revoked is the one this request was authenticated with,
                # never one the page supplies — the cookie is HttpOnly for a reason
                body["session"] = _session_cookie(self.headers.get("Cookie"))
        self._homecare("POST", route[7:], body=body)


    # ---- human-approval command operations (#466/#467) -------------------------------

    def _ops_gate(self, write=False):
        """None when a resident authenticated staff member may use the operations API,
        else the HTTP status to answer.  Normal launches do not carry the API at all
        (404 — nothing to probe); the inbox must be explicitly wired."""
        if not self.server.tailnet_host:
            return 404
        if self.user is None or self.server.command_inbox is None \
                or not self.server.command_inbox.is_dir():
            return 403
        if write:
            if self.headers.get("Content-Type") != "application/json" or not hmac.compare_digest(
                    self.headers.get("X-MCS-CSRF", "").encode(), self.server.csrf.encode()):
                return 403
        return None

    def _ops_preview(self, body):
        denied = self._ops_gate(write=True)
        if denied:
            self._send(denied)
            return
        import mcs_view
        import request_build
        if not isinstance(body, dict) or "actor" in body:
            # the actor is always the authenticated staff member, resolved server-side
            self._json(400, {"error": "bad_request"})
            return
        action = body.get("action")
        create_keys = {"action", "project_id", "source_message_id", "title",
                       "assignee", "due_date", "reason", "loop_artifact_id", "loop_match_confirmed"}
        update_keys = {"action", "project_id", "request_id", "patch", "expected_revision",
                       "expected_source_hash", "reason", "loop_artifact_id", "loop_match_confirmed"}
        allowed_keys = create_keys if action == "create" else update_keys if action == "update" else None
        if allowed_keys is None or not set(body) <= allowed_keys:
            self._json(400, {"error": "bad_request"})
            return
        error = self._ops_project(body.get("project_id"))
        if error is None:
            error = request_build.reason_error(body)
        if error is None and action == "create" \
                and (type(body.get("source_message_id")) is not int or body["source_message_id"] <= 0):
            error = "bad_source_message_id"
        if error is None and action == "update" \
                and (type(body.get("request_id")) is not int or body["request_id"] <= 0):
            error = "bad_request_id"
        if error is not None:
            self._json(400, {"error": error})
            return
        project_id = body["project_id"]
        actor = f"homecare:{self.user['staff_id']}"
        view = None
        try:
            try:
                view = mcs_view.View(self.server.snapshot)
                if action == "create":
                    source = request_build.source_row(view, project_id, body["source_message_id"])
                    ref, candidate, loop_error = request_build.loop_ref(
                        body, view, project_id, body["source_message_id"])
                    if loop_error:
                        self._json(400, {"error": loop_error})
                        return
                    payload = request_build.new_command(
                        actor, body, project_id, "request.create",
                        source_hash=source["content_hash"], loop_ref_value=ref)
                else:
                    current = request_build.current_request(view, project_id, body["request_id"])
                    if ("expected_revision" in body
                            and body["expected_revision"] != current["revision"]):
                        self._json(400, {"error": "revision_conflict"})
                        return
                    if ("expected_source_hash" in body
                            and body["expected_source_hash"] != current["current_source_hash"]):
                        self._json(400, {"error": "source_changed"})
                        return
                    ref, candidate, loop_error = request_build.loop_ref(
                        body, view, project_id, current["source_message_id"])
                    if loop_error:
                        self._json(400, {"error": loop_error})
                        return
                    payload = request_build.new_command(
                        actor, body, project_id, "request.update",
                        source_hash=current["current_source_hash"],
                        revision=current["revision"], loop_ref_value=ref)
            except ValueError as exc:
                self._json(400, {"error": str(exc) if str(exc).isascii() and str(exc).isidentifier()
                                 else "bad_request"})
                return
            except (OSError, sqlite3.Error):
                self._json(503, {"error": "snapshot_unavailable"})
                return
        finally:
            if view is not None:
                view.close()
        from mcs_util import payload_hash
        answer = {"operation": "request", "phase": "preview", "payload": payload,
                  "payload_hash": payload_hash(payload)}
        if payload.get("loop_ref") is not None and candidate is not None:
            answer["loop_candidate"] = candidate
        self._json(200, answer)

    def _ops_confirm(self, body):
        denied = self._ops_gate(write=True)
        if denied:
            self._send(denied)
            return
        import access_log as access_log_module
        import mcs_requests
        import mcs_view
        import request_build
        if not isinstance(body, dict) or set(body) != {"payload", "payload_hash"} \
                or not isinstance(body["payload"], dict):
            self._json(400, {"error": "bad_confirmation"})
            return
        payload = body["payload"]
        from mcs_util import payload_hash, valid_hash
        supplied = body["payload_hash"]
        if not valid_hash(supplied) or payload_hash(payload) != supplied:
            self._json(400, {"error": "payload_hash_mismatch"})
            return
        if payload.get("cmd") not in ("request.create", "request.update"):
            self._json(400, {"error": "invalid_command"})
            return
        if payload.get("actor") != f"homecare:{self.user['staff_id']}":
            self._json(400, {"error": "actor_mismatch"})
            return
        if mcs_requests.validate(payload):
            self._json(400, {"error": "invalid_command"})
            return
        error = self._ops_project(payload.get("project_id"))
        if error is not None:
            self._json(400, {"error": error})
            return
        view = None
        try:
            try:
                view = mcs_view.View(self.server.snapshot)
                state_error = request_build.verify_request_state(payload, view, payload["project_id"])
            except (OSError, sqlite3.Error):
                self._json(503, {"error": "snapshot_unavailable"})
                return
        finally:
            if view is not None:
                view.close()
        if state_error:
            self._json(409, {"error": state_error})
            return
        # The operation is first a fact in the access log; an operation that cannot be
        # recorded is never enqueued.  No title, reason or body — kind and project only.
        try:
            access_log_module.record(self.server.access_log_dir, via="local_chat",
                                     actor=f"tailscale:{self.login}",
                                     op="command", kind=payload["cmd"],
                                     project_id=payload.get("project_id"), outcome="submit")
        except (access_log_module.AccessLogError, OSError, ValueError):
            self._json(503, {"error": "access_log_unavailable"})
            return
        try:
            receipt = mcs_requests.enqueue(payload, str(self.server.command_inbox))
        except (OSError, ValueError):
            try:
                access_log_module.record(self.server.access_log_dir, via="local_chat",
                                         actor=f"tailscale:{self.login}",
                                         op="command", kind=payload["cmd"],
                                         project_id=payload.get("project_id"), outcome="enqueue_failed")
            except (access_log_module.AccessLogError, OSError, ValueError):
                pass
            self._json(503, {"error": "enqueue_failed"})
            return
        self._json(200, {"operation": "request", "phase": "confirm", "receipt": receipt})

    def _ops_project(self, project_id):
        """None when project_id is an authorized positive int, else the fixed error."""
        if type(project_id) is not int or project_id <= 0:
            return "bad_request"
        if self.server.allowed is not None and project_id not in self.server.allowed:
            return "project_not_allowed"
        return None

    def _ops_receipt(self, query):
        """The authoritative outcome of one enqueued command, from the live ledger only."""
        denied = self._ops_gate()
        if denied or self.server.live_ledger is None:
            self._send(denied or 404)
            return
        from urllib.parse import parse_qs
        parts = parse_qs(query)
        command_id = (parts.get("command_id") or [""])[0]
        digest = (parts.get("payload_hash") or [""])[0]
        import request_build
        result = request_build.lookup_command_receipt(self.server.live_ledger, command_id, digest)
        # A result query is a view under the compliance contract: it is answered only
        # once the access log has it, and never when the log cannot be written.
        try:
            access_log.record(self.server.access_log_dir, via="local_chat", actor=f"tailscale:{self.login}",
                              op="view", kind="ops_receipt", outcome="ok")
        except (access_log.AccessLogError, OSError, ValueError):
            self._json(503, {"error": "access_log_unavailable"})
            return
        self._json(200, {"receipt": result})

    def _requests_read(self, query):
        """The requests read model for one authorized project — resident sessions only,
        recorded in the access log like every other patient-scoped read."""
        if not self.server.tailnet_host or self.user is None:
            self._send(404)
            return
        from urllib.parse import parse_qs
        parts = parse_qs(query)
        try:
            project = int((parts.get("project") or [""])[0])
        except ValueError:
            project = 0
        error = self._ops_project(project)
        if error is not None:
            self._json(400, {"error": error})
            return
        status = (parts.get("status") or [None])[0] or None
        cursor = (parts.get("cursor") or [None])[0] or None
        import mcs_view
        view = None
        try:
            try:
                view = mcs_view.View(self.server.snapshot)
                result = view.read("requests", project=project, status=status, cursor=cursor)
            except ValueError as exc:
                self._json(400, {"error": str(exc) if str(exc).isascii() and str(exc).isidentifier()
                                 else "bad_request"})
                return
            except (OSError, sqlite3.Error):
                self._json(503, {"error": "snapshot_unavailable"})
                return
        finally:
            if view is not None:
                view.close()
        try:
            access_log.record(self.server.access_log_dir, via="local_chat", actor=f"tailscale:{self.login}",
                              op="view", kind="requests", project_id=project, outcome="ok")
        except (access_log.AccessLogError, OSError, ValueError):
            self._json(503, {"error": "access_log_unavailable"})
            return
        self._json(200, result)

    def _stamps_available(self):
        """``True`` when this staff member may send stamps, or the fixed reason the buttons
        stay disabled: the intake unwired, or the operator not registered."""
        if self.server.cmd_int is None or not self.server.cmd_int.is_dir():
            return "intake_unavailable"
        if self.user is None:
            return True      # local capability mode decides nothing here — there is no staff actor
        import mcs_util
        try:
            cfg = mcs_util.load_config(mcs_util.CONF_PATH)
        except Exception:
            # An unreadable or inconsistent configuration must never cost the session answer
            # itself — the screen depends on it.  Stamps simply stay disabled.
            return "intake_unavailable"
        import stamp_write
        actor = f"homecare:{self.user['staff_id']}"
        problem = stamp_write.local_send_problem(cfg, actor)
        if problem == "unavailable":
            # a configuration that parses to nothing is a read failure here, not a choice
            return "intake_unavailable"
        return problem if problem else True


    def _stamp_status(self, query):
        """The recorded outcome of one queued local stamp operation.

        The receipt file under cmd_results is the same publication the chat transports
        consume; reading it never interferes.  ``queued`` is the absence of a result —
        the intake file may still wait for its drain.  Answers are one of
        送信確認済み (confirmed) / 結果不明 (unknown) / 拒否 (rejected) / queued."""
        import re as _re
        if self.user is None and self.server.tailnet_host:
            self._send(403)
            return
        match = _re.fullmatch(r"id=([0-9a-fA-F-]{36})", query or "")
        if match is None:
            self._json(400, {"error": "bad_request"})
            return
        import uuid as _uuid
        try:
            command_id = str(_uuid.UUID(match.group(1)))
        except ValueError:
            self._json(400, {"error": "bad_request"})
            return
        if self.server.cmd_int is None:
            self._json(200, {"state": "unknown"})
            return
        results = self.server.cmd_int.parent / "cmd_results"
        try:
            raw = (results / (command_id + ".json")).read_bytes()
        except OSError:
            self._json(200, {"state": "queued"})
            return
        try:
            receipt = json.loads(raw)
        except ValueError:
            self._json(200, {"state": "unknown"})
            return
        state = receipt.get("stamp_state")
        if state in ("confirmed", "rejected", "queued"):
            answer = state
        elif receipt.get("outcome") == "rejected":
            answer = "rejected"
        else:
            answer = "unknown"
        out = {"state": answer}
        if answer == "rejected":
            error = receipt.get("stamp_error") if isinstance(receipt.get("stamp_error"), str) else receipt.get("error")
            if isinstance(error, str):
                out["error"] = error
        self._json(200, out)

    def _stamp_local(self, body):
        """Queue one stamp operation an authenticated staff member approved on the resident screen.

        The browser names only the target, the operation and its reason.  The actor is the
        session's staff member, the account the configured execution account, and the evidence
        (source hash, own-stamp observation) is read on the server from the snapshot — never
        from what the page sends.  The answer is the queued state, never a sent one."""
        if not self.server.tailnet_host or self.user is None:
            self._send(403)
            return
        if self.headers.get("Content-Type") != "application/json" or not hmac.compare_digest(
                self.headers.get("X-MCS-CSRF", "").encode(), self.server.csrf.encode()):
            self._send(403)
            return
        if self.server.cmd_int is None or not self.server.cmd_int.is_dir():
            self._json(503, {"error": "stamp_unavailable"})
            return
        if not isinstance(body, dict) or body.keys() - {"project_id", "message_id", "op", "reaction_type", "reason"}:
            self._json(400, {"error": "bad_request"})
            return
        import mcs_util
        try:
            cfg = mcs_util.load_config(mcs_util.CONF_PATH)
        except ProviderSettingsUnreadable:
            self._send(503, b'{"error":"config_unreadable"}', "application/json")
            return
        except (OSError, ValueError):
            cfg = {}
        import mcs_account
        import stamp_contract
        import stamp_write
        account = mcs_account.account_user_id(cfg) if isinstance(cfg, dict) else None
        actor = f"homecare:{self.user['staff_id']}"
        if account is None or not stamp_write.enabled_local(cfg, actor):
            self._json(403, {"error": "stamp_not_allowed"})
            return
        pid, mid, op = body.get("project_id"), body.get("message_id"), body.get("op")
        kind = body.get("reaction_type")
        reason = body.get("reason")
        if (type(pid) is not int or pid <= 0 or type(mid) is not int or mid <= 0
                or op not in ("add", "cancel") or op == "add" and kind not in stamp_contract.REACTION_LABELS
                or not isinstance(reason, str) or not reason.strip() or len(reason) > 200):
            self._json(400, {"error": "bad_request"})
            return
        try:
            snap = sqlite3.connect(f"file:{self.server.snapshot}?mode=ro", uri=True)
            snap.row_factory = sqlite3.Row
            try:
                row = snap.execute("SELECT project_id, content_hash, body_state FROM messages WHERE message_id=?",
                                   (mid,)).fetchone()
                patient = snap.execute("SELECT is_archived FROM patients WHERE project_id=?", (pid,)).fetchone()
                if (row is None or row["project_id"] != pid or patient is None or patient["is_archived"]
                        or self.server.allowed is not None and pid not in self.server.allowed):
                    self._json(400, {"error": "stamp_target_invalid"})
                    return
                if row["body_state"] != "full" or not isinstance(row["content_hash"], str) \
                        or len(row["content_hash"]) != 64:
                    self._json(400, {"error": "stamp_target_invalid"})
                    return
                own, error = stamp_write._live_post_state(snap, {"project_id": pid, "message_id": mid})
                if error is not None or own["state"] != "observed":
                    self._json(400, {"error": error or "stamp_observation_required"})
                    return
                if op == "cancel" and own["type"] is None:
                    self._json(400, {"error": "stamp_own_changed"})
                    return
                import uuid
                now = time.time()
                req = {"version": 1, "cmd": "ops.mcs_reaction_local",
                       "command_id": str(uuid.uuid4()), "actor": actor, "human_confirmed": True,
                       "project_id": pid, "message_id": mid, "mcs_user_id": account,
                       "source_hash": row["content_hash"], "reason": reason.strip(), "op": op,
                       "confirmed_at": now,
                       "expected_own": {"type": own["type"], "observed_at": own["observed_at"] or now}}
                if op == "add":
                    req["reaction_type"] = kind
                import operation_contract
                common = {"version", "cmd", "command_id", "actor", "human_confirmed", "project_id"}
                invalid = operation_contract.validate_ops(req, common)
                if invalid:
                    self._json(400, {"error": invalid})
                    return
            finally:
                snap.close()
        except (OSError, sqlite3.Error):
            self._send(503, b'{"error":"snapshot_unavailable"}', "application/json")
            return
        try:
            access_log.record(self.server.access_log_dir, via="local_chat", actor=f"tailscale:{self.login}",
                              op="stamp", kind="ops.mcs_reaction_local", project_id=pid, outcome="submit")
        except (access_log.AccessLogError, OSError, ValueError):
            self._json(503, {"error": "access_log_unavailable"})
            return
        import notify_spool
        try:
            notify_spool.publish_file(str(self.server.cmd_int), req["command_id"] + ".json",
                                      json.dumps(req, ensure_ascii=False).encode())
        except OSError:
            try:
                access_log.record(self.server.access_log_dir, via="local_chat", actor=f"tailscale:{self.login}",
                                  op="stamp", kind="ops.mcs_reaction_local", project_id=pid, outcome="enqueue_failed")
            except (access_log.AccessLogError, OSError, ValueError):
                pass
            self._json(503, {"error": "stamp_unavailable"})
            return
        self._json(200, {"outcome": "queued", "command_id": req["command_id"]})

    def _enroll(self, body):
        if not isinstance(body, dict) or not isinstance(body.get("token"), str):
            self._json(400, {"error": "bad_request"})
            return
        db = homecare_store.connect(self.server.homecare, self.server.homecare_registry.modules)
        try:
            try:
                session, staff = homecare_sessions.redeem(
                    db, body["token"], self.login, registry=self.server.homecare_registry,
                    name=body.get("name"))
            except ValueError as exc:
                self._denied(self.login, "enrollment_failed")
                self._json(403, {"error": str(exc)})
                return
        except (OSError, sqlite3.Error):
            self._send(503, b'{"error":"storage_unavailable"}', "application/json")
            return
        finally:
            db.close()
        cookie = (f"{SESSION_COOKIE}={session}; HttpOnly; Secure; SameSite=Strict; Path=/")
        payload = json.dumps({"ok": True, "user": {"staff_id": staff["staff_id"], "name": staff["name"]}},
                             ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _homecare(self, method, route, query=None, body=None):
        pre_recorded = False
        if method == "POST" and route in ("link", "unlink"):
            # The write validates against MCS rooms before it mutates the ledger.  Record
            # that access before the mutation: if the log is unavailable nothing is written.
            subject = homecare_mcs_subject(method, route, query, body, None)
            if subject is not None:
                project, patients = subject
                outcome = ("project_not_allowed" if self.server.allowed is not None and project not in self.server.allowed
                           else "submit")
                pre_recorded = self._record_homecare_subject(method, route, project, patients, outcome)
                if not pre_recorded:
                    self._send(503, b'{"error":"access_log_unavailable"}', "application/json")
                    return
        try:
            result = homecare_response(self.server, method, route, query, body)
        except homecare_store.Conflict as exc:
            self._json(409, homecare_api.error_body(exc))
        except ValueError as exc:
            self._json(400, homecare_api.error_body(exc))
        except (OSError, sqlite3.Error):
            self._send(503, b'{"error":"storage_unavailable"}', "application/json")
        else:
            if pre_recorded or self._homecare_recorded(method, route, query, body, result):
                self._json(200, result)
            else:
                self._send(503, b'{"error":"access_log_unavailable"}', "application/json")

    def _homecare_recorded(self, method, route, query, body, result):
        """Whether a home-care answer involving MCS rooms may be returned."""
        subject = homecare_mcs_subject(method, route, query, body, result)
        if subject is None:
            return True
        project, patients = subject
        return self._record_homecare_subject(method, route, project, patients, "ok")

    def _record_homecare_subject(self, method, route, project, patients, outcome):
        if not self.server.tailnet_host:
            return True
        try:
            access_log.record(self.server.access_log_dir, via="local_chat", actor=f"tailscale:{self.login}",
                              op="view" if method == "GET" else "command", kind="homecare." + route,
                              project_id=project, patients=patients, outcome=outcome)
        except (access_log.AccessLogError, OSError, ValueError):
            return False
        return True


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
    return argv + (["--route-settings", remote["route_settings"]] if "route_settings" in remote else [])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv == ["--resident"]:
        # The LaunchAgent form: every setting comes from config.json, so the agent's plist stays fixed.
        import mcs_util
        cfg = mcs_util.load_config_checked()
        try:
            argv = resident_argv(cfg or {}, mcs_util.HOME)
        except ValueError:
            sys.exit("remote_access is not configured; run `mcs setup remote` first. No server started.")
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
                        help="Occupation module to enable with --homecare-db; repeatable (default: pharmacy)")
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
        parser.error("--access-log-dir, --socket and --cmd-int are for --tailnet-host")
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
    try:
        server = ChatServer(args.snapshot, args.project, args.port, homecare=args.homecare_db,
                            modules=args.homecare_module or ("pharmacy",), route_settings=routes,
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

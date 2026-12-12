"""ローカルチャットの在宅記録 API（api/hc/）と職員セッションを扱い、MCS 患者に触れる応答を閲覧記録へ残す。"""
import functools
import json
import sqlite3
from urllib.parse import parse_qs

from mcs_view import View
import homecare_api
import homecare_outputs
import homecare_sessions
import homecare_store
import followup_items
import local_chat_view

# The __Host- prefix makes browsers refuse this name from any other host of the tailnet (ts.net names are
# same-site), so a sibling device cannot plant a value that shadows the real session.
SESSION_COOKIE = "__Host-mcs_staff_session"
# Sessions issued before the prefix stay valid until they expire; the prefixed name always wins.
LEGACY_SESSION_COOKIE = "mcs_staff_session"


def one_param(params, name, default=None):
    """The single value of ``name`` popped from parsed query ``params``; a repeated name is refused."""
    values = params.pop(name, [default])
    if len(values) != 1:
        raise ValueError("bad_arguments")
    return values[0]


def mcs_patients(snapshot, allowed):
    view = View(snapshot)
    try:
        return local_chat_view.patient_names(view, allowed)
    finally:
        view.close()


def mcs_activity(snapshot, allowed, project_ids=None):
    """Metadata-only recent posting activity of the requested in-scope MCS rooms, never post bodies."""
    view = View(snapshot)
    try:
        since = view.meta["generated_at"] - 30 * 86400
        requested = None if project_ids is None else {project for project in project_ids if type(project) is int}
        rows = view.db.execute(
            "SELECT project_id,patient_name,project_type,fetch_state,history_floor FROM patients ORDER BY project_id").fetchall()
        visible = [dict(row) for row in rows
                   if (allowed is None or row["project_id"] in allowed)
                   and (requested is None or row["project_id"] in requested)]
        projects = {row["project_id"] for row in visible}
        activity = {row["project_id"]: {**row, "posts": 0, "professions": [], "window_days": 30}
                    for row in visible}
        if not projects:
            return []
        marks = ",".join("?" for _ in projects)
        count_params = [since, view.meta["generated_at"], *sorted(projects)]
        counts = {row["project_id"]: row["posts"] for row in view.db.execute(
            "SELECT project_id,COUNT(*) AS posts FROM messages WHERE posted_at_ts>=? AND posted_at_ts<? "
            "AND body_state IS NOT 'deleted' AND project_id IN (" + marks + ") GROUP BY project_id",
            count_params)}
        professions = {}
        for row in view.db.execute(
                "SELECT project_id,profession FROM messages WHERE posted_at_ts>=? AND posted_at_ts<? "
                "AND body_state IS NOT 'deleted' AND project_id IN (" + marks + ") GROUP BY project_id,profession",
                count_params):
            if row["project_id"] not in projects:
                continue
            profession = " ".join(str(row["profession"] or "").split())
            if profession:
                professions.setdefault(row["project_id"], set()).add(profession)
        for project_id, row in activity.items():
            row["posts"] = counts.get(project_id, 0)
            row["professions"] = sorted(professions.get(project_id, ()))
        return list(activity.values())
    finally:
        view.close()


def identity_candidates(snapshot):
    """Observed external staff ids the administrator may copy into a verified identity."""
    view = View(snapshot)
    try:
        import homecare_identities
        import self_identity
        found = {}

        def add(kind, external_id, label, source):
            external = str(external_id or "").strip()
            if not external:
                return
            key = (kind, external)
            row = found.setdefault(key, {"kind": kind, "external_id": external, "label": None, "sources": set()})
            if label and not row["label"]:
                row["label"] = label
            row["sources"].add(source)

        for member in self_identity.latest_station_staff(view.db):
            sender = self_identity.normalize_sender_id(member.get("staff_id"))
            if sender is None:
                continue
            name = " ".join(str(member.get("name") or "").split())
            station = " ".join(str(member.get("station") or "").split())
            label = name + (f"（{station}）" if station else "")
            add("mcs_sender", sender, label or None, "mcs_roster")

        actors = set()
        for row in view.db.execute(
                "SELECT actor FROM notification_acknowledgements WHERE withdrawn_at IS NULL "
                "UNION SELECT owner FROM notification_triage WHERE owner IS NOT NULL "
                "UNION SELECT last_actor FROM notification_triage WHERE last_actor IS NOT NULL"):
            actors.add(row[0])
        for actor in actors:
            key = homecare_identities.actor_key(actor)
            if key is not None:
                add(key[0], key[1], None, "chat_observed")

        return [{**row, "sources": sorted(row["sources"])}
                for row in sorted(found.values(), key=lambda item: (item["kind"], item["external_id"]))]
    finally:
        view.close()




def identity_candidates_for(db, snapshot, actor):
    """Identity candidates for a resident administrator, or for the trusted local operator."""
    if actor is not None:
        row = db.execute("SELECT staff_id FROM staff WHERE staff_id=? AND active=1 AND admin=1", (actor,)).fetchone()
        if row is None:
            raise ValueError("admin_required")
    return identity_candidates(snapshot)


def followup_item_ids(snapshot, allowed, item_ids):
    """The listed follow-up item ids that the snapshot holds inside the launch scope."""
    view = View(snapshot)
    try:
        return followup_items.item_projects(view, allowed, item_ids)
    finally:
        view.close()


def _homecare_id(value):
    """The same positive-id interpretation as the ledger routes, or None."""
    from homecare_records import record_id
    try:
        return record_id(value)
    except (TypeError, ValueError):
        return None


def _ids(rows):
    projects = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        value = row.get("project_id")
        project = _homecare_id(value if value is not None else row.get("project"))
        if project is not None:
            projects.append(project)
    return projects


def mcs_subject(method, route, query, body, result):
    """``(project, patient ids)`` whose MCS room data a home-care answer used, or None.

    Only the routes that resolve MCS rooms are recorded here; pure ledger lists do not
    become MCS reads merely because they sit under api/hc/.
    """
    result = result or {}
    if method == "GET" and route == "patients":
        ids = list(dict.fromkeys(_ids(result.get("items"))))
        return (None, ids) if ids else None
    if method == "GET" and route == "participation":
        ids = [project for project in result.get("projects") or () if _homecare_id(project) is not None]
        return (None, ids) if ids else None
    if method == "GET" and route in ("patient", "sheet"):
        # A linked room outside the current MCS scope carries no name, but the link itself
        # still tells the reader which MCS room belongs to this patient.
        ids = _ids([result.get("mcs") or {}]) + _ids(result.get("candidates"))
        if route == "patient":
            ids += _ids(result.get("history"))
        ids = list(dict.fromkeys(ids))
        return ((ids[0] if len(ids) == 1 else None), ids) if ids else None
    if method == "GET" and route == "scope":
        # The resolved MCS rooms of a scope are named in the answer, like a patient list.
        ids = [project for project in result.get("projects") or () if _homecare_id(project) is not None]
        return (None, ids) if ids else None
    if method == "GET" and route == "mcs-context":
        ids = [_homecare_id(project) for project in (result.get("projects") or {})]
        ids = [project for project in ids if project is not None]
        return (None, ids) if ids else None
    if method == "GET" and route == "linked":
        values = parse_qs(query or "", max_num_fields=5).get("project") or []
        project = _homecare_id(values[0]) if len(values) == 1 else None
        return (project, [project]) if project is not None else None
    if method == "GET" and route == "link-candidates":
        ids = _ids(result.get("rooms"))
        for row in result.get("patients") or ():
            ids += _ids(row.get("candidates"))
        ids = list(dict.fromkeys(ids))
        return (None, ids) if ids else None
    if method == "POST" and route in ("link", "unlink"):
        project = _homecare_id((body or {}).get("project")) if isinstance(body, dict) else None
        return (project, [project]) if project is not None else None
    if method == "POST" and route == "link.bulk":
        # Every row names its own room; a top-level project is not what the write links.
        rows = (body or {}).get("rows") if isinstance(body, dict) else None
        ids = list(dict.fromkeys(_ids(rows if isinstance(rows, list) else ())))
        return (None, ids) if ids else None
    return None


def answer(server, method, route, query=None, body=None, *, actor=None):
    """The pharmacy records under api/hc/; a fresh connection per request keeps threads apart.

    ``actor`` is the authenticated staff member of a resident-mode read: it replaces whatever the page sent."""
    if server.homecare is None:
        raise ValueError("bad_request")
    registry = server.homecare_registry
    db = homecare_store.connect(server.homecare, registry.modules)
    items = functools.partial(followup_item_ids, server.snapshot, server.allowed)
    try:
        if method == "GET":
            params = parse_qs(query, keep_blank_values=True, max_num_fields=5)
            params = {key: one_param(params, key) for key in list(params)}
            if actor is not None:
                params["actor"] = str(actor)
            return homecare_api.read(db, route, params, registry=registry,
                                     mcs_patients=lambda: mcs_patients(server.snapshot, server.allowed),
                                     identity_candidates=lambda: identity_candidates_for(db, server.snapshot, actor),
                                     followup_items=items,
                                     mcs_activity=lambda project_ids=None: mcs_activity(server.snapshot, server.allowed, project_ids))
        return homecare_api.write(db, route, body, registry=registry, allowed=server.allowed,
                                  mcs_patients=lambda: mcs_patients(server.snapshot, server.allowed),
                                  route_settings=server.route_settings, followup_items=items)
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


def session_cookie(header):
    """The session token of the Cookie header, never logged or echoed."""
    if not header:
        return None
    found = {}
    for part in header.split(";"):
        name, _, value = part.strip().partition("=")
        if value:
            found.setdefault(name, value)
    return found.get(SESSION_COOKIE) or found.get(LEGACY_SESSION_COOKIE)


def enroll(handler, body):
    """Redeem a single-use enrollment token and set the staff session cookie."""
    if not isinstance(body, dict) or not isinstance(body.get("token"), str):
        handler._error(400, "bad_request")
        return
    server = handler.server
    db = homecare_store.connect(server.homecare, server.homecare_registry.modules)
    try:
        try:
            session, staff = homecare_sessions.redeem(
                db, body["token"], handler.login, registry=server.homecare_registry, name=body.get("name"))
        except ValueError as exc:
            handler._denied(handler.login, "enrollment_failed")
            handler._error(403, str(exc))
            return
    except (OSError, sqlite3.Error):
        handler._error(503, "storage_unavailable")
        return
    finally:
        db.close()
    cookie = f"{SESSION_COOKIE}={session}; HttpOnly; Secure; SameSite=Strict; Path=/"
    # Through the shared sender: the one answer that sets the session carries no-store and the page policy too.
    payload = json.dumps({"ok": True, "user": {"staff_id": staff["staff_id"], "name": staff["name"]}},
                         ensure_ascii=False).encode()
    handler._send(200, payload, "application/json", (("Set-Cookie", cookie),))


def _record(handler, method, route, subject, outcome):
    """Whether the MCS rooms of ``subject`` were recorded (always true outside resident mode)."""
    if subject is None or not handler.server.tailnet_host:
        return True
    project, patients = subject
    return handler._audit("view" if method == "GET" else "command", "homecare." + route,
                          project_id=project, patients=patients, outcome=outcome)


def _failed(handler, method, route, subject, outcome):
    """Close a recorded submission whose write did not happen, like request.confirm's enqueue_failed."""
    if subject is not None:
        _record(handler, method, route, subject, outcome)


def handle(handler, method, route, query=None, body=None):
    """Answer one api/hc/ request; answers that used MCS rooms are recorded before they are returned."""
    allowed = handler.server.allowed
    subject = None
    if method == "POST" and route in ("link", "unlink", "link.bulk"):
        # The write validates against MCS rooms before it mutates the ledger.  Record
        # that access before the mutation: if the log is unavailable nothing is written.
        subject = mcs_subject(method, route, query, body, None)
        if subject is not None:
            outcome = ("project_not_allowed" if allowed is not None
                       and any(project not in allowed for project in subject[1]) else "submit")
            if not _record(handler, method, route, subject, outcome):
                handler._error(503, "access_log_unavailable")
                return
    pre_recorded = subject is not None
    try:
        # Who reads is the authenticated staff member, never what the page says (POST bodies are set by the caller).
        reader = handler.user["staff_id"] if method == "GET" and handler.server.tailnet_host and handler.user else None
        result = answer(handler.server, method, route, query, body, actor=reader)
    except homecare_store.Conflict as exc:
        _failed(handler, method, route, subject, "conflict")
        handler._json(409, homecare_api.error_body(exc))
    except ValueError as exc:
        _failed(handler, method, route, subject, "rejected")
        handler._json(400, homecare_api.error_body(exc))
    except OverflowError:
        # An id beyond SQLite's integer range names no record.
        _failed(handler, method, route, subject, "rejected")
        handler._error(400, "bad_request")
    except (OSError, sqlite3.Error):
        _failed(handler, method, route, subject, "storage_unavailable")
        handler._error(503, "storage_unavailable")
    else:
        if pre_recorded or _record(handler, method, route, mcs_subject(method, route, query, body, result), "ok"):
            if isinstance(result, homecare_outputs.OutputPayload):
                handler._send(200, result.data, result.mime, result.headers)
            else:
                handler._json(200, result)
        else:
            handler._error(503, "access_log_unavailable")

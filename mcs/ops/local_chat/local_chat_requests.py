"""常駐画面の依頼操作（人承認の preview・confirm・受領確認）と依頼一覧の閲覧を、認証済み職員だけに提供する。"""
import sqlite3
from urllib.parse import parse_qs

import mcs_requests
import request_build
from mcs_util import payload_hash, positive, valid_hash

CREATE_KEYS = frozenset({"action", "project_id", "source_message_id", "title", "assignee", "due_date", "reason",
                         "loop_artifact_id", "loop_match_confirmed"})
UPDATE_KEYS = frozenset({"action", "project_id", "request_id", "patch", "expected_revision", "expected_source_hash",
                         "reason", "loop_artifact_id", "loop_match_confirmed"})


def fixed_code(exc):
    """The error code of ``exc`` when it is a plain identifier, else ``bad_request``: no free text reaches the page."""
    code = str(exc)
    return code if code.isascii() and code.isidentifier() else "bad_request"


def project_error(server, project_id):
    """None when project_id is an authorized positive int, else the fixed error."""
    if not positive(project_id):
        return "bad_request"
    if server.allowed is not None and project_id not in server.allowed:
        return "project_not_allowed"
    return None


def _gate(handler, write=False):
    """None when a resident authenticated staff member may use the operations API,
    else the HTTP status to answer.  Normal launches do not carry the API at all
    (404 — nothing to probe); the inbox must be explicitly wired."""
    server = handler.server
    if not server.tailnet_host:
        return 404
    if handler.user is None or server.command_inbox is None or not server.command_inbox.is_dir():
        return 403
    if write and not handler._csrf_ok():
        return 403
    return None


def _actor(handler):
    return f"homecare:{handler.user['staff_id']}"


def _input_error(handler, body):
    """The fixed error of a preview request, or None when its shape is acceptable."""
    if not isinstance(body, dict) or "actor" in body:
        # the actor is always the authenticated staff member, resolved server-side
        return "bad_request"
    action = body.get("action")
    keys = CREATE_KEYS if action == "create" else UPDATE_KEYS if action == "update" else None
    if keys is None or not set(body) <= keys:
        return "bad_request"
    error = project_error(handler.server, body.get("project_id")) or request_build.reason_error(body)
    if error is None and action == "create" and not positive(body.get("source_message_id")):
        error = "bad_source_message_id"
    if error is None and action == "update" and not positive(body.get("request_id")):
        error = "bad_request_id"
    return error


def _build(handler, view, body):
    """``(payload, loop candidate, error)`` of a previewed create or update, built only from the snapshot."""
    project_id = body["project_id"]
    if body["action"] == "create":
        source = request_build.source_row(view, project_id, body["source_message_id"])
        ref, candidate, error = request_build.loop_ref(body, view, project_id, body["source_message_id"])
        if error:
            return None, None, error
        return request_build.new_command(_actor(handler), body, project_id, "request.create",
                                         source_hash=source["content_hash"], loop_ref_value=ref), candidate, None
    current = request_build.current_request(view, project_id, body["request_id"])
    if "expected_revision" in body and body["expected_revision"] != current["revision"]:
        return None, None, "revision_conflict"
    if "expected_source_hash" in body and body["expected_source_hash"] != current["current_source_hash"]:
        return None, None, "source_changed"
    ref, candidate, error = request_build.loop_ref(body, view, project_id, current["source_message_id"])
    if error:
        return None, None, error
    return request_build.new_command(_actor(handler), body, project_id, "request.update",
                                     source_hash=current["current_source_hash"],
                                     revision=current["revision"], loop_ref_value=ref), candidate, None


def preview(handler, body):
    denied = _gate(handler, write=True)
    if denied:
        handler._send(denied)
        return
    error = _input_error(handler, body)
    if error is not None:
        handler._error(400, error)
        return
    try:
        with handler._view() as view:
            payload, candidate, error = _build(handler, view, body)
    except ValueError as exc:
        handler._error(400, fixed_code(exc))
        return
    except (OSError, sqlite3.Error):
        handler._error(503, "snapshot_unavailable")
        return
    if error is not None:
        handler._error(400, error)
        return
    # The preview is built from this patient's thread (source hash, loop candidate): like every other
    # patient-scoped answer of a resident session it is shown only once the access log has it.
    if not handler._audit("view", "request_preview", project_id=body["project_id"], outcome="ok"):
        handler._error(503, "access_log_unavailable")
        return
    answer = {"operation": "request", "phase": "preview", "payload": payload, "payload_hash": payload_hash(payload)}
    if payload.get("loop_ref") is not None and candidate is not None:
        answer["loop_candidate"] = candidate
    handler._json(200, answer)


def _confirmation_error(handler, body):
    if not isinstance(body, dict) or set(body) != {"payload", "payload_hash"} or not isinstance(body["payload"], dict):
        return "bad_confirmation"
    payload, supplied = body["payload"], body["payload_hash"]
    if not valid_hash(supplied) or payload_hash(payload) != supplied:
        return "payload_hash_mismatch"
    if payload.get("cmd") not in ("request.create", "request.update"):
        return "invalid_command"
    if payload.get("actor") != _actor(handler):
        return "actor_mismatch"
    if mcs_requests.validate(payload):
        return "invalid_command"
    return project_error(handler.server, payload.get("project_id"))


def confirm(handler, body):
    denied = _gate(handler, write=True)
    if denied:
        handler._send(denied)
        return
    error = _confirmation_error(handler, body)
    if error is not None:
        handler._error(400, error)
        return
    payload = body["payload"]
    try:
        with handler._view() as view:
            state_error = request_build.verify_request_state(payload, view, payload["project_id"])
    except (OSError, sqlite3.Error):
        handler._error(503, "snapshot_unavailable")
        return
    if state_error:
        handler._error(409, state_error)
        return
    # The operation is first a fact in the access log; an operation that cannot be
    # recorded is never enqueued.  No title, reason or body — kind and project only.
    project = payload.get("project_id")
    if not handler._audit("command", payload["cmd"], project_id=project, outcome="submit"):
        handler._error(503, "access_log_unavailable")
        return
    try:
        receipt = mcs_requests.enqueue(payload, str(handler.server.command_inbox))
    except (OSError, ValueError):
        handler._audit("command", payload["cmd"], project_id=project, outcome="enqueue_failed")
        handler._error(503, "enqueue_failed")
        return
    handler._json(200, {"operation": "request", "phase": "confirm", "receipt": receipt})


def receipt(handler, query):
    """The authoritative outcome of one enqueued command, from the live ledger only."""
    denied = _gate(handler)
    if denied or handler.server.live_ledger is None:
        handler._send(denied or 404)
        return
    parts = parse_qs(query)
    command_id = (parts.get("command_id") or [""])[0]
    digest = (parts.get("payload_hash") or [""])[0]
    result = request_build.lookup_command_receipt(handler.server.live_ledger, command_id, digest)
    project = None
    if "project_id" in result:
        # A stored receipt belongs to one patient's room: the same scope as every other
        # patient-scoped answer, and a receipt without a room is not a request's.
        project = result.pop("project_id")
        error = project_error(handler.server, project)
        if error is not None:
            handler._error(400, error)
            return
    # A result query is a view under the compliance contract: it is answered only
    # once the access log has it, and never when the log cannot be written.
    if not handler._audit("view", "ops_receipt", project_id=project,
                          patients=[project] if project is not None else (), outcome="ok"):
        handler._error(503, "access_log_unavailable")
        return
    handler._json(200, {"receipt": result})


def read(handler, query):
    """The requests read model for one authorized project — resident sessions only,
    recorded in the access log like every other patient-scoped read."""
    if not handler.server.tailnet_host or handler.user is None:
        handler._send(404)
        return
    parts = parse_qs(query)
    try:
        project = int((parts.get("project") or [""])[0])
    except ValueError:
        project = 0
    error = project_error(handler.server, project)
    if error is not None:
        handler._error(400, error)
        return
    status = (parts.get("status") or [None])[0] or None
    cursor = (parts.get("cursor") or [None])[0] or None
    try:
        with handler._view() as view:
            result = view.read("requests", project=project, status=status, cursor=cursor)
    except ValueError as exc:
        handler._error(400, fixed_code(exc))
        return
    except (OSError, sqlite3.Error):
        handler._error(503, "snapshot_unavailable")
        return
    if not handler._audit("view", "requests", project_id=project, outcome="ok"):
        handler._error(503, "access_log_unavailable")
        return
    handler._json(200, result)

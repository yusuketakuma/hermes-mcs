"""常駐画面から職員が承認したスタンプ操作を検証して取込口へ渡し、その結果を答える。"""
import json
import re
import sqlite3
import time
import uuid

import mcs_account
import mcs_util
import notify_spool
import operation_contract
import stamp_contract
import stamp_write
from mcs_util import ProviderSettingsUnreadable

STAMP_FIELDS = frozenset({"project_id", "message_id", "op", "reaction_type", "reason"})
_STATUS_QUERY = re.compile(r"id=([0-9a-fA-F-]{36})")


def _actor(handler):
    return f"homecare:{handler.user['staff_id']}"


def available(handler):
    """``True`` when this staff member may send stamps, or the fixed reason the buttons
    stay disabled: the intake unwired, or the operator not registered."""
    cmd_int = handler.server.cmd_int
    if cmd_int is None or not cmd_int.is_dir():
        return "intake_unavailable"
    if handler.user is None:
        return True      # local capability mode decides nothing here — there is no staff actor
    try:
        cfg = mcs_util.load_config(mcs_util.CONF_PATH)
    except Exception:
        # An unreadable or inconsistent configuration must never cost the session answer
        # itself — the screen depends on it.  Stamps simply stay disabled.
        return "intake_unavailable"
    problem = stamp_write.local_send_problem(cfg, _actor(handler))
    if problem == "unavailable":
        # a configuration that parses to nothing is a read failure here, not a choice
        return "intake_unavailable"
    return problem if problem else True


def _receipt_state(receipt):
    """The page's answer for one stamp receipt: confirmed, rejected (with its error) or unknown."""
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
    return out


def status(handler, query):
    """The recorded outcome of one queued local stamp operation.

    The receipt file under cmd_results is the same publication the chat transports
    consume; reading it never interferes.  ``queued`` is the absence of a result —
    the intake file may still wait for its drain.  Answers are one of
    送信確認済み (confirmed) / 結果不明 (unknown) / 拒否 (rejected) / queued."""
    if handler.user is None and handler.server.tailnet_host:
        handler._send(403)
        return
    match = _STATUS_QUERY.fullmatch(query or "")
    try:
        command_id = str(uuid.UUID(match.group(1))) if match else None
    except ValueError:
        command_id = None
    if command_id is None:
        handler._error(400, "bad_request")
        return
    if handler.server.cmd_int is None:
        handler._json(200, {"state": "unknown"})
        return
    try:
        raw = (handler.server.cmd_int.parent / "cmd_results" / (command_id + ".json")).read_bytes()
    except OSError:
        handler._json(200, {"state": "queued"})
        return
    try:
        receipt = json.loads(raw)
    except ValueError:
        handler._json(200, {"state": "unknown"})
        return
    handler._json(200, _receipt_state(receipt))


def _body_valid(body):
    pid, mid, op, reason = body.get("project_id"), body.get("message_id"), body.get("op"), body.get("reason")
    return not (type(pid) is not int or pid <= 0 or type(mid) is not int or mid <= 0
                or op not in ("add", "cancel")
                or op == "add" and body.get("reaction_type") not in stamp_contract.REACTION_LABELS
                or not isinstance(reason, str) or not reason.strip() or len(reason) > 200)


def _command(handler, snap, body, account):
    """``(intake request, None)`` built from the snapshot's evidence, or ``(None, fixed error)``."""
    pid, mid, op = body["project_id"], body["message_id"], body["op"]
    row = snap.execute("SELECT project_id, content_hash, body_state FROM messages WHERE message_id=?",
                       (mid,)).fetchone()
    patient = snap.execute("SELECT is_archived FROM patients WHERE project_id=?", (pid,)).fetchone()
    allowed = handler.server.allowed
    if (row is None or row["project_id"] != pid or patient is None or patient["is_archived"]
            or allowed is not None and pid not in allowed
            or row["body_state"] != "full" or not isinstance(row["content_hash"], str)
            or len(row["content_hash"]) != 64):
        return None, "stamp_target_invalid"
    own, error = stamp_write._live_post_state(snap, {"project_id": pid, "message_id": mid})
    if error is not None or own["state"] != "observed":
        return None, error or "stamp_observation_required"
    if op == "cancel" and own["type"] is None:
        return None, "stamp_own_changed"
    now = time.time()
    req = {"version": 1, "cmd": "ops.mcs_reaction_local",
           "command_id": str(uuid.uuid4()), "actor": _actor(handler), "human_confirmed": True,
           "project_id": pid, "message_id": mid, "mcs_user_id": account,
           "source_hash": row["content_hash"], "reason": body["reason"].strip(), "op": op,
           "confirmed_at": now,
           "expected_own": {"type": own["type"], "observed_at": own["observed_at"] or now}}
    if op == "add":
        req["reaction_type"] = body["reaction_type"]
    common = {"version", "cmd", "command_id", "actor", "human_confirmed", "project_id"}
    invalid = operation_contract.validate_ops(req, common)
    return (None, invalid) if invalid else (req, None)


def queue(handler, body):
    """Queue one stamp operation an authenticated staff member approved on the resident screen.

    The browser names only the target, the operation and its reason.  The actor is the
    session's staff member, the account the configured execution account, and the evidence
    (source hash, own-stamp observation) is read on the server from the snapshot — never
    from what the page sends.  The answer is the queued state, never a sent one."""
    server = handler.server
    if not server.tailnet_host or handler.user is None or not handler._csrf_ok():
        handler._send(403)
        return
    if server.cmd_int is None or not server.cmd_int.is_dir():
        handler._error(503, "stamp_unavailable")
        return
    if not isinstance(body, dict) or body.keys() - STAMP_FIELDS:
        handler._error(400, "bad_request")
        return
    try:
        cfg = mcs_util.load_config(mcs_util.CONF_PATH)
    except ProviderSettingsUnreadable:
        handler._error(503, "config_unreadable")
        return
    except (OSError, ValueError):
        cfg = {}
    account = mcs_account.account_user_id(cfg) if isinstance(cfg, dict) else None
    if account is None or not stamp_write.enabled_local(cfg, _actor(handler)):
        handler._error(403, "stamp_not_allowed")
        return
    if not _body_valid(body):
        handler._error(400, "bad_request")
        return
    try:
        snap = sqlite3.connect(f"file:{server.snapshot}?mode=ro", uri=True)
        snap.row_factory = sqlite3.Row
        try:
            req, error = _command(handler, snap, body, account)
        finally:
            snap.close()
    except (OSError, sqlite3.Error):
        handler._error(503, "snapshot_unavailable")
        return
    if error is not None:
        handler._error(400, error)
        return
    pid = body["project_id"]
    if not handler._audit("stamp", "ops.mcs_reaction_local", project_id=pid, outcome="submit"):
        handler._error(503, "access_log_unavailable")
        return
    try:
        notify_spool.publish_file(str(server.cmd_int), req["command_id"] + ".json",
                                  json.dumps(req, ensure_ascii=False).encode())
    except OSError:
        handler._audit("stamp", "ops.mcs_reaction_local", project_id=pid, outcome="enqueue_failed")
        handler._error(503, "stamp_unavailable")
        return
    handler._json(200, {"outcome": "queued", "command_id": req["command_id"]})

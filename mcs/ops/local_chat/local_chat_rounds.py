"""常駐画面の巡回確認操作（preview・confirm）を認証済み職員だけに提供する。"""
import sqlite3
import uuid
from urllib.parse import parse_qs

import mcs_requests
from mcs_util import payload_hash, positive, valid_hash

FIELDS = frozenset({"project_id", "message_id", "state"})
WITHDRAW_FIELDS = frozenset({"project_id", "message_id", "confirmation_command_id"})
BATCH_FIELDS = frozenset({"project_id", "item_ids"})
BATCHABLE_KINDS = frozenset({"mention"})
ATTENTION_KINDS = frozenset({"urgent", "signal", "task", "rx_period"})
STATES = frozenset({"confirmed", "assigned", "deferred_to_summary", "external_done"})
REASONS = {
    "confirmed": "巡回画面で「確認した」を選択",
    "assigned": "巡回画面で「担当する」を選択",
    "deferred_to_summary": "巡回画面で「まとめへ回す」を選択",
    "external_done": "巡回画面で「MCSの外で対応済み」を選択",
}


def _actor(handler):
    return f"homecare:{handler.user['staff_id']}"


def _input_error(server, body):
    if not isinstance(body, dict) or set(body) != FIELDS or "actor" in body:
        return "bad_request"
    if not positive(body.get("project_id")) or not positive(body.get("message_id")):
        return "bad_request"
    if server.allowed is not None and body["project_id"] not in server.allowed:
        return "project_not_allowed"
    if body.get("state") not in STATES:
        return "bad_state"
    return None


def _withdraw_input_error(server, body):
    if not isinstance(body, dict) or set(body) != WITHDRAW_FIELDS or "actor" in body:
        return "bad_request"
    if not positive(body.get("project_id")) or not positive(body.get("message_id")):
        return "bad_request"
    if server.allowed is not None and body["project_id"] not in server.allowed:
        return "project_not_allowed"
    import mcs_util
    if not mcs_util.valid_uuid(body.get("confirmation_command_id")):
        return "bad_confirmation_command_id"
    return None


def _source(view, project_id, message_id):
    row = view.db.execute(
        "SELECT project_id,content_hash,body_state FROM messages WHERE message_id=?",
        (message_id,)).fetchone()
    if row is None or row["project_id"] != project_id or row["body_state"] != "full" \
            or not valid_hash(row["content_hash"]):
        raise ValueError("message_not_found")
    return row


def _payload(handler, view, body):
    _source(view, body["project_id"], body["message_id"])
    if "confirmation_command_id" in body:
        return {"version": 1, "cmd": "ops.round_confirmation_withdraw", "command_id": str(uuid.uuid4()),
                "actor": _actor(handler), "human_confirmed": True,
                "project_id": body["project_id"], "message_id": body["message_id"],
                "confirmation_command_id": body["confirmation_command_id"],
                "reason": "巡回画面で「やり直す」を選択"}
    source = _source(view, body["project_id"], body["message_id"])
    return {"version": 1, "cmd": "ops.round_confirmation", "command_id": str(uuid.uuid4()),
            "actor": _actor(handler), "human_confirmed": True,
            "project_id": body["project_id"], "message_id": body["message_id"],
            "state": body["state"], "source_hash": source["content_hash"],
            "reason": REASONS[body["state"]]}



def _batch_input_error(server, body):
    if not isinstance(body, dict) or set(body) != BATCH_FIELDS or "actor" in body:
        return "bad_request"
    if not positive(body.get("project_id")):
        return "bad_request"
    if server.allowed is not None and body["project_id"] not in server.allowed:
        return "project_not_allowed"
    ids = body.get("item_ids")
    if not isinstance(ids, list) or not ids or len(ids) > 100             or any(not isinstance(item_id, str) or not item_id for item_id in ids)             or len(set(ids)) != len(ids):
        return "bad_item_ids"
    return None


def _batch_payload(handler, view, body):
    ids = body["item_ids"]
    rows = view.db.execute(
        "SELECT item_id,kind,project_id,message_id,closed_at FROM followup_items WHERE item_id IN ("
        + ",".join("?" for _ in ids) + ")", ids).fetchall()
    found = {row["item_id"]: row for row in rows}
    if len(found) != len(ids):
        raise ValueError("item_not_found")
    entries = []
    for item_id in ids:
        row = found[item_id]
        if row["closed_at"] is not None or row["project_id"] != body["project_id"] or not positive(row["message_id"]):
            raise ValueError("item_not_batchable")
        if row["kind"] not in BATCHABLE_KINDS:
            raise ValueError("batch_forbidden_kind")
        if view.db.execute(
                "SELECT 1 FROM followup_items WHERE message_id=? AND closed_at IS NULL AND kind IN ("
                + ",".join("?" for _ in ATTENTION_KINDS) + ") LIMIT 1",
                (row["message_id"], *sorted(ATTENTION_KINDS))).fetchone():
            raise ValueError("batch_forbidden_kind")
        import clinical_urgency
        if clinical_urgency.message_urgency(view.db, row["message_id"]):
            raise ValueError("batch_forbidden_kind")
        import notify_urgent
        if notify_urgent.actionable_request_state(view.db, row["message_id"]):
            raise ValueError("batch_forbidden_kind")
        source = _source(view, row["project_id"], row["message_id"])
        entries.append({"message_id": row["message_id"], "source_hash": source["content_hash"],
                        "entry_command_id": str(uuid.uuid4())})
    return {"version": 1, "cmd": "ops.round_confirmation_batch", "command_id": str(uuid.uuid4()),
            "actor": _actor(handler), "human_confirmed": True, "project_id": body["project_id"],
            "entries": entries, "reason": "巡回画面で患者の新着をまとめて確認"}

def preview(handler, body):
    denied = local_gate(handler, write=True)
    if denied:
        handler._send(denied)
        return
    if isinstance(body, dict) and "confirmation_command_id" in body:
        error = _withdraw_input_error(handler.server, body)
    elif isinstance(body, dict) and "item_ids" in body:
        error = _batch_input_error(handler.server, body)
    else:
        error = _input_error(handler.server, body)
    if error is not None:
        handler._error(400, error)
        return
    try:
        with handler._view() as view:
            payload = _batch_payload(handler, view, body) if "item_ids" in body else _payload(handler, view, body)
    except ValueError as exc:
        handler._error(400, str(exc) if str(exc).isidentifier() else "bad_request")
        return
    except (OSError, sqlite3.Error):
        handler._error(503, "snapshot_unavailable")
        return
    error = mcs_requests.validate(payload)
    if error:
        handler._error(400, error)
        return
    if not handler._audit("view", "round_preview", project_id=body["project_id"], outcome="ok"):
        handler._error(503, "access_log_unavailable")
        return
    handler._json(200, {"operation": "round", "phase": "preview",
                        "payload": payload, "payload_hash": payload_hash(payload)})


def _confirmation_error(handler, body):
    if not isinstance(body, dict) or set(body) != {"payload", "payload_hash"} or not isinstance(body["payload"], dict):
        return "bad_confirmation"
    payload, supplied = body["payload"], body["payload_hash"]
    if not valid_hash(supplied) or payload_hash(payload) != supplied:
        return "payload_hash_mismatch"
    if payload.get("cmd") not in ("ops.round_confirmation", "ops.round_confirmation_batch", "ops.round_confirmation_withdraw"):
        return "invalid_command"
    if payload.get("actor") != _actor(handler):
        return "actor_mismatch"
    error = mcs_requests.validate(payload)
    if error:
        return error
    if handler.server.allowed is not None and payload.get("project_id") not in handler.server.allowed:
        return "project_not_allowed"
    return None


def confirm(handler, body):
    denied = local_gate(handler, write=True)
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
            if payload["cmd"] in ("ops.round_confirmation", "ops.round_confirmation_withdraw"):
                source = _source(view, payload["project_id"], payload["message_id"])
                if payload["cmd"] == "ops.round_confirmation" and source["content_hash"] != payload["source_hash"]:
                    raise ValueError("changed")
            if payload["cmd"] == "ops.round_confirmation_batch":
                for entry in payload["entries"]:
                    if _source(view, payload["project_id"], entry["message_id"])["content_hash"] != entry["source_hash"]:
                        raise ValueError("changed")
    except ValueError:
        handler._error(409, "message_changed")
        return
    except (OSError, sqlite3.Error):
        handler._error(503, "snapshot_unavailable")
        return
    if not handler._audit("command", payload["cmd"], project_id=payload["project_id"], outcome="submit"):
        handler._error(503, "access_log_unavailable")
        return
    try:
        inbox = handler.server.cmd_int if handler.server.cmd_int is not None else handler.server.command_inbox
        receipt = mcs_requests.enqueue(payload, str(inbox))
    except (OSError, ValueError):
        handler._audit("command", payload["cmd"], project_id=payload["project_id"], outcome="enqueue_failed")
        handler._error(503, "enqueue_failed")
        return
    handler._json(200, {"operation": "round", "phase": "confirm", "receipt": receipt})


def local_gate(handler, *, write=False):
    """The resident authenticated-staff gate shared by the round operation endpoints."""
    server = handler.server
    if not server.tailnet_host:
        return 404
    inbox = server.cmd_int if server.cmd_int is not None else server.command_inbox
    if handler.user is None or inbox is None or not inbox.is_dir():
        return 403
    if write and not handler._csrf_ok():
        return 403
    return None


def _receipt_confirmations(db, ids, since):
    """Current post-receipt round records reconstructed only from command_receipts rows."""
    rows = db.execute(
        "SELECT project_id,receipt_json,processed_at FROM command_receipts "
        "WHERE outcome='applied' AND processed_at>=? ORDER BY processed_at", (since,)).fetchall()
    live = {}
    for row in rows:
        try:
            import json
            receipt = json.loads(row["receipt_json"] or "{}")
        except (TypeError, ValueError, RecursionError):
            continue
        if not isinstance(receipt, dict) or receipt.get("record") not in ("round_confirmations", "notification_triage"):
            continue
        if receipt.get("withdrawn") is True:
            mid = receipt.get("message_id")
            command_id = receipt.get("confirmation_command_id")
            if type(mid) is int and isinstance(command_id, str):
                live.pop((mid, command_id), None)
            continue
        state = receipt.get("state")
        at = receipt.get("at")
        actor = receipt.get("actor")
        if state not in STATES or not isinstance(at, (int, float)) or not isinstance(actor, str):
            continue
        if isinstance(receipt.get("entries"), list):
            for entry in receipt["entries"]:
                if not isinstance(entry, dict):
                    continue
                mid = entry.get("message_id")
                command_id = entry.get("command_id")
                if type(mid) is int and isinstance(command_id, str):
                    live[(mid, command_id)] = {"message_id": mid, "actor": actor, "state": state,
                                               "command_id": command_id, "at": at,
                                               "project_id": row["project_id"]}
            continue
        mid = receipt.get("message_id")
        command_id = receipt.get("command_id")
        if type(mid) is int and isinstance(command_id, str):
            live[(mid, command_id)] = {"message_id": mid, "actor": actor, "state": state,
                                       "command_id": command_id, "at": at,
                                       "project_id": row["project_id"]}
    return [value for key, value in sorted(live.items()) if key[0] in ids]


def marks(handler, query):
    """Current unwithdrawn round confirmations for requested message ids, read from the live ledger.

    This is the immediate post-receipt read used before the next snapshot; it carries ids, state,
    actor and time only, never message text.
    """
    denied = local_gate(handler)
    if denied:
        handler._send(denied)
        return
    parsed = parse_qs(query or "")
    raw = (parsed.get("message_ids") or [""])[0]
    try:
        ids = sorted({int(part) for part in raw.split(",") if part})
        since = float((parsed.get("since") or [""])[0])
    except ValueError:
        handler._error(400, "bad_request")
        return
    if not ids or len(ids) > 200 or any(not positive(mid) for mid in ids) or since < 0:
        handler._error(400, "bad_request")
        return
    try:
        db = sqlite3.connect(f"file:{handler.server.live_ledger}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        try:
            rows = _receipt_confirmations(db, set(ids), since)
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        handler._error(503, "ledger_unavailable")
        return
    if handler.server.allowed is not None and any(
            row["project_id"] not in handler.server.allowed for row in rows):
        handler._error(403, "project_not_allowed")
        return
    grouped = {mid: [] for mid in ids}
    for row in rows:
        grouped[row["message_id"]].append({"actor": row["actor"], "state": row["state"],
                                               "command_id": row["command_id"], "at": row["at"]})
    handler._json(200, {"items": [{"message_id": mid, "confirmations": grouped[mid]} for mid in ids]})

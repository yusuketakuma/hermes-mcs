"""常駐画面の1日締め操作と締め履歴を、原本DBの記録から提供する。"""
import sqlite3
from urllib.parse import parse_qs
import time
import uuid
from datetime import datetime, timedelta

import closing_view
import local_chat_rounds
import mcs_requests
from mcs_util import payload_hash, valid_hash


def _actor(handler):
    return f"homecare:{handler.user['staff_id']}"


def _scope(handler):
    return None if handler.server.allowed is None else sorted(handler.server.allowed)


def _live(handler):
    db = sqlite3.connect(f"file:{handler.server.live_ledger}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def _today():
    return datetime.fromtimestamp(time.time(), closing_view.JST).date().isoformat()


def _payload(handler, db, close_date):
    current = closing_view.closing_input(db, close_date, _scope(handler), now=time.time())
    return current, {"version": 1, "cmd": "ops.daily_close", "command_id": str(uuid.uuid4()),
                     "actor": _actor(handler), "human_confirmed": True, "project_id": None,
                     "close_date": close_date, "input_hash": current["input_hash"],
                     "project_ids": _scope(handler), "reason": "巡回画面で今日を締める"}


def preview(handler, body):
    denied = local_chat_rounds.local_gate(handler, write=True)
    if denied:
        handler._send(denied)
        return
    close_date = body.get("close_date", _today()) if isinstance(body, dict) else None
    if not isinstance(body, dict) or set(body) - {"close_date"}:
        handler._error(400, "bad_close_date")
        return
    error = closing_view.close_date_error(close_date, time.time())
    if error:
        handler._error(400, error)
        return
    db = None
    try:
        db = _live(handler)
        current, payload = _payload(handler, db, close_date)
    except (OSError, sqlite3.Error, ValueError):
        handler._error(503, "closing_unavailable")
        return
    finally:
        if db is not None:
            db.close()
    error = mcs_requests.validate(payload)
    if error:
        handler._error(400, error)
        return
    if not handler._audit("view", "closing_preview", outcome="ok"):
        handler._error(503, "access_log_unavailable")
        return
    handler._json(200, {"operation": "closing", "phase": "preview", "payload": payload,
                        "payload_hash": payload_hash(payload), "closing": {
                            "counts": current["counts"], "unconfirmed_count": len(current["unconfirmed"]),
                            "uncounted_count": len(current["uncounted"]), "input_hash": current["input_hash"]}})


def _confirmation_error(handler, body):
    if not isinstance(body, dict) or set(body) != {"payload", "payload_hash"} or not isinstance(body["payload"], dict):
        return "bad_confirmation"
    payload, supplied = body["payload"], body["payload_hash"]
    if not valid_hash(supplied) or payload_hash(payload) != supplied:
        return "payload_hash_mismatch"
    if payload.get("cmd") != "ops.daily_close":
        return "invalid_command"
    if payload.get("actor") != _actor(handler):
        return "actor_mismatch"
    error = mcs_requests.validate(payload)
    if error:
        return error
    if handler.server.allowed is not None and payload.get("project_ids") != sorted(handler.server.allowed):
        return "project_not_allowed"
    return None


def confirm(handler, body):
    denied = local_chat_rounds.local_gate(handler, write=True)
    if denied:
        handler._send(denied)
        return
    error = _confirmation_error(handler, body)
    if error is not None:
        handler._error(400, error)
        return
    payload = body["payload"]
    error = closing_view.close_date_error(payload["close_date"], time.time())
    if error:
        handler._error(400, error)
        return
    db = None
    try:
        db = _live(handler)
        current = closing_view.closing_input(db, payload["close_date"], payload.get("project_ids"), now=time.time())
    except (OSError, sqlite3.Error, ValueError):
        handler._error(503, "closing_unavailable")
        return
    finally:
        if db is not None:
            db.close()
    if current["input_hash"] != payload["input_hash"]:
        handler._error(409, "closing_input_changed")
        return
    if not handler._audit("command", payload["cmd"], outcome="submit"):
        handler._error(503, "access_log_unavailable")
        return
    try:
        receipt = mcs_requests.enqueue(payload, str(handler.server.command_inbox))
    except (OSError, ValueError):
        handler._audit("command", payload["cmd"], outcome="enqueue_failed")
        handler._error(503, "enqueue_failed")
        return
    handler._json(200, {"operation": "closing", "phase": "confirm", "receipt": receipt,
                        "closing": {"counts": current["counts"], "unconfirmed_count": len(current["unconfirmed"]),
                                    "uncounted_count": len(current["uncounted"])}})


def carryover(handler, query):
    """Yesterday closing's leftover message ids and room ids, without post bodies."""
    denied = local_chat_rounds.local_gate(handler)
    if denied:
        handler._send(denied)
        return
    if parse_qs(query or ""):
        handler._error(400, "bad_request")
        return
    today = datetime.fromtimestamp(time.time(), closing_view.JST).date()
    close_date = (today - timedelta(days=1)).isoformat()
    db = None
    try:
        db = _live(handler)
        row = db.execute(
            "SELECT unconfirmed_json FROM daily_closings WHERE close_date=? ORDER BY version DESC LIMIT 1",
            (close_date,)).fetchone()
        ids = []
        if row is not None:
            import json
            try:
                ids = [mid for mid in json.loads(row["unconfirmed_json"] or "[]") if type(mid) is int]
            except (TypeError, ValueError, RecursionError):
                ids = []
        items = []
        if ids:
            marks = ",".join("?" for _ in ids)
            rows = db.execute(
                f"SELECT message_id,project_id FROM messages WHERE message_id IN ({marks})", ids).fetchall()
            for message in rows:
                if handler.server.allowed is None or message["project_id"] in handler.server.allowed:
                    items.append({"message_id": message["message_id"], "project_id": message["project_id"]})
    except (OSError, sqlite3.Error):
        handler._error(503, "closing_unavailable")
        return
    finally:
        if db is not None:
            db.close()
    handler._json(200, {"close_date": close_date, "items": items, "count": len(items)})


def history(handler, query):
    denied = local_chat_rounds.local_gate(handler)
    if denied:
        handler._send(denied)
        return
    close_date = (parse_qs(query or "").get("date") or [None])[0]
    if close_date is not None and not closing_view.valid_close_date(close_date):
        handler._error(400, "bad_close_date")
        return
    db = None
    try:
        db = _live(handler)
        rows = closing_view.latest(db, close_date)
    except (OSError, sqlite3.Error):
        handler._error(503, "closing_unavailable")
        return
    finally:
        if db is not None:
            db.close()
    handler._json(200, {"items": rows})

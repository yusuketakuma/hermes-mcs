"""候補（確認待ちの提案）の器（#631）。採用は homecare_api.write と同じ入口を同じ取引で通す。

行の削除と内容の書換えは台帳が拒む。変わるのは状態と決定の記録だけ。同じ重複の鍵の候補は再び作らない。
"""
import json
import time

import homecare_records as records
from homecare_store import Conflict, audit

STATUSES = {"pending": "確認待ち", "adopted": "採用", "rejected": "不採用"}
REJECT_REASONS = {"incorrect": "内容が違う", "duplicate": "重複している", "not_needed": "必要ない",
                  "unclear": "投稿では分からない", "other": "その他"}
RETENTION_DAYS = 90  # 確認待ちのまま画面から外れるまでの目安。記録は消さない


def _json(value, field, limit=8000):
    if not isinstance(value, (dict, list)):
        raise records.InvalidFields([field])
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(text) > limit:
        raise records.InvalidFields([field])
    return text


def propose_tx(db, kind, patient_id, payload, evidence, dedupe_key, *, mechanism="", actor=None):
    """Offer a candidate; an existing dedupe key returns the stored row unchanged (never revived, never duplicated)."""
    if not isinstance(kind, str) or not 1 <= len(kind) <= 60:
        raise records.InvalidFields(["kind"])
    if patient_id is not None and type(patient_id) is not int:
        raise records.InvalidFields(["patient_id"])
    if not isinstance(dedupe_key, str) or not 8 <= len(dedupe_key) <= 200:
        raise records.InvalidFields(["dedupe_key"])
    payload_text, evidence_text = _json(payload, "payload"), _json(evidence, "evidence")
    existing = db.execute("SELECT * FROM suggestions WHERE dedupe_key=?", (dedupe_key,)).fetchone()
    if existing is not None:
        return {"record": dict(existing), "reused": True}
    db.execute("INSERT INTO suggestions(kind,patient_id,payload_json,evidence_json,dedupe_key,mechanism,"
               "created_by,created_at) VALUES(?,?,?,?,?,?,?,?)",
               (kind, patient_id, payload_text, evidence_text, dedupe_key, mechanism or "", actor, time.time()))
    row = db.execute("SELECT * FROM suggestions WHERE suggestion_id=last_insert_rowid()").fetchone()
    audit(db, actor, "suggestion.propose", row["suggestion_id"], None,
          {"kind": kind, "dedupe_key": dedupe_key[:32]})
    return {"record": dict(row), "reused": False}


def _row(db, suggestion_id):
    row = db.execute("SELECT * FROM suggestions WHERE suggestion_id=?", (suggestion_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return row


def pending(db, *, patient_id=None, kind=None, limit=100):
    """Open candidates for the board; rows older than the retention guide stay in the ledger but leave the list."""
    query = "SELECT * FROM suggestions WHERE status='pending' AND created_at>=?"
    args = [time.time() - RETENTION_DAYS * 86400]
    if patient_id is not None:
        query += " AND patient_id=?"
        args.append(patient_id)
    if kind is not None:
        query += " AND kind=?"
        args.append(kind)
    query += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    rows = []
    for row in db.execute(query, args):
        item = dict(row)
        item["payload"] = json.loads(row["payload_json"])
        item["evidence"] = json.loads(row["evidence_json"])
        rows.append(item)
    return rows


def decide_tx(db, suggestion_id, status, *, expected_version, actor, reason="", note="", adopted_record=None):
    """The only state change a candidate allows; the trigger keeps the content itself fixed."""
    row = _row(db, suggestion_id)
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    if row["status"] != "pending":
        raise Conflict("already_decided")
    if status == "rejected" and reason not in REJECT_REASONS:
        raise records.InvalidFields(["reason"])
    if len(note) > 200:
        raise records.InvalidFields(["note"])
    adopted_text = json.dumps(adopted_record, ensure_ascii=False, separators=(",", ":")) if adopted_record else ""
    db.execute("UPDATE suggestions SET status=?,decided_by=?,decided_at=?,decision_reason=?,decision_note=?,"
               "adopted_record_json=?,version=version+1 WHERE suggestion_id=?",
               (status, actor, time.time(), reason, note[:200], adopted_text, suggestion_id))
    return dict(_row(db, suggestion_id))

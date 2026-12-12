"""訪問に結ぶ自由記述のメモ。行は足すだけで、直すときは新しい行を足して前の行を残す。"""
from __future__ import annotations

import hashlib
import json
import time

from homecare_records import InvalidFields, require_actor
from homecare_store import transaction

BODY_MAX = 4000
_LISTED = "memo_id,visit_id,patient_id,body,written_by,written_at,supersedes"


def _chain(db, visit_id):
    return [dict(row) for row in db.execute(
            f"SELECT {_LISTED} FROM visit_memos WHERE visit_id=? ORDER BY memo_id", (visit_id,))]


def for_visits(db, visit_ids):
    """Latest memo plus its history for each visit, keyed by visit id; visits without one are absent."""
    if not visit_ids:
        return {}
    marks = ",".join("?" * len(visit_ids))
    out = {}
    for row in db.execute(
            f"SELECT {_LISTED} FROM visit_memos WHERE visit_id IN ({marks}) ORDER BY memo_id", tuple(visit_ids)):
        out.setdefault(row["visit_id"], []).append(dict(row))
    return {visit_id: {"latest": rows[-1], "versions": rows[:-1]} for visit_id, rows in out.items()}


def add_tx(db, visit_id, body, *, actor):
    """One memo row inside a caller's transaction; a rewrite supersedes the previous latest row."""
    if not db.in_transaction:
        raise RuntimeError("visit memo outside transaction")
    require_actor(db, actor)
    if type(visit_id) is not int or not isinstance(body, str):
        raise InvalidFields(["visit_id", "body"])
    text = body.strip()
    if not (1 <= len(text) <= BODY_MAX):
        raise InvalidFields(["body"])
    visit = db.execute("SELECT visit_id,patient_id,status FROM visits WHERE visit_id=?", (visit_id,)).fetchone()
    if visit is None:
        raise ValueError("not_found")
    if visit["status"] == "cancelled":
        raise ValueError("visit_cancelled")
    latest = db.execute("SELECT memo_id FROM visit_memos WHERE visit_id=? ORDER BY memo_id DESC LIMIT 1",
                        (visit_id,)).fetchone()
    now = time.time()
    memo_id = db.execute(
        "INSERT INTO visit_memos(visit_id,patient_id,body,written_by,written_at,supersedes) VALUES(?,?,?,?,?,?)",
        (visit_id, visit["patient_id"], text, actor, now, None if latest is None else latest["memo_id"])).lastrowid
    # The audit carries the hash and length only; the text itself lives in the table.
    db.execute("INSERT INTO audit_events(at,actor_staff_id,kind,entity_id,before_json,after_json) VALUES(?,?,?,?,?,?)",
               (now, actor, "visit-memo.add", memo_id, None,
                json.dumps({"visit_id": visit_id, "sha256": hashlib.sha256(text.encode()).hexdigest(),
                            "length": len(text), "supersedes": None if latest is None else latest["memo_id"]},
                           ensure_ascii=False, sort_keys=True)))
    return dict(db.execute(f"SELECT {_LISTED} FROM visit_memos WHERE memo_id=?", (memo_id,)).fetchone())


def add(db, visit_id, body, *, actor):
    """One memo on a visit; planned or done visits take one, cancelled never do."""
    with transaction(db):
        return add_tx(db, visit_id, body, actor=actor)

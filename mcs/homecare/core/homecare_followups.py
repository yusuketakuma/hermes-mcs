"""対応待ち項目に対する人の確認状態を、機械の項目状態とは別に記録する。"""
import re
import sqlite3
import time

import homecare_store
import homecare_records as records

ACTIONS = frozenset({"confirmed", "assigned", "deferred", "external_done"})
_ITEM_ID = re.compile(r"[0-9a-f]{32}")


def _item_id(value):
    if type(value) is not str or not _ITEM_ID.fullmatch(value):
        raise ValueError("bad_request")
    return value


def mark(db, item_id, action, *, actor, known_items, note=""):
    """Record one human handling mark; repeating it replaces only that mark.

    ``known_items(ids)`` returns the ids that exist inside the caller's MCS scope: a mark on any other id is
    refused, so no mark is left on an item the caller cannot see."""
    item_id = _item_id(item_id)
    if action not in ACTIONS or not isinstance(note, str) or len(note) > 200:
        raise ValueError("bad_request")
    if item_id not in known_items([item_id]):
        raise ValueError("not_found")
    records.require_actor(db, actor)
    now = time.time()
    with homecare_store.transaction(db):
        db.execute("INSERT INTO followup_item_marks(item_id,action,actor_staff_id,marked_at,note) VALUES(?,?,?,?,?) "
                   "ON CONFLICT(item_id,action) DO UPDATE SET actor_staff_id=excluded.actor_staff_id,"
                   "marked_at=excluded.marked_at,note=excluded.note",
                   (item_id, action, actor, now, note))
        homecare_store.audit(db, actor, "followup_item.mark", actor, None,
                             {"item_id": item_id, "action": action})
    return {"item_id": item_id, "action": action, "actor_staff_id": actor, "marked_at": now}


def marks(db, item_ids, *, known_items):
    """Human marks of the listed machine-computed item ids inside the caller's scope, without reopening or closing them."""
    ids = []
    for value in item_ids:
        try:
            ids.append(_item_id(value))
        except ValueError:
            pass
    ids = list(dict.fromkeys(ids))[:200]
    known = known_items(ids) if ids else ()
    ids = [item for item in ids if item in known]
    if not ids:
        return []
    rows = db.execute("SELECT item_id,action,actor_staff_id,marked_at,note FROM followup_item_marks "
                      "WHERE item_id IN (" + ",".join("?" for _ in ids) + ") ORDER BY marked_at DESC", ids).fetchall()
    try:
        staff = dict(db.execute("SELECT staff_id,name FROM staff"))
    except sqlite3.Error:
        staff = {}
    return [{**dict(row), "actor_name": staff.get(row["actor_staff_id"])} for row in rows]

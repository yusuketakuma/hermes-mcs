"""1日の締め対象と状態を、投稿本文を含まない形で計算する。"""
import json
import time
from datetime import date, datetime, time as day_time, timedelta, timezone

import confirmation_view
from mcs_util import payload_hash
from snapshot_access import table_exists

JST = timezone(timedelta(hours=9))
CATEGORIES = ("confirmed", "assigned", "deferred", "external_done", "unconfirmed")
# A closing names JST today or one of the few days before it; older or future dates are refused.
MAX_DAYS_BACK = 7
# Closing history returns at most this many rows, newest first.
HISTORY_LIMIT = 100


def valid_close_date(value):
    """The exact ISO date the command and its preview name."""
    if not isinstance(value, str):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def close_date_error(value, now):
    """``None`` for a closable date at ``now``; otherwise the refusal code."""
    if not valid_close_date(value):
        return "bad_close_date"
    day = date.fromisoformat(value)
    today = datetime.fromtimestamp(now, JST).date()
    if day > today:
        return "close_date_in_future"
    if day < today - timedelta(days=MAX_DAYS_BACK):
        return "close_date_too_old"
    return None


def _scope_rows(project_ids):
    if project_ids is None:
        return None
    ids = sorted({pid for pid in project_ids if type(pid) is int and pid > 0})
    return ids, ",".join("?" for _ in ids)


def _day_bounds(close_date):
    day = date.fromisoformat(close_date)
    start = datetime.combine(day, day_time.min, JST).timestamp()
    end = start + 86400
    return start, end


def _category(records):
    states = {row.get("state") for row in records}
    sources = {row.get("source") for row in records}
    if "external_done" in states or "outside" in sources:
        return "external_done"
    if "assigned" in states or "card_assign" in sources:
        return "assigned"
    if "deferred_to_summary" in states or "deferred" in states:
        return "deferred"
    if records:
        return "confirmed"
    return "unconfirmed"


def closing_input(db, close_date, project_ids=None, *, now=None):
    """The close day's fixed input set, counts and uncounted rooms without post bodies.

    Today's input is posts first seen on that JST day plus the previous closing's leftover ids.
    The hash binds the date, scope, message ids and uncounted rooms; the counts bind the states at
    the moment this read was taken. It is a snapshot of facts, not a conclusion that care finished.
    """
    now = time.time() if now is None else now
    error = close_date_error(close_date, now)
    if error:
        raise ValueError(error)
    scoped = _scope_rows(project_ids)
    params = []
    scope_sql = ""
    if scoped is not None:
        ids, marks = scoped
        if not ids:
            scope_sql = " AND 0"
        else:
            scope_sql = f" AND project_id IN ({marks})"
            params.extend(ids)
    start, end = _day_bounds(close_date)
    rows = [dict(row) for row in db.execute(
        "SELECT message_id,project_id FROM messages WHERE first_seen>=? AND first_seen<?" + scope_sql,
        [start, end, *params]).fetchall()]
    previous_day = (date.fromisoformat(close_date) - timedelta(days=1)).isoformat()
    carried = []
    if table_exists(db, "daily_closings"):
        previous = db.execute(
            "SELECT unconfirmed_json FROM daily_closings WHERE close_date=? ORDER BY version DESC LIMIT 1",
            (previous_day,)).fetchone()
        if previous is not None:
            try:
                carried = [mid for mid in json.loads(previous["unconfirmed_json"] or "[]") if type(mid) is int]
            except (TypeError, ValueError, RecursionError):
                carried = []
    if carried:
        marks = ",".join("?" for _ in carried)
        rows.extend(dict(row) for row in db.execute(
            f"SELECT message_id,project_id FROM messages WHERE message_id IN ({marks})" + scope_sql,
            [*carried, *params]).fetchall())
    rows = list({row["message_id"]: row for row in rows}.values())
    # archived rooms are out of collection, as in the system status counts
    uncounted = [row["project_id"] for row in db.execute(
        "SELECT project_id FROM patients WHERE COALESCE(fetch_state,'')!='complete' AND COALESCE(is_archived,0)=0"
        + scope_sql + " ORDER BY project_id", params).fetchall()]
    message_ids = sorted(row["message_id"] for row in rows)
    records = confirmation_view.confirmations(db, message_ids, as_of=now)
    categories = {mid: _category(records[mid]) for mid in message_ids}
    counts = {name: 0 for name in CATEGORIES}
    for category in categories.values():
        counts[category] += 1
    unconfirmed = sorted(mid for mid, category in categories.items() if category == "unconfirmed")
    normalized_scope = sorted({pid for pid in project_ids if type(pid) is int and pid > 0}) if project_ids is not None else "all"
    material = {"close_date": close_date, "project_ids": normalized_scope,
                "message_ids": message_ids, "uncounted": uncounted}
    return {"close_date": close_date, "message_ids": message_ids, "counts": counts,
            "unconfirmed": unconfirmed, "uncounted": uncounted,
            "input_hash": payload_hash(material), "computed_at": now}


def latest(db, close_date=None, *, limit=HISTORY_LIMIT):
    """Latest closing rows, newest version first, at most ``limit``; no post bodies or patient names."""
    if not table_exists(db, "daily_closings"):
        return []
    if close_date is None:
        rows = db.execute("SELECT * FROM daily_closings ORDER BY close_date DESC,version DESC LIMIT ?",
                          (limit,)).fetchall()
    else:
        rows = db.execute("SELECT * FROM daily_closings WHERE close_date=? ORDER BY version DESC LIMIT ?",
                          (close_date, limit)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        for key in ("counts_json", "unconfirmed_json", "uncounted_json"):
            try:
                item[key.removesuffix("_json")] = json.loads(item.pop(key))
            except (TypeError, ValueError, RecursionError):
                item[key.removesuffix("_json")] = None
        out.append(item)
    return out

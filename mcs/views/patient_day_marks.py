"""患者×日の変化の印を、投稿本文を含まない派生表へ同期する。"""
import json
import time
from datetime import datetime, timedelta, timezone

from extraction_predicates import FACT_KINDS_SQL

JST = timezone(timedelta(hours=9))
KEEP_DAYS = 35
EVENT_MARKS = {"admission", "discharge", "transfer", "fall"}
MED_CHANGE_ACTIONS = {"start", "stop", "change", "decrease", "increase"}
STATE_KEYS = ("message_scan", "revision_scan", "artifact_scan")


def _day(ts):
    return datetime.fromtimestamp(ts, JST).date().isoformat()


def _day_start(day):
    return datetime.fromisoformat(day).replace(tzinfo=JST).timestamp()


def _state(db):
    rows = db.execute("SELECT key,value FROM patient_day_marks_state").fetchall()
    values = {row["key"]: float(row["value"]) for row in rows}
    return {key: values.get(key, 0.0) for key in STATE_KEYS}


def _write_state(db, state):
    for key, value in state.items():
        db.execute("INSERT INTO patient_day_marks_state(key,value) VALUES(?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, str(value)))


def _add(grouped, project_id, day, kind, ref):
    item = grouped.setdefault((project_id, day, kind), {"count": 0, "refs": {}})
    item["count"] += 1
    item["refs"][json.dumps(ref, sort_keys=True, separators=(",", ":"))] = ref


def _fact_kinds(document):
    if not isinstance(document, dict):
        return set()
    kinds = set()
    if document.get("urgency") == "high":
        kinds.add("urgent")
    requests = document.get("requests")
    if isinstance(requests, list) and any(
            isinstance(request, dict) and request.get("kind") == "request"
            and isinstance(request.get("action"), str) and request["action"].strip()
            for request in requests):
        kinds.add("task")
    meds = document.get("meds")
    if isinstance(meds, list) and any(
            isinstance(med, dict) and med.get("action") in MED_CHANGE_ACTIONS
            and med.get("subject") in (None, "patient") and med.get("status") != "planned"
            and med.get("negated") is not True and not med.get("unverified")
            for med in meds):
        kinds.add("rx_change")
    events = document.get("events")
    if isinstance(events, list):
        kinds.update(kind for kind in events if kind in EVENT_MARKS)
    return kinds


def _refs(item):
    return [item["refs"][key] for key in sorted(item["refs"])]


def _rebuild_day(db, day, *, now):
    start, end = _day_start(day), _day_start(day) + 86400
    grouped = {}
    rows = db.execute(
        """SELECT project_id,kind,message_id,signal_key FROM followup_items
           WHERE first_seen_at>=? AND first_seen_at<?""", (start, end)).fetchall()
    for row in rows:
        ref = {"message_id": row["message_id"]} if row["message_id"] is not None else {"signal_key": row["signal_key"]}
        _add(grouped, row["project_id"], day, row["kind"], ref)
    messages = db.execute(
        """SELECT message_id,project_id FROM messages
           WHERE posted_at_ts>=? AND posted_at_ts<?""", (start, end)).fetchall()
    import mcs_queries
    for message in messages:
        _add(grouped, message["project_id"], day, "post", {"message_id": message["message_id"]})
        facts = mcs_queries.current_message_facts(db, message["message_id"])
        for kind in sorted(_fact_kinds(facts)):
            _add(grouped, message["project_id"], day, kind, {"message_id": message["message_id"]})
    wanted = {}
    for (project_id, mark_day, kind), item in grouped.items():
        refs = _refs(item)
        wanted[(project_id, mark_day, kind)] = (item["count"], json.dumps(refs, separators=(",", ":")))
    existing = db.execute("SELECT project_id,kind,count,source_refs FROM patient_day_marks WHERE day=?", (day,)).fetchall()
    for row in existing:
        key = (row["project_id"], day, row["kind"])
        if key not in wanted:
            db.execute("DELETE FROM patient_day_marks WHERE project_id=? AND day=? AND kind=?", key)
    for key, (count, refs) in sorted(wanted.items()):
        db.execute(
            """INSERT INTO patient_day_marks(project_id,day,kind,count,source_refs,updated_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(project_id,day,kind) DO UPDATE SET
                 count=excluded.count,source_refs=excluded.source_refs,updated_at=excluded.updated_at
               WHERE patient_day_marks.count!=excluded.count
                  OR patient_day_marks.source_refs!=excluded.source_refs""",
            (*key, count, refs, now))
    return len(wanted)


def _touched_days(db, state, floor_wall):
    days = set()
    max_message, max_revision, max_artifact = state["message_scan"], state["revision_scan"], state["artifact_scan"]
    rows = db.execute(
        "SELECT message_id,posted_at_ts,first_seen FROM messages WHERE first_seen>? AND first_seen>=?",
        (max_message, floor_wall)).fetchall()
    for row in rows:
        max_message = max(max_message, row["first_seen"] or 0)
        if row["posted_at_ts"] is not None:
            days.add(_day(row["posted_at_ts"]))
    rows = db.execute(
        """SELECT r.observed_at,m.posted_at_ts FROM message_revisions r
           JOIN messages m ON m.message_id=r.message_id
           WHERE r.observed_at>? AND r.observed_at>=?""", (max_revision, floor_wall)).fetchall()
    for row in rows:
        max_revision = max(max_revision, row["observed_at"] or 0)
        if row["posted_at_ts"] is not None:
            days.add(_day(row["posted_at_ts"]))
    rows = db.execute(
        f"""SELECT a.artifact_id,m.posted_at_ts FROM artifacts a
            JOIN messages m ON m.message_id=a.message_id
            WHERE a.artifact_id>? AND a.created_at>=? AND a.kind IN ({FACT_KINDS_SQL})""",
        (max_artifact, floor_wall)).fetchall()
    for row in rows:
        max_artifact = max(max_artifact, row["artifact_id"])
        if row["posted_at_ts"] is not None:
            days.add(_day(row["posted_at_ts"]))
    return days, {"message_scan": max_message, "revision_scan": max_revision, "artifact_scan": max_artifact}


def sync(db, *, now=None):
    """Refresh only days touched by newly stored posts, edits, or new fact artifacts.

    Source refs are message/signal ids only. A day whose inputs did not change keeps both
    its row values and ``updated_at``; rebuilding one extraction therefore rewrites only
    the days of the affected posts.
    """
    now = time.time() if now is None else now
    floor_day = (datetime.fromtimestamp(now, JST).date() - timedelta(days=KEEP_DAYS - 1)).isoformat()
    floor_wall = now - KEEP_DAYS * 86400
    state = _state(db)
    days, advanced = _touched_days(db, state, floor_wall)
    written = 0
    for day in sorted(day for day in days if day >= floor_day):
        written += _rebuild_day(db, day, now=now)
    changed = {key: value for key, value in advanced.items() if value != state[key]}
    if changed:
        _write_state(db, changed)
    db.execute("DELETE FROM patient_day_marks WHERE day<?", (floor_day,))
    return {"days": len(days), "rows": written}

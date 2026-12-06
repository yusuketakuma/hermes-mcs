"""Visits and staff commitments other than visits, read together as one day's schedule."""
from __future__ import annotations

import re
import time

import homecare_records as records
import homecare_store
import homecare_visits

FIELDS = ("staff_id", "kind", "event_date", "start_time", "end_time", "all_day", "title", "note")
_TIME = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")


def event(db, event_id):
    row = db.execute("SELECT e.*, s.name AS staff_name FROM staff_events e JOIN staff s USING(staff_id) "
                     "WHERE event_id=?", (event_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def _clean(db, registry, values, *, held_kind=None, held_staff=None):
    bad = records.unknown_fields(values, FIELDS)
    row = {"title": records.text_field(values, bad, "title", 100, required=True),
           "note": records.text_field(values, bad, "note", 500)}
    try:
        row["staff_id"] = records.record_id(values.get("staff_id"))
    except ValueError:
        bad.append("staff_id")
        row["staff_id"] = None
    row["kind"] = values.get("kind")
    if not isinstance(row["kind"], str) or row["kind"] not in registry.event_kinds and row["kind"] != held_kind:
        bad.append("kind")
    row["event_date"] = values.get("event_date")
    if not records.calendar_date(row["event_date"]):
        bad.append("event_date")
    row["all_day"] = bool(values.get("all_day"))
    for field in ("start_time", "end_time"):
        row[field] = values.get(field) or None
        if row[field] is not None and (not isinstance(row[field], str) or not _TIME.fullmatch(row[field])):
            bad.append(field)
    if row["all_day"]:
        if row["start_time"] is not None or row["end_time"] is not None:
            bad.extend(("start_time", "end_time"))
    elif row["start_time"] is None or row["end_time"] is None or row["end_time"] <= row["start_time"]:
        bad.extend(("start_time", "end_time"))
    if row["staff_id"] is not None and db.execute(
            "SELECT 1 FROM staff WHERE staff_id=? AND (active=1 OR staff_id=?)",
            (row["staff_id"], held_staff)).fetchone() is None:
        bad.append("staff_id")
    if bad:
        raise records.InvalidFields(bad)
    return row


def create_tx(db, registry, values, *, actor):
    """The checked staff-event creation inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("staff event write outside transaction")
    records.require_actor(db, actor)
    row = _clean(db, registry, values)
    now = time.time()
    event_id = db.execute(f"INSERT INTO staff_events({','.join(row)},created_at,updated_at) VALUES"
                          f"({','.join('?' * len(row))},?,?)", (*row.values(), now, now)).lastrowid
    created = event(db, event_id)
    homecare_store.audit(db, actor, "staff_event.create", event_id, None, created)
    return created


def create(db, registry, values, *, actor):
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    with homecare_store.transaction(db):
        return create_tx(db, registry, values, actor=actor)


def update_tx(db, registry, event_id, values, *, expected_version, actor):
    """The checked staff-event update inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("staff event write outside transaction")
    if type(expected_version) is not int:
        raise records.InvalidFields(["values"])
    records.require_actor(db, actor)
    before = event(db, event_id)
    if before["version"] != expected_version:
        raise homecare_store.Conflict("version_conflict")
    row = _clean(db, registry, {field: before[field] for field in FIELDS} | values,
                 held_kind=before["kind"], held_staff=before["staff_id"])
    db.execute(f"UPDATE staff_events SET {','.join(f'{field}=?' for field in row)},version=version+1,updated_at=? "
               "WHERE event_id=? AND version=?", (*row.values(), time.time(), event_id, expected_version))
    after = event(db, event_id)
    homecare_store.audit(db, actor, "staff_event.update", event_id, before, after)
    return after


def update(db, registry, event_id, values, *, expected_version, actor):
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    with homecare_store.transaction(db):
        return update_tx(db, registry, event_id, values, expected_version=expected_version, actor=actor)


def events_for_day(db, day):
    return [dict(row) for row in db.execute(
        "SELECT e.*, s.name AS staff_name FROM staff_events e JOIN staff s USING(staff_id) "
        "WHERE event_date=? ORDER BY all_day DESC,start_time,event_id", (day,))]


def for_day(db, registry, day):
    """Visits and staff events together, sorted as a person reads the day."""
    visit_rows = homecare_visits.for_day(db, day)
    event_rows = events_for_day(db, day)
    items = [{"type": "visit", "sort_time": row["start_time"], "all_day": False, "visit": row} for row in visit_rows]
    items += [{"type": "event", "sort_time": row["start_time"], "all_day": bool(row["all_day"]), "event": row}
              for row in event_rows]
    items.sort(key=lambda row: (not row["all_day"] and row["sort_time"] is None, row["sort_time"] or "",
                                0 if row["type"] == "event" else 1,
                                row[row["type"]].get("event_id") or row[row["type"]].get("visit_id")))
    return {"visits": visit_rows, "events": event_rows, "items": items}


def visit_conflicts(db, registry, staff_id, day, start_time):
    """Blocking staff events that overlap a planned visit; untimed visits conflict with any blocking event that day."""
    if staff_id is None:
        return []
    rows = db.execute("SELECT * FROM staff_events WHERE staff_id=? AND event_date=?", (staff_id, day))
    answer = []
    for row in rows:
        if row["kind"] not in registry.unavailable_events:
            continue
        if row["all_day"] or start_time is None or row["start_time"] <= start_time < row["end_time"]:
            answer.append(dict(row))
    return answer

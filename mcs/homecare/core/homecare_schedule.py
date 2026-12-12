"""Visits and staff commitments other than visits, read together as one day's schedule."""
from __future__ import annotations

import time

import homecare_records as records
import homecare_store
import homecare_visits

FIELDS = ("staff_id", "kind", "event_date", "start_time", "end_time", "all_day", "title", "note")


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
        if row[field] is not None and not records.clock_time(row[field]):
            bad.append(field)
    # Two well-formed times whose end comes before the start describe an event running past midnight.
    crosses_midnight = (not row["all_day"] and "start_time" not in bad and "end_time" not in bad
                        and row["start_time"] is not None and row["end_time"] is not None
                        and row["end_time"] < row["start_time"])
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
        if crosses_midnight and set(bad) == {"start_time", "end_time"}:
            raise _crosses_midnight()
        raise records.InvalidFields(bad)
    return row


def _crosses_midnight():
    """One row holds one day: an event past midnight is entered as two rows, up to 23:59 and from 00:00 next day."""
    refused = ValueError("event_crosses_midnight")
    refused.fields = ["end_time", "start_time"]
    return refused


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


def delete(db, event_id, *, expected_version, actor):
    """Remove a wrongly entered staff event at the version the caller saw; the audit keeps what it held."""
    if type(expected_version) is not int:
        raise records.InvalidFields(["expected_version"])
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = event(db, event_id)
        if before["version"] != expected_version:
            raise homecare_store.Conflict("version_conflict")
        db.execute("DELETE FROM staff_events WHERE event_id=? AND version=?", (event_id, expected_version))
        homecare_store.audit(db, actor, "staff_event.delete", event_id, before, None)
    return before


def events_for_day(db, day):
    """One day's staff events: all-day ones first, then by start time (the day screen sorts the same way)."""
    return [dict(row) for row in db.execute(
        "SELECT e.*, s.name AS staff_name FROM staff_events e JOIN staff s USING(staff_id) "
        "WHERE event_date=? ORDER BY all_day DESC,start_time,event_id", (day,))]


def for_day(db, day):
    """Visits and staff events of one day; the screen merges them with the day's rounds by time."""
    return {"visits": homecare_visits.for_day(db, day), "events": events_for_day(db, day)}


def _blocks(registry, event_row, start_time):
    """Whether a blocking staff event covers a visit starting at ``start_time`` (end exclusive; untimed visits always)."""
    return event_row["kind"] in registry.unavailable_events and (
        event_row["all_day"] or start_time is None or event_row["start_time"] <= start_time < event_row["end_time"])


def visit_conflicts(db, registry, staff_id, day, start_time):
    """Blocking staff events that overlap a planned visit; untimed visits conflict with any blocking event that day."""
    if staff_id is None:
        return []
    rows = db.execute("SELECT * FROM staff_events WHERE staff_id=? AND event_date=? ORDER BY all_day DESC,start_time,event_id",
                      (staff_id, day))
    return [dict(row) for row in rows if _blocks(registry, row, start_time)]


def event_conflicts(db, registry, event_row):
    """The staff member's planned visits that a blocking event overlaps: the same rule as visit_conflicts, reversed."""
    rows = db.execute("SELECT v.visit_id,v.kind,v.start_time,p.name AS patient_name FROM visits v JOIN patients p USING(patient_id) "
                      "WHERE v.staff_id=? AND v.visit_date=? AND v.status='planned' "
                      "ORDER BY v.start_time IS NULL,v.start_time,v.visit_id", (event_row["staff_id"], event_row["event_date"]))
    return [dict(row) for row in rows if _blocks(registry, event_row, row["start_time"])]


DEFAULT_VISIT_MINUTES = 60  # 所要時間の列は #639 が決めるまでの目安


def free_slots(db, registry, day, minutes, *, kind=None, staff_ids=None, horizon_days=1):
    """Staff members' open windows of at least ``minutes`` on ``day`` (up to horizon_days, at most 7).

    Working hours come from the member's availability (#441); visits occupy their start plus the
    provisional 60 minutes (#639 decides real durations); blocking events occupy their own span.
    Windows where travel time cannot be estimated are not adjusted — positions and the office's
    travel factor are #694's reading. A read only: nothing leaves the machine."""
    import datetime
    import homecare_availability as availability
    first = datetime.date.fromisoformat(day)
    horizon = min(max(horizon_days, 1), 7)
    qualified = None
    if kind:
        needed = set()
        for module in registry.modules:
            needed.update(module.done_requires.get(kind, ()))
        if needed:
            qualified = {row["staff_id"] for row in db.execute("SELECT staff_id FROM staff WHERE active=1") if
                         needed & set(_qualifications_of(db, row["staff_id"]))}
    staff_rows = db.execute("SELECT staff_id FROM staff WHERE active=1").fetchall()
    out = {}
    for staff_row in staff_rows:
        staff_id = staff_row["staff_id"]
        if staff_ids and staff_id not in staff_ids:
            continue
        if qualified is not None and staff_id not in qualified:
            continue
        availability_row = availability.of_staff(db, staff_id)
        days = {int(d) for d in availability_row["weekdays"].split(",") if d != ""}
        windows = []
        for offset in range(horizon):
            current = first + datetime.timedelta(days=offset)
            if current.weekday() not in days:
                continue
            day_text = current.isoformat()
            busy = []
            import homecare_meetings as meetings
            for meeting in meetings.staff_busy_rows(db, staff_id, day_text):
                if meeting["start_time"] and meeting["end_time"]:
                    busy.append((_minutes_of(meeting["start_time"]), _minutes_of(meeting["end_time"])))
                else:
                    busy.append((0, 24 * 60))
            for event in db.execute("SELECT * FROM staff_events WHERE staff_id=? AND event_date=?",
                                    (staff_id, day_text)):
                if event["all_day"]:
                    busy.append((0, 24 * 60))
                elif event["start_time"] and event["end_time"]:
                    busy.append((_minutes_of(event["start_time"]), _minutes_of(event["end_time"])))
            for visit in db.execute(
                    "SELECT start_time FROM visits WHERE staff_id=? AND visit_date=? AND status='planned' AND start_time IS NOT NULL",
                    (staff_id, day_text)):
                start_min = _minutes_of(visit["start_time"])
                busy.append((start_min, start_min + DEFAULT_VISIT_MINUTES))
            busy.sort()
            cursor = _minutes_of(availability_row["start_time"])
            close = _minutes_of(availability_row["end_time"])
            for start_min, end_min in busy + [(close, close)]:
                if start_min - cursor >= minutes:
                    windows.append({"date": day_text, "start": _clock(cursor), "end": _clock(start_min),
                                    "minutes": start_min - cursor})
                cursor = max(cursor, end_min)
        if windows:
            out[staff_id] = windows
    return {"day": day, "minutes": minutes, "staff": out, "note": "所要時間は60分の目安"}


def _minutes_of(text):
    hour, minute = text.split(":")
    return int(hour) * 60 + int(minute)


def _clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _qualifications_of(db, staff_id):
    return [row[0] for row in db.execute("SELECT code FROM staff_qualifications WHERE staff_id=?", (staff_id,))]

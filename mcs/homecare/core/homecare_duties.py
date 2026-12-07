"""On-duty time windows of staff (#546): notifications also reach the duty staff's route."""
from __future__ import annotations

import time

import homecare_records as records
import homecare_store


def _minutes(value):
    if type(value) is not int or not 0 <= value <= 1439:
        raise ValueError("invalid_fields")
    return value


def create(db, staff_id, start_min, end_min, *, actor):
    """Register one daily duty window for active staff, as an administrator.

    ``start_min``/``end_min`` are minutes after midnight in the office timezone;
    a window with start after end spans midnight (20:00-08:00 is 1200 to 480).
    """
    start_min, end_min = _minutes(start_min), _minutes(end_min)
    if start_min == end_min:
        raise ValueError("invalid_fields")
    now = time.time()
    with homecare_store.transaction(db):
        records.require_actor(db, actor, admin=True)
        staff = db.execute("SELECT staff_id FROM staff WHERE staff_id=? AND active=1", (staff_id,)).fetchone()
        if staff is None:
            raise ValueError("not_found")
        cur = db.execute(
            "INSERT INTO staff_duties(staff_id,start_min,end_min,created_by,created_at) VALUES(?,?,?,?,?)",
            (staff_id, start_min, end_min, actor, now))
        duty_id = cur.lastrowid
        row = db.execute("SELECT * FROM staff_duties WHERE duty_id=?", (duty_id,)).fetchone()
        homecare_store.audit(db, actor, "staff_duty.create", duty_id, None, dict(row))
        return dict(row)


def end(db, duty_id, *, actor):
    """End one active duty window as an administrator; ended rows never resolve again."""
    with homecare_store.transaction(db):
        records.require_actor(db, actor, admin=True)
        before = db.execute("SELECT * FROM staff_duties WHERE duty_id=? AND ended_at IS NULL",
                            (duty_id,)).fetchone()
        if before is None:
            raise ValueError("not_found")
        now = time.time()
        db.execute("UPDATE staff_duties SET ended_at=?,ended_by=? WHERE duty_id=? AND ended_at IS NULL",
                   (now, actor, duty_id))
        after = db.execute("SELECT * FROM staff_duties WHERE duty_id=?", (duty_id,)).fetchone()
        homecare_store.audit(db, actor, "staff_duty.end", duty_id, dict(before), dict(after))
        return dict(after)


def duties_of(db, staff_id) -> list:
    """Active duty windows of one staff member, in registration order."""
    return [dict(row) for row in db.execute(
        "SELECT * FROM staff_duties WHERE staff_id=? AND ended_at IS NULL ORDER BY duty_id",
        (staff_id,))]


def _covers(row, minute) -> bool:
    start, end = row["start_min"], row["end_min"]
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def duty_staff_ids(db, minute) -> list:
    """The active staff on duty at ``minute`` after midnight (office-local clock)."""
    if type(minute) is not int or not 0 <= minute <= 1439:
        return []
    return [row["staff_id"] for row in db.execute(
        """SELECT DISTINCT d.staff_id, d.start_min, d.end_min FROM staff_duties d JOIN staff s USING(staff_id)
           WHERE d.ended_at IS NULL AND s.active=1 ORDER BY d.staff_id""")
        if _covers(row, minute)]

"""職員の稼働曜日・時間帯・1日の目安件数: 予定の確かめの目安で、勤怠管理ではない。"""

import homecare_records as records
from homecare_store import Conflict, audit

DEFAULTS = {"weekdays": "0,1,2,3,4", "start_time": "09:00", "end_time": "18:00", "daily_target": 8}


def of_staff(db, staff_id):
    row = db.execute("SELECT * FROM staff_availability WHERE staff_id=?", (staff_id,)).fetchone()
    if row is None:
        return {"staff_id": staff_id, **DEFAULTS, "version": 0}
    return dict(row)


def all_staff(db):
    return {row["staff_id"]: dict(row) for row in db.execute("SELECT * FROM staff_availability")}


def set_tx(db, staff_id, values, *, expected_version, actor):
    """Write one member's availability; the unsaved row is version 0 like the settings."""
    if not db.execute("SELECT 1 FROM staff WHERE staff_id=?", (staff_id,)).fetchone():
        raise ValueError("not_found")
    bad = []
    weekdays = values.get("weekdays", "")
    if not isinstance(weekdays, str) or not weekdays or any(d not in "0123456" for d in weekdays.replace(",", "")):
        bad.append("weekdays")
    start, end = values.get("start_time", ""), values.get("end_time", "")
    import re
    clock = re.compile(r"^[0-2][0-9]:[0-5][0-9]$")
    if not isinstance(start, str) or not clock.match(start) or not isinstance(end, str) or not clock.match(end) or end <= start:
        bad.append("start_time")
    target = values.get("daily_target")
    if type(target) is not int or not 1 <= target <= 40:
        bad.append("daily_target")
    if bad:
        raise records.InvalidFields(bad)
    row = db.execute("SELECT version FROM staff_availability WHERE staff_id=?", (staff_id,)).fetchone()
    stored = row["version"] if row else 0
    if expected_version != stored:
        raise Conflict("version_conflict")
    if row:
        db.execute("UPDATE staff_availability SET weekdays=?,start_time=?,end_time=?,daily_target=?,version=version+1 "
                   "WHERE staff_id=?", (weekdays, start, end, target, staff_id))
    else:
        db.execute("INSERT INTO staff_availability(staff_id,weekdays,start_time,end_time,daily_target) VALUES(?,?,?,?,?)",
                   (staff_id, weekdays, start, end, target))
    audit(db, actor, "availability.update", staff_id, None,
          {"weekdays": weekdays, "start_time": start, "end_time": end, "daily_target": target})


def warnings_for_visit(db, visit):
    """Availability warnings for one planned visit: outside the member's working days or hours, or the day
    already carries more than the member's target. Never refuses a write; unassigned visits have none."""
    staff_id = visit.get("staff_id")
    if staff_id is None or visit.get("status") != "planned":
        return []
    availability = of_staff(db, staff_id)
    import datetime
    day = datetime.date.fromisoformat(visit["visit_date"])
    out = []
    days = {int(d) for d in availability["weekdays"].split(",") if d != ""}
    if day.weekday() not in days:
        out.append({"code": "outside_working_day", "label": "稼働の曜日ではありません"})
    start_time = visit.get("start_time")
    if start_time and (start_time < availability["start_time"] or start_time >= availability["end_time"]):
        out.append({"code": "outside_working_hours", "label": "稼働の時間帯の外です"})
    count = db.execute(
        "SELECT count(*) AS n FROM visits WHERE staff_id=? AND visit_date=? AND status='planned'",
        (staff_id, visit["visit_date"])).fetchone()["n"]
    rounds = db.execute(
        "SELECT count(*) AS n FROM visit_rounds WHERE staff_id=? AND round_date=? AND status='planned'",
        (staff_id, visit["visit_date"])).fetchone()["n"] if _has_rounds(db) else 0
    # 施設の訪問は1ユニットを1件と数える（所有者の決定 2026-12-07）
    if count + rounds > availability["daily_target"]:
        out.append({"code": "over_daily_target", "label": "1日の目安の件数を超えています", "count": count + rounds,
                    "target": availability["daily_target"]})
    return out


def _has_rounds(db):
    try:
        db.execute("SELECT 1 FROM visit_rounds LIMIT 1")
        return True
    except Exception:
        return False

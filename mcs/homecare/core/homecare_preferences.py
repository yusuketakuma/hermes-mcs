"""患者の都合: 曜日・時間帯の希望（#640）。予定の確かめの目安で、強制はしない。"""
import datetime

import homecare_records as records
from homecare_store import Conflict, audit


def of_patient(db, patient_id):
    row = db.execute("SELECT * FROM patient_preferences WHERE patient_id=?", (patient_id,)).fetchone()
    if row is None:
        return {"patient_id": patient_id, "preferred_weekdays": "", "preferred_start": "", "preferred_end": "",
                "avoid_note": "", "version": 0}
    return dict(row)


def set_tx(db, patient_id, values, *, expected_version, actor):
    records.require_actor(db, actor)
    if not db.execute("SELECT 1 FROM patients WHERE patient_id=?", (patient_id,)).fetchone():
        raise ValueError("not_found")
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    bad = []
    weekdays = values.get("preferred_weekdays") or ""
    if weekdays and not records.weekday_list(weekdays):
        bad.append("preferred_weekdays")
    start, end = values.get("preferred_start") or "", values.get("preferred_end") or ""
    for value, field in ((start, "preferred_start"), (end, "preferred_end")):
        if value and not records.clock_time(value):
            bad.append(field)
    if start and end and records.clock_time(start) and records.clock_time(end) and end <= start:
        bad.append("preferred_end")
    note = records.text_field(values, bad, "avoid_note", 200)
    if bad:
        raise records.InvalidFields(sorted(set(bad)))
    row = db.execute("SELECT version FROM patient_preferences WHERE patient_id=?", (patient_id,)).fetchone()
    stored = row["version"] if row else 0
    if expected_version != stored:
        raise Conflict("version_conflict")
    if row:
        db.execute("UPDATE patient_preferences SET preferred_weekdays=?,preferred_start=?,preferred_end=?,"
                   "avoid_note=?,version=version+1 WHERE patient_id=?", (weekdays, start, end, note, patient_id))
    else:
        db.execute("INSERT INTO patient_preferences(patient_id,preferred_weekdays,preferred_start,preferred_end,"
                   "avoid_note) VALUES(?,?,?,?,?)", (patient_id, weekdays, start, end, note))
    audit(db, actor, "preferences.update", patient_id, None,
          {"preferred_weekdays": weekdays, "preferred_start": start, "preferred_end": end})


def warnings_for_visit(db, visit):
    """Warnings when a planned visit falls outside the patient's stated preferences; never refuses."""
    row = db.execute("SELECT * FROM patient_preferences WHERE patient_id=?", (visit.get("patient_id"),)).fetchone()
    if row is None or visit.get("status") != "planned":
        return []
    out = []
    if row["preferred_weekdays"]:
        days = {int(d) for d in row["preferred_weekdays"].split(",") if d != ""}
        if days and datetime.date.fromisoformat(visit["visit_date"]).weekday() not in days:
            out.append({"code": "outside_preferred_day", "label": "患者の希望の曜日ではありません"})
    start_time = visit.get("start_time")
    if start_time and row["preferred_start"] and start_time < row["preferred_start"]:
        out.append({"code": "before_preferred_hours", "label": "患者の希望の時間より早いです"})
    if start_time and row["preferred_end"] and start_time >= row["preferred_end"]:
        out.append({"code": "after_preferred_hours", "label": "患者の希望の時間より遅いです"})
    return out

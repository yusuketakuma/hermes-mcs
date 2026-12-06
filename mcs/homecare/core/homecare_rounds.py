"""施設・単位ごとの巡回と、そこに含まれる複数患者の訪問を1つの記録として扱う。"""
import re
import time

import homecare_absences
import homecare_facilities as facilities
import homecare_records as records
import homecare_store
import homecare_visits as visits

FIELDS = ("facility_id", "unit_id", "staff_id", "round_date", "start_time", "note", "kind", "patient_ids")
_TIME = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")


def _clean(db, registry, values):
    bad = records.unknown_fields(values, FIELDS)
    row = {"note": records.text_field(values, bad, "note", 500)}
    for field in ("facility_id", "unit_id", "staff_id"):
        try:
            row[field] = None if field in ("unit_id", "staff_id") and values.get(field) in (None, "") \
                else records.record_id(values.get(field))
        except ValueError:
            bad.append(field)
            row[field] = None
    row["round_date"] = values.get("round_date")
    if not records.calendar_date(row["round_date"]):
        bad.append("round_date")
    row["start_time"] = values.get("start_time") or None
    if row["start_time"] is not None and (not isinstance(row["start_time"], str)
                                          or not _TIME.fullmatch(row["start_time"])):
        bad.append("start_time")
    row["kind"] = values.get("kind")
    if not isinstance(row["kind"], str) or row["kind"] not in registry.visit_kinds:
        bad.append("kind")
    ids = values.get("patient_ids")
    if ids in (None, ""):
        ids = None
    elif not isinstance(ids, list) or len(ids) > 200:
        bad.append("patient_ids")
        ids = []
    else:
        cleaned = []
        for value in ids:
            try:
                patient = records.record_id(value)
                if patient not in cleaned:
                    cleaned.append(patient)
            except ValueError:
                bad.append("patient_ids")
        ids = cleaned
    if bad:
        raise records.InvalidFields(bad)
    facilities.require_facility(db, row["facility_id"])
    if row["unit_id"] is not None and db.execute(
            "SELECT 1 FROM facility_units WHERE unit_id=? AND facility_id=?",
            (row["unit_id"], row["facility_id"])).fetchone() is None:
        raise records.InvalidFields(["unit_id"])
    if row["staff_id"] is not None and db.execute(
            "SELECT 1 FROM staff WHERE staff_id=? AND active=1", (row["staff_id"],)).fetchone() is None:
        raise records.InvalidFields(["staff_id"])
    residents = facilities.resident_rows(db, today=row["round_date"], facility_id=row["facility_id"],
                                         unit_id=row["unit_id"])
    resident_ids = {stay["patient_id"] for stay in residents}
    if ids is None:
        absent = homecare_absences.active_on(db, row["round_date"], [stay["patient_id"] for stay in residents])
        ids = [stay["patient_id"] for stay in residents if stay["patient_id"] not in absent]
    if not ids or any(patient not in resident_ids for patient in ids):
        raise records.InvalidFields(["patient_ids"])
    return row, ids


def round_row(db, round_id):
    row = db.execute(
        "SELECT r.*, f.name AS facility_name,u.name AS unit_name,s.name AS staff_name FROM visit_rounds r "
        "JOIN facilities f USING(facility_id) LEFT JOIN facility_units u ON u.unit_id=r.unit_id "
        "LEFT JOIN staff s USING(staff_id) WHERE r.round_id=?", (round_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def create(db, registry, values, *, actor):
    """Create one unit-level round and its checked per-patient visit rows in one transaction."""
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    with homecare_store.transaction(db):
        row, patient_ids = _clean(db, registry, values)
        records.require_actor(db, actor)
        now = time.time()
        round_id = db.execute(
            "INSERT INTO visit_rounds(facility_id,unit_id,staff_id,round_date,start_time,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (row["facility_id"], row["unit_id"], row["staff_id"], row["round_date"], row["start_time"],
             row["note"], now, now)).lastrowid
        created_visits = []
        for patient_id in patient_ids:
            created_visits.append(visits.create_tx(db, registry, {
                "patient_id": patient_id, "staff_id": row["staff_id"], "kind": row["kind"],
                "visit_date": row["round_date"], "start_time": row["start_time"], "note": row["note"],
                "round_id": round_id}, actor=actor))
        created = round_row(db, round_id)
        created["visits"] = created_visits
        homecare_store.audit(db, actor, "visit_round.create", round_id, None,
                             {key: created[key] for key in ("facility_id", "unit_id", "staff_id", "round_date",
                                                            "start_time", "status", "note")})
    return created


def for_day(db, round_date, *, facility_id=None):
    """Rounds on one day with their patient visits, unit first and then round order."""
    if not records.calendar_date(round_date):
        raise ValueError("bad_request")
    params = [round_date]
    sql = ("SELECT r.*, f.name AS facility_name,u.name AS unit_name,s.name AS staff_name FROM visit_rounds r "
           "JOIN facilities f USING(facility_id) LEFT JOIN facility_units u ON u.unit_id=r.unit_id "
           "LEFT JOIN staff s USING(staff_id) WHERE r.round_date=?")
    if facility_id is not None:
        sql += " AND r.facility_id=?"
        params.append(facility_id)
    rows = [dict(row) for row in db.execute(sql + " ORDER BY f.name,r.unit_id IS NULL,r.unit_id,r.start_time IS NULL,"
                                            "r.start_time,r.round_id", params)]
    for row in rows:
        row["visits"] = [dict(visit) for visit in db.execute(
            "SELECT v.*,p.name AS patient_name,p.kana,s.name AS staff_name,r.room_label,r.round_order "
            "FROM visits v JOIN patients p USING(patient_id) LEFT JOIN staff s USING(staff_id) "
            "LEFT JOIN patient_residencies r ON r.patient_id=v.patient_id AND r.started_on<=v.visit_date "
            "AND (r.ended_on IS NULL OR r.ended_on>=v.visit_date) "
            "WHERE v.round_id=? ORDER BY r.round_order IS NULL,r.round_order,r.room_label,p.kana,p.name,v.visit_id",
            (row["round_id"],))]
    return rows


def set_status(db, registry, round_id, status, *, actor):
    """Complete or cancel a planned round and its unchecked child visits in one transaction."""
    if status not in ("done", "cancelled"):
        raise ValueError("bad_request")
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = round_row(db, round_id)
        if before["status"] != "planned":
            raise ValueError("round_not_planned")
        children = [dict(row) for row in db.execute(
            "SELECT visit_id,status,version FROM visits WHERE round_id=? ORDER BY visit_id", (round_id,))]
        if status == "done":
            for child in children:
                if child["status"] != "cancelled":
                    visits.update_tx(db, registry, child["visit_id"], {"status": "done"},
                                     expected_version=child["version"], actor=actor)
        else:
            if any(child["status"] == "done" for child in children):
                raise homecare_store.Conflict("round_has_done_visits")
            for child in children:
                if child["status"] == "planned":
                    visits.update_tx(db, registry, child["visit_id"], {"status": "cancelled"},
                                     expected_version=child["version"], actor=actor)
        db.execute("UPDATE visit_rounds SET status=?,version=version+1,updated_at=? WHERE round_id=? AND version=?",
                   (status, time.time(), round_id, before["version"]))
        after = round_row(db, round_id)
        homecare_store.audit(db, actor, f"visit_round.{status}", round_id, before, after)
    return after

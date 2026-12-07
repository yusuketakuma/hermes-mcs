"""施設・ユニットごとの巡回と、そこに含まれる複数患者の訪問を1つの記録として扱う。"""
import re
import time

import homecare_absences
import homecare_facilities as facilities
import homecare_records as records
import homecare_store
import homecare_visits as visits

FIELDS = ("facility_id", "unit_id", "staff_id", "round_date", "start_time", "note", "kind", "patient_ids")
EDIT_FIELDS = ("staff_id", "start_time", "note")
_TIME = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")


def _named(patient_ids):
    """Field names that tell the screen which residents a refusal is about."""
    return [f"patient:{patient}" for patient in patient_ids]


def _optional_id(values, bad, field):
    try:
        return None if values.get(field) in (None, "") else records.record_id(values.get(field))
    except ValueError:
        bad.append(field)
        return None


def _start_time(values, bad):
    value = values.get("start_time") or None
    if value is not None and (not isinstance(value, str) or not _TIME.fullmatch(value)):
        bad.append("start_time")
    return value


def _require_staff(db, staff_id, held=None):
    if staff_id is not None and staff_id != held and db.execute(
            "SELECT 1 FROM staff WHERE staff_id=? AND active=1", (staff_id,)).fetchone() is None:
        raise records.InvalidFields(["staff_id"])


def _patient_ids(values, bad):
    ids = values.get("patient_ids")
    if ids in (None, ""):
        return None
    if not isinstance(ids, list) or len(ids) > 200:
        bad.append("patient_ids")
        return []
    cleaned = []
    for value in ids:
        try:
            patient = records.record_id(value)
        except ValueError:
            bad.append("patient_ids")
            continue
        if patient not in cleaned:
            cleaned.append(patient)
    return cleaned


def _clean(db, registry, values):
    bad = records.unknown_fields(values, FIELDS)
    row = {"note": records.text_field(values, bad, "note", 500), "unit_id": _optional_id(values, bad, "unit_id"),
           "staff_id": _optional_id(values, bad, "staff_id"), "start_time": _start_time(values, bad)}
    try:
        row["facility_id"] = records.record_id(values.get("facility_id"))
    except ValueError:
        bad.append("facility_id")
    row["round_date"] = values.get("round_date")
    if not records.calendar_date(row["round_date"]):
        bad.append("round_date")
    row["kind"] = values.get("kind")
    if not isinstance(row["kind"], str) or row["kind"] not in registry.visit_kinds:
        bad.append("kind")
    ids = _patient_ids(values, bad)
    if bad:
        raise records.InvalidFields(bad)
    if not facilities.require_facility(db, row["facility_id"])["active"]:
        raise records.InvalidFields(["facility_id"])
    if row["unit_id"] is not None and db.execute(
            "SELECT 1 FROM facility_units WHERE unit_id=? AND facility_id=? AND active=1",
            (row["unit_id"], row["facility_id"])).fetchone() is None:
        raise records.InvalidFields(["unit_id"])
    _require_staff(db, row["staff_id"])
    return row, ids


def _choose(db, row, ids):
    """The residents the round visits, with the ones it left out (default) or the absent ones it was asked to include.

    By default only residents whose service is active and who are not absent go in; the others are left out
    and named, each with its absence kind and patient status, as the facility candidates list shows them."""
    residents = {stay["patient_id"]: stay for stay in facilities.resident_rows(
        db, today=row["round_date"], facility_id=row["facility_id"], unit_id=row["unit_id"])}
    absent = homecare_absences.active_on(db, row["round_date"], list(residents))
    if ids is None:
        ids = [patient for patient in residents
               if patient not in absent and residents[patient]["patient_status"] == "active"]
        left_out = [patient for patient in residents if patient not in ids]
    else:
        outside = [patient for patient in ids if patient not in residents]
        if outside:
            raise records.InvalidFields(["patient_ids", *_named(outside)])
        left_out = []
    if not ids:
        raise records.InvalidFields(["patient_ids"])

    def note(patient):
        return {"patient_id": patient, "name": residents[patient]["name"],
                "absence_kind": absent[patient]["kind"] if patient in absent else None,
                "patient_status": residents[patient]["patient_status"]}
    return ids, [note(patient) for patient in left_out], [note(patient) for patient in ids if patient in absent]


def round_row(db, round_id):
    row = db.execute(
        "SELECT r.*, f.name AS facility_name,u.name AS unit_name,s.name AS staff_name FROM visit_rounds r "
        "JOIN facilities f USING(facility_id) LEFT JOIN facility_units u ON u.unit_id=r.unit_id "
        "LEFT JOIN staff s USING(staff_id) WHERE r.round_id=?", (round_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def _audited(row):
    return {key: row[key] for key in ("facility_id", "unit_id", "staff_id", "round_date", "start_time", "status", "note")}


def create(db, registry, values, *, actor):
    """Create one unit-level round and its checked per-patient visit rows in one transaction.

    Without ``patient_ids`` absent residents and residents whose service is not active (suspended or ended) are
    left out and listed in ``skipped``; absent residents chosen on
    purpose are listed in ``absent``.  A second planned round for the same place, day and time is refused.
    """
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    with homecare_store.transaction(db):
        row, patient_ids = _clean(db, registry, values)
        records.require_actor(db, actor)
        patient_ids, skipped, absent = _choose(db, row, patient_ids)
        _refuse_duplicate(db, row, row["start_time"])
        now = time.time()
        round_id = db.execute(
            "INSERT INTO visit_rounds(facility_id,unit_id,staff_id,round_date,start_time,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (row["facility_id"], row["unit_id"], row["staff_id"], row["round_date"], row["start_time"],
             row["note"], now, now)).lastrowid
        created_visits = [visits.create_tx(db, registry, {
            "patient_id": patient_id, "staff_id": row["staff_id"], "kind": row["kind"],
            "visit_date": row["round_date"], "start_time": row["start_time"], "note": row["note"],
            "round_id": round_id}, actor=actor) for patient_id in patient_ids]
        created = round_row(db, round_id)
        homecare_store.audit(db, actor, "visit_round.create", round_id, None, _audited(created))
    return {**created, "visits": created_visits, "skipped": skipped, "absent": absent}


def _planned(db, round_id, expected_version):
    if type(expected_version) is not int:
        raise records.InvalidFields(["expected_version"])
    before = round_row(db, round_id)
    if before["status"] != "planned":
        raise ValueError("round_not_planned")
    if before["version"] != expected_version:
        raise homecare_store.Conflict("version_conflict")
    return before


def _children(db, round_id):
    return [dict(row) for row in db.execute(
        "SELECT visit_id,patient_id,kind,staff_id,start_time,status,version FROM visits WHERE round_id=? "
        "ORDER BY visit_id", (round_id,))]


def _bump(db, round_id, version, sets="", args=()):
    db.execute(f"UPDATE visit_rounds SET {sets}version=version+1,updated_at=? WHERE round_id=? AND version=?",
               (*args, time.time(), round_id, version))


def _refuse_duplicate(db, place, start_time, *, own=None):
    """Refuse a second planned round for one place, day and start time; a round with no live visit does not count."""
    if db.execute("SELECT 1 FROM visit_rounds r WHERE facility_id=? AND unit_id IS ? AND round_date=? AND start_time IS ? "
                  "AND status='planned' AND round_id IS NOT ? "
                  "AND EXISTS(SELECT 1 FROM visits v WHERE v.round_id=r.round_id AND v.status!='cancelled')",
                  (place["facility_id"], place["unit_id"], place["round_date"], start_time, own)).fetchone():
        raise homecare_store.Conflict("round_already_planned")


def update(db, registry, round_id, values, *, expected_version, actor):
    """Change a planned round's staff, start time or note; its planned visits follow the new staff and time."""
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    bad = records.unknown_fields(values, EDIT_FIELDS)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = _planned(db, round_id, expected_version)
        merged = {field: before[field] for field in EDIT_FIELDS} | values
        row = {"staff_id": _optional_id(merged, bad, "staff_id"), "start_time": _start_time(merged, bad),
               "note": records.text_field(merged, bad, "note", 500)}
        if bad:
            raise records.InvalidFields(bad)
        _require_staff(db, row["staff_id"], held=before["staff_id"])
        if row["start_time"] != before["start_time"]:
            _refuse_duplicate(db, before, row["start_time"], own=round_id)
        _bump(db, round_id, expected_version, "staff_id=?,start_time=?,note=?,", tuple(row.values()))
        for child in _children(db, round_id):
            if child["status"] == "planned" and (child["staff_id"], child["start_time"]) != (row["staff_id"], row["start_time"]):
                visits.update_tx(db, registry, child["visit_id"], {"staff_id": row["staff_id"], "start_time": row["start_time"]},
                                 expected_version=child["version"], actor=actor, in_round=True)
        after = round_row(db, round_id)
        homecare_store.audit(db, actor, "visit_round.update", round_id, _audited(before), _audited(after))
    return after


def add(db, registry, round_id, values, *, expected_version, actor):
    """Add one more resident of the round's place to a planned round as a visit of its own."""
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    bad = records.unknown_fields(values, ("patient_id", "kind"))
    try:
        patient_id = records.record_id(values.get("patient_id"))
    except ValueError:
        bad.append("patient_id")
    if bad:
        raise records.InvalidFields(bad)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = _planned(db, round_id, expected_version)
        children = _children(db, round_id)
        if patient_id not in facilities.residents(db, today=before["round_date"], facility_id=before["facility_id"],
                                                  unit_id=before["unit_id"]) \
                or any(child["patient_id"] == patient_id and child["status"] != "cancelled" for child in children):
            raise records.InvalidFields(["patient_id", *_named([patient_id])])
        kind = values.get("kind") or next((child["kind"] for child in children), None)
        added = visits.create_tx(db, registry, {
            "patient_id": patient_id, "staff_id": before["staff_id"], "kind": kind, "visit_date": before["round_date"],
            "start_time": before["start_time"], "note": before["note"], "round_id": round_id}, actor=actor)
        _bump(db, round_id, expected_version)
        after = round_row(db, round_id)
        homecare_store.audit(db, actor, "visit_round.add", round_id, None, {"visit_id": added["visit_id"],
                                                                            "patient_id": patient_id})
        absence = homecare_absences.active_on(db, before["round_date"], [patient_id]).get(patient_id)
        name = records.get(db, "patient", patient_id)["name"]
    return {**after, "added": added, "absent": [] if absence is None else [
        {"patient_id": patient_id, "name": name, "absence_kind": absence["kind"]}]}


def candidates(db, round_date, *, facility_id, unit_id=None):
    """The residents a round on ``round_date`` can visit, in round order, each with that day's absence kind and status."""
    if not records.calendar_date(round_date):
        raise ValueError("bad_request")
    facilities.require_facility(db, facility_id)
    rows = facilities.resident_rows(db, today=round_date, facility_id=facility_id, unit_id=unit_id)
    absent = homecare_absences.active_on(db, round_date, [row["patient_id"] for row in rows])
    return [{key: row[key] for key in ("patient_id", "name", "kana", "birth_date", "unit_id", "room_label", "round_order",
                                       "patient_status")}
            | {"absence_kind": absent[row["patient_id"]]["kind"] if row["patient_id"] in absent else None}
            for row in rows]


def other_visits(db, created):
    """Warnings for the round's residents who already have another visit that day that is not cancelled."""
    return [{"code": "patient_has_visit", "patient_id": row["patient_id"], "patient_name": row["name"],
             "visit_id": row["visit_id"]} for row in db.execute(
        "SELECT v.visit_id,v.patient_id,p.name FROM visits v JOIN patients p USING(patient_id) "
        "WHERE v.visit_date=? AND v.status!='cancelled' AND v.round_id IS NOT ? AND v.patient_id IN "
        "(SELECT patient_id FROM visits WHERE round_id=? AND status!='cancelled') ORDER BY v.visit_id",
        (created["round_date"], created["round_id"], created["round_id"]))]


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
        absent = homecare_absences.active_on(db, round_date, [visit["patient_id"] for visit in row["visits"]])
        for visit in row["visits"]:
            visit["absence_kind"] = absent[visit["patient_id"]]["kind"] if visit["patient_id"] in absent else None
    return rows


def set_status(db, registry, round_id, status, *, expected_version, actor):
    """Complete or cancel a planned round and its unchecked child visits in one transaction.

    Completion needs the round's staff and at least one visit that is not cancelled; when any visit cannot be
    made done by the actor, nothing is written and ``fields`` names those residents.
    """
    if status not in ("done", "cancelled"):
        raise ValueError("bad_request")
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = _planned(db, round_id, expected_version)
        children = _children(db, round_id)
        if status == "done":
            if before["staff_id"] is None:
                raise records.InvalidFields(["staff_id"])
            if all(child["status"] == "cancelled" for child in children):
                raise ValueError("round_has_no_visits")
            refused = []
            for child in children:
                if child["status"] != "planned":
                    continue
                try:
                    visits.update_tx(db, registry, child["visit_id"],
                                     {"status": "done", "staff_id": child["staff_id"] or before["staff_id"]},
                                     expected_version=child["version"], actor=actor, in_round=True)
                except ValueError as error:
                    if str(error) != "visit_not_qualified":
                        raise
                    refused.append(child["patient_id"])
            if refused:
                error = ValueError("visit_not_qualified")
                error.fields = _named(refused)
                raise error
        else:
            if any(child["status"] == "done" for child in children):
                raise homecare_store.Conflict("round_has_done_visits")
            for child in children:
                if child["status"] == "planned":
                    visits.update_tx(db, registry, child["visit_id"], {"status": "cancelled"},
                                     expected_version=child["version"], actor=actor, in_round=True)
        _bump(db, round_id, expected_version, "status=?,", (status,))
        after = round_row(db, round_id)
        homecare_store.audit(db, actor, f"visit_round.{status}", round_id, before, after)
    return after

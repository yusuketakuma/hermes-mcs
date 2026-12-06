"""施設・単位・入居期間の台帳操作を監査つきで提供する。"""
import time

import homecare_store
import homecare_records as records
import homecare_visits as visits

# The one "resident on day D" rule for scopes, counts and lists: ended_on is the last day of residence,
# so a future start is not resident yet and a future end still is.  Bind the day twice.
RESIDENT_ON = "r.started_on<=? AND (r.ended_on IS NULL OR r.ended_on>=?)"


def _name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 100:
        raise ValueError("invalid_fields")
    return value.strip()


def _require_facility(db, facility_id):
    if db.execute("SELECT 1 FROM facilities WHERE facility_id=?", (facility_id,)).fetchone() is None:
        raise ValueError("not_found")


def create_facility(db, values, *, actor):
    """Create one facility and audit it."""
    values = values if isinstance(values, dict) else {}
    name, now = _name(values.get("name")), time.time()
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        cursor = db.execute("INSERT INTO facilities(name,active,created_at,updated_at) VALUES(?,1,?,?)", (name, now, now))
        row = {"facility_id": cursor.lastrowid, "name": name, "active": 1}
        homecare_store.audit(db, actor, "facility.create", cursor.lastrowid, None, row)
    return row


def create_unit(db, values, *, actor):
    """Create one unit inside its facility, its name unique there, and audit it."""
    values = values if isinstance(values, dict) else {}
    name, now = _name(values.get("name")), time.time()
    try:
        facility_id = records.record_id(values.get("facility_id"))
    except ValueError:
        raise ValueError("invalid_fields") from None
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        _require_facility(db, facility_id)
        if db.execute("SELECT 1 FROM facility_units WHERE facility_id=? AND name=?", (facility_id, name)).fetchone():
            raise records.InvalidFields(["name"])
        cursor = db.execute("INSERT INTO facility_units(facility_id,name,active,created_at,updated_at) VALUES(?,?,1,?,?)",
                            (facility_id, name, now, now))
        row = {"unit_id": cursor.lastrowid, "facility_id": facility_id, "name": name, "active": 1}
        homecare_store.audit(db, actor, "facility_unit.create", cursor.lastrowid, None, row)
    return row


def start_residency(db, values, *, actor):
    """Place a patient in a facility (and optionally a unit) from a day on; one residency at a time."""
    values = values if isinstance(values, dict) else {}
    bad = records.unknown_fields(values, ("patient_id", "facility_id", "unit_id", "started_on", "note"))
    ids = {}
    for field in ("patient_id", "facility_id", "unit_id"):
        try:
            ids[field] = None if field == "unit_id" and values.get(field) in (None, "") \
                else records.record_id(values.get(field))
        except ValueError:
            bad.append(field)
    started_on = values.get("started_on")
    if not records.calendar_date(started_on):
        bad.append("started_on")
    note = records.text_field(values, bad, "note", 200)
    if bad:
        raise records.InvalidFields(bad)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        records.get(db, "patient", ids["patient_id"])
        _require_facility(db, ids["facility_id"])
        if ids["unit_id"] is not None and db.execute(
                "SELECT 1 FROM facility_units WHERE unit_id=? AND facility_id=?",
                (ids["unit_id"], ids["facility_id"])).fetchone() is None:
            raise records.InvalidFields(["unit_id"])
        # An open residency, or a closed one still running on the new first day, must be ended first.
        if db.execute("SELECT 1 FROM patient_residencies WHERE patient_id=? AND (ended_on IS NULL OR ended_on>=?)",
                      (ids["patient_id"], started_on)).fetchone():
            raise homecare_store.Conflict("already_resident")
        row = {**ids, "started_on": started_on, "ended_on": None, "note": note}
        row["residency_id"] = db.execute(
            "INSERT INTO patient_residencies(patient_id,facility_id,unit_id,started_on,note) VALUES(?,?,?,?,?)",
            (ids["patient_id"], ids["facility_id"], ids["unit_id"], started_on, note)).lastrowid
        homecare_store.audit(db, actor, "residency.start", ids["patient_id"], None, row)
    return row


def end_residency(db, residency_id, ended_on, *, actor):
    """Close an open residency on its last day of residence, never before it started."""
    if not records.calendar_date(ended_on):
        raise records.InvalidFields(["ended_on"])
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = db.execute("SELECT residency_id,patient_id,facility_id,unit_id,started_on,ended_on,note "
                            "FROM patient_residencies WHERE residency_id=? AND ended_on IS NULL",
                            (residency_id,)).fetchone()
        if before is None:
            raise ValueError("not_found")
        before = dict(before)
        if ended_on < before["started_on"]:
            raise records.InvalidFields(["ended_on"])
        db.execute("UPDATE patient_residencies SET ended_on=? WHERE residency_id=?", (ended_on, residency_id))
        after = {**before, "ended_on": ended_on}
        homecare_store.audit(db, actor, "residency.end", before["patient_id"], before, after)
    return after


def residents(db, *, today, facility_id=None, unit_id=None):
    """Ledger patient ids resident on ``today``, in one facility or unit when one is named."""
    sql, args = "SELECT r.patient_id FROM patient_residencies r WHERE " + RESIDENT_ON, [today, today]
    for column, value in (("facility_id", facility_id), ("unit_id", unit_id)):
        if value is not None:
            sql += f" AND r.{column}=?"
            args.append(value)
    return {row[0] for row in db.execute(sql, args)}


def list_facilities(db, *, today=None):
    """Every facility with its units, the count resident on ``today`` and the residencies not yet ended."""
    today = today or visits.site_today()
    facilities = [dict(row) for row in db.execute(
        "SELECT f.facility_id,f.name,f.active,"
        f"(SELECT count(*) FROM patient_residencies r WHERE r.facility_id=f.facility_id AND {RESIDENT_ON}) AS residents "
        "FROM facilities f ORDER BY f.name,f.facility_id", (today, today))]
    units, stays = {}, {}
    for row in db.execute("SELECT unit_id,facility_id,name,active FROM facility_units ORDER BY name,unit_id"):
        units.setdefault(row["facility_id"], []).append(dict(row))
    for row in db.execute(
            "SELECT r.residency_id,r.facility_id,r.unit_id,r.patient_id,p.name,r.started_on,r.ended_on "
            "FROM patient_residencies r JOIN patients p USING(patient_id) "
            "WHERE r.ended_on IS NULL OR r.ended_on>=? ORDER BY p.kana,p.name,r.residency_id", (today,)):
        stays.setdefault(row["facility_id"], []).append(dict(row))
    return [{**row, "units": units.get(row["facility_id"], []), "residencies": stays.get(row["facility_id"], [])}
            for row in facilities]

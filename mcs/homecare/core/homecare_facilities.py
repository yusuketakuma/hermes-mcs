"""施設・単位・入居期間と施設の連絡先の台帳操作を監査つきで提供する。"""
import re
import time

import homecare_store
import homecare_records as records
import homecare_visits as visits

# The one "resident on day D" rule for scopes, counts and lists: ended_on is the last day of residence,
# so a future start is not resident yet and a future end still is.  Bind the day twice.
RESIDENT_ON = "r.started_on<=? AND (r.ended_on IS NULL OR r.ended_on>=?)"
FACILITY_FIELDS = ("name", "kind", "postal_code", "address", "visit_cycle", "note")
CONTACT_FIELDS = ("facility_id", "name", "role", "phone", "time_band", "note", "active")
_POSTAL = re.compile(r"[0-9]{7}")


def require_facility(db, facility_id):
    row = db.execute("SELECT * FROM facilities WHERE facility_id=?", (facility_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def _clean_facility(values):
    values = values if isinstance(values, dict) else {}
    bad = records.unknown_fields(values, FACILITY_FIELDS)
    row = {field: records.text_field(values, bad, field, limit)
           for field, limit in (("name", 100), ("kind", 30), ("postal_code", 8), ("address", 200),
                                ("visit_cycle", 100), ("note", 500))}
    if not row["name"]:
        bad.append("name")
    if row["postal_code"] and not _POSTAL.fullmatch(row["postal_code"]):
        bad.append("postal_code")
    if bad:
        raise records.InvalidFields(bad)
    return row


def create_facility(db, values, *, actor):
    """Create one facility with its place and visiting information, and audit it."""
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        row, now = _clean_facility(values), time.time()
        cursor = db.execute(
            "INSERT INTO facilities(name,kind,postal_code,address,visit_cycle,note,active,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,1,?,?)", (*row.values(), now, now))
        created = {"facility_id": cursor.lastrowid, **row, "active": 1, "version": 1}
        homecare_store.audit(db, actor, "facility.create", cursor.lastrowid, None, created)
    return created


def update_facility(db, facility_id, values, *, expected_version, actor):
    """Edit a facility's register fields with a version check; active state stays unchanged here."""
    if not isinstance(values, dict) or type(expected_version) is not int:
        raise records.InvalidFields(["values"])
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = require_facility(db, facility_id)
        if before["version"] != expected_version:
            raise homecare_store.Conflict("version_conflict")
        row = _clean_facility({field: before[field] for field in FACILITY_FIELDS} | values)
        db.execute("UPDATE facilities SET name=?,kind=?,postal_code=?,address=?,visit_cycle=?,note=?,"
                   "version=version+1,updated_at=? WHERE facility_id=? AND version=?",
                   (*row.values(), time.time(), facility_id, expected_version))
        after = require_facility(db, facility_id)
        homecare_store.audit(db, actor, "facility.update", facility_id, before, after)
    return after


def create_unit(db, values, *, actor):
    """Create one unit inside its facility, its name unique there, and audit it."""
    values = values if isinstance(values, dict) else {}
    bad = records.unknown_fields(values, ("facility_id", "name", "sort_order"))
    name = records.text_field(values, bad, "name", 100, required=True)
    sort_order = values.get("sort_order")
    if sort_order in (None, ""):
        sort_order = None
    elif type(sort_order) is not int or not 1 <= sort_order <= 9999:
        bad.append("sort_order")
    try:
        facility_id = records.record_id(values.get("facility_id"))
    except ValueError:
        bad.append("facility_id")
        facility_id = None
    if bad:
        raise records.InvalidFields(bad)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        require_facility(db, facility_id)
        if db.execute("SELECT 1 FROM facility_units WHERE facility_id=? AND name=?", (facility_id, name)).fetchone():
            raise records.InvalidFields(["name"])
        cursor = db.execute(
            "INSERT INTO facility_units(facility_id,name,sort_order,active,created_at,updated_at) VALUES(?,?,?,1,?,?)",
            (facility_id, name, sort_order, time.time(), time.time()))
        row = {"unit_id": cursor.lastrowid, "facility_id": facility_id, "name": name,
               "sort_order": sort_order, "active": 1}
        homecare_store.audit(db, actor, "facility_unit.create", cursor.lastrowid, None, row)
    return row


def _order(value, bad, field):
    if value in (None, ""):
        return None
    if type(value) is not int or not 1 <= value <= 9999:
        bad.append(field)
        return None
    return value


def start_residency(db, values, *, actor):
    """Place a patient in a facility (and optionally a unit) from a day on; one residency at a time."""
    values = values if isinstance(values, dict) else {}
    bad = records.unknown_fields(values, ("patient_id", "facility_id", "unit_id", "started_on",
                                          "room_label", "round_order", "note"))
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
    room_label = records.text_field(values, bad, "room_label", 30)
    round_order = _order(values.get("round_order"), bad, "round_order")
    if bad:
        raise records.InvalidFields(bad)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        records.get(db, "patient", ids["patient_id"])
        require_facility(db, ids["facility_id"])
        if ids["unit_id"] is not None and db.execute(
                "SELECT 1 FROM facility_units WHERE unit_id=? AND facility_id=?",
                (ids["unit_id"], ids["facility_id"])).fetchone() is None:
            raise records.InvalidFields(["unit_id"])
        # An open residency, or a closed one still running on the new first day, must be ended first.
        if db.execute("SELECT 1 FROM patient_residencies WHERE patient_id=? AND (ended_on IS NULL OR ended_on>=?)",
                      (ids["patient_id"], started_on)).fetchone():
            raise homecare_store.Conflict("already_resident")
        row = {**ids, "started_on": started_on, "ended_on": None,
               "room_label": room_label, "round_order": round_order, "note": note}
        row["residency_id"] = db.execute(
            "INSERT INTO patient_residencies(patient_id,facility_id,unit_id,started_on,room_label,round_order,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (ids["patient_id"], ids["facility_id"], ids["unit_id"], started_on, room_label, round_order, note)).lastrowid
        homecare_store.audit(db, actor, "residency.start", ids["patient_id"], None, row)
    return row


def update_residency(db, residency_id, values, *, expected_version, actor):
    """Edit a resident's unit, room, round order, start day or note; facility moves stay end/start operations."""
    if not isinstance(values, dict) or type(expected_version) is not int:
        raise records.InvalidFields(["values"])
    fields = ("unit_id", "started_on", "room_label", "round_order", "note")
    bad = records.unknown_fields(values, fields)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = db.execute("SELECT * FROM patient_residencies WHERE residency_id=?", (residency_id,)).fetchone()
        if before is None:
            raise ValueError("not_found")
        before = dict(before)
        if before["version"] != expected_version:
            raise homecare_store.Conflict("version_conflict")
        merged = {field: before[field] for field in fields} | values
        try:
            unit_id = None if merged.get("unit_id") in (None, "") else records.record_id(merged.get("unit_id"))
        except ValueError:
            bad.append("unit_id")
            unit_id = None
        if not records.calendar_date(merged.get("started_on")):
            bad.append("started_on")
        note = records.text_field(merged, bad, "note", 200)
        room_label = records.text_field(merged, bad, "room_label", 30)
        round_order = _order(merged.get("round_order"), bad, "round_order")
        if bad:
            raise records.InvalidFields(bad)
        if unit_id is not None and db.execute(
                "SELECT 1 FROM facility_units WHERE unit_id=? AND facility_id=?",
                (unit_id, before["facility_id"])).fetchone() is None:
            raise records.InvalidFields(["unit_id"])
        if merged["started_on"] != before["started_on"] and db.execute(
                "SELECT 1 FROM patient_residencies WHERE patient_id=? AND residency_id!=? "
                "AND (ended_on IS NULL OR ended_on>=?)",
                (before["patient_id"], residency_id, merged["started_on"])).fetchone():
            raise homecare_store.Conflict("already_resident")
        if before["ended_on"] is not None and merged["started_on"] > before["ended_on"]:
            raise records.InvalidFields(["started_on"])
        db.execute("UPDATE patient_residencies SET unit_id=?,started_on=?,room_label=?,round_order=?,note=?,"
                   "version=version+1 WHERE residency_id=? AND version=?",
                   (unit_id, merged["started_on"], room_label, round_order, note, residency_id, expected_version))
        after = dict(db.execute("SELECT * FROM patient_residencies WHERE residency_id=?", (residency_id,)).fetchone())
        homecare_store.audit(db, actor, "residency.update", before["patient_id"], before, after)
    return after


def end_residency(db, residency_id, ended_on, *, actor):
    """Close an open residency on its last day of residence, never before it started."""
    if not records.calendar_date(ended_on):
        raise records.InvalidFields(["ended_on"])
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = db.execute("SELECT residency_id,patient_id,facility_id,unit_id,started_on,ended_on,room_label,"
                            "round_order,note FROM patient_residencies WHERE residency_id=? AND ended_on IS NULL",
                            (residency_id,)).fetchone()
        if before is None:
            raise ValueError("not_found")
        before = dict(before)
        if ended_on < before["started_on"]:
            raise records.InvalidFields(["ended_on"])
        db.execute("UPDATE patient_residencies SET ended_on=?,version=version+1 WHERE residency_id=?", (ended_on, residency_id))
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


def resident_rows(db, *, today, facility_id=None, unit_id=None):
    """Residents on ``today`` in round order, with the room and unit placement used during facility work."""
    sql, args = ("SELECT r.*, p.name,p.kana FROM patient_residencies r JOIN patients p USING(patient_id) WHERE "
                 + RESIDENT_ON), [today, today]
    for column, value in (("facility_id", facility_id), ("unit_id", unit_id)):
        if value is not None:
            sql += f" AND r.{column}=?"
            args.append(value)
    sql += " ORDER BY r.round_order IS NULL,r.round_order,r.room_label,p.kana,p.name,r.residency_id"
    return [dict(row) for row in db.execute(sql, args)]


def _clean_contact(db, values):
    bad = records.unknown_fields(values, CONTACT_FIELDS)
    row = {field: records.text_field(values, bad, field, limit)
           for field, limit in (("name", 60), ("role", 40), ("phone", 20), ("time_band", 60), ("note", 200))}
    try:
        row["facility_id"] = records.record_id(values.get("facility_id"))
    except ValueError:
        bad.append("facility_id")
    if not row["role"]:
        bad.append("role")
    if not row["phone"]:
        bad.append("phone")
    active = values.get("active", 1)
    if active not in (0, 1, True, False):
        bad.append("active")
    row["active"] = int(bool(active))
    if bad:
        raise records.InvalidFields(bad)
    require_facility(db, row["facility_id"])
    return row


def create_contact(db, values, *, actor):
    """Record one facility contact or shift window."""
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        row, now = _clean_contact(db, values if isinstance(values, dict) else {}), time.time()
        contact_id = db.execute(
            "INSERT INTO facility_contacts(facility_id,name,role,phone,time_band,note,active,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (row["facility_id"], row["name"], row["role"], row["phone"], row["time_band"], row["note"],
             row["active"], now, now)).lastrowid
        created = {**row, "contact_id": contact_id, "version": 1}
        homecare_store.audit(db, actor, "facility_contact.create", contact_id, None, created)
    return created


def update_contact(db, contact_id, values, *, expected_version, actor):
    """Edit one facility contact with a version check."""
    if not isinstance(values, dict) or type(expected_version) is not int:
        raise records.InvalidFields(["values"])
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = db.execute("SELECT * FROM facility_contacts WHERE contact_id=?", (contact_id,)).fetchone()
        if before is None:
            raise ValueError("not_found")
        before = dict(before)
        if before["version"] != expected_version:
            raise homecare_store.Conflict("version_conflict")
        row = _clean_contact(db, {field: before[field] for field in CONTACT_FIELDS} | values)
        db.execute("UPDATE facility_contacts SET facility_id=?,name=?,role=?,phone=?,time_band=?,note=?,active=?,"
                   "version=version+1,updated_at=? WHERE contact_id=? AND version=?",
                   (row["facility_id"], row["name"], row["role"], row["phone"], row["time_band"], row["note"],
                    row["active"], time.time(), contact_id, expected_version))
        after = dict(db.execute("SELECT * FROM facility_contacts WHERE contact_id=?", (contact_id,)).fetchone())
        homecare_store.audit(db, actor, "facility_contact.update", contact_id, before, after)
    return after


def list_facilities(db, *, today=None):
    """Every facility with units, contacts, the count resident on ``today`` and residencies not yet ended."""
    today = today or visits.site_today()
    facilities = [dict(row) for row in db.execute(
        "SELECT f.*,"
        f"(SELECT count(*) FROM patient_residencies r WHERE r.facility_id=f.facility_id AND {RESIDENT_ON}) AS residents "
        "FROM facilities f ORDER BY f.name,f.facility_id", (today, today))]
    units, stays, contacts = {}, {}, {}
    for row in db.execute("SELECT unit_id,facility_id,name,sort_order,active FROM facility_units "
                          "ORDER BY sort_order IS NULL,sort_order,name,unit_id"):
        units.setdefault(row["facility_id"], []).append(dict(row))
    for row in db.execute(
            "SELECT r.residency_id,r.version,r.facility_id,r.unit_id,r.patient_id,p.name,r.started_on,r.ended_on,"
            "r.room_label,r.round_order,r.note,a.kind AS absence_kind "
            "FROM patient_residencies r JOIN patients p USING(patient_id) "
            "LEFT JOIN patient_absences a ON a.patient_id=r.patient_id AND a.started_on<=? "
            "AND (a.ended_on IS NULL OR a.ended_on>=?) "
            "WHERE r.ended_on IS NULL OR r.ended_on>=? "
            "ORDER BY r.round_order IS NULL,r.round_order,r.room_label,p.kana,p.name,r.residency_id", (today, today, today)):
        stays.setdefault(row["facility_id"], []).append(dict(row))
    for row in db.execute("SELECT * FROM facility_contacts WHERE active=1 ORDER BY role,time_band,name,contact_id"):
        contacts.setdefault(row["facility_id"], []).append(dict(row))
    return [{**row, "units": units.get(row["facility_id"], []),
             "residencies": stays.get(row["facility_id"], []),
             "contacts": contacts.get(row["facility_id"], [])} for row in facilities]

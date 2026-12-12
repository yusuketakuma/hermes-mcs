"""施設・ユニット・入居期間と施設の連絡先の台帳操作を監査つきで提供する。"""
import re
import time

import homecare_store
import homecare_records as records
import homecare_visits as visits
from mcs_util import search_fold

# The one "resident on day D" rule for scopes, counts and lists: ended_on is the last day of residence,
# so a future start is not resident yet and a future end still is.  Bind the day twice.
RESIDENT_ON = "r.started_on<=? AND (r.ended_on IS NULL OR r.ended_on>=?)"
FACILITY_FIELDS = ("name", "kind", "kind_code", "specified", "postal_code", "address", "visit_cycle", "note")
CONTACT_FIELDS = ("facility_id", "name", "role", "phone", "time_band", "note", "active")
_POSTAL = re.compile(r"[0-9]{7}")
# The fixed facility-kind choices, in display order. Their text must match the migration's exact-match move,
# so a display here is never reworded once a ledger may carry it.
FACILITY_KINDS = {"group_home": "認知症対応型グループホーム", "paid_home": "有料老人ホーム",
                  "serviced_housing": "サービス付き高齢者向け住宅", "special_home": "特別養護老人ホーム",
                  "geriatric_facility": "介護老人保健施設", "medical_care_home": "介護医療院",
                  "care_house": "養護・軽費老人ホーム", "short_stay": "短期入所",
                  "disability_facility": "障害者の施設", "other": "その他"}
# Only these two kinds carry the designated-facility answer; '' means not answered yet.
SPECIFIED_KINDS = ("paid_home", "serviced_housing")
SPECIFIED_LABELS = {"yes": "あり", "no": "なし", "unknown": "不明"}


def require_facility(db, facility_id):
    row = db.execute("SELECT * FROM facilities WHERE facility_id=?", (facility_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def _clean_facility(values):
    values = values if isinstance(values, dict) else {}
    bad = records.unknown_fields(values, FACILITY_FIELDS)
    row = {field: records.text_field(values, bad, field, limit)
           for field, limit in (("name", 100), ("kind", 30), ("kind_code", 30), ("specified", 10),
                                ("postal_code", 8), ("address", 200), ("visit_cycle", 100), ("note", 500))}
    if not row["name"]:
        bad.append("name")
    if row["postal_code"] and not _POSTAL.fullmatch(row["postal_code"]):
        bad.append("postal_code")
    if row["kind_code"] not in ("", *FACILITY_KINDS):
        bad.append("kind_code")
    # The free text is the detail of "other" only: no guessing what a named kind or an unregistered one means.
    if row["kind"] and row["kind_code"] != "other":
        bad.append("kind")
    if row["specified"] not in ("", *SPECIFIED_LABELS) or row["specified"] and row["kind_code"] not in SPECIFIED_KINDS:
        bad.append("specified")
    if bad:
        raise records.InvalidFields(bad)
    return row


def create_facility_tx(db, values, *, actor):
    """The checked facility creation inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("facility write outside transaction")
    records.require_actor(db, actor)
    row, now = _clean_facility(values), time.time()
    cursor = db.execute(
        "INSERT INTO facilities(name,kind,kind_code,specified,postal_code,address,visit_cycle,note,active,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,1,?,?)", (*row.values(), now, now))
    created = {"facility_id": cursor.lastrowid, **row, "active": 1, "version": 1}
    homecare_store.audit(db, actor, "facility.create", cursor.lastrowid, None, created)
    return created


def create_facility(db, values, *, actor):
    """Create one facility with its place and visiting information, and audit it."""
    with homecare_store.transaction(db):
        return create_facility_tx(db, values, actor=actor)


def _active(values, current):
    """``values["active"]`` as 0 or 1, the current state when it is not given."""
    active = values.pop("active", current)
    if active not in (0, 1, True, False):
        raise records.InvalidFields(["active"])
    return int(active)


def _lives_there(db, column, value):
    """Someone's residency there has not ended by today: an open one, or one ending today or later."""
    today = visits.site_today()
    return db.execute(f"SELECT 1 FROM patient_residencies WHERE {column}=? AND (ended_on IS NULL OR ended_on>=?)",
                      (value, today)).fetchone() is not None


def update_facility(db, facility_id, values, *, expected_version, actor):
    """Edit a facility's register fields with a version check, or end it (``active`` 0) once nobody lives there."""
    if not isinstance(values, dict) or type(expected_version) is not int:
        raise records.InvalidFields(["values"])
    values = dict(values)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = require_facility(db, facility_id)
        if before["version"] != expected_version:
            raise homecare_store.Conflict("version_conflict")
        active = _active(values, before["active"])
        row = _clean_facility({field: before[field] for field in FACILITY_FIELDS} | values)
        if before["active"] and not active and _lives_there(db, "facility_id", facility_id):
            raise homecare_store.Conflict("facility_in_use")
        db.execute("UPDATE facilities SET name=?,kind=?,kind_code=?,specified=?,postal_code=?,address=?,visit_cycle=?,note=?,active=?,"
                   "version=version+1,updated_at=? WHERE facility_id=? AND version=?",
                   (*row.values(), active, time.time(), facility_id, expected_version))
        after = require_facility(db, facility_id)
        homecare_store.audit(db, actor, "facility.update", facility_id, before, after)
    return after


def _clean_unit(values):
    values = values if isinstance(values, dict) else {}
    bad = records.unknown_fields(values, ("facility_id", "name", "sort_order"))
    row = {"name": records.text_field(values, bad, "name", 100, required=True)}
    row["sort_order"] = _order(values.get("sort_order"), bad, "sort_order")
    try:
        row["facility_id"] = records.record_id(values.get("facility_id"))
    except ValueError:
        bad.append("facility_id")
        row["facility_id"] = None
    if bad:
        raise records.InvalidFields(bad)
    return row


def create_unit_tx(db, values, *, actor):
    """The checked unit creation inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("facility write outside transaction")
    records.require_actor(db, actor)
    row = _clean_unit(values)
    require_facility(db, row["facility_id"])
    if db.execute("SELECT 1 FROM facility_units WHERE facility_id=? AND name=?",
                  (row["facility_id"], row["name"])).fetchone():
        raise records.InvalidFields(["name"])
    cursor = db.execute(
        "INSERT INTO facility_units(facility_id,name,sort_order,active,created_at,updated_at) VALUES(?,?,?,1,?,?)",
        (row["facility_id"], row["name"], row["sort_order"], time.time(), time.time()))
    created = {"unit_id": cursor.lastrowid, **row, "active": 1}
    homecare_store.audit(db, actor, "facility_unit.create", cursor.lastrowid, None, created)
    return created


def create_unit(db, values, *, actor):
    """Create one unit inside its facility, its name unique there, and audit it."""
    with homecare_store.transaction(db):
        return create_unit_tx(db, values, actor=actor)


def update_unit(db, unit_id, values, *, actor):
    """Rename, reorder, end (``active`` 0) or reopen a unit; a unit is not ended while someone lives there.

    Units carry no version column, so the last write wins; the audit keeps every change.
    """
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    values = dict(values)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = db.execute("SELECT unit_id,facility_id,name,sort_order,active FROM facility_units WHERE unit_id=?",
                            (unit_id,)).fetchone()
        if before is None:
            raise ValueError("not_found")
        before = dict(before)
        active = _active(values, before["active"])
        row = _clean_unit({"facility_id": before["facility_id"], "name": before["name"],
                           "sort_order": before["sort_order"]} | values)
        if row["facility_id"] != before["facility_id"]:
            raise records.InvalidFields(["facility_id"])
        if row["name"] != before["name"] and db.execute(
                "SELECT 1 FROM facility_units WHERE facility_id=? AND name=?", (row["facility_id"], row["name"])).fetchone():
            raise records.InvalidFields(["name"])
        if before["active"] and not active and _lives_there(db, "unit_id", unit_id):
            raise homecare_store.Conflict("unit_in_use")
        db.execute("UPDATE facility_units SET name=?,sort_order=?,active=?,updated_at=? WHERE unit_id=?",
                   (row["name"], row["sort_order"], active, time.time(), unit_id))
        after = {**before, "name": row["name"], "sort_order": row["sort_order"], "active": active}
        homecare_store.audit(db, actor, "facility_unit.update", unit_id, before, after)
    return after


def _order(value, bad, field):
    if value in (None, ""):
        return None
    if type(value) is not int or not 1 <= value <= 9999:
        bad.append(field)
        return None
    return value


def _clean_residency(values):
    values = values if isinstance(values, dict) else {}
    bad = records.unknown_fields(values, ("patient_id", "facility_id", "unit_id", "started_on",
                                          "room_label", "round_order", "note"))
    ids = {}
    for field in ("patient_id", "facility_id", "unit_id"):
        try:
            ids[field] = (None if field == "unit_id" and values.get(field) in (None, "")
                          else records.record_id(values.get(field)))
        except ValueError:
            bad.append(field)
    row = {**ids, "started_on": values.get("started_on"),
           "note": records.text_field(values, bad, "note", 200),
           "room_label": records.text_field(values, bad, "room_label", 30),
           "round_order": _order(values.get("round_order"), bad, "round_order")}
    if not records.calendar_date(row["started_on"]):
        bad.append("started_on")
    if bad:
        raise records.InvalidFields(bad)
    return row


def _overlaps_residency(db, patient_id, started_on, ended_on=None, *, own=None):
    """Another residency of the patient shares a day with ``[started_on, ended_on]`` (an open end runs on for ever)."""
    return db.execute("SELECT 1 FROM patient_residencies WHERE patient_id=? AND residency_id IS NOT ? "
                      "AND (ended_on IS NULL OR ended_on>=?) AND (? IS NULL OR started_on<=?)",
                      (patient_id, own, started_on, ended_on, ended_on)).fetchone() is not None


def start_residency_tx(db, values, *, actor):
    """The checked residency start inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("residency write outside transaction")
    records.require_actor(db, actor)
    row = _clean_residency(values)
    records.get(db, "patient", row["patient_id"])
    if not require_facility(db, row["facility_id"])["active"]:
        raise records.InvalidFields(["facility_id"])
    if row["unit_id"] is not None and db.execute(
            "SELECT 1 FROM facility_units WHERE unit_id=? AND facility_id=? AND active=1",
            (row["unit_id"], row["facility_id"])).fetchone() is None:
        raise records.InvalidFields(["unit_id"])
    # An open residency, or a closed one still running on the new first day, must be ended first.
    if _overlaps_residency(db, row["patient_id"], row["started_on"]):
        raise homecare_store.Conflict("already_resident")
    created = {**row, "ended_on": None}
    created["residency_id"] = db.execute(
        "INSERT INTO patient_residencies(patient_id,facility_id,unit_id,started_on,room_label,round_order,note) "
        "VALUES(?,?,?,?,?,?,?)",
        (row["patient_id"], row["facility_id"], row["unit_id"], row["started_on"], row["room_label"],
         row["round_order"], row["note"])).lastrowid
    homecare_store.audit(db, actor, "residency.start", row["patient_id"], None, created)
    return created


def start_residency(db, values, *, actor):
    """Place a patient in a facility (and optionally a unit) from a day on; one residency at a time."""
    with homecare_store.transaction(db):
        return start_residency_tx(db, values, actor=actor)


def _prefix(strings):
    if not strings:
        return ""
    prefix = strings[0]
    for text in strings[1:]:
        while prefix and not text.startswith(prefix):
            prefix = prefix[:-1]
    return prefix.rstrip(" -‐—−/・0123456789０-９")


def candidates(db):
    """Same-address active patients not yet placed anywhere, grouped for a person to review as possible facilities."""
    placed = {row[0] for row in db.execute("SELECT patient_id FROM patient_residencies")}
    rows = [dict(row) for row in db.execute(
        "SELECT patient_id,name,kana,address,residence FROM patients WHERE status='active' AND trim(address)!='' "
        "ORDER BY kana,name,patient_id")]
    grouped = {}
    for row in rows:
        if row["patient_id"] not in placed:
            grouped.setdefault(search_fold(row["address"]), []).append(row)
    answer = []
    for members in grouped.values():
        if len(members) < 2:
            continue
        prefix = _prefix([(row["residence"] or "").strip() for row in members if (row["residence"] or "").strip()])
        answer.append({"address": members[0]["address"], "residence_prefix": prefix,
                       "patients": [{**row, "room_label": ((row["residence"] or "").strip()[len(prefix):].strip(" -‐—−/・")
                                                            if prefix else "")} for row in members]})
    return sorted(answer, key=lambda group: (-len(group["patients"]), group["address"]))


def import_candidates(db, values, *, actor):
    """Create one reviewed facility, optional unit and its residency rows in one transaction, audited as one import."""
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    bad = records.unknown_fields(values, ("facility", "unit_name", "started_on", "residents"))
    facility = values.get("facility")
    unit_name = values.get("unit_name") or ""
    started_on = values.get("started_on")
    residents = values.get("residents")
    if not isinstance(facility, dict):
        bad.append("facility")
    if not isinstance(unit_name, str) or len(unit_name.strip()) > 100:
        bad.append("unit_name")
    if not records.calendar_date(started_on):
        bad.append("started_on")
    if not isinstance(residents, list) or not 1 <= len(residents) <= 200:
        bad.append("residents")
        residents = []
    cleaned = []
    for item in residents:
        if not isinstance(item, dict):
            bad.append("residents")
            continue
        try:
            patient_id = records.record_id(item.get("patient_id"))
        except ValueError:
            bad.append("residents")
            continue
        item_bad = []
        room = records.text_field(item, item_bad, "room_label", 30)
        order = _order(item.get("round_order"), item_bad, "round_order")
        if item_bad:
            bad.append("residents")
        elif patient_id not in [row["patient_id"] for row in cleaned]:
            cleaned.append({"patient_id": patient_id, "room_label": room, "round_order": order})
    if bad:
        raise records.InvalidFields(bad)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        keys = set()
        for item in cleaned:
            patient = records.get(db, "patient", item["patient_id"])
            keys.add(search_fold(patient["address"] or ""))
            # The candidate list was read earlier: a patient since ended or placed is named, not imported.
            if patient["status"] != "active":
                raise records.InvalidFields([f"residents.{patient['patient_id']}"])
            if _overlaps_residency(db, patient["patient_id"], started_on):
                raise _resident_conflict(patient["patient_id"])
        if len(keys) != 1 or "" in keys:
            raise records.InvalidFields(["residents"])
        created_facility = create_facility_tx(db, facility, actor=actor)
        unit = create_unit_tx(db, {"facility_id": created_facility["facility_id"], "name": unit_name.strip()},
                              actor=actor) if unit_name.strip() else None
        residencies = [start_residency_tx(db, {**item, "facility_id": created_facility["facility_id"],
                                               "unit_id": None if unit is None else unit["unit_id"],
                                               "started_on": started_on}, actor=actor)
                       for item in cleaned]
        homecare_store.audit(db, actor, "facility.import", created_facility["facility_id"], None,
                             {"facility_id": created_facility["facility_id"],
                              "unit_id": None if unit is None else unit["unit_id"],
                              "residency_ids": [row["residency_id"] for row in residencies],
                              "patient_ids": [row["patient_id"] for row in residencies]})
    return {"facility": created_facility, "unit": unit, "residencies": residencies}


def _resident_conflict(patient_id):
    conflict = homecare_store.Conflict("already_resident")
    conflict.fields = [f"residents.{patient_id}"]
    return conflict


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
                "SELECT 1 FROM facility_units WHERE unit_id=? AND facility_id=? AND (active=1 OR unit_id=?)",
                (unit_id, before["facility_id"], before["unit_id"])).fetchone() is None:
            raise records.InvalidFields(["unit_id"])
        if before["ended_on"] is not None and merged["started_on"] > before["ended_on"]:
            raise records.InvalidFields(["started_on"])
        # Only a real overlap with the edited stay's own days refuses: a closed stay's start can move freely
        # between the patient's other stays.
        if merged["started_on"] != before["started_on"] and _overlaps_residency(
                db, before["patient_id"], merged["started_on"], before["ended_on"], own=residency_id):
            raise homecare_store.Conflict("already_resident")
        db.execute("UPDATE patient_residencies SET unit_id=?,started_on=?,room_label=?,round_order=?,note=?,"
                   "version=version+1 WHERE residency_id=? AND version=?",
                   (unit_id, merged["started_on"], room_label, round_order, note, residency_id, expected_version))
        after = dict(db.execute("SELECT * FROM patient_residencies WHERE residency_id=?", (residency_id,)).fetchone())
        homecare_store.audit(db, actor, "residency.update", before["patient_id"], before, after)
    return after


def end_residency(db, residency_id, ended_on, *, expected_version, actor):
    """Close an open residency on its last day of residence, never before it started, with a version check."""
    if not records.calendar_date(ended_on):
        raise records.InvalidFields(["ended_on"])
    if type(expected_version) is not int:
        raise records.InvalidFields(["expected_version"])
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = db.execute("SELECT residency_id,patient_id,facility_id,unit_id,started_on,ended_on,room_label,"
                            "round_order,note,version FROM patient_residencies WHERE residency_id=?",
                            (residency_id,)).fetchone()
        if before is None:
            raise ValueError("not_found")
        before = dict(before)
        if before["version"] != expected_version:
            raise homecare_store.Conflict("version_conflict")
        if before["ended_on"] is not None:
            raise ValueError("not_found")
        if ended_on < before["started_on"]:
            raise records.InvalidFields(["ended_on"])
        db.execute("UPDATE patient_residencies SET ended_on=?,version=version+1 WHERE residency_id=?", (ended_on, residency_id))
        after = {**before, "ended_on": ended_on, "version": before["version"] + 1}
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
    """Residents on ``today`` in round order, with the room and unit placement and the patient's service status."""
    sql, args = ("SELECT r.*, p.name,p.kana,p.birth_date,p.status AS patient_status FROM patient_residencies r JOIN patients p USING(patient_id) WHERE "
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


def residencies_on(db, patient_ids, on_date):
    """The residency visible on ``on_date`` for each requested patient, as ``{patient_id: row}``.

    The row names the facility, unit and room label; ``label`` is the one-line place shared by the
    patient sheet, visit cards and reports. Patients without a residency on that day are absent.
    """
    ids = sorted({patient_id for patient_id in patient_ids if type(patient_id) is int and patient_id > 0})
    if not ids or not records.calendar_date(on_date):
        return {}
    marks = ",".join("?" for _ in ids)
    rows = db.execute(
        f"""SELECT r.patient_id,r.residency_id,r.facility_id,r.unit_id,r.started_on,r.ended_on,r.room_label,
                   f.name AS facility_name,u.name AS unit_name
            FROM patient_residencies r JOIN facilities f ON f.facility_id=r.facility_id
            LEFT JOIN facility_units u ON u.unit_id=r.unit_id AND u.facility_id=r.facility_id
            WHERE r.patient_id IN ({marks}) AND {RESIDENT_ON}
            ORDER BY r.patient_id,r.started_on,r.residency_id""",
        [*ids, on_date, on_date])
    out = {}  # a stay that ends on the day another starts: the newer start wins
    for row in rows:
        found = dict(row)
        found["label"] = " / ".join(part for part in (found["facility_name"], found["unit_name"], found["room_label"]) if part)
        out[found["patient_id"]] = found
    return out


def list_facilities(db, *, today=None):
    """Every facility with units, contacts, the counts resident and absent on ``today`` and residencies not yet ended."""
    today = today or visits.site_today()
    absent_on = ("EXISTS (SELECT 1 FROM patient_absences a WHERE a.patient_id=r.patient_id AND a.started_on<=? "
                 "AND (a.ended_on IS NULL OR a.ended_on>=?))")
    facilities = [dict(row) for row in db.execute(
        "SELECT f.*,"
        f"(SELECT count(*) FROM patient_residencies r WHERE r.facility_id=f.facility_id AND {RESIDENT_ON}) AS residents,"
        f"(SELECT count(*) FROM patient_residencies r WHERE r.facility_id=f.facility_id AND {RESIDENT_ON} "
        f"AND {absent_on}) AS absent "
        "FROM facilities f ORDER BY f.active DESC,f.name,f.facility_id", (today, today, today, today, today, today))]
    units, stays, contacts = {}, {}, {}
    for row in db.execute("SELECT unit_id,facility_id,name,sort_order,active FROM facility_units "
                          "ORDER BY sort_order IS NULL,sort_order,name,unit_id"):
        units.setdefault(row["facility_id"], []).append(dict(row))
    for row in db.execute(
            "SELECT r.residency_id,r.version,r.facility_id,r.unit_id,r.patient_id,p.name,p.birth_date,r.started_on,r.ended_on,"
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

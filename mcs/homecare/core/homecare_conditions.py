"""患者の病名・既往歴とアレルギー・副作用歴の台帳操作を監査つきで提供する。"""
import time

import homecare_store
import homecare_records as records

# Where a registration comes from; required so a registered name is never read as a diagnosis.
SOURCES = {"prescription": "処方箋", "doctor_document": "医師の指示・情報提供の文書",
           "patient_family": "本人や家族", "mcs_post": "MCS の投稿", "other": "その他"}
ALLERGY_KINDS = {"allergy": "アレルギー", "side_effect": "副作用"}
CONDITION_FIELDS = ("name", "source", "confirmed_on", "started_on", "ended_on", "note")
ALLERGY_FIELDS = ("kind", "cause", "symptom", "timing", "source", "confirmed_on", "note")


def _date(values, bad, field):
    value = values.get(field) or None
    if value is not None and not records.calendar_date(value):
        bad.append(field)
        return None
    return value


def for_patient(db, patient_id):
    """One patient's conditions, current ones first; a row with ``ended_on`` is the history."""
    return [dict(row) for row in db.execute(
        "SELECT * FROM patient_conditions WHERE patient_id=? ORDER BY ended_on IS NOT NULL,primary_flag DESC,name,condition_id",
        (patient_id,))]


def primary(db, patient_id):
    """The primary condition row of one patient, or None."""
    row = db.execute("SELECT * FROM patient_conditions WHERE patient_id=? AND primary_flag=1", (patient_id,)).fetchone()
    return None if row is None else dict(row)


def primary_of(db, patient_ids):
    """``{patient_id: primary condition name}`` for cards that show several patients."""
    ids = sorted({patient_id for patient_id in patient_ids if type(patient_id) is int and patient_id > 0})
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    return {row["patient_id"]: row["name"] for row in db.execute(
        f"SELECT patient_id,name FROM patient_conditions WHERE patient_id IN ({marks}) AND primary_flag=1", ids)}


def allergies_for_patient(db, patient_id):
    """One patient's active allergy and side-effect rows, plus the checked-and-none markers."""
    rows = [dict(row) for row in db.execute(
        "SELECT * FROM patient_allergies WHERE patient_id=? AND active=1 ORDER BY kind,allergy_id", (patient_id,))]
    none = {row["kind"]: dict(row) for row in db.execute(
        "SELECT * FROM patient_allergy_none WHERE patient_id=?", (patient_id,))}
    return {"items": rows, "none": none}


def _clean_condition(values):
    bad = records.unknown_fields(values, CONDITION_FIELDS)
    row = {"name": records.text_field(values, bad, "name", 100, required=True),
           "note": records.text_field(values, bad, "note", 200)}
    source = values.get("source", "")
    if source not in SOURCES:
        bad.append("source")
    row["source"] = source if source in SOURCES else ""
    for field in ("confirmed_on", "started_on", "ended_on"):
        row[field] = _date(values, bad, field)
    if row["started_on"] and row["ended_on"] and row["ended_on"] < row["started_on"]:
        bad.append("ended_on")
    if bad:
        raise records.InvalidFields(bad)
    return row


def create_condition_tx(db, patient_id, values, *, actor):
    """The checked condition registration inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("condition write outside transaction")
    records.require_actor(db, actor)
    row = _clean_condition(values if isinstance(values, dict) else {})
    if db.execute("SELECT 1 FROM patient_conditions WHERE patient_id=? AND name=?", (patient_id, row["name"])).fetchone():
        raise records.InvalidFields(["name"])
    now = time.time()
    cursor = db.execute(
        "INSERT INTO patient_conditions(patient_id,name,source,confirmed_on,started_on,ended_on,note,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (patient_id, row["name"], row["source"], row["confirmed_on"], row["started_on"], row["ended_on"], row["note"], now, now))
    created = {"condition_id": cursor.lastrowid, "patient_id": patient_id, **row, "primary_flag": 0, "version": 1}
    homecare_store.audit(db, actor, "condition.create", cursor.lastrowid, None, created)
    return created


def create_condition(db, patient_id, values, *, actor):
    """Register one condition name with its source."""
    with homecare_store.transaction(db):
        return create_condition_tx(db, patient_id, values, actor=actor)


def _require_condition(db, condition_id):
    row = db.execute("SELECT * FROM patient_conditions WHERE condition_id=?", (condition_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def update_condition_tx(db, condition_id, values, *, expected_version, actor):
    """The checked condition edit inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("condition write outside transaction")
    if not isinstance(values, dict) or type(expected_version) is not int:
        raise records.InvalidFields(["values"])
    records.require_actor(db, actor)
    before = _require_condition(db, condition_id)
    if before["version"] != expected_version:
        raise homecare_store.Conflict("version_conflict")
    merged = {field: before[field] for field in CONDITION_FIELDS} | values
    row = _clean_condition(merged)
    clash = db.execute("SELECT condition_id FROM patient_conditions WHERE patient_id=? AND name=? AND condition_id<>?",
                       (before["patient_id"], row["name"], condition_id)).fetchone()
    if clash:
        raise records.InvalidFields(["name"])
    # An ended condition is history, so it can no longer be the patient's primary one (as in end_condition).
    db.execute("UPDATE patient_conditions SET name=?,source=?,confirmed_on=?,started_on=?,ended_on=?,note=?,"
               "primary_flag=CASE WHEN ? IS NULL THEN primary_flag ELSE 0 END,"
               "version=version+1,updated_at=? WHERE condition_id=? AND version=?",
               (row["name"], row["source"], row["confirmed_on"], row["started_on"], row["ended_on"], row["note"],
                row["ended_on"], time.time(), condition_id, expected_version))
    after = _require_condition(db, condition_id)
    homecare_store.audit(db, actor, "condition.update", condition_id, before, after)
    return after


def update_condition(db, condition_id, values, *, expected_version, actor):
    """Edit one condition's fields with a version check."""
    with homecare_store.transaction(db):
        return update_condition_tx(db, condition_id, values, expected_version=expected_version, actor=actor)


def end_condition_tx(db, condition_id, ended_on, *, expected_version, actor):
    """The checked condition close inside a caller's transaction; the row becomes history, never deleted."""
    if not db.in_transaction:
        raise RuntimeError("condition write outside transaction")
    if not records.calendar_date(ended_on) or type(expected_version) is not int:
        raise records.InvalidFields(["ended_on"])
    records.require_actor(db, actor)
    before = _require_condition(db, condition_id)
    if before["version"] != expected_version:
        raise homecare_store.Conflict("version_conflict")
    if before["ended_on"] is not None:
        raise ValueError("not_found")
    if before["started_on"] and ended_on < before["started_on"]:
        raise records.InvalidFields(["ended_on"])
    db.execute("UPDATE patient_conditions SET ended_on=?,primary_flag=0,version=version+1,updated_at=? "
               "WHERE condition_id=? AND version=?", (ended_on, time.time(), condition_id, expected_version))
    after = _require_condition(db, condition_id)
    homecare_store.audit(db, actor, "condition.end", condition_id, before, after)
    return after


def end_condition(db, condition_id, ended_on, *, expected_version, actor):
    """Close one condition on its last day; a closed row is the patient's history."""
    with homecare_store.transaction(db):
        return end_condition_tx(db, condition_id, ended_on, expected_version=expected_version, actor=actor)


def set_primary_tx(db, patient_id, condition_id, *, actor):
    """The checked primary-condition switch inside a caller's transaction; exactly one row, or none with empty."""
    if not db.in_transaction:
        raise RuntimeError("condition write outside transaction")
    records.require_actor(db, actor)
    before = primary(db, patient_id)
    if condition_id is not None:
        row = _require_condition(db, condition_id)
        if row["patient_id"] != patient_id or row["ended_on"] is not None:
            raise ValueError("not_found")
    now = time.time()
    db.execute("UPDATE patient_conditions SET primary_flag=0,version=version+1,updated_at=? "
               "WHERE patient_id=? AND primary_flag=1", (now, patient_id))
    if condition_id is not None:
        db.execute("UPDATE patient_conditions SET primary_flag=1,version=version+1,updated_at=? WHERE condition_id=?",
                   (now, condition_id))
    after = primary(db, patient_id)
    homecare_store.audit(db, actor, "condition.set-primary", patient_id, before, after)
    return after


def set_primary(db, patient_id, condition_id, *, actor):
    """Mark one open condition as the patient's primary; ``None`` clears the mark."""
    with homecare_store.transaction(db):
        return set_primary_tx(db, patient_id, condition_id, actor=actor)


def _clean_allergy(values):
    bad = records.unknown_fields(values, ALLERGY_FIELDS)
    row = {"cause": records.text_field(values, bad, "cause", 100, required=True),
           "symptom": records.text_field(values, bad, "symptom", 200),
           "timing": records.text_field(values, bad, "timing", 100),
           "note": records.text_field(values, bad, "note", 200)}
    kind = values.get("kind", "")
    if kind not in ALLERGY_KINDS:
        bad.append("kind")
    row["kind"] = kind if kind in ALLERGY_KINDS else ""
    source = values.get("source", "")
    if source not in SOURCES:
        bad.append("source")
    row["source"] = source if source in SOURCES else ""
    row["confirmed_on"] = _date(values, bad, "confirmed_on")
    if bad:
        raise records.InvalidFields(bad)
    return row


def create_allergy_tx(db, patient_id, values, *, actor):
    """The checked allergy or side-effect registration inside a caller's transaction.

    Registering a row supersedes the checked-and-none marker of its kind, in the same transaction.
    """
    if not db.in_transaction:
        raise RuntimeError("allergy write outside transaction")
    records.require_actor(db, actor)
    row = _clean_allergy(values if isinstance(values, dict) else {})
    now = time.time()
    cursor = db.execute(
        "INSERT INTO patient_allergies(patient_id,kind,cause,symptom,timing,source,confirmed_on,note,active,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,1,?,?)",
        (patient_id, row["kind"], row["cause"], row["symptom"], row["timing"], row["source"], row["confirmed_on"],
         row["note"], now, now))
    created = {"allergy_id": cursor.lastrowid, "patient_id": patient_id, **row, "active": 1, "version": 1}
    homecare_store.audit(db, actor, "allergy.create", cursor.lastrowid, None, created)
    dropped = db.execute("DELETE FROM patient_allergy_none WHERE patient_id=? AND kind=? RETURNING *",
                         (patient_id, row["kind"])).fetchone()
    if dropped is not None:
        homecare_store.audit(db, actor, "allergy.none-clear", cursor.lastrowid, dict(dropped), None)
    return created


def create_allergy(db, patient_id, values, *, actor):
    """Register one allergy or side-effect cause with its source."""
    with homecare_store.transaction(db):
        return create_allergy_tx(db, patient_id, values, actor=actor)


def update_allergy_tx(db, allergy_id, values, *, expected_version, actor):
    """The checked allergy edit inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("allergy write outside transaction")
    if not isinstance(values, dict) or type(expected_version) is not int:
        raise records.InvalidFields(["values"])
    records.require_actor(db, actor)
    before = db.execute("SELECT * FROM patient_allergies WHERE allergy_id=?", (allergy_id,)).fetchone()
    if before is None:
        raise ValueError("not_found")
    before = dict(before)
    if before["version"] != expected_version:
        raise homecare_store.Conflict("version_conflict")
    merged = {field: before[field] for field in ALLERGY_FIELDS} | values
    row = _clean_allergy(merged)
    if row["kind"] != before["kind"]:
        raise records.InvalidFields(["kind"])  # the kind of a registered row is corrected by ending and re-registering
    db.execute("UPDATE patient_allergies SET cause=?,symptom=?,timing=?,source=?,confirmed_on=?,note=?,"
               "version=version+1,updated_at=? WHERE allergy_id=? AND version=?",
               (row["cause"], row["symptom"], row["timing"], row["source"], row["confirmed_on"], row["note"],
                time.time(), allergy_id, expected_version))
    after = dict(db.execute("SELECT * FROM patient_allergies WHERE allergy_id=?", (allergy_id,)).fetchone())
    homecare_store.audit(db, actor, "allergy.update", allergy_id, before, after)
    return after


def update_allergy(db, allergy_id, values, *, expected_version, actor):
    """Edit one allergy row's fields with a version check."""
    with homecare_store.transaction(db):
        return update_allergy_tx(db, allergy_id, values, expected_version=expected_version, actor=actor)


def end_allergy_tx(db, allergy_id, *, expected_version, actor):
    """The checked allergy close inside a caller's transaction; the row stays as a record."""
    if not db.in_transaction:
        raise RuntimeError("allergy write outside transaction")
    if type(expected_version) is not int:
        raise records.InvalidFields(["expected_version"])
    records.require_actor(db, actor)
    before = db.execute("SELECT * FROM patient_allergies WHERE allergy_id=?", (allergy_id,)).fetchone()
    if before is None or not before["active"]:
        raise ValueError("not_found")
    before = dict(before)
    if before["version"] != expected_version:
        raise homecare_store.Conflict("version_conflict")
    db.execute("UPDATE patient_allergies SET active=0,version=version+1,updated_at=? WHERE allergy_id=? AND version=?",
               (time.time(), allergy_id, expected_version))
    after = {**before, "active": 0, "version": before["version"] + 1}
    homecare_store.audit(db, actor, "allergy.end", allergy_id, before, after)
    return after


def end_allergy(db, allergy_id, *, expected_version, actor):
    """Retire one allergy row (a mistaken entry or no longer tracked); the row is never deleted."""
    with homecare_store.transaction(db):
        return end_allergy_tx(db, allergy_id, expected_version=expected_version, actor=actor)


def record_none_tx(db, patient_id, kind, confirmed_on, note="", *, actor):
    """The checked-and-none registration inside a caller's transaction, refused while rows of the kind exist."""
    if not db.in_transaction:
        raise RuntimeError("allergy write outside transaction")
    records.require_actor(db, actor)
    bad = []
    if kind not in ALLERGY_KINDS:
        bad.append("kind")
    if not records.calendar_date(confirmed_on):
        bad.append("confirmed_on")
    note = records.text_field({"note": note}, bad, "note", 200)
    if bad:
        raise records.InvalidFields(bad)
    if db.execute("SELECT 1 FROM patient_allergies WHERE patient_id=? AND kind=? AND active=1", (patient_id, kind)).fetchone():
        raise ValueError("allergy_rows_exist")
    now = time.time()
    db.execute("INSERT INTO patient_allergy_none(patient_id,kind,confirmed_on,note,created_at) VALUES(?,?,?,?,?) "
               "ON CONFLICT(patient_id,kind) DO UPDATE SET confirmed_on=excluded.confirmed_on,note=excluded.note",
               (patient_id, kind, confirmed_on, note, now))
    after = {"patient_id": patient_id, "kind": kind, "confirmed_on": confirmed_on, "note": note}
    homecare_store.audit(db, actor, "allergy.none", patient_id, None, after)
    return after


def record_none(db, patient_id, kind, confirmed_on, note="", *, actor):
    """Record that this kind was checked and none was found, with the day it was confirmed."""
    with homecare_store.transaction(db):
        return record_none_tx(db, patient_id, kind, confirmed_on, note, actor=actor)

def allergies_of(db, patient_ids):
    """``{patient_id: {"items": active rows, "none": markers}}`` for cards that show several patients."""
    ids = sorted({patient_id for patient_id in patient_ids if type(patient_id) is int and patient_id > 0})
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    out = {patient_id: {"items": [], "none": {}} for patient_id in ids}
    for row in db.execute(f"SELECT * FROM patient_allergies WHERE patient_id IN ({marks}) AND active=1 ORDER BY kind,allergy_id", ids):
        out[row["patient_id"]]["items"].append(dict(row))
    for row in db.execute(f"SELECT * FROM patient_allergy_none WHERE patient_id IN ({marks})", ids):
        out[row["patient_id"]]["none"][row["kind"]] = dict(row)
    return out


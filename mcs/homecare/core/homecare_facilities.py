"""施設と単位の台帳操作を監査つきで提供する。"""
import time

import homecare_store
import homecare_records as records


def _name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 100:
        raise ValueError("invalid_fields")
    return value.strip()


def create_facility(db, values, *, actor):
    """Create one facility and audit it."""
    records.require_actor(db, actor)
    values = values if isinstance(values, dict) else {}
    name, now = _name(values.get("name")), time.time()
    with homecare_store.transaction(db):
        cursor = db.execute("INSERT INTO facilities(name,active,created_at,updated_at) VALUES(?,1,?,?)", (name, now, now))
        row = {"facility_id": cursor.lastrowid, "name": name, "active": 1}
        homecare_store.audit(db, actor, "facility.create", cursor.lastrowid, None, row)
    return row


def create_unit(db, values, *, actor):
    """Create one unit inside its facility and audit it."""
    records.require_actor(db, actor)
    values = values if isinstance(values, dict) else {}
    name, now = _name(values.get("name")), time.time()
    try:
        facility_id = int(values.get("facility_id"))
    except (TypeError, ValueError):
        raise ValueError("invalid_fields") from None
    if db.execute("SELECT 1 FROM facilities WHERE facility_id=?", (facility_id,)).fetchone() is None:
        raise ValueError("not_found")
    with homecare_store.transaction(db):
        cursor = db.execute("INSERT INTO facility_units(facility_id,name,active,created_at,updated_at) VALUES(?,?,1,?,?)",
                            (facility_id, name, now, now))
        row = {"unit_id": cursor.lastrowid, "facility_id": facility_id, "name": name, "active": 1}
        homecare_store.audit(db, actor, "facility_unit.create", cursor.lastrowid, None, row)
    return row


def list_facilities(db):
    """Active facilities with their active units and current resident counts."""
    today = time.strftime("%Y-%m-%d")
    facilities = [dict(row) for row in db.execute(
        "SELECT f.facility_id,f.name,f.active,"
        "(SELECT count(*) FROM patient_residencies r WHERE r.facility_id=f.facility_id "
        "AND r.started_on<=? AND (r.ended_on IS NULL OR r.ended_on>=?)) AS residents "
        "FROM facilities f ORDER BY f.name,f.facility_id", (today, today))]
    units = {}
    for row in db.execute("SELECT unit_id,facility_id,name,active FROM facility_units ORDER BY name,unit_id"):
        units.setdefault(row["facility_id"], []).append(dict(row))
    return [{**row, "units": units.get(row["facility_id"], [])} for row in facilities]

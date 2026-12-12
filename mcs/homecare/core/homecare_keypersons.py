"""患者のキーパーソン（複数・連絡の順・役割の印）の台帳操作を監査つきで提供する。"""
import json
import time

import homecare_store
import homecare_records as records

# The role flags the owner fixed on 2026-12-07: what this person is the contact for. One person may carry several.
KEYPERSON_ROLES = {"urgent": "急ぎの連絡先", "medication": "薬の受け取り・管理", "payment": "支払い",
                   "cohabiting": "同居", "contract": "契約や同意の相手"}
KEYPERSON_FIELDS = ("name", "relation", "phone", "roles", "note")
MAX_ACTIVE = 10


def for_patient(db, patient_id):
    """Every key person of one patient, active ones first in contact order; ``roles`` is a list of codes."""
    rows = [dict(row) for row in db.execute(
        "SELECT * FROM patient_keypersons WHERE patient_id=? ORDER BY active DESC,contact_order,keyperson_id",
        (patient_id,))]
    for row in rows:
        row["roles"] = json.loads(row["roles"] or "[]")
    return rows


def active_ordered(db, patient_id):
    """The active key persons in contact order."""
    return [row for row in for_patient(db, patient_id) if row["active"]]


def first_of(db, patient_ids):
    """``{patient_id: first active key person row}`` for a batch of patients, for cards and reports."""
    ids = sorted({patient_id for patient_id in patient_ids if type(patient_id) is int and patient_id > 0})
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    rows = db.execute(
        f"""SELECT k.* FROM patient_keypersons k
            WHERE k.patient_id IN ({marks}) AND k.active=1 AND k.contact_order=(
              SELECT min(contact_order) FROM patient_keypersons WHERE patient_id=k.patient_id AND active=1)""",
        ids)
    out = {}
    for row in rows:
        found = dict(row)
        found["roles"] = json.loads(found["roles"] or "[]")
        out[found["patient_id"]] = found
    return out


def _clean(values, *, require_name=True):
    bad = records.unknown_fields(values, KEYPERSON_FIELDS)
    row = {field: records.text_field(values, bad, field, limit)
           for field, limit in (("name", 60), ("relation", 20), ("phone", 20), ("note", 200))}
    if require_name and not row["name"]:
        bad.append("name")
    if row["phone"] and not all(char.isdigit() or char in "+-() " for char in row["phone"]):
        bad.append("phone")
    roles = values.get("roles", [])
    if not isinstance(roles, list) or any(not isinstance(role, str) or role not in KEYPERSON_ROLES for role in roles) \
            or len(set(roles)) != len(roles):
        bad.append("roles")
        roles = []
    if bad:
        raise records.InvalidFields(bad)
    return {**row, "roles": json.dumps(sorted(roles), ensure_ascii=False)}


def contact_invariant_holds(active_rows):
    """The preferred-contact rule for keyperson: at least one active row and the first carries a phone number."""
    if not active_rows:
        return False
    first = sorted(active_rows, key=lambda row: (row["contact_order"], row.get("keyperson_id") or 0))[0]
    return bool(first["phone"]) and any(char.isdigit() for char in first["phone"])


def _require_contact_invariant(db, patient_id, rows_after):
    """A patient whose preferred contact is the key person never loses the reachable first person."""
    row = db.execute("SELECT preferred_contact FROM patients WHERE patient_id=?", (patient_id,)).fetchone()
    if row is not None and row["preferred_contact"] == "keyperson" and not contact_invariant_holds(rows_after):
        raise ValueError("keyperson_required")


def create_tx(db, patient_id, values, *, actor):
    """The checked key-person creation inside a caller's transaction, appended after the current last row."""
    if not db.in_transaction:
        raise RuntimeError("keyperson write outside transaction")
    records.require_actor(db, actor)
    row = _clean(values if isinstance(values, dict) else {})
    active = active_ordered(db, patient_id)
    if len(active) >= MAX_ACTIVE:
        raise ValueError("too_many_keypersons")
    order = max((entry["contact_order"] for entry in active), default=0) + 1
    now = time.time()
    cursor = db.execute(
        "INSERT INTO patient_keypersons(patient_id,name,relation,phone,contact_order,roles,note,active,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,1,?,?)",
        (patient_id, row["name"], row["relation"], row["phone"], order, row["roles"], row["note"], now, now))
    created = {"keyperson_id": cursor.lastrowid, "patient_id": patient_id, **row,
               "roles": json.loads(row["roles"]), "contact_order": order, "active": 1, "version": 1}
    homecare_store.audit(db, actor, "keyperson.create", cursor.lastrowid, None, created)
    _require_contact_invariant(db, patient_id, active_ordered(db, patient_id))
    return created


def create(db, patient_id, values, *, actor):
    """Add one key person to a patient, last in contact order."""
    with homecare_store.transaction(db):
        return create_tx(db, patient_id, values, actor=actor)


def update_tx(db, keyperson_id, values, *, expected_version, actor):
    """The checked key-person edit inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("keyperson write outside transaction")
    if not isinstance(values, dict) or type(expected_version) is not int:
        raise records.InvalidFields(["values"])
    records.require_actor(db, actor)
    before = db.execute("SELECT * FROM patient_keypersons WHERE keyperson_id=?", (keyperson_id,)).fetchone()
    if before is None:
        raise ValueError("not_found")
    before = dict(before)
    if before["version"] != expected_version:
        raise homecare_store.Conflict("version_conflict")
    before["roles_list"] = json.loads(before["roles"] or "[]")
    merged = {field: (before["roles_list"] if field == "roles" else before[field]) for field in KEYPERSON_FIELDS} | values
    row = _clean(merged)
    db.execute("UPDATE patient_keypersons SET name=?,relation=?,phone=?,roles=?,note=?,version=version+1,updated_at=? "
               "WHERE keyperson_id=? AND version=?",
               (row["name"], row["relation"], row["phone"], row["roles"], row["note"],
                time.time(), keyperson_id, expected_version))
    after = dict(db.execute("SELECT * FROM patient_keypersons WHERE keyperson_id=?", (keyperson_id,)).fetchone())
    after["roles"] = json.loads(after["roles"] or "[]")
    before_row = {key: (before["roles_list"] if key == "roles" else before[key]) for key in after if key in before or key == "roles"}
    homecare_store.audit(db, actor, "keyperson.update", keyperson_id, before_row, after)
    _require_contact_invariant(db, before["patient_id"], active_ordered(db, before["patient_id"]))
    return after


def update(db, keyperson_id, values, *, expected_version, actor):
    """Edit one key person's register fields with a version check."""
    with homecare_store.transaction(db):
        return update_tx(db, keyperson_id, values, expected_version=expected_version, actor=actor)


def reorder_tx(db, patient_id, keyperson_ids, *, actor):
    """The checked contact-order rewrite inside a caller's transaction: exactly the active rows in a new order."""
    if not db.in_transaction:
        raise RuntimeError("keyperson write outside transaction")
    records.require_actor(db, actor)
    active = active_ordered(db, patient_id)
    # Integers only (True is not 1 here), and exactly this patient's active rows, each once.
    if not isinstance(keyperson_ids, list) or any(type(item) is not int for item in keyperson_ids) \
            or sorted(keyperson_ids) != sorted(row["keyperson_id"] for row in active):
        raise records.InvalidFields(["keypersons"])
    now = time.time()
    for order, keyperson_id in enumerate(keyperson_ids, 1):
        db.execute("UPDATE patient_keypersons SET contact_order=?,version=version+1,updated_at=? WHERE keyperson_id=?",
                   (order, now, keyperson_id))
    after = active_ordered(db, patient_id)
    homecare_store.audit(db, actor, "keyperson.reorder", patient_id,
                         {"order": [row["keyperson_id"] for row in active]},
                         {"order": [row["keyperson_id"] for row in after]})
    _require_contact_invariant(db, patient_id, after)
    return after


def reorder(db, patient_id, keyperson_ids, *, actor):
    """Set the contact order of a patient's active key persons."""
    with homecare_store.transaction(db):
        return reorder_tx(db, patient_id, keyperson_ids, actor=actor)


def deactivate_tx(db, keyperson_id, *, expected_version, actor):
    """The checked key-person deactivation inside a caller's transaction; rows are never deleted."""
    if not db.in_transaction:
        raise RuntimeError("keyperson write outside transaction")
    if type(expected_version) is not int:
        raise records.InvalidFields(["expected_version"])
    records.require_actor(db, actor)
    before = db.execute("SELECT * FROM patient_keypersons WHERE keyperson_id=?", (keyperson_id,)).fetchone()
    if before is None or not before["active"]:
        raise ValueError("not_found")
    before = dict(before)
    if before["version"] != expected_version:
        raise homecare_store.Conflict("version_conflict")
    db.execute("UPDATE patient_keypersons SET active=0,version=version+1,updated_at=? WHERE keyperson_id=? AND version=?",
               (time.time(), keyperson_id, expected_version))
    before["roles"] = json.loads(before["roles"] or "[]")
    after = {**before, "active": 0, "version": before["version"] + 1}
    homecare_store.audit(db, actor, "keyperson.deactivate", keyperson_id, before, after)
    _require_contact_invariant(db, before["patient_id"], active_ordered(db, before["patient_id"]))
    return after


def deactivate(db, keyperson_id, *, expected_version, actor):
    """Remove one key person from use; the row stays in the ledger."""
    with homecare_store.transaction(db):
        return deactivate_tx(db, keyperson_id, expected_version=expected_version, actor=actor)

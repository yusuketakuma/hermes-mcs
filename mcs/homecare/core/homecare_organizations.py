"""関係する事業所（医療機関・訪問看護・居宅介護支援など）と担当者の連絡先、患者との関係（#642）。

施設は facilities が正本: 同じ施設を organizations にもう1行作らず、facility_id で結ぶ。
連絡先をファイルとして外へ出す経路は作らない（#724）。電話番号は画面で発信のリンクにする。"""
import time

import homecare_records as records
from homecare_store import Conflict, audit, transaction

KINDS = {"medical": "医療機関", "nursing": "訪問看護", "caremanager": "居宅介護支援", "pharmacy": "薬局", "other": "その他"}
RELATIONS = {"physician": "主治医", "nursing": "訪問看護", "caremanager": "ケアマネジャー", "other": "その他"}


def _exists(db, sql, key):
    if db.execute(sql, (key,)).fetchone() is None:
        raise ValueError("not_found")


def _clean_org(values):
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    bad = records.unknown_fields(values, ("name", "kana", "kind", "phone", "fax", "address", "note", "facility_id"))
    row = {field: records.text_field(values, bad, field, limit)
           for field, limit in (("name", 100), ("kana", 100), ("phone", 20), ("fax", 20), ("address", 200), ("note", 500))}
    if not row["name"]:
        bad.append("name")
    row["kind"] = values.get("kind")
    if row["kind"] not in KINDS:
        bad.append("kind")
    row["facility_id"] = values.get("facility_id") or None
    if row["facility_id"] is not None and type(row["facility_id"]) is not int:
        bad.append("facility_id")
    if bad:
        raise records.InvalidFields(sorted(set(bad)))
    return row


def create_tx(db, values, *, actor):
    if not db.in_transaction:
        raise RuntimeError("organization write outside transaction")
    records.require_actor(db, actor)
    row = _clean_org(values)
    if row["facility_id"] is not None:
        _exists(db, "SELECT 1 FROM facilities WHERE facility_id=?", row["facility_id"])
    now = time.time()
    cursor = db.execute(
        "INSERT INTO organizations(name,kana,kind,phone,fax,address,note,facility_id,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (row["name"], row["kana"], row["kind"], row["phone"], row["fax"], row["address"], row["note"],
         row["facility_id"], now, now))
    created = {"organization_id": cursor.lastrowid, **row, "active": 1, "version": 1}
    audit(db, actor, "organization.create", cursor.lastrowid, None, created)
    return created


def create(db, values, *, actor):
    with transaction(db):
        return create_tx(db, values, actor=actor)


def list_all(db, *, include_inactive=False):
    rows = db.execute("SELECT * FROM organizations WHERE active=1 OR ? ORDER BY kana,name", (1 if include_inactive else 0,))
    return [dict(row) for row in rows]


def contacts_of(db, organization_id):
    return [dict(row) for row in db.execute(
        "SELECT * FROM organization_contacts WHERE organization_id=? ORDER BY contact_id", (organization_id,))]


def add_contact_tx(db, values, *, actor):
    if not db.in_transaction:
        raise RuntimeError("contact write outside transaction")
    records.require_actor(db, actor)
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    bad = []
    organization_id = values.get("organization_id")
    if type(organization_id) is not int:
        bad.append("organization_id")
    row = {field: records.text_field(values, bad, field, limit)
           for field, limit in (("name", 60), ("role", 60), ("phone", 20), ("hours", 60), ("note", 200))}
    if bad:
        raise records.InvalidFields(sorted(set(bad)))
    _exists(db, "SELECT 1 FROM organizations WHERE organization_id=?", organization_id)
    now = time.time()
    cursor = db.execute(
        "INSERT INTO organization_contacts(organization_id,name,role,phone,hours,note,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (organization_id, row["name"], row["role"], row["phone"], row["hours"], row["note"], now, now))
    audit(db, actor, "organization_contact.create", cursor.lastrowid, None, row)
    return {"contact_id": cursor.lastrowid, "organization_id": organization_id, **row, "version": 1}


def link_tx(db, values, *, actor):
    """Link a patient to an organization with a relation and a period; overlapping same-relation links are refused."""
    if not db.in_transaction:
        raise RuntimeError("link write outside transaction")
    records.require_actor(db, actor)
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    bad = []
    patient_id, organization_id = values.get("patient_id"), values.get("organization_id")
    if type(patient_id) is not int:
        bad.append("patient_id")
    if type(organization_id) is not int:
        bad.append("organization_id")
    relation = values.get("relation")
    if relation not in RELATIONS:
        bad.append("relation")
    contact_id = values.get("contact_id") or None
    if contact_id is not None and type(contact_id) is not int:
        bad.append("contact_id")
    started_on = values.get("started_on")
    if not records.calendar_date(started_on):
        bad.append("started_on")
    ended_on = values.get("ended_on") or None
    if ended_on is not None and (not records.calendar_date(ended_on)
                                 or records.calendar_date(started_on) and ended_on < started_on):
        bad.append("ended_on")
    note = records.text_field(values, bad, "note", 200)
    if bad:
        raise records.InvalidFields(sorted(set(bad)))
    _exists(db, "SELECT 1 FROM patients WHERE patient_id=?", patient_id)
    _exists(db, "SELECT 1 FROM organizations WHERE organization_id=?", organization_id)
    # 担当者は結ぶ事業所の担当者に限る
    if contact_id is not None and db.execute(
            "SELECT 1 FROM organization_contacts WHERE contact_id=? AND organization_id=?",
            (contact_id, organization_id)).fetchone() is None:
        raise records.InvalidFields(["contact_id"])
    if db.execute(
            "SELECT 1 FROM patient_organizations WHERE patient_id=? AND relation=? AND started_on<=? "
            "AND coalesce(ended_on,'9999-12-31')>=?",
            (patient_id, relation, ended_on or "9999-12-31", started_on)).fetchone():
        raise Conflict("overlapping_period")
    now = time.time()
    cursor = db.execute(
        "INSERT INTO patient_organizations(patient_id,organization_id,contact_id,relation,started_on,ended_on,note,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (patient_id, organization_id, contact_id, relation, started_on, ended_on, note, now, now))
    audit(db, actor, "patient_organization.link", cursor.lastrowid, None,
          {"patient_id": patient_id, "organization_id": organization_id, "relation": relation})
    return {"link_id": cursor.lastrowid, "patient_id": patient_id, "organization_id": organization_id,
            "relation": relation, "started_on": started_on, "ended_on": ended_on, "version": 1}


def end_link_tx(db, link_id, ended_on, *, expected_version, actor):
    records.require_actor(db, actor)
    row = db.execute("SELECT * FROM patient_organizations WHERE link_id=?", (link_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    if row["ended_on"]:
        raise Conflict("already_ended")
    if not records.calendar_date(ended_on) or ended_on < row["started_on"]:
        raise records.InvalidFields(["ended_on"])
    db.execute("UPDATE patient_organizations SET ended_on=?,version=version+1,updated_at=? WHERE link_id=?",
               (ended_on, time.time(), link_id))
    audit(db, actor, "patient_organization.end", link_id, {"ended_on": None}, {"ended_on": ended_on})


def of_patient(db, patient_id):
    """One patient's current organizational relations with the organization and contact rows joined."""
    rows = []
    for row in db.execute(
            "SELECT l.*,o.name AS organization_name,o.kind AS organization_kind,o.phone AS organization_phone "
            "FROM patient_organizations l JOIN organizations o USING(organization_id) "
            "WHERE l.patient_id=? ORDER BY l.ended_on IS NOT NULL,l.relation", (patient_id,)):
        row = dict(row)
        row["relation_label"] = RELATIONS.get(row["relation"], row["relation"])
        if row.get("contact_id"):
            contact = db.execute("SELECT * FROM organization_contacts WHERE contact_id=?",
                                 (row["contact_id"],)).fetchone()
            row["contact"] = dict(contact) if contact else None
        rows.append(row)
    return rows


def patients_of(db, organization_id):
    """The organization's current patients — ended relations are not listed."""
    return [dict(row) for row in db.execute(
        "SELECT l.link_id,l.relation,p.patient_id,p.name FROM patient_organizations l JOIN patients p USING(patient_id) "
        "WHERE l.organization_id=? AND l.ended_on IS NULL ORDER BY p.name", (organization_id,))]

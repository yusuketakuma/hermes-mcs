"""薬学的管理指導の計画・医師指示・同意・初回説明の記録（#434）。

確定は薬剤師だけ、下書きの入力は事務も可。版は追記だけの履歴に残し、3年保存を妨げないよう削除しない。
見直しの期限は確定から1か月。期限切れや未作成は「確認が必要」と出し、算定の可否は断定しない。"""
import datetime
import json
import time

import homecare_records as records
from homecare_store import Conflict, audit, transaction

TEXT_LIMITS = {"disease": 200, "policy": 500, "instructed_by": 100, "instruction_note": 500,
               "consent_note": 200, "management": 500, "guidance": 1000, "frequency": 100}
DATE_FIELDS = ("instructed_on", "consent_on", "first_explanation_on", "emergency_doc_on", "valid_from")
EDIT_FIELDS = tuple(TEXT_LIMITS) + DATE_FIELDS


def _pharmacist(db, actor, registry):
    quals = [row[0] for row in db.execute("SELECT code FROM staff_qualifications WHERE staff_id=?", (actor,))]
    return any(code in quals for module in registry.modules for code in module.qualifications if "pharmacist" in code)


def _clean(values):
    bad = []
    row = {}
    for field, limit in TEXT_LIMITS.items():
        value = values.get(field) or ""
        if not isinstance(value, str) or len(value) > limit:
            bad.append(field)
        row[field] = value if isinstance(value, str) else ""
    for field in DATE_FIELDS:
        value = values.get(field) or ""
        if value:
            try:
                datetime.date.fromisoformat(value)
            except ValueError:
                bad.append(field)
        row[field] = value
    if bad:
        raise records.InvalidFields(sorted(set(bad)))
    return row


def of_patient(db, patient_id):
    return [dict(row) for row in db.execute(
        "SELECT * FROM pharmacy_care_plans WHERE patient_id=? ORDER BY created_at DESC", (patient_id,))]


def current(db, patient_id):
    row = db.execute(
        "SELECT * FROM pharmacy_care_plans WHERE patient_id=? AND status='confirmed' ORDER BY confirmed_at DESC LIMIT 1",
        (patient_id,)).fetchone()
    return dict(row) if row else None


def revisions(db, plan_id):
    return [dict(row) for row in db.execute(
            "SELECT revision_id,version,actor,created_at FROM pharmacy_care_plan_revisions WHERE plan_id=? ORDER BY version",
            (plan_id,))]


def create_tx(db, values, *, actor):
    if not db.in_transaction:
        raise RuntimeError("care plan write outside transaction")
    records.require_actor(db, actor)
    patient_id = values.get("patient_id")
    if type(patient_id) is not int:
        raise records.InvalidFields(["patient_id"])
    row = _clean(values)
    now = time.time()
    cursor = db.execute(
        "INSERT INTO pharmacy_care_plans(patient_id,disease,policy,instructed_by,instructed_on,instruction_note,"
        "consent_on,consent_note,first_explanation_on,emergency_doc_on,management,guidance,frequency,valid_from,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (patient_id, row["disease"], row["policy"], row["instructed_by"], row["instructed_on"],
         row["instruction_note"], row["consent_on"], row["consent_note"], row["first_explanation_on"],
         row["emergency_doc_on"], row["management"], row["guidance"], row["frequency"], row["valid_from"], now, now))
    audit(db, actor, "care_plan.create", cursor.lastrowid, None, {"patient_id": patient_id})
    return {"plan_id": cursor.lastrowid, "patient_id": patient_id, "status": "draft", "version": 1, **row}


def update_tx(db, plan_id, values, *, expected_version, actor):
    """Edit a draft's fields. Confirmed plans are revised with revise_tx so the confirmed text never drifts."""
    row = db.execute("SELECT * FROM pharmacy_care_plans WHERE plan_id=?", (plan_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    if row["status"] != "draft":
        raise Conflict("already_confirmed")
    cleaned = _clean(values)
    assignments = ",".join(f"{field}=?" for field in EDIT_FIELDS)
    db.execute(f"UPDATE pharmacy_care_plans SET {assignments},version=version+1,updated_at=? WHERE plan_id=?",
               (*[cleaned[field] for field in EDIT_FIELDS], time.time(), plan_id))
    audit(db, actor, "care_plan.update", plan_id, None, cleaned)
    return dict(db.execute("SELECT * FROM pharmacy_care_plans WHERE plan_id=?", (plan_id,)).fetchone())


def confirm_tx(db, registry, plan_id, *, expected_version, actor):
    """Confirm a draft or a revision: pharmacists only. The whole snapshot is appended to the revisions."""
    row = db.execute("SELECT * FROM pharmacy_care_plans WHERE plan_id=?", (plan_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    if not _pharmacist(db, actor, registry):
        raise records.InvalidFields(["pharmacist_required"])
    now = time.time()
    db.execute("UPDATE pharmacy_care_plans SET status='confirmed',confirmed_by=?,confirmed_at=?,version=version+1,"
               "updated_at=? WHERE plan_id=?", (actor, now, now, plan_id))
    updated = dict(db.execute("SELECT * FROM pharmacy_care_plans WHERE plan_id=?", (plan_id,)).fetchone())
    db.execute("INSERT INTO pharmacy_care_plan_revisions(plan_id,version,snapshot_json,actor,created_at) VALUES(?,?,?,?,?)",
               (plan_id, updated["version"], json.dumps({key: updated[key] for key in EDIT_FIELDS}, ensure_ascii=False,
                                                        sort_keys=True), actor, now))
    audit(db, actor, "care_plan.confirm", plan_id, {"status": row["status"]}, {"status": "confirmed"})
    return updated


def revise_tx(db, plan_id, values, *, expected_version, actor):
    """Start a revision of a confirmed plan: fields change and the plan goes back to draft until confirmed.

    Draft input is open to clerical staff; only the confirm is pharmacist-only."""
    row = db.execute("SELECT * FROM pharmacy_care_plans WHERE plan_id=?", (plan_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    cleaned = _clean(values)
    assignments = ",".join(f"{field}=?" for field in EDIT_FIELDS)
    db.execute(f"UPDATE pharmacy_care_plans SET {assignments},status='draft',version=version+1,updated_at=? "
               "WHERE plan_id=?", (*[cleaned[field] for field in EDIT_FIELDS], time.time(), plan_id))
    audit(db, actor, "care_plan.revise", plan_id, {"status": row["status"]}, {"status": "draft"})
    return dict(db.execute("SELECT * FROM pharmacy_care_plans WHERE plan_id=?", (plan_id,)).fetchone())


def review_status(db, patient_id):
    """The review deadline: one month after the last confirm. Never a billing judgment — 'confirmation needed'."""
    plan = current(db, patient_id)
    if plan is None:
        draft = db.execute("SELECT 1 FROM pharmacy_care_plans WHERE patient_id=? AND status='draft'",
                           (patient_id,)).fetchone()
        return {"state": "draft_open" if draft else "missing", "label": "確認が必要"}
    confirmed = datetime.date.fromtimestamp(plan["confirmed_at"] or 0)
    deadline = datetime.date(confirmed.year + (confirmed.month == 12), confirmed.month % 12 + 1,
                             min(confirmed.day, 28))
    today = datetime.date.today()
    days = (deadline - today).days
    if days < 0:
        state = "overdue"
    elif days <= 7:
        state = "due_soon"
    else:
        state = "current"
    return {"state": state, "deadline": deadline.isoformat(), "days": days, "label": "確認が必要" if state != "current" else ""}

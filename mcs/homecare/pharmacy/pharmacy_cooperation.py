"""Cooperative-pharmacy enrollments and substitute-visit cases in the pharmacy ledger."""
from __future__ import annotations

import re
import time

from homecare_records import InvalidFields, calendar_date, get, require_actor, text_field, unknown_fields
from homecare_store import Conflict, audit, transaction

ENROLLMENT_FIELDS = ("patient_id", "status", "contracted", "contracted_on", "patient_explained", "professions_explained",
                     "initial_document_delivered", "backup_pharmacy_name", "note")
ENROLLMENT_STATUSES = ("preparing", "active", "suspended", "ended")
CASE_FIELDS = ("patient_id", "status", "requested_at", "needed_by", "reason", "request_details", "visitor_name",
               "planned_visit_at", "reported_at", "report_summary", "doctor_report_needed", "urgency",
               "prescription_accepted", "settlement_month", "base_amount", "transport_amount", "rate_percent",
               "settlement_status", "mcs_project_id", "request_message_id", "response_message_id", "report_message_id", "note")
CASE_STATUSES = ("requested", "accepted", "declined", "reported", "settled", "cancelled")
OPEN_CASE_STATUSES = ("requested", "accepted")
URGENCIES = ("unknown", "low", "medium", "high")
SETTLEMENT_STATUSES = ("unconfirmed", "confirmed", "invoiced", "paid")
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _bool_field(values, bad, field, *, default=False):
    value = values.get(field, default)
    if type(value) is bool:
        return int(value)
    if type(value) is int and value in (0, 1):
        return value
    bad.append(field)
    return 0


def _optional_bool(values, bad, field):
    value = values.get(field)
    if value is None:
        return None
    if type(value) is bool:
        return int(value)
    if type(value) is int and value in (0, 1):
        return value
    bad.append(field)
    return None


def _optional_positive_id(values, bad, field):
    value = values.get(field)
    if value in (None, ""):
        return None
    if type(value) is not int or value <= 0:
        bad.append(field)
        return None
    return value


def _amount(values, bad, field, *, default=None):
    value = values.get(field, default)
    if value in (None, ""):
        return None if default is None else default
    if type(value) is not int or not 0 <= value <= 1000000:
        bad.append(field)
        return default
    return value


def _clean_enrollment(db, values):
    bad = unknown_fields(values, ENROLLMENT_FIELDS)
    patient_id = values.get("patient_id")
    if type(patient_id) is not int or db.execute("SELECT 1 FROM patients WHERE patient_id=?", (patient_id,)).fetchone() is None:
        bad.append("patient_id")
    row = {"patient_id": patient_id,
           "backup_pharmacy_name": text_field(values, bad, "backup_pharmacy_name", 100) or "八幡薬剤師会薬局",
           "note": text_field(values, bad, "note", 500)}
    row["status"] = values.get("status", "preparing")
    if row["status"] not in ENROLLMENT_STATUSES:
        bad.append("status")
    contracted_on = values.get("contracted_on") or None
    if contracted_on is not None and not calendar_date(contracted_on):
        bad.append("contracted_on")
    row["contracted_on"] = contracted_on
    row["contracted"] = _bool_field(values, bad, "contracted") or int(contracted_on is not None)
    for field in ("patient_explained", "professions_explained", "initial_document_delivered"):
        row[field] = _bool_field(values, bad, field)
    if bad:
        raise InvalidFields(bad)
    return row


def enrollment_of(db, patient_id):
    row = db.execute("SELECT * FROM pharmacy_cooperation_enrollments WHERE patient_id=?", (patient_id,)).fetchone()
    return None if row is None else dict(row)


def enrollment(db, enrollment_id):
    row = db.execute("SELECT * FROM pharmacy_cooperation_enrollments WHERE enrollment_id=?", (enrollment_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def save_enrollment_tx(db, values, *, actor, expected_version=None):
    """Create or replace a patient's cooperative-pharmacy enrollment inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("cooperation enrollment write outside transaction")
    if not isinstance(values, dict):
        raise InvalidFields(["values"])
    require_actor(db, actor)
    candidate = values.get("patient_id")
    before = enrollment_of(db, candidate) if type(candidate) is int else None
    merged = values
    if before is not None:
        merged = {field: before[field] for field in ENROLLMENT_FIELDS if field in before} | values
    row = _clean_enrollment(db, merged)
    now = time.time()
    if before is None:
        enrollment_id = db.execute(
            f"INSERT INTO pharmacy_cooperation_enrollments({','.join(row)},created_at,updated_at) VALUES"
            f"({','.join('?' * len(row))},?,?)", (*row.values(), now, now)).lastrowid
        after = enrollment(db, enrollment_id)
        audit(db, actor, "pharmacy.cooperation.enrollment.create", enrollment_id, None, after)
        return after
    if type(expected_version) is not int:
        raise InvalidFields(["expected_version"])
    if before["version"] != expected_version:
        raise Conflict("version_conflict")
    values_without_patient = {key: value for key, value in row.items() if key != "patient_id"}
    db.execute(
        f"UPDATE pharmacy_cooperation_enrollments SET {','.join(f'{field}=?' for field in values_without_patient)},"
        "version=version+1,updated_at=? WHERE enrollment_id=? AND version=?",
        (*values_without_patient.values(), now, before["enrollment_id"], expected_version))
    after = enrollment(db, before["enrollment_id"])
    audit(db, actor, "pharmacy.cooperation.enrollment.update", before["enrollment_id"], before, after)
    return after


def save_enrollment(db, values, *, actor, expected_version=None):
    with transaction(db):
        return save_enrollment_tx(db, values, actor=actor, expected_version=expected_version)


def _clean_case(db, values):
    bad = unknown_fields(values, CASE_FIELDS)
    patient_id = values.get("patient_id")
    if type(patient_id) is not int or db.execute("SELECT 1 FROM patients WHERE patient_id=?", (patient_id,)).fetchone() is None:
        bad.append("patient_id")
    row = {"patient_id": patient_id,
           "requested_at": text_field(values, bad, "requested_at", 40),
           "needed_by": text_field(values, bad, "needed_by", 80),
           "reason": text_field(values, bad, "reason", 500),
           "request_details": text_field(values, bad, "request_details", 500),
           "visitor_name": text_field(values, bad, "visitor_name", 60),
           "planned_visit_at": text_field(values, bad, "planned_visit_at", 80),
           "reported_at": text_field(values, bad, "reported_at", 40),
           "report_summary": text_field(values, bad, "report_summary", 1000),
           "note": text_field(values, bad, "note", 500)}
    row["status"] = values.get("status", "requested")
    if row["status"] not in CASE_STATUSES:
        bad.append("status")
    row["urgency"] = values.get("urgency", "unknown")
    if row["urgency"] not in URGENCIES:
        bad.append("urgency")
    row["settlement_status"] = values.get("settlement_status", "unconfirmed")
    if row["settlement_status"] not in SETTLEMENT_STATUSES:
        bad.append("settlement_status")
    month = values.get("settlement_month") or ""
    if month and not _MONTH.match(month):
        bad.append("settlement_month")
    row["settlement_month"] = month
    for field in ("doctor_report_needed", "prescription_accepted"):
        row[field] = _optional_bool(values, bad, field)
    row["base_amount"] = _amount(values, bad, "base_amount")
    transport = _amount(values, bad, "transport_amount", default=0)
    row["transport_amount"] = 0 if transport is None else transport
    rate = values.get("rate_percent", 150)
    if type(rate) is not int or not 1 <= rate <= 500:
        bad.append("rate_percent")
        rate = 150
    row["rate_percent"] = rate
    for field in ("mcs_project_id", "request_message_id", "response_message_id", "report_message_id"):
        row[field] = _optional_positive_id(values, bad, field)
    if row["status"] in ("reported", "settled") and not row["settlement_month"] and _MONTH.match(row["reported_at"][:7]):
        row["settlement_month"] = row["reported_at"][:7]
    # Settlement completion is one fact in the workflow: paying a reported case also settles it.
    if row["status"] == "reported" and row["settlement_status"] == "paid":
        row["status"] = "settled"
    elif row["status"] == "settled" and row["settlement_status"] != "paid":
        row["settlement_status"] = "paid"
    if bad:
        raise InvalidFields(bad)
    return row


def case(db, case_id):
    row = db.execute("SELECT * FROM pharmacy_cooperation_cases WHERE case_id=?", (case_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return _case_shape(db, dict(row))


def _case_shape(db, row):
    if "patient_name" not in row:
        patient = db.execute("SELECT name,kana FROM patients WHERE patient_id=?", (row["patient_id"],)).fetchone()
        row["patient_name"] = patient["name"] if patient else None
    row["settlement_amount"] = settlement_amount(row)
    return row


def settlement_amount(row):
    """The current calculation in yen: base amount at 10/10 times the case rate, plus transport."""
    if row.get("base_amount") is None:
        return None
    return int(row["base_amount"] * row.get("rate_percent", 150) / 100) + row.get("transport_amount", 0)


def create_case_tx(db, values, *, actor):
    if not db.in_transaction:
        raise RuntimeError("cooperation case write outside transaction")
    if not isinstance(values, dict):
        raise InvalidFields(["values"])
    require_actor(db, actor)
    row = _clean_case(db, values)
    now = time.time()
    case_id = db.execute(
        f"INSERT INTO pharmacy_cooperation_cases({','.join(row)},created_at,updated_at) VALUES"
        f"({','.join('?' * len(row))},?,?)", (*row.values(), now, now)).lastrowid
    created = case(db, case_id)
    audit(db, actor, "pharmacy.cooperation.case.create", case_id, None, created)
    return created


def create_case(db, values, *, actor):
    with transaction(db):
        return create_case_tx(db, values, actor=actor)


def update_case_tx(db, case_id, values, *, expected_version, actor):
    if not db.in_transaction:
        raise RuntimeError("cooperation case write outside transaction")
    if not isinstance(values, dict) or type(expected_version) is not int or "patient_id" in values:
        raise InvalidFields(["values"])
    require_actor(db, actor)
    before = case(db, case_id)
    if before["version"] != expected_version:
        raise Conflict("version_conflict")
    row = _clean_case(db, {field: before[field] for field in CASE_FIELDS} | values)
    db.execute(f"UPDATE pharmacy_cooperation_cases SET {','.join(f'{field}=?' for field in row)},"
               "version=version+1,updated_at=? WHERE case_id=? AND version=?",
               (*row.values(), time.time(), case_id, expected_version))
    after = case(db, case_id)
    audit(db, actor, "pharmacy.cooperation.case.update", case_id, before, after)
    return after


def update_case(db, case_id, values, *, expected_version, actor):
    with transaction(db):
        return update_case_tx(db, case_id, values, expected_version=expected_version, actor=actor)


def list_cases(db, *, patient_id=None, status=None, month=None, limit=50, offset=0):
    clauses, values = [], []
    if patient_id is not None:
        get(db, "patient", patient_id)
        clauses.append("c.patient_id=?")
        values.append(patient_id)
    if status:
        if status not in CASE_STATUSES:
            raise ValueError("bad_request")
        clauses.append("c.status=?")
        values.append(status)
    if month:
        if not _MONTH.match(month):
            raise ValueError("bad_request")
        clauses.append("COALESCE(NULLIF(c.settlement_month,''),substr(c.reported_at,1,7))=?")
        values.append(month)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return [_case_shape(db, dict(row)) for row in db.execute(
        "SELECT c.*,p.name AS patient_name,p.kana AS patient_kana FROM pharmacy_cooperation_cases c "
        "JOIN patients p ON p.patient_id=c.patient_id" + where +
        " ORDER BY c.case_id DESC LIMIT ? OFFSET ?", (*values, limit, offset))]


def events_for_case(db, case_id):
    case(db, case_id)
    return [dict(row) for row in db.execute(
        "SELECT event_id,case_id,patient_id,project_id,message_id,template_no,event_kind,match_state,"
        "sender_name,organization,posted_at,posted_at_ts,parsed_json,imported_at "
        "FROM pharmacy_cooperation_events WHERE case_id=? ORDER BY event_id", (case_id,))]


def events_for_patient(db, patient_id, *, limit=20, offset=0):
    get(db, "patient", patient_id)
    return [dict(row) for row in db.execute(
        "SELECT event_id,case_id,patient_id,project_id,message_id,template_no,event_kind,match_state,"
        "sender_name,organization,posted_at,posted_at_ts,parsed_json,imported_at "
        "FROM pharmacy_cooperation_events WHERE patient_id=? ORDER BY event_id DESC LIMIT ? OFFSET ?",
        (patient_id, limit, offset))]


def list_unlinked_events(db, *, limit=50, offset=0):
    """Recent imported template posts whose room has no confirmed single-patient link."""
    return [dict(row) for row in db.execute(
        "SELECT event_id,project_id,message_id,template_no,event_kind,sender_name,organization,posted_at,"
        "substr(body_text,1,160) AS body_excerpt,imported_at FROM pharmacy_cooperation_events "
        "WHERE match_state='unlinked' ORDER BY event_id DESC LIMIT ? OFFSET ?", (limit, offset))]


def list_enrollments(db, *, status=None):
    if status is not None and status not in ENROLLMENT_STATUSES:
        raise ValueError("bad_request")
    where, values = ("", ()) if status is None else (" WHERE e.status=?", (status,))
    return [dict(row) for row in db.execute(
        "SELECT e.*,p.name AS patient_name,p.kana AS patient_kana,p.status AS patient_status "
        "FROM pharmacy_cooperation_enrollments e JOIN patients p ON p.patient_id=e.patient_id" + where +
        " ORDER BY e.status='ended',p.kana,p.name,e.patient_id", values)]


def settlement_rows(db, month):
    if not _MONTH.match(month or ""):
        raise ValueError("bad_request")
    rows = list_cases(db, month=month, limit=1000)
    return {"month": month,
            "items": rows,
            "case_count": len(rows),
            "base_total": sum(row["base_amount"] or 0 for row in rows),
            "transport_total": sum(row["transport_amount"] for row in rows),
            "settlement_total": sum(row["settlement_amount"] or 0 for row in rows),
            "unconfirmed": sum(row["settlement_status"] == "unconfirmed" for row in rows)}

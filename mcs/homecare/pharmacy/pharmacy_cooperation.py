"""Cooperative-pharmacy enrollments, shared patient profiles, substitute visits and reports."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import time

from homecare_records import InvalidFields, calendar_date, get, require_actor, text_field, unknown_fields
import homecare_records as records
from homecare_store import Conflict, audit, transaction

JST = timezone(timedelta(hours=9))
ENROLLMENT_FIELDS = ("patient_id", "status", "contracted", "contracted_on", "patient_explained", "professions_explained",
                     "initial_document_delivered", "initial_document_delivered_on", "professions_explained_detail", "backup_pharmacy_name", "note", "ended_on", "end_reason")
ENROLLMENT_STATUSES = ("preparing", "active", "suspended", "ended")
CASE_FIELDS = ("patient_id", "status", "requested_at", "needed_by", "reason", "request_details", "visitor_name",
               "planned_visit_at", "reported_at", "report_summary", "doctor_report_needed", "urgency",
               "prescription_accepted", "settlement_month", "base_amount", "transport_amount", "rate_percent",
               "settlement_status", "mcs_project_id", "request_message_id", "response_message_id", "report_message_id",
               "service_category", "time_band", "physician_requested", "physician_name", "physician_requested_at",
               "nonbillable_reason", "note")
CASE_STATUSES = ("requested", "accepted", "declined", "reported", "settled", "cancelled")
OPEN_CASE_STATUSES = ("requested", "accepted")
URGENCIES = ("unknown", "low", "medium", "high")
SETTLEMENT_STATUSES = ("unconfirmed", "confirmed", "invoiced", "paid")
SERVICE_CATEGORIES = ("unknown", "regular_medical_1", "regular_medical_2", "regular_medical_3",
                      "regular_care_1", "regular_care_2", "regular_care_3", "emergency_1", "emergency_2", "nonbillable")
TIME_BANDS = ("unknown", "none", "night", "holiday", "midnight")
BASE_AMOUNTS = {
    "regular_medical_1": 6500, "regular_medical_2": 3200, "regular_medical_3": 2900,
    "regular_care_1": 5180, "regular_care_2": 3790, "regular_care_3": 3420,
    "emergency_1": 5000, "emergency_2": 2000, "nonbillable": 0,
}
TIME_ADDITIONS = {"night": 4000, "holiday": 6000, "midnight": 10000}
CATEGORY_REPORT_ORDER = (
    ("regular_medical", "定期訪問の代行（医療）", ("regular_medical_1", "regular_medical_2", "regular_medical_3")),
    ("regular_care", "定期訪問の代行（介護）", ("regular_care_1", "regular_care_2", "regular_care_3")),
    ("emergency_1", "緊急訪問1", ("emergency_1",)),
    ("emergency_2", "緊急訪問2", ("emergency_2",)),
    ("nonbillable", "算定できない対応", ("nonbillable",)),
)
PROFILE_FIELDS = ("patient_id", "management_no", "shared_address", "shared_contact", "emergency_contact", "insurance_type", "care_level", "primary_doctor_name",
                  "primary_doctor_institution", "primary_doctor_after_hours", "nursing_contact", "caremanager_contact",
                  "other_professions_contact", "visit_frequency", "plan_summary", "medication_history_summary",
                  "medication_management_note", "allergy_side_effect", "interaction_note",
                  "terminal_cancer_or_injectable_narcotics", "medical_narcotics", "narcotics_note", "pca", "sterile",
                  "visit_caution", "distance_within_16km", "source_message_id", "source_posted_at")
INSURANCE_TYPES = ("unknown", "medical", "care")
CONTACT_FIELDS = ("patient_id", "received_at", "receiver_name", "caller_kind", "caller_detail", "subject",
                  "core_contact_result", "response_kind", "response_detail", "case_id", "message_id", "note")
CALLER_KINDS = ("unknown", "patient", "family", "nursing", "doctor", "other")
RESPONSE_KINDS = ("unknown", "advice", "doctor_guidance", "substitute_visit", "other")
INCIDENT_FIELDS = ("patient_id", "incident_kind", "occurred_at", "scene", "summary", "patient_impact", "response",
                   "cause", "prevention", "explanation_state", "report_state")
INCIDENT_KINDS = ("accident", "near_miss", "complaint", "privacy")
INCIDENT_SCENES = ("request", "visit", "dispensing", "mcs", "billing", "other")
INCIDENT_IMPACTS = ("none", "minor", "treatment_required", "unknown")
EXPLANATION_STATES = ("done", "pending", "unnecessary")
REPORT_STATES = ("draft", "reported")
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
# Column text limits, shared by the manual forms (which refuse longer text) and the MCS importer (which clips to them).
ENROLLMENT_TEXT_LIMITS = {"backup_pharmacy_name": 100, "note": 500, "professions_explained_detail": 200, "end_reason": 100}
CASE_TEXT_LIMITS = {"requested_at": 40, "needed_by": 80, "reason": 500, "request_details": 500, "visitor_name": 60,
                    "planned_visit_at": 80, "reported_at": 40, "report_summary": 1000, "physician_name": 60,
                    "physician_requested_at": 40, "nonbillable_reason": 200, "note": 500}
PROFILE_TEXT_LIMITS = {"management_no": 40, "shared_address": 200, "shared_contact": 200, "emergency_contact": 200,
                       "care_level": 20, "primary_doctor_name": 60, "primary_doctor_institution": 100,
                       "primary_doctor_after_hours": 200, "nursing_contact": 200, "caremanager_contact": 200,
                       "other_professions_contact": 200, "visit_frequency": 80, "plan_summary": 1000,
                       "medication_history_summary": 1000, "medication_management_note": 500, "allergy_side_effect": 500,
                       "interaction_note": 500, "narcotics_note": 200, "visit_caution": 500, "source_posted_at": 40}
CONTACT_TEXT_LIMITS = {"received_at": 40, "receiver_name": 60, "caller_detail": 100, "subject": 1000,
                       "core_contact_result": 200, "response_detail": 500, "note": 500}
# rate_percent is a percentage; the settlement keeps whole yen and truncates the fraction (切り捨て).
RATE_DENOMINATOR = 100


def clip_text(values, limits):
    """``values`` with each text named in ``limits`` stripped and cut to its column limit, for imported posts."""
    return {field: value.strip()[:limits[field]] if field in limits and isinstance(value, str) else value
            for field, value in values.items()}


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


def _patient_exists(db, patient_id):
    return type(patient_id) is int and db.execute("SELECT 1 FROM patients WHERE patient_id=?", (patient_id,)).fetchone() is not None


def _clean_enrollment(db, values):
    bad = unknown_fields(values, ENROLLMENT_FIELDS)
    patient_id = values.get("patient_id")
    if not _patient_exists(db, patient_id):
        bad.append("patient_id")
    row = {"patient_id": patient_id}
    for field, limit in ENROLLMENT_TEXT_LIMITS.items():
        row[field] = text_field(values, bad, field, limit)
    row["backup_pharmacy_name"] = row["backup_pharmacy_name"] or "八幡薬剤師会薬局"
    row["status"] = values.get("status", "preparing")
    if row["status"] not in ENROLLMENT_STATUSES:
        bad.append("status")
    contracted_on = values.get("contracted_on") or None
    if contracted_on is not None and not calendar_date(contracted_on):
        bad.append("contracted_on")
    row["contracted_on"] = contracted_on
    ended_on = values.get("ended_on") or None
    if ended_on is not None and not calendar_date(ended_on):
        bad.append("ended_on")
    row["ended_on"] = ended_on
    delivered_on = values.get("initial_document_delivered_on") or None
    if delivered_on is not None and not calendar_date(delivered_on):
        bad.append("initial_document_delivered_on")
    row["initial_document_delivered_on"] = delivered_on
    row["contracted"] = _bool_field(values, bad, "contracted") or int(contracted_on is not None)
    for field in ("patient_explained", "professions_explained", "initial_document_delivered"):
        row[field] = _bool_field(values, bad, field)
    row["initial_document_delivered"] = row["initial_document_delivered"] or int(delivered_on is not None)
    if row["status"] != "ended" and (row["ended_on"] or row["end_reason"]):
        bad.append("status")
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
    if not _patient_exists(db, patient_id):
        bad.append("patient_id")
    row = {"patient_id": patient_id}
    for field, limit in CASE_TEXT_LIMITS.items():
        row[field] = text_field(values, bad, field, limit)
    row["status"] = values.get("status", "requested")
    if row["status"] not in CASE_STATUSES:
        bad.append("status")
    row["urgency"] = values.get("urgency", "unknown")
    if row["urgency"] not in URGENCIES:
        bad.append("urgency")
    row["settlement_status"] = values.get("settlement_status", "unconfirmed")
    if row["settlement_status"] not in SETTLEMENT_STATUSES:
        bad.append("settlement_status")
    row["service_category"] = values.get("service_category", "unknown")
    if row["service_category"] not in SERVICE_CATEGORIES:
        bad.append("service_category")
    row["time_band"] = values.get("time_band", "unknown")
    if row["time_band"] not in TIME_BANDS:
        bad.append("time_band")
    month = values.get("settlement_month") or ""
    if month and not _MONTH.match(month):
        bad.append("settlement_month")
    row["settlement_month"] = month
    for field in ("doctor_report_needed", "prescription_accepted", "physician_requested"):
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
    if row["service_category"] == "nonbillable" and not row["nonbillable_reason"]:
        bad.append("nonbillable_reason")
    if row["service_category"] in ("emergency_1", "emergency_2"):
        if row["physician_requested"] != 1:
            bad.append("physician_requested")
        if not row["physician_name"]:
            bad.append("physician_name")
    if row["time_band"] in ("night", "holiday", "midnight") and row["service_category"] != "emergency_1":
        bad.append("time_band")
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


def _management_numbers(db, patient_ids):
    """``{patient_id: management_no}`` for the shared profiles of ``patient_ids`` in one query."""
    patient_ids = sorted(set(patient_ids))
    if not patient_ids:
        return {}
    return {row["patient_id"]: row["management_no"] for row in db.execute(
        "SELECT patient_id,management_no FROM pharmacy_cooperation_patient_profiles "
        f"WHERE patient_id IN ({','.join('?' * len(patient_ids))})", patient_ids)}


def _case_shape(db, row, management_numbers=None):
    if "patient_name" not in row:
        patient = db.execute("SELECT name,kana FROM patients WHERE patient_id=?", (row["patient_id"],)).fetchone()
        row["patient_name"] = patient["name"] if patient else None
    if management_numbers is None:
        management_numbers = _management_numbers(db, [row["patient_id"]])
    row["management_no"] = management_numbers.get(row["patient_id"], "")
    row["suggested_base_amount"] = suggested_base_amount(row.get("service_category"), row.get("time_band"))
    row["settlement_amount"] = settlement_amount(row)
    return row


def suggested_base_amount(service_category, time_band="unknown"):
    """The table amount for a selected billing category; the person still confirms insurance judgment."""
    base = BASE_AMOUNTS.get(service_category or "unknown")
    if base is None:
        return None
    if service_category == "emergency_1":
        base += TIME_ADDITIONS.get(time_band or "unknown", 0)
    return base


def settlement_amount(row):
    """The current calculation in yen: base amount at 10/10 times the case rate, plus transport."""
    if row.get("base_amount") is None:
        return None
    return row["base_amount"] * row.get("rate_percent", 150) // RATE_DENOMINATOR + row.get("transport_amount", 0)


def create_case_tx(db, values, *, actor):
    if not db.in_transaction:
        raise RuntimeError("cooperation case write outside transaction")
    if not isinstance(values, dict):
        raise InvalidFields(["values"])
    require_actor(db, actor)
    enrollment = enrollment_of(db, values.get("patient_id"))
    if enrollment and enrollment["status"] == "ended":
        raise ValueError("bad_request")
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
    """Cases newest first; ``limit=None`` returns every matching case."""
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
    # SQLite reads a negative LIMIT as no limit.
    rows = [dict(row) for row in db.execute(
        "SELECT c.*,p.name AS patient_name,p.kana AS patient_kana FROM pharmacy_cooperation_cases c "
        "JOIN patients p ON p.patient_id=c.patient_id" + where +
        " ORDER BY c.case_id DESC LIMIT ? OFFSET ?", (*values, -1 if limit is None else limit, offset))]
    management_numbers = _management_numbers(db, [row["patient_id"] for row in rows])
    return [_case_shape(db, row, management_numbers) for row in rows]


def _clean_profile(db, values):
    bad = unknown_fields(values, PROFILE_FIELDS)
    patient_id = values.get("patient_id")
    if not _patient_exists(db, patient_id):
        bad.append("patient_id")
    row = {"patient_id": patient_id}
    for field, limit in PROFILE_TEXT_LIMITS.items():
        row[field] = text_field(values, bad, field, limit)
    row["insurance_type"] = values.get("insurance_type", "unknown")
    if row["insurance_type"] not in INSURANCE_TYPES:
        bad.append("insurance_type")
    for field in ("terminal_cancer_or_injectable_narcotics", "medical_narcotics", "pca", "sterile", "distance_within_16km"):
        row[field] = _optional_bool(values, bad, field)
    row["source_message_id"] = _optional_positive_id(values, bad, "source_message_id")
    if bad:
        raise InvalidFields(bad)
    return row


def profile_of(db, patient_id):
    row = db.execute("SELECT * FROM pharmacy_cooperation_patient_profiles WHERE patient_id=?", (patient_id,)).fetchone()
    return None if row is None else dict(row)


def profile(db, profile_id):
    row = db.execute("SELECT * FROM pharmacy_cooperation_patient_profiles WHERE profile_id=?", (profile_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def missing_profile_items(profile):
    """Required registration facts still blank or unknown in the structured profile."""
    if not profile:
        return ["管理番号", "保険区分", "主治医", "主治医の時間外連絡", "訪問頻度", "服薬管理の注意", "アレルギー・副作用歴"]
    missing = []
    if not profile["management_no"]:
        missing.append("管理番号")
    if profile["insurance_type"] == "unknown":
        missing.append("保険区分")
    if not profile["primary_doctor_name"]:
        missing.append("主治医")
    if not profile["primary_doctor_after_hours"]:
        missing.append("主治医の時間外連絡")
    if not profile["visit_frequency"]:
        missing.append("訪問頻度")
    if not profile["medication_management_note"]:
        missing.append("服薬管理の注意")
    if not profile["allergy_side_effect"]:
        missing.append("アレルギー・副作用歴")
    return missing


def save_profile_tx(db, values, *, actor, expected_version=None):
    if not db.in_transaction:
        raise RuntimeError("cooperation profile write outside transaction")
    if not isinstance(values, dict):
        raise InvalidFields(["values"])
    require_actor(db, actor)
    candidate = values.get("patient_id")
    before = profile_of(db, candidate) if type(candidate) is int else None
    merged = values if before is None else {field: before[field] for field in PROFILE_FIELDS if field in before} | values
    row = _clean_profile(db, merged)
    now = time.time()
    if before is None:
        profile_id = db.execute(
            f"INSERT INTO pharmacy_cooperation_patient_profiles({','.join(row)},created_at,updated_at) VALUES"
            f"({','.join('?' * len(row))},?,?)", (*row.values(), now, now)).lastrowid
        after = profile(db, profile_id)
        audit(db, actor, "pharmacy.cooperation.profile.create", profile_id, None, after)
        return after
    if type(expected_version) is not int:
        raise InvalidFields(["expected_version"])
    if before["version"] != expected_version:
        raise Conflict("version_conflict")
    changes = {key: value for key, value in row.items() if key != "patient_id"}
    db.execute(f"UPDATE pharmacy_cooperation_patient_profiles SET {','.join(f'{field}=?' for field in changes)},"
               "version=version+1,updated_at=? WHERE profile_id=? AND version=?",
               (*changes.values(), now, before["profile_id"], expected_version))
    after = profile(db, before["profile_id"])
    audit(db, actor, "pharmacy.cooperation.profile.update", before["profile_id"], before, after)
    return after


def save_profile(db, values, *, actor, expected_version=None):
    with transaction(db):
        return save_profile_tx(db, values, actor=actor, expected_version=expected_version)


def merge_imported_profile_tx(db, patient_id, values, audit_write):
    """Merge the latest shared profile facts inside the importer's transaction.

    The shared profile is the cooperative-pharmacy copy of what the core pharmacy sent, so newer shared facts may
    replace older imported facts here. The core patient register is never overwritten through this path.
    """
    if not db.in_transaction:
        raise RuntimeError("cooperation profile import outside transaction")
    before = profile_of(db, patient_id)
    source_message_id = values.get("source_message_id")
    if before and source_message_id and before["source_message_id"] and source_message_id < before["source_message_id"]:
        return before
    base = {field: (before or {}).get(field) for field in PROFILE_FIELDS}
    base["patient_id"] = patient_id
    if base.get("insurance_type") is None:
        base["insurance_type"] = "unknown"
    # A shared post is evidence, not a form: over-long text is kept to the column limit instead of refusing the post.
    for field, value in clip_text(values, PROFILE_TEXT_LIMITS).items():
        if field not in PROFILE_FIELDS or field == "patient_id" or value in (None, ""):
            continue
        if field == "insurance_type" and value == "unknown":
            continue
        base[field] = value
    if not any(base.get(field) not in (None, "", "unknown") for field in PROFILE_FIELDS if field != "patient_id"):
        return before
    row = _clean_profile(db, base)
    now = time.time()
    if before is None:
        profile_id = db.execute(
            f"INSERT INTO pharmacy_cooperation_patient_profiles({','.join(row)},created_at,updated_at) VALUES"
            f"({','.join('?' * len(row))},?,?)", (*row.values(), now, now)).lastrowid
        after = profile(db, profile_id)
        audit_write("pharmacy.cooperation.profile.create", profile_id, None, after)
        return after
    changes = {key: value for key, value in row.items() if key != "patient_id" and value != before.get(key)}
    if not changes:
        return before
    db.execute(f"UPDATE pharmacy_cooperation_patient_profiles SET {','.join(f'{field}=?' for field in changes)},"
               "version=version+1,updated_at=? WHERE profile_id=?",
               (*changes.values(), now, before["profile_id"]))
    after = profile(db, before["profile_id"])
    audit_write("pharmacy.cooperation.profile.update", before["profile_id"], before, after)
    return after


def patient_blank_proposals(db, patient_id):
    """Core patient blanks that the shared profile can fill; existing core values are never overwritten."""
    patient_row = get(db, "patient", patient_id)
    shared = profile_of(db, patient_id) or {}
    proposals = []
    for patient_field, profile_field, label in (
            ("address", "shared_address", "住所"), ("caution_note", "visit_caution", "訪問時の注意")):
        proposed = shared.get(profile_field, "")
        if proposed and not patient_row[patient_field]:
            proposals.append({"field": patient_field, "label": label, "current": patient_row[patient_field], "proposed": proposed})
    return proposals

def apply_profile_to_patient(db, patient_id, *, expected_version, expected_profile_version, actor):
    """Fill blank core patient fields from the shared profile as one human-confirmed write,
    bound in one transaction to both versions the confirming screen actually showed."""
    with transaction(db):
        require_actor(db, actor)
        shared = profile_of(db, patient_id)
        if shared is None:
            raise ValueError("not_found")
        patient_row = get(db, "patient", patient_id)
        if (type(expected_version) is not int or type(expected_profile_version) is not int
                or patient_row["version"] != expected_version
                or shared["version"] != expected_profile_version):
            raise Conflict("version_conflict")
        values = {item["field"]: item["proposed"] for item in patient_blank_proposals(db, patient_id)}
        if not values:
            return patient_row
        return records.update_tx(db, "patient", patient_id, values,
                                 expected_version=expected_version, actor=actor, registry=None)


def _clean_contact(db, values):
    bad = unknown_fields(values, CONTACT_FIELDS)
    patient_id = values.get("patient_id")
    if not _patient_exists(db, patient_id):
        bad.append("patient_id")
    row = {"patient_id": patient_id}
    for field, limit in CONTACT_TEXT_LIMITS.items():
        row[field] = text_field(values, bad, field, limit)
    row["caller_kind"] = values.get("caller_kind", "unknown")
    if row["caller_kind"] not in CALLER_KINDS:
        bad.append("caller_kind")
    row["response_kind"] = values.get("response_kind", "unknown")
    if row["response_kind"] not in RESPONSE_KINDS:
        bad.append("response_kind")
    row["case_id"] = _optional_positive_id(values, bad, "case_id")
    row["message_id"] = _optional_positive_id(values, bad, "message_id")
    if row["case_id"] is not None:
        linked_case = db.execute("SELECT patient_id FROM pharmacy_cooperation_cases WHERE case_id=?",
                                 (row["case_id"],)).fetchone()
        if linked_case is None or linked_case["patient_id"] != row["patient_id"]:
            bad.append("case_id")
    if bad:
        raise InvalidFields(bad)
    return row


def contact(db, contact_id):
    row = db.execute("SELECT * FROM pharmacy_cooperation_direct_contacts WHERE contact_id=?", (contact_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def save_contact_tx(db, values, *, actor, expected_version=None, contact_id=None):
    if not db.in_transaction:
        raise RuntimeError("cooperation contact write outside transaction")
    require_actor(db, actor)
    if not isinstance(values, dict):
        raise InvalidFields(["values"])
    before = contact(db, contact_id) if contact_id is not None else None
    if before is not None and values.get("patient_id") not in (None, "", before["patient_id"]):
        raise InvalidFields(["patient_id"])
    merged = values if before is None else {field: before[field] for field in CONTACT_FIELDS} | values
    row = _clean_contact(db, merged)
    now = time.time()
    if before is None:
        new_id = db.execute(f"INSERT INTO pharmacy_cooperation_direct_contacts({','.join(row)},created_at,updated_at) VALUES"
                            f"({','.join('?' * len(row))},?,?)", (*row.values(), now, now)).lastrowid
        after = contact(db, new_id)
        audit(db, actor, "pharmacy.cooperation.contact.create", new_id, None, after)
        return after
    if type(expected_version) is not int:
        raise InvalidFields(["expected_version"])
    if before["version"] != expected_version:
        raise Conflict("version_conflict")
    changes = {key: value for key, value in row.items() if key != "patient_id"}
    db.execute(f"UPDATE pharmacy_cooperation_direct_contacts SET {','.join(f'{field}=?' for field in changes)},"
               "version=version+1,updated_at=? WHERE contact_id=? AND version=?",
               (*changes.values(), now, contact_id, expected_version))
    after = contact(db, contact_id)
    audit(db, actor, "pharmacy.cooperation.contact.update", contact_id, before, after)
    return after


def save_contact(db, values, *, actor, expected_version=None, contact_id=None):
    with transaction(db):
        return save_contact_tx(db, values, actor=actor, expected_version=expected_version, contact_id=contact_id)


def import_contact_tx(db, values, audit_write):
    """Create a direct-contact record from a template 8 post inside the importer transaction."""
    if not db.in_transaction:
        raise RuntimeError("cooperation contact import outside transaction")
    row = _clean_contact(db, values)
    duplicate = db.execute(
        "SELECT contact_id FROM pharmacy_cooperation_direct_contacts WHERE patient_id=? AND received_at=? "
        "AND caller_detail=? AND subject=? ORDER BY contact_id DESC LIMIT 1",
        (row["patient_id"], row["received_at"], row["caller_detail"], row["subject"])).fetchone()
    if duplicate is not None:
        return contact(db, duplicate["contact_id"])
    now = time.time()
    contact_id = db.execute(f"INSERT INTO pharmacy_cooperation_direct_contacts({','.join(row)},created_at,updated_at) VALUES"
                            f"({','.join('?' * len(row))},?,?)", (*row.values(), now, now)).lastrowid
    after = contact(db, contact_id)
    audit_write("pharmacy.cooperation.contact.create", contact_id, None, after)
    return after


def list_contacts(db, *, patient_id=None, limit=50, offset=0):
    if patient_id is not None:
        get(db, "patient", patient_id)
        rows = db.execute("SELECT * FROM pharmacy_cooperation_direct_contacts WHERE patient_id=? "
                          "ORDER BY contact_id DESC LIMIT ? OFFSET ?", (patient_id, limit, offset))
    else:
        rows = db.execute("SELECT * FROM pharmacy_cooperation_direct_contacts ORDER BY contact_id DESC LIMIT ? OFFSET ?",
                          (limit, offset))
    return [dict(row) for row in rows]


def _clean_incident(db, values):
    bad = unknown_fields(values, INCIDENT_FIELDS)
    patient_id = values.get("patient_id")
    if patient_id in ("", None):
        patient_id = None
    if patient_id is not None and not _patient_exists(db, patient_id):
        bad.append("patient_id")
    row = {"patient_id": patient_id,
           "occurred_at": text_field(values, bad, "occurred_at", 40),
           "summary": text_field(values, bad, "summary", 1000, required=True),
           "response": text_field(values, bad, "response", 1000),
           "cause": text_field(values, bad, "cause", 500),
           "prevention": text_field(values, bad, "prevention", 500)}
    row["incident_kind"] = values.get("incident_kind", "near_miss")
    if row["incident_kind"] not in INCIDENT_KINDS:
        bad.append("incident_kind")
    row["scene"] = values.get("scene", "other")
    if row["scene"] not in INCIDENT_SCENES:
        bad.append("scene")
    row["patient_impact"] = values.get("patient_impact", "unknown")
    if row["patient_impact"] not in INCIDENT_IMPACTS:
        bad.append("patient_impact")
    row["explanation_state"] = values.get("explanation_state", "unnecessary")
    if row["explanation_state"] not in EXPLANATION_STATES:
        bad.append("explanation_state")
    row["report_state"] = values.get("report_state", "draft")
    if row["report_state"] not in REPORT_STATES:
        bad.append("report_state")
    if bad:
        raise InvalidFields(bad)
    return row


def incident(db, incident_id):
    row = db.execute("SELECT * FROM pharmacy_cooperation_incidents WHERE incident_id=?", (incident_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def save_incident(db, values, *, actor, expected_version=None, incident_id=None):
    with transaction(db):
        if not isinstance(values, dict):
            raise InvalidFields(["values"])
        require_actor(db, actor)
        before = incident(db, incident_id) if incident_id is not None else None
        merged = values if before is None else {field: before[field] for field in INCIDENT_FIELDS} | values
        row = _clean_incident(db, merged)
        now = time.time()
        if before is None:
            new_id = db.execute(f"INSERT INTO pharmacy_cooperation_incidents({','.join(row)},created_at,updated_at) VALUES"
                                f"({','.join('?' * len(row))},?,?)", (*row.values(), now, now)).lastrowid
            after = incident(db, new_id)
            audit(db, actor, "pharmacy.cooperation.incident.create", new_id, None, after)
            return after
        if type(expected_version) is not int:
            raise InvalidFields(["expected_version"])
        if before["version"] != expected_version:
            raise Conflict("version_conflict")
        db.execute(f"UPDATE pharmacy_cooperation_incidents SET {','.join(f'{field}=?' for field in row)},"
                   "version=version+1,updated_at=? WHERE incident_id=? AND version=?",
                   (*row.values(), now, incident_id, expected_version))
        after = incident(db, incident_id)
        audit(db, actor, "pharmacy.cooperation.incident.update", incident_id, before, after)
        return after


def list_incidents(db, *, patient_id=None, limit=50, offset=0):
    if patient_id is not None:
        get(db, "patient", patient_id)
        rows = db.execute("SELECT * FROM pharmacy_cooperation_incidents WHERE patient_id=? "
                          "ORDER BY incident_id DESC LIMIT ? OFFSET ?", (patient_id, limit, offset))
    else:
        rows = db.execute("SELECT * FROM pharmacy_cooperation_incidents ORDER BY incident_id DESC LIMIT ? OFFSET ?",
                          (limit, offset))
    return [dict(row) for row in rows]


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
    rows = []
    profiles = {row["patient_id"]: dict(row) for row in db.execute(
        "SELECT * FROM pharmacy_cooperation_patient_profiles")}
    for row in db.execute(
            "SELECT e.*,p.name AS patient_name,p.kana AS patient_kana,p.status AS patient_status "
            "FROM pharmacy_cooperation_enrollments e JOIN patients p ON p.patient_id=e.patient_id" + where +
            " ORDER BY e.status='ended',p.kana,p.name,e.patient_id", values):
        item = dict(row)
        shared = profiles.get(item["patient_id"])
        item["management_no"] = (shared or {}).get("management_no", "")
        item["profile_missing"] = missing_profile_items(shared)
        rows.append(item)
    return rows


def settlement_rows(db, month):
    if not _MONTH.match(month or ""):
        raise ValueError("bad_request")
    rows = list_cases(db, month=month, limit=None)
    return {"month": month,
            "items": rows,
            "case_count": len(rows),
            "base_total": sum(row["base_amount"] or 0 for row in rows),
            "transport_total": sum(row["transport_amount"] for row in rows),
            "settlement_total": sum(row["settlement_amount"] or 0 for row in rows),
            "nonbillable_count": sum(row["service_category"] == "nonbillable" for row in rows),
            "unconfirmed": sum(row["settlement_status"] == "unconfirmed" for row in rows)}


def _month_bounds(end_month, months):
    if not _MONTH.match(end_month or "") or type(months) is not int or not 1 <= months <= 12:
        raise ValueError("bad_request")
    year, month = map(int, end_month.split("-"))
    end = datetime(year, month, 1, tzinfo=JST)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=JST)
    else:
        end = datetime(year, month + 1, 1, tzinfo=JST)
    start_year, start_month = year, month
    for _ in range(months - 1):
        start_month -= 1
        if start_month == 0:
            start_year -= 1
            start_month = 12
    start = datetime(start_year, start_month, 1, tzinfo=JST)
    return start.timestamp(), end.timestamp(), start.strftime("%Y-%m"), end_month


def _text_in_period(value, start_text, end_month):
    if not isinstance(value, str) or len(value) < 7:
        return False
    month = value[:7]
    return start_text <= month <= end_month


def performance_report(db, end_month, *, months=3):
    """A management-number-only operating summary for the periodic report; manual-only fields stay outside it."""
    start_ts, end_ts, start_month, end_month = _month_bounds(end_month, months)
    enrollments = [dict(row) for row in db.execute("SELECT * FROM pharmacy_cooperation_enrollments")]
    profiles = {row["patient_id"]: dict(row) for row in db.execute("SELECT * FROM pharmacy_cooperation_patient_profiles")}
    all_cases = [dict(row) for row in db.execute("SELECT * FROM pharmacy_cooperation_cases")]
    cases = []
    for row in all_cases:
        service_month = row["settlement_month"] or (row["reported_at"] or row["requested_at"] or "")[:7]
        if _text_in_period(service_month, start_month, end_month):
            cases.append(row)
    contacts = [dict(row) for row in db.execute("SELECT * FROM pharmacy_cooperation_direct_contacts WHERE created_at>=? AND created_at<?",
                                                (start_ts, end_ts))]
    incidents = [dict(row) for row in db.execute("SELECT * FROM pharmacy_cooperation_incidents WHERE created_at>=? AND created_at<?",
                                                 (start_ts, end_ts))]
    new_count = sum(start_ts <= row["created_at"] < end_ts for row in enrollments)
    end_count = sum(row["status"] == "ended" and _text_in_period(row["ended_on"], start_month, end_month) for row in enrollments)
    end_exclusive_day = datetime.fromtimestamp(end_ts, JST).date().isoformat()
    active = []
    for row in enrollments:
        if row["created_at"] >= end_ts:
            continue
        if row["status"] != "ended":
            active.append(row)
        elif row["ended_on"] and row["ended_on"] >= end_exclusive_day:
            active.append(row)
        elif not row["ended_on"] and row["updated_at"] >= end_ts:
            active.append(row)
    insurance_counts = {"medical": 0, "care": 0, "unknown": 0}
    for row in active:
        insurance_counts[(profiles.get(row["patient_id"]) or {}).get("insurance_type", "unknown")] += 1
    category_counts = {key: {"count": 0, "amount": 0} for _key, _label, keys in CATEGORY_REPORT_ORDER for key in keys}
    time_counts = {"unknown": 0, "none": 0, "night": 0, "holiday": 0, "midnight": 0}
    for row in cases:
        if row["service_category"] in category_counts:
            category_counts[row["service_category"]]["count"] += 1
            category_counts[row["service_category"]]["amount"] += settlement_amount(row) or 0
        time_counts[row["time_band"]] += 1
    reported = [row for row in cases if row["status"] in ("reported", "settled")]
    same_day = sum(bool(row["requested_at"][:10] and row["requested_at"][:10] == row["reported_at"][:10]) for row in reported)
    incident_counts = {kind: 0 for kind in INCIDENT_KINDS}
    for row in incidents:
        incident_counts[row["incident_kind"]] += 1
    return {
        "start_month": start_month, "end_month": end_month, "months": months,
        "active_patients": len(active), "medical_patients": insurance_counts["medical"],
        "care_patients": insurance_counts["care"], "unknown_insurance_patients": insurance_counts["unknown"],
        "new_registrations": new_count, "ended_registrations": end_count,
        "request_count": len(cases), "accepted_count": sum(row["status"] in ("accepted", "reported", "settled") for row in cases),
        "declined_count": sum(row["status"] == "declined" for row in cases),
        "direct_contact_count": len(contacts), "time_band_counts": time_counts,
        "category_counts": category_counts,
        "nonbillable_count": category_counts["nonbillable"]["count"],
        "transport_total": sum(row["transport_amount"] for row in cases),
        "settlement_total": sum(settlement_amount(row) or 0 for row in cases),
        "same_day_reports": same_day, "reported_count": len(reported),
        "same_day_report_rate": round(same_day * 100 / len(reported)) if reported else None,
        "incident_counts": incident_counts,
    }


def performance_text(report):
    """A copy-ready partial draft of the periodic report; narrative and staff-burden fields remain manual."""
    def count(categories):
        return sum(report["category_counts"][key]["count"] for key in categories)
    def amount(categories):
        return sum(report["category_counts"][key]["amount"] for key in categories)
    medical = ("regular_medical_1", "regular_medical_2", "regular_medical_3")
    care = ("regular_care_1", "regular_care_2", "regular_care_3")
    addition = sum(report["time_band_counts"][key] for key in ("night", "holiday", "midnight"))
    rate = "未集計" if report["same_day_report_rate"] is None else f"{report['same_day_report_rate']}%"
    return f"""対象期間: {report['start_month']} 〜 {report['end_month']}

### 1. 規模
登録患者数（医療保険）: {report['medical_patients']}
登録患者数（介護保険）: {report['care_patients']}
保険区分未登録: {report['unknown_insurance_patients']}
期間中の新規登録／登録解除: {report['new_registrations']}／{report['ended_registrations']}

### 2. 稼働
代行依頼件数: {report['request_count']}
応需件数: {report['accepted_count']}
応需できなかった件数: {report['declined_count']}
直接連絡（協力薬局へ）: {report['direct_contact_count']}

### 3. 区分別件数と精算
定期訪問の代行（医療）: {count(medical)}件・{amount(medical)}円
定期訪問の代行（介護）: {count(care)}件・{amount(care)}円
緊急訪問1: {count(('emergency_1',))}件・{amount(('emergency_1',))}円
緊急訪問2: {count(('emergency_2',))}件・{amount(('emergency_2',))}円
うち夜間・休日・深夜訪問加算あり: {addition}件
算定できない対応: {report['nonbillable_count']}件
交通費: {report['transport_total']}円
合計: {report['settlement_total']}円

### 4. 品質・安全
MCS共有の当日完了率: {rate}
事故: {report['incident_counts']['accident']}件
ヒヤリハット: {report['incident_counts']['near_miss']}件
苦情: {report['incident_counts']['complaint']}件
個人情報の誤送信等: {report['incident_counts']['privacy']}件

※スタッフの負担、関係職種の声、見直しの目安、事務局の所見は手入力してください。"""


def incident_report_text(db, incident_id):
    row = incident(db, incident_id)
    management_no = ""
    patient_row = None
    if row["patient_id"]:
        management_no = (profile_of(db, row["patient_id"]) or {}).get("management_no", "")
        patient_row = get(db, "patient", row["patient_id"])
    replacement = management_no or "対象患者"
    def deidentified(text):
        value = text or "＿＿"
        if patient_row is not None:
            for secret in (patient_row["name"], patient_row["address"], patient_row["birth_date"]):
                if secret:
                    value = value.replace(secret, replacement)
        return value
    kinds = {"accident": "事故", "near_miss": "ヒヤリハット", "complaint": "苦情", "privacy": "個人情報の誤送信・漏洩"}
    scenes = {"request": "依頼・受付", "visit": "訪問・指導", "dispensing": "調剤・交付", "mcs": "MCS共有", "billing": "報告・請求", "other": "その他"}
    impacts = {"none": "なし", "minor": "軽微", "treatment_required": "治療を要した", "unknown": "不明"}
    explanations = {"done": "済", "pending": "未", "unnecessary": "不要"}
    return f"""報告日: ＿＿年＿月＿日
報告薬局: ＿＿＿＿　報告者: ＿＿＿＿　連絡先: ＿＿＿＿

種別: {kinds[row['incident_kind']]}
発生日時: {row['occurred_at'] or '＿＿'}
患者（管理番号）: {management_no or '＿＿'}
関係した薬局: 基幹薬局: ＿＿＿＿／協力薬局: 八幡薬剤師会薬局
発生した場面: {scenes[row['scene']]}
内容（事実のみ）: {deidentified(row['summary'])}
患者への影響: {impacts[row['patient_impact']]}
行った対応: {deidentified(row['response'])}
主治医・家族への説明: {explanations[row['explanation_state']]}
原因と考えられること: {deidentified(row['cause'])}
再発防止策: {deidentified(row['prevention'])}

※重大な事案は、この文書を待たず電話で事務局へ連絡してください。"""

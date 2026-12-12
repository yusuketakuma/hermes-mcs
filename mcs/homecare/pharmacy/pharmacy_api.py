"""The pharmacy module's routes under api/hc/pharmacy/, reached through the core's dispatcher."""
from __future__ import annotations

from homecare_records import get as records_get, page, record_id as _id
import pharmacy_prescriptions as prescriptions
import pharmacy_cooperation as cooperation
import pharmacy_cooperation_templates as templates


def _optional_id(value):
    return None if value in (None, "") else _id(value)


def _months(value):
    if value in (None, ""):
        return 3
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if type(value) is not int or not 1 <= value <= 12:
        raise ValueError("bad_request")
    return value


def read(db, route, params):
    if route == "prescriptions":
        patient_id = _id(params.get("patient"))
        return page(lambda limit, offset: prescriptions.for_patient(db, patient_id, limit=limit, offset=offset),
                    params, size=20)
    if route == "cooperation/enrollment":
        return {"record": cooperation.enrollment_of(db, _id(params.get("patient")))}
    if route == "cooperation/enrollments":
        return {"items": cooperation.list_enrollments(db, status=params.get("status") or None)}
    if route == "cooperation/profile":
        patient_id = _id(params.get("patient"))
        record = cooperation.profile_of(db, patient_id)
        return {"record": record, "missing": cooperation.missing_profile_items(record),
                "patient_proposals": cooperation.patient_blank_proposals(db, patient_id),
                "patient_version": records_get(db, "patient", patient_id)["version"]}
    if route == "cooperation/cases":
        patient, status, month = params.get("patient"), params.get("status"), params.get("month")
        return page(lambda limit, offset: cooperation.list_cases(
            db, patient_id=None if patient in (None, "") else _id(patient),
            status=status or None, month=month or None, limit=limit, offset=offset), params, size=50)
    if route == "cooperation/case":
        case_id = _id(params.get("id"))
        return {"record": cooperation.case(db, case_id), "events": cooperation.events_for_case(db, case_id)}
    if route == "cooperation/events":
        return page(lambda limit, offset: cooperation.events_for_patient(db, _id(params.get("patient")),
                                                                          limit=limit, offset=offset), params, size=20)
    if route == "cooperation/events/unlinked":
        return page(lambda limit, offset: cooperation.list_unlinked_events(db, limit=limit, offset=offset),
                    params, size=50)
    if route == "cooperation/contacts":
        patient = params.get("patient")
        return page(lambda limit, offset: cooperation.list_contacts(
            db, patient_id=None if patient in (None, "") else _id(patient), limit=limit, offset=offset), params, size=50)
    if route == "cooperation/incidents":
        patient = params.get("patient")
        return page(lambda limit, offset: cooperation.list_incidents(
            db, patient_id=None if patient in (None, "") else _id(patient), limit=limit, offset=offset), params, size=50)
    if route == "cooperation/amount-suggestion":
        amount = cooperation.suggested_base_amount(params.get("category") or "unknown", params.get("time_band") or "unknown")
        return {"amount": amount}
    if route == "cooperation/settlement":
        return cooperation.settlement_rows(db, params.get("month") or "")
    if route == "cooperation/performance":
        month = params.get("month") or ""
        report = cooperation.performance_report(db, month, months=_months(params.get("months")))
        return {"record": report, "text": cooperation.performance_text(report)}
    if route == "cooperation/template":
        kind = params.get("kind") or ""
        if kind not in templates.KINDS:
            raise ValueError("bad_request")
        patientless = {"settlement", "performance_report", "incident_report"}
        return {"kind": kind, "label": templates.KINDS[kind],
                "text": templates.render(db, kind,
                                         patient_id=None if kind in patientless else _id(params.get("patient")),
                                         case_id=_optional_id(params.get("case")),
                                         contact_id=_optional_id(params.get("contact")),
                                         incident_id=_optional_id(params.get("incident")),
                                         month=params.get("month") or None,
                                         months=_months(params.get("months")))}
    raise ValueError("bad_request")


def write(db, op, body, *, actor):
    if op == "prescription.create":
        return {"record": prescriptions.create(db, body.get("values"), actor=actor)}
    if op == "prescription.update":
        return {"record": prescriptions.update(db, _id(body.get("id")), body.get("values"),
                                               expected_version=body.get("expected_version"), actor=actor)}
    if op == "cooperation/enrollment.save":
        return {"record": cooperation.save_enrollment(db, body.get("values"), actor=actor,
                                                      expected_version=body.get("expected_version"))}
    if op == "cooperation/profile.save":
        return {"record": cooperation.save_profile(db, body.get("values"), actor=actor,
                                                   expected_version=body.get("expected_version"))}
    if op == "cooperation/profile.apply-patient":
        return {"record": cooperation.apply_profile_to_patient(
            db, _id(body.get("patient")), expected_version=body.get("expected_version"),
            expected_profile_version=body.get("expected_profile_version"), actor=actor)}
    if op == "cooperation/case.create":
        return {"record": cooperation.create_case(db, body.get("values"), actor=actor)}
    if op == "cooperation/case.update":
        return {"record": cooperation.update_case(db, _id(body.get("id")), body.get("values"),
                                                  expected_version=body.get("expected_version"), actor=actor)}
    if op == "cooperation/contact.create":
        return {"record": cooperation.save_contact(db, body.get("values"), actor=actor)}
    if op == "cooperation/contact.update":
        return {"record": cooperation.save_contact(db, body.get("values"), actor=actor,
                                                   expected_version=body.get("expected_version"), contact_id=_id(body.get("id")))}
    if op == "cooperation/incident.create":
        return {"record": cooperation.save_incident(db, body.get("values"), actor=actor)}
    if op == "cooperation/incident.update":
        return {"record": cooperation.save_incident(db, body.get("values"), actor=actor,
                                                    expected_version=body.get("expected_version"), incident_id=_id(body.get("id")))}
    raise ValueError("bad_request")


def sheet(db, patient_id):
    """The pharmacy part of the visit sheet: latest prescriptions and cooperative-pharmacy state."""
    enrollment = cooperation.enrollment_of(db, patient_id)
    cases = []
    for status in cooperation.OPEN_CASE_STATUSES:
        cases.extend(cooperation.list_cases(db, patient_id=patient_id, status=status, limit=5))
    return {"label": "最近の処方", "prescriptions": prescriptions.for_patient(db, patient_id, limit=3),
            "cooperation_enrollment": enrollment,
            "cooperation_profile": cooperation.profile_of(db, patient_id),
            "cooperation_cases": sorted(cases, key=lambda row: row["case_id"], reverse=True)[:5],
            "cooperation_events": cooperation.events_for_patient(db, patient_id, limit=5)}

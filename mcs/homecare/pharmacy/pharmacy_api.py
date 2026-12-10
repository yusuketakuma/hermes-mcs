"""The pharmacy module's routes under api/hc/pharmacy/, reached through the core's dispatcher."""
from __future__ import annotations

from homecare_records import page, record_id as _id
import pharmacy_prescriptions as prescriptions
import pharmacy_cooperation as cooperation
import pharmacy_cooperation_templates as templates


def read(db, route, params):
    if route == "prescriptions":
        patient_id = _id(params.get("patient"))
        return page(lambda limit, offset: prescriptions.for_patient(db, patient_id, limit=limit, offset=offset),
                    params, size=20)
    if route == "cooperation/enrollment":
        return {"record": cooperation.enrollment_of(db, _id(params.get("patient")))}
    if route == "cooperation/enrollments":
        return {"items": cooperation.list_enrollments(db, status=params.get("status") or None)}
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
    if route == "cooperation/settlement":
        return cooperation.settlement_rows(db, params.get("month") or "")
    if route == "cooperation/template":
        kind = params.get("kind") or ""
        case = params.get("case")
        if kind not in templates.KINDS:
            raise ValueError("bad_request")
        return {"kind": kind, "label": templates.KINDS[kind],
                "text": templates.render(db, kind, patient_id=_id(params.get("patient")) if kind != "settlement" else None,
                                         case_id=None if case in (None, "") else _id(case),
                                         month=params.get("month") or None)}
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
    if op == "cooperation/case.create":
        return {"record": cooperation.create_case(db, body.get("values"), actor=actor)}
    if op == "cooperation/case.update":
        return {"record": cooperation.update_case(db, _id(body.get("id")), body.get("values"),
                                                  expected_version=body.get("expected_version"), actor=actor)}
    raise ValueError("bad_request")


def sheet(db, patient_id):
    """The pharmacy part of the visit sheet: latest prescriptions and cooperative-pharmacy state."""
    enrollment = cooperation.enrollment_of(db, patient_id)
    cases = []
    for status in cooperation.OPEN_CASE_STATUSES:
        cases.extend(cooperation.list_cases(db, patient_id=patient_id, status=status, limit=5))
    return {"label": "最近の処方", "prescriptions": prescriptions.for_patient(db, patient_id, limit=3),
            "cooperation_enrollment": enrollment,
            "cooperation_cases": sorted(cases, key=lambda row: row["case_id"], reverse=True)[:5],
            "cooperation_events": cooperation.events_for_patient(db, patient_id, limit=5)}


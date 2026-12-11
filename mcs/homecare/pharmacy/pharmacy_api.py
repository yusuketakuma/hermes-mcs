"""The pharmacy module's routes under api/hc/pharmacy/, reached through the core's dispatcher."""
from __future__ import annotations

from homecare_records import page, record_id as _id
import pharmacy_prescriptions as prescriptions
import pharmacy_sources as sources


def read(db, route, params):
    if route == "sources":
        patient = params.get("patient")
        return {"items": sources.for_office(db),
                "patient_items": sources.for_patient(db, _id(patient)) if patient not in (None, "") else [],
                "candidates": sources.candidates(db)}
    if route == "prescriptions":
        patient_id = _id(params.get("patient"))
        return page(lambda limit, offset: prescriptions.for_patient(db, patient_id, limit=limit, offset=offset),
                    params, size=20)
    raise ValueError("bad_request")


def write(db, op, body, *, actor):
    if op == "prescription.create":
        return {"record": prescriptions.create(db, body.get("values"), actor=actor)}
    if op == "prescription.update":
        return {"record": prescriptions.update(db, _id(body.get("id")), body.get("values"),
                                               expected_version=body.get("expected_version"), actor=actor)}
    if op == "prescription.void":
        target = body.get("superseded_by")
        return {"record": prescriptions.void(db, _id(body.get("id")), body.get("kind"), body.get("note", ""),
                                             superseded_by=None if target in (None, "") else _id(target),
                                             expected_version=body.get("expected_version"), actor=actor)}
    if op == "source.merge":
        return {"record": sources.merge(db, _id(body.get("from")), _id(body.get("into")), body.get("note", ""),
                                        expected_version=body.get("expected_version"), actor=actor)}
    if op == "source.unmerge":
        return {"record": sources.unmerge(db, _id(body.get("id")), body.get("note", ""),
                                          expected_version=body.get("expected_version"), actor=actor)}
    if op == "source.backfill":
        return {"record": sources.backfill(db, actor=actor)}
    if op == "prescription.restore":
        return {"record": prescriptions.restore(db, _id(body.get("id")), body.get("note", ""),
                                                expected_version=body.get("expected_version"), actor=actor)}
    raise ValueError("bad_request")


def sheet(db, patient_id):
    """The pharmacy part of the visit sheet: the latest prescriptions."""
    return {"label": "最近の処方", "prescriptions": prescriptions.effective_for_patient(db, patient_id, limit=3)}


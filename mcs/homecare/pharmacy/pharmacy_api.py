"""The pharmacy module's routes under api/hc/pharmacy/, reached through the core's dispatcher."""
from __future__ import annotations

from homecare_records import page, record_id as _id
from homecare_store import transaction
import pharmacy_prescriptions as prescriptions
import pharmacy_sources as sources
import pharmacy_usage as usage_rules
import pharmacy_copy as copying
import pharmacy_counting as counting
import pharmacy_coverages as coverages
import pharmacy_count_exceptions as count_exceptions


def _maybe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def schedule_checks(db, registry, start, end):
    """The module's schedule-check findings for one period, merged into the core's schedule-checks read."""
    import pharmacy_checks
    return pharmacy_checks.run(db, registry, start, end)


def read(db, route, params, *, registry=None):
    if route == "requirements":
        import pharmacy_requirements as requirements
        office = None
        if params.get("office_lat") and params.get("office_lon"):
            office = (float(params["office_lat"]), float(params["office_lon"]))
        return {"requirements": requirements.check(db, registry, _id(params.get("patient")),
                                                   params.get("month") or "", office=office)}
    if route == "building-candidates":
        import pharmacy_requirements as requirements
        return {"candidates": requirements.building_candidates(db, _id(params.get("patient")))}
    if route == "filing":
        import pharmacy_requirements as requirements
        return {"filing": requirements.filing_state(db, registry)}
    if route == "visit-counts":
        import pharmacy_module  # deferred: the module declaration imports this api
        return {"counts": counting.month_counts(db, pharmacy_module.MODULE, _id(params.get("patient")),
                                                params.get("month") or "")}
    if route == "coverages":
        return {"items": coverages.for_patient(db, _id(params.get("patient"))),
                "kinds": coverages.KINDS, "methods": coverages.METHODS, "care_levels": list(coverages.CARE_LEVELS)}
    if route == "coverage-on":
        return {"coverage": coverages.on_day(db, _id(params.get("patient")), params.get("date"))}
    if route == "visit-candidates":
        import pharmacy_visit_candidates
        rx = params.get("prescription_id")
        if not rx:
            raise ValueError("bad_request")
        return {"candidates": pharmacy_visit_candidates.candidates(db, registry, int(rx))}
    if route == "holiday-prep":
        import pharmacy_holiday_prep
        start, end = params.get("start") or "", params.get("end") or ""
        if len(start) != 10 or len(end) != 10:
            raise ValueError("bad_request")
        return {"prep": pharmacy_holiday_prep.due_during(db, start, end)}
    if route == "previsit-sheet":
        import pharmacy_previsit as previsit
        return {"sheet": previsit.sheet(db, _id(params.get("patient")))}
    if route == "expected-next":
        import pharmacy_expected
        patient_id = params.get("patient_id")
        if not patient_id:
            raise ValueError("bad_request")
        return {"expected": pharmacy_expected.expected_with_width(db, int(patient_id))}
    if route == "visit-records":
        import pharmacy_records_reports as records_reports
        patient_id = params.get("patient_id")
        if not patient_id:
            raise ValueError("bad_request")
        return {"records": records_reports.of_patient(db, int(patient_id))}
    if route == "visit-record-revisions":
        import pharmacy_records_reports as records_reports
        return {"revisions": records_reports.revisions(db, int(params.get("id") or 0))}
    if route == "reports":
        import pharmacy_records_reports as records_reports
        patient_id = params.get("patient_id")
        if not patient_id:
            raise ValueError("bad_request")
        return {"reports": records_reports.reports_of_patient(db, int(patient_id))}
    if route == "report-document":
        import pharmacy_records_reports as records_reports
        return {"document": records_reports.render_report_html(db, int(params.get("id") or 0))}
    if route == "care-plan-document":
        import pharmacy_plan_document as plan_document
        patient_id = params.get("patient_id")
        if not patient_id:
            raise ValueError("bad_request")
        return {"document": plan_document.render_html(db, None, int(patient_id),
                                                      use_draft=params.get("draft") == "1")}
    if route == "care-plan-materials":
        import pharmacy_plan_document as plan_document
        return {"materials": plan_document.draft_materials(db, registry, _id(params.get("patient")))}
    if route == "care-plans":
        import pharmacy_care_plans as care_plans
        patient_id = params.get("patient_id")
        if not patient_id:
            raise ValueError("bad_request")
        pid = int(patient_id)
        return {"plans": care_plans.of_patient(db, pid), "current": care_plans.current(db, pid),
                "review": care_plans.review_status(db, pid)}
    if route == "care-plan-revisions":
        import pharmacy_care_plans as care_plans
        return {"revisions": care_plans.revisions(db, int(params.get("id") or 0))}
    if route == "care-plan-review":
        # 見直しの横並びの読取り（#795）: 前の版・処方の違い・前の版の後に入った訪問の記録。書込みはしない。
        import pharmacy_copy as copying
        import pharmacy_prescriptions as prescriptions
        import pharmacy_records_reports as records_reports
        plan_id = int(params.get("id") or 0)
        base = None
        for candidate in db.execute("SELECT * FROM pharmacy_care_plans WHERE plan_id=?", (plan_id,)).fetchall():
            base = dict(candidate)
        if base is None:
            raise ValueError("not_found")
        patient_id = base["patient_id"]
        meds = prescriptions.effective_for_patient(db, patient_id, limit=2)
        diff = copying.diff_text(db, meds[0]) if meds else "処方は未登録です。"
        since = base["updated_at"]
        highlights = []
        for row in records_reports.of_patient(db, patient_id):
            if row["created_at"] <= since:
                continue
            bits = [f"{label}: {row[field]}" for field, label in
                    (("adherence", "服薬"), ("condition_change", "体調"), ("leftover", "残薬"), ("guidance", "指導"))
                    if row[field]]
            highlights.append({"record_id": row["record_id"], "visit_id": row["visit_id"],
                               "status": row["status"], "summary": "。".join(bits) or "記入なし"})
        return {"base": base, "prescription_diff": diff, "record_highlights": highlights}
    if route == "staff-week-counts":
        import pharmacy_module
        week = params.get("week") or ""
        if len(week) != 10:
            raise ValueError("bad_request")
        return {"counts": counting.staff_week_counts(db, pharmacy_module.MODULE, week)}
    if route == "count-exceptions":
        return {"items": count_exceptions.for_patient(db, _id(params.get("patient")))}
    if route == "period-end":
        # The one calculation: start + days - 1. The screen shows it as the initial value; only people save dates.
        return {"ended_on": prescriptions.period_end(params.get("started_on") or None, _maybe_int(params.get("days")))}
    if route == "missing-starts":
        rows = db.execute("SELECT DISTINCT p.patient_id, p.prescription_id, p.issued_on FROM pharmacy_prescriptions p "
                          "JOIN pharmacy_prescription_lines l ON l.prescription_id=p.prescription_id "
                          f"WHERE l.started_on IS NULL AND {prescriptions.EFFECTIVE} ORDER BY p.issued_on DESC LIMIT 200")
        return {"items": [dict(row) for row in rows]}
    if route == "usage-review":
        # Lines without a kind, read by the rules for a person to check; nothing is saved here.
        rows = []
        for line in db.execute("SELECT l.prescription_id, l.position, l.dose, l.usage, p.patient_id FROM pharmacy_prescription_lines l "
                               "JOIN pharmacy_prescriptions p ON p.prescription_id=l.prescription_id "
                               f"WHERE l.line_kind='' AND {prescriptions.EFFECTIVE} ORDER BY l.prescription_id DESC LIMIT 200"):
            read = usage_rules.read(line["dose"], line["usage"])
            rows.append({"prescription_id": line["prescription_id"], "position": line["position"], "patient_id": line["patient_id"],
                         "usage": line["usage"], "read": read, "readable": bool(read["line_kind"] or read["per_day"] or read["timings"])})
        return {"items": rows}
    if route == "usage":
        # The one place the parsing rules run; the screen shows what they read and the person decides what to save.
        return {"read": usage_rules.read(params.get("dose", ""), params.get("usage", ""))}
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


def write(db, op, body, *, actor, registry=None):
    if op == "external-visit.accompany":
        # 往診同行の予定を1操作で作る。対象は患者の行だけ（施設の行は患者が特定できない）。
        row = db.execute("SELECT * FROM external_visits WHERE external_id=?", (_id(body.get("id")),)).fetchone()
        if row is None or not row["active"]:
            raise ValueError("not_found")
        if row["patient_id"] is None or row["kind"] != "house_call":
            raise ValueError("invalid_fields")
        day = body.get("date")
        import homecare_external_visits as external
        dates = external.occurrences(dict(row), today=day)
        if day not in dates and day != row["start_date"]:
            raise ValueError("invalid_fields")
        import homecare_visits as visits
        with transaction(db):
            created = visits.create_tx(db, registry, {"patient_id": row["patient_id"], "visit_date": day,
                                                      "kind": "pharmacy.physician_joint",
                                                      "staff_id": body.get("staff_id"),
                                                      "start_time": row["start_time"] or ""}, actor=actor)
        return {"record": created}
    if op == "building.confirm":
        import pharmacy_requirements as requirements
        with transaction(db):
            requirements.confirm_building_tx(db, _id(body.get("patient_a")), _id(body.get("patient_b")),
                                             body.get("same_building"), body.get("note"), actor=actor,
                                             expected_version=body.get("expected_version"))
        return {"done": True}
    if op == "visit-record.create":
        import pharmacy_records_reports as records_reports
        with transaction(db):
            return {"record": records_reports.create_tx(db, body.get("values"), actor=actor)}
    if op == "visit-record.update":
        import pharmacy_records_reports as records_reports
        with transaction(db):
            return {"record": records_reports.update_tx(db, _id(body.get("id")), body.get("values"),
                                                        expected_version=body.get("expected_version"), actor=actor)}
    if op == "visit-record.confirm":
        import pharmacy_records_reports as records_reports
        with transaction(db):
            return {"record": records_reports.confirm_tx(db, registry, _id(body.get("id")),
                                                         expected_version=body.get("expected_version"), actor=actor)}
    if op == "visit-record.correct":
        import pharmacy_records_reports as records_reports
        with transaction(db):
            return {"record": records_reports.correct_tx(db, _id(body.get("id")), body.get("values"),
                                                         reason=body.get("reason") or "",
                                                         expected_version=body.get("expected_version"), actor=actor)}
    if op == "report.draft":
        import pharmacy_records_reports as records_reports
        with transaction(db):
            return {"record": records_reports.draft_report_tx(db, registry, _id(body.get("record_id")),
                                                              body.get("recipient_kind") or "",
                                                              recipient=body.get("recipient") or "", actor=actor)}
    if op == "report.confirm":
        import pharmacy_records_reports as records_reports
        with transaction(db):
            return {"record": records_reports.confirm_report_tx(db, registry, _id(body.get("id")),
                                                                expected_version=body.get("expected_version"), actor=actor)}
    if op == "report.provided":
        import pharmacy_records_reports as records_reports
        with transaction(db):
            return {"record": records_reports.record_provided_tx(db, _id(body.get("id")), body.get("values"),
                                                                 expected_version=body.get("expected_version"), actor=actor)}
    if op == "care-plan-document.issue":
        import pharmacy_plan_document as plan_document
        return {"document": plan_document.issue(db, registry, _id(body.get("patient")), actor=actor,
                                                use_draft=bool(body.get("draft")))}
    if op == "care-plan.create":
        import pharmacy_care_plans as care_plans
        with transaction(db):
            return {"record": care_plans.create_tx(db, body.get("values"), actor=actor)}
    if op == "care-plan.update":
        import pharmacy_care_plans as care_plans
        with transaction(db):
            return {"record": care_plans.update_tx(db, _id(body.get("id")), body.get("values"),
                                                   expected_version=body.get("expected_version"), actor=actor)}
    if op == "care-plan.confirm":
        import pharmacy_care_plans as care_plans
        with transaction(db):
            return {"record": care_plans.confirm_tx(db, registry, _id(body.get("id")),
                                                    expected_version=body.get("expected_version"), actor=actor)}
    if op == "care-plan.revise":
        import pharmacy_care_plans as care_plans
        with transaction(db):
            return {"record": care_plans.revise_tx(db, _id(body.get("id")), body.get("values"),
                                                   expected_version=body.get("expected_version"), actor=actor)}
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
    if op == "coverage.create":
        return {"record": coverages.create(db, body.get("values"), actor=actor)}
    if op == "count-exception.create":
        with transaction(db):
            exception_id = count_exceptions.create_tx(db, _id(body.get("patient")), body.get("values"), actor=actor)
        return {"record": {"exception_id": exception_id}}
    if op == "count-exception.update":
        with transaction(db):
            count_exceptions.update_tx(db, _id(body.get("id")), body.get("values"),
                                       expected_version=body.get("expected_version"), actor=actor)
        return {"record": {"exception_id": _id(body.get("id"))}}
    if op == "count-exception.end":
        with transaction(db):
            count_exceptions.end_tx(db, _id(body.get("id")), body.get("ended_on"),
                                    expected_version=body.get("expected_version"), actor=actor)
        return {"record": {"exception_id": _id(body.get("id"))}}
    if op == "coverage.update":
        return {"record": coverages.update(db, _id(body.get("id")), body.get("values"),
                                           expected_version=body.get("expected_version"), actor=actor)}
    if op == "prescription.copy-text":
        position = body.get("position")
        return {"record": copying.copy_text(db, _id(body.get("id")), body.get("format"),
                                            position=None if position in (None, "") else _id(position), actor=actor)}
    if op == "prescription.confirm-periods":
        return {"record": prescriptions.confirm_periods(db, _id(body.get("id")),
                                                        expected_version=body.get("expected_version"),
                                                        actor=actor, registry=registry)}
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
    """The pharmacy part of the visit sheet: the latest prescriptions and today's insurance (None stays unregistered)."""
    import homecare_visits
    today = homecare_visits.site_today()
    return {"label": "最近の処方", "prescriptions": prescriptions.effective_for_patient(db, patient_id, limit=3),
            "coverage": coverages.on_day(db, patient_id, today), "coverage_on": today,
            "count_exception": patient_id in count_exceptions.on_day_of(db, [patient_id], today)}


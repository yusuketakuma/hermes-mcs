"""The core's JSON routes under api/hc/: reads, and writes that need an actor and a version.

Module routes will live under api/hc/<module>/ and reach core records only through the core's functions.
"""
from __future__ import annotations

import json

import homecare_links as links
import homecare_records as records
import homecare_store
import homecare_visit_batches
import homecare_route as route
import homecare_team as team
import homecare_followups
import homecare_absences
import homecare_facilities
import homecare_rounds
import homecare_schedule
import homecare_outputs
import homecare_scope
import homecare_mcs_context
import homecare_identities
import homecare_keypersons
import homecare_conditions
import homecare_notices
import homecare_files
import homecare_settings
import homecare_history
import homecare_visits as visits
from homecare_records import record_id as _id
from homecare_store import read_snapshot, transaction

# Fixed, non-clinical codes the browser may see.
ERRORS = frozenset({"version_conflict", "already_linked", "not_linked", "already_assigned", "actor_required",
                    "admin_required", "not_qualified", "role_not_allowed", "still_assigned", "team_changed", "visit_not_qualified", "invalid_fields", "not_found", "visit_cancelled",
                    "project_not_allowed", "route_unavailable", "route_failed",
                    "too_many_stops", "bad_request", "bad_scope", "already_resident", "already_absent", "round_not_planned", "round_has_done_visits",
                    "round_already_planned", "round_has_no_visits", "unit_in_use", "facility_in_use",
                    "output_unknown", "output_unencodable", "keyperson_required", "too_many_keypersons", "allergy_rows_exist", "prescription_voided", "not_voided", "pharmacist_required", "copy_not_allowed", "coverage_overlap", "source_merged",
                    "batch_stale", "batch_already_reverted", "batch_revert_not_allowed",
                    "batch_nothing_to_revert", "identity_already_linked", "event_crosses_midnight", "bad_format", "file_too_large", "pdf_document_only", "too_many_files", "file_missing", "disk_full", "unknown_setting", "module_disabled", "resident_required", "reason_required", "already_ended",
                    "already_reversed", "not_reversible", "period_too_long", "overlapping_period", "already_confirmed", "not_confirmed",
                    "already_decided", "no_open_absence"})

MAX_CHECK_DAYS = 93  # 予定チェックの期間の上限（日）: 3か月


def _no_items(_ids):
    """Without an MCS snapshot no follow-up item is known, so marks are neither written nor returned."""
    return ()


def _empty_list():
    return []


def read(db, route, params, *, registry, mcs_patients, identity_candidates=_empty_list, followup_items=_no_items):
    """GET api/hc/<route> from one ledger snapshot; ``mcs_patients`` lists the MCS rooms inside the launch scope
    and ``followup_items(ids)`` the follow-up item ids inside it."""
    if route == "file":
        # Serving writes the view record first; a file whose view cannot be recorded is never returned.
        viewer = params.get("actor")
        with transaction(db):
            row, content = homecare_files.serve_tx(db, _id(params.get("id")), actor=int(viewer) if viewer else None)
        return homecare_outputs.OutputPayload(content, homecare_files.MIMES[row["format"]],
                                     (("Content-Disposition", f"inline; filename=\"file.{row['format']}\""),))
    with read_snapshot(db):
        return _read(db, route, params, registry=registry, mcs_patients=mcs_patients,
                     identity_candidates=identity_candidates, followup_items=followup_items)


def _read(db, route, params, *, registry, mcs_patients, identity_candidates, followup_items):
    if route == "settings":
        return homecare_settings.read(db, registry, module=params.get("module") or None)
    if route == "recipient-schedule":
        import homecare_recipient_schedules
        recipient_type = params.get("recipient_type") or ""
        month = params.get("month") or ""
        if recipient_type not in ("patient", "facility", "organization") or not records.calendar_month(month):
            raise ValueError("bad_request")
        return {"schedule": homecare_recipient_schedules.rows(db, registry, recipient_type,
                                                              _id(params.get("recipient_id")), month)}
    if route == "meetings":
        import homecare_meetings as meetings
        return {"items": meetings.of_patient(db, _id(params.get("patient")))}
    if route == "meetings-on":
        import homecare_meetings as meetings
        return {"items": meetings.on_day(db, params.get("day") or "")}
    if route == "suggestions":
        import homecare_suggestions as suggestions
        patient = params.get("patient")
        return {"items": suggestions.pending(db, patient_id=_id(patient) if patient else None,
                                             kind=params.get("kind") or None),
                "statuses": suggestions.STATUSES, "reject_reasons": suggestions.REJECT_REASONS}
    if route == "visit-proposal":
        import homecare_proposals as proposals
        origin = None
        if params.get("origin_lat") and params.get("origin_lon"):
            origin = (float(params["origin_lat"]), float(params["origin_lon"]))
        ids = [int(p) for p in str(params.get("patients") or "").split(",") if p.strip()]
        return {"proposal": proposals.propose(db, registry, params.get("day") or "", ids,
                                              _id(params.get("staff")), params.get("kind") or "",
                                              depart_time=params.get("depart_time") or "09:00", origin=origin)}
    if route == "external-visits":
        import homecare_external_visits as external
        return {"items": external.of_patient(db, _id(params.get("patient"))),
                "kinds": external.KINDS, "rules": external.RULES, "sources": external.SOURCES}
    if route == "external-visit-occurrences":
        import homecare_external_visits as external
        row = db.execute("SELECT * FROM external_visits WHERE external_id=?", (_id(params.get("id")),)).fetchone()
        if row is None:
            raise ValueError("not_found")
        return {"dates": external.occurrences(dict(row))}
    if route == "patient-preferences":
        import homecare_preferences
        return {"preferences": homecare_preferences.of_patient(db, _id(params.get("patient")))}
    if route == "urgent-staffing":
        import homecare_urgent
        return homecare_urgent.staffing(db, registry, params.get("day") or visits.site_today(),
                                        minutes=int(params.get("minutes") or 60))
    if route == "organizations":
        import homecare_organizations
        return {"items": homecare_organizations.list_all(db)}
    if route == "organization":
        import homecare_organizations
        org_id = _id(params.get("id"))
        return {"contacts": homecare_organizations.contacts_of(db, org_id),
                "patients": homecare_organizations.patients_of(db, org_id)}
    if route == "patient-organizations":
        import homecare_organizations
        return {"items": homecare_organizations.of_patient(db, _id(params.get("patient")))}
    if route == "monthly-review":
        import homecare_monthly
        month = params.get("month") or ""
        if not records.calendar_month(month):
            raise ValueError("bad_request")
        return {"review": homecare_monthly.review(db, registry, month)}
    if route == "handover-changed":
        import homecare_handovers
        month = params.get("month") or ""
        if not records.calendar_month(month):
            raise ValueError("bad_request")
        return {"handovers": homecare_handovers.changed_after_handover(db, registry, month)}
    if route == "recipient-schedule-stale":
        import homecare_recipient_schedules
        month = params.get("month") or ""
        if not records.calendar_month(month):
            raise ValueError("bad_request")
        return {"stale": homecare_recipient_schedules.stale(db, registry, month)}
    if route == "free-slots":
        import homecare_schedule
        day = params.get("day") or ""
        try:
            minutes = int(params.get("minutes") or 30)
        except ValueError:
            raise ValueError("bad_request") from None
        if not records.calendar_date(day) or not 5 <= minutes <= 600:
            raise ValueError("bad_request")
        kind = params.get("kind") or None
        return {"slots": homecare_schedule.free_slots(db, registry, day, minutes, kind=kind)}
    if route == "visit-move-preview":
        # 移す前の警告の読取り（#694）: 書込みはしない。仮の行に既存の警告の規則をそのまま掛ける。
        import homecare_availability
        import homecare_preferences
        visit_id = params.get("id") or ""
        try:
            visit_id = int(visit_id)
        except (TypeError, ValueError):
            raise ValueError("bad_request") from None
        row = visits.visit(db, visit_id)
        day = params.get("visit_date") or row["visit_date"]
        if not records.calendar_date(day):
            raise ValueError("bad_request")
        staff = params.get("staff_id")
        try:
            staff = int(staff) if staff not in (None, "", "none") else row["staff_id"]
        except (TypeError, ValueError):
            raise ValueError("bad_request") from None
        start_time = params.get("start_time")
        if start_time in (None, ""):
            start_time = row["start_time"]
        elif not records.clock_time(start_time):
            raise ValueError("bad_request")
        hypothetical = dict(row, visit_date=day, staff_id=staff, start_time=start_time)
        return {"warnings": _event_warnings(db, registry, hypothetical)
                + homecare_availability.warnings_for_visit(db, hypothetical)
                + homecare_preferences.warnings_for_visit(db, hypothetical)}
    if route == "schedule-checks":
        import datetime
        import homecare_checks
        start = params.get("start") or ""
        end = params.get("end") or ""
        if not start and not end:
            # 既定は来月の1か月（日本時間の今日から数える）
            today = datetime.date.fromisoformat(visits.site_today())
            following = datetime.date(today.year + (today.month == 12), today.month % 12 + 1, 1)
            start, end = records.month_bounds(following.isoformat()[:7])
        if not records.calendar_date(start) or not records.calendar_date(end) or end < start:
            raise records.InvalidFields(["start", "end"])
        if (datetime.date.fromisoformat(end) - datetime.date.fromisoformat(start)).days >= MAX_CHECK_DAYS:
            raise ValueError("period_too_long")
        result = homecare_checks.run(db, registry, start, end)
        for module in registry.modules:
            api = getattr(module, "api", None)
            module_checks = getattr(api, "schedule_checks", None)
            if module_checks is not None:
                result["findings"] += module_checks(db, registry, start, end)
        return {"check": result}
    if route == "availability":
        import homecare_availability
        return {"items": homecare_availability.all_staff(db)}
    if route == "series":
        import homecare_series
        return {"items": homecare_series.of_patient(db, _id(params.get("patient"))), "rules": homecare_series.RULES}
    if route == "history/visit":
        return homecare_history.of_visit(db, _id(params.get("id")), offset=int(params.get("offset") or 0))
    if route == "history/patient":
        return homecare_history.of_patient(db, _id(params.get("patient")), offset=int(params.get("offset") or 0))
    if route == "history/day":
        return homecare_history.of_day(db, params.get("date") or "", offset=int(params.get("offset") or 0))
    if route == "history/batch":
        return homecare_history.of_batch(db, _id(params.get("id")))
    module, _, sub_route = route.partition("/")
    if sub_route:
        return registry.module(module).api.read(db, sub_route, params, registry=registry)
    if route == "visits":
        import homecare_memos
        if params.get("date"):
            items = visits.for_day(db, params["date"])
            residencies = homecare_facilities.residencies_on(db, [row["patient_id"] for row in items], params["date"])
            conditions = homecare_conditions.primary_of(db, [row["patient_id"] for row in items])
            allergies = homecare_conditions.allergies_of(db, [row["patient_id"] for row in items])
            memos = homecare_memos.for_visits(db, [row["visit_id"] for row in items])
            return {"items": [{**row, "current_residency": residencies.get(row["patient_id"]),
                               "primary_condition": conditions.get(row["patient_id"]),
                               "allergies": allergies.get(row["patient_id"]),
                               "memo": memos.get(row["visit_id"])} for row in items]}
        patient_id = _id(params.get("patient"))
        conditions = homecare_conditions.primary_of(db, [patient_id])
        allergies = homecare_conditions.allergies_of(db, [patient_id])

        def _visit_page(limit, offset):
            rows = visits.for_patient(db, patient_id, limit=limit, offset=offset)
            memos = homecare_memos.for_visits(db, [row["visit_id"] for row in rows])
            # Each visit shows where the patient lived on that visit's day (#787), not where they live today.
            residencies = {day: homecare_facilities.residencies_on(db, [patient_id], day).get(patient_id)
                           for day in {row["visit_date"] for row in rows}}
            return [{**row, "current_residency": residencies[row["visit_date"]],
                     "primary_condition": conditions.get(patient_id), "allergies": allergies.get(patient_id),
                     "memo": memos.get(row["visit_id"])} for row in rows]
        return records.page(_visit_page, params, size=50)
    if route == "days":
        return {"days": visits.week(db, params.get("from"))}
    if route == "sheet":
        return sheet(db, _id(params.get("patient")), registry=registry, mcs_patients=mcs_patients)
    if route == "meta":
        return {**registry.describe(),
                "facility_kinds": homecare_facilities.FACILITY_KINDS,
                "specified_labels": homecare_facilities.SPECIFIED_LABELS,
                "specified_kinds": list(homecare_facilities.SPECIFIED_KINDS)}
    if route == "staff":
        items = records.staff_list(db)
        import homecare_duties
        for row in items:
            row["identities"] = homecare_identities.identities_of(db, row["staff_id"])
            row["duties"] = homecare_duties.duties_of(db, row["staff_id"])
        return {"items": items}
    if route == "identity-candidates":
        active = {(row["kind"], row["external_id"]) for row in db.execute(
            "SELECT kind,external_id FROM staff_identities WHERE ended_at IS NULL")}
        return {"items": [row for row in identity_candidates()
                          if (row.get("kind"), row.get("external_id")) not in active]}
    if route == "facilities":
        return {"items": homecare_facilities.list_facilities(db)}
    if route == "facility-candidates":
        return {"items": homecare_facilities.candidates(db)}
    if route == "schedule":
        return homecare_schedule.for_day(db, params.get("date") or visits.site_today())
    if route == "rounds":
        facility = params.get("facility")
        return {"items": homecare_rounds.for_day(db, params.get("date") or visits.site_today(),
                                                 facility_id=None if facility in (None, "") else _id(facility))}
    if route == "round-candidates":
        unit = params.get("unit")
        return {"items": homecare_rounds.candidates(db, params.get("date"), facility_id=_id(params.get("facility")),
                                                    unit_id=None if unit in (None, "") else _id(unit))}
    if route == "visit-batches":
        visit, absence = params.get("visit"), params.get("absence")
        return {"items": homecare_visit_batches.list_batches(db, visit_id=None if visit in (None, "") else _id(visit),
                                                             day=params.get("date"), kind=params.get("kind"),
                                                             absence_id=None if absence in (None, "") else _id(absence))}
    if route == "absence-visits":
        return homecare_absences.planned_visits(db, _id(params.get("absence")))
    if route == "visit-batch":
        batch_id = _id(params.get("id"))
        if params.get("plan"):
            return homecare_visit_batches.revert_plan(db, batch_id)
        return {"record": homecare_visit_batches.batch(db, batch_id)}
    if route == "scope":
        # ``mine`` needs the member it belongs to; the resident server puts its session's staff id in ``actor``.
        scope, actor = params.get("scope", "all"), params.get("actor")
        projects = {row["project_id"] for row in mcs_patients() if row.get("project_id") is not None}
        resolved = homecare_scope.scope_projects(db, scope, mcs_projects=projects,
                                                 actor=None if actor in (None, "") else _id(actor))
        return {"scope": scope, "projects": sorted(resolved["projects"]), "patients": sorted(resolved["patients"]),
                "unlinked": resolved["unlinked"], "unlinked_mcs": resolved["unlinked_mcs"], "as_of": resolved["as_of"]}
    if route == "mcs-context":
        raw = params.get("projects", "")
        visible = {row["project_id"] for row in mcs_patients() if row.get("project_id") is not None}
        ids = []
        for value in raw.split(",")[:200]:
            if value.isascii() and value.isdigit() and int(value) in visible:
                ids.append(int(value))
        return {"projects": homecare_mcs_context.projects(db, ids, on_date=visits.site_today())}
    if route == "followup-marks":
        raw = params.get("items", "")
        return {"items": homecare_followups.marks(db, raw.split(",") if raw else [], known_items=followup_items)}
    if route == "files":
        return {"items": homecare_files.of_patient(db, _id(params.get("patient")),
                                                   include_withdrawn=params.get("withdrawn") == "1")}
    if route == "notices":
        today = visits.site_today()
        return homecare_notices.listing(db, registry, today, include_acked=params.get("acked") == "1")
    if route == "patients":
        linked, upcoming = links.current(db), visits.next_planned(db, visits.site_today())
        rows = records.patient_list(db, query=params.get("q", ""))
        if params.get("link") == "unlinked":
            rows = [row for row in rows if row["patient_id"] not in linked]
        return {"items": [{**row, "project_id": linked.get(row["patient_id"]), "next_visit": upcoming.get(row["patient_id"])}
                          for row in rows]}
    if route == "patient":
        patient_id = _id(params.get("patient"))
        row = records.get(db, "patient", patient_id)
        scope = {row["project_id"]: row for row in mcs_patients()}
        link = links.link_of(db, patient_id)
        project = link and link["project_id"]
        row = {**row, "current_residency": homecare_facilities.residencies_on(db, [patient_id], visits.site_today()).get(patient_id)}
        row["keypersons"] = homecare_keypersons.for_patient(db, patient_id)
        row["conditions"] = homecare_conditions.for_patient(db, patient_id)
        row["allergies"] = homecare_conditions.allergies_for_patient(db, patient_id)
        return {"patient": row,
                "mcs": {"project_id": project, "patient_name": scope[project]["patient_name"] if project in scope else None,
                        **_link_shape(db, link)},
                "history": links.history(db, patient_id),
                "team": team.current(db, patient_id),
                "absences": homecare_absences.for_patient(db, patient_id),
                "candidates": [] if project else links.candidates(db, patient_id, scope.values())}
    if route == "linked":
        # The room's kind comes from MCS, so a page can ask before linking; a group room never names one person.
        project = _id(params.get("project"))
        kind = _link_kind(project, None, {row["project_id"]: row for row in mcs_patients()})
        person = links.patient_of(db, project)
        return {"kind": kind, "patient": None if person is None else records.get(db, "patient", person),
                "patients": [records.get(db, "patient", patient) for patient in links.patients_of(db, project)]}
    if route == "link-candidates":
        rows = list(mcs_patients())
        linked = links.current(db)
        rooms = [row for row in rows
                 if row["project_id"] not in linked.values() and row.get("project_type") != "group"]
        patients = []
        for row in records.patient_list(db):
            if row["patient_id"] in linked:
                continue
            patients.append({"patient_id": row["patient_id"], "name": row["name"], "kana": row.get("kana"), "birth_date": row.get("birth_date"),
                             "candidates": links.candidates(db, row["patient_id"], rooms)})
        patients.sort(key=lambda row: (not row["candidates"], row["kana"] or "", row["name"], row["patient_id"]))
        return {"patients": patients, "rooms": rooms}
    raise ValueError("bad_request")


def _link_kind(project, allowed, scope):
    """The link kind for an allowed, in-scope MCS room."""
    if allowed is not None and project not in allowed or project not in scope:
        raise ValueError("project_not_allowed")
    return "facility_group" if scope[project].get("project_type") == "group" else "patient_room"


def _link_shape(db, link):
    """The kind of a patient's active link and, for a facility group room, how many residents share it."""
    if link is None:
        return {"kind": None}
    if link["kind"] != "facility_group":
        return {"kind": link["kind"]}
    return {"kind": link["kind"], "residents": len(links.residents_of(db, link["project_id"]))}


def _event_warnings(db, registry, visit):
    """Blocking staff events that a saved planned visit overlaps, as warnings that never refuse the write."""
    if visit["status"] != "planned":
        return []
    return [{"code": "staff_unavailable", "event_id": row["event_id"], "kind": row["kind"],
             "label": registry.event_kinds.get(row["kind"], row["kind"]), "title": row["title"]}
            for row in homecare_schedule.visit_conflicts(db, registry, visit["staff_id"],
                                                         visit["visit_date"], visit["start_time"])]


def _visit_warnings(db, registry, event):
    """Planned visits of the same staff member that a saved blocking event overlaps, as warnings."""
    return [{"code": "visit_overlap", "visit_id": row["visit_id"], "start_time": row["start_time"],
             "label": registry.visit_kinds.get(row["kind"], row["kind"]), "title": row["patient_name"]}
            for row in homecare_schedule.event_conflicts(db, registry, event)]


def _round_answer(db, registry, record):
    """A round write's answer: the record and, like visit writes, warnings about the staff and the residents' day."""
    as_visit = {"status": record["status"], "staff_id": record["staff_id"], "visit_date": record["round_date"],
                "start_time": record["start_time"]}
    return {"record": record,
            "warnings": _event_warnings(db, registry, as_visit) + homecare_rounds.other_visits(db, record)}


def write(db, op, body, *, registry, allowed, mcs_patients, route_settings=None, followup_items=_no_items,
          actor_context=None, room_posts=None):
    """POST api/hc/<op>; the body names its actor, and updates carry the version they edit.

    A new link must name an MCS room in the current snapshot and scope; an unlink only needs the scope, so a
    link to a room that has since left the snapshot can still be corrected.
    """
    if not isinstance(body, dict):
        raise ValueError("bad_request")
    actor = body.get("actor")
    if op == "meeting.create":
        import homecare_meetings as meetings
        values = dict(body.get("values") or {})
        patient = body.get("patient") or values.pop("patient", None) or values.pop("patient_id", None)
        with transaction(db):
            created = meetings.create_tx(db, registry, _id(patient), values, actor=actor)
        return {"record": created}
    if op == "meeting.update":
        import homecare_meetings as meetings
        with transaction(db):
            updated = meetings.update_tx(db, registry, _id(body.get("id")), body.get("values"),
                                         expected_version=body.get("expected_version"), actor=actor)
        return {"record": updated}
    if op == "meeting.transfer-discharge":
        import homecare_meetings as meetings
        with transaction(db):
            result = meetings.transfer_discharge_tx(db, _id(body.get("id")),
                                                    expected_version=body.get("expected_version"), actor=actor)
        return result
    if op == "meeting.transfer-first-visit":
        import homecare_meetings as meetings
        with transaction(db):
            result = meetings.transfer_first_visit_tx(db, registry, _id(body.get("id")), body.get("values") or {},
                                                      expected_version=body.get("expected_version"), actor=actor)
        return result
    if op == "meeting.answer-document":
        import homecare_meetings as meetings
        return {"document": meetings.issue_answer_document(db, _id(body.get("id")), actor=actor)}
    if op == "visit-suggestions.generate":
        if room_posts is None:
            raise ValueError("route_unavailable")
        import homecare_post_suggestions as post_suggestions
        from datetime import date as _date
        upto = body.get("upto_day") or _date.today().isoformat()
        actor = body.get("actor")
        return post_suggestions.generate(db, registry, upto_day=upto, room_posts=room_posts, actor=actor)
    if op == "suggestion.accept":
        # 採用: 候補の {op, body} を人が確かめて直した値で、同じ入口・同じ取引で実行する。
        # 資格・版・項目の検査は書込みの側の検査がそのまま効く。権限の表を候補の側に別に持たない。
        import homecare_suggestions as suggestions
        row = db.execute("SELECT * FROM suggestions WHERE suggestion_id=?", (_id(body.get("id")),)).fetchone()
        if row is None:
            raise ValueError("not_found")
        if row["status"] != "pending":
            raise homecare_store.Conflict("already_decided")
        if row["version"] != body.get("expected_version"):
            raise homecare_store.Conflict("version_conflict")
        payload = json.loads(row["payload_json"])
        target_op, target_body = payload.get("op"), dict(payload.get("body") or {})
        if not isinstance(target_op, str) or not target_op or target_op.startswith("suggestion."):
            raise ValueError("invalid_fields")
        overrides = body.get("overrides")
        if isinstance(overrides, dict):
            target_body.update(overrides)
        target_body["actor"] = actor
        with transaction(db):
            result = write(db, target_op, target_body, registry=registry, allowed=allowed,
                           mcs_patients=mcs_patients, route_settings=route_settings,
                           followup_items=followup_items, actor_context=actor_context)
            reference = {"op": target_op}
            record = result.get("record") if isinstance(result, dict) else None
            if isinstance(record, dict):
                reference["ids"] = {key: value for key, value in record.items() if key.endswith("_id") or key == "id"}
            decided = suggestions.decide_tx(db, row["suggestion_id"], "adopted",
                                            expected_version=row["version"], actor=actor,
                                            adopted_record=reference)
            homecare_store.audit(db, actor, "suggestion.accept", row["suggestion_id"], None,
                                 {"op": target_op, "reference": reference})
        return {"record": decided, "result": result}
    if op == "suggestion.reject":
        import homecare_suggestions as suggestions
        decided = suggestions.decide_tx(db, _id(body.get("id")), "rejected",
                                        expected_version=body.get("expected_version"), actor=actor,
                                        reason=body.get("reason") or "", note=body.get("note") or "")
        homecare_store.audit(db, actor, "suggestion.reject", _id(body.get("id")), None,
              {"reason": body.get("reason") or ""})
        return {"record": decided}
    if op == "suggestion.propose":
        import homecare_suggestions as suggestions
        with transaction(db):
            made = suggestions.propose_tx(db, body.get("kind") or "", body.get("patient_id"),
                                          body.get("payload"), body.get("evidence"),
                                          body.get("dedupe_key") or "", mechanism="manual", actor=actor)
        return {"record": made["record"], "reused": made["reused"]}
    if op == "visit-proposal.confirm":
        import homecare_proposals as proposals
        with transaction(db):
            written = proposals.confirm_tx(db, registry, body.get("proposal"), actor=actor,
                                           request_key=body.get("request_key"))
        return {"batch": written["batch"], "visits": written["visits"]}
    if op == "external-visit.create":
        import homecare_external_visits as external
        with transaction(db):
            created = external.create_tx(db, body.get("values"), actor=actor)
        return {"record": created}
    if op == "external-visit.update":
        import homecare_external_visits as external
        with transaction(db):
            updated = external.update_tx(db, _id(body.get("id")), body.get("values"),
                                         expected_version=body.get("expected_version"), actor=actor)
        return {"record": updated}
    if op == "patient-preferences.update":
        import homecare_preferences
        with transaction(db):
            homecare_preferences.set_tx(db, _id(body.get("patient")), body.get("values"),
                                        expected_version=body.get("expected_version"), actor=actor)
        return {"done": True}
    if op == "organization.create":
        import homecare_organizations
        return {"record": homecare_organizations.create(db, body.get("values"), actor=actor)}
    if op == "organization-contact.create":
        import homecare_organizations
        with transaction(db):
            return {"record": homecare_organizations.add_contact_tx(db, body.get("values"), actor=actor)}
    if op == "patient-organization.link":
        import homecare_organizations
        with transaction(db):
            return {"record": homecare_organizations.link_tx(db, body.get("values"), actor=actor)}
    if op == "patient-organization.end":
        import homecare_organizations
        with transaction(db):
            homecare_organizations.end_link_tx(db, _id(body.get("id")), body.get("ended_on") or "",
                                               expected_version=body.get("expected_version"), actor=actor)
        return {"done": True}
    if op == "monthly-review.mark":
        import homecare_monthly
        with transaction(db):
            homecare_monthly.mark_reviewed(db, body.get("month") or "", body.get("hash") or "", actor=actor)
        return {"done": True}
    if op == "handover.record":
        import homecare_handovers
        return {"record": homecare_handovers.record(db, registry, body.get("values"), actor=actor)}
    if op == "handover.reverse":
        import homecare_handovers
        return {"record": homecare_handovers.reverse(db, _id(body.get("id")), actor=actor)}
    if op == "recipient-schedule.issue":
        import homecare_recipient_schedules
        recipient_type = body.get("recipient_type") or ""
        month = body.get("month") or ""
        if recipient_type not in ("patient", "facility", "organization") or not records.calendar_month(month):
            raise ValueError("bad_request")
        return {"issued": homecare_recipient_schedules.issue(
            db, registry, recipient_type, _id(body.get("recipient_id")), month, actor=actor)}
    if op == "check.dismiss":
        import homecare_checks
        with transaction(db):
            homecare_checks.dismiss(db, body.get("rule") or "", body.get("target_key") or "",
                                    body.get("fingerprint") or "", note=body.get("note") or "", actor=actor)
        return {"done": True}
    if op == "check.restore":
        import homecare_checks
        with transaction(db):
            homecare_checks.restore(db, body.get("rule") or "", body.get("target_key") or "", actor=actor)
        return {"done": True}
    if op == "availability.update":
        import homecare_availability
        with transaction(db):
            homecare_availability.set_tx(db, _id(body.get("staff_id")), body.get("values"),
                                         expected_version=body.get("expected_version"), actor=actor)
        return {"record": {"staff_id": _id(body.get("staff_id"))}}
    if op == "series.create":
        import homecare_series
        return {"record": homecare_series.create(db, registry, body.get("values"), actor=actor)}
    if op == "series.update":
        import homecare_series
        return {"record": homecare_series.update(db, registry, _id(body.get("id")), body.get("values"),
                                                 expected_version=body.get("expected_version"), actor=actor)}
    if op == "series.stop":
        import homecare_series
        return {"record": homecare_series.stop(db, registry, _id(body.get("id")),
                                               expected_version=body.get("expected_version"), actor=actor)}
    if op == "series.generate":
        import homecare_series
        return {"record": homecare_series.generate(db, registry, _id(body.get("id")), actor=actor)}
    if op == "settings.update":
        if not isinstance(actor, int):
            raise ValueError("actor_required")
        row = db.execute("SELECT admin FROM staff WHERE staff_id=? AND active=1", (actor,)).fetchone()
        if row is None:
            raise ValueError("actor_required")
        # resident/auth_method are derived on the server; the body can never spoof them (#455 design 8)
        context = actor_context or {}
        session_member = context.get("staff_id")
        if context.get("resident") and session_member is not None and session_member != actor:
            raise ValueError("actor_required")  # the claimed actor must be the session's member, never someone else
        with transaction(db):
            return homecare_settings.update_tx(db, registry, actor, body.get("changes"),
                                               reason=body.get("reason"), admin=bool(row["admin"]),
                                               resident=context.get("resident") is True)
    module, _, sub_op = op.partition("/")
    if sub_op:
        return registry.module(module).api.write(db, sub_op, body, actor=actor, registry=registry)
    if op == "route.plan":
        # Sends addresses out, so it is a deliberate POST with an actor, never a page load.
        staff = body.get("staff")
        return route.plan(db, route_settings, body.get("date"), actor=actor,
                          staff_id=None if staff in (None, "") else _id(staff))
    if op == "facility.create":
        return {"record": homecare_facilities.create_facility(db, body.get("values"), actor=actor)}
    if op == "facility.update":
        return {"record": homecare_facilities.update_facility(db, _id(body.get("id")), body.get("values"),
                                                              expected_version=body.get("expected_version"), actor=actor)}
    if op == "facility.import":
        return {"record": homecare_facilities.import_candidates(db, body.get("values"), actor=actor)}
    if op == "facility-unit.create":
        return {"record": homecare_facilities.create_unit(db, body.get("values"), actor=actor)}
    if op == "unit.update":
        return {"record": homecare_facilities.update_unit(db, _id(body.get("id")), body.get("values"), actor=actor)}
    if op == "facility-contact.create":
        return {"record": homecare_facilities.create_contact(db, body.get("values"), actor=actor)}
    if op == "facility-contact.update":
        return {"record": homecare_facilities.update_contact(db, _id(body.get("id")), body.get("values"),
                                                             expected_version=body.get("expected_version"), actor=actor)}
    if op == "round.create":
        return _round_answer(db, registry, homecare_rounds.create(db, registry, body.get("values"), actor=actor))
    if op == "round.update":
        return _round_answer(db, registry, homecare_rounds.update(
            db, registry, _id(body.get("id")), body.get("values"), expected_version=body.get("expected_version"),
            actor=actor))
    if op == "round.add":
        return _round_answer(db, registry, homecare_rounds.add(
            db, registry, _id(body.get("id")), body.get("values"), expected_version=body.get("expected_version"),
            actor=actor))
    if op in ("round.complete", "round.cancel"):
        return {"record": homecare_rounds.set_status(db, registry, _id(body.get("id")),
                                                     "done" if op == "round.complete" else "cancelled",
                                                     expected_version=body.get("expected_version"), actor=actor)}
    if op == "absence.start":
        return {"record": homecare_absences.create(db, body.get("values"), actor=actor)}
    if op == "absence.update":
        return {"record": homecare_absences.update(db, _id(body.get("id")), body.get("values"),
                                                   expected_version=body.get("expected_version"), actor=actor)}
    if op == "absence.end":
        return {"record": homecare_absences.end(db, _id(body.get("id")), body.get("ended_on"),
                                                expected_version=body.get("expected_version"), actor=actor)}
    if op == "absence.cancel-visits":
        return {"record": homecare_absences.cancel_visits(
            db, registry, _id(body.get("id")), expected_digest=body.get("expected_digest"), actor=actor)}
    if op == "visit-batch.revert":
        return {"record": homecare_visit_batches.revert(db, registry, _id(body.get("id")), actor=actor)}
    if op == "residency.start":
        return {"record": homecare_facilities.start_residency(db, body.get("values"), actor=actor)}
    if op == "residency.update":
        return {"record": homecare_facilities.update_residency(db, _id(body.get("id")), body.get("values"),
                                                               expected_version=body.get("expected_version"), actor=actor)}
    if op == "residency.end":
        return {"record": homecare_facilities.end_residency(db, _id(body.get("id")), body.get("ended_on"),
                                                            expected_version=body.get("expected_version"), actor=actor)}
    if op == "followup.mark":
        return {"mark": homecare_followups.mark(db, body.get("item"), body.get("action"), actor=actor,
                                                 known_items=followup_items, note=body.get("note", ""))}
    if op == "condition.create":
        values = dict(body.get("values") or {})
        patient = body.get("patient") or values.pop("patient_id", None)
        return {"record": homecare_conditions.create_condition(db, _id(patient), values, actor=actor)}
    if op == "condition.update":
        return {"record": homecare_conditions.update_condition(db, _id(body.get("id")), body.get("values"),
                                                               expected_version=body.get("expected_version"), actor=actor)}
    if op == "condition.end":
        return {"record": homecare_conditions.end_condition(db, _id(body.get("id")), body.get("ended_on"),
                                                            expected_version=body.get("expected_version"), actor=actor)}
    if op == "condition.set-primary":
        target = body.get("id")
        return {"record": homecare_conditions.set_primary(db, _id(body.get("patient")),
                                                          None if target in (None, "") else _id(target), actor=actor)}
    if op == "allergy.create":
        values = dict(body.get("values") or {})
        patient = body.get("patient") or values.pop("patient_id", None)
        return {"record": homecare_conditions.create_allergy(db, _id(patient), values, actor=actor)}
    if op == "allergy.update":
        return {"record": homecare_conditions.update_allergy(db, _id(body.get("id")), body.get("values"),
                                                             expected_version=body.get("expected_version"), actor=actor)}
    if op == "allergy.end":
        return {"record": homecare_conditions.end_allergy(db, _id(body.get("id")),
                                                          expected_version=body.get("expected_version"), actor=actor)}
    if op == "allergy.none":
        return {"record": homecare_conditions.record_none(db, _id(body.get("patient")), body.get("kind"),
                                                          body.get("confirmed_on"), body.get("note", ""), actor=actor)}
    if op == "keyperson.create":
        values = dict(body.get("values") or {})
        patient = body.get("patient") or values.pop("patient_id", None)
        return {"record": homecare_keypersons.create(db, _id(patient), values, actor=actor)}
    if op == "keyperson.update":
        return {"record": homecare_keypersons.update(db, _id(body.get("id")), body.get("values"),
                                                     expected_version=body.get("expected_version"), actor=actor)}
    if op == "keyperson.reorder":
        return {"record": homecare_keypersons.reorder(db, _id(body.get("patient")), body.get("keypersons"), actor=actor)}
    if op == "keyperson.deactivate":
        return {"record": homecare_keypersons.deactivate(db, _id(body.get("id")),
                                                         expected_version=body.get("expected_version"), actor=actor)}
    if op == "visit_memo.add":
        import homecare_memos
        return {"record": homecare_memos.add(db, _id(body.get("visit")), body.get("body") or "", actor=actor)}
    if op == "file.withdraw":
        return {"record": homecare_files.withdraw(db, _id(body.get("id")), actor=actor)}
    if op == "notice.ack":
        body["values"] = {**(body.get("values") or {}), "_registry": registry,
                          "today": body.get("today") or visits.site_today()}
        return {"record": homecare_notices.ack(db, body["values"], actor=actor)}
    if op == "notice.unack":
        return {"record": homecare_notices.unack(db, _id(body.get("id")), actor=actor)}
    if op == "visit.create":
        import homecare_availability
        import homecare_preferences
        created = visits.create(db, registry, body.get("values"), actor=actor)
        return {"record": created, "warnings": _event_warnings(db, registry, created)
                + homecare_availability.warnings_for_visit(db, created)
                + homecare_preferences.warnings_for_visit(db, created)}
    if op == "visit.update":
        updated = visits.update(db, registry, _id(body.get("id")), body.get("values"),
                                expected_version=body.get("expected_version"), actor=actor)
        import homecare_availability
        import homecare_preferences
        return {"record": updated, "warnings": _event_warnings(db, registry, updated)
                + homecare_availability.warnings_for_visit(db, updated)
                + homecare_preferences.warnings_for_visit(db, updated)}
    if op == "output":
        return homecare_outputs.output(db, registry, body, actor=actor)
    if op == "staff-event.create":
        created = homecare_schedule.create(db, registry, body.get("values"), actor=actor)
        return {"record": created, "warnings": _visit_warnings(db, registry, created)}
    if op == "staff-event.update":
        updated = homecare_schedule.update(db, registry, _id(body.get("id")), body.get("values"),
                                           expected_version=body.get("expected_version"), actor=actor)
        return {"record": updated, "warnings": _visit_warnings(db, registry, updated)}
    if op == "staff-event.delete":
        return {"deleted": homecare_schedule.delete(db, _id(body.get("id")), expected_version=body.get("expected_version"),
                                                    actor=actor)}
    if op in ("staff.create", "patient.create"):
        return {"record": records.create(db, op.split(".")[0], body.get("values"), actor=actor, registry=registry)}
    if op in ("staff.update", "patient.update"):
        kind = op.split(".")[0]
        return {"record": records.update(db, kind, _id(body.get("id")), body.get("values"),
                                         expected_version=body.get("expected_version"), actor=actor,
                                         registry=registry)}
    if op == "identity.create":
        values = body.get("values") if isinstance(body.get("values"), dict) else body
        return {"record": homecare_identities.create(db, _id(values.get("staff_id")), values.get("kind"),
                                                     values.get("external_id"), actor=actor)}
    if op == "identity.end":
        return {"record": homecare_identities.end(db, _id(body.get("id")), actor=actor)}
    if op == "duty.create":
        import homecare_duties
        values = body.get("values") if isinstance(body.get("values"), dict) else body
        return {"record": homecare_duties.create(db, _id(values.get("staff_id")), values.get("start_min"),
                                                 values.get("end_min"), actor=actor)}
    if op == "duty.end":
        import homecare_duties
        return {"record": homecare_duties.end(db, _id(body.get("id")), actor=actor)}
    if op == "session.signout":
        # The member signs out the session token they hold; an empty or unknown token is simply not revoked.
        import homecare_sessions
        token = body.get("session")
        if not isinstance(token, str) or not token:
            raise ValueError("bad_request")
        records.require_actor(db, actor)
        with transaction(db):
            revoked = homecare_sessions.revoke_session(db, token, staff_id=actor)
            if revoked:
                homecare_store.audit(db, actor, "session.signout", actor, None, {"self": True})
        return {"revoked": revoked}
    if op == "session.revoke_staff":
        # An administrator ends every session of one member (leaving, a lost device, a login incident).
        import homecare_sessions
        target = _id(body.get("staff_id"))
        with transaction(db):
            records.require_actor(db, actor, admin=True)
            count = homecare_sessions.revoke_staff(db, target)
            homecare_store.audit(db, actor, "session.revoke_staff", target, None, {"revoked": count})
        return {"revoked": count}
    if op == "team.assign":
        role, seen = body.get("role"), body.get("assignments")
        if not isinstance(role, str) or not isinstance(seen, list):
            raise ValueError("bad_request")
        return {"assignment_id": team.assign(db, registry, _id(body.get("patient")), _id(body.get("staff")), role,
                                             expected_assignments=[_id(item) for item in seen], actor=actor)}
    if op == "team.end":
        team.end(db, registry, _id(body.get("assignment")), actor=actor)
        return {"ok": True}
    if op in ("link", "unlink"):
        project = _id(body.get("project"))
        if op == "link":
            kind = _link_kind(project, allowed, {row["project_id"]: row for row in mcs_patients()})
        elif allowed is not None and project not in allowed:
            raise ValueError("project_not_allowed")
        patient = _id(body.get("patient"))
        if op == "link":
            links.link(db, patient, project, actor=actor, reason=body.get("reason", ""), kind=kind)
        else:
            links.unlink(db, patient, project, actor=actor, reason=body.get("reason", ""))
        return {"ok": True}
    if op == "link.bulk":
        rows = body.get("rows")
        reason = body.get("reason", "")
        if not isinstance(rows, list) or len(rows) > 200 or not isinstance(reason, str):
            raise ValueError("bad_request")
        records.require_actor(db, actor)
        scope_rows = list(mcs_patients())
        scope = {row["project_id"]: row for row in scope_rows}
        results = []
        for item in rows:
            patient = project = None
            try:
                if not isinstance(item, dict):
                    raise ValueError("bad_request")
                patient, project = _id(item.get("patient")), _id(item.get("project"))
                kind = _link_kind(project, allowed, scope)
                links.link(db, patient, project, actor=actor, reason=reason, kind=kind)
                results.append({"patient": patient, "project": project, "ok": True})
            except homecare_store.Conflict as error:
                results.append({"patient": patient, "project": project, "ok": False, "error": str(error)})
            except (TypeError, ValueError) as error:
                code = str(error) if str(error) in ERRORS else "bad_request"
                results.append({"patient": patient, "project": project, "ok": False, "error": code})
        return {"results": results, "linked": sum(1 for row in results if row["ok"])}
    raise ValueError("bad_request")


def sheet(db, patient_id, *, registry, mcs_patients, today=None):
    """What to have in hand on a visit: the record, care team, recent and next visits, each module's part and
    the linked MCS room when it is inside the launch scope."""
    patient = records.get(db, "patient", patient_id)
    today = today or visits.site_today()
    patient = {**patient, "current_residency": homecare_facilities.residencies_on(db, [patient_id], today).get(patient_id),
               "keypersons": homecare_keypersons.for_patient(db, patient_id),
               "conditions": homecare_conditions.for_patient(db, patient_id),
               "allergies": homecare_conditions.allergies_for_patient(db, patient_id)}
    link = links.link_of(db, patient_id)
    project = link and link["project_id"]
    scope = {row["project_id"]: row for row in mcs_patients()}
    recent = visits.done(db, patient_id)
    # 前回から変わったこと on the sheet means since the last visit that took place.
    since = visits.started_at(recent[0]) if recent else None
    return {"patient": patient, "team": team.current(db, patient_id),
            "files": homecare_files.of_patient(db, patient_id),
            "next_visits": visits.upcoming(db, patient_id, today or visits.site_today()),
            "recent_visits": recent,
            "modules": {module.name: module.api.sheet(db, patient_id)
                        for module in registry.modules if getattr(module.api, "sheet", None) is not None},
            "mcs": {"project_id": project, "patient_name": scope[project]["patient_name"], "since": since,
                    **_link_shape(db, link)}
            if project in scope else {"project_id": None, "patient_name": None, "since": None, "kind": None}}


def error_body(exc):
    """The browser-safe error for an exception a route raised."""
    if isinstance(exc, records.InvalidFields):
        body = {"error": "invalid_fields", "fields": exc.fields}
        if getattr(exc, "batch_index", None) is not None:
            body["batch_index"] = exc.batch_index
        return body
    code = str(exc)
    body = {"error": code if code in ERRORS else "bad_request"}
    if code in ERRORS and getattr(exc, "fields", None):
        body["fields"] = exc.fields
    if getattr(exc, "batch_index", None) is not None:
        body["batch_index"] = exc.batch_index
    return body


"""患者に結ぶ会議（#796）。退院前カンファレンスを予定と記録に持ち、決まったことを人の確認つきで台帳へ移す。

会議は訪問ではない。visits には入れず、訪問の回数に数えない。出席する職員の時間は予定の読取りで
「訪問に出られない時間」に束ねる。患者に結ばない会議は staff_events の core.meeting のまま。
"""
import re
import time

import homecare_records as records
from homecare_store import Conflict, audit

_CLOCK = re.compile(r"^[0-2][0-9]:[0-5][0-9]$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LIMITS = {"place": 100, "discharge_rx_note": 200, "medication_handover": 500, "next_steps": 500, "note": 500}
FIELDS = ("kind", "meeting_date", "start_time", "end_time", "place", "discharge_planned_on", "discharge_rx_note",
          "first_visit_pref_date", "medication_handover", "next_steps", "note",
          "meeting_reason", "caremanager_organization_id", "attendance", "conveyed_note", "decided_note",
          "careplan_received_on")
REASONS = {"new": "新規", "renewal": "更新", "care_level_change": "区分の変更", "service_change": "サービスの変更",
           "other": "その他"}
ATTENDANCE = {"attend": "出席", "absent_with_reply": "欠席して照会に回答", "absent": "欠席"}


def _clean(db, registry, values):
    bad = []
    kind = values.get("kind")
    if kind not in registry.meeting_kinds:
        bad.append("kind")
    date = values.get("meeting_date") or ""
    if not _DATE.match(date):
        bad.append("meeting_date")
    for field in ("start_time", "end_time"):
        value = values.get(field) or ""
        if value and not _CLOCK.match(value):
            bad.append(field)
    start, end = values.get("start_time") or "", values.get("end_time") or ""
    if start and end and end <= start:
        bad.append("end_time")
    row = {"kind": kind, "meeting_date": date, "start_time": start, "end_time": end}
    for field in ("place", "discharge_rx_note", "medication_handover", "next_steps", "note"):
        row[field] = values.get(field) or ""
        if len(row[field]) > LIMITS[field]:
            bad.append(field)
    for field in ("discharge_planned_on", "first_visit_pref_date", "careplan_received_on"):
        row[field] = values.get(field) or ""
        if row[field] and not _DATE.match(row[field]):
            bad.append(field)
    reason = values.get("meeting_reason") or ""
    if reason and reason not in REASONS:
        bad.append("meeting_reason")
    row["meeting_reason"] = reason
    attendance = values.get("attendance") or ""
    if attendance and attendance not in ATTENDANCE:
        bad.append("attendance")
    row["attendance"] = attendance
    row["caremanager_organization_id"] = values.get("caremanager_organization_id")
    if row["caremanager_organization_id"] is not None:
        org = db.execute("SELECT kind FROM organizations WHERE organization_id=?",
                         (row["caremanager_organization_id"],)).fetchone()
        if org is None:
            bad.append("caremanager_organization_id")
    for field in ("conveyed_note", "decided_note"):
        row[field] = values.get(field) or ""
        if len(row[field]) > 500:
            bad.append(field)
    if bad:
        raise records.InvalidFields(sorted(set(bad)))
    return row


def _staff_ids(db, meeting_id):
    return [row["staff_id"] for row in db.execute(
        "SELECT staff_id FROM patient_meeting_staff WHERE meeting_id=?", (meeting_id,))]


def _with_staff(db, row):
    return {**dict(row), "staff_ids": _staff_ids(db, row["meeting_id"])}


def create_tx(db, registry, patient_id, values, *, actor):
    if not db.execute("SELECT 1 FROM patients WHERE patient_id=?", (patient_id,)).fetchone():
        raise ValueError("not_found")
    row = _clean(db, registry, values)
    staff_ids = values.get("staff_ids") or []
    if not isinstance(staff_ids, list) or len(set(staff_ids)) != len(staff_ids) \
            or any(not db.execute("SELECT 1 FROM staff WHERE staff_id=?", (sid,)).fetchone() for sid in staff_ids):
        raise records.InvalidFields(["staff_ids"])
    now = time.time()
    db.execute(
        "INSERT INTO patient_meetings(patient_id,kind,meeting_date,start_time,end_time,place,discharge_planned_on,"
        "discharge_rx_note,first_visit_pref_date,medication_handover,next_steps,note,meeting_reason,"
        "caremanager_organization_id,attendance,conveyed_note,decided_note,careplan_received_on,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (patient_id, row["kind"], row["meeting_date"], row["start_time"], row["end_time"], row["place"],
         row["discharge_planned_on"], row["discharge_rx_note"], row["first_visit_pref_date"],
         row["medication_handover"], row["next_steps"], row["note"], row["meeting_reason"],
         row["caremanager_organization_id"], row["attendance"], row["conveyed_note"], row["decided_note"],
         row["careplan_received_on"], now, now))
    meeting_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    for staff_id in staff_ids:
        db.execute("INSERT INTO patient_meeting_staff(meeting_id,staff_id) VALUES(?,?)", (meeting_id, staff_id))
    audit(db, actor, "meeting.create", meeting_id, None,
          {"kind": row["kind"], "meeting_date": row["meeting_date"]})
    return _with_staff(db, db.execute("SELECT * FROM patient_meetings WHERE meeting_id=?", (meeting_id,)).fetchone())


def update_tx(db, registry, meeting_id, values, *, expected_version, actor):
    before = db.execute("SELECT * FROM patient_meetings WHERE meeting_id=?", (meeting_id,)).fetchone()
    if before is None:
        raise ValueError("not_found")
    if before["version"] != expected_version:
        raise Conflict("version_conflict")
    merged = {field: values.get(field, before[field]) for field in FIELDS}
    row = _clean(db, registry, merged)
    db.execute(
        "UPDATE patient_meetings SET kind=?,meeting_date=?,start_time=?,end_time=?,place=?,discharge_planned_on=?,"
        "discharge_rx_note=?,first_visit_pref_date=?,medication_handover=?,next_steps=?,note=?,meeting_reason=?,"
        "caremanager_organization_id=?,attendance=?,conveyed_note=?,decided_note=?,careplan_received_on=?,"
        "version=version+1,updated_at=? WHERE meeting_id=?",
        (row["kind"], row["meeting_date"], row["start_time"], row["end_time"], row["place"],
         row["discharge_planned_on"], row["discharge_rx_note"], row["first_visit_pref_date"],
         row["medication_handover"], row["next_steps"], row["note"], row["meeting_reason"],
         row["caremanager_organization_id"], row["attendance"], row["conveyed_note"], row["decided_note"],
         row["careplan_received_on"], time.time(), meeting_id))
    if "staff_ids" in values:
        staff_ids = values["staff_ids"]
        if not isinstance(staff_ids, list) or len(set(staff_ids)) != len(staff_ids):
            raise records.InvalidFields(["staff_ids"])
        db.execute("DELETE FROM patient_meeting_staff WHERE meeting_id=?", (meeting_id,))
        for staff_id in staff_ids:
            db.execute("INSERT INTO patient_meeting_staff(meeting_id,staff_id) VALUES(?,?)", (meeting_id, staff_id))
    audit(db, actor, "meeting.update", meeting_id, dict(before), None)
    return _with_staff(db, db.execute("SELECT * FROM patient_meetings WHERE meeting_id=?", (meeting_id,)).fetchone())


def of_patient(db, patient_id):
    return [_with_staff(db, row) for row in db.execute(
        "SELECT * FROM patient_meetings WHERE patient_id=? ORDER BY meeting_date DESC", (patient_id,))]


def on_day(db, day):
    return [_with_staff(db, row) for row in db.execute(
        "SELECT * FROM patient_meetings WHERE meeting_date=?", (day,))]


def staff_busy_rows(db, staff_id, day):
    """Meeting rows one staff member attends on a day — fed into the schedule's busy time as visit-blocking."""
    return [dict(row) for row in db.execute(
        "SELECT m.* FROM patient_meetings m JOIN patient_meeting_staff ms ON ms.meeting_id=m.meeting_id "
        "WHERE ms.staff_id=? AND m.meeting_date=?", (staff_id, day))]


def transfer_discharge_tx(db, meeting_id, *, expected_version, actor):
    """Move the decided discharge day onto the patient's open hospital stay — a person's confirm, never automatic."""
    meeting = db.execute("SELECT * FROM patient_meetings WHERE meeting_id=?", (meeting_id,)).fetchone()
    if meeting is None:
        raise ValueError("not_found")
    if meeting["version"] != expected_version:
        raise Conflict("version_conflict")
    day = meeting["discharge_planned_on"]
    if not day:
        raise records.InvalidFields(["discharge_planned_on"])
    absence = db.execute(
        "SELECT * FROM patient_absences WHERE patient_id=? AND kind='hospital' AND ended_on IS NULL "
        "ORDER BY started_on DESC LIMIT 1", (meeting["patient_id"],)).fetchone()
    if absence is None:
        raise Conflict("no_open_absence")
    import homecare_absences as absences
    updated = absences.end(db, absence["absence_id"], day, expected_version=absence["version"], actor=actor)
    audit(db, actor, "meeting.transfer_discharge", meeting_id, None,
          {"absence_id": absence["absence_id"], "ended_on": day})
    return {"absence": updated}


def transfer_first_visit_tx(db, registry, meeting_id, values, *, expected_version, actor):
    """Create the first visit decided at the conference through the visit write path, inside the caller's transaction."""
    meeting = db.execute("SELECT * FROM patient_meetings WHERE meeting_id=?", (meeting_id,)).fetchone()
    if meeting is None:
        raise ValueError("not_found")
    if meeting["version"] != expected_version:
        raise Conflict("version_conflict")
    day = meeting["first_visit_pref_date"]
    if not day:
        raise records.InvalidFields(["first_visit_pref_date"])
    import homecare_visits as visits
    created = visits.create_tx(db, registry,
                               {"patient_id": meeting["patient_id"], "visit_date": day,
                                "kind": values.get("kind") or "", "staff_id": values.get("staff_id"),
                                "start_time": values.get("start_time") or "",
                                "note": "退院前カンファレンスで決まった最初の訪問"}, actor=actor)
    audit(db, actor, "meeting.transfer_first_visit", meeting_id, None, {"visit_id": created["visit_id"]})
    return {"visit": created}


def render_answer_html(db, meeting_id):
    """照会への回答の書類（#797）: 会議の記録だけから作る。推論は使わない。読取りだけで何も書かない。"""
    import html
    meeting = db.execute("SELECT * FROM patient_meetings WHERE meeting_id=?", (meeting_id,)).fetchone()
    if meeting is None:
        raise ValueError("not_found")
    patient = db.execute("SELECT name FROM patients WHERE patient_id=?", (meeting["patient_id"],)).fetchone()
    org = None
    if meeting["caremanager_organization_id"]:
        org = db.execute("SELECT name FROM organizations WHERE organization_id=?",
                         (meeting["caremanager_organization_id"],)).fetchone()

    def cell(value):
        return html.escape(str(value)) if value else '<span class="missing">未記入</span>'
    rows = [
        ("患者", cell(patient["name"] if patient else "")),
        ("会議の日", cell(meeting["meeting_date"])),
        ("開催の理由", cell(REASONS.get(meeting["meeting_reason"], meeting["meeting_reason"]))),
        ("主催のケアマネジャー", cell(org["name"] if org else "")),
        ("出欠", cell(ATTENDANCE.get(meeting["attendance"], meeting["attendance"]))),
        ("伝えたことの要点", cell(meeting["conveyed_note"])),
        ("決まったことの要点", cell(meeting["decided_note"])),
    ]
    body = "".join(f"<tr><th>{html.escape(label)}</th><td>{value}</td></tr>" for label, value in rows)
    doc = f"""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8"><title>サービス担当者会議 照会回答書</title>
<style>body{{font-family:sans-serif;margin:2em}}table{{border-collapse:collapse;width:100%}}td,th{{border:1px solid #888;padding:.4em;text-align:left}}.missing{{color:#a33}}</style>
</head><body><h1>サービス担当者会議 照会回答書</h1><table>{body}</table></body></html>"""
    return {"html": doc, "confirmed": True, "watermark": ""}


def issue_answer_document(db, meeting_id, *, actor):
    """回答の書類を出し、その出力を記録する。記録が書けないときは書類を返さない。"""
    import homecare_outputs as outputs
    from homecare_store import transaction
    rendered = render_answer_html(db, meeting_id)
    meeting = db.execute("SELECT patient_id FROM patient_meetings WHERE meeting_id=?", (meeting_id,)).fetchone()
    with transaction(db):
        records.require_actor(db, actor)
        outputs.record_output(db, actor, "meeting-answer-document",
                              {"meeting_id": meeting_id, "patient_id": meeting["patient_id"]}, "print", "document", 1)
        audit(db, actor, "meeting.answer_document", meeting_id, None, {"patient_id": meeting["patient_id"]})
    return rendered

"""Registered home-care reports, their output audit, the rows the screen prints and CSV rendering."""
from __future__ import annotations

import csv
from dataclasses import dataclass
import io
import json
import re
import time

import homecare_facilities
import homecare_keypersons
import homecare_records as records
import homecare_store
import homecare_visits

FIELDSETS = {
    "standard": ("時刻", "患者", "種類", "状態", "担当", "施設・部屋"),
    "address": ("時刻", "患者", "種類", "状態", "担当", "施設・部屋", "住所"),
    "contact": ("時刻", "患者", "種類", "状態", "担当", "施設・部屋", "電話", "優先連絡先", "優先連絡先の電話", "キーパーソン"),
}
CONTACTS = {"patient": "本人", "keyperson": "キーパーソン", "facility": "施設", "other": "その他"}
# A phone number may start with + (+81-3-…); only this exact shape skips the spreadsheet-formula guard.
_PHONE = re.compile(r"\+[0-9][0-9 ()\-]*")
REPORTS = {"daily-visits": {"label": "その日の訪問の一覧", "formats": ("print", "csv"), "fieldsets": tuple(FIELDSETS)}}
STATUSES = {"planned": "予定", "done": "実施", "cancelled": "中止"}


@dataclass(frozen=True)
class OutputPayload:
    data: bytes
    mime: str
    headers: tuple[tuple[str, str], ...] = ()


def _clean(body):
    if not isinstance(body, dict):
        raise records.InvalidFields(["values"])
    bad = records.unknown_fields(body, ("report", "format", "fieldset", "scope", "encoding", "actor"))
    report = body.get("report")
    spec = REPORTS.get(report)
    if spec is None:
        raise ValueError("output_unknown")
    fmt = body.get("format")
    if fmt not in spec["formats"]:
        bad.append("format")
    fieldset = body.get("fieldset") or "standard"
    if fieldset not in spec["fieldsets"]:
        bad.append("fieldset")
    scope = body.get("scope")
    if not isinstance(scope, dict):
        bad.append("scope")
        scope = {}
    elif records.unknown_fields(scope, ("date", "staff_id")):
        bad.append("scope")
    day = scope.get("date") or homecare_visits.site_today()
    if not records.calendar_date(day):
        bad.append("scope")
    staff_id = scope.get("staff_id")
    if staff_id in (None, ""):
        staff_id = None
    else:
        try:
            staff_id = records.record_id(staff_id)
        except ValueError:
            bad.append("scope")
            staff_id = None
    encoding = body.get("encoding") or "utf-8-sig"
    if encoding not in ("utf-8-sig", "cp932"):
        bad.append("encoding")
    if bad:
        raise records.InvalidFields(bad)
    return report, fmt, fieldset, {"date": day, "staff_id": staff_id}, encoding


def _daily_rows(db, registry, scope):
    params = [scope["date"]]
    staff = ""
    if scope["staff_id"] is not None:
        staff = "AND v.staff_id=?"
        params.append(scope["staff_id"])
    found = [dict(row) for row in db.execute(
            "SELECT v.*, p.name AS patient_name, p.address, p.residence, p.phone, p.preferred_contact, p.contact_phone, "
            "s.name AS staff_name FROM visits v JOIN patients p USING(patient_id) "
            "LEFT JOIN staff s ON v.staff_id=s.staff_id "
            "WHERE v.visit_date=? " + staff +
            " ORDER BY v.start_time IS NULL,v.start_time,p.kana,p.name,v.visit_id", params)]
    residencies = homecare_facilities.residencies_on(db, [row["patient_id"] for row in found], scope["date"])
    keypersons = homecare_keypersons.first_of(db, [row["patient_id"] for row in found])
    rows = []
    for row in found:
        place = (residencies.get(row["patient_id"]) or {}).get("label") or row["residence"]
        base = [row["start_time"] or "時刻未定", row["patient_name"], registry.visit_kinds.get(row["kind"], row["kind"]),
                STATUSES[row["status"]], row["staff_name"] or "未定", place]
        keyperson = keypersons.get(row["patient_id"], {})
        rows.append({"standard": base, "address": [*base, row["address"]],
                     "contact": [*base, row["phone"], CONTACTS.get(row["preferred_contact"], row["preferred_contact"]),
                                 row["contact_phone"], " ".join(part for part in (keyperson.get("name", ""), keyperson.get("phone", "")) if part)]})
    return rows


def _safe(value):
    """A CSV cell that a spreadsheet will not run as a formula; a plain +-prefixed phone number stays as entered."""
    text = "" if value is None else str(value)
    if _PHONE.fullmatch(text):
        return text
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def _csv(rows, columns, fieldset, encoding):
    text = io.StringIO(newline="")
    writer = csv.writer(text, lineterminator="\r\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_safe(value) for value in row[fieldset]])
    data = text.getvalue()
    try:
        return data.encode(encoding, errors="strict")
    except UnicodeEncodeError as exc:
        raise ValueError("output_unencodable") from exc


def record_output(db, actor, report, scope, fmt, fieldset, row_count):
    """One append-only output event inside a caller's transaction, returning its ``output_id``; modules use this
    for their own outputs."""
    if not db.in_transaction:
        raise RuntimeError("output record outside transaction")
    records.require_actor(db, actor)
    return db.execute("INSERT INTO output_events(at,actor_staff_id,report,scope_json,format,fieldset,row_count) "
                      "VALUES(?,?,?,?,?,?,?)",
                      (time.time(), actor, report, json.dumps(scope, ensure_ascii=False, separators=(",", ":")),
                       fmt, fieldset, row_count)).lastrowid


def output(db, registry, body, *, actor):
    """One registered report after writing its output record: CSV bytes, or the rows the screen prints."""
    report, fmt, fieldset, scope, encoding = _clean(body)
    columns = FIELDSETS[fieldset]
    title = REPORTS[report]["label"]
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        rows = _daily_rows(db, registry, scope)
        if fmt == "csv":
            data = _csv(rows, columns, fieldset, encoding)
            mime = "text/csv; charset=" + ("utf-8" if encoding == "utf-8-sig" else "shift_jis")
            answer = OutputPayload(data, mime, (("Content-Disposition", f"attachment; filename=\"{report}-{scope['date']}.csv\""),))
        else:
            answer = {"title": title, "date": scope["date"], "columns": list(columns),
                      "rows": [["" if value is None else str(value) for value in row[fieldset]] for row in rows],
                      "count": len(rows)}
        db.execute("INSERT INTO output_events(at,actor_staff_id,report,scope_json,format,fieldset,row_count) "
                   "VALUES(?,?,?,?,?,?,?)",
                   (time.time(), actor, report, json.dumps(scope, ensure_ascii=False, separators=(",", ":")),
                    fmt, fieldset, len(rows)))
    return answer

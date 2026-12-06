"""Registered home-care reports, their output audit, print HTML and CSV rendering."""
from __future__ import annotations

import csv
from dataclasses import dataclass
import html
import io
import json
import time

import homecare_records as records
import homecare_store
import homecare_visits

FIELDSETS = {
    "standard": ("時刻", "患者", "種類", "状態", "担当", "施設・部屋"),
    "address": ("時刻", "患者", "種類", "状態", "担当", "施設・部屋", "住所"),
    "contact": ("時刻", "患者", "種類", "状態", "担当", "施設・部屋", "電話", "キーパーソン"),
}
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
    params = [scope["date"], scope["date"], scope["date"]]
    staff = ""
    if scope["staff_id"] is not None:
        staff = "AND v.staff_id=?"
        params.append(scope["staff_id"])
    rows = []
    for row in db.execute(
            "SELECT v.*, p.name AS patient_name, p.address, p.residence, p.phone, p.keyperson_name, p.keyperson_phone, "
            "s.name AS staff_name, f.name AS facility_name, u.name AS unit_name, r.room_label "
            "FROM visits v JOIN patients p USING(patient_id) "
            "LEFT JOIN staff s ON v.staff_id=s.staff_id "
            "LEFT JOIN patient_residencies r ON r.patient_id=p.patient_id "
            "AND r.started_on<=? AND (r.ended_on IS NULL OR r.ended_on>=?) "
            "LEFT JOIN facilities f ON r.facility_id=f.facility_id LEFT JOIN facility_units u ON r.unit_id=u.unit_id "
            "WHERE v.visit_date=? " + staff +
            " ORDER BY v.start_time IS NULL,v.start_time,p.kana,p.name,v.visit_id", params):
        place = " / ".join(part for part in (row["facility_name"], row["unit_name"], row["room_label"]) if part) or row["residence"]
        base = [row["start_time"] or "時刻未定", row["patient_name"], registry.visit_kinds.get(row["kind"], row["kind"]),
                STATUSES[row["status"]], row["staff_name"] or "未定", place]
        rows.append({"standard": base, "address": [*base, row["address"]],
                     "contact": [*base, row["phone"], " ".join(part for part in (row["keyperson_name"], row["keyperson_phone"]) if part)]})
    return rows


def _safe(value):
    text = "" if value is None else str(value)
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


def _print_html(rows, columns, fieldset, title, scope):
    body = "".join("<tr>" + "".join(f"<td>{html.escape(str(value))}</td>" for value in row[fieldset]) + "</tr>"
                   for row in rows)
    head = "".join(f"<th>{html.escape(column)}</th>" for column in columns)
    page = f"""<!doctype html><html lang="ja"><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<link rel="stylesheet" href="/homecare.css"></head><body class="output-page">
<main><h1>{html.escape(title)}</h1><p class="hc-quiet">{html.escape(scope['date'])}・{len(rows)}件</p>
<table class="output-table"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>
<p class="hc-quiet print-help">ブラウザの印刷機能から印刷してください。</p></main></body></html>"""
    return page.encode()


def output(db, registry, body, *, actor):
    """Render one registered report after writing its output audit; unknown reports and field sets are refused."""
    report, fmt, fieldset, scope, encoding = _clean(body)
    columns = FIELDSETS[fieldset]
    title = REPORTS[report]["label"]
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        rows = _daily_rows(db, registry, scope)
        if fmt == "csv":
            data = _csv(rows, columns, fieldset, encoding)
            mime = "text/csv; charset=" + ("utf-8" if encoding == "utf-8-sig" else "shift_jis")
            headers = (("Content-Disposition", f"attachment; filename=\"{report}-{scope['date']}.csv\""),)
        else:
            data, mime, headers = _print_html(rows, columns, fieldset, title, scope), "text/html; charset=utf-8", ()
        db.execute("INSERT INTO output_events(at,actor_staff_id,report,scope_json,format,fieldset,row_count) "
                   "VALUES(?,?,?,?,?,?,?)",
                   (time.time(), actor, report, json.dumps(scope, ensure_ascii=False, separators=(",", ":")),
                    fmt, fieldset, len(rows)))
    return OutputPayload(data, mime, headers)

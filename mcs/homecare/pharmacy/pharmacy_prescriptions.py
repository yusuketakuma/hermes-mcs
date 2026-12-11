"""The pharmacy module's prescription history: a prescription and its drug lines, versioned and audited."""
from __future__ import annotations

import json
import re
import time

from homecare_records import InvalidFields, calendar_date, get, require_actor, text_field, unknown_fields
from homecare_store import Conflict, audit, transaction
import pharmacy_sources as sources
import pharmacy_staff

FIELDS = ("patient_id", "issued_on", "institution", "department", "prescriber", "note", "lines")
# Why a prescription was voided; `other` always carries its reason in the note.
VOID_KINDS = {"wrong_patient": "患者の取り違え", "entry_error": "入力の誤り", "reissued": "出し直しで不要",
              "duplicate": "二重の登録", "other": "その他"}
# Reads that feed calculations (expected dates, notices, differences, the visit sheet) filter with this one condition.
EFFECTIVE = "voided_at IS NULL"
LINE_FIELDS = ("drug_name", "code_system", "drug_code", "dose", "usage", "days", "started_on", "ended_on",
               "line_kind", "timings", "per_day", "daily_quantity", "quantity_unit", "interval_days", "usage_read")
MAX_LINES = 30
_CODE = re.compile(r"^[0-9A-Za-z]{1,20}$")
_SYSTEM = re.compile(r"^[a-z][a-z0-9_]{0,19}$")


def _clean(db, values):
    bad = unknown_fields(values, FIELDS)
    row = {"institution": text_field(values, bad, "institution", 100),
           "department": text_field(values, bad, "department", 60),
           "prescriber": text_field(values, bad, "prescriber", 60), "note": text_field(values, bad, "note", 500)}
    row["patient_id"] = values.get("patient_id")
    if type(row["patient_id"]) is not int or db.execute(
            "SELECT 1 FROM patients WHERE patient_id=?", (row["patient_id"],)).fetchone() is None:
        bad.append("patient_id")
    row["issued_on"] = values.get("issued_on")
    if not calendar_date(row["issued_on"]):
        bad.append("issued_on")
    lines = values.get("lines", [])
    cleaned = []
    if not isinstance(lines, list) or not 1 <= len(lines) <= MAX_LINES:
        bad.append("lines")
        lines = []
    for index, line in enumerate(lines, 1):
        cleaned.append(_clean_line(line, bad, f"lines.{index}"))
    if bad:
        raise InvalidFields(bad)
    return row, cleaned


def _clean_line(line, bad, where):
    if not isinstance(line, dict) or any(key not in LINE_FIELDS for key in line):
        bad.append(where)
        return {}
    errors = []
    row = {"drug_name": text_field(line, errors, "drug_name", 100, required=True),
           "dose": text_field(line, errors, "dose", 60), "usage": text_field(line, errors, "usage", 100)}
    system, code = line.get("code_system") or None, line.get("drug_code") or None
    # A master code is kept with the system it belongs to, or not at all.
    if (system is None) != (code is None) or system is not None and (
            not isinstance(system, str) or not _SYSTEM.fullmatch(system) or not isinstance(code, str)
            or not _CODE.fullmatch(code)):
        errors.append("drug_code")
    row["code_system"], row["drug_code"] = system, code
    row["days"] = line.get("days")
    if row["days"] is not None and (type(row["days"]) is not int or not 1 <= row["days"] <= 365):
        errors.append("days")
    for field in ("started_on", "ended_on"):
        row[field] = line.get(field) or None
        if row[field] is not None and not calendar_date(row[field]):
            errors.append(field)
    if row["started_on"] is not None and row["ended_on"] is not None and row["ended_on"] < row["started_on"]:
        errors.extend(("started_on", "ended_on"))
    import pharmacy_usage as _usage
    kind = line.get("line_kind") or ""
    if kind and kind not in _usage.LINE_KINDS:
        errors.append("line_kind")
    row["line_kind"] = kind if kind in _usage.LINE_KINDS else ""
    timings = line.get("timings", [])
    if not isinstance(timings, list) or any(timing not in _usage.TIMING_WORDS for timing in timings):
        errors.append("timings")
        timings = []
    row["timings"] = json.dumps(sorted({timing for timing in timings if timing in _usage.TIMING_WORDS}), ensure_ascii=False)
    row["per_day"] = line.get("per_day")
    if row["per_day"] is not None and (type(row["per_day"]) is not int or not 1 <= row["per_day"] <= 24):
        errors.append("per_day")
    row["daily_quantity"] = line.get("daily_quantity")
    if row["daily_quantity"] is not None:
        if isinstance(row["daily_quantity"], bool) or not isinstance(row["daily_quantity"], (int, float)) or row["daily_quantity"] <= 0:
            errors.append("daily_quantity")
        else:
            row["daily_quantity"] = float(row["daily_quantity"])
    row["quantity_unit"] = text_field(line, errors, "quantity_unit", 10)
    if row["daily_quantity"] is not None and not row["quantity_unit"]:
        errors.append("quantity_unit")
    row["interval_days"] = line.get("interval_days")
    if row["interval_days"] is not None and (type(row["interval_days"]) is not int or not 1 <= row["interval_days"] <= 31):
        errors.append("interval_days")
    usage_read = line.get("usage_read") or ""
    if usage_read and usage_read not in ("manual", "rule"):
        errors.append("usage_read")
    # Any structured value is a person's save: without the mark the read never happened on this row.
    row["usage_read"] = usage_read if usage_read in ("manual", "rule") else ""
    bad.extend(f"{where}.{field}" for field in errors)
    return row


def _line(row):
    return {**dict(row), "timings": json.loads(row["timings"] or "[]")}


def period_end(started_on, days):
    """The last day of a dosing period: start + days - 1 (the first day is the start itself). None without both."""
    if not started_on or type(days) is not int or days < 1:
        return None
    import datetime
    return (datetime.date.fromisoformat(started_on) + datetime.timedelta(days=days - 1)).isoformat()


def _with_lines(db, rows):
    """Prescription rows with their lines, read in one query for all of them."""
    rows = [dict(row) for row in rows]
    lines = {row["prescription_id"]: [] for row in rows}
    if lines:
        for line in db.execute(
                f"SELECT prescription_id,{','.join(LINE_FIELDS)} FROM pharmacy_prescription_lines "
                f"WHERE prescription_id IN ({','.join('?' * len(lines))}) ORDER BY prescription_id, position",
                tuple(lines)):
            lines[line["prescription_id"]].append({field: value for field, value in _line(line).items()
                                                   if field != "prescription_id"})
    return [{**row, "lines": lines[row["prescription_id"]]} for row in rows]


def prescription(db, prescription_id):
    row = db.execute("SELECT * FROM pharmacy_prescriptions WHERE prescription_id=?", (prescription_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return _with_lines(db, [row])[0]


def _write_lines(db, prescription_id, lines):
    db.execute("DELETE FROM pharmacy_prescription_lines WHERE prescription_id=?", (prescription_id,))
    db.executemany(f"INSERT INTO pharmacy_prescription_lines(prescription_id,position,{','.join(LINE_FIELDS)}) "
                   f"VALUES(?,?,{','.join('?' * len(LINE_FIELDS))})",
                   [(prescription_id, position, *(line[field] for field in LINE_FIELDS))
                    for position, line in enumerate(lines, 1)])


def create_tx(db, values, *, actor):
    """The checked prescription creation inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("prescription write outside transaction")
    if not isinstance(values, dict):
        raise InvalidFields(["values"])
    require_actor(db, actor)
    copied_from = values.get("copied_from")
    row, lines = _clean(db, {key: value for key, value in values.items() if key != "copied_from"})
    if copied_from is not None:
        if type(copied_from) is not int:
            raise InvalidFields(["copied_from"])
        origin = prescription(db, copied_from)
        if origin["patient_id"] != row["patient_id"]:
            # Across patients only a wrong-patient void's re-entry, never a quiet move.
            if origin["voided_at"] is None or origin["void_kind"] != "wrong_patient":
                raise ValueError("copy_not_allowed")
    now = time.time()
    source_id = sources.link_or_create_tx(db, row["institution"], row["department"])
    prescription_id = db.execute(
        f"INSERT INTO pharmacy_prescriptions({','.join(row)},source_id,copied_from,created_at,updated_at) VALUES"
        f"({','.join('?' * len(row))},?,?,?,?)", (*row.values(), source_id, copied_from, now, now)).lastrowid
    _write_lines(db, prescription_id, lines)
    created = prescription(db, prescription_id)
    audit(db, actor, "pharmacy.prescription.create", prescription_id, None, created)
    return created


def create(db, values, *, actor):
    with transaction(db):
        return create_tx(db, values, actor=actor)


def update_tx(db, prescription_id, values, *, expected_version, actor):
    """The checked prescription replacement inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("prescription write outside transaction")
    # A prescription stays with the patient it was recorded for.
    if not isinstance(values, dict) or type(expected_version) is not int or "patient_id" in values or "copied_from" in values:
        raise InvalidFields(["values"])
    require_actor(db, actor)
    before = prescription(db, prescription_id)
    if before["voided_at"] is not None:
        raise ValueError("prescription_voided")  # restore it first; a voided prescription is not edited
    if before["version"] != expected_version:
        raise Conflict("version_conflict")
    row, lines = _clean(db, {field: before[field] for field in FIELDS} | values)
    source_id = sources.link_or_create_tx(db, row["institution"], row["department"])
    db.execute(f"UPDATE pharmacy_prescriptions SET {','.join(f'{field}=?' for field in row)},source_id=?,"
               "version=version+1,updated_at=? WHERE prescription_id=? AND version=?",
               (*row.values(), source_id, time.time(), prescription_id, expected_version))
    _write_lines(db, prescription_id, lines)
    periods = ("started_on", "ended_on", "days")
    if [[line[field] for field in periods] for line in before["lines"]] != [[line[field] for field in periods] for line in lines]:
        # A pharmacist's confirmation covers the periods they saw; changed periods need it again.
        db.execute("UPDATE pharmacy_prescriptions SET period_confirmed_by=NULL, period_confirmed_at=NULL "
                   "WHERE prescription_id=?", (prescription_id,))
    after = prescription(db, prescription_id)
    audit(db, actor, "pharmacy.prescription.update", prescription_id, before, after)
    return after


def update(db, prescription_id, values, *, expected_version, actor):
    """Replace a prescription's fields and lines; it stays with the patient it was recorded for."""
    with transaction(db):
        return update_tx(db, prescription_id, values, expected_version=expected_version, actor=actor)


def for_patient(db, patient_id, *, limit=20, offset=0):
    """A patient's prescriptions, newest first, with their lines."""
    get(db, "patient", patient_id)
    return _with_lines(db, db.execute(
        "SELECT * FROM pharmacy_prescriptions WHERE patient_id=? "
        "ORDER BY issued_on DESC, prescription_id DESC LIMIT ? OFFSET ?", (patient_id, limit, offset)))


def effective_for_patient(db, patient_id, *, limit=20, offset=0):
    """A patient's prescriptions that count: the voided ones are left out everywhere calculations happen."""
    get(db, "patient", patient_id)
    return _with_lines(db, db.execute(
        f"SELECT * FROM pharmacy_prescriptions WHERE patient_id=? AND {EFFECTIVE} "
        "ORDER BY issued_on DESC, prescription_id DESC LIMIT ? OFFSET ?", (patient_id, limit, offset)))


def void_tx(db, prescription_id, kind, note, *, superseded_by=None, expected_version, actor):
    """The checked void inside a caller's transaction; the row and its history stay."""
    if not db.in_transaction:
        raise RuntimeError("prescription write outside transaction")
    bad = []
    if kind not in VOID_KINDS:
        bad.append("kind")
    note = text_field({"note": note}, bad, "note", 200)
    if kind == "other" and not note:
        bad.append("note")
    if type(expected_version) is not int:
        bad.append("expected_version")
    if bad:
        raise InvalidFields(bad)
    require_actor(db, actor)
    before = prescription(db, prescription_id)
    if before["voided_at"] is not None:
        raise ValueError("prescription_voided")
    if before["version"] != expected_version:
        raise Conflict("version_conflict")
    if superseded_by is not None:
        if type(superseded_by) is not int or superseded_by == prescription_id:
            raise InvalidFields(["superseded_by"])
        other = prescription(db, superseded_by)
        if other["patient_id"] != before["patient_id"] or other["voided_at"] is not None:
            raise InvalidFields(["superseded_by"])
    db.execute("UPDATE pharmacy_prescriptions SET voided_at=?,voided_by=?,void_kind=?,void_note=?,superseded_by=?,"
               "version=version+1,updated_at=? WHERE prescription_id=? AND version=?",
               (time.time(), actor, kind, note, superseded_by, time.time(), prescription_id, expected_version))
    after = prescription(db, prescription_id)
    audit(db, actor, "pharmacy.prescription.void", prescription_id, before, after)
    return after


def void(db, prescription_id, kind, note, *, superseded_by=None, expected_version, actor):
    """Void a mistaken or superseded prescription: it leaves every calculation but stays readable in the history."""
    with transaction(db):
        return void_tx(db, prescription_id, kind, note, superseded_by=superseded_by,
                       expected_version=expected_version, actor=actor)


def restore_tx(db, prescription_id, note, *, expected_version, actor):
    """The checked undo of a void inside a caller's transaction; nothing is deleted either way."""
    if not db.in_transaction:
        raise RuntimeError("prescription write outside transaction")
    bad = []
    note = text_field({"note": note}, bad, "note", 200)
    if not note:
        bad.append("note")
    if type(expected_version) is not int:
        bad.append("expected_version")
    if bad:
        raise InvalidFields(bad)
    require_actor(db, actor)
    before = prescription(db, prescription_id)
    if before["voided_at"] is None:
        raise Conflict("not_voided")  # restored already (perhaps by someone else): a state conflict
    if before["version"] != expected_version:
        raise Conflict("version_conflict")
    db.execute("UPDATE pharmacy_prescriptions SET voided_at=NULL,voided_by=NULL,void_kind=NULL,void_note='',"
               "superseded_by=NULL,version=version+1,updated_at=? WHERE prescription_id=? AND version=?",
               (time.time(), prescription_id, expected_version))
    after = prescription(db, prescription_id)
    audit(db, actor, "pharmacy.prescription.restore", prescription_id, before, after)
    return after


def restore(db, prescription_id, note, *, expected_version, actor):
    """Undo a void that was itself a mistake; the prescription counts again."""
    with transaction(db):
        return restore_tx(db, prescription_id, note, expected_version=expected_version, actor=actor)


def confirm_periods_tx(db, prescription_id, *, expected_version, actor, registry):
    """The checked period confirmation inside a caller's transaction; pharmacists only, office staff stop at drafts.

    The version is the one the pharmacist looked at, so periods edited since then are never confirmed unseen."""
    if not db.in_transaction:
        raise RuntimeError("prescription write outside transaction")
    if type(expected_version) is not int:
        raise InvalidFields(["expected_version"])
    pharmacy_staff.require_pharmacist(db, actor, registry)
    before = prescription(db, prescription_id)
    if before["voided_at"] is not None:
        raise ValueError("prescription_voided")
    if before["version"] != expected_version:
        raise Conflict("version_conflict")
    missing = [f"lines.{index}.started_on" for index, line in enumerate(before["lines"], 1) if not line["started_on"]]
    if missing:
        raise InvalidFields(missing)
    now = time.time()
    db.execute("UPDATE pharmacy_prescriptions SET period_confirmed_by=?, period_confirmed_at=?, version=version+1, "
               "updated_at=? WHERE prescription_id=? AND version=?", (actor, now, now, prescription_id, expected_version))
    after = prescription(db, prescription_id)
    audit(db, actor, "pharmacy.prescription.confirm-periods", prescription_id, before, after)
    return after


def confirm_periods(db, prescription_id, *, expected_version, actor, registry):
    """Confirm the dosing periods of one prescription as checked by a pharmacist."""
    with transaction(db):
        return confirm_periods_tx(db, prescription_id, expected_version=expected_version, actor=actor, registry=registry)

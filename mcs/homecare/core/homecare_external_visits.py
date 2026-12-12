"""他の事業所の訪問の予定（#643）。往診・訪問看護・デイサービス/ショートステイ・ヘルパーの4種類から始める。

変更の候補は #652 が出す。このモジュールは持ち方と人の入力まで。読取りは入居者に施設の行を既定で載せる。
"""
import time

import homecare_records as records
import homecare_series as series
from homecare_store import Conflict, audit

KINDS = {"house_call": "往診", "nursing": "訪問看護", "daycare": "デイサービス・ショートステイ", "helper": "ヘルパー"}
RULES = {"": "1回だけ", "weekly": "毎週", "biweekly": "隔週", "monthly": "月1"}
SOURCES = {"manual": "人の入力", "candidate": "候補の採用"}


def _clean(values):
    bad = []
    patient_id, facility_id = values.get("patient_id"), values.get("facility_id")
    if (patient_id is None) == (facility_id is None):
        bad.append("patient_id")
    kind = values.get("kind")
    if kind not in KINDS:
        bad.append("kind")
    rule = values.get("rule") or ""
    if rule not in RULES:
        bad.append("rule")
    weekday = values.get("weekday")
    if rule and (type(weekday) is not int or not 0 <= weekday <= 6):
        bad.append("weekday")
    if not rule and weekday is not None:
        bad.append("weekday")
    import re
    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    start_date = values.get("start_date") or ""
    if not date_re.match(start_date):
        bad.append("start_date")
    end_date = values.get("end_date") or ""
    if end_date and (not date_re.match(end_date) or end_date < start_date):
        bad.append("end_date")
    clock = re.compile(r"^[0-2][0-9]:[0-5][0-9]$")
    start_time, end_time = values.get("start_time") or "", values.get("end_time") or ""
    for value, field in ((start_time, "start_time"), (end_time, "end_time")):
        if value and not clock.match(value):
            bad.append(field)
    note = values.get("note") or ""
    if len(note) > 200:
        bad.append("note")
    source = values.get("source") or "manual"
    if source not in SOURCES:
        bad.append("source")
    if bad:
        raise records.InvalidFields(sorted(set(bad)))
    return {"patient_id": patient_id, "facility_id": facility_id,
            "organization_id": values.get("organization_id"), "kind": kind, "rule": rule,
            "weekday": weekday if rule else None, "start_date": start_date, "end_date": end_date,
            "start_time": start_time, "end_time": end_time, "note": note, "source": source}


def create_tx(db, values, *, actor):
    row = _clean(values)
    db.execute(
        "INSERT INTO external_visits(patient_id,facility_id,organization_id,kind,rule,weekday,start_date,end_date,"
        "start_time,end_time,note,source,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (row["patient_id"], row["facility_id"], row["organization_id"], row["kind"], row["rule"], row["weekday"],
         row["start_date"], row["end_date"], row["start_time"], row["end_time"], row["note"], row["source"],
         time.time()))
    created = db.execute("SELECT * FROM external_visits WHERE external_id=last_insert_rowid()").fetchone()
    audit(db, actor, "external_visit.create", created["external_id"], None,
          {"kind": row["kind"], "start_date": row["start_date"], "rule": row["rule"]})
    return dict(created)


def update_tx(db, external_id, values, *, expected_version, actor):
    before = db.execute("SELECT * FROM external_visits WHERE external_id=?", (external_id,)).fetchone()
    if before is None:
        raise ValueError("not_found")
    if expected_version != before["version"]:
        raise Conflict("version_conflict")
    row = _clean({**dict(before), **values})
    db.execute(
        "UPDATE external_visits SET patient_id=?,facility_id=?,organization_id=?,kind=?,rule=?,weekday=?,start_date=?,"
        "end_date=?,start_time=?,end_time=?,note=?,source=?,active=?,version=version+1 WHERE external_id=?",
        (row["patient_id"], row["facility_id"], row["organization_id"], row["kind"], row["rule"], row["weekday"],
         row["start_date"], row["end_date"], row["start_time"], row["end_time"], row["note"], row["source"],
         int(values.get("active", before["active"])), external_id))
    # 実施済みの訪問はこの行を変えても書き換わらない。変わるのは先の予定の展開だけ。
    audit(db, actor, "external_visit.update", external_id, None,
          {"kind": row["kind"], "start_date": row["start_date"], "rule": row["rule"]})
    return dict(db.execute("SELECT * FROM external_visits WHERE external_id=?", (external_id,)).fetchone())


def occurrences(row, horizon_days=60, *, today=None):
    """The dates one external visit lands on inside the horizon — the same expansion as the visit series."""
    if not row["active"]:
        return []
    if not row["rule"]:
        return [row["start_date"]]
    return series.expand(row["rule"], row["weekday"], row["start_date"], row["end_date"],
                         horizon_days=horizon_days, today=today)


def of_patient(db, patient_id, *, include_facility=True):
    """The patient's own rows plus, while they live in a facility, that facility's rows (individual rows win).

    A patient's own row of the same kind and organisation is an individual exception and hides the facility's
    row, so the two never double-count."""
    rows = [dict(row) for row in db.execute(
        "SELECT * FROM external_visits WHERE patient_id=? AND active=1 ORDER BY start_date", (patient_id,))]
    own_keys = {(row["kind"], row["organization_id"]) for row in rows}
    if include_facility:
        facility_ids = [r["facility_id"] for r in db.execute(
            "SELECT facility_id FROM patient_residencies WHERE patient_id=? AND (ended_on='' OR ended_on IS NULL)",
            (patient_id,))]
        for facility_id in facility_ids or []:
            for row in db.execute("SELECT * FROM external_visits WHERE facility_id=? AND active=1", (facility_id,)):
                key = (row["kind"], row["organization_id"])
                if key not in own_keys:
                    rows.append({**dict(row), "from_facility": True})
    return rows


def list_all(db, *, active_only=True):
    rows = db.execute("SELECT * FROM external_visits ORDER BY start_date").fetchall()
    return [dict(row) for row in rows if not active_only or row["active"]]

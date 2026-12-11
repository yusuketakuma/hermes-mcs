"""繰り返しの訪問の系列: 規則の展開・生成・例外日・停止。過去の実績は書き換えない。"""
import datetime
import time

import homecare_records as records
import homecare_settings
import homecare_visit_batches as batches
import homecare_visits as visits
from homecare_store import Conflict, audit, transaction

RULES = {"weekly": "毎週", "biweekly": "隔週", "monthly": "月1"}


def expand(rule, weekday, start_date, end_date, *, horizon_days, today=None):
    """The dates a series rule lands on from its start up to ``horizon_days`` after today (or after the start,
    whichever is later), never past ``end_date``.

    Shared shape for #639/#640/#643/#576: rules are weekly (same weekday), biweekly (same weekday
    of alternating weeks, anchored at start_date) or monthly (same day-of-month, moved back to the
    month's last day when the month is shorter — the day never slides into the next month).
    ``today`` is the site's date (Japan) unless given.
    """
    start = datetime.date.fromisoformat(start_date)
    today = datetime.date.fromisoformat(today or visits.site_today())
    horizon_end = max(start, today) + datetime.timedelta(days=horizon_days)
    if end_date:
        horizon_end = min(horizon_end, datetime.date.fromisoformat(end_date))
    days = []
    if rule in ("weekly", "biweekly"):
        step = 7 if rule == "weekly" else 14
        day = start
        while day.weekday() != weekday:
            day += datetime.timedelta(days=1)
        while day <= horizon_end:
            days.append(day.isoformat())
            day += datetime.timedelta(days=step)
    elif rule == "monthly":
        day = start
        while day <= horizon_end:
            days.append(day.isoformat())
            month, year = day.month + 1, day.year
            if month > 12:
                month, year = 1, year + 1
            try:
                day = datetime.date(year, month, min(day.day, 28))
                day = day.replace(day=min(start.day, _days_in(year, month)))
            except ValueError:
                break
    return [d for d in days if d >= start_date]


def _days_in(year, month):
    if month == 12:
        return 31
    return (datetime.date(year, month + 1, 1) - datetime.date(year, month, 1)).days


def _clean(values):
    if not isinstance(values, dict) or records.unknown_fields(values, ("patient_id", "kind", "staff_id", "rule", "weekday",
                                                                       "start_date", "end_date", "start_time", "note", "exceptions")):
        raise records.InvalidFields(["values"])
    rule = values.get("rule")
    weekday = values.get("weekday")
    start = values.get("start_date")
    if rule not in RULES or type(weekday) is not int or not 0 <= weekday <= 6:
        raise records.InvalidFields(["rule", "weekday"])
    if not records.calendar_date(start):
        raise records.InvalidFields(["start_date"])
    end = values.get("end_date", "") or ""
    if end and (not records.calendar_date(end) or end < start):
        raise records.InvalidFields(["end_date"])
    start_time = values.get("start_time", "") or ""
    if start_time and not records.clock_time(start_time):
        raise records.InvalidFields(["start_time"])
    bad = []
    note = records.text_field(values, bad, "note", 200)
    if bad:
        raise records.InvalidFields(bad)
    exceptions = values.get("exceptions") or []
    if not isinstance(exceptions, list) or not all(records.calendar_date(d) for d in exceptions):
        raise records.InvalidFields(["exceptions"])
    return {"rule": rule, "weekday": weekday, "start_date": start, "end_date": end,
            "start_time": start_time, "note": note, "exceptions": sorted(set(exceptions))}


def _check_references(db, registry, patient_id, kind, staff_id):
    """The patient, visit kind and (optional) staff member a series names must exist."""
    if type(patient_id) is not int or not isinstance(kind, str) or kind not in registry.visit_kinds:
        raise records.InvalidFields(["patient_id", "kind"])
    if staff_id is not None and type(staff_id) is not int:
        raise records.InvalidFields(["staff_id"])
    if db.execute("SELECT 1 FROM patients WHERE patient_id=?", (patient_id,)).fetchone() is None:
        raise ValueError("not_found")
    if staff_id is not None and db.execute("SELECT 1 FROM staff WHERE staff_id=?", (staff_id,)).fetchone() is None:
        raise ValueError("not_found")


def of_patient(db, patient_id):
    rows = [dict(row) for row in db.execute(
        "SELECT * FROM visit_series WHERE patient_id=? ORDER BY start_date DESC", (patient_id,))]
    for row in rows:
        row["exceptions"] = [r[0] for r in db.execute(
            "SELECT exception_date FROM visit_series_exceptions WHERE series_id=? ORDER BY exception_date", (row["series_id"],))]
    return rows


def create_tx(db, registry, values, *, actor):
    records.require_actor(db, actor)
    cleaned = _clean(values)
    patient_id, kind, staff_id = values.get("patient_id"), values.get("kind"), values.get("staff_id")
    _check_references(db, registry, patient_id, kind, staff_id)
    cur = db.execute(
        "INSERT INTO visit_series(patient_id,kind,staff_id,rule,weekday,start_date,end_date,start_time,note,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (patient_id, kind, staff_id, cleaned["rule"], cleaned["weekday"], cleaned["start_date"],
         cleaned["end_date"], cleaned["start_time"], cleaned["note"], time.time()))
    series_id = cur.lastrowid
    for day in cleaned["exceptions"]:
        db.execute("INSERT INTO visit_series_exceptions(series_id,exception_date) VALUES(?,?)", (series_id, day))
    audit(db, actor, "series.create", series_id, None,
          {"patient_id": patient_id, "kind": kind, **{k: cleaned[k] for k in ("rule", "weekday", "start_date", "end_date")}})
    return series_id


def update_tx(db, registry, series_id, values, *, expected_version, actor):
    """Edit the rule; future planned visits the series wrote and nobody touched since move with it. Past, done,
    cancelled or hand-edited visits never change (#441 acceptance: 過去実績保護)."""
    records.require_actor(db, actor)
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    row = db.execute("SELECT * FROM visit_series WHERE series_id=?", (series_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    keys = ("patient_id", "kind", "staff_id", "rule", "weekday", "start_date", "end_date", "start_time", "note")
    merged = {**{k: row[k] for k in keys}, **{k: v for k, v in values.items() if v is not None and k in keys + ("exceptions",)}}
    cleaned = _clean({**merged, "exceptions": values.get("exceptions",
                      [r[0] for r in db.execute("SELECT exception_date FROM visit_series_exceptions WHERE series_id=?",
                                                (series_id,))])})
    _check_references(db, registry, row["patient_id"], values.get("kind", row["kind"]),
                      values.get("staff_id", row["staff_id"]))
    before = {key: row[key] for key in ("rule", "weekday", "start_date", "end_date", "start_time", "note", "staff_id", "kind")}
    db.execute("UPDATE visit_series SET rule=?,weekday=?,start_date=?,end_date=?,start_time=?,note=?,staff_id=?,version=version+1 "
               "WHERE series_id=?", (cleaned["rule"], cleaned["weekday"], cleaned["start_date"], cleaned["end_date"],
                                    cleaned["start_time"], cleaned["note"],
                                    values.get("staff_id", row["staff_id"]), series_id))
    if "exceptions" in values:
        db.execute("DELETE FROM visit_series_exceptions WHERE series_id=?", (series_id,))
        for day in cleaned["exceptions"]:
            db.execute("INSERT INTO visit_series_exceptions(series_id,exception_date) VALUES(?,?)", (series_id, day))
    audit(db, actor, "series.update", series_id, before,
          {key: cleaned.get(key) for key in ("rule", "weekday", "start_date", "end_date", "start_time", "note")})
    # move the untouched future planned visits onto the new rule's shape
    today = visits.site_today()
    untouched = db.execute(
        "SELECT visit_id,version FROM visits WHERE series_id=? AND status='planned' AND visit_date>=? AND version=1",
        (series_id, today)).fetchall()
    staff_id = values.get("staff_id", row["staff_id"])
    operations = []
    for visit_row in untouched:
        operations.append({"op": "update", "visit_id": visit_row["visit_id"], "expected_version": 1,
                           "values": {"start_time": cleaned["start_time"], "staff_id": staff_id,
                                      "kind": values.get("kind", row["kind"])}})
    moved = 0
    if operations:
        batches.apply_tx(db, registry, "core.series", operations, actor=actor, source={"series_id": series_id})
        moved = len(operations)
    return {"moved": moved}


def stop_tx(db, registry, series_id, *, expected_version, actor, cancel_future=True):
    """Stop the series; the past stays exactly as it happened. Future planned visits are cancelled
    in one batch unless told otherwise, so stopping never silently leaves orphans."""
    records.require_actor(db, actor)
    row = db.execute("SELECT * FROM visit_series WHERE series_id=?", (series_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    if row["stopped_at"] is not None:
        raise Conflict("already_ended")
    db.execute("UPDATE visit_series SET stopped_at=?,version=version+1 WHERE series_id=?", (time.time(), series_id))
    audit(db, actor, "series.stop", series_id, {"stopped_at": None}, {"stopped_at": time.time()})
    cancelled = 0
    if cancel_future:
        today = visits.site_today()
        future = db.execute(
            "SELECT visit_id,version FROM visits WHERE series_id=? AND status='planned' AND visit_date>=?",
            (series_id, today)).fetchall()
        if future:
            operations = [{"op": "update", "visit_id": v["visit_id"], "expected_version": v["version"],
                           "values": {"status": "cancelled"}} for v in future]
            batches.apply_tx(db, registry, "core.series", operations, actor=actor,
                             source={"series_id": series_id, "stopped": True})
            cancelled = len(operations)
    return {"cancelled": cancelled}


def generate_tx(db, registry, series_id, *, actor, horizon_days=None):
    """Write the series' dates into visits through the batch, skipping exception days and dates already written.

    Absence periods are NOT silently skipped: generation writes every ruled date, and the absence
    feature's own cancel path is what closes them — a skipped generation would leave the absence
    invisible in the day board (owner decision recorded in #441).
    """
    records.require_actor(db, actor)
    row = db.execute("SELECT * FROM visit_series WHERE series_id=?", (series_id,)).fetchone()
    if row is None or row["stopped_at"] is not None:
        raise ValueError("not_found")
    if horizon_days is None:
        horizon_days = homecare_settings.value(db, registry, "core.schedule.generation_horizon_days")
    exceptions = {r[0] for r in db.execute(
        "SELECT exception_date FROM visit_series_exceptions WHERE series_id=?", (series_id,))}
    today = visits.site_today()
    days = [d for d in expand(row["rule"], row["weekday"], row["start_date"], row["end_date"],
                              horizon_days=horizon_days, today=today)
            if d not in exceptions and d >= today]
    existing = {r[0] for r in db.execute(
        "SELECT visit_date FROM visits WHERE series_id=? AND visit_date>=?", (series_id, today))}
    operations = [{"op": "create", "values": {"patient_id": row["patient_id"], "kind": row["kind"],
                                              "staff_id": row["staff_id"], "visit_date": day,
                                              "start_time": row["start_time"], "status": "planned",
                                              "series_id": series_id}}
                  for day in days if day not in existing]
    if not operations:
        return {"created": 0, "batch_id": None}
    result = batches.apply_tx(db, registry, "core.series", operations, actor=actor,
                              source={"series_id": series_id},
                              request_key=None)
    return {"created": len(result["visits"]), "batch_id": result["batch"]["batch_id"]}


def create(db, registry, values, *, actor):
    with transaction(db):
        series_id = create_tx(db, registry, values, actor=actor)
        generation = generate_tx(db, registry, series_id, actor=actor)
    return {"series_id": series_id, **generation}


def update(db, registry, series_id, values, *, expected_version, actor):
    with transaction(db):
        result = update_tx(db, registry, series_id, values, expected_version=expected_version, actor=actor)
        generation = generate_tx(db, registry, series_id, actor=actor)
    return {**result, **generation}


def stop(db, registry, series_id, *, expected_version, actor):
    with transaction(db):
        return stop_tx(db, registry, series_id, expected_version=expected_version, actor=actor)


def generate(db, registry, series_id, *, actor):
    with transaction(db):
        return generate_tx(db, registry, series_id, actor=actor)

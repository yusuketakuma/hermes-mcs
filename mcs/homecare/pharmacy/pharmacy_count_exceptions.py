"""「回数の例外: あり」の期間つきの印: 週2回かつ月8回までの例外のある患者を人が記録する。"""
from homecare_records import InvalidFields, calendar_date, require_actor, text_field, unknown_fields
from homecare_store import Conflict, audit

FIELDS = ("started_on", "ended_on", "note")


def _clean(values):
    if not isinstance(values, dict):
        raise InvalidFields(["values"])
    bad = unknown_fields(values, FIELDS)
    started = values.get("started_on")
    ended = values.get("ended_on") or ""
    if not calendar_date(started):
        bad.append("started_on")
    if ended and not calendar_date(ended):
        bad.append("ended_on")
    if not bad and ended and ended < started:
        bad.append("ended_on")
    note = text_field(values, bad, "note", 200)
    if bad:
        raise InvalidFields(bad)
    return {"started_on": started, "ended_on": ended, "note": note}


def _refuse_overlap(db, patient_id, started_on, ended_on, exclude=None):
    """One patient's periods never cross; an open end reaches indefinitely."""
    if db.execute("SELECT 1 FROM pharmacy_count_exceptions WHERE patient_id=? AND exception_id IS NOT ? "
                  "AND (ended_on='' OR ended_on>=?) AND (?='' OR started_on<=?) LIMIT 1",
                  (patient_id, exclude, started_on, ended_on, ended_on)).fetchone():
        raise InvalidFields(["started_on", "ended_on"])


def _row(db, exception_id):
    row = db.execute("SELECT * FROM pharmacy_count_exceptions WHERE exception_id=?", (exception_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return row


def for_patient(db, patient_id, *, day=None):
    """The exception periods of one patient, newest first; ``day`` narrows to the periods covering it."""
    rows = [dict(row) for row in db.execute(
        "SELECT * FROM pharmacy_count_exceptions WHERE patient_id=? ORDER BY started_on DESC", (patient_id,))]
    if day:
        rows = [row for row in rows if row["started_on"] <= day and (not row["ended_on"] or row["ended_on"] >= day)]
    return rows


def on_day_of(db, patient_ids, day):
    """The patient ids among ``patient_ids`` whose exception covers ``day`` — one read for a whole board."""
    if not patient_ids:
        return set()
    marks = ",".join("?" * len(patient_ids))
    return {row[0] for row in db.execute(
        f"SELECT DISTINCT patient_id FROM pharmacy_count_exceptions WHERE patient_id IN ({marks}) "
        "AND started_on<=? AND (ended_on='' OR ended_on>=?)", (*patient_ids, day, day))}


def create_tx(db, patient_id, values, *, actor):
    require_actor(db, actor)
    cleaned = _clean(values)
    if type(patient_id) is not int or db.execute(
            "SELECT 1 FROM patients WHERE patient_id=?", (patient_id,)).fetchone() is None:
        raise InvalidFields(["patient_id"])
    _refuse_overlap(db, patient_id, cleaned["started_on"], cleaned["ended_on"])
    exception_id = db.execute(
        "INSERT INTO pharmacy_count_exceptions(patient_id,started_on,ended_on,note) VALUES(?,?,?,?)",
        (patient_id, cleaned["started_on"], cleaned["ended_on"], cleaned["note"])).lastrowid
    audit(db, actor, "pharmacy.count_exception.create", exception_id, None, {"patient_id": patient_id, **cleaned})
    return exception_id


def update_tx(db, exception_id, values, *, expected_version, actor):
    require_actor(db, actor)
    if not isinstance(values, dict):
        raise InvalidFields(["values"])
    row = _row(db, exception_id)
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    before = {f: row[f] for f in FIELDS}
    cleaned = _clean({**before, **values})
    _refuse_overlap(db, row["patient_id"], cleaned["started_on"], cleaned["ended_on"], exclude=exception_id)
    db.execute("UPDATE pharmacy_count_exceptions SET started_on=?,ended_on=?,note=?,version=version+1 "
               "WHERE exception_id=?", (cleaned["started_on"], cleaned["ended_on"], cleaned["note"], exception_id))
    audit(db, actor, "pharmacy.count_exception.update", exception_id, before, cleaned)


def end_tx(db, exception_id, ended_on, *, expected_version, actor):
    """Close the period; reopening is a new row, so the history of the flag is never rewritten."""
    require_actor(db, actor)
    row = _row(db, exception_id)
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    if row["ended_on"]:
        raise Conflict("already_ended")
    if not calendar_date(ended_on) or ended_on < row["started_on"]:
        raise InvalidFields(["ended_on"])
    db.execute("UPDATE pharmacy_count_exceptions SET ended_on=?,version=version+1 WHERE exception_id=?",
               (ended_on, exception_id))
    audit(db, actor, "pharmacy.count_exception.end", exception_id, {"ended_on": ""}, {"ended_on": ended_on})

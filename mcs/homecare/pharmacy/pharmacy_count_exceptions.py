"""「回数の例外: あり」の期間つきの印: 週2回かつ月8回までの例外のある患者を人が記録する。"""
import time

from homecare_store import Conflict, audit, transaction

FIELDS = ("started_on", "ended_on", "note")


def _clean(values):
    if not isinstance(values, dict):
        raise ValueError("invalid_fields")
    unknown = set(values) - set(FIELDS)
    if unknown:
        raise ValueError("invalid_fields")
    started = values.get("started_on")
    ended = values.get("ended_on", "")
    note = values.get("note", "")
    if not isinstance(started, str) or len(started) != 10:
        raise ValueError("invalid_fields")
    if not isinstance(ended, str) or (ended and len(ended) != 10):
        raise ValueError("invalid_fields")
    if ended and ended < started:
        raise ValueError("invalid_fields")
    if not isinstance(note, str) or len(note) > 200:
        raise ValueError("invalid_fields")
    return {"started_on": started, "ended_on": ended, "note": note}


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
    cleaned = _clean(values)
    now = time.time()
    cur = db.execute(
        "INSERT INTO pharmacy_count_exceptions(patient_id,started_on,ended_on,note) VALUES(?,?,?,?)",
        (patient_id, cleaned["started_on"], cleaned["ended_on"], cleaned["note"]))
    exception_id = cur.lastrowid
    audit(db, actor, "count_exception.create", exception_id, None,
          {"patient_id": patient_id, **cleaned, "at": now})
    return exception_id


def update_tx(db, exception_id, values, *, expected_version, actor):
    row = db.execute("SELECT * FROM pharmacy_count_exceptions WHERE exception_id=?", (exception_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    cleaned = _clean({**{f: row[f] for f in FIELDS}, **values})
    before = {f: row[f] for f in FIELDS}
    db.execute("UPDATE pharmacy_count_exceptions SET started_on=?,ended_on=?,note=?,version=version+1 "
               "WHERE exception_id=?", (cleaned["started_on"], cleaned["ended_on"], cleaned["note"], exception_id))
    audit(db, actor, "count_exception.update", exception_id, before, cleaned)


def end_tx(db, exception_id, ended_on, *, expected_version, actor):
    """Close the period; reopening is a new row, so the history of the flag is never rewritten."""
    row = db.execute("SELECT * FROM pharmacy_count_exceptions WHERE exception_id=?", (exception_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    if row["version"] != expected_version:
        raise Conflict("version_conflict")
    if row["ended_on"]:
        raise Conflict("already_ended")
    if not isinstance(ended_on, str) or len(ended_on) != 10 or ended_on < row["started_on"]:
        raise ValueError("invalid_fields")
    db.execute("UPDATE pharmacy_count_exceptions SET ended_on=?,version=version+1 WHERE exception_id=?",
               (ended_on, exception_id))
    audit(db, actor, "count_exception.end", exception_id, {"ended_on": ""}, {"ended_on": ended_on})

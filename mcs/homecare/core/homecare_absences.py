"""入院・外泊・短期入所など、訪問を一時的に考え直す期間を患者ごとに記録する。"""
import hashlib
import json
import time

import homecare_records as records
import homecare_store
import homecare_visit_batches as visit_batches

KINDS = ("hospital", "overnight", "short_stay", "pause")
FIELDS = ("patient_id", "kind", "started_on", "ended_on", "note")
EDIT_FIELDS = ("kind", "started_on", "ended_on", "note")
# An open period runs on without end, so it is compared as if it ended on the last day there is.
_OPEN_END = "9999-12-31"


def absence(db, absence_id):
    row = db.execute("SELECT * FROM patient_absences WHERE absence_id=?", (absence_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def _clean(values, bad):
    row = {"kind": values.get("kind"), "started_on": values.get("started_on"),
           "ended_on": values.get("ended_on") or None, "note": records.text_field(values, bad, "note", 200)}
    if row["kind"] not in KINDS:
        bad.append("kind")
    if not records.calendar_date(row["started_on"]):
        bad.append("started_on")
    if row["ended_on"] is not None and (not records.calendar_date(row["ended_on"]) or (
            records.calendar_date(row["started_on"]) and row["ended_on"] < row["started_on"])):
        bad.append("ended_on")
    return row


def _refuse_overlap(db, patient_id, started_on, ended_on, absence_id=None):
    if db.execute("SELECT 1 FROM patient_absences WHERE patient_id=? AND absence_id IS NOT ? AND started_on<=? "
                  "AND coalesce(ended_on,?)>=?",
                  (patient_id, absence_id, ended_on or _OPEN_END, _OPEN_END, started_on)).fetchone():
        raise homecare_store.Conflict("already_absent")


def create(db, values, *, actor):
    """Record one absence period, open or with its last day; two periods of one patient never share a day."""
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    bad = records.unknown_fields(values, FIELDS)
    row = _clean(values, bad)
    try:
        row["patient_id"] = records.record_id(values.get("patient_id"))
    except ValueError:
        bad.append("patient_id")
    if bad:
        raise records.InvalidFields(bad)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        records.get(db, "patient", row["patient_id"])
        _refuse_overlap(db, row["patient_id"], row["started_on"], row["ended_on"])
        absence_id = db.execute(
            "INSERT INTO patient_absences(patient_id,kind,started_on,ended_on,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (row["patient_id"], row["kind"], row["started_on"], row["ended_on"], row["note"], time.time(),
             time.time())).lastrowid
        created = absence(db, absence_id)
        homecare_store.audit(db, actor, "absence.start", row["patient_id"], None, created)
    return created


def update(db, absence_id, values, *, expected_version, actor):
    """Correct an absence's kind, period or note with a version check, still without overlapping another period."""
    if not isinstance(values, dict) or type(expected_version) is not int:
        raise records.InvalidFields(["values"])
    bad = records.unknown_fields(values, EDIT_FIELDS)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = absence(db, absence_id)
        if before["version"] != expected_version:
            raise homecare_store.Conflict("version_conflict")
        row = _clean({field: before[field] for field in EDIT_FIELDS} | values, bad)
        if bad:
            raise records.InvalidFields(bad)
        _refuse_overlap(db, before["patient_id"], row["started_on"], row["ended_on"], absence_id)
        db.execute("UPDATE patient_absences SET kind=?,started_on=?,ended_on=?,note=?,version=version+1,updated_at=? "
                   "WHERE absence_id=? AND version=?",
                   (row["kind"], row["started_on"], row["ended_on"], row["note"], time.time(), absence_id,
                    expected_version))
        after = absence(db, absence_id)
        homecare_store.audit(db, actor, "absence.update", before["patient_id"], before, after)
    return after


def end(db, absence_id, ended_on, *, expected_version, actor):
    """Close an open absence on its last day, never before it started, with a version check."""
    if not records.calendar_date(ended_on):
        raise records.InvalidFields(["ended_on"])
    if type(expected_version) is not int:
        raise records.InvalidFields(["expected_version"])
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = absence(db, absence_id)
        if before["ended_on"] is not None:
            raise ValueError("not_found")
        if before["version"] != expected_version:
            raise homecare_store.Conflict("version_conflict")
        if ended_on < before["started_on"]:
            raise records.InvalidFields(["ended_on"])
        db.execute("UPDATE patient_absences SET ended_on=?,version=version+1,updated_at=? WHERE absence_id=?",
                   (ended_on, time.time(), absence_id))
        after = absence(db, absence_id)
        homecare_store.audit(db, actor, "absence.end", before["patient_id"], before, after)
    return after


def _planned(db, row):
    # The first and the last day both belong to the period; an open period takes every later planned visit.
    return db.execute(
        "SELECT visit_id,version,visit_date FROM visits WHERE patient_id=? AND status='planned' AND visit_date>=? "
        "AND (? IS NULL OR visit_date<=?) ORDER BY visit_date,visit_id",
        (row["patient_id"], row["started_on"], row["ended_on"], row["ended_on"])).fetchall()


def _digest(planned):
    # The previewed visits and their versions: any visit added, cancelled or edited since changes it.
    pairs = [[visit["visit_id"], visit["version"]] for visit in planned]
    return hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode()).hexdigest()


def planned_visits(db, absence_id):
    """What a cancel of one absence would touch now: the number of its planned visits, their first and last day,
    and the ``digest`` of exactly those visits that the cancel must send back."""
    row = absence(db, absence_id)
    planned = _planned(db, row)
    return {"absence": row, "count": len(planned), "open_ended": row["ended_on"] is None,
            "first_date": planned[0]["visit_date"] if planned else None,
            "last_date": planned[-1]["visit_date"] if planned else None, "digest": _digest(planned)}


def cancel_visits(db, registry, absence_id, *, expected_digest, actor):
    """Cancel the still-planned visits of one absence that the preview showed, in one transaction and batches of 200.

    ``expected_digest`` is the preview's ``digest``; when the planned visits changed since, nothing is written
    and ``batch_stale`` asks for a fresh preview."""
    if not isinstance(expected_digest, str) or not expected_digest:
        raise records.InvalidFields(["expected_digest"])
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        row = absence(db, absence_id)
        planned = _planned(db, row)
        if _digest(planned) != expected_digest:
            raise homecare_store.Conflict("batch_stale")
        updated, batch_ids = [], []
        # No request key: each cancel reads the visits planned now, so a repeat finds nothing left to cancel.
        for start in range(0, len(planned), visit_batches.MAX_OPERATIONS):
            operations = [{"op": "update", "visit_id": visit["visit_id"], "values": {"status": "cancelled"},
                           "expected_version": visit["version"]}
                          for visit in planned[start:start + visit_batches.MAX_OPERATIONS]]
            applied = visit_batches.apply_tx(db, registry, "core.absence", operations, actor=actor,
                                             source={"absence_id": absence_id})
            updated += applied["visits"]
            batch_ids.append(applied["batch"]["batch_id"])
    return {"absence": row, "count": len(updated), "visits": updated, "batch_ids": batch_ids}


def for_patient(db, patient_id):
    """A patient's absence periods, current or future first."""
    records.get(db, "patient", patient_id)
    return [dict(row) for row in db.execute(
        "SELECT * FROM patient_absences WHERE patient_id=? ORDER BY ended_on IS NOT NULL,started_on DESC,absence_id DESC",
        (patient_id,))]


def active_on(db, day, patient_ids):
    """``patient_id`` to its active absence row on ``day``."""
    ids = list(dict.fromkeys(patient_ids))
    if not ids:
        return {}
    rows = db.execute(
        "SELECT * FROM patient_absences WHERE patient_id IN (%s) AND started_on<=? AND (ended_on IS NULL OR ended_on>=?)"
        % ",".join("?" * len(ids)), (*ids, day, day))
    return {row["patient_id"]: dict(row) for row in rows}

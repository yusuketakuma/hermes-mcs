"""入院・外泊・短期入所など、訪問を一時的に考え直す期間を患者ごとに記録する。"""
import time

import homecare_records as records
import homecare_store

KINDS = ("hospital", "overnight", "short_stay", "pause")
FIELDS = ("patient_id", "kind", "started_on", "note")


def absence(db, absence_id):
    row = db.execute("SELECT * FROM patient_absences WHERE absence_id=?", (absence_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def create(db, values, *, actor):
    """Open one absence for a patient; an already open absence must be ended first."""
    if not isinstance(values, dict):
        raise records.InvalidFields(["values"])
    bad = records.unknown_fields(values, FIELDS)
    row = {"note": records.text_field(values, bad, "note", 200)}
    try:
        row["patient_id"] = records.record_id(values.get("patient_id"))
    except ValueError:
        bad.append("patient_id")
        row["patient_id"] = None
    row["kind"] = values.get("kind")
    if row["kind"] not in KINDS:
        bad.append("kind")
    row["started_on"] = values.get("started_on")
    if not records.calendar_date(row["started_on"]):
        bad.append("started_on")
    if bad:
        raise records.InvalidFields(bad)
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        records.get(db, "patient", row["patient_id"])
        if db.execute("SELECT 1 FROM patient_absences WHERE patient_id=? AND (ended_on IS NULL OR ended_on>=?)",
                      (row["patient_id"], row["started_on"])).fetchone():
            raise homecare_store.Conflict("already_absent")
        absence_id = db.execute(
            "INSERT INTO patient_absences(patient_id,kind,started_on,note,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (row["patient_id"], row["kind"], row["started_on"], row["note"], time.time(), time.time())).lastrowid
        created = absence(db, absence_id)
        homecare_store.audit(db, actor, "absence.start", row["patient_id"], None, created)
    return created


def end(db, absence_id, ended_on, *, actor):
    """Close an open absence on its last day, never before it started."""
    if not records.calendar_date(ended_on):
        raise records.InvalidFields(["ended_on"])
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        before = absence(db, absence_id)
        if before["ended_on"] is not None:
            raise ValueError("not_found")
        if ended_on < before["started_on"]:
            raise records.InvalidFields(["ended_on"])
        db.execute("UPDATE patient_absences SET ended_on=?,version=version+1,updated_at=? WHERE absence_id=?",
                   (ended_on, time.time(), absence_id))
        after = absence(db, absence_id)
        homecare_store.audit(db, actor, "absence.end", before["patient_id"], before, after)
    return after


def cancel_visits(db, registry, absence_id, *, actor):
    """Cancel every still-planned visit inside one absence in the same transaction, visit by visit in the audit."""
    import homecare_visit_batches as visit_batches
    with homecare_store.transaction(db):
        records.require_actor(db, actor)
        row = absence(db, absence_id)
        planned = db.execute(
            "SELECT visit_id,version FROM visits WHERE patient_id=? AND status='planned' AND visit_date>=? "
            "AND (? IS NULL OR visit_date<=?) ORDER BY visit_date,visit_id",
            (row["patient_id"], row["started_on"], row["ended_on"], row["ended_on"])).fetchall()
        operations = [{"op": "update", "visit_id": visit["visit_id"], "values": {"status": "cancelled"},
                       "expected_version": visit["version"]} for visit in planned]
        if operations:
            applied = visit_batches.apply_tx(db, registry, "core.absence", operations, actor=actor,
                                             source={"absence_id": absence_id},
                                             request_key=f"absence-cancel-visits-{absence_id}")
            updated = applied["visits"]
        else:
            updated = []
    return {"absence": row, "visits": updated}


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

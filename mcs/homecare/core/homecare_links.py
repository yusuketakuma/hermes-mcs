"""Human-confirmed links from home-care patients to their MCS room or a shared facility group room.

The links are kept as an append-only history and shared by every profession module."""
from __future__ import annotations

import time

from mcs_util import search_fold
from homecare_records import get, require_actor
from homecare_store import Conflict, audit, transaction


KINDS = ("patient_room", "facility_group")


def current_rows(db):
    """The active link rows, newest action per patient/project pair."""
    rows = db.execute("""SELECT l.patient_id,l.project_id,l.action,l.kind FROM patient_mcs_links l
        JOIN (SELECT patient_id,project_id,max(link_id) AS link_id FROM patient_mcs_links
              GROUP BY patient_id,project_id) latest USING(link_id)""")
    return [dict(row) for row in rows if row["action"] == "link"]


def current(db):
    """{patient_id: project_id} for every link whose latest row is a link."""
    return {row["patient_id"]: row["project_id"] for row in current_rows(db)}


def link_of(db, patient_id):
    """The patient's active link row (``project_id``, ``kind``), or None."""
    return next((row for row in current_rows(db) if row["patient_id"] == patient_id), None)


def project_of(db, patient_id):
    return current(db).get(patient_id)


def patients_of(db, project_id, *, kind=None):
    """Ledger patients currently linked to one MCS room; a facility group room may have several."""
    return sorted(row["patient_id"] for row in current_rows(db)
                  if row["project_id"] == project_id and (kind is None or row["kind"] == kind))


def residents_of(db, project_id):
    """Residents linked to a facility group room."""
    return patients_of(db, project_id, kind="facility_group")


def patient_of(db, project_id):
    """The one patient whose own room this is; a facility group room never names a person, even with one resident."""
    patients = patients_of(db, project_id, kind="patient_room")
    return patients[0] if len(patients) == 1 else None


def link_tx(db, patient_id, project_id, *, actor, reason="", kind="patient_room"):
    """The checked patient-MCS link inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("link write outside transaction")
    _check(project_id, reason)
    require_actor(db, actor)
    get(db, "patient", patient_id)
    if kind not in KINDS:
        raise ValueError("bad_request")
    rows = current_rows(db)
    if any(row["patient_id"] == patient_id for row in rows):
        raise Conflict("already_linked")
    same_project = [row for row in rows if row["project_id"] == project_id]
    if kind == "patient_room" and same_project or kind == "facility_group" and any(row["kind"] != "facility_group" for row in same_project):
        raise Conflict("already_linked")
    _record(db, patient_id, project_id, "link", actor, reason, kind)


def link(db, patient_id, project_id, *, actor, reason="", kind="patient_room"):
    """Link a patient to their own room, or a resident to a facility group room after a person confirms it."""
    with transaction(db):
        link_tx(db, patient_id, project_id, actor=actor, reason=reason, kind=kind)


def unlink_tx(db, patient_id, project_id, *, actor, reason=""):
    """The checked patient-MCS unlink inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("link write outside transaction")
    _check(project_id, reason)
    require_actor(db, actor)
    active = link_of(db, patient_id)
    if active is None or active["project_id"] != project_id:
        raise Conflict("not_linked")
    _record(db, patient_id, project_id, "unlink", actor, reason, active["kind"])


def unlink(db, patient_id, project_id, *, actor, reason=""):
    with transaction(db):
        unlink_tx(db, patient_id, project_id, actor=actor, reason=reason)


def history(db, patient_id):
    return [dict(row) for row in db.execute(
        "SELECT link_id,project_id,kind,action,reason,actor_staff_id,at FROM patient_mcs_links "
        "WHERE patient_id=? ORDER BY link_id DESC", (patient_id,))]


def _name_key(text):
    # Hiragana and katakana are the same reading for a person to confirm; this broader key still never links by itself.
    folded = search_fold(text)
    return None if folded is None else folded.translate({code: code + 0x60 for code in range(0x3041, 0x3097)})


def candidates(db, patient_id, mcs_patients):
    """MCS patient rooms whose patient name matches after folding; suggestions for a person to confirm.

    A facility group room is never suggested: linking one is a deliberate choice by its ID."""
    patient = get(db, "patient", patient_id)
    names = {key for key in (_name_key(patient["name"]), _name_key(patient["kana"])) if key}
    taken = set(current(db).values())
    return [{"project_id": row["project_id"], "patient_name": row["patient_name"]}
            for row in mcs_patients
            if row["project_id"] not in taken and row.get("patient_name") and row.get("project_type") != "group"
            and _name_key(row["patient_name"]) in names]


def _check(project_id, reason):
    if type(project_id) is not int or project_id <= 0:
        raise ValueError("bad_project")
    if not isinstance(reason, str) or len(reason) > 200:
        raise ValueError("bad_reason")


def _record(db, patient_id, project_id, action, actor, reason, kind):
    cursor = db.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,kind,reason,actor_staff_id,at) "
                        "VALUES(?,?,?,?,?,?,?)", (patient_id, project_id, action, kind, reason.strip(), actor, time.time()))
    audit(db, actor, f"patient.{action}_mcs", patient_id, None,
          {"link_id": cursor.lastrowid, "project_id": project_id, "kind": kind, "reason": reason.strip()})

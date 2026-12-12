"""処方元（医療機関・診療科）を1つの記録にまとめ、表記ゆれで数え方が割れないようにする。"""
from __future__ import annotations

import sqlite3
import time

from homecare_records import InvalidFields, require_actor, text_field
from homecare_store import Conflict, audit, transaction
from mcs_util import search_fold

# Corporate forms and care-of words stripped only when pairing merge candidates; never merged automatically.
STRIP_WORDS = ("医療法人", "一般社団法人", "社団法人", "公益財団法人", "財団法人", "株式会社", "有限会社", "法人")


def fold_of(name, department=""):
    """The key two spellings share when they mean the same source; empty name folds to empty."""
    folded = search_fold(name or "")
    return f"{folded}|{search_fold(department or '')}" if folded else ""


def key_of(db, prescription):
    """The surviving source id of one prescription, following a merge by one hop, or None."""
    source_id = prescription.get("source_id") if isinstance(prescription, dict) else prescription["source_id"]
    if source_id is None:
        return None
    row = db.execute("SELECT merged_into FROM pharmacy_rx_sources WHERE source_id=?", (source_id,)).fetchone()
    return row["merged_into"] or source_id if row else source_id


def get(db, source_id):
    row = db.execute("SELECT * FROM pharmacy_rx_sources WHERE source_id=?", (source_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def link_or_create_tx(db, name, department=""):
    """The source record for this spelling inside a caller's transaction: linked when folded equal, else created."""
    if not db.in_transaction:
        raise RuntimeError("source write outside transaction")
    key = fold_of(name, department)
    if not key:
        return None
    found = db.execute("SELECT source_id, merged_into FROM pharmacy_rx_sources WHERE fold_key=?", (key,)).fetchone()
    if found is not None:
        return found["merged_into"] or found["source_id"]
    now = time.time()
    try:
        return db.execute("INSERT INTO pharmacy_rx_sources(name,department,fold_key,created_at,updated_at) VALUES(?,?,?,?,?)",
                          (name.strip(), (department or "").strip(), key, now, now)).lastrowid
    except sqlite3.IntegrityError:
        # A concurrent write won the unique key; use its row.
        found = db.execute("SELECT source_id, merged_into FROM pharmacy_rx_sources WHERE fold_key=?", (key,)).fetchone()
        return found["merged_into"] or found["source_id"]


def for_office(db):
    """Every source record, unmerged ones first, newest first inside each group."""
    return [dict(row) for row in db.execute(
        "SELECT * FROM pharmacy_rx_sources ORDER BY merged_into IS NOT NULL, source_id DESC")]


def for_patient(db, patient_id):
    """The sources one patient's effective prescriptions used, for picking first in the input."""
    from pharmacy_prescriptions import EFFECTIVE  # deferred: prescriptions imports this module
    return [dict(row) for row in db.execute(
        "SELECT DISTINCT s.* FROM pharmacy_rx_sources s JOIN pharmacy_prescriptions p ON p.source_id=s.source_id "
        f"WHERE p.patient_id=? AND {EFFECTIVE} ORDER BY s.source_id DESC", (patient_id,))]


def candidates(db):
    """Deterministic merge candidates: folded-equal after stripping corporate words, or one folded name inside the other."""
    rows = [row for row in for_office(db) if row["merged_into"] is None]
    pairs = []
    for index, one in enumerate(rows):
        for other in rows[index + 1:]:
            a, b = search_fold(one["name"]), search_fold(other["name"])
            if not a or not b or a == b and one["department"] != other["department"]:
                continue
            stripped_a, stripped_b = a, b
            for word in STRIP_WORDS:
                stripped_a, stripped_b = stripped_a.replace(search_fold(word), ""), stripped_b.replace(search_fold(word), "")
            if a in b or b in a or (stripped_a and stripped_a == stripped_b):
                pairs.append({"from": one, "into": other})
    return pairs


def merge_tx(db, from_id, into_id, note, *, expected_version, actor):
    """The checked merge inside a caller's transaction: only the merged_into mark moves, prescriptions are not rewritten."""
    if not db.in_transaction:
        raise RuntimeError("source write outside transaction")
    bad = []
    note = text_field({"note": note}, bad, "note", 200)
    if not note:
        bad.append("note")
    if type(expected_version) is not int:
        bad.append("expected_version")
    if bad:
        raise InvalidFields(bad)
    require_actor(db, actor)
    if type(from_id) is not int or type(into_id) is not int or from_id == into_id:
        raise InvalidFields(["into"])
    before, target = get(db, from_id), get(db, into_id)
    if before["version"] != expected_version:
        raise Conflict("version_conflict")
    if before["merged_into"] is not None:
        raise ValueError("source_merged")
    if target["merged_into"] is not None:
        raise InvalidFields(["into"])  # no chains: the target must be a surviving record
    db.execute("UPDATE pharmacy_rx_sources SET merged_into=?,version=version+1,updated_at=? WHERE source_id=? AND version=?",
               (into_id, time.time(), from_id, expected_version))
    after = get(db, from_id)
    audit(db, actor, "pharmacy.source.merge", from_id, before, {**after, "note": note, "into": into_id})
    return after


def merge(db, from_id, into_id, note, *, expected_version, actor):
    """Merge two spellings of one source; counting treats them as one until unmerged."""
    with transaction(db):
        return merge_tx(db, from_id, into_id, note, expected_version=expected_version, actor=actor)


def unmerge_tx(db, source_id, note, *, expected_version, actor):
    """The checked undo of a merge inside a caller's transaction."""
    if not db.in_transaction:
        raise RuntimeError("source write outside transaction")
    bad = []
    note = text_field({"note": note}, bad, "note", 200)
    if not note:
        bad.append("note")
    if type(expected_version) is not int:
        bad.append("expected_version")
    if bad:
        raise InvalidFields(bad)
    require_actor(db, actor)
    before = get(db, source_id)
    if before["merged_into"] is None:
        raise ValueError("not_found")
    if before["version"] != expected_version:
        raise Conflict("version_conflict")
    db.execute("UPDATE pharmacy_rx_sources SET merged_into=NULL,version=version+1,updated_at=? WHERE source_id=? AND version=?",
               (time.time(), source_id, expected_version))
    after = get(db, source_id)
    audit(db, actor, "pharmacy.source.unmerge", source_id, before, {**after, "note": note})
    return after


def unmerge(db, source_id, note, *, expected_version, actor):
    """Undo a merge; the two spellings count separately again."""
    with transaction(db):
        return unmerge_tx(db, source_id, note, expected_version=expected_version, actor=actor)


def backfill_tx(db, *, actor):
    """Link every prescription with an institution but no source yet; audited with the count. Reads unchanged either way."""
    if not db.in_transaction:
        raise RuntimeError("source write outside transaction")
    require_actor(db, actor)
    linked = 0
    for row in db.execute("SELECT prescription_id, institution, department FROM pharmacy_prescriptions "
                          "WHERE source_id IS NULL AND institution<>''").fetchall():
        source_id = link_or_create_tx(db, row["institution"], row["department"])
        if source_id is not None:
            db.execute("UPDATE pharmacy_prescriptions SET source_id=? WHERE prescription_id=?", (source_id, row["prescription_id"]))
            linked += 1
    audit(db, actor, "pharmacy.source.backfill", 0, None, {"linked": linked})
    return {"linked": linked}


def backfill(db, *, actor):
    """An office operation: link the prescriptions recorded before sources existed."""
    with transaction(db):
        return backfill_tx(db, actor=actor)

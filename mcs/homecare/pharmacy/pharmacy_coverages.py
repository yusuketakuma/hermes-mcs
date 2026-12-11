"""患者の保険の別（医療・介護）。期間は重ならず、続いているのは1つだけ。未登録は未登録のまま出し、決め込まない。"""
from __future__ import annotations

from homecare_records import InvalidFields, calendar_date, require_actor
from homecare_store import Conflict, audit, transaction

KINDS = {"medical": "医療保険", "care": "介護保険"}
CARE_LEVELS = ("", "要支援1", "要支援2", "要介護1", "要介護2", "要介護3", "要介護4", "要介護5")
METHODS = {"card": "被保険者証", "online": "オンラインの資格確認", "hearing": "本人や家族から聞いた", "facility": "施設からの情報", "other": "その他"}
_LISTED = "coverage_id,patient_id,kind,care_level,started_on,ended_on,cert_valid_until,confirmed_on,confirmed_method,note,version"


def _clean(values):
    bad = []
    row = {}
    row["patient_id"] = values.get("patient_id")
    if type(row["patient_id"]) is not int:
        bad.append("patient_id")
    row["kind"] = values.get("kind")
    if not isinstance(row["kind"], str) or row["kind"] not in KINDS:
        bad.append("kind")
    row["care_level"] = values.get("care_level") or ""
    if not isinstance(row["care_level"], str) or row["care_level"] not in CARE_LEVELS or (row["care_level"] and row.get("kind") == "medical"):
        # A care level belongs to care insurance only.
        bad.append("care_level")
    for field in ("started_on", "confirmed_on"):
        row[field] = values.get(field)
        if not calendar_date(row[field]):
            bad.append(field)
    for field in ("ended_on", "cert_valid_until"):
        row[field] = values.get(field) or ""
        if row[field] and not calendar_date(row[field]):
            bad.append(field)
    if "started_on" not in bad and "ended_on" not in bad and row["ended_on"] and row["ended_on"] < row["started_on"]:
        bad.append("ended_on")
    row["confirmed_method"] = values.get("confirmed_method")
    if not isinstance(row["confirmed_method"], str) or row["confirmed_method"] not in METHODS:
        bad.append("confirmed_method")
    row["note"] = values.get("note") or ""
    if not isinstance(row["note"], str) or len(row["note"]) > 200:
        bad.append("note")
    if bad:
        raise InvalidFields(sorted(set(bad)))
    return row


def _overlap(db, patient_id, started_on, ended_on, exclude=None):
    """Rows whose period crosses the given one; an open end reaches indefinitely."""
    rows = db.execute("SELECT coverage_id,started_on,ended_on FROM pharmacy_patient_coverages WHERE patient_id=?",
                      (patient_id,)).fetchall()
    for row in rows:
        if exclude is not None and row["coverage_id"] == exclude:
            continue
        other_start, other_end = row["started_on"], row["ended_on"] or "9999-12-31"
        end = ended_on or "9999-12-31"
        if other_start <= end and started_on <= other_end:
            return True
    return False


def coverage(db, coverage_id):
    row = db.execute(f"SELECT {_LISTED} FROM pharmacy_patient_coverages WHERE coverage_id=?", (coverage_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return dict(row)


def for_patient(db, patient_id):
    return [dict(row) for row in db.execute(
            f"SELECT {_LISTED} FROM pharmacy_patient_coverages WHERE patient_id=? ORDER BY started_on DESC", (patient_id,))]


def on_day(db, patient_id, day):
    """The insurance covering that day, or None; nothing is assumed when nothing is registered."""
    row = db.execute(
        f"SELECT {_LISTED} FROM pharmacy_patient_coverages WHERE patient_id=? AND started_on<=? "
        "AND (ended_on='' OR ended_on>=?) ORDER BY started_on DESC LIMIT 1", (patient_id, day, day)).fetchone()
    return None if row is None else dict(row)


def on_day_of(db, patient_ids, day):
    return {patient_id: on_day(db, patient_id, day) for patient_id in patient_ids}


def create_tx(db, values, *, actor):
    """The checked write inside a caller's transaction; overlapping or doubling periods are refused."""
    if not db.in_transaction:
        raise RuntimeError("coverage write outside transaction")
    require_actor(db, actor)
    if not isinstance(values, dict):
        raise InvalidFields(["values"])
    row = _clean(values)
    if db.execute("SELECT 1 FROM patients WHERE patient_id=?", (row["patient_id"],)).fetchone() is None:
        raise InvalidFields(["patient_id"])
    if _overlap(db, row["patient_id"], row["started_on"], row["ended_on"]):
        raise ValueError("coverage_overlap")
    coverage_id = db.execute(
        f"INSERT INTO pharmacy_patient_coverages({','.join(row)}) VALUES({','.join('?' * len(row))})",
        tuple(row.values())).lastrowid
    audit(db, actor, "pharmacy.coverage.create", coverage_id, None, {"patient_id": row["patient_id"], "kind": row["kind"]})
    return coverage(db, coverage_id)


def create(db, values, *, actor):
    """Register one coverage period; clerk-level staff may register it."""
    with transaction(db):
        return create_tx(db, values, actor=actor)


def update_tx(db, coverage_id, values, *, expected_version, actor):
    """The checked update inside a caller's transaction; the optimistic-lock version guards it."""
    if not db.in_transaction:
        raise RuntimeError("coverage write outside transaction")
    require_actor(db, actor)
    if not isinstance(values, dict) or type(expected_version) is not int:
        raise InvalidFields(["values"])
    before = coverage(db, coverage_id)
    row = _clean({**before, **{key: value for key, value in values.items() if key != "patient_id"}})
    row["patient_id"] = before["patient_id"]
    if _overlap(db, before["patient_id"], row["started_on"], row["ended_on"], exclude=coverage_id):
        raise ValueError("coverage_overlap")
    changed = db.execute(
        "UPDATE pharmacy_patient_coverages SET kind=?,care_level=?,started_on=?,ended_on=?,cert_valid_until=?,"
        "confirmed_on=?,confirmed_method=?,note=?,version=version+1 "
        "WHERE coverage_id=? AND version=?",
        (row["kind"], row["care_level"], row["started_on"], row["ended_on"], row["cert_valid_until"],
         row["confirmed_on"], row["confirmed_method"], row["note"], coverage_id, expected_version)).rowcount
    if not changed:
        raise Conflict("version_conflict")
    audit(db, actor, "pharmacy.coverage.update", coverage_id, before, row)
    return coverage(db, coverage_id)


def update(db, coverage_id, values, *, expected_version, actor):
    """Correct one coverage period, ending it by setting its end date."""
    with transaction(db):
        return update_tx(db, coverage_id, values, expected_version=expected_version, actor=actor)

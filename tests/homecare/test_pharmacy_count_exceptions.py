"""「回数の例外: あり」の印: 期間つきの記録、版の照合、日をまたぐ読取り — 完全合成。"""
import pytest

import homecare_catalog
import homecare_records
import homecare_store
import pharmacy_count_exceptions as exceptions

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    conn = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield conn
    conn.close()


@pytest.fixture
def patient(db):
    actor = homecare_records.create(db, "staff", {"name": "合成"}, actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    return actor, pid


def test_create_read_and_day_scoping(db, patient):
    actor, pid = patient
    with homecare_store.transaction(db):
        first = exceptions.create_tx(db, pid, {"started_on": "2026-01-01", "ended_on": "", "note": "末期の悪性腫瘍"}, actor=actor)
    rows = exceptions.for_patient(db, pid)
    assert len(rows) == 1 and rows[0]["note"] == "末期の悪性腫瘍"
    assert exceptions.on_day_of(db, [pid], "2026-06-01") == {pid}
    with homecare_store.transaction(db):
        exceptions.end_tx(db, first, "2026-03-31", expected_version=1, actor=actor)
    assert exceptions.on_day_of(db, [pid], "2026-06-01") == set()
    assert exceptions.on_day_of(db, [pid], "2026-02-01") == {pid}
    assert [row["ended_on"] for row in exceptions.for_patient(db, pid)] == ["2026-03-31"]


def test_validation_and_version_conflict(db, patient):
    actor, pid = patient
    with pytest.raises(ValueError, match="invalid_fields"):
        exceptions.create_tx(db, pid, {"started_on": "1/1", "note": ""}, actor=actor)
    with pytest.raises(ValueError, match="invalid_fields"):
        exceptions.create_tx(db, pid, {"started_on": "2026-01-01", "ended_on": "2025-12-31"}, actor=actor)
    with pytest.raises(ValueError, match="invalid_fields"):
        exceptions.create_tx(db, pid, {"started_on": "2026-01-01", "unknown": 1}, actor=actor)
    with homecare_store.transaction(db):
        first = exceptions.create_tx(db, pid, {"started_on": "2026-01-01"}, actor=actor)
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        with homecare_store.transaction(db):
            exceptions.end_tx(db, first, "2026-02-01", expected_version=9, actor=actor)
    with homecare_store.transaction(db):
        exceptions.end_tx(db, first, "2026-02-01", expected_version=1, actor=actor)
    with pytest.raises(homecare_store.Conflict, match="already_ended"):
        with homecare_store.transaction(db):
            exceptions.end_tx(db, first, "2026-03-01", expected_version=2, actor=actor)


def test_end_before_start_is_refused_and_audit_is_written(db, patient):
    actor, pid = patient
    with homecare_store.transaction(db):
        first = exceptions.create_tx(db, pid, {"started_on": "2026-03-01"}, actor=actor)
    with pytest.raises(ValueError, match="invalid_fields"):
        with homecare_store.transaction(db):
            exceptions.end_tx(db, first, "2026-01-01", expected_version=1, actor=actor)
    rows = db.execute("SELECT kind FROM audit_events WHERE entity_id=? AND kind LIKE 'pharmacy.count_exception%'",
                      (first,)).fetchall()
    assert [row["kind"] for row in rows] == ["pharmacy.count_exception.create"]


def test_dates_patient_actor_and_overlap_are_checked(db, patient):
    actor, pid = patient
    for values in ({"started_on": "abcdefghij"}, {"started_on": "2026-02-31"},
                   {"started_on": "2026-01-01", "ended_on": "abcdefghij"}, {"started_on": "2026-01-01", "note": 5}):
        with pytest.raises(homecare_records.InvalidFields):
            with homecare_store.transaction(db):
                exceptions.create_tx(db, pid, values, actor=actor)
    with pytest.raises(homecare_records.InvalidFields, match="invalid_fields"):
        with homecare_store.transaction(db):
            exceptions.create_tx(db, 9999, {"started_on": "2026-01-01"}, actor=actor)
    with pytest.raises(ValueError, match="actor_required"):
        with homecare_store.transaction(db):
            exceptions.create_tx(db, pid, {"started_on": "2026-01-01"}, actor=None)
    with homecare_store.transaction(db):
        closed = exceptions.create_tx(db, pid, {"started_on": "2026-01-01", "ended_on": "2026-03-31"}, actor=actor)
        exceptions.create_tx(db, pid, {"started_on": "2026-06-01"}, actor=actor)
    # crossing an existing period, or a second open one, is refused
    for values in ({"started_on": "2026-03-01", "ended_on": "2026-04-30"}, {"started_on": "2026-07-01"},
                   {"started_on": "2025-12-01"}):
        with pytest.raises(homecare_records.InvalidFields):
            with homecare_store.transaction(db):
                exceptions.create_tx(db, pid, values, actor=actor)
    with pytest.raises(homecare_records.InvalidFields):
        with homecare_store.transaction(db):
            exceptions.update_tx(db, closed, {"ended_on": ""}, expected_version=1, actor=actor)
    with pytest.raises(homecare_records.InvalidFields):
        with homecare_store.transaction(db):
            exceptions.update_tx(db, closed, ["not", "a", "dict"], expected_version=1, actor=actor)
    with pytest.raises(ValueError, match="actor_required"):
        with homecare_store.transaction(db):
            exceptions.end_tx(db, closed, "2026-02-01", expected_version=1, actor=None)
    # the ledger itself keeps one open period per patient
    with pytest.raises(Exception):
        db.execute("INSERT INTO pharmacy_count_exceptions(patient_id,started_on) VALUES(?,?)", (pid, "2027-01-01"))

"""他の事業所の訪問の予定 — 完全合成。"""
import pytest

import homecare_catalog
import homecare_external_visits as external
import homecare_records
import homecare_store
import homecare_visits as visits

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 職員", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def test_biweekly_expansion(world):
    db, actor, pid = world
    with homecare_store.transaction(db):
        row = external.create_tx(db, {"patient_id": pid, "kind": "house_call", "rule": "biweekly", "weekday": 2,
                                      "start_date": "2026-01-07", "end_date": "2026-03-31"}, actor=actor)
    dates = external.occurrences(row, horizon_days=120, today="2026-01-01")
    assert dates[0] == "2026-01-07" and dates[1] == "2026-01-21"
    assert len(dates) == 6  # 1/7, 1/21, 2/4, 2/18, 3/4, 3/18
    assert all(d <= "2026-03-31" for d in dates)


def test_single_date_and_target_xor(world):
    db, actor, pid = world
    with homecare_store.transaction(db):
        row = external.create_tx(db, {"patient_id": pid, "kind": "nursing", "start_date": "2026-01-10"}, actor=actor)
    assert external.occurrences(row) == ["2026-01-10"]
    with pytest.raises(Exception):
        with homecare_store.transaction(db):
            external.create_tx(db, {"patient_id": pid, "facility_id": 1, "kind": "nursing",
                                    "start_date": "2026-01-10"}, actor=actor)


def test_facility_rows_default_to_residents_with_individual_exception(world):
    db, actor, pid = world
    import homecare_facilities as facilities
    facility = facilities.create_facility(db, {"name": "合成施設", "address": "合成市1-1"}, actor=actor)
    fid = facility["facility_id"]
    with homecare_store.transaction(db):
        external.create_tx(db, {"facility_id": fid, "kind": "house_call", "rule": "weekly",
                                               "weekday": 4, "start_date": "2026-01-08"}, actor=actor)
    # 入居していない患者には出ない
    assert external.of_patient(db, pid) == []
    db.execute("INSERT INTO patient_residencies(patient_id,facility_id,started_on) VALUES(?,?,?)",
               (pid, fid, "2026-01-01"))
    rows = external.of_patient(db, pid)
    assert len(rows) == 1 and rows[0].get("from_facility") is True
    # 患者個別の行があると施設の行は隠れる
    with homecare_store.transaction(db):
        external.create_tx(db, {"patient_id": pid, "kind": "house_call", "rule": "weekly", "weekday": 4,
                                "start_date": "2026-01-08"}, actor=actor)
    rows = external.of_patient(db, pid)
    assert len(rows) == 1 and not rows[0].get("from_facility")


def test_update_keeps_done_visits(world):
    db, actor, pid = world
    with homecare_store.transaction(db):
        row = external.create_tx(db, {"patient_id": pid, "kind": "house_call", "start_date": "2026-01-10"}, actor=actor)
    visit = visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.physician_joint",
                                         "visit_date": "2026-01-10", "status": "done"}, actor=actor)
    with homecare_store.transaction(db):
        external.update_tx(db, row["external_id"], {"start_date": "2026-01-17"},
                           expected_version=row["version"], actor=actor)
    unchanged = db.execute("SELECT visit_date FROM visits WHERE visit_id=?", (visit["visit_id"],)).fetchone()
    assert unchanged["visit_date"] == "2026-01-10"

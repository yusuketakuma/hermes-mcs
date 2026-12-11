"""相手ごとの予定表: 患者向け・施設向けの固定の組、要約ハッシュ、食い違いの一覧 — 完全合成。"""
import datetime

import pytest

import homecare_catalog
import homecare_records
import homecare_recipient_schedules as recipient_schedules
import homecare_store
import homecare_visits

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 職員", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def _month():
    today = datetime.date.today()
    return f"{today.year:04d}-{today.month:02d}"


def test_patient_schedule(world):
    db, actor, pid = world
    month = _month()
    day = f"{month}-15"
    if day < datetime.date.today().isoformat():
        day = datetime.date.today().isoformat()
    homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                          "visit_date": day, "start_time": "10:00", "status": "planned"}, actor=actor)
    rows = recipient_schedules.rows(db, REGISTRY, "patient", pid, month)
    assert rows and rows[0]["time_band"] == "午前" and rows[0]["staff"] == "合成 職員"
    digest = recipient_schedules._hash(rows)
    assert "合成" not in digest


def test_issue_and_stale(world):
    db, actor, pid = world
    month = _month()
    day = datetime.date.today().isoformat()
    visit = homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                                  "visit_date": day, "start_time": "10:00", "status": "planned"}, actor=actor)
    issued = recipient_schedules.issue(db, REGISTRY, "patient", pid, month, actor=actor)
    assert issued["rows"] and recipient_schedules.stale(db, REGISTRY, month) == []
    # 予定を変えると食い違いの一覧に出る
    homecare_visits.update(db, REGISTRY, visit["visit_id"], {"start_time": "14:00"},
                           expected_version=visit["version"], actor=actor)
    stale = recipient_schedules.stale(db, REGISTRY, month)
    assert any(row["recipient_type"] == "patient" and row["recipient_id"] == pid for row in stale)


def test_facility_schedule_excludes_other_residents(world):
    db, actor, pid = world
    month = _month()
    day = datetime.date.today().isoformat()
    other = homecare_records.create(db, "patient", {"name": "別の 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    import homecare_facilities as facilities
    fid = facilities.create_facility(db, {"name": "合成 施設"}, actor=actor)["facility_id"]
    db.execute("INSERT INTO patient_residencies(patient_id,facility_id,started_on) VALUES(?,?,?)", (pid, fid, "2020-01-01"))
    homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                          "visit_date": day, "start_time": "10:00", "status": "planned"}, actor=actor)
    homecare_visits.create(db, REGISTRY, {"patient_id": other, "staff_id": actor, "kind": "pharmacy.home_visit",
                                          "visit_date": day, "start_time": "11:00", "status": "planned"}, actor=actor)
    rows = recipient_schedules.rows(db, REGISTRY, "facility", fid, month)
    assert len(rows) == 1 and rows[0]["resident"] == "合成 患者"

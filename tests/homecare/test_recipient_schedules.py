"""相手ごとの予定表: 患者向け・施設向けの固定の組、要約ハッシュ、食い違いの一覧 — 完全合成。"""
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
    return homecare_visits.site_today()[:7]


def test_patient_schedule(world):
    db, actor, pid = world
    month = _month()
    day = f"{month}-15"
    if day < homecare_visits.site_today():
        day = homecare_visits.site_today()
    homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                          "visit_date": day, "start_time": "10:00", "status": "planned"}, actor=actor)
    rows = recipient_schedules.rows(db, REGISTRY, "patient", pid, month)
    assert rows and rows[0]["time_band"] == "午前" and rows[0]["staff"] == "合成 職員"
    digest = recipient_schedules._hash(rows)
    assert "合成" not in digest


def test_issue_and_stale(world):
    db, actor, pid = world
    month = _month()
    day = homecare_visits.site_today()
    visit = homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                                  "visit_date": day, "start_time": "10:00", "status": "planned"}, actor=actor)
    issued = recipient_schedules.issue(db, REGISTRY, "patient", pid, month, actor=actor)
    assert issued["rows"] and recipient_schedules.stale(db, REGISTRY, month) == []
    summary = db.execute("SELECT output_id FROM schedule_output_summaries WHERE recipient_id=?", (pid,)).fetchone()
    output = db.execute("SELECT report FROM output_events WHERE output_id=?", (summary["output_id"],)).fetchone()
    assert output["report"] == "schedule-patient"
    # 予定を変えると食い違いの一覧に出る
    homecare_visits.update(db, REGISTRY, visit["visit_id"], {"start_time": "14:00"},
                           expected_version=visit["version"], actor=actor)
    stale = recipient_schedules.stale(db, REGISTRY, month)
    assert any(row["recipient_type"] == "patient" and row["recipient_id"] == pid for row in stale)


def test_facility_schedule_excludes_other_residents(world):
    db, actor, pid = world
    month = _month()
    day = homecare_visits.site_today()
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


def test_organization_schedule_excludes_ended(world):
    db, actor, pid = world
    month = _month()
    day = homecare_visits.site_today()
    import homecare_organizations as organizations
    import homecare_store
    org = organizations.create(db, {"name": "合成 医院", "kind": "medical"}, actor=actor)
    with homecare_store.transaction(db):
        organizations.link_tx(db, {"patient_id": pid, "organization_id": org["organization_id"],
                                   "relation": "physician", "started_on": "2020-01-01"}, actor=actor)
    homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                          "visit_date": day, "start_time": "10:00", "status": "planned"}, actor=actor)
    rows = recipient_schedules.rows(db, REGISTRY, "organization", org["organization_id"], month)
    assert len(rows) == 1
    # 関係が終わると載らない
    link = db.execute("SELECT link_id,version FROM patient_organizations WHERE patient_id=?", (pid,)).fetchone()
    with homecare_store.transaction(db):
        organizations.end_link_tx(db, link["link_id"], "2020-06-01", expected_version=link["version"], actor=actor)
    assert recipient_schedules.rows(db, REGISTRY, "organization", org["organization_id"], month) == []

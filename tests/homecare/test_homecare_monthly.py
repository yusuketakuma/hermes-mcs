"""月次の実績: 患者ごとの件数・異例の先頭出し・台帳の区分・確かめの印 — 完全合成。"""
import datetime

import pytest

import homecare_catalog
import homecare_monthly as monthly
import homecare_records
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


def test_review_counts_and_anomalies(world):
    db, actor, pid = world
    month = _month()
    today = datetime.date.today().isoformat()
    visit = homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                                  "visit_date": today, "start_time": "10:00", "status": "planned"}, actor=actor)
    homecare_visits.update(db, REGISTRY, visit["visit_id"], {"status": "done"},
                           expected_version=visit["version"], actor=actor)
    # 過ぎた日の planned のまま
    past = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()
    homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                          "visit_date": past, "start_time": "10:00", "status": "planned"}, actor=actor)
    result = monthly.review(db, REGISTRY, month)
    entry = next(row for row in result["patients"] if row["patient_id"] == pid)
    assert entry["done"] == 1 and entry["planned"] == 1
    assert any(a["code"] == "still_planned" for a in result["anomalies"])
    assert result["ledger_split"]["home"] == 1 and result["ledger_split"]["facility"] == 0
    assert result["tallies"]["by_staff"].get("合成 職員") == 1


def test_review_mark_and_change_detection(world):
    db, actor, pid = world
    month = _month()
    today = datetime.date.today().isoformat()
    result = monthly.review(db, REGISTRY, month)
    monthly.mark_reviewed(db, month, result["hash"], actor=actor)
    assert monthly.review(db, REGISTRY, month)["reviewed"] is True
    homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                          "visit_date": today, "start_time": "11:00", "status": "planned"}, actor=actor)
    again = monthly.review(db, REGISTRY, month)
    assert again["reviewed"] is False and again["changed_since_review"] is True

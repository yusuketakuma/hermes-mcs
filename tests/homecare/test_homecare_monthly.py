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
    return homecare_visits.site_today()[:7]


def test_review_counts_and_anomalies(world):
    db, actor, pid = world
    month = _month()
    today = homecare_visits.site_today()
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
    today = homecare_visits.site_today()
    result = monthly.review(db, REGISTRY, month)
    monthly.mark_reviewed(db, month, result["hash"], actor=actor)
    assert monthly.review(db, REGISTRY, month)["reviewed"] is True
    homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                          "visit_date": today, "start_time": "11:00", "status": "planned"}, actor=actor)
    again = monthly.review(db, REGISTRY, month)
    assert again["reviewed"] is False and again["changed_since_review"] is True



def test_ledger_split_follows_the_residency_on_each_visit_day(world):
    db, actor, pid = world
    import homecare_facilities
    facility = homecare_facilities.create_facility(db, {"name": "合成施設", "address": "合成市1-1"}, actor=actor)
    month = "2026-03"
    homecare_facilities.start_residency(db, {"patient_id": pid, "facility_id": facility["facility_id"],
                                             "started_on": "2026-03-10"}, actor=actor)
    for day in ("2026-03-05", "2026-03-20"):
        visit = homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                                      "visit_date": day, "status": "planned"}, actor=actor)
        homecare_visits.update(db, REGISTRY, visit["visit_id"], {"status": "done"},
                               expected_version=visit["version"], actor=actor)
    split = monthly.review(db, REGISTRY, month)["ledger_split"]
    assert (split["home"], split["facility"]) == (1, 1)


@pytest.mark.parametrize("month, fingerprint, fields", [("2026-1", "0" * 24, ["month"]), ("2026-13", "0" * 24, ["month"]),
                                                        ("2026-01", "", ["hash"]), ("2026-01", "x" * 24, ["hash"])])
def test_marking_a_month_checks_the_month_and_the_fingerprint(world, month, fingerprint, fields):
    db, actor, _ = world
    with pytest.raises(homecare_records.InvalidFields) as error:
        with homecare_store.transaction(db):
            monthly.mark_reviewed(db, month, fingerprint, actor=actor)
    assert error.value.fields == fields

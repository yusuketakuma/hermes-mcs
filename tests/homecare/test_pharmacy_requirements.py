"""算定要件の確認の補助 — 完全合成。点数計算・算定の可否は出さない。"""
import pytest

import homecare_catalog
import homecare_records
import homecare_store
import homecare_visits as visits
import pharmacy_requirements as requirements

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 職員", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0",
                                                  "address": "合成市合成町1-2-3"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def _done_visit(db, actor, pid, day, kind="pharmacy.home_visit"):
    created = visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "visit_date": day, "kind": kind}, actor=actor)
    visits.update(db, REGISTRY, created["visit_id"], {"status": "done"},
                  expected_version=created["version"], actor=actor)


def test_monthly_count_over_limit_without_exception(world):
    db, actor, pid = world
    for day in ("2026-01-05", "2026-01-08", "2026-01-12", "2026-01-15", "2026-01-19"):
        _done_visit(db, actor, pid, day)
    result = requirements.check(db, REGISTRY, pid, "2026-01")
    assert result["monthly_count"] == 5
    codes = [item["code"] for item in result["items"]]
    assert "monthly_over" in codes and "over_without_reason" in codes
    assert result["note"]


def test_exception_raises_limit(world):
    db, actor, pid = world
    import pharmacy_count_exceptions as exceptions
    with homecare_store.transaction(db):
        exceptions.create_tx(db, pid, {"started_on": "2026-01-01", "ended_on": "", "note": "合成の事情"}, actor=actor)
    for day in ("2026-01-05", "2026-01-08", "2026-01-12", "2026-01-15", "2026-01-19"):
        _done_visit(db, actor, pid, day)
    result = requirements.check(db, REGISTRY, pid, "2026-01")
    codes = [item["code"] for item in result["items"]]
    assert "monthly_over" not in codes and "over_without_reason" not in codes
    assert result["has_count_exception"] is True


def test_building_candidates_normalization_and_confirmation(world):
    db, actor, pid = world
    other = homecare_records.create(db, "patient", {"name": "合成 患者2", "phone": "0",
                                                    "address": "合成市合成町１−２−３ 101号室"},
                                    actor=actor, registry=REGISTRY)["patient_id"]
    different = homecare_records.create(db, "patient", {"name": "合成 患者3", "phone": "0",
                                                        "address": "合成市別町4-5-6"},
                                        actor=actor, registry=REGISTRY)["patient_id"]
    candidates = requirements.building_candidates(db, pid)
    ids = [c["patient_id"] for c in candidates]
    assert other in ids and different not in ids
    assert candidates[0]["confirmed"] is None
    with homecare_store.transaction(db):
        requirements.confirm_building_tx(db, pid, other, True, "", actor=actor)
    candidates = requirements.building_candidates(db, pid)
    assert candidates[0]["confirmed"] is True
    result = requirements.check(db, REGISTRY, pid, "2026-01")
    assert "building_unconfirmed" not in [i["code"] for i in result["items"]]


def test_distance_and_unknown(world):
    db, actor, pid = world
    result = requirements.check(db, REGISTRY, pid, "2026-01")
    assert result["distance_status"] == "unknown" and result["distance_km"] is None
    # 合成の位置を直接登録（外部サービスは使わない）
    db.execute("INSERT INTO patient_locations(patient_id,address_sha256,lon,lat,located_at) VALUES(?,?,?,?,?)",
               (pid, "0" * 64, 135.0, 34.0, 0.0))
    near = requirements.check(db, REGISTRY, pid, "2026-01", office=(34.01, 135.01))
    assert near["distance_status"] == "within" and near["distance_km"] < 2
    far = requirements.check(db, REGISTRY, pid, "2026-01", office=(35.6, 139.7))
    assert far["distance_status"] == "over"
    assert "distance_over" in [i["code"] for i in far["items"]]


def test_filing_states(world):
    db, actor, pid = world
    result = requirements.check(db, REGISTRY, pid, "2026-01")
    assert result["filing"]["filed"] is False
    assert "filing_missing" in [i["code"] for i in result["items"]]
    import homecare_settings as settings
    with homecare_store.transaction(db):
        settings.update_tx(db, REGISTRY, actor,
                           [{"key": "pharmacy.filing.filed", "value": True, "expected_version": 0},
                            {"key": "pharmacy.filing.filed_on", "value": "2025-12-01", "expected_version": 0}],
                           reason="合成", admin=True, resident=True)
    result = requirements.check(db, REGISTRY, pid, "2026-01")
    assert result["filing"]["filed"] is True and result["filing"]["needs_review"] is True

"""薬学的管理指導の計画: 下書き・確定の権限・版の履歴・見直しの期限 — 完全合成。"""
import pytest

import homecare_catalog
import homecare_records
import homecare_store
import pharmacy_care_plans as care_plans

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    pharmacist = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                         actor=None, registry=REGISTRY)["staff_id"]
    clerical = homecare_records.create(db, "staff", {"name": "合成 事務", "qualifications": []},
                                       actor=pharmacist, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=pharmacist, registry=REGISTRY)["patient_id"]
    yield db, pharmacist, clerical, pid
    db.close()


def test_draft_confirm_and_revisions(world):
    db, pharmacist, clerical, pid = world
    # 下書きは事務も入力できる
    with homecare_store.transaction(db):
        plan = care_plans.create_tx(db, {"patient_id": pid, "disease": "合成の病", "management": "一包化",
                                         "frequency": "週1回"}, actor=clerical)
    assert care_plans.review_status(db, pid)["state"] == "draft_open"
    # 確定は薬剤師だけ
    with pytest.raises(ValueError, match="pharmacist_required"):
        with homecare_store.transaction(db):
            care_plans.confirm_tx(db, REGISTRY, plan["plan_id"], expected_version=plan["version"], actor=clerical)
    with homecare_store.transaction(db):
        confirmed = care_plans.confirm_tx(db, REGISTRY, plan["plan_id"], expected_version=plan["version"], actor=pharmacist)
    assert confirmed["status"] == "confirmed" and confirmed["confirmed_by"] == pharmacist
    assert len(care_plans.revisions(db, plan["plan_id"])) == 1
    status = care_plans.review_status(db, pid)
    assert status["state"] == "current" and status["deadline"]


def test_confirmed_plan_needs_revise(world):
    db, pharmacist, clerical, pid = world
    with homecare_store.transaction(db):
        plan = care_plans.create_tx(db, {"patient_id": pid}, actor=pharmacist)
    with homecare_store.transaction(db):
        confirmed = care_plans.confirm_tx(db, REGISTRY, plan["plan_id"], expected_version=plan["version"], actor=pharmacist)
    # 確定済みを直接 update しようとすると拒まれる
    with pytest.raises(homecare_store.Conflict):
        with homecare_store.transaction(db):
            care_plans.update_tx(db, plan["plan_id"], {"disease": "別の病"},
                                 expected_version=confirmed["version"], actor=pharmacist)
    # revise は下書きに戻し、再確定で版が積まれる
    with homecare_store.transaction(db):
        revised = care_plans.revise_tx(db, plan["plan_id"], {"disease": "別の病"}, expected_version=confirmed["version"],
                                       actor=clerical)
    assert revised["status"] == "draft"
    with homecare_store.transaction(db):
        care_plans.confirm_tx(db, REGISTRY, plan["plan_id"], expected_version=revised["version"], actor=pharmacist)
    versions = care_plans.revisions(db, plan["plan_id"])
    assert len(versions) == 2
    # 履歴は消せない（append-only）
    with pytest.raises(Exception):
        db.execute("DELETE FROM pharmacy_care_plan_revisions WHERE plan_id=?", (plan["plan_id"],))


def test_missing_plan_is_confirmation_needed(world):
    db, pharmacist, clerical, pid = world
    status = care_plans.review_status(db, pid)
    assert status["state"] == "missing" and status["label"] == "確認が必要"


def test_review_deadline_follows_the_site_day(world, monkeypatch):
    import homecare_visits
    db, pharmacist, clerical, pid = world
    with homecare_store.transaction(db):
        plan = care_plans.create_tx(db, {"patient_id": pid}, actor=pharmacist)
    with homecare_store.transaction(db):
        care_plans.confirm_tx(db, REGISTRY, plan["plan_id"], expected_version=plan["version"], actor=pharmacist)
    # 2026-01-31 23:30 JST is still 2026-01-31 at the site (14:30 UTC)
    db.execute("UPDATE pharmacy_care_plans SET confirmed_at=? WHERE plan_id=?", (1769869800.0, plan["plan_id"]))
    monkeypatch.setattr(homecare_visits, "site_today", lambda: "2026-02-21")
    status = care_plans.review_status(db, pid)
    assert status["deadline"] == "2026-02-28" and status["days"] == 7 and status["state"] == "due_soon"


def test_care_plan_review_reads_the_comparison_without_writing(world):
    import pharmacy_api
    db, pharmacist, clerical, pid = world
    with homecare_store.transaction(db):
        plan = care_plans.create_tx(db, {"patient_id": pid, "disease": "合成の病"}, actor=pharmacist)
    answer = pharmacy_api.read(db, "care-plan-review", {"id": str(plan["plan_id"])}, registry=REGISTRY)
    assert answer["base"]["plan_id"] == plan["plan_id"]
    assert answer["prescription_diff"] == "処方は未登録です。"
    assert answer["record_highlights"] == []
    row = care_plans.current(db, pid) or care_plans.of_patient(db, pid)[0]
    assert row["version"] == plan["version"]

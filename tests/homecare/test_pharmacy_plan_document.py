"""計画書の書類: 規則で埋め・未登録は空のまま・確定だけ透かしなし — 完全合成。"""
import pytest

import homecare_catalog
import homecare_records
import homecare_store
import pharmacy_care_plans as care_plans
import pharmacy_plan_document as plan_document

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    pharmacist = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                         actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=pharmacist, registry=REGISTRY)["patient_id"]
    yield db, pharmacist, pid
    db.close()


def test_draft_watermarked_confirmed_clean(world):
    db, pharmacist, pid = world
    # 計画がなくても書類は作れるが「下書き」入りで材料のない欄は未登録
    rendered = plan_document.render_html(db, REGISTRY, pid)
    assert rendered["watermark"] == "下書き" and "未登録" in rendered["html"] and "合成 患者" in rendered["html"]
    with homecare_store.transaction(db):
        plan = care_plans.create_tx(db, {"patient_id": pid, "management": "一包化", "frequency": "週1回"}, actor=pharmacist)
    with homecare_store.transaction(db):
        care_plans.confirm_tx(db, REGISTRY, plan["plan_id"], expected_version=plan["version"], actor=pharmacist)
    rendered = plan_document.render_html(db, REGISTRY, pid)
    assert rendered["watermark"] == "" and "一包化" in rendered["html"] and "watermark" not in rendered["html"].split("<body>")[1][:200]


def test_issue_records_output(world):
    db, pharmacist, pid = world
    plan_document.issue(db, REGISTRY, pid, actor=pharmacist)
    row = db.execute("SELECT report,format FROM output_events ORDER BY output_id DESC LIMIT 1").fetchone()
    assert row["report"] == "care-plan-document"


def test_current_prescriptions_leave_out_voided_ones(world):
    import pharmacy_prescriptions as prescriptions
    db, pharmacist, pid = world
    kept = prescriptions.create(db, {"patient_id": pid, "issued_on": "2026-11-01", "lines": [{"drug_name": "合成錠A"}]},
                                actor=pharmacist)
    voided = prescriptions.create(db, {"patient_id": pid, "issued_on": "2026-11-20", "lines": [{"drug_name": "合成錠Z"}]},
                                  actor=pharmacist)
    prescriptions.void(db, voided["prescription_id"], "entry_error", "", expected_version=1, actor=pharmacist)
    materials = plan_document.draft_materials(db, REGISTRY, pid)
    assert [row["prescription_id"] for row in materials["prescriptions"]] == [kept["prescription_id"]]
    rendered = plan_document.render_html(db, REGISTRY, pid)["html"]
    assert "合成錠A" in rendered and "合成錠Z" not in rendered

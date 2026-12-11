"""構造化薬歴と報告: 下書き・確定の権限・必須・訂正版・提供の記録 — 完全合成。"""
import pytest

import homecare_catalog
import homecare_records
import homecare_store
import homecare_visits
import pharmacy_records_reports as records_reports

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    pharmacist = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                         actor=None, registry=REGISTRY)["staff_id"]
    clerical = homecare_records.create(db, "staff", {"name": "合成 事務", "qualifications": []},
                                       actor=pharmacist, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=pharmacist, registry=REGISTRY)["patient_id"]
    visit = homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": pharmacist, "kind": "pharmacy.home_visit",
                                                  "visit_date": "2026-12-10", "start_time": "10:00", "status": "done"},
                                   actor=pharmacist)
    yield db, pharmacist, clerical, pid, visit["visit_id"]
    db.close()


def test_draft_confirm_requires_patient_specific_and_pharmacist(world):
    db, pharmacist, clerical, pid, visit_id = world
    with homecare_store.transaction(db):
        rec = records_reports.create_tx(db, {"visit_id": visit_id, "patient_id": pid, "adherence": "飲めている"}, actor=clerical)
    # patient_specific がないと確定できない
    with pytest.raises(homecare_records.InvalidFields):
        with homecare_store.transaction(db):
            records_reports.confirm_tx(db, REGISTRY, rec["record_id"], expected_version=rec["version"], actor=pharmacist)
    with homecare_store.transaction(db):
        rec = records_reports.update_tx(db, rec["record_id"], {"patient_specific": "合成の確認結果"}, 
                                        expected_version=rec["version"], actor=clerical)
    # 薬剤師以外は確定できない
    with pytest.raises(homecare_records.InvalidFields):
        with homecare_store.transaction(db):
            records_reports.confirm_tx(db, REGISTRY, rec["record_id"], expected_version=rec["version"], actor=clerical)
    with homecare_store.transaction(db):
        confirmed = records_reports.confirm_tx(db, REGISTRY, rec["record_id"], expected_version=rec["version"], actor=pharmacist)
    assert confirmed["status"] == "confirmed"


def test_correction_keeps_revision(world):
    db, pharmacist, clerical, pid, visit_id = world
    with homecare_store.transaction(db):
        rec = records_reports.create_tx(db, {"visit_id": visit_id, "patient_id": pid, "patient_specific": "元の確認"}, actor=pharmacist)
    with homecare_store.transaction(db):
        confirmed = records_reports.confirm_tx(db, REGISTRY, rec["record_id"], expected_version=rec["version"], actor=pharmacist)
    with homecare_store.transaction(db):
        records_reports.correct_tx(db, rec["record_id"], {"patient_specific": "直した確認"}, reason="書き誤り",
                                   expected_version=confirmed["version"], actor=pharmacist)
    versions = records_reports.revisions(db, rec["record_id"])
    assert len(versions) == 1 and versions[0]["reason"] == "書き誤り"
    with pytest.raises(Exception):
        db.execute("DELETE FROM pharmacy_visit_record_revisions WHERE record_id=?", (rec["record_id"],))


def test_report_flow_and_provision(world):
    db, pharmacist, clerical, pid, visit_id = world
    with homecare_store.transaction(db):
        rec = records_reports.create_tx(db, {"visit_id": visit_id, "patient_id": pid, "patient_specific": "確認"}, actor=pharmacist)
    with homecare_store.transaction(db):
        confirmed = records_reports.confirm_tx(db, REGISTRY, rec["record_id"], expected_version=rec["version"], actor=pharmacist)
    # 医師とケアマネジャー、同じ表で相手の区分つき
    with homecare_store.transaction(db):
        report = records_reports.draft_report_tx(db, REGISTRY, rec["record_id"], "caremanager", recipient="合成 ケアマネ", actor=clerical)
    doc = records_reports.render_report_html(db, report["report_id"])
    assert "下書き" in doc["html"] and "ケアマネジャー宛" in doc["html"]
    with homecare_store.transaction(db):
        confirmed_report = records_reports.confirm_report_tx(db, REGISTRY, report["report_id"],
                                                             expected_version=report["version"], actor=pharmacist)
    doc = records_reports.render_report_html(db, report["report_id"])
    assert doc["watermark"] == ""
    with homecare_store.transaction(db):
        provided = records_reports.record_provided_tx(db, report["report_id"],
                                                      {"provided_method": "fax", "provided_on": "2026-12-11"},
                                                      expected_version=confirmed_report["version"], actor=clerical)
    assert provided["provided_method"] == "fax"

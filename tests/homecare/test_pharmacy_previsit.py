"""訪問前の1枚（決まった並べ方） — 完全合成。推論は使わない。"""
import pytest

import homecare_catalog
import homecare_records
import homecare_store
import pharmacy_previsit as previsit
import pharmacy_prescriptions as prescriptions
import pharmacy_records_reports as records_reports

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()




def test_diff_and_expected_and_carryover(world):
    db, actor, pid = world
    import homecare_visits as visits
    # 処方2件: 用量の変化がある
    with homecare_store.transaction(db):
        prescriptions.create_tx(db, {"patient_id": pid, "issued_on": "2026-01-01",
                                             "lines": [{"drug_name": "合成薬A", "dose": "5mg", "usage": "朝食後", "days": 14}]},
                                        actor=actor)
        prescriptions.create_tx(db, {"patient_id": pid, "issued_on": "2026-01-15",
                                              "lines": [{"drug_name": "合成薬A", "dose": "10mg", "usage": "朝食後", "days": 14}]},
                                         actor=actor)
    sheet = previsit.sheet(db, pid)
    assert sheet["prescription_diff"]["state"] == "ok"
    assert any("変更" in item and "合成薬A" in item for item in sheet["prescription_diff"]["items"])
    assert len(sheet["prescription_diff"]["evidence"]) == 2
    assert sheet["expected_next"] is not None
    # 確定した記録の持ち越し
    visit = visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                         "visit_date": "2026-01-20", "status": "done"}, actor=actor)
    with homecare_store.transaction(db):
        record = records_reports.create_tx(db, {"visit_id": visit["visit_id"], "patient_id": pid,
                                                "patient_specific": "合成の留意点", "leftover": "合成薬A 5錠"},
                                           actor=actor)
        records_reports.confirm_tx(db, REGISTRY, record["record_id"], expected_version=record["version"], actor=actor)
    sheet = previsit.sheet(db, pid)
    labels = [item["label"] for item in sheet["carryover"]["items"]]
    assert "前回の留意点" in labels and "前回の残薬" in labels
    assert sheet["carryover"]["evidence"]


def test_empty_states_are_explicit(world):
    db, actor, pid = world
    sheet = previsit.sheet(db, pid)
    assert sheet["prescription_diff"]["state"] == "none"
    assert sheet["carryover"]["state"] == "none"
    assert sheet["note"]

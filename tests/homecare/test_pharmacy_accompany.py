"""往診同行の予定を往診の予定から1操作で作る — 完全合成。"""
import pytest

import homecare_catalog
import homecare_external_visits as external
import homecare_records
import homecare_store

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def test_accompany_creates_joint_visit(world):
    import pharmacy_api
    db, actor, pid = world
    with homecare_store.transaction(db):
        row = external.create_tx(db, {"patient_id": pid, "kind": "house_call", "rule": "weekly", "weekday": 3,
                                      "start_date": "2026-01-08", "start_time": "14:00"}, actor=actor)
    result = pharmacy_api.write(db, "external-visit.accompany",
                              {"id": row["external_id"], "date": "2026-01-08", "staff_id": actor},
                              actor=actor, registry=REGISTRY)
    visit = result["record"]
    assert visit["kind"] == "pharmacy.physician_joint"
    assert visit["visit_date"] == "2026-01-08" and visit["start_time"] == "14:00"
    # 翌週の回にも作れる
    result = pharmacy_api.write(db, "external-visit.accompany",
                              {"id": row["external_id"], "date": "2026-01-15", "staff_id": actor},
                              actor=actor, registry=REGISTRY)
    assert result["record"]["visit_date"] == "2026-01-15"
    # 規則に乗らない日は断る
    with pytest.raises(ValueError):
        pharmacy_api.write(db, "external-visit.accompany",
                         {"id": row["external_id"], "date": "2026-01-16", "staff_id": actor},
                         actor=actor, registry=REGISTRY)

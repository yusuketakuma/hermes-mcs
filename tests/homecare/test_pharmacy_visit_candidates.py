"""届いた処方からの訪問候補: 服用の始まりまでの担当の空き — 完全合成。"""
import datetime

import pytest

import homecare_catalog
import homecare_records
import homecare_store
import pharmacy_prescriptions as prescriptions
import pharmacy_visit_candidates as candidates

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def test_candidates_before_first_dosing_day(world):
    db, actor, pid = world
    future = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
    issued = datetime.date.today().isoformat()
    rx = prescriptions.create(db, {"patient_id": pid, "issued_on": issued, "institution": "合成医院", "department": "",
                                   "prescriber": "合成医", "note": "",
                                   "lines": [{"drug_name": "合成薬", "code_system": "", "drug_code": "", "dose": "",
                                              "usage": "", "days": 14, "started_on": future, "ended_on": "",
                                              "timings": []}]}, actor=actor)
    rx_id = rx.get("prescription_id") or rx.get("record", {}).get("prescription_id")
    result = candidates.candidates(db, REGISTRY, rx_id)
    assert result["first_dosing_day"] == future
    for candidate in result["candidates"]:
        assert issued < candidate["date"] <= future


def test_only_pharmacists_and_the_current_team_are_offered(tmp_path):
    import homecare_team
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    clerk = homecare_records.create(db, "staff", {"name": "合成 事務"}, actor=None, registry=REGISTRY)["staff_id"]
    first = homecare_records.create(db, "staff", {"name": "合成 薬剤師1", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=clerk, registry=REGISTRY)["staff_id"]
    second = homecare_records.create(db, "staff", {"name": "合成 薬剤師2", "qualifications": ["pharmacy.pharmacist"]},
                                     actor=clerk, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=clerk, registry=REGISTRY)["patient_id"]
    issued = datetime.date.today().isoformat()
    start = (datetime.date.today() + datetime.timedelta(days=7)).isoformat()  # a week always holds working days
    rx = prescriptions.create(db, {"patient_id": pid, "issued_on": issued,
                                   "lines": [{"drug_name": "合成薬", "days": 14, "started_on": start}]}, actor=clerk)
    # without a team, the office's pharmacists are offered, never the clerk
    offered = {row["staff_id"] for row in candidates.candidates(db, REGISTRY, rx["prescription_id"])["candidates"]}
    assert offered and clerk not in offered
    # an ended assignment no longer narrows the offer to that member
    assignment = homecare_team.assign(db, REGISTRY, pid, second, "pharmacy.primary_pharmacist", expected_assignments=[],
                                      actor=clerk)
    assert {row["staff_id"] for row in candidates.candidates(db, REGISTRY, rx["prescription_id"])["candidates"]} == {second}
    homecare_team.end(db, REGISTRY, assignment, actor=clerk)
    assert [row["staff_id"] for row in candidates.candidates(db, REGISTRY, rx["prescription_id"])["candidates"]] == [first]
    db.close()

"""次回処方の見込みと実際の差: 終わりの翌日・中央値の幅 — 完全合成。"""
import pytest

import homecare_catalog
import homecare_records
import pharmacy_expected as expected
import pharmacy_prescriptions as prescriptions

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store_connect(tmp_path)
    actor = homecare_records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def homecare_store_connect(tmp_path):
    import homecare_store
    return homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)


def _prescription(db, actor, pid, issued_on, days):
    return prescriptions.create(db, {"patient_id": pid, "issued_on": issued_on, "institution": "合成医院",
                                     "department": "", "prescriber": "合成医", "note": "",
                                     "lines": [{"drug_name": "合成薬", "code_system": "", "drug_code": "",
                                                "dose": "", "usage": "", "days": days, "started_on": issued_on,
                                                "ended_on": "", "timings": []}]}, actor=actor)


def test_expected_is_day_after_period_end(world):
    db, actor, pid = world
    _prescription(db, actor, pid, "2026-01-01", 14)
    assert expected.expected_next(db, pid) == "2026-01-15"


def test_variance_from_history(world):
    db, actor, pid = world
    # 14日分を3回。実際は毎回2日早く出ている → 中央値は -2
    _prescription(db, actor, pid, "2026-01-01", 14)
    _prescription(db, actor, pid, "2026-01-13", 14)  # 見込み 01-15 に対して2日早い
    _prescription(db, actor, pid, "2026-01-25", 14)  # 見込み 01-27 に対して2日早い
    stats = expected.variance(db, pid)
    assert stats["median_gap"] == -2 and stats["pairs"] == 2
    width = expected.expected_with_width(db, pid)
    assert width["expected"] == "2026-02-08" and width["adjusted"] == "2026-02-06"


def test_no_lines_no_expectation(world):
    db, actor, pid = world
    assert expected.expected_next(db, pid) is None
    assert expected.variance(db, pid) is None


def test_only_daily_lines_set_the_expectation(world):
    db, actor, pid = world
    line = {"drug_name": "合成薬", "dose": "", "usage": "", "started_on": "2026-01-01", "timings": []}
    prescriptions.create(db, {"patient_id": pid, "issued_on": "2026-01-01", "institution": "合成医院",
                              "lines": [{**line, "days": 14, "line_kind": "regular"},
                                        {**line, "drug_name": "合成頓用薬", "days": 60, "line_kind": "prn"},
                                        {**line, "drug_name": "合成外用薬", "days": 90, "line_kind": "topical"},
                                        {**line, "drug_name": "合成注射薬", "days": 90, "line_kind": "injection"}]},
                         actor=actor)
    assert expected.expected_next(db, pid) == "2026-01-15"
    # 区分の記録がない行は従来どおり数える
    prescriptions.create(db, {"patient_id": pid, "issued_on": "2026-01-10", "institution": "合成医院",
                              "lines": [{**line, "started_on": "2026-01-10", "days": 28},
                                        {**line, "drug_name": "合成頓用薬", "started_on": "2026-01-10", "days": 90,
                                         "line_kind": "prn"}]}, actor=actor)
    assert expected.expected_next(db, pid) == "2026-02-07"

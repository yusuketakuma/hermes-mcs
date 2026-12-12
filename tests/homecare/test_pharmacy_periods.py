"""Dosing periods: the end-date calculation, pharmacist confirmation, and the missing-start read."""
import pytest

import homecare_catalog
import homecare_records as records
import homecare_store
import pharmacy_api
import pharmacy_prescriptions as prescriptions

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def _staff(db, qualifications=("pharmacy.pharmacist",), name="合成 薬剤師"):
    return records.create(db, "staff", {"name": name, "qualifications": list(qualifications)},
                          actor=None, registry=REGISTRY)["staff_id"]


def _patient(db, actor):
    return records.create(db, "patient", {"name": "合成 花子", "phone": "000"}, actor=actor, registry=REGISTRY)["patient_id"]


def test_the_period_end_calculation():
    # the first day is the start itself: start + days - 1
    assert prescriptions.period_end("2026-01-04", 14) == "2026-01-17"
    assert prescriptions.period_end("2026-01-30", 7) == "2026-02-05"  # across a month
    assert prescriptions.period_end("2024-02-28", 2) == "2024-02-29"  # leap day
    assert prescriptions.period_end("2026-01-04", 1) == "2026-01-04"
    assert prescriptions.period_end("", 14) is None and prescriptions.period_end("2026-01-04", None) is None
    assert prescriptions.period_end("2026-01-04", 0) is None


def test_confirmations_are_pharmacist_only_and_edits_drop_them(db):
    pharmacist = _staff(db)
    clerk = records.create(db, "staff", {"name": "合成 事務", "qualifications": []}, actor=pharmacist, registry=REGISTRY)["staff_id"]
    patient = _patient(db, pharmacist)
    rx = prescriptions.create(db, {"patient_id": patient, "issued_on": "2026-11-20",
                                   "lines": [{"drug_name": "合成錠", "days": 14, "started_on": "2026-11-21"}]}, actor=pharmacist)
    assert rx["period_confirmed_at"] is None
    # office staff cannot confirm
    with pytest.raises(ValueError, match="pharmacist_required"):
        prescriptions.confirm_periods(db, rx["prescription_id"], expected_version=1, actor=clerk, registry=REGISTRY)
    # the version the pharmacist looked at is required and must still be current
    with pytest.raises(records.InvalidFields):
        prescriptions.confirm_periods(db, rx["prescription_id"], expected_version=None, actor=pharmacist, registry=REGISTRY)
    edited = prescriptions.update(db, rx["prescription_id"], {"note": "見た後の編集"}, expected_version=1, actor=clerk)
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        prescriptions.confirm_periods(db, rx["prescription_id"], expected_version=1, actor=pharmacist, registry=REGISTRY)
    confirmed = prescriptions.confirm_periods(db, rx["prescription_id"], expected_version=edited["version"],
                                              actor=pharmacist, registry=REGISTRY)
    assert confirmed["period_confirmed_by"] == pharmacist and confirmed["period_confirmed_at"]
    assert confirmed["version"] == edited["version"] + 1
    # editing a note keeps the confirmation
    kept = prescriptions.update(db, rx["prescription_id"], {"note": "合成メモ"}, expected_version=confirmed["version"],
                                actor=pharmacist)
    assert kept["period_confirmed_by"] == pharmacist
    # editing a line's dates or days drops it
    dropped = prescriptions.update(db, rx["prescription_id"],
                                   {"lines": [{"drug_name": "合成錠", "days": 7, "started_on": "2026-11-21"}]},
                                   expected_version=kept["version"], actor=pharmacist)
    assert dropped["period_confirmed_by"] is None and dropped["period_confirmed_at"] is None
    # a voided prescription cannot be confirmed
    prescriptions.void(db, rx["prescription_id"], "entry_error", "", expected_version=dropped["version"], actor=pharmacist)
    with pytest.raises(ValueError, match="prescription_voided"):
        prescriptions.confirm_periods(db, rx["prescription_id"], expected_version=dropped["version"] + 1,
                                      actor=pharmacist, registry=REGISTRY)
    with pytest.raises(RuntimeError):
        prescriptions.confirm_periods_tx(db, rx["prescription_id"], expected_version=dropped["version"] + 1,
                                         actor=pharmacist, registry=REGISTRY)


def test_a_line_without_a_start_cannot_be_confirmed(db):
    pharmacist = _staff(db)
    patient = _patient(db, pharmacist)
    rx = prescriptions.create(db, {"patient_id": patient, "issued_on": "2026-11-20",
                                   "lines": [{"drug_name": "合成錠A", "days": 14, "started_on": "2026-11-21"},
                                             {"drug_name": "合成錠B", "days": 14}]}, actor=pharmacist)
    with pytest.raises(records.InvalidFields) as refused:
        pharmacy_api.write(db, "prescription.confirm-periods", {"id": rx["prescription_id"], "expected_version": 1},
                           actor=pharmacist, registry=REGISTRY)
    assert refused.value.fields == ["lines.2.started_on"]
    assert prescriptions.prescription(db, rx["prescription_id"])["period_confirmed_by"] is None


def test_the_missing_start_and_period_end_reads(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    missing = prescriptions.create(db, {"patient_id": patient, "issued_on": "2026-11-20", "lines": [{"drug_name": "合成錠A"}]},
                                   actor=actor)
    prescriptions.create(db, {"patient_id": patient, "issued_on": "2026-11-21",
                                        "lines": [{"drug_name": "合成錠B", "started_on": "2026-11-21", "days": 14}]}, actor=actor)
    rows = pharmacy_api.read(db, "missing-starts", {})["items"]
    assert [row["prescription_id"] for row in rows] == [missing["prescription_id"]]
    assert pharmacy_api.read(db, "period-end", {"started_on": "2026-01-04", "days": "14"})["ended_on"] == "2026-01-17"
    assert pharmacy_api.read(db, "period-end", {"started_on": "", "days": "14"})["ended_on"] is None
    # voided prescriptions drop out of the missing-start read
    prescriptions.void(db, missing["prescription_id"], "duplicate", "", expected_version=1, actor=actor)
    assert pharmacy_api.read(db, "missing-starts", {})["items"] == []

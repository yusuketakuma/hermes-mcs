"""Prescription voids: rows stay with their reason, calculations drop them, restores need a note."""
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


def _staff(db):
    return records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                          actor=None, registry=REGISTRY)["staff_id"]


def _patient(db, actor):
    return records.create(db, "patient", {"name": "合成 花子", "phone": "000"}, actor=actor, registry=REGISTRY)["patient_id"]


def _rx(db, patient, actor, issued_on="2026-11-20"):
    return prescriptions.create(db, {"patient_id": patient, "issued_on": issued_on,
                                     "lines": [{"drug_name": "合成錠A"}]}, actor=actor)


def test_a_void_keeps_the_row_drops_the_calculations_and_restores(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    first = _rx(db, patient, actor, "2026-10-01")
    latest = _rx(db, patient, actor, "2026-11-20")
    # the visit sheet reads the newest effective prescription
    assert pharmacy_api.sheet(db, patient)["prescriptions"][0]["prescription_id"] == latest["prescription_id"]
    # voiding keeps the row with its reason and actor, and the sheet falls back to the previous effective one
    voided = prescriptions.void(db, latest["prescription_id"], "reissued", "出し直し",
                                superseded_by=None, expected_version=1, actor=actor)
    assert voided["void_kind"] == "reissued" and voided["voided_by"] == actor and voided["version"] == 2
    assert [row["prescription_id"] for row in prescriptions.effective_for_patient(db, patient)] == [first["prescription_id"]]
    assert pharmacy_api.sheet(db, patient)["prescriptions"][0]["prescription_id"] == first["prescription_id"]
    # the history still returns it
    assert len(prescriptions.for_patient(db, patient)) == 2
    # a voided prescription is not edited and not voided twice
    with pytest.raises(ValueError, match="prescription_voided"):
        prescriptions.update(db, latest["prescription_id"], {"note": "x"}, expected_version=2, actor=actor)
    with pytest.raises(ValueError, match="prescription_voided"):
        prescriptions.void(db, latest["prescription_id"], "other", "x", expected_version=2, actor=actor)
    # restoring needs a note; afterwards the prescription counts again
    with pytest.raises(records.InvalidFields):
        prescriptions.restore(db, latest["prescription_id"], "", expected_version=2, actor=actor)
    restored = prescriptions.restore(db, latest["prescription_id"], "取り違えで取消しすぎた", expected_version=2, actor=actor)
    assert restored["voided_at"] is None and restored["void_kind"] is None and restored["version"] == 3
    assert pharmacy_api.sheet(db, patient)["prescriptions"][0]["prescription_id"] == latest["prescription_id"]
    # restoring a prescription that is not voided says exactly that
    with pytest.raises(ValueError, match="not_voided"):
        prescriptions.restore(db, latest["prescription_id"], "もう一度", expected_version=3, actor=actor)
    kinds = [row["kind"] for row in db.execute("SELECT kind FROM audit_events WHERE kind LIKE 'pharmacy.prescription.%'")]
    assert "pharmacy.prescription.void" in kinds and "pharmacy.prescription.restore" in kinds


def test_the_void_input_checks(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    rx = _rx(db, patient, actor)
    other_patient_rx = _rx(db, _patient(db, actor), actor)
    with pytest.raises(records.InvalidFields):
        prescriptions.void(db, rx["prescription_id"], "unknown", "", expected_version=1, actor=actor)
    # `other` always carries its reason
    with pytest.raises(records.InvalidFields):
        prescriptions.void(db, rx["prescription_id"], "other", "", expected_version=1, actor=actor)
    # superseded_by is the same patient's effective prescription only
    with pytest.raises(records.InvalidFields):
        prescriptions.void(db, rx["prescription_id"], "reissued", "", superseded_by=other_patient_rx["prescription_id"],
                           expected_version=1, actor=actor)
    with pytest.raises(records.InvalidFields):
        prescriptions.void(db, rx["prescription_id"], "reissued", "", superseded_by=rx["prescription_id"],
                           expected_version=1, actor=actor)
    # a reissue chain: the replacement of the same patient is accepted
    replacement = _rx(db, patient, actor, "2026-11-25")
    voided = prescriptions.void(db, rx["prescription_id"], "reissued", "", superseded_by=replacement["prescription_id"],
                                expected_version=1, actor=actor)
    assert voided["superseded_by"] == replacement["prescription_id"]
    # version conflicts surface rather than losing input
    with pytest.raises(homecare_store.Conflict):
        prescriptions.void(db, replacement["prescription_id"], "entry_error", "", expected_version=9, actor=actor)
    # inner writes need a transaction
    with pytest.raises(RuntimeError):
        prescriptions.void_tx(db, replacement["prescription_id"], "entry_error", "", expected_version=1, actor=actor)
    with pytest.raises(RuntimeError):
        prescriptions.restore_tx(db, rx["prescription_id"], "x", expected_version=2, actor=actor)

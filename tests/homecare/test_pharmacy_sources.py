"""Prescription sources: folded spellings share one record, merges count as one, backfill changes nothing."""
import pytest

import homecare_catalog
import homecare_records as records
import homecare_store
import pharmacy_prescriptions as prescriptions
import pharmacy_sources as sources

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


def _rx(db, patient, actor, institution, department="", issued_on="2026-11-20"):
    return prescriptions.create(db, {"patient_id": patient, "issued_on": issued_on, "institution": institution,
                                     "department": department, "lines": [{"drug_name": "合成錠A"}]}, actor=actor)


def test_folded_spellings_share_one_record_and_empty_stays_apart(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    one = _rx(db, patient, actor, "合成病院", "内科", "2026-10-01")
    # full-width / spacing variants fold to the same source in the same write transaction
    two = _rx(db, patient, actor, "合成病院　", " 内科", "2026-11-01")
    assert one["source_id"] is not None and one["source_id"] == two["source_id"]
    assert db.execute("SELECT count(*) FROM pharmacy_rx_sources").fetchone()[0] == 1
    # a different department is a different source
    three = _rx(db, patient, actor, "合成病院", "外科", "2026-11-05")
    assert three["source_id"] != one["source_id"]
    # an empty institution keeps no source and never mixes with the others
    four = _rx(db, patient, actor, "", "", "2026-11-10")
    assert four["source_id"] is None
    # editing the institution relinks in the same transaction
    moved = prescriptions.update(db, four["prescription_id"], {"institution": "合成病院", "department": "内科"},
                                 expected_version=1, actor=actor)
    assert moved["source_id"] == one["source_id"]


def test_merges_count_as_one_and_unmerge_restores(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    one = _rx(db, patient, actor, "医療法人合成病院", "", "2026-10-01")
    two = _rx(db, patient, actor, "合成病院", "", "2026-11-01")
    assert one["source_id"] != two["source_id"]
    # candidates are only listed: nothing merges by itself
    pairs = sources.candidates(db)
    assert len(pairs) == 1
    first, second = sorted((one["source_id"], two["source_id"]))
    assert sources.key_of(db, one) != sources.key_of(db, two)
    row = sources.get(db, first)
    sources.merge(db, first, second, "同じ病院の表記ゆれ", expected_version=row["version"], actor=actor)
    assert sources.key_of(db, one) == second and sources.key_of(db, two) == second
    # the prescription rows themselves are not rewritten
    assert prescriptions.prescription(db, one["prescription_id"])["source_id"] == first
    # no chains
    three = _rx(db, patient, actor, "合成医院", "", "2026-11-05")
    with pytest.raises(records.InvalidFields):
        sources.merge(db, three["source_id"], first, "x", expected_version=1, actor=actor)
    # merged rows cannot merge again
    current = sources.get(db, first)
    with pytest.raises(ValueError, match="source_merged"):
        sources.merge(db, first, three["source_id"], "x", expected_version=current["version"], actor=actor)
    # unmerge restores the split, with a note required
    with pytest.raises(records.InvalidFields):
        sources.unmerge(db, first, "", expected_version=current["version"], actor=actor)
    current = sources.get(db, first)
    sources.unmerge(db, first, "別の病院だった", expected_version=current["version"], actor=actor)
    assert sources.key_of(db, one) == first
    kinds = [row[0] for row in db.execute("SELECT kind FROM audit_events WHERE kind LIKE 'pharmacy.source.%'")]
    assert "pharmacy.source.merge" in kinds and "pharmacy.source.unmerge" in kinds


def test_backfill_links_old_prescriptions_and_reads_do_not_change(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    rx = _rx(db, patient, actor, "合成病院", "内科")
    # simulate a prescription recorded before sources existed
    db.execute("UPDATE pharmacy_prescriptions SET source_id=NULL WHERE prescription_id=?", (rx["prescription_id"],))
    keys_before = sources.key_of(db, prescriptions.prescription(db, rx["prescription_id"]))
    assert keys_before is None
    out = sources.backfill(db, actor=actor)
    assert out["linked"] == 1
    after = prescriptions.prescription(db, rx["prescription_id"])
    assert after["source_id"] is not None
    assert sources.key_of(db, after) == after["source_id"]
    # a second run links nothing new
    assert sources.backfill(db, actor=actor)["linked"] == 0
    # reads for the picker
    assert sources.for_patient(db, patient)[0]["name"] == "合成病院"
    # a source only a voided prescription used is not offered first
    voided = _rx(db, patient, actor, "合成診療所", "")
    assert {row["name"] for row in sources.for_patient(db, patient)} == {"合成病院", "合成診療所"}
    prescriptions.void(db, voided["prescription_id"], "entry_error", "", expected_version=1, actor=actor)
    assert [row["name"] for row in sources.for_patient(db, patient)] == ["合成病院"]
    with pytest.raises(RuntimeError):
        sources.backfill_tx(db, actor=actor)
    with pytest.raises(RuntimeError):
        sources.link_or_create_tx(db, "合成病院")

"""Copying prescriptions: fixed-format text with its output record, drafts from any row, wrong-patient re-entry."""
import pytest

import homecare_catalog
import homecare_records as records
import homecare_store
import pharmacy_copy as copying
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


def _patient(db, actor, name="合成 花子"):
    return records.create(db, "patient", {"name": name, "phone": "000"}, actor=actor, registry=REGISTRY)["patient_id"]


def _rx(db, patient, actor, issued_on="2026-11-20", lines=None, institution="合成病院"):
    return prescriptions.create(db, {"patient_id": patient, "issued_on": issued_on, "institution": institution,
                                     "lines": lines or [{"drug_name": "合成錠A", "dose": "1回1錠", "usage": "1日3回 朝昼夕食後", "days": 14}]},
                                actor=actor)


def test_the_three_formats_are_fixed_and_repeatable(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    previous = _rx(db, patient, actor, "2026-10-01")
    current = _rx(db, patient, actor, "2026-11-01",
                  lines=[{"drug_name": "合成錠A", "dose": "1回2錠", "usage": "1日3回 朝昼夕食後", "days": 14},
                         {"drug_name": "合成錠B", "days": 7}])
    full = copying.copy_text(db, current["prescription_id"], "full", actor=actor)["text"]
    assert full == copying.copy_text(db, current["prescription_id"], "full", actor=actor)["text"]  # same every time
    assert "処方日 2026-11-01" in full and "合成病院" in full
    assert "合成錠A 1回1錠" not in full  # the new dose is in, the old is not
    assert "合成錠A 1回2錠 1日3回 朝昼夕食後 14日分" in full and "合成錠B 7日分" in full
    assert full.startswith("患者名 合成 花子\n")  # the copy says whose it is (#684 decision)
    diff = copying.copy_text(db, current["prescription_id"], "diff", actor=actor)["text"]
    assert "変更 合成錠A" in diff and "1回1錠 → 1回2錠" in diff
    assert "追加 合成錠B" in diff
    first = copying.copy_text(db, previous["prescription_id"], "diff", actor=actor)["text"]
    assert "比べる前回の処方はありません" in first
    line = copying.copy_text(db, current["prescription_id"], "line", position=2, actor=actor)["text"]
    assert line == "患者名 合成 花子\n合成錠B 7日分"
    # the output record carries ids, format, actor and time — never the text
    events = db.execute("SELECT * FROM output_events WHERE report='pharmacy.prescription.copy-text'").fetchall()
    assert len(events) == 5
    assert events[0]["fieldset"] in ("full", "diff", "line") and events[0]["actor_staff_id"] == actor
    assert full not in events[0]["scope_json"]


def test_voided_prescriptions_say_so_and_copies_dont_change_records(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    rx = _rx(db, patient, actor)
    prescriptions.void(db, rx["prescription_id"], "wrong_patient", "別の患者", expected_version=1, actor=actor)
    after = prescriptions.prescription(db, rx["prescription_id"])
    text = copying.copy_text(db, rx["prescription_id"], "full", actor=actor)["text"]
    assert text.startswith("患者名 ") and "\n取消し済み（患者の取り違え）" in text
    # copying never moves the record
    assert prescriptions.prescription(db, rx["prescription_id"])["version"] == after["version"]
    with pytest.raises(RuntimeError):
        copying.copy_text_tx(db, rx["prescription_id"], "full", actor=actor)
    with pytest.raises(records.InvalidFields):
        copying.copy_text(db, rx["prescription_id"], "unknown", actor=actor)


def test_drafts_from_any_row_and_the_wrong_patient_gate(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    other = _patient(db, actor, "合成 次郎")
    rx = _rx(db, patient, actor)
    # a draft inside the same patient carries the source id
    draft = prescriptions.create(db, {"patient_id": patient, "issued_on": "2026-11-25", "copied_from": rx["prescription_id"],
                                      "lines": [{"drug_name": "合成錠A"}]}, actor=actor)
    assert draft["copied_from"] == rx["prescription_id"]
    # across patients only a wrong-patient void allows the re-entry
    with pytest.raises(ValueError, match="copy_not_allowed"):
        prescriptions.create(db, {"patient_id": other, "issued_on": "2026-11-25", "copied_from": rx["prescription_id"],
                                  "lines": [{"drug_name": "合成錠A"}]}, actor=actor)
    prescriptions.void(db, rx["prescription_id"], "duplicate", "", expected_version=1, actor=actor)
    with pytest.raises(ValueError, match="copy_not_allowed"):
        prescriptions.create(db, {"patient_id": other, "issued_on": "2026-11-25", "copied_from": rx["prescription_id"],
                                  "lines": [{"drug_name": "合成錠A"}]}, actor=actor)
    # restore then void as wrong_patient: the gate opens
    current = prescriptions.prescription(db, rx["prescription_id"])
    prescriptions.restore(db, rx["prescription_id"], "間違いだった", expected_version=current["version"], actor=actor)
    current = prescriptions.prescription(db, rx["prescription_id"])
    prescriptions.void(db, rx["prescription_id"], "wrong_patient", "別の患者に入れた", expected_version=current["version"], actor=actor)
    reentered = prescriptions.create(db, {"patient_id": other, "issued_on": "2026-11-25", "copied_from": rx["prescription_id"],
                                          "lines": [{"drug_name": "合成錠A"}]}, actor=actor)
    assert reentered["patient_id"] == other and reentered["copied_from"] == rx["prescription_id"]


def test_lines_of_the_same_drug_stay_apart(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    _rx(db, patient, actor, "2026-10-01",
        lines=[{"drug_name": "合成錠A", "dose": "1回1錠", "usage": "朝食後", "days": 14},
               {"drug_name": "合成錠A", "dose": "1回1錠", "usage": "夕食後", "days": 14}])
    current = _rx(db, patient, actor, "2026-11-01",
                  lines=[{"drug_name": "合成錠A", "dose": "1回1錠", "usage": "朝食後", "days": 14},
                         {"drug_name": "合成錠A", "dose": "1回2錠", "usage": "夕食後", "days": 14},
                         {"drug_name": "合成錠A", "dose": "1回1錠", "usage": "夕食後", "days": 14}])
    diff = copying.copy_text(db, current["prescription_id"], "diff", actor=actor)["text"]
    assert "変更 合成錠A（用量 1回1錠 → 1回2錠）" in diff
    assert "追加 合成錠A 1回1錠 夕食後 14日分" in diff
    # identical lines are each addressable by position; an out-of-range position is not found
    assert copying.line_text(current, 3) == "合成錠A 1回1錠 夕食後 14日分"
    with pytest.raises(ValueError, match="not_found"):
        copying.line_text(current, 4)

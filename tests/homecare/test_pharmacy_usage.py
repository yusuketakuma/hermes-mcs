"""Usage parsing: fixed spellings read into line fields, everything else comes back empty and unread."""
import pytest

import homecare_catalog
import homecare_records as records
import homecare_store
import pharmacy_prescriptions as prescriptions
import pharmacy_usage as usage

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def test_the_rule_table_reads_the_fixed_spellings():
    # 1日の回数と時点
    out = usage.read("", "1日3回 朝昼夕食後に服用")
    assert out["line_kind"] == "regular" and out["per_day"] == 3
    assert out["timings"] == ["waking" if False else "morning", "noon", "evening"] or set(out["timings"]) == {"morning", "noon", "evening"}
    assert out["unread"] == []
    # 1回量×回数から1日の量
    out = usage.read("1回2錠", "1日3回 朝昼夕食後")
    assert out["daily_quantity"] == 6.0 and out["quantity_unit"] == "錠"
    # 1日量の直接の書き方
    out = usage.read("", "1日4錠 2回に分けて")
    assert out["daily_quantity"] == 4.0 and out["per_day"] == 2
    # 頓用は頓用であって毎日の薬ではない
    out = usage.read("", "疼痛時 1回1錠 頓服")
    assert out["line_kind"] == "prn" and out["timings"] == []
    # 外用と注射
    assert usage.read("", "1日1回 貼付").get("line_kind") == "topical"
    assert usage.read("", "週1回 自己注射").get("line_kind") == "injection"
    assert usage.read("", "週1回 自己注射").get("interval_days") == 7
    assert usage.read("", "隔日 1回1錠").get("interval_days") == 2
    # 読めない型は空で返る（推測で埋めない）
    out = usage.read("", "だんだん減らして")
    assert out["line_kind"] == "" and out["per_day"] is None and out["unread"]
    assert usage.read("", "")["unread"] == []


def _staff(db):
    return records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                          actor=None, registry=REGISTRY)["staff_id"]


def _patient(db, actor):
    return records.create(db, "patient", {"name": "合成 花子", "phone": "000"}, actor=actor, registry=REGISTRY)["patient_id"]


def test_lines_carry_the_fields_and_validate(db):
    actor = _staff(db)
    patient = _patient(db, actor)
    rx = prescriptions.create(db, {"patient_id": patient, "issued_on": "2026-11-20", "lines": [
        {"drug_name": "合成錠", "usage": "1日3回 朝昼夕食後", "line_kind": "regular",
         "timings": ["evening", "morning", "morning", "noon"], "per_day": 3, "daily_quantity": 3.0,
         "quantity_unit": "錠", "usage_read": "rule"}]}, actor=actor)
    line = prescriptions.prescription(db, rx["prescription_id"])["lines"][0]
    assert line["timings"] == ["evening", "morning", "noon"]  # sorted, deduplicated
    assert line["line_kind"] == "regular" and line["usage_read"] == "rule"
    # rows without any of it stay valid, with nothing guessed
    plain = prescriptions.create(db, {"patient_id": patient, "issued_on": "2026-11-21", "lines": [{"drug_name": "合成錠B"}]}, actor=actor)
    line = prescriptions.prescription(db, plain["prescription_id"])["lines"][0]
    assert line["line_kind"] == "" and line["timings"] == [] and line["per_day"] is None and line["usage_read"] == ""
    # validation
    for bad_line, field in (({"drug_name": "x", "line_kind": "unknown"}, "line_kind"),
                            ({"drug_name": "x", "timings": ["midnight"]}, "timings"),
                            ({"drug_name": "x", "per_day": 0}, "per_day"),
                            ({"drug_name": "x", "per_day": 25}, "per_day"),
                            ({"drug_name": "x", "daily_quantity": -1}, "daily_quantity"),
                            ({"drug_name": "x", "daily_quantity": 1.0}, "quantity_unit"),
                            ({"drug_name": "x", "interval_days": 0}, "interval_days"),
                            ({"drug_name": "x", "usage_read": "auto"}, "usage_read")):
        with pytest.raises(records.InvalidFields) as error:
            prescriptions.create(db, {"patient_id": patient, "issued_on": "2026-11-22", "lines": [bad_line]}, actor=actor)
        assert any(field in name for name in error.value.fields)


def test_every_meal_and_the_prn_ceiling():
    import pharmacy_usage
    every = pharmacy_usage.read("1回1錠", "毎食後")
    assert every["timings"] == ["morning", "noon", "evening"] and every["unread"] == []
    assert every["line_kind"] == "regular"
    prn = pharmacy_usage.read("1回1錠", "頓服 1日3回まで")
    assert prn["line_kind"] == "prn" and prn["per_day"] is None and prn["daily_quantity"] is None

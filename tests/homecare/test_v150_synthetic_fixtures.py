"""Fixture-only validation for the fully synthetic v1.5.0 home-care assets."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
EVALUATION = ROOT / "evaluation" / "v150_homecare"
IMPORT_FILES = ROOT / "evaluation" / "v150_import_files"
GENERATOR = ROOT / "tests" / "fixtures" / "v150_homecare" / "v150_homecare_generator.py"


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_facility_fixture_keeps_the_required_confusing_premises():
    data = load_json(EVALUATION / "facility_synthetic.json")
    assert data["synthetic"] is True and "完全合成" in data["notice"]
    assert len(data["facilities"]) == 2
    assert [len(facility["units"]) for facility in data["facilities"]] == [3, 2]
    assert len(data["residents"]) == 30
    assert len(data["posts"]) == 84
    assert len({post["author_role"] for post in data["posts"]}) >= 6
    assert {post["expected_scope"] for post in data["posts"]} >= {
        "resident", "multiple_residents", "facility_wide", "staff_only", "ambiguous_resident", "quoted_repost",
    }
    expected = data["expected"]
    residents = {row["resident_id"]: row for row in data["residents"]}
    for group in expected["same_family_groups"]:
        names = [residents[ref]["display_name"].split()[0] for ref in group["resident_refs"]]
        assert len(set(names)) == 1
    assert len(residents[expected["room_change"]]["room_history"]) == 2
    transfer_units = {row["unit_id"] for row in residents[expected["unit_transfer"]]["room_history"]}
    assert len(transfer_units) == 2
    statuses = {(row["resident_id"], row["kind"]) for row in data["resident_status_periods"]}
    assert (expected["hospitalized"], "hospitalization") in statuses
    assert (expected["away"], "overnight_away") in statuses
    assert residents[expected["shared_room_pair"][0]]["shared_room_with"] == expected["shared_room_pair"][1]
    assert {post.get("confirmation_pattern") for post in data["posts"]} >= set(expected["confirmation_patterns"])
    assert all("【合成投稿" in post["body"] for post in data["posts"])
    assert all("施設記号" in facility["name"] for facility in data["facilities"])


def test_resident_matching_asset_and_rules_baseline_report_wrong_assignment_count():
    cases = load_json(EVALUATION / "resident_matching_cases.json")
    baseline = load_json(EVALUATION / "resident_matching_rules_baseline.json")
    assert cases["synthetic"] is True and len(cases["cases"]) == 60
    assert len(cases["resident_directory"]) == 8
    assert baseline["mode"] == "rules_only"
    assert baseline["wrong_resident_assignment_count"] == 0
    assert baseline["posts"] == 60
    assert baseline["post_exact_match_rate"] is not None
    assert cases["llm_comparison"]["status"] == "harness_only_not_measured"

    spec = importlib.util.spec_from_file_location("resident_matching_eval", ROOT / "evaluation" / "resident_matching_eval.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    metrics = module.evaluate(cases, lambda case: module.rule_match(case["body"], cases["resident_directory"]))
    assert metrics["wrong_resident_assignment_count"] == baseline["wrong_resident_assignment_count"]
    assert metrics["post_exact_match_rate"] == baseline["post_exact_match_rate"]


def test_visit_schedule_fixture_covers_prescription_and_schedule_boundaries():
    data = load_json(EVALUATION / "visit_schedule_synthetic.json")
    assert data["synthetic"] is True and "完全合成" in data["notice"]
    assert len(data["patients"]) == 56
    assert len(data["staff"]) == 8
    assert data["scale"]["individual_home_patients"] == 40
    assert data["scale"]["weeks"] == 12
    assert sum(patient["home_kind"] == "individual_home" for patient in data["patients"]) == 40
    first_series = [prescription for prescription in data["prescriptions"] if prescription["patient_id"] == "HC001" and prescription["prescription_id"].startswith("RX001")]
    assert [prescription["issued_on"] for prescription in first_series] == ["2027-11-06", "2027-12-04", "2028-01-01", "2028-01-29"]
    same_day = [prescription for prescription in data["prescriptions"] if prescription["patient_id"] == "HC002" and prescription["issued_on"] == "2028-01-03"]
    assert len(same_day) >= 2 and {prescription["kind"] for prescription in same_day} == {"regular", "temporary"}
    assert any(prescription["issued_on"] == "2027-12-30" and prescription["days"] == 14 for prescription in data["prescriptions"])
    assert {example["document_kind"] for example in data["document_examples"]} == {"prescription", "nursing_instruction", "care_plan"}
    assert all(example["gold_candidates"] and example["text"].startswith("【合成") for example in data["document_examples"])
    boundary_ids = {case["case_id"] for case in data["prescription_outlook_boundary_cases"]}
    assert boundary_ids == {f"OUT-{index:03d}" for index in range(1, 15)}
    flags = {flag for case in data["prescription_outlook_boundary_cases"] for flag in case["expected"].get("flags", [])}
    assert {
        "month_end", "leap_day", "medication_start_missing", "excluded_line_kind", "days_vary", "start_dates_vary",
        "multiple_institutions", "cancelled", "included_line_kind_exception", "dose_count_not_days", "manual_override",
        "temporary_does_not_replace", "residual_use_per_drug", "residual_auto_decrement", "pharmacist_confirmation_required",
    } <= flags
    assert any(len(prescription["lines"]) == 30 for prescription in data["prescriptions"])
    assert any(prescription["days"] == 365 for prescription in data["prescriptions"])
    assert any(prescription["issued_on"] == "2028-02-28" for prescription in data["prescriptions"])
    assert any(prescription["cancelled"] for prescription in data["prescriptions"])
    assert any(prescription["kind"] == "temporary" for prescription in data["prescriptions"])
    assert any(prescription["kind"] == "regular" for prescription in data["prescriptions"])
    assert any(line.get("started_on") for prescription in data["prescriptions"] for line in prescription["lines"])
    assert any(line.get("residual_use") for prescription in data["prescriptions"] for line in prescription["lines"])
    assert any("表記揺れ" in prescription["institution"] for prescription in data["prescriptions"])
    schedule_flags = {case["expected_flag"] for case in data["schedule_examples"]}
    assert {
        "staff_overlap", "patient_absent", "preference_conflict", "frequency_exceeded", "hospitalized",
        "planned_date_passed", "staff_unassigned", "patient_inactive", "date_boundary",
    } == schedule_flags
    assert any(case.get("hard_negative") == "negation" for case in data["inference_examples"])


def test_import_file_fixture_is_explicitly_generic_and_hashes_match_manifest():
    manifest = load_json(IMPORT_FILES / "manifest.json")
    assert manifest["synthetic"] is True
    assert "not_nsips" in manifest["format_status"]
    assert manifest["cases"]["normal_generic_resend.csv"]["expect"] == "duplicate_of_normal"
    for name in manifest["cases"]:
        assert (IMPORT_FILES / name).is_file()
    root_manifest = load_json(EVALUATION / "manifest.json")
    for rel, row in root_manifest["files"].items():
        path = EVALUATION.parent / rel
        assert hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]
        assert path.stat().st_size == row["bytes"]
    normal = (IMPORT_FILES / "normal_generic.csv").read_bytes()
    assert normal == (IMPORT_FILES / "normal_generic_resend.csv").read_bytes()
    assert b"not NSIPS" in normal
    assert b"\x82" in (IMPORT_FILES / "mojibake_generic.csv").read_bytes()


def test_fixture_generation_is_deterministic():
    result = subprocess.run(
        [sys.executable, str(GENERATOR), "--check"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_facility_fixture_loads_into_temporary_homecare_and_original_ledgers(tmp_path):
    import common_testkit
    import homecare_testkit

    db = homecare_testkit.connect(tmp_path / "homecare.db")
    ledger_db = common_testkit.make_ledger(tmp_path)
    try:
        actor = homecare_testkit.first_staff(db)["staff_id"]
        loaded = homecare_testkit.load_facility_fixture(db, actor, ledger_db=ledger_db)
        assert len(loaded["facility_ids"]) == 2
        assert len(loaded["unit_ids"]) == 5
        assert len(loaded["patient_ids"]) == 30
        assert len(loaded["prescription_ids"]) == 6
        assert len(loaded["round_ids"]) == 2
        assert len(loaded["visit_ids"]) > 2
        assert sum(len(rows) for rows in loaded["posts_by_project"].values()) == 84
        assert db.execute("SELECT count(*) FROM facilities").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM facility_units").fetchone()[0] == 5
        assert db.execute("SELECT count(*) FROM patients").fetchone()[0] == 30
        assert db.execute("SELECT count(*) FROM patient_residencies").fetchone()[0] >= 30
        assert db.execute("SELECT count(*) FROM pharmacy_prescriptions").fetchone()[0] == 6
        assert db.execute("SELECT count(*) FROM patient_absences").fetchone()[0] == 2
        assert ledger_db.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 84
    finally:
        ledger_db.close()
        db.close()


def test_v150_documents_and_label_definitions_are_aligned():
    required_docs = [
        ROOT / "docs" / "specs" / "homecare-patient-unit.md",
        ROOT / "docs" / "specs" / "facility-home-care-primary-sources.md",
        ROOT / "docs" / "specs" / "visit-outlook-dates.md",
        ROOT / "docs" / "specs" / "visit-prescription-primary-sources.md",
        ROOT / "docs" / "specs" / "homecare-local-inference.md",
        ROOT / "docs" / "roadmap" / "nsips-import-research.md",
        ROOT / "docs" / "guides" / "HOMECARE_PILOT_INTERVIEW.md",
        ROOT / "docs" / "guides" / "compliance" / "MCS_WRITE_INQUIRY.md",
    ]
    assert all(path.is_file() for path in required_docs)
    facility_roadmap = (ROOT / "docs" / "roadmap" / "facility-home-care.md").read_text(encoding="utf-8")
    scheduling_roadmap = (ROOT / "docs" / "roadmap" / "visit-scheduling.md").read_text(encoding="utf-8")
    assert "homecare-patient-unit.md" in facility_roadmap
    assert "facility-home-care-primary-sources.md" in facility_roadmap
    assert "visit-outlook-dates.md" in scheduling_roadmap
    assert "visit-prescription-primary-sources.md" in scheduling_roadmap
    assert "homecare-local-inference.md" in scheduling_roadmap
    assert "nsips-import-research.md" in scheduling_roadmap
    assert "MCS_WRITE_INQUIRY.md" in scheduling_roadmap
    labels = json.loads((ROOT / ".github" / "labels.json").read_text(encoding="utf-8"))["labels"]
    by_name = {row["name"]: row for row in labels}
    assert "v1.5.0" in by_name and by_name["v1.5.0"]["description"] == "版: v1.5.0 に入れる"
    assert "homecare" in by_name
    labeler = (ROOT / ".github" / "labeler.yml").read_text(encoding="utf-8")
    assert "mcs/homecare/**" in labeler
    module_contract = (ROOT / "docs" / "specs" / "homecare-module-contract.md").read_text(encoding="utf-8")
    for word in ["outlook_kinds", "notices", "schedule_checks", "importers", "suggesters", "drafters", "outputs", "event_kinds", "system_actors"]:
        assert word in module_contract

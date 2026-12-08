"""Input-aware derive scheduling for medication mapping and jobs-only ticks."""
import hashlib
import time
from types import SimpleNamespace

import drug_map
import extract
import mcs_signals
import rollup
import run_check
import run_derive
from medications_testkit import _dictionary, _seed, store as store  # noqa: F401


def test_completed_medication_mapping_is_skipped_when_inputs_and_dictionary_are_unchanged(
        store, tmp_path, monkeypatch):
    _dictionary(tmp_path)
    path = tmp_path / "fictional-drug-map.json"
    config = {"drug_map": {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}}
    _seed(store)
    monkeypatch.setattr(run_check.time, "monotonic", lambda: 1)
    monkeypatch.setattr(extract, "run_pending", lambda *args, **kwargs: {"done": 0, "pids": []})
    monkeypatch.setattr(mcs_signals, "evaluate", lambda *args, **kwargs: {"errors": []})
    monkeypatch.setattr(rollup, "rebuild_many", lambda *args, **kwargs: 1)
    calls = []
    real_derive = drug_map.derive

    def counted(*args, **kwargs):
        calls.append(1)
        return real_derive(*args, **kwargs)

    monkeypatch.setattr(drug_map, "derive", counted)
    first = {"errors": []}
    run_derive.stage_derive(store, first, 100, config, llm_budget_cap=0)
    assert first["errors"] == []
    assert first["drug_map"]["done"] == 1

    second = {"errors": []}
    run_derive.stage_derive(store, second, 100, config, llm_budget_cap=0)
    assert len(calls) == 1
    assert second["drug_map"]["skipped"] == "unchanged"
    assert second["drug_map"]["status"] == "ok"


def _tick_args():
    return SimpleNamespace(jobs_only=True, no_notify=True, metadata_shadow=False)


def _patch_inert_tick(monkeypatch):
    monkeypatch.setattr(run_check, "_semantic_enabled", lambda *args: False)
    monkeypatch.setattr(run_check, "_semantic_seeding", lambda cfg: False)
    monkeypatch.setattr(run_check, "_notify_max_age_s", lambda cfg, result: None)
    monkeypatch.setattr(run_check, "_code_changed", lambda result: False)
    monkeypatch.setattr(run_check, "_deliver", lambda *args, **kwargs: None)
    monkeypatch.setattr(run_check, "_run_semantic", lambda *args, **kwargs: None)
    monkeypatch.setattr(run_check, "_rotate_logs", lambda result: None)
    monkeypatch.setattr(run_check, "_housekeeping", lambda result: None)
    monkeypatch.setattr(run_check, "_finish_run", lambda *args, **kwargs: "ok")
    monkeypatch.setattr(run_check, "_write_health", lambda *args, **kwargs: None)
    monkeypatch.setattr(run_check.local_backup, "backup_overdue", lambda: False)


def test_jobs_only_without_input_writes_skips_derive(store, monkeypatch):
    _patch_inert_tick(monkeypatch)
    monkeypatch.setattr(run_check, "_collect_or_drain", lambda *args, **kwargs: None)

    def derive_should_not_run(*args, **kwargs):
        raise AssertionError("derive ran without an input write")

    monkeypatch.setattr(run_derive, "stage_derive", derive_should_not_run)
    result = {"errors": [], "account_mismatch": True}
    run_check._run_tick_stages(None, store, _tick_args(), {}, result,
                               time.monotonic() + 30, "run", None, None)
    assert result["derive"] == {"skipped": "jobs_data_unchanged"}
    assert "derive" in result["stage_elapsed_s"]


def test_jobs_only_with_an_input_write_runs_derive(store, monkeypatch):
    _patch_inert_tick(monkeypatch)

    def write_input(*args, **kwargs):
        with store.db:
            store.db.execute(
                "INSERT OR IGNORE INTO patients(project_id,is_archived,created_at,last_seen) "
                "VALUES (91,0,1,1)")

    monkeypatch.setattr(run_check, "_collect_or_drain", write_input)
    called = []
    monkeypatch.setattr(run_derive, "stage_derive",
                        lambda *args, **kwargs: called.append(1) or {"done": 0})
    result = {"errors": [], "account_mismatch": True}
    run_check._run_tick_stages(None, store, _tick_args(), {}, result,
                               time.monotonic() + 30, "run", None, None)
    assert called == [1]
    assert result.get("derive") != {"skipped": "jobs_data_unchanged"}

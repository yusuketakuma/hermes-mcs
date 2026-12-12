"""Input-aware derive scheduling for medication mapping and jobs-only ticks."""
import hashlib
import json
import sqlite3
import time
from copy import deepcopy
from types import SimpleNamespace

import pytest

import drug_map
import extract
import mcs_signals
import rollup
import run_check
import run_derive
from extract_testkit import _hash, _message
from inference_version import CURRENT_VERSION, VERSION_KEY
from medications_testkit import DOCUMENT, _dictionary, _seed, store as store  # noqa: F401

POSTED = "2026-09-19T00:00:00+09:00"
QUOTE = "本人はキラナを開始し服用しています。"


def _config(tmp_path, document=None):
    _dictionary(tmp_path, document)
    path = tmp_path / "fictional-drug-map.json"
    return {"drug_map": {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}}


def _inert_derive_stages(monkeypatch):
    monkeypatch.setattr(run_check.time, "monotonic", lambda: 1)
    monkeypatch.setattr(extract, "run_pending", lambda *args, **kwargs: {"done": 0, "pids": []})
    monkeypatch.setattr(mcs_signals, "evaluate", lambda *args, **kwargs: {"errors": []})
    monkeypatch.setattr(rollup, "rebuild_many", lambda *args, **kwargs: 1)


def _tick(store, config):
    result = {"errors": []}
    run_derive.stage_derive(store, result, 100, config, llm_budget_cap=0)
    return result["drug_map"]


def _cut_after_first_message(monkeypatch, real_derive):
    """derive whose clock passes its deadline after it examined one message."""
    def derive(ledger, dictionary, *, deadline=None, **kwargs):
        ticks = iter(range(1000))
        clock = SimpleNamespace(monotonic=lambda: next(ticks), time=time.time)
        with monkeypatch.context() as patch:
            patch.setattr(drug_map, "time", clock)
            return real_derive(ledger, dictionary, deadline=2, **kwargs)
    return derive


def _add_meds(store, mid):
    """A new extraction for an already stored message (QUOTE is its body)."""
    meds = [{"name": "キラナ", "action": "start", "subject": "patient", "status": "current",
             "negated": False, "unverified": False, "evidence": QUOTE}]
    store.artifact_add("extract_llm", json.dumps({"meds": meds}), project_id=1, message_id=mid,
                       meta={VERSION_KEY: CURRENT_VERSION, "hash": _hash(store, mid),
                             "engine_version": 4})


def _mapped(store, mid):
    return store.db.execute("SELECT 1 FROM artifacts WHERE kind=? AND message_id=?",
                            (drug_map.KIND, mid)).fetchone() is not None


def _seed_unextracted_first(store):
    store.save_messages([_message(mid=1, body=QUOTE, posted_at=POSTED)])
    _seed(store, mid=2)
    _seed(store, mid=3)


def test_completed_medication_mapping_is_skipped_when_inputs_and_dictionary_are_unchanged(
        store, tmp_path, monkeypatch):
    config = _config(tmp_path)
    _seed(store)
    _inert_derive_stages(monkeypatch)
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


def test_resumed_walk_marks_only_the_cycle_start_inputs_complete(store, tmp_path, monkeypatch):
    """An extraction written before the cursor during a cut cycle is mapped by
    the next cycle instead of being marked complete by the resumed walk."""
    config = _config(tmp_path)
    _seed_unextracted_first(store)
    _inert_derive_stages(monkeypatch)
    real_derive = drug_map.derive

    monkeypatch.setattr(drug_map, "derive", _cut_after_first_message(monkeypatch, real_derive))
    assert _tick(store, config)["status"] == "partial"
    assert drug_map.read_annotation_progress(store.db)["cursor"] == 1

    _add_meds(store, 1)
    monkeypatch.setattr(drug_map, "derive", real_derive)
    resumed = _tick(store, config)
    assert resumed["status"] == "ok" and "skipped" not in resumed
    assert not _mapped(store, 1)

    rescanned = _tick(store, config)
    assert "skipped" not in rescanned
    assert _mapped(store, 1)
    assert _tick(store, config)["skipped"] == "unchanged"


@pytest.mark.parametrize("restart", ["dictionary_changed", "progress_invalid"])
def test_restarted_walk_does_not_inherit_the_cut_cycle_fingerprint(
        store, tmp_path, monkeypatch, restart):
    """A walk that drug_map restarts at cursor 0 begins a new cycle with
    this tick's fingerprint and dictionary generation."""
    config = _config(tmp_path)
    _seed_unextracted_first(store)
    _inert_derive_stages(monkeypatch)
    real_derive = drug_map.derive

    monkeypatch.setattr(drug_map, "derive", _cut_after_first_message(monkeypatch, real_derive))
    assert _tick(store, config)["status"] == "partial"

    _add_meds(store, 1)
    if restart == "dictionary_changed":
        document = deepcopy(DOCUMENT)
        document["dict_id"] = "fictional-v2"
        config = _config(tmp_path, document)
    else:
        with store.db:
            store.db.execute("UPDATE artifacts SET content='{broken' WHERE kind=?",
                             (drug_map.PROGRESS_KIND,))
    monkeypatch.setattr(drug_map, "derive", real_derive)
    restarted = _tick(store, config)
    assert restarted["status"] == "ok" and "skipped" not in restarted
    assert _mapped(store, 1)
    assert _tick(store, config)["skipped"] == "unchanged"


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


def test_jobs_only_ignores_a_resident_workers_input_write(store, monkeypatch):
    _patch_inert_tick(monkeypatch)

    def write_input_on_another_connection(*args, **kwargs):
        path = store.db.execute('PRAGMA database_list').fetchone()[2]
        external = sqlite3.connect(path)
        try:
            external.execute(
                "INSERT INTO patients(project_id,is_archived,created_at,last_seen) "
                "VALUES (92,0,1,1)")
            external.commit()
        finally:
            external.close()

    monkeypatch.setattr(run_check, "_collect_or_drain", write_input_on_another_connection)

    def derive_should_not_run(*args, **kwargs):
        raise AssertionError("derive ran for another worker's input write")

    monkeypatch.setattr(run_derive, "stage_derive", derive_should_not_run)
    result = {"errors": [], "account_mismatch": True}
    run_check._run_tick_stages(None, store, _tick_args(), {}, result,
                               time.monotonic() + 30, "run", None, None)
    assert result["derive"] == {"skipped": "jobs_data_unchanged"}


def test_input_write_probe_ignores_bookkeeping_artifacts(store):
    import derive_inputs

    with derive_inputs.input_write_probe(store.db) as probe:
        store.artifact_add("cloud_usage_pruned_before", "{}")
        assert not probe.wrote_input()
        store.artifact_add("signal_policy_v1", "{}")
        assert probe.wrote_input()

def test_input_write_probe_forgets_a_rolled_back_write(store):
    import derive_inputs

    with derive_inputs.input_write_probe(store.db) as probe:
        store.db.execute("BEGIN")
        store.db.execute(
            "INSERT INTO patients(project_id,is_archived,created_at,last_seen) "
            "VALUES (93,0,1,1)")
        store.db.rollback()
        assert not probe.wrote_input()

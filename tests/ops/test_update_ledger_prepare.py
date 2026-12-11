"""ledger_prepare stage (#898): the first write-mode ledger open of an apply
happens while the drainers are still quiesced — before restart_agents — so
additive index builds never hold the write lock against restarted writers.
Synthetic only: a temp ledger and recorded stubs, never the real pipeline."""
import json

import pytest

import update_runtime_migration
from update_lifecycle_context import UpdateError


def _state(tmp_path):
    return {"stages": [], "applied": [],
            "applying": {"sha": "0" * 40, "tag": "v9.9.9", "prev_sha": "1" * 40,
                         "backup_path": None}}


def _stub_pipeline(monkeypatch, tmp_path, calls):
    monkeypatch.setattr(update_runtime_migration, "_plan_runtime_migration", lambda state: None)
    monkeypatch.setattr(update_runtime_migration, "_prepare_run_log", lambda promote=True: None)
    monkeypatch.setattr(update_runtime_migration, "_services_reconcile", lambda: None)
    monkeypatch.setattr(update_runtime_migration, "_enable_log_rotation", lambda: None)
    monkeypatch.setattr(update_runtime_migration, "_postcheck", lambda state, sha: [])
    monkeypatch.setattr(update_runtime_migration.update_migrations,
                        "migrate_cloud_budget_defaults", lambda home: None)
    monkeypatch.setattr(update_runtime_migration, "restart_agents",
                        lambda: calls.append("restart_agents") or [])
    stages = []

    def fake_journal(state, stage):
        stages.append(stage)
        state["stages"].append({"stage": stage, "at": 0.0})
        calls.append("journal:" + stage)
    monkeypatch.setattr(update_runtime_migration, "journal", fake_journal)
    return stages


def _make_ledger(tmp_path, monkeypatch):
    import ledger as ledger_module
    import update_lifecycle_context
    path = str(tmp_path / "ledger.db")
    db = ledger_module.Ledger(path)
    db.db.close()
    monkeypatch.setattr(update_lifecycle_context, "LEDGER", path)
    return path


def test_ledger_prepare_runs_before_restart_agents(tmp_path, monkeypatch):
    calls = []
    _stub_pipeline(monkeypatch, tmp_path, calls)
    _make_ledger(tmp_path, monkeypatch)
    monkeypatch.setenv("MCS_UPDATE_POST_MERGE", "0" * 40)
    update_runtime_migration._post_merge(_state(tmp_path))
    assert "journal:ledger_prepare" in calls
    assert calls.index("journal:ledger_prepare") < calls.index("restart_agents"), calls
    order = [c.split(":", 1)[-1] for c in calls if c.startswith("journal:")]
    assert order == ["services", "ledger_prepare", "restart", "postcheck"], order


def test_ledger_prepare_gate_failure_never_restarts(tmp_path, monkeypatch):
    calls = []
    _stub_pipeline(monkeypatch, tmp_path, calls)
    import update_lifecycle_context
    # gate mismatch: the ledger path does not exist at all
    monkeypatch.setattr(update_lifecycle_context, "LEDGER", str(tmp_path / "missing.db"))
    with pytest.raises(UpdateError, match="ledger_prepare_failed"):
        update_runtime_migration._post_merge(_state(tmp_path))
    assert "restart_agents" not in calls
    assert "journal:restart" not in calls


def test_ledger_prepare_open_failure_never_restarts(tmp_path, monkeypatch):
    calls = []
    _stub_pipeline(monkeypatch, tmp_path, calls)
    path = _make_ledger(tmp_path, monkeypatch)
    # incompatible (corrupted header) ledger passes os.stat but fails the live probe
    with open(path, "r+b") as stream:
        stream.write(b"z" * 16)
    with pytest.raises(UpdateError, match="ledger_prepare_failed"):
        update_runtime_migration._post_merge(_state(tmp_path))
    assert "restart_agents" not in calls


def test_ledger_prepare_is_idempotent_on_resume(tmp_path, monkeypatch):
    """An interrupted apply re-runs the post-merge child from the top; the
    repeated write-mode open must be a harmless no-op (IF NOT EXISTS)."""
    calls = []
    _stub_pipeline(monkeypatch, tmp_path, calls)
    _make_ledger(tmp_path, monkeypatch)
    state = _state(tmp_path)
    update_runtime_migration._post_merge(json.loads(json.dumps(state)))
    # resume: same synthetic ledger, second full pass
    calls.clear()
    update_runtime_migration._post_merge(json.loads(json.dumps(state)))
    assert "journal:ledger_prepare" in calls
    assert "journal:postcheck" in calls

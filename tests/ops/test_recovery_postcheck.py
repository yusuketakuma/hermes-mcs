"""recovery_postcheck: 復旧の「適用済み」に対する1回だけの事後検証。"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "mcs", "ops"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "mcs", "core"))

import recovery_postcheck  # noqa: E402


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(data, fh)


def _state(cid="c1", sha="abc123", at=1000.0, postcheck="pending"):
    return {"executed": {cid: {"result": "applied", "at": at, "postcheck": postcheck}},
            "applied": [{"command_id": cid, "sha": sha}]}


def test_pending_entry_requires_settle(monkeypatch, tmp_path):
    state_file = tmp_path / "update_state.json"
    _write(state_file, _state(at=1000.0))
    monkeypatch.setattr(recovery_postcheck, "UPDATE_STATE", str(state_file))
    monkeypatch.setattr(recovery_postcheck, "RESULT_FILE", str(tmp_path / "rp.json"))
    # too fresh: nothing due
    assert recovery_postcheck.verify_pending(now=1000.0 + 3600) is None
    # settled: attempts verification
    monkeypatch.setattr(recovery_postcheck, "_ledger_readonly_errors", lambda: [])
    monkeypatch.setattr("update_execution._postcheck_core", lambda state, sha, open_fn: [])
    out = recovery_postcheck.verify_pending(now=1000.0 + recovery_postcheck.SETTLE_S + 1)
    assert out is not None and out["result"] == "passed"


def test_verify_once_only(monkeypatch, tmp_path):
    state_file = tmp_path / "update_state.json"
    _write(state_file, _state())
    monkeypatch.setattr(recovery_postcheck, "UPDATE_STATE", str(state_file))
    monkeypatch.setattr(recovery_postcheck, "RESULT_FILE", str(tmp_path / "rp.json"))
    calls = []
    monkeypatch.setattr(recovery_postcheck, "_ledger_readonly_errors", lambda: [])
    monkeypatch.setattr("update_execution._postcheck_core",
                        lambda state, sha, open_fn: calls.append(sha) or ["head_mismatch"])
    now = 1000.0 + recovery_postcheck.SETTLE_S + 1
    out = recovery_postcheck.verify_pending(now=now)
    assert out["result"] == "failed" and out["errors"] == ["head_mismatch"]
    assert recovery_postcheck.verify_pending(now=now + 100) is None
    assert len(calls) == 1
    assert recovery_postcheck.last_failed() is not None


def test_passed_clears_last_failed(monkeypatch, tmp_path):
    monkeypatch.setattr(recovery_postcheck, "RESULT_FILE", str(tmp_path / "rp.json"))
    assert recovery_postcheck.last_failed() is None


def test_broken_state_is_tolerated(monkeypatch, tmp_path):
    state_file = tmp_path / "update_state.json"
    state_file.write_text("{not json")
    monkeypatch.setattr(recovery_postcheck, "UPDATE_STATE", str(state_file))
    monkeypatch.setattr(recovery_postcheck, "RESULT_FILE", str(tmp_path / "rp.json"))
    assert recovery_postcheck.verify_pending(now=999999.0) is None


def test_check_failure_carries_over(monkeypatch, tmp_path):
    state_file = tmp_path / "update_state.json"
    _write(state_file, _state())
    monkeypatch.setattr(recovery_postcheck, "UPDATE_STATE", str(state_file))
    monkeypatch.setattr(recovery_postcheck, "RESULT_FILE", str(tmp_path / "rp.json"))

    monkeypatch.setattr(recovery_postcheck, "_ledger_readonly_errors", lambda: [])
    def boom(state, sha, open_fn):
        raise RuntimeError("x")
    monkeypatch.setattr("update_execution._postcheck_core", boom)
    now = 1000.0 + recovery_postcheck.SETTLE_S + 1
    out = recovery_postcheck.verify_pending(now=now)
    assert out == {"deferred": "c1"}
    assert not os.path.exists(tmp_path / "rp.json")  # nothing recorded: retried later


def test_env_errors_are_informational_not_failure(monkeypatch, tmp_path):
    state_file = tmp_path / "update_state.json"
    _write(state_file, _state())
    monkeypatch.setattr(recovery_postcheck, "UPDATE_STATE", str(state_file))
    monkeypatch.setattr(recovery_postcheck, "RESULT_FILE", str(tmp_path / "rp.json"))
    monkeypatch.setattr(recovery_postcheck, "_ledger_readonly_errors", lambda: [])
    monkeypatch.setattr("update_execution._postcheck_core",
                        lambda state, sha, open_fn: ["new_env_error: ocr_missing"])
    now = 1000.0 + recovery_postcheck.SETTLE_S + 1
    out = recovery_postcheck.verify_pending(now=now)
    assert out["result"] == "passed" and out["environment"] == ["ocr_missing"]
    assert recovery_postcheck.last_failed() is None


def test_never_opens_write_mode_ledger(monkeypatch, tmp_path):
    """The gate path: recovery verification must not reach the write-mode Ledger open."""
    import inspect
    src = inspect.getsource(recovery_postcheck.verify_pending) + \
        inspect.getsource(recovery_postcheck._ledger_readonly_errors)
    assert "ledger.Ledger(" not in src
    import update_execution
    core_src = inspect.getsource(update_execution._postcheck_core)
    assert "ledger.Ledger(" not in core_src


def test_pass_of_newer_recovery_clears_failure(monkeypatch, tmp_path):
    result_file = tmp_path / "rp.json"
    monkeypatch.setattr(recovery_postcheck, "RESULT_FILE", str(result_file))
    monkeypatch.setattr(recovery_postcheck, "_ledger_readonly_errors", lambda: [])
    state_file = tmp_path / "update_state.json"
    monkeypatch.setattr(recovery_postcheck, "UPDATE_STATE", str(state_file))
    # older recovery fails
    _write(state_file, _state(cid="c1", sha="a", at=1000.0))
    monkeypatch.setattr("update_execution._postcheck_core", lambda state, sha, open_fn: ["head_mismatch"])
    now = 1000.0 + recovery_postcheck.SETTLE_S + 1
    assert recovery_postcheck.verify_pending(now=now)["result"] == "failed"
    assert recovery_postcheck.last_failed() is not None
    # newer recovery passes -> failure clears
    _write(state_file, {"executed": {"c1": {"result": "applied", "at": 1000.0, "postcheck": "pending"},
                                     "c2": {"result": "applied", "at": 2000.0, "postcheck": "pending"}},
                        "applied": [{"command_id": "c1", "sha": "a"}, {"command_id": "c2", "sha": "b"}]})
    monkeypatch.setattr("update_execution._postcheck_core", lambda state, sha, open_fn: [])
    out = recovery_postcheck.verify_pending(now=2000.0 + recovery_postcheck.SETTLE_S + 1)
    assert out["result"] == "passed"
    assert recovery_postcheck.last_failed() is None


def test_newer_applied_update_clears_failure(monkeypatch, tmp_path):
    result_file = tmp_path / "rp.json"
    monkeypatch.setattr(recovery_postcheck, "RESULT_FILE", str(result_file))
    monkeypatch.setattr(recovery_postcheck, "_ledger_readonly_errors", lambda: [])
    state_file = tmp_path / "update_state.json"
    monkeypatch.setattr(recovery_postcheck, "UPDATE_STATE", str(state_file))
    _write(state_file, _state(cid="c1", sha="a", at=1000.0))
    monkeypatch.setattr("update_execution._postcheck_core", lambda state, sha, open_fn: ["head_mismatch"])
    now = 1000.0 + recovery_postcheck.SETTLE_S + 1
    assert recovery_postcheck.verify_pending(now=now)["result"] == "failed"
    assert recovery_postcheck.last_failed() is not None
    # a normal update (no pending marker) lands later and passed its own postcheck
    _write(state_file, {"executed": {"c1": {"result": "applied", "at": 1000.0, "postcheck": "pending"},
                                     "c9": {"result": "applied", "at": 5000.0}},
                        "applied": [{"command_id": "c1", "sha": "a"}, {"command_id": "c9", "sha": "z"}]})
    assert recovery_postcheck.last_failed() is None

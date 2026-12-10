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
    monkeypatch.setattr("update_execution._postcheck", lambda state, sha: [])
    out = recovery_postcheck.verify_pending(now=1000.0 + recovery_postcheck.SETTLE_S + 1)
    assert out is not None and out["result"] == "passed"


def test_verify_once_only(monkeypatch, tmp_path):
    state_file = tmp_path / "update_state.json"
    _write(state_file, _state())
    monkeypatch.setattr(recovery_postcheck, "UPDATE_STATE", str(state_file))
    monkeypatch.setattr(recovery_postcheck, "RESULT_FILE", str(tmp_path / "rp.json"))
    calls = []
    monkeypatch.setattr("update_execution._postcheck",
                        lambda state, sha: calls.append(sha) or ["head_mismatch"])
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

    def boom(state, sha):
        raise RuntimeError("x")
    monkeypatch.setattr("update_execution._postcheck", boom)
    now = 1000.0 + recovery_postcheck.SETTLE_S + 1
    out = recovery_postcheck.verify_pending(now=now)
    assert out == {"deferred": "c1"}
    assert not os.path.exists(tmp_path / "rp.json")  # nothing recorded: retried later

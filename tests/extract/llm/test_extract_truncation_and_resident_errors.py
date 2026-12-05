"""Regressions for the v4 extractor and drug_map (synthetic only)."""
import extract_llm_context
import extract_llm_engine
import extract_llm_prepare
import extract_llm_provider
import extract_llm_qc
import extract_llm_resident
import extract_llm_runner
import extract_llm_selection
import extract_llm_store
import time
import json
import sqlite3

import pytest

import drug_map
import extract_llm
import cloud_inference
from extract_testkit import _ledger, _message

_TRUNCATED = ('{"summary":"x","meds":[{"name":"A","dose":"1","evidence":"A"},'
              '{"name":"B"')


def test_length_stop_is_a_failed_call_not_an_empty_extraction(monkeypatch):
    """A truncated reply salvaged to an inner object must not become {}."""
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "schema")
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    monkeypatch.setattr(
        extract_llm.local_llm, "chat",
        lambda *a, **kw: {"status": 200, "text": _TRUNCATED,
                          "finish_reason": "length", "usage": None,
                          "timings": None})
    assert extract_llm._llm_call("p") is None
    assert extract_llm.llm_extract("合成の短い本文。") is None


def test_one_worker_crash_keeps_other_results(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="合成本文その一"),
                      _message(mid=2, body="合成本文その二")])

    def extract(body, **_):
        if body.endswith("一"):
            raise RuntimeError("synthetic worker crash")
        return {"summary": "s"}
    monkeypatch.setattr(extract_llm, "llm_extract", extract)
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=5, budget_s=200, workers=2)
    assert res["done"] == 1 and res["deferred"] == 1 and res["failed"] == 0
    assert db.artifacts("extract_llm", message_id=2)
    # the crashed row stays pending: no error row, no burned attempt
    assert db.artifacts("extract_llm", message_id=1) == []
    db.close()


def test_left_is_counted_only_for_a_short_selection(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1), _message(mid=2)])
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "s"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    full = extract_llm.run_pending(db, limit=1, budget_s=200)
    assert full["selected"] == 1 and full["left"] is None
    short = extract_llm.run_pending(db, limit=5, budget_s=200)
    assert short["selected"] == 1 and short["left"] == 0
    db.close()


@pytest.mark.parametrize("kind", ["plain_sqlite", "coded_sqlite", "known_runtime", "private_runtime"])
def test_resident_loop_survives_a_transient_error(monkeypatch, capsys, kind):
    now = [0.0]
    calls = []
    monkeypatch.setattr(extract_llm, "load_config", lambda: {})
    monkeypatch.setattr(extract_llm_context, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: {})
    monkeypatch.setattr(extract_llm.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(extract_llm.time, "sleep",
                        lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(extract_llm.sys, "argv",
                        ["extract_llm", "--all", "--stop-after", "40"])
    monkeypatch.setattr(extract_llm, "Ledger",
                        lambda *a: type("DB", (), {"close": lambda self: None})())
    monkeypatch.setattr(extract_llm_resident, 'Ledger', extract_llm.Ledger)

    def run(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            if kind in ("plain_sqlite", "coded_sqlite"):
                error = sqlite3.OperationalError("synthetic-private-error-detail")
                if kind == "coded_sqlite":
                    error.sqlite_errorcode, error.sqlite_errorname = sqlite3.SQLITE_BUSY, "SQLITE_BUSY"
                raise error
            raise RuntimeError("extract_insert_unverified" if kind == "known_runtime"
                               else "synthetic-private-error-detail")
        return {"done": 1, "failed": 0, "left": 1, "selected": 1}
    monkeypatch.setattr(extract_llm, "run_pending", run)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    assert extract_llm.main() == 0
    assert len(calls) >= 2 and now[0] >= 30
    output = capsys.readouterr().err
    event = next(json.loads(line) for line in output.splitlines()
                 if json.loads(line).get("event") == "extract_loop_error")
    assert "synthetic-private-error-detail" not in output
    assert event["error"] == event["class"] == ("OperationalError" if "sqlite" in kind else "RuntimeError")
    assert event.get("error_code") == ("extract_insert_unverified" if kind == "known_runtime" else None)
    assert event.get("sqlite_errorname") == ("SQLITE_BUSY" if kind == "coded_sqlite" else None)
    assert event.get("sqlite_errorcode") == (sqlite3.SQLITE_BUSY if kind == "coded_sqlite" else None)


def test_unusable_dictionary_scans_only_existing_refs(tmp_path):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1), _message(mid=2)])
    db.artifact_add(drug_map.KIND, '{"refs":[]}', project_id=1,
                    message_id=2, meta={})
    seen = []
    db.db.set_trace_callback(seen.append)
    try:
        res = drug_map.derive(db, None, deadline=time.monotonic() + 30)
    finally:
        db.db.set_trace_callback(None)
    assert res == {"status": "unavailable", "done": 1, "pids": [1]}
    assert db.artifacts(drug_map.KIND) == []
    assert not any("FROM messages" in sql for sql in seen)
    db.close()

def test_resident_exits_when_semantic_lost_the_run_lock(monkeypatch):
    calls = []
    monkeypatch.setattr(extract_llm, "load_config", lambda: {})
    monkeypatch.setattr(extract_llm_context, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: {})
    monkeypatch.setattr(extract_llm.sys, "argv",
                        ["extract_llm", "--all", "--semantic", "--stop-after", "600"])
    monkeypatch.setattr(extract_llm, "Ledger",
                        lambda *a: type("DB", (), {"close": lambda self: None})())
    monkeypatch.setattr(extract_llm_resident, 'Ledger', extract_llm.Ledger)
    monkeypatch.setattr(extract_llm, "run_pending", lambda *a, **k: calls.append(1) or
                        {"done": 1, "failed": 0, "left": 1, "selected": 1})
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_background_semantic",
                        lambda *a: {"run_lock_lost": "held", "errors": []})
    monkeypatch.setattr(extract_llm_resident, '_background_semantic', extract_llm._background_semantic)
    # an updater changed the code: respawn on it instead of re-locking
    assert extract_llm.main() == 0
    assert calls == [1]


def _resident(monkeypatch, result):
    """Run the --all loop on a stubbed pass; return the pauses it took."""
    now, sleeps = [0.0], []
    monkeypatch.setattr(extract_llm, "load_config", lambda: {})
    monkeypatch.setattr(extract_llm_context, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: {})
    monkeypatch.setattr(extract_llm.time, "monotonic", lambda: now[0])

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds
    monkeypatch.setattr(extract_llm.time, "sleep", sleep)
    monkeypatch.setattr(extract_llm.sys, "argv",
                        ["extract_llm", "--all", "--stop-after", "400"])
    monkeypatch.setattr(extract_llm, "Ledger",
                        lambda *a: type("DB", (), {"close": lambda self: None})())
    monkeypatch.setattr(extract_llm_resident, 'Ledger', extract_llm.Ledger)
    monkeypatch.setattr(extract_llm, "run_pending", lambda *a, **k: dict(result))
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_next_retry", lambda led, **kw: None)
    monkeypatch.setattr(extract_llm_resident, '_next_retry', extract_llm._next_retry)
    monkeypatch.setattr(extract_llm_selection, '_next_retry', extract_llm._next_retry)
    assert extract_llm.main() == 0
    return sleeps


def test_resident_backs_off_while_circuit_open(monkeypatch):
    sleeps = _resident(monkeypatch, {"done": 0, "failed": 0, "left": None,
                                     "selected": 3, "deferred": 0,
                                     "circuit_open_s": 600})
    assert sleeps[:3] == [120, 120, 120]


def test_resident_backs_off_by_the_remaining_cooldown(monkeypatch):
    sleeps = _resident(monkeypatch, {"done": 0, "failed": 0, "left": None,
                                     "selected": 3, "deferred": 0,
                                     "circuit_open_s": 40})
    assert sleeps[:2] == [40, 40]


def test_resident_backs_off_while_disk_low(monkeypatch):
    sleeps = _resident(monkeypatch, {"done": 0, "failed": 0, "left": None,
                                     "selected": 3, "deferred": 0,
                                     "circuit_open_s": None, "disk_low": True})
    assert sleeps[:3] == [120, 120, 120]


def test_resident_stays_after_a_failure_only_pass(monkeypatch):
    # endpoint-down failures write no error row, so no retry time exists
    sleeps = _resident(monkeypatch, {"done": 0, "failed": 2, "left": 2,
                                     "selected": 2, "deferred": 0})
    assert sleeps[:3] == [120, 120, 120]


def _stub_resident_loop(monkeypatch, argv):
    """Stub config, clock and ledger for a bounded resident --all loop; return the clock."""
    now = [0.0]
    for module in (extract_llm, extract_llm_context, extract_llm_prepare, extract_llm_provider,
                   extract_llm_qc, extract_llm_resident, extract_llm_runner, extract_llm_selection,
                   extract_llm_store, cloud_inference):
        monkeypatch.setattr(module, 'load_config', lambda: {})
    monkeypatch.setattr(extract_llm.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(extract_llm.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(extract_llm.sys, "argv", ["extract_llm", "--all", *argv])
    monkeypatch.setattr(extract_llm_resident, 'Ledger',
                        lambda *a: type("DB", (), {"close": lambda self: None})())
    monkeypatch.setattr(extract_llm_resident, '_next_retry', lambda led, **kw: None)
    monkeypatch.setattr(extract_llm_resident.extract_llm_call_context, '_SLOT_OVERRIDE',
                        extract_llm_resident.extract_llm_call_context._SLOT_OVERRIDE)
    monkeypatch.setenv("MCS_LLM_SLOT", "0")
    monkeypatch.setenv(extract_llm_resident.local_llm.TURN_LOCK_ENV, "")
    return now


def test_lane1_daytime_carry_settle_lock_keeps_the_resident(monkeypatch, capsys):
    import llm_slot_schedule
    now = _stub_resident_loop(monkeypatch, ["--lane", "1", "--stop-after", "100"])
    monkeypatch.setattr(llm_slot_schedule, "night", lambda: False)
    settles = []

    def settle(*args, **kwargs):
        settles.append(kwargs)
        if len(settles) == 1:
            raise sqlite3.OperationalError("synthetic-private-error-detail")
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', settle)
    monkeypatch.setattr(extract_llm_resident, 'run_pending',
                        lambda *a, **k: pytest.fail("lane 1 extracted in the daytime"))
    # A 'database is locked' settle in the daytime branch is a transient loop error.
    assert extract_llm.main() == 0
    assert len(settles) >= 2 and now[0] >= 30
    output = capsys.readouterr().err
    events = [json.loads(line) for line in output.splitlines()]
    assert any(item.get("event") == "extract_loop_error" and item["class"] == "OperationalError"
               for item in events)
    assert "synthetic-private-error-detail" not in output


def test_cloud_pool_sync_failure_still_runs_the_lane_once_logged(monkeypatch, capsys):
    import cloud_backlog_pool
    import run_log_install
    now = _stub_resident_loop(monkeypatch, ["--stop-after", "100"])
    syncs, passes = [], []

    class Pool:
        # Like the real pool: a call within 10 s of the last returns without deciding.
        last_sync = float("-inf")

        def __init__(self, root, *, context_only=False):
            assert context_only

        def sync(self, cfg, *, ledger=None):
            syncs.append(now[0])
            if now[0] - self.last_sync < 10:
                return False
            self.last_sync = now[0]
            raise run_log_install.LogInstallError("synthetic-private-error-detail")

        def close(self):
            pass
    monkeypatch.setattr(cloud_backlog_pool, "CloudBacklogPool", Pool)

    def run_pending(*args, **kwargs):
        passes.append(1)
        now[0] += 4   # each pass takes a few seconds: throttled syncs sit between failures
        return {"done": 1, "failed": 0, "left": 1, "selected": 1}
    monkeypatch.setattr(extract_llm_resident, 'run_pending', run_pending)
    assert extract_llm.main() == 0
    # The pool is extra capacity: its failure never starves this lane's own pass.
    assert len(passes) == len(syncs) and syncs[-1] - syncs[0] >= 30
    output = capsys.readouterr().err
    events = [json.loads(line) for line in output.splitlines()]
    failures = [item for item in events if item.get("event") == "cloud_pool_sync_error"]
    assert len(failures) == 1 and failures[0]["class"] == "LogInstallError"
    assert not any(item.get("event") == "extract_loop_error" for item in events)
    assert "synthetic-private-error-detail" not in output


def test_cloud_pool_sync_failure_relogs_only_after_a_full_completion(monkeypatch, capsys):
    """A throttled sync that decided nothing does not clear the recorded
    failure — the streak ends, and the log may repeat, only when a sync
    completes its judgment."""
    import cloud_backlog_pool
    import run_log_install
    now = _stub_resident_loop(monkeypatch, ["--stop-after", "400"])
    pools = []

    class Pool:
        def __init__(self, root, *, context_only=False):
            assert context_only
            self.last_sync = float("-inf")
            self.judged = 0
            pools.append(self)

        def sync(self, cfg, *, ledger=None):
            if now[0] - self.last_sync < 10:
                return False
            self.last_sync = now[0]
            self.judged += 1
            if self.judged == 2:   # one full completion mid-streak
                return True
            raise run_log_install.LogInstallError("synthetic-private-error-detail")

        def close(self):
            pass
    monkeypatch.setattr(cloud_backlog_pool, "CloudBacklogPool", Pool)

    def run_pending(*args, **kwargs):
        now[0] += 4
        return {"done": 1, "failed": 0, "left": 1, "selected": 1}
    monkeypatch.setattr(extract_llm_resident, 'run_pending', run_pending)
    assert extract_llm.main() == 0
    assert pools and pools[0].judged >= 3
    output = capsys.readouterr().err
    events = [json.loads(line) for line in output.splitlines()]
    failures = [item for item in events if item.get("event") == "cloud_pool_sync_error"]
    assert len(failures) == 2   # once per streak, not per sync call
    assert "synthetic-private-error-detail" not in output

def _splitting_model(body, notes, calls, *, rejection=None):
    def model(prompt, **kwargs):
        piece = prompt.rsplit("<<<\n", 1)[1].split("\n>>>", 1)[0]
        calls.append(piece)
        if len(piece) > len(body) // 2:
            note = {"status": 200, "finish_reason": "stop"} if rejection is None else {
                "status": 400, "finish_reason": None, "rejection": rejection}
            extract_llm._note_list().append(note)
            return None
        return {"symptoms": [], "summary": "完全合成の抽出"}
    return model


def _patch_engine_call(monkeypatch, model):
    monkeypatch.setattr(extract_llm, "_llm_call", model)
    monkeypatch.setattr(extract_llm_engine, '_llm_call', extract_llm._llm_call)
    monkeypatch.setattr(extract_llm_runner, '_llm_call', extract_llm._llm_call)


def test_malformed_local_json_replans_finer_instead_of_failing_whole_source(monkeypatch):
    body = "".join(f"完全合成の記録{i:02d}です。" for i in range(12))
    notes, calls = [], []
    _patch_engine_call(monkeypatch, _splitting_model(body, notes, calls))
    meta = {}
    result = extract_llm.llm_extract(body, hints={}, meta_out=meta)
    assert isinstance(result, dict)
    assert calls[0] == body and len(calls) > 1 and all(len(piece) < len(body) for piece in calls[1:])
    assert meta["length_resplits"] == 1


def test_context_overflow_rejection_replans_finer_instead_of_failing_whole_source(monkeypatch):
    body = "".join(f"完全合成の記録{i:02d}です。" for i in range(12))
    notes, calls = [], []
    _patch_engine_call(monkeypatch, _splitting_model(body, notes, calls, rejection="context_overflow"))
    meta = {}
    result = extract_llm.llm_extract(body, hints={}, meta_out=meta)
    assert isinstance(result, dict)
    assert calls[0] == body and len(calls) > 1
    assert meta["length_resplits"] == 1


def test_anordinary_http_rejection_does_not_replan_as_context_overflow(monkeypatch):
    body = "完全合成の短い記録です。"
    notes, calls = [], []
    _patch_engine_call(monkeypatch, _splitting_model(body, notes, calls, rejection="http_rejection"))
    meta = {}
    assert extract_llm.llm_extract(body, hints={}, meta_out=meta) is None
    assert calls == [body] and "length_resplits" not in meta

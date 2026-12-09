"""Synthetic cross-process capacity and owned cloud-worker lifecycle checks."""
import extract_llm_admission
import extract_llm_carry
import extract_llm_errors
import extract_llm_resident
import extract_llm_runner
import extract_llm_selection
import extract_llm_source_contract
import semantic_due_selection
import semantic_job_processor
import semantic_job_run
import semantic_reprocess
import os
import json
import sqlite3
import time
from pathlib import Path
import subprocess
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

import cloud_backlog as backlog
import cloud_backlog_codes
import cloud_backlog_pool
import cloud_policy
import cloud_profile_contract
import ledger as ledger_module
import mcs_util
import run_log_install
# Individual cloud routes are closed; worker pass mechanics below are dormant-path.
from test_cloud_response_recovery import legacy_cloud_routes

# Captured at import time, before any test's monkeypatching: the carry_worker
# fixture replaces module attributes, and the real budget accounting is needed
# to prove the resolver-to-wait connection rather than a stubbed reason.
_REAL_LEDGER = ledger_module.Ledger
_REAL_BUDGET_BLOCK_REASON = cloud_policy.budget_block_reason


@pytest.fixture(autouse=True)
def installed_pool_log_helper(tmp_path, monkeypatch):
    monkeypatch.delenv("MCS_RUN_LOG_HELPER", raising=False)
    recovery = tmp_path / "synthetic-recovery"
    prepared = []
    def helper(root, recovery_dir=None, **kwargs):
        assert Path(root).resolve() == tmp_path
        if not prepared:
            recovery.mkdir(mode=0o700)
            run_log_install.prepare(tmp_path, Path(__file__).resolve().parents[2], recovery, promote=True)
            prepared.append(True)
        return run_log_install.helper_path(root, recovery, **kwargs)
    monkeypatch.setattr(cloud_backlog_pool, "helper_path", helper)


@pytest.fixture(autouse=True)
def _single_semantic_lock_poll(monkeypatch):
    """One acquire per semantic lock try: the worker tests pin the try/yield cadence."""
    monkeypatch.setattr(backlog, "_SEMANTIC_LOCK_TRY_S", 0.0)


def test_shared_slots_count_reduced_limits_and_release(tmp_path):
    with backlog.request_slot(tmp_path, 2) as first:
        assert first
        with backlog.request_slot(tmp_path, 2) as second:
            assert second
            with backlog.request_slot(tmp_path, 2) as full:
                assert not full
            with backlog.request_slot(tmp_path, 1) as reduced:
                assert not reduced
        with backlog.request_slot(tmp_path, 1) as still_full:
            assert not still_full
    with backlog.request_slot(tmp_path, 1) as released:
        assert released


@pytest.mark.parametrize("capacity", [0, 33, True])
def test_invalid_capacity_never_creates_slots(tmp_path, capacity):
    with pytest.raises(ValueError):
        with backlog.request_slot(tmp_path, capacity):
            pytest.fail("invalid capacity admitted")
    assert not list(tmp_path.iterdir())


def test_slot_symlink_never_changes_target(tmp_path):
    target = tmp_path / "synthetic-private"
    target.write_text("preserve")
    locks = tmp_path / "data" / "cloud_locks"
    locks.mkdir(parents=True)
    (locks / "admission.lock").symlink_to(target)
    with pytest.raises(OSError):
        with backlog.request_slot(tmp_path, 4):
            pytest.fail("symlink admitted")
    assert target.read_text() == "preserve"


def test_capacity_is_shared_with_a_separate_process_and_survives_exit(tmp_path):
    code = ("import cloud_backlog,sys; "
            "c=cloud_backlog.request_slot(sys.argv[1],1); "
            "print(int(c.__enter__()),flush=True); sys.stdin.read(1); c.__exit__(None,None,None)")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    with backlog.request_slot(tmp_path, 1):
        child = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            assert child.stdout.readline().strip() == "0"
            child.communicate("x", timeout=10)
            assert child.returncode == 0
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    child = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)],
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "1"
        child.kill()
        child.wait()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    with backlog.request_slot(tmp_path, 1) as recovered:
        assert recovered


def test_unknown_and_low_memory_do_not_spawn(monkeypatch):
    monkeypatch.setattr(backlog.sys, "platform", "linux")
    monkeypatch.setattr(Path, "read_text", lambda self: "MemTotal: 16000000 kB\nMemAvailable: 1000000 kB\n")
    assert cloud_backlog_pool.memory_workers(32) == 0
    monkeypatch.setattr(Path, "read_text", lambda self: "MemTotal: 16000000 kB\nMemAvailable: 8000000 kB\n")
    assert cloud_backlog_pool.memory_workers(4) == 4
    assert 4 < cloud_backlog_pool.memory_workers(32) <= 32
    monkeypatch.setattr(Path, "read_text", lambda self: "malformed")
    assert cloud_backlog_pool.memory_workers(32) == 0


@pytest.mark.parametrize("level", ["1", "2", "4"])
def test_critical_kernel_pressure_closes_background_admission(monkeypatch, level):
    import llm_availability

    def fake_run(argv, **kwargs):
        output = {"/usr/sbin/sysctl": level if argv[-1] == "kern.memorystatus_vm_pressure_level"
                  else str(16 * 2**30), "/usr/bin/memory_pressure":
                  "System-wide memory free percentage: 60%\n"}[argv[0]]
        return subprocess.CompletedProcess(argv, 0, output + "\n", "")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(llm_availability, "_pressure_critical_last", False)
    critical = level == "4"
    # Free memory alone would admit both the shared gate and new pool workers.
    assert extract_llm_resident._context_memory_available() is not critical
    assert (cloud_backlog_pool.memory_workers(32) == 0) is critical


@pytest.mark.parametrize("context_only", [False, True])
def test_pool_owns_one_group_and_only_stops_its_children(tmp_path, monkeypatch, context_only):
    import extract_llm
    (tmp_path / "data").mkdir()
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "max_concurrency": 4}}
    monkeypatch.setattr(extract_llm.cloud_policy, "api_key", lambda *a: "synthetic-key")
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: min(2, limit))
    children = []

    class Child:
        def __init__(self, command, **kw):
            helper = cloud_backlog_pool.helper_path(tmp_path, require_installed=True)
            assert command[:7] == [sys.executable, "-I", helper, "exec", "--data-dir", str(tmp_path / "data"), "--"]
            assert command[7:11] == [sys.executable, str(Path(backlog.__file__).resolve()), "--parent", str(os.getpid())]
            assert command[11:] == ["--index", str(len(children) % 2),
                                    *(["--context-only"] if context_only else [])]
            assert kw["stdin"] == subprocess.DEVNULL and kw["close_fds"]
            assert kw["stdout"] == kw["stderr"] == subprocess.DEVNULL
            self.stopped = False
            children.append(self)

        def poll(self):
            return 0 if self.stopped else None

        def terminate(self):
            self.stopped = True

        def wait(self, timeout=None):
            assert self.stopped
            return 0

    monkeypatch.setattr(cloud_backlog_pool.subprocess, "Popen", Child)
    first, second = (cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=context_only) for _ in range(2))
    try:
        # Individual cloud routes are closed; spawn mechanics are dormant-path.
        with nullcontext() if context_only else legacy_cloud_routes():
            first.sync(cfg)
            assert len(children) == 2
            second.sync(cfg)
            assert not second.children
            first.last_sync -= 11
            first.sync(cfg)
            assert len(children) == 2
            first.last_sync -= 11
            first.sync({"cloud_llm": {"mode": "off"}})
            assert not any(p.stopped for p in children)
        first.close()
        assert all(p.stopped for p in children)
        second.last_sync -= 11
        with nullcontext() if context_only else legacy_cloud_routes():
            second.sync(cfg)
            assert len(second.children) == 2
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("blocked", ["key", "profile", "accounting", "budget"])
def test_context_pool_defers_cloud_decisions_to_engine(tmp_path, monkeypatch, blocked):
    import cloud_policy
    import cloud_profile_contract
    (tmp_path / "data").mkdir()
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "max_concurrency": 1}}
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda _: 1)
    monkeypatch.setattr(cloud_policy, "api_key", lambda *_: None if blocked == "key" else "synthetic-key")
    if blocked == "profile":
        monkeypatch.setattr(cloud_profile_contract, "resolve_profile", lambda *a, **kw: (None, ["profile_invalid"]))
    monkeypatch.setattr(cloud_policy, "global_block_reason",
                        lambda *a, **kw: "pricing_unverified" if blocked == "accounting" else None)
    monkeypatch.setattr(cloud_policy, "budget_block_reason",
                        lambda *a, **kw: "daily_cap" if blocked == "budget" else None)
    children = []

    class Child:
        def __init__(self, command, **kwargs):
            assert command[-1] == "--context-only"
            children.append(self)

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, **kwargs):
            return 0

    monkeypatch.setattr(cloud_backlog_pool.subprocess, "Popen", Child)
    legacy, context = cloud_backlog_pool.CloudBacklogPool(tmp_path), cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        with legacy_cloud_routes():
            legacy.sync(cfg, ledger=object())
        assert not children and not legacy.children
        context.sync(cfg, ledger=object())
        assert len(children) == len(context.children) == 1
    finally:
        legacy.close()
        context.close()


@pytest.mark.parametrize("blocked", ["off", "disabled", "memory"])
def test_context_pool_keeps_enable_mode_and_memory_gates(tmp_path, monkeypatch, blocked):
    (tmp_path / "data").mkdir()
    cfg = {"cloud_llm": {"mode": "off" if blocked == "off" else "on", "project_ids": [1]},
           "extract": {"patient_context": {"enabled": blocked != "disabled"}}}
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda _: 0 if blocked == "memory" else 1)
    monkeypatch.setattr(cloud_backlog_pool.subprocess, "Popen", lambda *a, **kw: pytest.fail("context child started"))
    pool = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        pool.sync(cfg)
        assert not pool.children
    finally:
        pool.close()


@pytest.mark.parametrize('budget', [True, False, None, 'synthetic'])
@pytest.mark.parametrize('semantic_busy', [False, 'once', 'twice'])
@pytest.mark.parametrize('counters,expected,done,selection_reason', [
    ({'selected': 64, 'deferred': 3, 'context_blocked': 1, 'skipped': 0,
      'lock_lost': 2, 'slow_deferred': 4},
     {'selected': 64, 'deferred': 3, 'context_blocked': 1, 'skipped': 0,
      'lock_lost': 2, 'slow_deferred': 4}, 1, None),
    ({}, {}, 0, None),
    ({'selected': True, 'deferred': -1, 'context_blocked': 'synthetic-private-extra',
      'skipped': 1.5, 'lock_lost': None, 'slow_deferred': {'private': 'synthetic-private-extra'},
      'cloud_selection_incomplete': 'synthetic-private-extra', 'cloud_selection_reason': 'deadline'}, {}, 0, None),
    ({'selected': None, 'cloud_selection_incomplete': True, 'cloud_selection_reason': 'deadline'},
     {}, 0, 'cloud_selection_deadline'),
    ({'selected': None, 'cloud_selection_incomplete': True, 'cloud_selection_reason': 'synthetic-private-extra'},
     {}, 0, 'cloud_selection_incomplete'),
    ({'deferred': 3, 'defer_reasons': {'not_sent': 2, 'deadline': 1, 'unlisted_reason': 3,
                        'synthetic-private-extra': 9, 'busy': -1, 'other': 'x'}},
     {'deferred': 3}, 0, None),
    ({'deferred': 2, 'defer_reasons': {'not_sent': 1, 'synthetic-private-extra': 1}},
     {'deferred': 2}, 0, None),
    ({'deferred': 1, 'defer_reasons': {'deadline': 3}}, {'deferred': 1}, 0, None),
])
def test_worker_alternates_cloud_only_units_without_local_calls(
        tmp_path, monkeypatch, capsys, budget, counters, expected, done, semantic_busy, selection_reason):
    import extract_llm
    import ledger
    import mcs_util
    import semantic_drain
    import writer_lock
    parent = 991
    retries = {'once': 1, 'twice': 2}.get(semantic_busy, 0)
    # one extra getppid: the post-acquire guard re-verifies parent/generation
    # before run_due closes the lock-window
    parents = iter([parent] * (5 + retries) + [1])
    monkeypatch.setattr(backlog.os, "getppid", lambda: next(parents))
    monkeypatch.setattr(extract_llm, "_context_memory_available", lambda: True)
    monkeypatch.setattr(extract_llm_resident, '_context_memory_available', extract_llm._context_memory_available)
    monkeypatch.setattr(writer_lock, "updater_state", lambda: (False, 1))
    monkeypatch.setattr(ledger, "Ledger", lambda *a: SimpleNamespace(close=lambda: None))
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1]}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: cfg)
    monkeypatch.setattr(extract_llm.cloud_policy, "global_block_reason", lambda *a, **kw: None)
    monkeypatch.setattr(extract_llm.cloud_policy, "budget_block_reason", lambda *a, **kw: None)
    monkeypatch.setattr(extract_llm, "legacy_admissions", lambda *a: None)
    monkeypatch.setattr(extract_llm_admission, 'legacy_admissions', extract_llm.legacy_admissions)
    monkeypatch.setattr(extract_llm_resident, 'legacy_admissions', extract_llm.legacy_admissions)
    monkeypatch.setattr(semantic_drain, "runtime_config", lambda *a: ({"job_budget_seconds": 1200}, []))
    monkeypatch.setattr(semantic_due_selection, 'runtime_config', semantic_drain.runtime_config)
    for _module in (semantic_job_processor, semantic_job_run):
        monkeypatch.setattr(_module, 'runtime_config', semantic_drain.runtime_config)
    monkeypatch.setattr(semantic_reprocess, 'runtime_config', semantic_drain.runtime_config)
    waits = []
    monkeypatch.setattr(backlog.time, "sleep", waits.append)
    acquisitions = []
    fail_at = {'once': (2,), 'twice': (2, 3)}.get(semantic_busy, ())
    def acquire():
        acquisitions.append(True)
        if len(acquisitions) in fail_at:
            return None
        return os.open(tmp_path / "lock", os.O_CREAT | os.O_RDWR, 0o600)
    monkeypatch.setattr(writer_lock, "acquire_run_lock", acquire)
    seen = []

    def extract(*a, **kw):
        assert kw["cloud_only"] and kw["background"] and kw["prioritize_patients"]
        seen.append("extract")
        return {"done": done, "budget_exhausted": True, **counters,
                "pids": [1], "private_extra": "synthetic-private-extra"}

    def semantic(*a, **kw):
        assert kw["cloud_only"] and kw["lane"] == "backlog"
        seen.append("semantic")
        return {"done": done, "budget_exhausted": budget, **counters,
                "pids": [1], "private_extra": "synthetic-private-extra"}

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(semantic_drain, "run_due", semantic)
    monkeypatch.setattr(backlog, "_parent", None)
    with legacy_cloud_routes():
        backlog.worker(parent)
    # One or two busy acquisitions retain the semantic turn; a longer wait
    # yields to extract, covered by the bounded-contention test below.
    assert seen == ["extract", "semantic"]
    assert len(acquisitions) == 2 + retries
    # an empty pass doubles the idle wait before the next one
    first, second = ([2], [4]) if done == 0 else ([], [])
    assert waits == first + [1] * retries + second
    passes = [json.loads(line) for line in capsys.readouterr().out.splitlines()
              if json.loads(line).get('event') == 'cloud_backlog_pass']
    assert passes[0].get('reason') == selection_reason
    budget_held = selection_reason is None and budget is True
    assert passes[1].get('reason') == (selection_reason or ('jev_backlog_budget_reserved' if budget_held else None))
    assert passes[1].get('jev_effect') == ('skipped_if_eligible' if budget_held else None)
    assert [item.get('cloud_selection_incomplete') for item in passes] == (
        [True, True] if selection_reason is not None else [None, None])
    keys = {'selected', 'deferred', 'context_blocked', 'skipped', 'lock_lost', 'slow_deferred'}
    assert [item['done'] for item in passes] == [done, done]
    assert [{key: item[key] for key in keys if key in item} for item in passes] == [expected, expected]
    expected_reasons = ({'not_sent': 2, 'deadline': 1}
                        if counters.get('defer_reasons', {}).get('not_sent') == 2 else
                        {'unclassified': expected['deferred']} if expected.get('deferred') else None)
    assert [item.get('defer_reasons') for item in passes] == [expected_reasons, expected_reasons]
    assert not any('pids' in item or 'private_extra' in item for item in passes)
    assert 'synthetic-private-extra' not in json.dumps(passes)


@pytest.mark.parametrize("changed", ["parent", "generation"])
def test_semantic_recheck_after_lock_wait_skips_stale_work(tmp_path, monkeypatch, changed):
    """A parent exit or update-generation change landing in the run-lock
    wait closes the window before run_due: no semantic pass runs, the held
    lock fd is released, and the worker exits without another extract."""
    import extract_llm
    import ledger
    import mcs_util
    import semantic_drain
    import writer_lock
    parent = 991
    # getppid: startup wait, owner check, one extract + three semantic loop
    # checks around the two refused acquisitions, then the post-acquire
    # re-check — the point where the change lands.
    parents = iter([parent] * 6 + ([1] if changed == "parent" else [parent]) + [parent])
    monkeypatch.setattr(backlog.os, "getppid", lambda: next(parents))
    monkeypatch.setattr(extract_llm, "_context_memory_available", lambda: True)
    monkeypatch.setattr(extract_llm_resident, '_context_memory_available', extract_llm._context_memory_available)
    generations = iter([(False, 1)] * 7 + [(False, 2)] * 4)
    monkeypatch.setattr(writer_lock, "updater_state", lambda: next(generations))
    closed_ledger = []
    monkeypatch.setattr(ledger, "Ledger",
                        lambda *a: SimpleNamespace(close=lambda: closed_ledger.append(True)))
    monkeypatch.setattr(mcs_util, "load_config",
                        lambda: {"cloud_llm": {"mode": "on", "project_ids": [1]}})
    monkeypatch.setattr(extract_llm.cloud_policy, "global_block_reason", lambda *a, **kw: None)
    monkeypatch.setattr(extract_llm.cloud_policy, "budget_block_reason", lambda *a, **kw: None)
    monkeypatch.setattr(extract_llm, "legacy_admissions", lambda *a: None)
    monkeypatch.setattr(extract_llm_admission, 'legacy_admissions', extract_llm.legacy_admissions)
    monkeypatch.setattr(extract_llm_resident, 'legacy_admissions', extract_llm.legacy_admissions)
    monkeypatch.setattr(semantic_drain, "runtime_config", lambda *a: ({"job_budget_seconds": 1200}, []))
    monkeypatch.setattr(semantic_due_selection, 'runtime_config', semantic_drain.runtime_config)
    for _module in (semantic_job_processor, semantic_job_run):
        monkeypatch.setattr(_module, 'runtime_config', semantic_drain.runtime_config)
    monkeypatch.setattr(semantic_reprocess, 'runtime_config', semantic_drain.runtime_config)
    waits = []
    monkeypatch.setattr(backlog.time, "sleep", waits.append)
    acquisitions, fds = [], []

    def acquire():
        acquisitions.append(True)
        if len(acquisitions) in (2, 3):
            return None
        fd = os.open(tmp_path / "lock", os.O_CREAT | os.O_RDWR, 0o600)
        fds.append(fd)
        return fd
    monkeypatch.setattr(writer_lock, "acquire_run_lock", acquire)
    seen = []
    monkeypatch.setattr(extract_llm, "run_pending",
                        lambda *a, **kw: (seen.append("extract"), {"done": 1})[1])
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(semantic_drain, "run_due",
                        lambda *a, **kw: (seen.append("semantic"), {"done": 1})[1])
    monkeypatch.setattr(backlog, "_parent", None)
    with legacy_cloud_routes():
        backlog.worker(parent)
    assert seen == ["extract"]
    assert len(acquisitions) == 4
    assert waits == [1, 1]
    assert closed_ledger == [True]
    for fd in fds:
        with pytest.raises(OSError):
            os.fstat(fd)


def test_worker_never_opens_database_without_startup_lock(monkeypatch):
    import extract_llm
    monkeypatch.setattr(extract_llm, "_context_memory_available", lambda: True)
    monkeypatch.setattr(extract_llm_resident, '_context_memory_available', extract_llm._context_memory_available)
    import ledger
    import writer_lock
    parents = iter([991, 1])
    monkeypatch.setattr(backlog.os, "getppid", lambda: next(parents))
    monkeypatch.setattr(writer_lock, "updater_state", lambda: (False, 1))
    monkeypatch.setattr(writer_lock, "acquire_run_lock", lambda: None)
    monkeypatch.setattr(backlog.time, "sleep", lambda _: None)
    monkeypatch.setattr(ledger, "Ledger", lambda *a: pytest.fail("database opened without lock"))
    monkeypatch.setattr(backlog, "_parent", None)
    with legacy_cloud_routes():
        backlog.worker(991)


def test_low_memory_worker_exits_and_closes_its_ledger(tmp_path, monkeypatch):
    import extract_llm
    import ledger
    import writer_lock
    closed = []
    monkeypatch.setattr(backlog, "_parent", None)
    monkeypatch.setattr(backlog.os, "getppid", lambda: 991)
    monkeypatch.setattr(writer_lock, "updater_state", lambda: (False, 1))
    monkeypatch.setattr(writer_lock, "acquire_run_lock", lambda: os.open(tmp_path / "lock", os.O_CREAT | os.O_RDWR, 0o600))
    monkeypatch.setattr(ledger, "Ledger", lambda *a: SimpleNamespace(close=lambda: closed.append(True)))
    memory = iter([True, False])
    monkeypatch.setattr(extract_llm, "_context_memory_available", lambda: next(memory))
    monkeypatch.setattr(extract_llm_resident, '_context_memory_available', extract_llm._context_memory_available)
    monkeypatch.setattr(extract_llm, "run_pending", lambda *a, **kw: pytest.fail("low-memory work started"))
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert closed == [True]


@pytest.fixture
def carry_worker(tmp_path, monkeypatch):
    """Run a worker with synthetic state and no network or real ledger."""
    import extract_llm
    import ledger
    import mcs_util
    import semantic_drain
    import writer_lock

    state = SimpleNamespace(alive=True, generation=(False, 1), memory=True,
                            block=None, events=[], closed=False, carry=None)
    monkeypatch.setattr(backlog, "_parent", None)
    monkeypatch.setattr(backlog.os, "getppid", lambda: 991 if state.alive else 1)
    monkeypatch.setattr(writer_lock, "updater_state", lambda: state.generation)
    monkeypatch.setattr(writer_lock, "acquire_run_lock", lambda: os.open(
        tmp_path / "lock", os.O_CREAT | os.O_RDWR, 0o600))
    db = _REAL_LEDGER(str(tmp_path / "carry-worker.db"))
    fake_ledger = SimpleNamespace(db=db.db, close=lambda: setattr(state, "closed", True))
    monkeypatch.setattr(ledger, "Ledger", lambda *a: fake_ledger)
    monkeypatch.setattr(extract_llm, "_context_memory_available", lambda: state.memory)
    monkeypatch.setattr(extract_llm_resident, '_context_memory_available', extract_llm._context_memory_available)
    # The pool gate (key, profile, budget) admits unless a test closes it.
    monkeypatch.setattr(cloud_backlog_pool, "backlog_admits", lambda *a: True)
    monkeypatch.setattr(extract_llm, "_writer_current", lambda **kw: True)
    monkeypatch.setattr(extract_llm_carry, '_writer_current', extract_llm._writer_current)
    monkeypatch.setattr(extract_llm_errors, '_writer_current', extract_llm._writer_current)
    monkeypatch.setattr(extract_llm_resident, '_writer_current', extract_llm._writer_current)
    monkeypatch.setattr(extract_llm_runner, '_writer_current', extract_llm._writer_current)
    monkeypatch.setattr(extract_llm_selection, '_writer_current', extract_llm._writer_current)
    monkeypatch.setattr(extract_llm_source_contract, '_writer_current', extract_llm._writer_current)
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1]}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: (
        {"cloud_llm": {"mode": "off"}} if state.block == "mode" else cfg))
    monkeypatch.setattr(extract_llm.cloud_policy, "global_block_reason",
                        lambda *a, **kw: state.block if state.block == "stop" else None)
    monkeypatch.setattr(extract_llm.cloud_policy, "budget_block_reason",
                        lambda *a, **kw: state.block if state.block == "budget" else None)
    monkeypatch.setattr(extract_llm, "legacy_admissions", lambda *a: None)
    monkeypatch.setattr(extract_llm_admission, 'legacy_admissions', extract_llm.legacy_admissions)
    monkeypatch.setattr(extract_llm_resident, 'legacy_admissions', extract_llm.legacy_admissions)
    monkeypatch.setattr(extract_llm, "_write_lock", lambda *a, **kw: nullcontext(True))
    monkeypatch.setattr(extract_llm_carry, '_write_lock', extract_llm._write_lock)
    monkeypatch.setattr(extract_llm_resident, '_write_lock', extract_llm._write_lock)
    monkeypatch.setattr(extract_llm_runner, '_write_lock', extract_llm._write_lock)
    monkeypatch.setattr(semantic_drain, "runtime_config",
                        lambda *a: ({"job_budget_seconds": 1200}, []))
    monkeypatch.setattr(semantic_due_selection, 'runtime_config', semantic_drain.runtime_config)
    for _module in (semantic_job_processor, semantic_job_run):
        monkeypatch.setattr(_module, 'runtime_config', semantic_drain.runtime_config)
    monkeypatch.setattr(semantic_reprocess, 'runtime_config', semantic_drain.runtime_config)
    monkeypatch.setattr(semantic_drain, "run_due",
                        lambda *a, **kw: state.events.append("semantic") or {"done": 1})
    monkeypatch.setattr(backlog.time, "sleep", lambda _: None)
    yield state, fake_ledger
    db.close()


@pytest.mark.parametrize('blocked_turns', [1, 2])
def test_semantic_lock_contention_yields_and_revisits(carry_worker, tmp_path, monkeypatch, capsys, blocked_turns):
    import extract_llm
    import semantic_drain
    import writer_lock
    state, _ = carry_worker
    acquisitions, waits = [], []

    def acquire():
        acquisitions.append(True)
        if 2 <= len(acquisitions) <= 1 + blocked_turns * 3:
            return None
        # A broken unbounded retry must terminate the test without extra work.
        if len(acquisitions) > 2 + blocked_turns * 3:
            state.alive = False
            return None
        return os.open(tmp_path / 'lock', os.O_CREAT | os.O_RDWR, 0o600)

    def extract(*args, **kwargs):
        state.events.append('extract')
        return {'done': 1}

    def semantic(*args, **kwargs):
        state.events.append('semantic')
        state.alive = False
        return {'done': 1}

    monkeypatch.setattr(writer_lock, 'acquire_run_lock', acquire)
    monkeypatch.setattr(extract_llm, 'run_pending', extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(semantic_drain, 'run_due', semantic)
    monkeypatch.setattr(backlog.time, 'sleep', waits.append)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert state.events == ['extract'] * (blocked_turns + 1) + ['semantic']
    assert len(acquisitions) == 2 + blocked_turns * 3
    assert waits == [1] * (blocked_turns * 3)
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    yields = [r for r in records if r.get('reason') == 'writer_lock_yield']
    assert len(yields) == blocked_turns and all(r['phase'] == 'semantic' for r in yields)
    assert state.closed


@pytest.mark.parametrize('fence', ['parent', 'generation'])
def test_semantic_lock_yield_rechecks_fence_before_extract(carry_worker, tmp_path, monkeypatch, fence):
    import extract_llm
    import semantic_drain
    import writer_lock
    state, _ = carry_worker
    acquisitions, waits = [], []

    def acquire():
        acquisitions.append(True)
        return (os.open(tmp_path / 'lock', os.O_CREAT | os.O_RDWR, 0o600)
                if len(acquisitions) == 1 else None)

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 3:
            if fence == 'parent':
                state.alive = False
            else:
                state.generation = (False, 2)

    monkeypatch.setattr(writer_lock, 'acquire_run_lock', acquire)
    monkeypatch.setattr(extract_llm, 'run_pending',
                        lambda *a, **kw: state.events.append('extract') or {'done': 1})
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(semantic_drain, 'run_due', lambda *a, **kw: pytest.fail('stale semantic work'))
    monkeypatch.setattr(backlog.time, 'sleep', sleep)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert state.events == ['extract'] and waits == [1, 1, 1]
    assert state.closed


@pytest.mark.parametrize('diagnostics,expected', [
    ({'failed': 0, 'held_prior': 2, 'carried': 3, 'disk_low': False,
      'llm_calls': {'calls': 0, 'private': 'synthetic-private-detail'}},
     {'failed': 0, 'held_prior': 2, 'carried': 3, 'disk_low': False, 'llm_calls': {'calls': 0}}),
    ({'failed': 4, 'held_prior': 0, 'carried': 0, 'disk_low': True, 'llm_calls': {'calls': 5}},
     {'failed': 4, 'held_prior': 0, 'carried': 0, 'disk_low': True, 'llm_calls': {'calls': 5}}),
    ({}, {}),
    ({'failed': True, 'held_prior': -1, 'carried': 1.5, 'disk_low': 1, 'llm_calls': {'calls': True}}, {}),
    ({'failed': 'synthetic-private-detail', 'held_prior': None,
      'carried': {'private': 'synthetic-private-detail'}, 'disk_low': 'synthetic-private-detail',
      'llm_calls': {'calls': -1}}, {}),
    ({'disk_low': None, 'llm_calls': ['synthetic-private-detail']}, {}),
    ({'llm_calls': {'calls': 1.5}}, {}),
    ({'llm_calls': {'calls': 'synthetic-private-detail'}}, {}),
    ({'llm_calls': {'private': 'synthetic-private-detail'}}, {}),
    # same-pass replacement: a bounded count and a fixed stop class only
    ({'refilled': 0}, {'refilled': 0}),
    ({'refilled': 64}, {'refilled': 64}),
    ({'refilled': True}, {}), ({'refilled': -1}, {}), ({'refilled': 65}, {}), ({'refilled': 1.5}, {}),
    ({'refill_stopped': True, 'refill_stop_error': 'runtime_error'},
     {'refill_stopped': True, 'refill_stop_error': 'runtime_error'}),
    ({'refill_stopped': True, 'refill_stop_error': 'synthetic-private-detail'},
     {'refill_stopped': True, 'refill_stop_error': 'unclassified'}),
    ({'refill_stopped': True, 'refill_stop_error': ['runtime_error']},
     {'refill_stopped': True, 'refill_stop_error': 'unclassified'}),
    ({'refill_stopped': True, 'refill_stop_error': type('PrivateCode', (str,), {})('runtime_error')},
     {'refill_stopped': True, 'refill_stop_error': 'unclassified'}),
    ({'refill_stopped': False, 'refill_stop_error': 'runtime_error'}, {}),
    ({'refill_stopped': 1, 'refill_stop_error': 'runtime_error'}, {}),
    ({'refill_stop_error': 'runtime_error'}, {}),
])
def test_worker_logs_only_safe_existing_diagnostics(carry_worker, monkeypatch, capsys, diagnostics, expected):
    import extract_llm
    state, _ = carry_worker

    def extract(*args, **kwargs):
        state.alive = False
        return {'done': 1, **diagnostics, 'private': 'synthetic-private-detail',
                'pids': ['synthetic-private-detail']}

    monkeypatch.setattr(extract_llm, 'run_pending', extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    with legacy_cloud_routes():
        backlog.worker(991)
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    passes = [item for item in records if item['event'] == 'cloud_backlog_pass']
    assert len(passes) == 1 and state.closed
    keys = {'failed', 'held_prior', 'carried', 'disk_low', 'llm_calls', 'refilled',
            'refill_stopped', 'refill_stop_error'}
    assert {key: passes[0][key] for key in keys if key in passes[0]} == expected
    assert 'private' not in passes[0] and 'pids' not in passes[0]
    assert 'synthetic-private-detail' not in json.dumps(records)


@pytest.mark.parametrize('block', [None, 'mode', 'stop', 'budget'])
def test_worker_waits_and_reloads_unreadable_config(carry_worker, monkeypatch, capsys, block):
    import extract_llm
    import mcs_util
    state, _ = carry_worker
    state.block = block
    original = mcs_util.load_config
    reads, waits = [], []

    def load():
        reads.append(True)
        if len(reads) == 1:
            raise mcs_util.ProviderSettingsUnreadable('synthetic-private-detail')
        return original()

    def extract(*args, **kwargs):
        state.events.append('extract')
        state.alive = False
        return {'done': 1}

    def sleep(seconds):
        waits.append(seconds)
        if len(reads) == 2:
            state.alive = False

    monkeypatch.setattr(mcs_util, 'load_config', load)
    monkeypatch.setattr(extract_llm, 'run_pending', extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(backlog.time, 'sleep', sleep)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert len(reads) == 2
    assert waits == ([10] if block is None else [10, 10])
    assert state.events == (['extract'] if block is None else [])
    assert state.closed
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(item['event'] == 'cloud_backlog_deferred'
               and item['reason'] == 'provider_settings_unreadable' for item in records)
    assert all(type(item['ts']) is float and type(item['pid']) is int for item in records)
    assert 'synthetic-private-detail' not in json.dumps(records)


def test_worker_keeps_unreadable_config_closed_without_work(carry_worker, monkeypatch, capsys):
    import extract_llm
    import mcs_util
    state, _ = carry_worker
    reads, waits = [], []

    def load():
        reads.append(True)
        raise mcs_util.ProviderSettingsUnreadable('synthetic-private-detail')

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            state.alive = False

    monkeypatch.setattr(mcs_util, 'load_config', load)
    monkeypatch.setattr(extract_llm, 'run_pending', lambda *a, **kw: pytest.fail('unreadable config admitted'))
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(backlog.time, 'sleep', sleep)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert len(reads) == 2 and waits == [10, 10]
    assert state.events == [] and state.closed
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    holds = [item for item in records if item['event'] == 'cloud_backlog_deferred']
    assert len(holds) == 1 and holds[0]['reason'] == 'provider_settings_unreadable'
    assert type(holds[0]['ts']) is float and type(holds[0]['pid']) is int
    assert 'synthetic-private-detail' not in json.dumps(records)


@pytest.mark.parametrize('gate,code', [
    ('mode', 'cloud_mode_off'),
    ('profile', 'cloud_profile_unavailable'),
    ('global-paused', 'paused'),
    ('global-circuit', 'circuit_open'),
    ('global-unknown', 'cloud_blocked'),
    ('budget-daily_cap', 'daily_cap'),
    ('budget-unknown', 'cloud_blocked'),
    ('global-http_429', 'http_429'),
    ('global-auth_error', 'auth_error'),
    ('global-payment_required', 'payment_required'),
    ('global-contract_error', 'contract_error'),
    ('global-transport', 'transport'),
    ('budget-expired', 'expired'),
    ('budget-not_started', 'not_started'),
])
def test_worker_reports_each_wait_reason_once_per_change(carry_worker, monkeypatch, capsys, gate, code):
    import extract_llm
    state, _ = carry_worker
    if gate == 'mode':
        state.block = 'mode'
    elif gate == 'profile':
        monkeypatch.setattr(cloud_profile_contract, 'resolve_profile',
                            lambda *a, **kw: (None, ['config: synthetic-private-detail']))
    elif gate == 'global-paused':
        monkeypatch.setattr(extract_llm.cloud_policy, 'global_block_reason', lambda *a, **kw: 'paused')
    elif gate == 'global-circuit':
        monkeypatch.setattr(extract_llm.cloud_policy, 'global_block_reason', lambda *a, **kw: 'circuit_open')
    elif gate == 'global-unknown':
        monkeypatch.setattr(extract_llm.cloud_policy, 'global_block_reason',
                            lambda *a, **kw: 'synthetic-private-detail')
    elif gate.startswith('global-'):
        monkeypatch.setattr(extract_llm.cloud_policy, 'global_block_reason', lambda *a, **kw: code)
    elif gate in ('budget-daily_cap', 'budget-expired', 'budget-not_started'):
        monkeypatch.setattr(extract_llm.cloud_policy, 'budget_block_reason', lambda *a, **kw: code)
    else:
        monkeypatch.setattr(extract_llm.cloud_policy, 'budget_block_reason',
                            lambda *a, **kw: 'synthetic-private-detail')
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            state.alive = False

    monkeypatch.setattr(backlog.time, 'sleep', sleep)
    monkeypatch.setattr(extract_llm, 'run_pending', lambda *a, **kw: pytest.fail('blocked work ran'))
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert waits == [10, 10] and state.events == [] and state.closed
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    holds = [item for item in records if item['event'] == 'cloud_backlog_deferred']
    assert len(holds) == 1 and holds[0]['reason'] == code
    assert type(holds[0]['ts']) is float and type(holds[0]['pid']) is int
    assert 'synthetic-private-detail' not in json.dumps(records)


@pytest.mark.parametrize("block", ["stop", "budget", "mode"])
def test_worker_settles_paid_carry_before_no_new_send_gate(carry_worker, monkeypatch, block):
    import extract_llm
    state, fake_ledger = carry_worker
    item = object()

    def extract(ledger, **kw):
        state.events.append("extract")
        state.block = block
        state.received = (ledger, list(kw["carry"]))
        return {"done": 1, "carry": [item]}

    def settle(ledger, carry, **kw):
        state.events.append("settle")
        assert ledger is fake_ledger and carry == [item]
        assert kw["final"] is False and kw["fence"] == (False, 1)
        assert kw["preserve_on_fence_loss"] is True and kw["deadline"] > 0
        carry.clear()
        return {"done": 1, "held_prior": 0, "deferred": 0}, 1, set()

    def sleep(_):
        if state.block:
            state.events.append("blocked")
            state.alive = False

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(backlog.time, "sleep", sleep)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert state.events == ["extract", "settle", "blocked"]
    assert state.received == (fake_ledger, [])
    assert state.closed



def test_blocked_primary_ordered_resolution_stops_worker_before_run_pending(carry_worker, monkeypatch, capsys, tmp_path):
    """The connection point: a real ordered resolution drives the worker's wait.

    Both providers configured, primary over its cap, secondary clean: the
    worker's own resolve_profile(ordered=True) keeps the primary contract and
    the primary-specific reason is what the wait reports — work never enters
    run_pending, so no reservation and no POST can happen."""
    import cloud_policy
    import extract_llm
    state, _ = carry_worker
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "provider": "anthropic",
                         "provider_order": ["anthropic", "openai"],
                         "daily_cost_limit_usd": 80, "monthly_cost_limit_usd": 80,
                         "provider_budgets": {"anthropic": {
                             "daily_cost_limit_usd": 0, "monthly_cost_limit_usd": 0}}}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: cfg)
    monkeypatch.setattr(mcs_util, "DB", str(tmp_path / "real-ledger.db"))
    monkeypatch.setattr(ledger_module, "Ledger", _REAL_LEDGER)
    monkeypatch.setattr(extract_llm.cloud_policy, "budget_block_reason", _REAL_BUDGET_BLOCK_REASON)
    monkeypatch.setattr(cloud_policy, "pricing_valid", lambda *a, **kw: True)
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            state.alive = False

    monkeypatch.setattr(backlog.time, "sleep", sleep)
    monkeypatch.setattr(extract_llm, "run_pending", lambda *a, **kw: pytest.fail("blocked work ran"))
    monkeypatch.setattr(extract_llm_resident, "run_pending", extract_llm.run_pending)
    with legacy_cloud_routes():
        backlog.worker(991)
    # state.closed belongs to the fixture's fake ledger; the real one closes
    # without touching it. The connection under test is the wait shape.
    assert waits == [10, 10] and state.events == []
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    holds = [item for item in records if item["event"] == "cloud_backlog_deferred"]
    assert len(holds) == 1 and holds[0]["reason"] == "provider_daily_cap"


def test_worker_limits_pinned_resume_to_admitted_rows(carry_worker, monkeypatch):
    import attachment_inference
    import extract_llm
    state, _ = carry_worker
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1]}, "attachment_ocr": {"enabled": True}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: cfg)
    monkeypatch.setattr(cloud_backlog_pool, "_backlog_admission", lambda *args: ({17, 18}, None))
    monkeypatch.setattr(extract_llm, "cloud_backlog_admissions", lambda *args: {17, 19})
    monkeypatch.setattr(attachment_inference, "run_pending", lambda *a, **kw: pytest.fail("OCR ran"))

    def resume(led, **kwargs):
        state.events.append(kwargs["admitted_ids"])
        if len(state.events) == 2:
            state.alive = False
        return {"done": 1}

    monkeypatch.setattr(extract_llm, "run_pending", resume)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert state.events == [{17}, {17}]


def test_worker_keeps_paid_carry_when_extract_return_omits_carry(carry_worker, monkeypatch):
    import extract_llm
    state, fake_ledger = carry_worker
    item = object()
    seen = []

    def extract(ledger, **kw):
        state.block = "stop"
        seen.append(kw["carry"])
        state.carry = kw["carry"]
        state.carry.append(item)
        return {"done": 1}

    def settle(ledger, carry, **kw):
        assert ledger is fake_ledger and carry is state.carry and carry == [item]
        state.events.append("settle")
        carry.clear()
        return {"done": 0, "held_prior": 0, "deferred": 0}, 0, set()

    def sleep(_):
        if state.block:
            state.alive = False

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(backlog.time, "sleep", sleep)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert len(seen) == 1 and seen[0] is state.carry
    assert state.events == ["settle"]
    assert state.carry == [] and state.closed


@pytest.mark.parametrize('reasons,expected', [
    ({'deadline': 1, 'busy': 1, 'synthetic-private-detail': 8}, {'deadline': 1, 'busy': 1}),
    ({'deadline': 1, 'synthetic-private-detail': 1}, {'unclassified': 2}),
    ({'quality_checkpoint_unverified': 1, 'busy': 1},
     {'quality_checkpoint_unverified': 1, 'busy': 1}),
])
def test_worker_does_not_settle_old_carry_after_update_fence(
        carry_worker, monkeypatch, capsys, reasons, expected):
    import extract_llm
    state, _ = carry_worker
    item = object()

    def extract(ledger, **kw):
        state.generation = (False, 2)
        state.carry = kw["carry"]
        state.carry.append(item)
        return {"done": 0, "deferred": 2, "defer_reasons": reasons,
                "updated": True, "private": "synthetic-private-detail"}

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", lambda *a, **kw: state.events.append("settle"))
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert state.events == [] and state.carry == [item] and state.closed
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    passes = [item for item in records if item['event'] == 'cloud_backlog_pass']
    assert len(passes) == 1
    assert passes[0]['updated'] is True and passes[0]['deferred'] == 2
    assert passes[0]['defer_reasons'] == expected
    assert 'synthetic-private-detail' not in json.dumps(records)


def test_worker_reports_carry_settlement_with_fixed_reasons(carry_worker, monkeypatch, capsys):
    import extract_llm
    state, _ = carry_worker
    item = object()

    def extract(ledger, **kw):
        state.memory = False
        state.carry = [item]
        return {"done": 1, "carry": state.carry}

    def settle(ledger, carry, **kw):
        assert kw["report"] is False
        carry.clear()
        return {"done": 2, "held_prior": 1, "deferred": 3,
                "defer_reasons": {"update_fence": 2, "synthetic-private-detail": 1}}, 3, set()

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    with legacy_cloud_routes():
        backlog.worker(991)
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    settled = [r for r in records if r['event'] == 'cloud_carry_settled']
    assert len(settled) == 1
    assert {k: settled[0][k] for k in ('carried', 'kept', 'done', 'held_prior', 'deferred', 'defer_reasons')} == {
        'carried': 1, 'kept': 0, 'done': 2, 'held_prior': 1, 'deferred': 3, 'defer_reasons': {'update_fence': 2}}
    assert 'synthetic-private-detail' not in json.dumps(records)


def test_worker_attempts_paid_carry_before_low_memory_exit(carry_worker, monkeypatch):
    import extract_llm
    state, fake_ledger = carry_worker
    item = object()

    def extract(ledger, **kw):
        state.memory = False
        state.carry = [item]
        return {"done": 1, "carry": state.carry}

    def settle(ledger, carry, **kw):
        assert ledger is fake_ledger and carry == [item]
        assert kw["final"] is False and kw["fence"] == (False, 1)
        assert kw["preserve_on_fence_loss"] is True and kw["deadline"] > 0
        state.events.append("settle")
        carry.clear()
        return {"done": 1, "held_prior": 0, "deferred": 0}, 1, set()

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert state.events == ["settle"] and state.carry == [] and state.closed


def test_worker_retries_retained_paid_carry_before_starting_more_work(carry_worker, monkeypatch):
    import extract_llm
    state, _ = carry_worker
    item = object()

    def extract(ledger, **kw):
        state.events.append("extract")
        state.carry = [item]
        state.block = "stop"
        return {"done": 1, "carry": state.carry}

    def settle(ledger, carry, **kw):
        assert carry is state.carry and carry == [item]
        state.events.append("settle")
        if state.events.count("settle") == 3:
            carry.clear()
        return {"done": 0, "held_prior": 0, "deferred": 0}, 0, set()

    def sleep(seconds):
        if seconds == 10:
            state.alive = False

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(backlog.time, "sleep", sleep)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert state.events == ["extract", "settle", "settle", "settle"]
    assert state.carry == [] and state.closed


def test_worker_retries_same_paid_carry_after_temporary_sqlite_lock(carry_worker, monkeypatch):
    import extract_llm
    state, fake_ledger = carry_worker
    item = object()

    def extract(ledger, **kw):
        state.events.append("extract")
        state.carry = [item]
        state.block = "stop"
        return {"done": 1, "carry": state.carry}

    def settle(ledger, carry, **kw):
        assert ledger is fake_ledger and carry is state.carry and carry == [item]
        assert kw["final"] is False and kw["fence"] == (False, 1)
        assert kw["preserve_on_fence_loss"] is True and kw["deadline"] > 0
        state.events.append("settle")
        if state.events.count("settle") == 1:
            raise sqlite3.OperationalError("database is locked")
        carry.clear()
        return {"done": 1, "held_prior": 0, "deferred": 0}, 1, set()

    def sleep(_):
        if state.carry == []:
            state.alive = False

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(backlog.time, "sleep", sleep)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert state.events == ["extract", "settle", "settle"]
    assert state.carry == [] and state.closed


@pytest.mark.parametrize('settled', [
    {"done": 1, "held_prior": 0, "deferred": 0},
    {"done": 0, "held_prior": 0, "deferred": 1, "defer_reasons": {"update_fence": 1}},
    {"done": 0, "held_prior": 1, "deferred": 1, "defer_reasons": {"lease_renewal_failed": 1}},
])
def test_worker_records_carry_results_settled_outside_run_pending(
        carry_worker, monkeypatch, capsys, settled):
    """Results the worker's own settle saves or releases outside run_pending are
    recorded as a cloud_carry_settled event; they are not added to pass.done."""
    import extract_llm
    state, fake_ledger = carry_worker
    item = object()

    def extract(ledger, **kw):
        state.block = "stop"
        state.carry = kw["carry"]
        state.carry.append(item)
        return {"done": 1, "carry": state.carry}

    def settle(ledger, carry, **kw):
        assert ledger is fake_ledger and carry == [item]
        carry.clear()
        return dict(settled), settled.get("done", 0), set()

    def sleep(_):
        if state.block:
            state.alive = False

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(backlog.time, "sleep", sleep)
    with legacy_cloud_routes():
        backlog.worker(991)
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    events = [record for record in records if record['event'] == 'cloud_carry_settled']
    assert len(events) == 1
    assert events[0]['trigger'] == 'loop' and events[0]['done_unit'] == 'messages'
    assert {key: events[0][key] for key in ('done', 'held_prior', 'deferred', 'defer_reasons')} == {
        'done': settled.get('done', 0), 'held_prior': settled.get('held_prior', 0),
        'deferred': settled.get('deferred', 0),
        'defer_reasons': settled.get('defer_reasons') or {}}
    passes = [record for record in records if record['event'] == 'cloud_backlog_pass']
    assert [record['done'] for record in passes] == [1]


def test_worker_carry_settle_without_results_emits_no_event(carry_worker, monkeypatch, capsys):
    """A settle that saves or releases nothing writes no event."""
    import extract_llm
    state, _ = carry_worker
    item = object()

    def extract(ledger, **kw):
        state.block = "stop"
        state.carry = kw["carry"]
        state.carry.append(item)
        return {"done": 1, "carry": state.carry}

    def settle(ledger, carry, **kw):
        carry.clear()
        return {"done": 0, "held_prior": 0, "deferred": 0, "defer_reasons": {}}, 0, set()

    def sleep(_):
        if state.block:
            state.alive = False

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(backlog.time, "sleep", sleep)
    with legacy_cloud_routes():
        backlog.worker(991)
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [record for record in records if record['event'] == 'cloud_carry_settled'] == []


def test_worker_exit_settle_records_its_results(carry_worker, monkeypatch, capsys):
    """Deferred results still held when the worker exits are settled — and recorded —
    once more with trigger 'exit'."""
    import extract_llm
    state, _ = carry_worker
    item = object()

    def extract(ledger, **kw):
        state.memory = False
        state.carry = [item]
        return {"done": 1, "carry": state.carry}

    def settle(ledger, carry, **kw):
        return {"done": 0, "held_prior": 0, "deferred": len(carry),
                "defer_reasons": {"write_unavailable": len(carry)}}, 0, set()

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    with legacy_cloud_routes():
        backlog.worker(991)
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    events = [record for record in records if record['event'] == 'cloud_carry_settled']
    assert [record['trigger'] for record in events] == ['loop', 'exit']
    assert all(record['deferred'] == 1 and record['defer_reasons'] == {"write_unavailable": 1}
               for record in events)


def test_worker_budget_check_uses_the_purpose_limit(carry_worker, monkeypatch):
    """Without provider_profiles the budget judgement runs against the purpose's
    output limit (backlog: 8192), not the old 1600 fallback."""
    import cloud_policy
    state, _ = carry_worker
    calls = []

    def budget(ledger, settings, **kw):
        calls.append(kw)
        return "budget"

    def sleep(_):
        state.alive = False

    monkeypatch.setattr(cloud_policy, "budget_block_reason", budget)
    monkeypatch.setattr(backlog.time, "sleep", sleep)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert calls
    for call in calls:
        assert call["max_tokens"] == 8192
        assert call["selection"]["max_tokens"] == 8192


def test_startup_wait_exits_on_memory_loss_without_opening_ledger(monkeypatch):
    import extract_llm
    import ledger
    import writer_lock
    memory = iter([True, False])
    locks = []
    monkeypatch.setattr(backlog, "_parent", None)
    monkeypatch.setattr(backlog.os, "getppid", lambda: 991)
    monkeypatch.setattr(writer_lock, "updater_state", lambda: (False, 1))
    monkeypatch.setattr(extract_llm, "_context_memory_available", lambda: next(memory))
    monkeypatch.setattr(extract_llm_resident, '_context_memory_available', extract_llm._context_memory_available)
    monkeypatch.setattr(writer_lock, "acquire_run_lock", lambda: locks.append(True))
    monkeypatch.setattr(backlog.time, "sleep", lambda _: None)
    monkeypatch.setattr(ledger, "Ledger", lambda *a: pytest.fail("low memory opened ledger"))
    with legacy_cloud_routes():
        backlog.worker(991)
    assert locks == [True]


def test_worker_retires_only_after_paid_carry_settles(carry_worker, monkeypatch, capsys):
    import extract_llm
    import mcs_util
    state, _ = carry_worker
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "max_concurrency": 4},
           "extract": {"patient_context": {"enabled": False}}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: cfg)
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: 4)
    item = object()

    def extract(ledger, **kwargs):
        state.events.append("extract")
        cfg["cloud_llm"]["max_concurrency"] = 1
        state.carry = [item]
        return {"done": 1, "carry": state.carry}

    def settle(ledger, carry, **kwargs):
        assert carry == [item]
        state.events.append("settle")
        carry.clear()
        return {"done": 0, "held_prior": 0, "deferred": 0}, 0, set()

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    with legacy_cloud_routes():
        backlog.worker(991, index=2)
    assert state.events == ["extract", "settle"] and state.closed
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert records[-1]['event'] == 'cloud_worker_retired'
    assert records[-1]['reason'] == 'capacity_reduced'


@pytest.mark.parametrize("index,context_on,retires", [
    (3, True, True), (2, True, True),   # the context share takes two of four places back
    (1, True, False),
    (3, False, False),                  # with patient context off the whole target stays
])
def test_worker_gives_back_the_places_of_the_context_share(carry_worker, monkeypatch, capsys,
                                                           index, context_on, retires):
    import extract_llm
    import mcs_util
    state, _ = carry_worker
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "max_concurrency": 4},
           "extract": {"patient_context": {"enabled": context_on}}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: cfg)
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: 4)

    def extract(ledger, **kwargs):
        state.events.append("extract")
        state.alive = False
        return {"done": 0}
    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    with legacy_cloud_routes():
        backlog.worker(991, index=index)
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    if retires:
        assert state.events == []
        assert records[-1] == {**records[-1], "event": "cloud_worker_retired", "reason": "capacity_reduced"}
    else:
        assert state.events == ["extract"]
        assert "cloud_worker_retired" not in [record["event"] for record in records]


def test_worker_settles_paid_carry_before_a_closed_pool_gate_retires_it(carry_worker, monkeypatch, capsys):
    import extract_llm
    import mcs_util
    state, _ = carry_worker
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "max_concurrency": 4}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: cfg)
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: 4)
    clock = iter(range(0, 10 ** 6, 61))     # every gate check is due
    monkeypatch.setattr(backlog, "time", SimpleNamespace(
        monotonic=lambda: float(next(clock)), sleep=lambda _: None, time=time.time))
    gate = [True]
    monkeypatch.setattr(cloud_backlog_pool, "backlog_admits", lambda *a: gate[-1])
    item = object()

    def extract(ledger, **kwargs):
        state.events.append("extract")
        gate.append(False)                   # a spend hold starts during this unit
        state.carry = [item]
        return {"done": 1, "carry": state.carry}

    def settle(ledger, carry, **kwargs):
        state.events.append("settle")
        carry.clear()
        return {"done": 0, "held_prior": 0, "deferred": 0}, 0, set()

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    with legacy_cloud_routes():
        backlog.worker(991, index=0)
    assert state.events == ["extract", "settle"] and state.closed
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert records[-1] == {**records[-1], "event": "cloud_worker_retired", "reason": "cloud_blocked"}


@pytest.mark.parametrize("capacity,index", [(0, 0), (1, 2)])
def test_low_memory_target_retires_idle_worker_without_work(carry_worker, monkeypatch, capacity, index):
    import extract_llm
    state, _ = carry_worker
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: capacity)
    monkeypatch.setattr(extract_llm, "run_pending", lambda *a, **kw: pytest.fail("retired worker started work"))
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    with legacy_cloud_routes():
        backlog.worker(991, index=index)
    assert state.closed and state.events == []


def test_memory_target_tolerates_one_resident_worker(carry_worker, monkeypatch):
    import extract_llm
    import mcs_util
    state, _ = carry_worker
    # Patient context off: the memory sample alone sets this worker's place.
    monkeypatch.setattr(mcs_util, "load_config", lambda: {
        "cloud_llm": {"mode": "on", "project_ids": [1]}, "extract": {"patient_context": {"enabled": False}}})
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: 1)

    def extract(*a, **kw):
        state.events.append("extract")
        state.alive = False
        return {"done": 1}

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    with legacy_cloud_routes():
        backlog.worker(991, index=1)
    assert state.closed and state.events == ["extract"]


def test_repeated_carry_failure_backs_off_without_sending_again(carry_worker, monkeypatch):
    import extract_llm
    state, _ = carry_worker
    item = object()
    delays = []

    def extract(*a, **kw):
        state.events.append("extract")
        state.carry = [item]
        return {"done": 1, "carry": state.carry}

    def settle(ledger, carry, **kw):
        assert carry == [item]
        state.events.append("settle")
        raise sqlite3.OperationalError("synthetic locked database")

    def sleep(seconds):
        delays.append(seconds)
        if len(delays) == 7:
            state.alive = False

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(backlog.time, "sleep", sleep)
    monkeypatch.setattr(backlog.random, "uniform", lambda lo, hi: 1.0)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert delays == [2, 4, 8, 16, 32, 60, 60]
    assert state.events.count("extract") == 1
    assert state.carry == [item] and state.closed


def test_worker_waits_without_cloud_work_when_routes_closed(carry_worker, monkeypatch, capsys):
    """Live closed policy: no extract/semantic pass runs and no send is admitted."""
    import extract_llm
    import semantic_drain
    state, _ = carry_worker
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            state.alive = False

    monkeypatch.setattr(extract_llm, "run_pending",
                        lambda *a, **kw: pytest.fail("closed route admitted extract"))
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(semantic_drain, "run_due",
                        lambda *a, **kw: pytest.fail("closed route admitted semantic"))
    monkeypatch.setattr(backlog.time, "sleep", sleep)
    backlog.worker(991)
    assert waits == [10, 10] and state.events == [] and state.closed
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    holds = [item for item in records
             if item.get('event') == 'cloud_backlog_deferred' and item.get('reason') == 'cloud_route_closed']
    assert len(holds) == 1


def test_indexed_worker_retires_when_routes_close(carry_worker, monkeypatch, capsys):
    """Live closed policy: an indexed worker retires instead of sending."""
    import extract_llm
    state, _ = carry_worker
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: 4)
    monkeypatch.setattr(extract_llm, "run_pending",
                        lambda *a, **kw: pytest.fail("closed route admitted extract"))
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    backlog.worker(991, index=0)
    assert state.events == [] and state.closed
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert records[-1]['event'] == 'cloud_worker_retired'
    assert records[-1]['reason'] == 'cloud_route_closed'


def test_worker_settles_paid_carry_before_route_close_gate(carry_worker, monkeypatch):
    """Paid carry produced before closure still settles; no further pass runs."""
    import cloud_policy
    import extract_llm
    state, _ = carry_worker
    routes = {"open": True}
    monkeypatch.setattr(cloud_policy, "send_route",
                        lambda route: routes["open"] or route == "patient_context")
    item = object()

    def extract(*a, **kw):
        state.events.append("extract")
        routes["open"] = False
        state.carry = [item]
        return {"done": 1, "carry": state.carry}

    def settle(ledger, carry, **kw):
        state.events.append("settle")
        assert carry == [item]
        carry.clear()
        return {"done": 1, "held_prior": 0, "deferred": 0}, 1, set()

    def sleep(seconds):
        if seconds == 10:
            state.alive = False

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(extract_llm, "_settle_carry", settle)
    monkeypatch.setattr(extract_llm_resident, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(extract_llm_runner, '_settle_carry', extract_llm._settle_carry)
    monkeypatch.setattr(backlog.time, "sleep", sleep)
    backlog.worker(991)
    assert state.events == ["extract", "settle"] and state.carry == [] and state.closed


def test_phase_progress_reports_fixed_stage_without_payload(monkeypatch, capsys):
    class Stopped:
        def __init__(self):
            self.waits = 0

        def wait(self, seconds):
            assert seconds == 60
            self.waits += 1
            return self.waits > 1

        def set(self):
            pass

    class Reporter:
        def __init__(self, *, target, daemon):
            assert daemon is True
            self.target = target

        def start(self):
            self.target()

        def join(self, timeout=None):
            assert timeout == 0.1
            pass

    monkeypatch.setattr(backlog.threading, "Event", Stopped)
    monkeypatch.setattr(backlog.threading, "Thread", Reporter)
    with backlog._phase_progress("semantic"):
        pass
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r['event'] for r in records] == ['cloud_backlog_phase', 'cloud_backlog_progress']
    assert all(r['phase'] == 'semantic' and type(r['ts']) is float and type(r['pid']) is int for r in records)
    assert records[1]['elapsed_s'] >= 0


def test_phase_progress_never_waits_indefinitely_for_blocked_log_output(monkeypatch):
    joins = []
    class BlockedReporter:
        def __init__(self, *, target, daemon):
            assert daemon is True
        def start(self):
            pass
        def join(self, timeout=None):
            assert timeout is not None and 0 < timeout <= 0.1
            joins.append(timeout)
    monkeypatch.setattr(backlog.threading, "Thread", BlockedReporter)
    with backlog._phase_progress("semantic"):
        pass
    assert joins == [0.1]


@pytest.mark.parametrize("value", [None, True, False, -1, float("nan"), float("inf"),
                                  float("-inf"), 10 ** 400, "synthetic-private-detail", [], {}])
def test_timing_observation_does_not_fabricate_unmeasured_seconds(value):
    record = cloud_backlog_codes._pass_timing_observation({
        "transport": {key: value for key in cloud_backlog_codes._TRANSPORT_SECONDS},
        "run_lock_lost_detail": {"kind": "llm", "transport_s": value,
                                 "reacquire_s": value, "window_s": value}})
    assert record["transport"] == dict.fromkeys(cloud_backlog_codes._TRANSPORT_SECONDS)
    assert record["run_lock_lost_detail"] == {
        "kind": "llm", "transport_s": None, "reacquire_s": None, "window_s": None}
    assert record["request_slot_wait_s"] is record["worker_rss_bytes"] is None
    assert "synthetic-private-detail" not in json.dumps(record, allow_nan=False)


def test_timing_observation_forwards_a_selection_lock_loss():
    detail = {"kind": "select", "transport_s": 41.0, "reacquire_s": 619.0,
              "window_s": 619.0, "job_id": "synthetic-private-detail"}
    record = cloud_backlog_codes._pass_timing_observation({"run_lock_lost_detail": detail})
    assert record["run_lock_lost_detail"] == {
        "kind": "select", "transport_s": 41.0, "reacquire_s": 619.0, "window_s": 619.0}


@pytest.mark.parametrize("detail", [None, [], True, {"kind": "synthetic-private-detail"},
                                   {"kind": ["llm"]}, {"kind": {"private": "detail"}}])
def test_timing_observation_filters_unknown_lock_loss_kind(detail):
    record = cloud_backlog_codes._pass_timing_observation({"run_lock_lost_detail": detail})
    assert record["run_lock_lost_detail"] is None
    assert record["transport"] == dict.fromkeys(cloud_backlog_codes._TRANSPORT_SECONDS)


def test_timing_observation_forwards_only_fixed_lock_hold_keys():
    record = cloud_backlog_codes._pass_timing_observation({
        "lock_hold": {"hold_max_s": 12.5, "hold_sum_s": 30.0, "hold_count": 3,
                      "private": "synthetic-private-detail"}})
    assert record["lock_hold"] == {"hold_max_s": 12.5, "hold_sum_s": 30.0,
                                   "hold_count": 3}
    assert "synthetic-private-detail" not in json.dumps(record)


@pytest.mark.parametrize("value", [None, True, -1, float("nan"), float("inf"),
                                  "synthetic-private-detail", [], {}])
def test_timing_observation_does_not_fabricate_lock_hold_seconds(value):
    record = cloud_backlog_codes._pass_timing_observation({
        "lock_hold": {"hold_max_s": value, "hold_sum_s": value, "hold_count": value}})
    assert record["lock_hold"] == {"hold_max_s": None, "hold_sum_s": None,
                                   "hold_count": None}
    assert "synthetic-private-detail" not in json.dumps(record, allow_nan=False)


@pytest.mark.parametrize("result", [{}, {"transport": {}}, {"lock_hold": None},
                                    {"lock_hold": []}, {"lock_hold": "synthetic-private-detail"}])
def test_timing_observation_omits_lock_hold_for_passes_without_it(result):
    # extract-side per-write passes and fd-less semantic passes carry no
    # lock_hold — the record must not fabricate the key either
    record = cloud_backlog_codes._pass_timing_observation(result)
    assert "lock_hold" not in record
    assert "synthetic-private-detail" not in json.dumps(record)


def test_worker_forwards_measured_semantic_timings_without_payload(carry_worker, monkeypatch, capsys):
    import extract_llm
    import semantic_drain
    state, _ = carry_worker
    measured = dict(zip(cloud_backlog_codes._TRANSPORT_SECONDS, (12.125, 7.5, 4, 0, 1.5, 0)))
    detail = {"kind": "jev", "transport_s": 3.25, "reacquire_s": 5, "window_s": 6}
    monkeypatch.setattr(extract_llm, "run_pending", lambda *a, **kw: {"done": 1})
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    hold = {"hold_max_s": 5.5, "hold_sum_s": 9.0, "hold_count": 2,
            "private": "synthetic-private-detail"}
    def semantic(*args, **kwargs):
        state.alive = False
        return {"done": 0, "transport": {**measured, "private": "synthetic-private-detail"},
                "lock_hold": dict(hold),
                "run_lock_lost_detail": {**detail, "project_id": "synthetic-private-detail",
                                         "error": "synthetic-private-detail"}}
    monkeypatch.setattr(semantic_drain, "run_due", semantic)
    with legacy_cloud_routes():
        backlog.worker(991)
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    passes = [r for r in records if r["event"] == "cloud_backlog_pass"]
    assert len(passes) == 2 and state.closed
    assert [p["done_unit"] for p in passes] == ["messages", "jobs"]
    assert all(p["completion_basis"] ==
               "saved_work_units_not_patient_clinical_or_delivery_completion" for p in passes)
    assert passes[0]["transport"] == dict.fromkeys(cloud_backlog_codes._TRANSPORT_SECONDS)
    assert passes[0]["run_lock_lost_detail"] is None
    assert "lock_hold" not in passes[0]      # the extract pass emits none
    assert passes[1]["transport"] == measured
    assert passes[1]["run_lock_lost_detail"] == detail
    assert passes[1]["lock_hold"] == {k: hold[k] for k in cloud_backlog_codes._LOCK_HOLD_KEYS}
    assert passes[1]["transport_basis"] == "unlocked_call_wall_not_gpu_or_http_only"
    assert passes[1]["request_slot_wait_s"] is passes[1]["worker_rss_bytes"] is None
    assert "synthetic-private-detail" not in json.dumps(records, allow_nan=False)


def test_ocr_failure_yields_the_next_extract_turn_to_chat(carry_worker, monkeypatch):
    import attachment_inference
    import extract_llm
    import mcs_util

    state, _ = carry_worker
    old_config = mcs_util.load_config
    monkeypatch.setattr(mcs_util, 'load_config', lambda: {
        **old_config(), 'attachment_ocr': {'enabled': True}})

    def ocr(*args, **kwargs):
        state.events.append('ocr')
        if state.events.count('ocr') >= 2:
            state.alive = False
        raise OSError('synthetic OCR cursor unavailable')

    def chat(*args, **kwargs):
        state.events.append('extract')
        state.alive = False
        return {'done': 1}

    monkeypatch.setattr(attachment_inference, 'run_pending', ocr)
    monkeypatch.setattr(extract_llm, 'run_pending', chat)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert state.events == ['ocr', 'semantic', 'extract']
    assert state.closed


def test_worker_runs_only_message_extraction_while_the_backlog_is_reopened(carry_worker, monkeypatch, capsys):
    """The owner's bounded reopening covers stored messages: never a semantic turn."""
    import extract_llm
    import mcs_util
    import semantic_drain
    state, _ = carry_worker
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "window_start": "2026-11-01T00:00:00+09:00",
                         "window_budget_usd": 60, "reextract_backlog_until": "2999-01-01T00:00:00+09:00"}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: cfg)
    monkeypatch.setenv(extract_llm.cloud_policy.BACKLOG_WORKER_ENV, "1")
    passes = []

    def extract(*a, **kw):
        passes.append(kw.get("cloud_only"))
        if len(passes) == 3:
            state.alive = False
        return {"done": 1}

    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(semantic_drain, "run_due",
                        lambda *a, **kw: pytest.fail("the semantic backlog is not reopened"))
    backlog.worker(991)
    assert passes == [True, True, True] and state.closed
    phases = [json.loads(line).get("phase") for line in capsys.readouterr().out.splitlines()
              if '"cloud_backlog_pass"' in line]
    assert phases == ["extract", "extract", "extract"]
    # past its end the worker waits like under the closed policy
    cfg["cloud_llm"]["reextract_backlog_until"] = "2026-11-02T00:00:00+09:00"
    state.alive, state.closed = True, False
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        state.alive = False

    monkeypatch.setattr(backlog.time, "sleep", sleep)
    monkeypatch.setattr(extract_llm, "run_pending", lambda *a, **kw: pytest.fail("expired window admitted extract"))
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    backlog.worker(991)
    assert waits == [10] and state.closed


def test_worker_revisits_owned_attachment_pages_while_the_backlog_is_reopened(carry_worker, monkeypatch):
    """A closed new-send route still lets the reopened worker reach paid-page recovery."""
    import attachment_inference
    import extract_llm
    import mcs_util
    state, _ = carry_worker
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "window_start": "2026-11-01T00:00:00+09:00",
                         "window_budget_usd": 60, "reextract_backlog_until": "2999-01-01T00:00:00+09:00"},
           "attachment_ocr": {"enabled": True}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: cfg)
    monkeypatch.setenv(extract_llm.cloud_policy.BACKLOG_WORKER_ENV, "1")
    ocr_calls = []

    def ocr(*args, **kwargs):
        ocr_calls.append(kwargs.get("stage"))
        return {"done": 0, "deferred": 0}

    def extract(*args, **kwargs):
        state.alive = False
        return {"done": 1}

    monkeypatch.setattr(attachment_inference, "run_pending", ocr)
    monkeypatch.setattr(extract_llm, "run_pending", extract)
    monkeypatch.setattr(extract_llm_resident, "run_pending", extract_llm.run_pending)
    backlog.worker(991)
    assert ocr_calls == ["cloud"] and state.closed


def test_worker_runs_only_semantic_when_only_its_window_is_open(carry_worker, monkeypatch):
    import extract_llm
    import mcs_util
    import semantic_drain
    state, _ = carry_worker
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "provider": "anthropic",
        "semantic_backlog_until": "2999-01-01T00:00:00+09:00",
        "daily_cost_limit_usd": 30, "monthly_cost_limit_usd": 300,
        "provider_budgets": {"anthropic": {"daily_cost_limit_usd": 15, "monthly_cost_limit_usd": 150}}}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: cfg)
    monkeypatch.setenv(extract_llm.cloud_policy.BACKLOG_WORKER_ENV, "1")
    monkeypatch.setattr(extract_llm, "run_pending", lambda *a, **kw: pytest.fail("reextract window is closed"))
    monkeypatch.setattr(extract_llm_resident, "run_pending", extract_llm.run_pending)

    def semantic(*args, **kwargs):
        state.events.append("semantic")
        state.alive = False
        return {"done": 1}

    monkeypatch.setattr(semantic_drain, "run_due", semantic)
    backlog.worker(991)
    assert state.events == ["semantic"] and state.closed


def test_the_backlog_workers_spawn_only_while_the_stored_message_backlog_is_reopened(tmp_path, monkeypatch):
    import extract_llm
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(extract_llm.cloud_policy, "api_key", lambda *a: "synthetic-key")
    # Room for both pools: the context children and the stored-message workers share it.
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: min(4, limit))
    spawned = []

    class Child:
        def __init__(self, command, **kw):
            self.context_only = "--context-only" in command
            # only the stored-message workers may make the reopened sends
            assert kw["env"][extract_llm.cloud_policy.BACKLOG_WORKER_ENV] == ("0" if self.context_only else "1")
            self.stopped = False
            spawned.append(self)

        def poll(self):
            return 0 if self.stopped else None

        def terminate(self):
            self.stopped = True

        def wait(self, timeout=None):
            return 0

    def kinds():
        return [child.context_only for child in spawned]

    monkeypatch.setattr(cloud_backlog_pool.subprocess, "Popen", Child)
    closed = {"cloud_llm": {"mode": "on", "project_ids": [1], "provider": "anthropic", "max_concurrency": 4}}
    reopened = {"cloud_llm": {**closed["cloud_llm"], "window_start": "2026-11-01T00:00:00+09:00",
                              "window_budget_usd": 60, "reextract_backlog_until": "2999-01-01T00:00:00+09:00"}}
    ended = {"cloud_llm": {**reopened["cloud_llm"], "reextract_backlog_until": "2026-11-02T00:00:00+09:00"}}
    # the resident owns one context pool; the stored-message workers hang off it
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        for cfg in (closed, ended):
            owner.sync(cfg)
            assert kinds() == [True, True]            # patient-context children only
            owner.last_sync -= 11
            owner.backlog.last_sync -= 11
        owner.sync(reopened)
        assert kinds() == [True, True, False, False]
    finally:
        owner.close()
    assert all(child.stopped for child in spawned)


class _PoolChild:
    """A synthetic child that stays alive until stopped."""
    spawned = None

    def __init__(self, command, **kw):
        self.context_only = "--context-only" in command
        self.stopped = False
        type(self).spawned.append(self)

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        self.stopped = True

    def wait(self, timeout=None):
        return 0


def _reopened_cfg(limit):
    return {"cloud_llm": {"mode": "on", "project_ids": [1], "provider": "anthropic", "max_concurrency": limit,
                          "window_start": "2026-11-01T00:00:00+09:00", "window_budget_usd": 60,
                          "reextract_backlog_until": "2999-01-01T00:00:00+09:00"}}


def _decide_again(owner):
    owner.last_sync -= 11
    if owner.backlog is not None:
        owner.backlog.last_sync -= 11


@pytest.fixture
def pool_children(tmp_path, monkeypatch):
    import extract_llm
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(extract_llm.cloud_policy, "api_key", lambda *a: "synthetic-key")
    monkeypatch.setattr(cloud_backlog_pool, "helper_path", lambda *a, **kw: "/synthetic/helper")
    spawned = []
    monkeypatch.setattr(_PoolChild, "spawned", spawned)
    monkeypatch.setattr(cloud_backlog_pool.subprocess, "Popen", _PoolChild)
    return spawned


def test_context_pool_keeps_at_most_two_children(tmp_path, monkeypatch, pool_children):
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: limit)
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "max_concurrency": 8}}
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        for _ in range(4):
            owner.sync(cfg)
            _decide_again(owner)
        assert len(owner.children) == cloud_backlog_pool.CONTEXT_WORKERS_MAX == 2
        assert all(child.context_only for child in pool_children)
    finally:
        owner.close()


def test_context_pool_refills_its_second_child_with_room_for_two(tmp_path, monkeypatch, pool_children):
    # One child of two with room for exactly two is not a borderline sample to hold.
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: min(2, limit))
    monkeypatch.setattr(cloud_backlog_pool, "_QUICK_EXIT_S", 0)
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "max_concurrency": 8}}
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        owner.sync(cfg)
        assert len(owner.children) == 2
        owner.children[0].stopped = True
        _decide_again(owner)
        owner.sync(cfg)
        assert len(owner.children) == 2 and len(pool_children) == 3
    finally:
        owner.close()


def test_both_pools_share_one_start_budget_per_decision(tmp_path, monkeypatch, pool_children):
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: limit)
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        started = []
        for _ in range(4):
            before = len(pool_children)
            owner.sync(_reopened_cfg(8))
            started.append(len(pool_children) - before)
            _decide_again(owner)
        assert started == [2, 2, 2, 2]   # never two per pool in one decision
        assert len(owner.children) == 2 and len(owner.backlog.children) == 6
    finally:
        owner.close()


@pytest.mark.parametrize("limit,context,stored", [(1, 1, 0), (2, 1, 1), (3, 2, 1), (4, 2, 2)])
def test_an_open_window_keeps_one_place_when_the_limit_is_small(tmp_path, monkeypatch, pool_children,
                                                               limit, context, stored):
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: limit)
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        for _ in range(4):
            owner.sync(_reopened_cfg(limit))
            _decide_again(owner)
        assert (len(owner.children), len(owner.backlog.children)) == (context, stored)
    finally:
        owner.close()


def test_a_failing_window_check_leaves_the_context_children_starting(tmp_path, monkeypatch, pool_children):
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: limit)

    def broken(*args):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(cloud_backlog_pool, "backlog_admits", broken)
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        with pytest.raises(RuntimeError):
            owner.sync(_reopened_cfg(4))     # the stored-message pool reports its own error
        assert len(owner.children) == 2 and not owner.failed and owner.backlog.failed
    finally:
        owner.close()


def test_pool_starts_at_most_two_children_per_decision(tmp_path, monkeypatch, pool_children):
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: limit)
    pool = cloud_backlog_pool.CloudBacklogPool(tmp_path)
    try:
        counts = []
        with legacy_cloud_routes():
            for _ in range(4):
                pool.sync(_reopened_cfg(6))
                counts.append(len(pool.children))
                _decide_again(pool)
        assert cloud_backlog_pool.SPAWN_PER_DECISION == 2
        assert counts == [2, 4, 6, 6]   # max_concurrency still bounds the pool
    finally:
        pool.close()


@pytest.mark.parametrize("memory", [1, 2, 3, 5, 8])
def test_both_pools_of_one_owner_share_one_memory_target(tmp_path, monkeypatch, pool_children, memory):
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: min(memory, limit))
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        for _ in range(6):
            owner.sync(_reopened_cfg(8))
            assert len(owner.children) + len(owner.backlog.children) <= memory
            _decide_again(owner)
        # The owner decides first, so its context children keep their share.
        assert len(owner.children) == min(memory, 2)
        assert len(owner.backlog.children) == memory - min(memory, 2)
        # A context child that exits keeps its share while it restarts:
        # the stored-message workers never take it.
        owner.children[0].stopped = True
        for _ in range(3):
            _decide_again(owner)
            owner.sync(_reopened_cfg(8))
            assert len(owner.children) + len(owner.backlog.children) <= memory
            assert len(owner.backlog.children) == memory - min(memory, 2)
    finally:
        owner.close()


@pytest.mark.parametrize("memory,limit", [(2, 2), (3, 4)])
def test_stored_message_workers_take_each_place_a_stopping_context_child_frees(
        tmp_path, monkeypatch, pool_children, memory, limit):
    # A share the context pool frees is exact, not a noisy sample to hold one worker short of.
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda cap: min(memory, cap))
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        for _ in range(3):
            owner.sync(_reopened_cfg(limit))
            _decide_again(owner)
        context = len(owner.children)
        assert len(owner.backlog.children) == memory - context
        off = {**_reopened_cfg(limit), "extract": {"patient_context": {"enabled": False}}}
        for stopped, child in enumerate(list(owner.children), start=1):
            child.stopped = True     # each context child exits after its current unit
            owner.sync(off)
            _decide_again(owner)
            assert _live_backlog(owner) == memory - context + stopped
    finally:
        owner.close()


def _live_backlog(owner):
    return cloud_backlog_pool._live_children(owner.backlog)


def test_context_children_leave_the_places_of_lingering_stored_message_workers(
        tmp_path, monkeypatch, pool_children):
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda cap: min(2, cap))
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        for _ in range(3):
            owner.sync(_reopened_cfg(2))
            _decide_again(owner)
        assert (len(owner.children), len(owner.backlog.children)) == (1, 1)
        # The window closes (here a spend hold): its worker settles before it retires.
        monkeypatch.setattr(cloud_backlog_pool, "backlog_admits", lambda *a: False)
        for _ in range(3):
            owner.sync(_reopened_cfg(2))
            _decide_again(owner)
            assert len(owner.children) + _live_backlog(owner) <= 2
        assert len(owner.children) == 1
        owner.backlog.children[0].stopped = True
        owner.sync(_reopened_cfg(2))
        assert len(owner.children) == 2
    finally:
        owner.close()


def test_stored_message_workers_use_the_whole_target_while_context_is_off(tmp_path, monkeypatch, pool_children):
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: min(4, limit))
    cfg = {**_reopened_cfg(8), "extract": {"patient_context": {"enabled": False}}}
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        for _ in range(3):
            owner.sync(cfg)
            _decide_again(owner)
        assert not owner.children and len(owner.backlog.children) == 4
    finally:
        owner.close()


def test_pool_resolves_the_log_helper_only_when_it_starts_children(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "max_concurrency": 1}}
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda _: 0)

    def unavailable(*args, **kwargs):
        raise run_log_install.LogInstallError("run_log_helper_missing")
    monkeypatch.setattr(cloud_backlog_pool, "helper_path", unavailable)
    monkeypatch.setattr(cloud_backlog_pool.subprocess, "Popen", lambda *a, **kw: pytest.fail("child started"))
    pool = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        pool.sync(cfg)   # nothing to start: an unusable helper is not consulted
        assert not pool.children
    finally:
        pool.close()


def test_pool_backs_off_restarting_a_child_that_exits_at_once(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "max_concurrency": 1}}
    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda _: None)
    monkeypatch.setattr(backlog, "time", clock)
    monkeypatch.setattr(cloud_backlog_pool, "time", clock)
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda _: 1)
    started = []

    class Child:
        def __init__(self, command, **kwargs):
            started.append(now[0])

        def poll(self):
            return 0   # exits right after starting (e.g. its own memory check)

        def terminate(self):
            pass

        def wait(self, **kwargs):
            return 0
    monkeypatch.setattr(cloud_backlog_pool.subprocess, "Popen", Child)
    pool = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        pool.sync(cfg)
        for _ in range(3):
            now[0] += 11
            pool.sync(cfg)
        assert started == [1000.0, 1033.0]   # the first quick exit waits 20 s
        for _ in range(4):
            now[0] += 11
            pool.sync(cfg)
        assert started == [1000.0, 1033.0]   # the second waits 40 s
        now[0] += 11
        pool.sync(cfg)
        assert started == [1000.0, 1033.0, 1088.0]
    finally:
        pool.close()


def test_pool_does_not_back_off_after_children_retire_by_policy(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    on = {"cloud_llm": {"mode": "on", "project_ids": [1], "max_concurrency": 2}}
    off = {"cloud_llm": {**on["cloud_llm"], "mode": "off"}}
    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda _: None)
    monkeypatch.setattr(backlog, "time", clock)
    monkeypatch.setattr(cloud_backlog_pool, "time", clock)
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda _: 2)
    monkeypatch.setattr(cloud_backlog_pool, "helper_path", lambda *a, **kw: "/synthetic/helper")
    started, alive = [], []

    class Child:
        def __init__(self, command, **kwargs):
            started.append(now[0])
            alive.append(self)

        def poll(self):
            return None if self in alive else 0

        def terminate(self):
            pass

        def wait(self, **kwargs):
            return 0
    monkeypatch.setattr(cloud_backlog_pool.subprocess, "Popen", Child)
    pool = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        pool.sync(on)
        assert len(started) == 2
        alive.clear()   # both retire at once when the mode is turned off
        now[0] += 11
        pool.sync(off)
        now[0] += 11
        pool.sync(on)   # reopened: no restart delay for a policy retirement
        assert started[2:] == [now[0], now[0]]
        alive.clear()   # both exit together at once: one failure, not two
        now[0] += 11
        pool.sync(on)
        assert pool.quick_exits == 1 and pool.retry_at == now[0] + 20
    finally:
        pool.close()


def test_a_long_lived_exit_clears_an_earlier_restart_wait(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "max_concurrency": 2}}
    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda _: None)
    monkeypatch.setattr(backlog, "time", clock)
    monkeypatch.setattr(cloud_backlog_pool, "time", clock)
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda _: 2)
    monkeypatch.setattr(cloud_backlog_pool, "helper_path", lambda *a, **kw: "/synthetic/helper")
    started, alive = [], []

    class Child:
        def __init__(self, command, **kwargs):
            started.append(now[0])
            alive.append(self)

        def poll(self):
            return None if self in alive else 0

        def terminate(self):
            pass

        def wait(self, **kwargs):
            return 0
    monkeypatch.setattr(cloud_backlog_pool.subprocess, "Popen", Child)
    pool = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        pool.sync(cfg)
        long_lived, quick = alive
        now[0] += 11
        alive.remove(quick)       # exits right after starting: a restart wait is set
        pool.sync(cfg)
        assert pool.retry_at > now[0]
        now[0] += 89
        alive.remove(long_lived)  # a child that ran for minutes exits normally
        before = len(started)
        pool.sync(cfg)
        assert pool.quick_exits == 0 and pool.retry_at == 0.0
        assert len(started) == before + 2   # both slots refilled without waiting
    finally:
        pool.close()


@pytest.mark.parametrize("platform,total_kb,available_kb", [
    ("linux", 4194304, 838861), ("linux", 4194304, 1310720), ("linux", 6291456, 1153434),
    ("linux", 16777216, 2097152), ("linux", 4194304, 1048576), ("darwin", 4194304, 838861),
    ("darwin", 16777216, 2097152), ("darwin", 16777216, 1677722),
])
def test_parent_never_starts_a_child_its_own_memory_check_refuses(monkeypatch, platform, total_kb, available_kb):
    monkeypatch.setattr(backlog.sys, "platform", platform)
    monkeypatch.setattr(Path, "read_text", lambda self: f"MemTotal: {total_kb} kB\nMemAvailable: {available_kb} kB\n")

    def probe(argv, **kwargs):
        if argv[0] == "/usr/sbin/sysctl":
            return SimpleNamespace(stdout=str(total_kb * 1024))
        return SimpleNamespace(stdout=f"System-wide memory free percentage: {available_kb * 100 // total_kb}%")
    monkeypatch.setattr(cloud_backlog_pool.subprocess, "run", probe)
    if cloud_backlog_pool.memory_workers(1):
        assert extract_llm_resident._context_memory_available()
    # Small Linux hosts keep at least 1 GiB for foreground work in both checks.
    if platform == "linux" and available_kb * 1024 < (1 << 30) + cloud_backlog_pool._WORKER_BYTES:
        assert cloud_backlog_pool.memory_workers(4) == 0


def test_note_provider_reports_only_a_change(capsys):
    seen = {'provider': None}
    for name in ('anthropic', 'anthropic', 'openai', 'openai'):
        backlog._note_provider(seen, {'provider': name, 'private': 'synthetic-private-detail'})
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(r['event'], r['previous'], r['provider']) for r in records] == [
        ('cloud_provider_changed', 'anthropic', 'openai')]
    assert 'synthetic-private-detail' not in json.dumps(records)


def test_pool_sync_reports_recovery_only_after_the_nested_pool_recovers(tmp_path, monkeypatch):
    # a nested pool that raised is throttled on the next call: the outer
    # pass alone must not read as recovery, or the owner logs the same
    # failure again every other cycle
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    outcomes = iter([RuntimeError("synthetic"), None])

    def decide(cfg, ledger, now, reserve, starts):
        item = next(outcomes)
        if item:
            raise item
    monkeypatch.setattr(owner.backlog, "_decide", decide)
    monkeypatch.setattr(owner, "_decide", lambda cfg, ledger, now, reserve, starts: None)
    with pytest.raises(RuntimeError):
        owner.sync({})
    owner.last_sync -= 11
    assert owner.sync({}) is False          # nested throttled and still failed
    owner.backlog.last_sync -= 11
    owner.last_sync -= 11
    assert owner.sync({}) is True
    assert owner.sync({}) is False          # throttled: nothing decided


_CONTEXT_ONLY_WINDOW = {"cloud_llm": {
    "mode": "on", "project_ids": [1], "provider": "anthropic", "max_concurrency": 4,
    "routes": ["patient_context"], "window_start": "2026-11-01T00:00:00+09:00",
    "window_budget_usd": 60, "reextract_backlog_until": "2999-01-01T00:00:00+09:00"}}


def test_an_open_window_without_the_reextract_route_plans_no_backlog():
    import cloud_policy
    with_route = {"cloud_llm": {**_CONTEXT_ONLY_WINDOW["cloud_llm"], "routes": ["patient_context", "reextract"]}}
    assert cloud_policy.reextract_backlog_window(_CONTEXT_ONLY_WINDOW)
    assert not cloud_policy.reextract_planned(_CONTEXT_ONLY_WINDOW)
    assert cloud_policy.reextract_planned(with_route)


def test_indexed_worker_retires_when_the_window_is_open_but_the_route_is_not(carry_worker, monkeypatch, capsys):
    import extract_llm
    import mcs_util
    state, _ = carry_worker
    monkeypatch.setattr(mcs_util, "load_config", lambda: _CONTEXT_ONLY_WINDOW)
    monkeypatch.setenv(extract_llm.cloud_policy.BACKLOG_WORKER_ENV, "1")
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: 4)
    monkeypatch.setattr(extract_llm, "run_pending",
                        lambda *a, **kw: pytest.fail("closed route admitted extract"))
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    backlog.worker(991, index=0)
    assert state.events == [] and state.closed
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert records[-1] == {**records[-1], "event": "cloud_worker_retired", "reason": "cloud_route_closed"}


def test_indexed_worker_gives_its_place_back_while_its_pool_would_not_start_it(carry_worker, monkeypatch, capsys):
    # A spend hold inside an open window: the worker settles nothing more and leaves the
    # shared target to the context children; its pool starts it again once it admits.
    import extract_llm
    import mcs_util
    state, _ = carry_worker
    window = {"cloud_llm": {**_CONTEXT_ONLY_WINDOW["cloud_llm"], "routes": ["patient_context", "reextract"]}}
    monkeypatch.setattr(mcs_util, "load_config", lambda: window)
    monkeypatch.setenv(extract_llm.cloud_policy.BACKLOG_WORKER_ENV, "1")
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: 4)
    gate = []
    monkeypatch.setattr(cloud_backlog_pool, "backlog_admits", lambda *a: gate.append(a[1] is window) or False)
    monkeypatch.setattr(extract_llm, "run_pending",
                        lambda *a, **kw: pytest.fail("a closed pool gate admitted extract"))
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    backlog.worker(991, index=0)
    assert gate == [True] and state.closed
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert records[-1] == {**records[-1], "event": "cloud_worker_retired", "reason": "cloud_blocked"}


def test_no_backlog_worker_spawns_while_the_window_is_open_but_the_route_is_not(tmp_path, monkeypatch):
    import extract_llm
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(extract_llm.cloud_policy, "api_key", lambda *a: "synthetic-key")
    monkeypatch.setattr(cloud_backlog_pool, "memory_workers", lambda limit: min(2, limit))
    spawned = []

    class Child:
        def __init__(self, command, **kw):
            spawned.append("--context-only" in command)

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(cloud_backlog_pool.subprocess, "Popen", Child)
    owner = cloud_backlog_pool.CloudBacklogPool(tmp_path, context_only=True)
    try:
        owner.sync(_CONTEXT_ONLY_WINDOW)
        assert spawned == [True, True]            # patient-context children only
    finally:
        owner.close()


@pytest.mark.parametrize('done,expected', [
    ([0] * 8, [2, 4, 8, 16, 30, 30, 30, 30]),
    ([0, 0, 0, 1, 0, 0], [2, 4, 8, 2, 4]),
])
def test_empty_passes_back_off_to_a_bounded_idle_wait(carry_worker, monkeypatch, done, expected):
    """Passes that save nothing double the wait before the next one up to the cap;
    saved work resets it, so new work is picked up within the cap."""
    import extract_llm
    import semantic_drain
    import writer_lock
    state, _ = carry_worker
    waits, polls = [], []
    results = list(done)

    def run(*args, **kwargs):
        if len(results) == 1:
            state.alive = False
        return {'done': results.pop(0)}

    real_poll = writer_lock.poll_run_lock

    def poll(*args, **kwargs):
        polls.append(kwargs.get('fence_every_s', 1.0))
        return real_poll(*args, **kwargs)

    monkeypatch.setattr(extract_llm, 'run_pending', run)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', extract_llm.run_pending)
    monkeypatch.setattr(semantic_drain, 'run_due', run)
    monkeypatch.setattr(writer_lock, 'poll_run_lock', poll)
    monkeypatch.setattr(backlog.time, 'sleep', waits.append)
    with legacy_cloud_routes():
        backlog.worker(991)
    assert waits == expected
    assert max(waits) <= backlog._IDLE_MAX_S
    # the semantic turn's lock wait keeps the shared fence cadence (no source walk per poll)
    assert polls and all(cadence >= 1.0 for cadence in polls)

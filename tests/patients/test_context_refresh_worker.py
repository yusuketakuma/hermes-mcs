"""Synthetic lane-3 patient-context tests: no real LLM, host probes or production DB."""
import extract_llm_call_context
import extract_llm_context
import extract_llm_engine
import extract_llm_prepare
import extract_llm_provider
import extract_llm_qc
import extract_llm_resident
import extract_llm_runner
import extract_llm_selection
import extract_llm_source_contract
import extract_llm_store
import writer_lock
import os
import sys
from types import SimpleNamespace

import pytest
import time

import extract_llm as worker
import cloud_backlog
import cloud_inference
import patient_context_refresh
from extract_testkit import _hash, _ledger, _message, _v2_artifact
from semantic_testkit import _canonical_cfg, _drain, _PassJev, _seeded_two

LANES = worker.local_llm.LANES


@pytest.fixture
def capacity(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path)
    cfg = {"extract": {"patient_context": {"enabled": True}}}
    monkeypatch.setattr(worker, "_SLOT_OVERRIDE", LANES[3])
    monkeypatch.setattr(extract_llm_call_context, '_SLOT_OVERRIDE', worker._SLOT_OVERRIDE)
    monkeypatch.setattr(worker, "load_config", lambda: cfg)
    monkeypatch.setattr(extract_llm_context, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', worker.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: cfg)
    monkeypatch.setattr(writer_lock, "updater_state", lambda: (False, 123))
    monkeypatch.setattr(extract_llm_source_contract, "_WRITER_STATE", (False, 123))
    monkeypatch.setattr(worker, "circuit_open_s", lambda led: 0)
    monkeypatch.setattr(extract_llm_resident, 'circuit_open_s', worker.circuit_open_s)
    monkeypatch.setattr(extract_llm_runner, 'circuit_open_s', worker.circuit_open_s)
    monkeypatch.setattr(worker, "disk_free_mb", lambda led: 100000)
    monkeypatch.setattr(extract_llm_resident, 'disk_free_mb', worker.disk_free_mb)
    monkeypatch.setattr(extract_llm_runner, 'disk_free_mb', worker.disk_free_mb)
    monkeypatch.setattr(worker, "_context_memory_available", lambda: True)
    monkeypatch.setattr(extract_llm_resident, '_context_memory_available', worker._context_memory_available)
    calls = []

    def run_due(led, config, *, deadline, admit, complete, local_admit=None, role=None):
        assert led is ledger and config == cfg
        assert deadline > worker.time.monotonic()
        # Children and lane 3 run on slot 2; lane 1 at night keeps its own slot 0.
        assert worker.local_llm.request_slot() == extract_llm_call_context._SLOT_OVERRIDE
        assert admit()
        calls.append((admit, complete, role, deadline, local_admit))
        return {"status": "done", "done": 1}

    monkeypatch.setitem(sys.modules, "patient_context_refresh", SimpleNamespace(run_due=run_due, options=patient_context_refresh.options,
                        CHILD_WAIT_REASON=patient_context_refresh.CHILD_WAIT_REASON))
    monkeypatch.setattr(cloud_backlog, "owner_alive", lambda: True)
    yield ledger, cfg, calls
    ledger.close()


def lane(capacity):
    """The resident lane's own call, whatever the cloud mode."""
    return worker._background_context_refresh(capacity[0], (False, 123))


def run(capacity, stop=None, state=(False, 123)):
    cloud_worker = capacity[1].get("cloud_llm", {}).get("mode") == "on"
    return worker._background_context_refresh(capacity[0], state, stop, cloud_worker=cloud_worker)


def test_cloud_mode_lane3_runs_the_local_role(capacity, tmp_path, monkeypatch):
    capacity[1]["cloud_llm"] = {"mode": "on", "project_ids": [1]}
    monkeypatch.setattr(extract_llm_resident, "HOME", str(tmp_path))
    child = cloud_backlog.hold_role(tmp_path, cloud_backlog.ROLE_CLOUD)
    try:
        assert worker._background_context_refresh(capacity[0], (False, 123))["done"] == 1
        admit, _, role, _, local_admit = capacity[2][-1]
        assert role == "local" and local_admit is None
        # The lane sends nothing: it passes the local admission, which includes the memory
        # reserve, and no separate cloud one.
        monkeypatch.setattr(extract_llm_resident, "_context_memory_available", lambda: False)
        assert admit() is False
        monkeypatch.setattr(extract_llm_resident, "_context_memory_available", lambda: True)
    finally:
        os.close(child)
    # The child path is unchanged: it passes no role while no local lane holds its own.
    assert run(capacity)["done"] == 1
    assert capacity[2][-1][2] is None


def test_context_dry_run_keeps_existing_local_lane(capacity):
    capacity[1]["cloud_llm"] = {"mode": "dry_run", "project_ids": [1]}
    assert run(capacity)["done"] == 1
    assert len(capacity[2]) == 1


def test_context_child_stops_admitting_when_owner_disappears(capacity, monkeypatch):
    capacity[1]["cloud_llm"] = {"mode": "on", "project_ids": [1]}
    monkeypatch.setattr(cloud_backlog, "owner_alive", lambda: False)
    assert run(capacity) == {"status": "deferred", "done": 0}
    assert not capacity[2]


@pytest.mark.parametrize("slot", [LANES[1], LANES[2], None])
def test_other_lanes_never_enter_engine(capacity, monkeypatch, slot):
    import llm_slot_schedule
    monkeypatch.setattr(llm_slot_schedule, "night", lambda: False)
    monkeypatch.setattr(worker, "_SLOT_OVERRIDE", slot)
    monkeypatch.setattr(extract_llm_call_context, '_SLOT_OVERRIDE', worker._SLOT_OVERRIDE)
    assert run(capacity)["status"] == "off"
    assert not capacity[2]


@pytest.mark.parametrize("cloud", ["off", "on"])
def test_lane1_runs_context_first_only_at_night_on_its_own_slot(capacity, monkeypatch, tmp_path, cloud):
    import llm_slot_schedule
    if cloud == "on":
        capacity[1]["cloud_llm"] = {"mode": "on", "project_ids": [1]}
        monkeypatch.setattr(extract_llm_resident, "HOME", str(tmp_path))
    monkeypatch.setattr(worker, "_SLOT_OVERRIDE", LANES[1])
    monkeypatch.setattr(extract_llm_call_context, '_SLOT_OVERRIDE', worker._SLOT_OVERRIDE)
    # 400 s before 08:00: inside the lane's 900 s call deadline, above the 310 s floor.
    left = [400.0]
    monkeypatch.setattr(llm_slot_schedule, "night", lambda: left[0] > 0)
    monkeypatch.setattr(llm_slot_schedule, "seconds_until_day", lambda: left[0])
    started = worker.time.monotonic()
    first = lane(capacity)
    assert first["done"] == 1, first
    _, _, role, deadline, _ = capacity[2][-1]
    assert role == ("local" if cloud == "on" else None)
    assert deadline <= started + 400 + 1   # clipped to 08:00
    # A call that cannot finish before 08:00 starts nothing.
    left[0] = patient_context_refresh.CALL_SECONDS + patient_context_refresh.COMMIT_MARGIN + 4
    assert lane(capacity) == {"status": "deferred", "done": 0}
    left[0] = 0.0   # day
    assert lane(capacity) == {"status": "off", "done": 0}
    assert len(capacity[2]) == 1


def test_lane1_night_deadline_never_passes_08_00_after_a_slow_clock_read(capacity, monkeypatch):
    """The monotonic reference precedes the wall-clock read: 30 s lost between them shortens
    the deadline instead of moving it past 08:00."""
    import llm_slot_schedule
    from types import SimpleNamespace
    monkeypatch.setattr(worker, "_SLOT_OVERRIDE", LANES[1])
    monkeypatch.setattr(extract_llm_call_context, '_SLOT_OVERRIDE', worker._SLOT_OVERRIDE)
    clock = [time.monotonic()]
    started = clock[0]

    def seconds_until_day():
        clock[0] += 30   # the read is slow
        return 400.0

    monkeypatch.setattr(extract_llm_resident, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    monkeypatch.setattr(llm_slot_schedule, "night", lambda: True)
    monkeypatch.setattr(llm_slot_schedule, "seconds_until_day", seconds_until_day)
    result = lane(capacity)
    assert result["done"] == 1, result
    assert capacity[2][-1][3] <= started + 400.0


def test_disabled_has_no_probes(capacity, monkeypatch):
    capacity[1]["extract"]["patient_context"]["enabled"] = False
    for probe in ("_context_memory_available", "disk_free_mb", "circuit_open_s"):
        monkeypatch.setattr(worker, probe, lambda *a: pytest.fail("probe while off"))
    assert run(capacity)["status"] == "off"
    assert not capacity[2]


@pytest.mark.parametrize("gate", ["expired", "memory", "disk", "unknown_disk", "circuit", "update", "mid_update"])
def test_capacity_gates(capacity, monkeypatch, gate):
    stop, state = None, (False, 123)
    if gate == "expired":
        stop = worker.time.monotonic() - 1
    elif gate == "memory":
        monkeypatch.setattr(worker, "_context_memory_available", lambda: False)
        monkeypatch.setattr(extract_llm_resident, '_context_memory_available', worker._context_memory_available)
    elif gate in ("disk", "unknown_disk"):
        monkeypatch.setattr(worker, "disk_free_mb", lambda led: 0 if gate == "disk" else None)
        monkeypatch.setattr(extract_llm_resident, 'disk_free_mb', worker.disk_free_mb)
        monkeypatch.setattr(extract_llm_runner, 'disk_free_mb', worker.disk_free_mb)
    elif gate == "circuit":
        monkeypatch.setattr(worker, "circuit_open_s", lambda led: 60)
        monkeypatch.setattr(extract_llm_resident, 'circuit_open_s', worker.circuit_open_s)
        monkeypatch.setattr(extract_llm_runner, 'circuit_open_s', worker.circuit_open_s)
    elif gate == "update":
        monkeypatch.setattr(writer_lock, "updater_state", lambda: (True, 124))
    elif gate == "mid_update":
        state = (True, 123)
        monkeypatch.setattr(writer_lock, "updater_state", lambda: state)
    result = run(capacity, stop, state)
    if gate in ("update", "mid_update"):
        assert result == {"status": "source_changed", "done": 0, "run_lock_lost": "updated"}
    else:
        assert result["status"] == "deferred"
    assert not capacity[2]


def test_engine_gets_extraction_complete_rule(capacity):
    ledger, _, calls = capacity
    ledger.save_messages([_message(mid=1, project_id=1), _message(mid=2, project_id=2)])
    _v2_artifact(ledger, 1, _hash(ledger, 1), project_id=1)
    assert run(capacity)["done"] == 1
    admit, complete = calls[0][:2]
    assert admit() and callable(complete)
    assert complete(1) is True    # every post extracted under EXTRACT_VERSION
    assert complete(2) is False   # one eligible post still pending


@pytest.mark.parametrize("scope_changed", [False, True])
@pytest.mark.parametrize("semantic_present", [False, True])
def test_context_result_survives_budget_window_edit_only(
        capacity, monkeypatch, scope_changed, semantic_present):
    _, cfg, _ = capacity
    cfg["cloud_llm"] = {"mode": "on", "project_ids": [1]}
    if semantic_present:
        cfg["semantic"] = {"mode": "assist", "until": None}
    current = [cfg]
    monkeypatch.setattr(worker, "load_config", lambda: current[0])
    monkeypatch.setattr(extract_llm_context, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', worker.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: current[0])

    def run_due(ledger, config, *, admit, **kwargs):
        assert admit()
        current[0] = {**cfg, "cloud_llm": {**cfg["cloud_llm"],
            "window_budget_usd": 10, "window_start": "2026-10-28T00:00:00+09:00",
            "until": "2026-10-30T23:59:59+09:00"},
            "semantic": {**cfg.get("semantic", {}), "until": "2026-10-30T23:59:59+09:00"}}
        if scope_changed:
            current[0]["cloud_llm"]["project_ids"] = [2]
        return {"status": "done" if admit() else "source_changed", "done": int(admit())}

    monkeypatch.setitem(sys.modules, "patient_context_refresh",
        SimpleNamespace(run_due=run_due, options=patient_context_refresh.options,
                        CHILD_WAIT_REASON=patient_context_refresh.CHILD_WAIT_REASON))
    assert run(capacity)["done"] == int(not scope_changed)


@pytest.mark.parametrize("stale_field,stale_value", [
    ("hash", "outdated-source-hash"), ("invalidated", 1),
])
def test_canonical_pass_completes_patient_without_legacy_admission(
        tmp_path, stale_field, stale_value):
    ledger = _seeded_two(tmp_path)
    cfg = _canonical_cfg()
    try:
        assert worker.legacy_admissions(ledger, cfg) == set()
        assert worker.patient_extraction_complete(ledger, 1) is False

        # The normal canonical pipeline publishes the current v4 read model;
        # an empty legacy admission set does not mean extraction is complete.
        result = _drain(ledger, jev=_PassJev())
        assert result["done"] == 1 and result["failed"] == 0
        assert worker.legacy_admissions(ledger, cfg) == set()
        assert ledger.db.execute(
            "SELECT 1 FROM artifacts WHERE kind='extract_llm'").fetchone() is None
        assert worker.patient_extraction_complete(ledger, 1) is True

        # A stale projection of even one reply must hold the whole patient
        # again; canonical admission cannot bypass the source/publication gate.
        with ledger.db:
            changed = ledger.db.execute(
                "UPDATE artifacts SET meta=json_set(meta,?,?) "
                "WHERE kind='semantic_facts_v4' AND message_id=2",
                (f"$.{stale_field}", stale_value))
        assert changed.rowcount == 1
        assert worker.patient_extraction_complete(ledger, 1) is False
    finally:
        ledger.close()


def test_failure_isolated_and_no_sensitive_error(capacity, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("private text")
    monkeypatch.setitem(sys.modules, "patient_context_refresh", SimpleNamespace(run_due=fail, options=patient_context_refresh.options,
                        CHILD_WAIT_REASON=patient_context_refresh.CHILD_WAIT_REASON))
    assert run(capacity) == {"status": "error", "done": 0, "error": "RuntimeError"}


@pytest.mark.parametrize("percent,expected", [(9, False), (10, True), (50, True), (101, False)])
def test_macos_memory(monkeypatch, percent, expected):
    monkeypatch.setattr(worker.sys, "platform", "darwin")
    def probe(argv, **kwargs):
        assert kwargs["timeout"] == 2
        if argv == ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"]:
            return SimpleNamespace(stdout="1\n")
        if argv == ["/usr/sbin/sysctl", "-n", "hw.memsize"]:
            return SimpleNamespace(stdout="17179869184\n")
        assert argv == ["/usr/bin/memory_pressure", "-Q"]
        return SimpleNamespace(stdout=f"System-wide memory free percentage: {percent}%")
    monkeypatch.setattr(worker.subprocess, "run", probe)
    assert worker._context_memory_available() is expected


@pytest.mark.parametrize("text,expected", [
    ("MemAvailable: 2097152 kB\nMemTotal: 8388608 kB\n", True),
    ("MemAvailable: 1024 kB\nMemTotal: 8388608 kB\n", False),
    ("MemTotal: 8388608 kB\n", False),
])
def test_linux_memory(monkeypatch, text, expected):
    monkeypatch.setattr(worker.sys, "platform", "linux")
    monkeypatch.setattr(worker.Path, "read_text", lambda self: text)
    assert worker._context_memory_available() is expected


@pytest.fixture
def resident_generation(tmp_path, monkeypatch):
    root = tmp_path / "resident"
    data = root / "data"
    data.mkdir(parents=True)
    state = (False, 123)
    monkeypatch.setattr(writer_lock, "HOME", str(root))
    monkeypatch.setattr(writer_lock, "RUN_LOCK", str(data / "run.lock"))
    monkeypatch.setattr(writer_lock, "code_stamp", lambda: state[1])
    monkeypatch.setattr(worker, "HOME", str(root))
    monkeypatch.setattr(extract_llm_engine, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_prepare, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_provider, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_resident, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_selection, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_source_contract, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_store, 'HOME', worker.HOME)
    monkeypatch.setattr(worker, "DB", str(data / "ledger.db"))
    monkeypatch.setattr(extract_llm_resident, 'DB', worker.DB)
    monkeypatch.setattr(worker, "_WRITER_STATE", state)
    monkeypatch.setattr(extract_llm_runner, '_WRITER_STATE', worker._WRITER_STATE)
    monkeypatch.setattr(extract_llm_source_contract, '_WRITER_STATE', worker._WRITER_STATE)
    opened = []

    def construct(path):
        assert path == str(data / "ledger.db")
        assert writer_lock.acquire_run_lock() is None
        opened.append(path)
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(worker, "Ledger", construct)
    monkeypatch.setattr(extract_llm_resident, 'Ledger', worker.Ledger)
    assert worker._writer_current(full=True)
    return opened


@pytest.mark.parametrize("idle", [True, False])
@pytest.mark.parametrize("lane,context_refresh_first", [("3", True), ("2", False), ("1", True)])
def test_resident_integration(monkeypatch, resident_generation, idle, lane, context_refresh_first):
    import llm_slot_schedule
    # Lane 1 serves patient context at night only; the daytime lane 1 is unchanged.
    monkeypatch.setattr(llm_slot_schedule, "night", lambda: True)
    now, events = [0.0], []
    monkeypatch.setenv("MCS_LLM_SLOT", "1")
    monkeypatch.setenv(worker.local_llm.TURN_LOCK_ENV, "/synthetic/turn.lock")
    previous_slot = worker._SLOT_OVERRIDE
    monkeypatch.setattr(worker.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(worker, "load_config", lambda: {})
    monkeypatch.setattr(extract_llm_context, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', worker.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: {})
    monkeypatch.setattr(worker.sys, "argv", ["extract_llm", "--all", "--lane", lane, "--stop-after", "1"])

    def pending(*args, **kwargs):
        events.append("run_pending")
        assert kwargs["carry"] == []
        return {"done": 0 if idle else 1, "failed": 0, "left": 0 if idle else 1,
                "selected": 0 if idle else 1, "carried": 0, "carry": []}
    monkeypatch.setattr(worker, "run_pending", pending)
    monkeypatch.setattr(extract_llm_resident, 'run_pending', worker.run_pending)

    def context_refresh(led, state, stop):
        events.append("context_refresh")
        assert state == (False, 123) and stop is not None
        # The lane announces its local role while it serves patient context.
        assert cloud_backlog.role_alive(worker.HOME, cloud_backlog.ROLE_LOCAL) is True
        assert os.environ["MCS_LLM_SLOT"] == str(worker.local_llm.lane_slot(int(lane)))
        assert os.environ[worker.local_llm.TURN_LOCK_ENV].endswith("data/llm_turn.lock")
        return {"status": "deferred", "done": 0}
    monkeypatch.setattr(worker, "_background_context_refresh", context_refresh)
    monkeypatch.setattr(extract_llm_resident, '_background_context_refresh', worker._background_context_refresh)
    assert worker.main() == 0
    assert len(resident_generation) == 1
    assert events[0] == ("context_refresh" if context_refresh_first else "run_pending")
    assert ("context_refresh" in events) is context_refresh_first
    assert os.environ["MCS_LLM_SLOT"] == "1"
    assert os.environ[worker.local_llm.TURN_LOCK_ENV] == "/synthetic/turn.lock"
    assert worker._SLOT_OVERRIDE == previous_slot
    assert cloud_backlog.role_alive(worker.HOME, cloud_backlog.ROLE_LOCAL) is False   # released on exit


def test_daytime_lane1_releases_its_local_role_before_it_idles(monkeypatch, resident_generation):
    import llm_slot_schedule
    nights = iter([True, True])
    monkeypatch.setattr(llm_slot_schedule, "night", lambda: next(nights, False))
    now, held = [0.0], []
    monkeypatch.setattr(worker.time, "monotonic", lambda: now[0])

    def sleep(seconds):
        held.append(cloud_backlog.role_alive(worker.HOME, cloud_backlog.ROLE_LOCAL))
        now[0] += seconds
    monkeypatch.setattr(worker.time, "sleep", sleep)
    monkeypatch.setattr(worker, "load_config", lambda: {})
    monkeypatch.setattr(extract_llm_resident, 'load_config', worker.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: {})
    monkeypatch.setattr(worker.sys, "argv", ["extract_llm", "--all", "--lane", "1", "--stop-after", "20"])
    monkeypatch.setattr(extract_llm_resident, 'run_pending', lambda *a, **k: {
        "done": 1, "failed": 0, "left": 1, "selected": 1, "carried": 0, "carry": []})
    monkeypatch.setattr(extract_llm_resident, '_background_context_refresh',
                        lambda *a: {"status": "deferred", "done": 0})
    assert worker.main() == 0
    # The night pass held the role; once day came, the lane idles without it.
    assert held[0] is True and held[-1] is False


def test_resident_exits_when_context_refresh_sees_update(monkeypatch, resident_generation):
    monkeypatch.delenv("MCS_LLM_SLOT", raising=False)
    monkeypatch.delenv(worker.local_llm.TURN_LOCK_ENV, raising=False)
    monkeypatch.setattr(worker, "load_config", lambda: {})
    monkeypatch.setattr(extract_llm_context, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', worker.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: {})
    monkeypatch.setattr(worker.sys, "argv", ["extract_llm", "--all", "--lane", "3", "--stop-after", "1"])
    monkeypatch.setattr(worker, "run_pending", lambda *a, **k: pytest.fail("extraction after update"))
    monkeypatch.setattr(extract_llm_resident, 'run_pending', worker.run_pending)
    monkeypatch.setattr(worker, "_background_context_refresh", lambda *a: {
        "status": "deferred", "done": 0, "run_lock_lost": "updated"})
    monkeypatch.setattr(extract_llm_resident, '_background_context_refresh', worker._background_context_refresh)
    assert worker.main() == 0
    assert len(resident_generation) == 1
    assert "MCS_LLM_SLOT" not in os.environ
    assert worker.local_llm.TURN_LOCK_ENV not in os.environ


def test_config_failure_isolated(capacity, monkeypatch):
    monkeypatch.setattr(worker, "load_config", lambda: (_ for _ in ()).throw(ValueError("private")))
    monkeypatch.setattr(extract_llm_context, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', worker.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: (_ for _ in ()).throw(ValueError("private")))
    assert run(capacity) == {"status": "error", "done": 0, "error": "ValueError"}


def test_memory_probe_failure_defers(monkeypatch):
    monkeypatch.setattr(worker.sys, "platform", "darwin")
    def fail(*args, **kwargs):
        raise worker.subprocess.TimeoutExpired("memory_pressure", 2)
    monkeypatch.setattr(worker.subprocess, "run", fail)
    assert not worker._context_memory_available()


def test_update_during_engine_signals_resident_exit(capacity, monkeypatch):
    def engine(led, cfg, *, deadline, admit, complete):
        monkeypatch.setattr(writer_lock, "updater_state", lambda: (False, 124))
        assert not admit()
        return {"status": "deferred", "done": 0}
    monkeypatch.setitem(sys.modules, "patient_context_refresh", SimpleNamespace(run_due=engine, options=patient_context_refresh.options,
                        CHILD_WAIT_REASON=patient_context_refresh.CHILD_WAIT_REASON))
    assert run(capacity)["run_lock_lost"] == "updated"


def test_configuration_change_cancels_publication(capacity, monkeypatch):
    assert run(capacity)["done"] == 1
    monkeypatch.setattr(worker, "load_config", lambda: {
        "extract": {"patient_context": {"enabled": False}}})
    monkeypatch.setattr(extract_llm_context, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', worker.load_config)
    assert not capacity[2][0][0]()


def test_omitted_options_enable_idle_worker(capacity):
    capacity[1].clear()
    assert run(capacity)["done"] == 1
    assert len(capacity[2]) == 1


@pytest.mark.parametrize("value", [None, [], {"enabled": "true"}, {"unknown": True}])
def test_malformed_options_fail_closed(capacity, value):
    capacity[1]["extract"]["patient_context"] = value
    assert run(capacity)["status"] == "off"
    assert not capacity[2]


def test_lane_stores_the_status_counts_doctor_reads_once_per_interval(capacity, monkeypatch):
    import json
    import patient_context_refresh_state
    ledger, cfg, calls = capacity
    ledger.db.executemany("INSERT INTO patients(project_id,patient_name,is_archived) VALUES (?,?,?)",
                          [(1, "synthetic-private-name", 0), (2, "synthetic-private-name", 1)])
    ledger.db.commit()
    stub = sys.modules["patient_context_refresh"]
    monkeypatch.setitem(sys.modules, "patient_context_refresh", SimpleNamespace(
        **vars(stub), record_status=patient_context_refresh.record_status))

    def stored():
        return [json.loads(row[0]) for row in ledger.db.execute(
            "SELECT content FROM artifacts WHERE kind=? AND project_id=0",
            (patient_context_refresh_state.WORK_COUNTS,))]

    assert lane(capacity) == {"status": "done", "done": 1}
    [first] = stored()
    assert first["patients"] == 1 and first["archived"]["patients"] == 1
    assert "private" not in json.dumps(first)
    # the next unit keeps the stored count: one count per interval, not one per unit
    assert lane(capacity) == {"status": "done", "done": 1}
    assert stored() == [first] and len(calls) == 2


def test_a_failing_status_count_never_changes_the_unit_result(capacity, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("synthetic-private-text")
    stub = sys.modules["patient_context_refresh"]
    monkeypatch.setitem(sys.modules, "patient_context_refresh", SimpleNamespace(**vars(stub), record_status=broken))
    assert lane(capacity) == {"status": "done", "done": 1}

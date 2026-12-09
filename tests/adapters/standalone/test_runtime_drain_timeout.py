"""Shutdown drains abandon owned work only after the single bounded deadline."""
import asyncio
import plistlib
import re
import sys
from types import SimpleNamespace

import pytest

from mcs_standalone import runtime, service


class SyntheticExit(BaseException):
    pass


@pytest.fixture
def host(tmp_path, monkeypatch):
    cfg = {"runtime_mode": "standalone", "notify": {"interactive": "slack"}}
    (tmp_path / "data").mkdir()
    owner = runtime.Runtime(tmp_path, cfg)
    monkeypatch.setattr(runtime.config, "load", lambda _root: cfg)
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *_a, **_k: pytest.fail("no real child"))
    monkeypatch.setattr(owner, "tick", lambda *a, **k: False)
    return owner


@pytest.fixture
def drain_exit(monkeypatch):
    events = []
    exits = []
    monkeypatch.setattr(runtime, "log", lambda event, **fields: events.append(event))
    monkeypatch.setattr(runtime, "DRAIN_TOTAL_CAP_S", 0.2)

    def exit_(code):
        exits.append(code)
        raise SyntheticExit

    monkeypatch.setattr(runtime.os, "_exit", exit_)
    return events, exits


def test_running_native_work_times_out_instead_of_holding_the_singleton(host, drain_exit, monkeypatch):
    events, exits = drain_exit
    ticket = host.native_admission._reserve()
    with host.native_admission._lock:
        host.native_admission._queued -= 1
        host.native_admission._running += 1
        ticket.stage = "running"
    monkeypatch.setattr(runtime, "Runtime", lambda *a, **k: host)

    async def scenario():
        started = asyncio.Event()

        def tick(*_a, **_k):
            started.set()
            return False

        monkeypatch.setattr(host, "tick", tick)
        serving = asyncio.create_task(runtime.serve(host.root, host.cfg))
        await asyncio.wait_for(started.wait(), 1)
        serving.cancel()
        with pytest.raises(SyntheticExit):
            await asyncio.wait_for(serving, 2)

    asyncio.run(scenario())
    assert "connector_drain_timeout" in events
    assert exits == [1]


def test_cancellation_ignoring_connector_times_out_instead_of_holding_the_singleton(host, drain_exit, monkeypatch):
    events, exits = drain_exit
    monkeypatch.setattr(runtime, "Runtime", lambda *a, **k: host)

    async def scenario():
        entered = asyncio.Event()
        ignored = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def connector(root, stopping, *, native_admission, delivery_admission, delivery_identity):
            delivery_admission.connector_ready(delivery_identity)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                ignored.set()
                await release.wait()
            finished.set()

        serving = asyncio.create_task(runtime.serve(host.root, host.cfg, connector))
        await asyncio.wait_for(entered.wait(), 1)
        serving.cancel()
        with pytest.raises(SyntheticExit):
            await asyncio.wait_for(serving, 2)
        assert ignored.is_set()
        release.set()
        await asyncio.wait_for(finished.wait(), 1)

    asyncio.run(scenario())
    assert "connector_stop_timeout" in events
    assert "connector_drain_timeout" in events
    assert exits == [1]


def test_child_process_wait_shares_the_same_deadline(host, drain_exit, monkeypatch):
    events, exits = drain_exit
    host.children["mcs_check"] = {"process": object(), "kind": "core"}
    monkeypatch.setattr(runtime, "Runtime", lambda *a, **k: host)

    async def scenario():
        started = asyncio.Event()

        def tick(*_a, **_k):
            started.set()
            return False

        monkeypatch.setattr(host, "tick", tick)
        serving = asyncio.create_task(runtime.serve(host.root, host.cfg))
        await asyncio.wait_for(started.wait(), 1)
        serving.cancel()
        with pytest.raises(SyntheticExit):
            await asyncio.wait_for(serving, 2)

    asyncio.run(scenario())
    assert "connector_drain_timeout" in events
    assert exits == [1]


def test_restart_wait_reaches_drain_deadline_without_outer_cancellation(host, drain_exit, monkeypatch):
    events, exits = drain_exit
    ticket = host.native_admission._reserve()
    with host.native_admission._lock:
        host.native_admission._queued -= 1
        host.native_admission._running += 1
        ticket.stage = "running"
    monkeypatch.setattr(runtime, "Runtime", lambda *a, **k: host)

    async def scenario():
        real_sleep = asyncio.sleep

        async def fast_sleep(_seconds):
            await real_sleep(0.001)

        def tick(*_a, **_k):
            host.restarting = True
            return False

        monkeypatch.setattr(runtime.asyncio, "sleep", fast_sleep)
        monkeypatch.setattr(host, "tick", tick)
        serving = asyncio.create_task(runtime.serve(host.root, host.cfg))
        with pytest.raises(SyntheticExit):
            await asyncio.wait_for(serving, 2)

    asyncio.run(scenario())
    assert "connector_drain_timeout" in events
    assert exits == [1]


class FakeClock:
    def __init__(self):
        self.now = 10_000.0


@pytest.fixture
def fake_clock(monkeypatch):
    """runtime's clock is a stub that asyncio.sleep advances; the loop's own clock stays real."""
    clock = FakeClock()
    monkeypatch.setattr(runtime, "time", SimpleNamespace(
        monotonic=lambda: clock.now, time=lambda: clock.now))
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        clock.now += seconds
        await real_sleep(0)

    monkeypatch.setattr(runtime.asyncio, "sleep", fake_sleep)
    return clock


@pytest.fixture
def clock_exit(fake_clock, monkeypatch):
    events, exits = [], []
    monkeypatch.setattr(runtime, "log", lambda event, **fields: events.append(event))

    def exit_(code):
        exits.append((code, fake_clock.now))
        raise SyntheticExit

    monkeypatch.setattr(runtime.os, "_exit", exit_)
    return events, exits


def _serve_until_cancelled(host, clock, monkeypatch, *, child, ends_after=None):
    """Start serve with one stuck child, cancel it, and return the drain start time."""
    host.children[child] = {"process": object(), "kind": "core"}
    monkeypatch.setattr(runtime, "Runtime", lambda *a, **k: host)
    started_at = []

    async def scenario():
        started = asyncio.Event()

        def tick(*_a, draining=False, **_k):
            started.set()
            if (draining and ends_after is not None
                    and clock.now - started_at[0] >= ends_after):
                host.children.pop(child, None)
            return False

        monkeypatch.setattr(host, "tick", tick)
        serving = asyncio.create_task(runtime.serve(host.root, host.cfg))
        await asyncio.wait_for(started.wait(), 1)
        serving.cancel()
        started_at.append(clock.now)
        await asyncio.wait_for(serving, 30)

    return scenario, started_at


@pytest.mark.parametrize("job,uninterrupted", [
    ("update", True), ("cmd", True), ("cmd_int", True),
    ("mcs_check", False), ("extract-0", False)])
def test_drain_holds_for_children_it_never_interrupts(host, job, uninterrupted):
    host.children[job] = {"process": object(), "kind": "core"}
    expected = (runtime.UNINTERRUPTED_DRAIN_CAP_S - runtime.CONNECTOR_DRAIN_S
                if uninterrupted else runtime.DRAIN_TOTAL_CAP_S)
    assert host.drain_hold_until(0) == expected
    host.children.clear()
    host.orphan_candidates[job] = 4242
    assert host.drain_hold_until(0) == expected


def test_running_update_is_not_abandoned_at_the_common_deadline(host, fake_clock, clock_exit, monkeypatch):
    events, exits = clock_exit
    scenario, started_at = _serve_until_cancelled(
        host, fake_clock, monkeypatch, child="update", ends_after=2000)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(scenario())
    elapsed = fake_clock.now - started_at[0]
    assert runtime.DRAIN_TOTAL_CAP_S < 2000 <= elapsed < 2000 + 2
    assert exits == []
    assert "connector_drain_timeout" not in events


def test_stuck_update_is_abandoned_only_at_its_own_cap(host, fake_clock, clock_exit, monkeypatch):
    events, exits = clock_exit
    scenario, started_at = _serve_until_cancelled(host, fake_clock, monkeypatch, child="update")
    with pytest.raises(SyntheticExit):
        asyncio.run(scenario())
    [(code, at)] = exits
    elapsed = at - started_at[0]
    assert code == 1 and "connector_drain_timeout" in events
    assert runtime.UNINTERRUPTED_DRAIN_CAP_S - runtime.CONNECTOR_DRAIN_S <= elapsed
    assert elapsed <= runtime.UNINTERRUPTED_DRAIN_CAP_S


def test_stuck_scheduled_job_still_ends_at_the_common_deadline(host, fake_clock, clock_exit, monkeypatch):
    events, exits = clock_exit
    scenario, started_at = _serve_until_cancelled(host, fake_clock, monkeypatch, child="mcs_check")
    with pytest.raises(SyntheticExit):
        asyncio.run(scenario())
    [(code, at)] = exits
    assert code == 1 and "connector_drain_timeout" in events
    assert runtime.DRAIN_TOTAL_CAP_S <= at - started_at[0] < runtime.DRAIN_TOTAL_CAP_S + 1


def test_stuck_transport_close_does_not_abandon_a_running_update(host, fake_clock, clock_exit, monkeypatch):
    events, exits = clock_exit

    async def never_closed():
        await asyncio.Event().wait()

    host._restart_carrier = SimpleNamespace(cancel=lambda: None, wait_closed=never_closed)
    scenario, started_at = _serve_until_cancelled(
        host, fake_clock, monkeypatch, child="update", ends_after=2000)
    with pytest.raises(SyntheticExit):
        asyncio.run(scenario())
    [(code, at)] = exits
    assert code == 1 and "connector_drain_timeout" in events
    assert 2000 <= at - started_at[0] < 2000 + 2


def test_update_that_ends_before_the_drain_begins_closes_without_timeout(
        host, fake_clock, clock_exit, monkeypatch):
    """A restart that waited in the main loop for a long update past the common deadline
    starts the drain only after the update ended: closing the transport and the connector
    share CONNECTOR_DRAIN_S from then, so a clean close is no connector_drain_timeout."""
    events, exits = clock_exit
    host.children["update"] = {"process": object(), "kind": "core"}
    monkeypatch.setattr(runtime, "Runtime", lambda *a, **k: host)
    started_at = []

    def tick(*_a, **_k):
        if not started_at:
            started_at.append(fake_clock.now)
        host.restarting = True
        if fake_clock.now - started_at[0] >= 2000:
            host.children.pop("update", None)
        return False

    monkeypatch.setattr(host, "tick", tick)
    assert asyncio.run(runtime.serve(host.root, host.cfg)) == 0
    assert exits == []
    assert "connector_drain_timeout" not in events
    elapsed = fake_clock.now - started_at[0]
    assert runtime.DRAIN_TOTAL_CAP_S < 2000 <= elapsed < 2000 + runtime.CONNECTOR_DRAIN_S


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_uninterrupted_drain_cap_fits_inside_the_service_stop_timeout(tmp_path, monkeypatch, platform):
    monkeypatch.setattr(service, "helper_path", lambda *a, **k: str(tmp_path / "helper.py"))
    monkeypatch.setattr(service, "python_executable", lambda *a, **k: sys.executable)
    _, body = service.render(tmp_path, platform=platform)
    if platform == "darwin":
        stop_timeout = plistlib.loads(body.encode())["ExitTimeOut"]
    else:
        stop_timeout = int(re.search(r"^TimeoutStopSec=(\d+)$", body, re.M).group(1))
    assert runtime.CRON_TIMEOUT_S < runtime.UNINTERRUPTED_DRAIN_CAP_S < stop_timeout

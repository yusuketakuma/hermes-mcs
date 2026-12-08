"""Shutdown drains abandon owned work only after the single bounded deadline."""
import asyncio

import pytest

from mcs_standalone import runtime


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

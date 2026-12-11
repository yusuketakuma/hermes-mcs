"""#896: workload-proportional wire timeouts, /slots-observed congestion
evidence on timed-out sends, and starvation-bounded probe deferral."""
import json
import time

import pytest

import local_llm


def _send_capturing(post_impl, slots_payloads):
    """Fake wire: POSTs go to post_impl, GETs answer /slots from the list."""
    state = {"posts": [], "gets": 0, "timeouts": []}

    def send(endpoint, method, body, timeout, deadline):
        if method == "POST":
            state["posts"].append(body)
            state["timeouts"].append(timeout)
            return post_impl(endpoint, method, body, timeout, deadline)
        state["gets"] += 1
        payload = slots_payloads[min(state["gets"] - 1, len(slots_payloads) - 1)]
        return 200, {}, json.dumps(payload).encode()

    return send, state


def _slots(*processing):
    return [{"id": i, "is_processing": p} for i, p in enumerate(processing)]


class TestWireFloor:
    def test_small_work_keeps_the_caller_timeout(self):
        send, state = _send_capturing(
            lambda *a: (_ for _ in ()).throw(TimeoutError("t")), [_slots()])
        local_llm.chat("hi", max_tokens=20, timeout=10,
                       request_fn=send, error_out={})
        assert state["timeouts"] == [10]

    def test_large_work_extends_the_wire_timeout(self):
        send, state = _send_capturing(
            lambda *a: (_ for _ in ()).throw(TimeoutError("t")), [_slots()])
        local_llm.chat("x" * 100, max_tokens=1400, timeout=5,
                       request_fn=send, error_out={})
        # 100 chars ≈ 50 tokens of prompt at 50 tok/s = 1s, plus 1400 tokens
        # of generation at 7 tok/s = 200s
        assert state["timeouts"] == [pytest.approx(201.0)]

    def test_floor_is_capped(self):
        send, state = _send_capturing(
            lambda *a: (_ for _ in ()).throw(TimeoutError("t")), [_slots()])
        local_llm.chat("x" * 100, max_tokens=100000, timeout=5,
                       request_fn=send, error_out={})
        assert state["timeouts"] == [local_llm.WIRE_TIMEOUT_CAP]

    def test_deadline_still_bounds_the_wait(self):
        def post(endpoint, method, body, timeout, deadline):
            assert deadline is not None
            raise TimeoutError("t")
        send, state = _send_capturing(post, [_slots()])
        local_llm.chat("x" * 100, max_tokens=1400, timeout=5,
                       deadline=time.monotonic() + 30,
                       request_fn=send, error_out={})
        # the floor raises the socket timeout past the solo-assumed 5s the
        # caller asked for; the absolute deadline is the caller's own concern
        assert state["timeouts"][0] == max(5, local_llm.wire_floor("x" * 100, 1400))


class TestCongestionEvidence:
    def test_other_slot_processing_marks_congestion(self, tmp_path, monkeypatch):
        path = str(tmp_path / "turn.lock")
        monkeypatch.setenv(local_llm.TURN_LOCK_ENV, path)
        monkeypatch.setattr(local_llm, "SLOT_WAIT_POLL_S", 0.01)

        def post(*a):
            raise TimeoutError("http worker timeout")
        # our slot 1 goes idle, slot 0 keeps decoding the whole wait
        send, state = _send_capturing(
            post, [_slots(True, False), _slots(True, False)])
        err = {}
        out = local_llm.chat("prompt", request_fn=send, error_out=err,
                             extra_payload={"id_slot": 1})
        assert out is None
        assert err["kind"] == "transport"
        assert err["congested"] == 1

    def test_quiet_slots_leave_no_congestion_evidence(self, tmp_path, monkeypatch):
        path = str(tmp_path / "turn.lock")
        monkeypatch.setenv(local_llm.TURN_LOCK_ENV, path)
        monkeypatch.setattr(local_llm, "SLOT_WAIT_POLL_S", 0.01)

        def post(*a):
            raise TimeoutError("http worker timeout")
        send, state = _send_capturing(
            post, [_slots(False, False), _slots(False, False)])
        err = {}
        out = local_llm.chat("prompt", request_fn=send, error_out=err,
                             extra_payload={"id_slot": 1})
        assert out is None
        assert err["kind"] == "transport"
        assert "congested" not in err


def _ok_probe_post(endpoint, method, body, timeout, deadline):
    raw = json.dumps({"choices": [{"finish_reason": "stop",
                                   "message": {"content": '{"ok": true}'}}],
                      "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                "total_tokens": 2}}).encode()
    return 200, {}, raw


class TestProbeDefer:
    def test_probe_defers_only_while_every_slot_is_busy(self, monkeypatch):
        monkeypatch.setattr(local_llm, "SLOT_WAIT_POLL_S", 0.01)
        send, state = _send_capturing(_ok_probe_post, [_slots(True, True)])
        err = {}
        memory = {}
        mode = local_llm.probe_format_cached(
            local_llm.ENDPOINT, "m", None, memory=memory, client_route="mcs.extract",
            request_fn=send, error_out=err)
        assert mode is None
        assert err.get("probe_deferred") == 1
        assert state["posts"] == []   # nothing was sent at all

    def test_probe_fires_when_one_slot_is_idle(self, monkeypatch):
        # one free lane means the probe's tiny cost does not pile onto
        # congestion — deferring then would only delay the format verdict
        send, state = _send_capturing(_ok_probe_post, [_slots(True, False)])
        memory = {}
        mode = local_llm.probe_format_cached(
            local_llm.ENDPOINT, "m1x", None, memory=memory, client_route="mcs.extract",
            request_fn=send, error_out={})
        assert mode == "object"
        assert state["posts"]

    def test_probe_fires_when_slots_are_quiet(self, monkeypatch):
        send, state = _send_capturing(_ok_probe_post, [_slots(False, False)])
        memory = {}
        mode = local_llm.probe_format_cached(
            local_llm.ENDPOINT, "m2", None, memory=memory, client_route="mcs.extract",
            request_fn=send, error_out={})
        assert mode == "object"
        assert state["posts"]

    def test_starvation_horizon_sends_the_probe_anyway(self, monkeypatch):
        clock = [1000.0]
        send, state = _send_capturing(_ok_probe_post, [_slots(True, True)])
        memory = {}
        err = {}
        first = local_llm.probe_format_cached(
            local_llm.ENDPOINT, "m3", None, memory=memory, client_route="mcs.extract",
            request_fn=send, error_out=err, clock=lambda: clock[0])
        assert first is None and not state["posts"]
        clock[0] += local_llm.PROBE_DEFER_STARVATION_S + 1
        second = local_llm.probe_format_cached(
            local_llm.ENDPOINT, "m3", None, memory=memory, client_route="mcs.extract",
            request_fn=send, error_out={}, clock=lambda: clock[0])
        assert second == "object"
        assert state["posts"]   # the starved probe finally went out

    def test_successful_probe_resets_the_starvation_clock(self, monkeypatch):
        clock = [1000.0]
        memory = {}
        quiet, qstate = _send_capturing(_ok_probe_post, [_slots(False, False)])
        assert local_llm.probe_format_cached(
            local_llm.ENDPOINT, "m4", None, memory=memory, client_route="mcs.extract",
            request_fn=quiet, error_out={}, clock=lambda: clock[0]) == "object"
        assert (local_llm.ENDPOINT, "m4") not in local_llm._probe_defer_since


def test_admission_path_never_defers(monkeypatch):
    """admission mode must skip the congestion defer entirely: the permit
    already governs the probe's share, so even with every slot busy the
    admitted probe path runs and no defer marker is set."""
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: True)
    seen = {}

    def fake_admitted(route, endpoint, model, schema, **kw):
        seen["called"] = True
        return None
    monkeypatch.setattr(local_llm, "admitted_probe_format", fake_admitted)
    gets = []

    def send(endpoint, method, body, timeout, deadline):
        gets.append(method)
        return 200, {}, json.dumps([{"id": 0, "is_processing": True}]).encode()
    err = {}
    local_llm.probe_format_cached(
        local_llm.ENDPOINT, "m9", None, memory={}, client_route="mcs.extract",
        request_fn=send, error_out=err)
    assert seen.get("called") is True
    assert "probe_deferred" not in err
    assert not gets  # the defer check's /slots snapshot never fires

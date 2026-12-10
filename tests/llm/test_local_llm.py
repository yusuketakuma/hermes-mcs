"""Shared local-LLM transport/response-metadata adapter tests.

Fake loopback only — no real service is touched.  Canonical acceptance
rejects truncation/empty/malformed output; legacy callers keep their
existing ``{}`` result while recording bounded integrity metadata.
"""
import extract_llm_errors
import extract_llm_provider
import semantic_transport
import extract_schema
import fcntl
import json
import os
import threading
import time
import urllib.error

import pytest

import extract_llm
import local_llm


def _fake_request(payload, *, status=200):
    def send(endpoint, method, body, timeout, deadline=None):
        return status, {}, json.dumps(payload).encode()
    return send


def _response(text, finish="stop", usage=None):
    out = {"choices": [{"message": {"content": text},
                        "finish_reason": finish}]}
    if usage is not None:
        out["usage"] = usage
    return out


def test_chat_returns_text_finish_reason_and_usage():
    response = local_llm.chat(
        "prompt", request_fn=_fake_request(
            _response('{"a": 1}', finish="stop",
                      usage={"prompt_tokens": 5, "completion_tokens": 7,
                             "total_tokens": 12})))
    assert response["status"] == 200
    assert response["text"] == '{"a": 1}'
    assert response["finish_reason"] == "stop"
    assert response["usage"]["total_tokens"] == 12


def test_canonical_acceptance_rejects_length_stop_and_empty():
    assert local_llm.acceptance_error(None) == "transport"
    assert local_llm.acceptance_error(
        {"status": 500, "text": None}) == "http_status"
    assert local_llm.acceptance_error(
        {"status": 200, "text": "", "finish_reason": "stop"}) == "empty"
    assert local_llm.acceptance_error(
        {"status": 200, "text": "  ", "finish_reason": "stop"}) == "empty"
    assert local_llm.acceptance_error(
        {"status": 200, "text": '{"a": 1',
         "finish_reason": "length"}) == "length_stop"
    assert local_llm.acceptance_error(
        {"status": 200, "text": "{}", "finish_reason": "stop"}) is None


@pytest.mark.parametrize("text", [None, "", "  "], ids=["missing", "empty", "blank"])
def test_canonical_length_is_distinct_from_empty_after_the_http_gate(text):
    assert local_llm.acceptance_error(
        {"status": 200, "text": text, "finish_reason": "length"}) == "length_stop"
    assert local_llm.acceptance_error(
        {"status": 500, "text": text, "finish_reason": "length"}) == "http_status"


@pytest.mark.parametrize("finish", [None, "tool_calls", "content_filter", "error", "", True, 1])
def test_canonical_acceptance_requires_explicit_normal_completion(finish):
    response = {"status": 200, "text": '{"synthetic": true}', "finish_reason": finish}
    assert local_llm.acceptance_error(response) == "finish_reason_invalid"


def test_non_loopback_endpoint_and_bad_args_fail_closed():
    with pytest.raises(ValueError, match="local_endpoint_not_allowed"):
        local_llm.chat("p", endpoint="https://example.com/v1/chat")
    with pytest.raises(ValueError, match="prompt_invalid"):
        local_llm.chat("")
    with pytest.raises(ValueError, match="timeout_invalid"):
        local_llm.chat("p", timeout=0)


def test_transport_failure_and_malformed_payloads_return_none():
    assert local_llm.chat(
        "p", request_fn=lambda *a, **k: 1 / 0) is None
    assert local_llm.chat("p", request_fn=_fake_request(
        {"unexpected": True})) is None
    assert local_llm.chat("p", request_fn=_fake_request(
        {"choices": [{"message": {"content": 5}}]})) is None




def test_chat_classifies_context_rejection_without_keeping_error_text():
    def send(endpoint, method, body, timeout, deadline=None):
        return 400, {}, json.dumps({"error": {"code": 400,
            "message": "input is too long for the context window"}}).encode()

    response = local_llm.chat("合成の本文", request_fn=send)
    assert response["status"] == 400 and response["rejection"] == "context_overflow"
    assert "合成の本文" not in json.dumps(response, ensure_ascii=False)


def test_chat_keeps_other_plain_rejections_distinct_from_context_overflow():
    def send(endpoint, method, body, timeout, deadline=None):
        return 400, {}, json.dumps({"error": {"message": "synthetic malformed request"}}).encode()

    response = local_llm.chat("合成の本文", request_fn=send)
    assert response["status"] == 400 and response["rejection"] == "http_rejection"


def test_semantic_llm_chat_uses_shared_adapter(monkeypatch):
    captured = {}

    def send(endpoint, method, body, timeout, deadline=None):
        captured["endpoint"] = endpoint
        return 200, {}, json.dumps(_response("text-out")).encode()

    monkeypatch.setattr(local_llm, "bounded_request", send)
    assert semantic_transport.llm_chat("hello") == "text-out"
    assert captured["endpoint"] == semantic_transport.LLM_ENDPOINT


def test_extract_llm_keeps_empty_object_contract_and_records_integrity(
        monkeypatch):
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "plain")
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)

    monkeypatch.setattr(extract_llm, "_opener_request", _fake_request(_response(
        "{}", usage={"prompt_tokens": 3, "completion_tokens": 1,
                     "total_tokens": 4})))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    extract_llm._note_list().clear()
    assert extract_llm._llm_call("prompt") == {}
    notes = extract_llm._note_list()
    assert notes[0]["usage"]["total_tokens"] == 4


def test_extract_llm_valid_empty_object_still_empty(monkeypatch):
    """Required empty response fields remain visible in the validated extraction."""
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "plain")
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)

    monkeypatch.setattr(extract_llm, "_opener_request",
                        _fake_request(_response('{"symptoms":[]}')))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    assert extract_llm.llm_extract("なにも記載なし") == {"symptoms": []}


def test_extract_llm_format_degrade_still_walks_ladder(monkeypatch):
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "schema")
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    monkeypatch.setattr(extract_llm_provider, "_FMT_CACHE", {})
    monkeypatch.setattr(extract_llm_provider, "_FMT_TARGET", None)
    calls = []

    def reject(endpoint, method, body, timeout, deadline=None):
        calls.append(body.get("response_format"))
        return 422, {}, b""

    monkeypatch.setattr(extract_llm, "_opener_request", reject)
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    assert extract_llm._llm_call("prompt") is None
    assert calls == [{"type": "json_schema",
                      "json_schema": extract_schema.SCHEMA},
                     {"type": "json_object"}, None]
    assert extract_llm_provider._FMT_MODE == "plain"


def test_llm_extract_attaches_bounded_integrity_to_nonempty_output(
        monkeypatch):
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "plain")
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    payload = {"symptoms": [], "meds": [{"name": "薬A", "status": "current",
                         "subject": "patient", "negated": False}]}

    monkeypatch.setattr(extract_llm, "_opener_request", _fake_request(_response(
        json.dumps(payload), usage={"prompt_tokens": 9, "completion_tokens": 4,
                                   "total_tokens": 13})))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    meta = {}
    out = extract_llm.llm_extract("薬Aを服用中", meta_out=meta)
    assert "_integrity" not in out       # visible dict unchanged
    assert meta["calls"] == 1
    assert meta["usage"]["total_tokens"] == 13
    assert meta["length_stops"] == 0


def test_chat_returns_llama_timings_sanitized():
    """llama.cpp `timings` rides the response dict — prompt eval and
    decode are measured separately so throughput tuning has data."""
    payload = _response('{"a": 1}')
    payload["timings"] = {"prompt_n": 900, "prompt_ms": 3100.5,
                          "predicted_n": 40, "predicted_ms": 2200,
                          "cache_n": 800, "text": "ignored",
                          "nope": -1}
    response = local_llm.chat("prompt", request_fn=_fake_request(payload))
    assert response["timings"] == {
        "prompt_n": 900, "prompt_ms": 3100.5, "predicted_n": 40,
        "predicted_ms": 2200, "cache_n": 800}
    # absent timings -> absent key content, never a crash
    response = local_llm.chat("prompt",
                              request_fn=_fake_request(_response("{}")))
    assert response["timings"] is None


def test_llm_extract_integrity_aggregates_timings(monkeypatch):
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "plain")
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    payload = _response('{"summary": "s", "symptoms": []}')
    payload["timings"] = {"prompt_n": 100, "prompt_ms": 500,
                          "predicted_n": 10, "predicted_ms": 200,
                          "cache_n": 60}
    monkeypatch.setattr(extract_llm, "_opener_request",
                        _fake_request(payload))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    meta = {}
    extract_llm.llm_extract("本文", meta_out=meta)
    assert meta["timings"]["cache_n"] == 60
    assert meta["timings"]["predicted_ms"] == 200


def test_chat_ignores_unrepresentable_timing():
    payload = _response('{"summary": "synthetic"}')
    payload["timings"] = {"prompt_ms": 10 ** 400, "predicted_ms": 10}
    response = local_llm.chat("prompt", request_fn=_fake_request(payload))
    assert response["text"] == '{"summary": "synthetic"}'
    assert response["timings"] == {"predicted_ms": 10}


def test_llm_chat_pins_background_slot(monkeypatch):
    """semantic.llm_chat must pin every call to lane 2 (wire id_slot 1)
    so lane 1 stays reserved for real-time traffic."""
    monkeypatch.delenv("MCS_LLM_SLOT", raising=False)
    seen = {}

    def fake_chat(prompt, **kw):
        seen.update(kw)
        return {"status": 200, "text": "ok", "finish_reason": "stop"}

    monkeypatch.setattr(local_llm, "chat", fake_chat)
    assert semantic_transport.llm_chat("hi") == "ok"
    assert seen["extra_payload"] == {"id_slot": local_llm.BACKGROUND_SLOT}
    assert local_llm.BACKGROUND_SLOT == local_llm.LANES[2] == 1


def test_probe_format_pins_background_slot(monkeypatch):
    """probe_format request bodies also carry the background slot pin."""
    monkeypatch.delenv("MCS_LLM_SLOT", raising=False)
    bodies = []

    def send(endpoint, method, body, timeout, deadline=None):
        bodies.append(body)
        return 200, {}, json.dumps(_response('{"ok": true}')).encode()

    mode = local_llm.probe_format("http://127.0.0.1:8080/v1/chat/completions",
                                  "m", None, request_fn=send)
    assert mode == "object"
    assert bodies and all(b.get("id_slot") == local_llm.BACKGROUND_SLOT
                          for b in bodies)


def test_request_slot_rejects_non_ascii_digits(monkeypatch):
    monkeypatch.setenv("MCS_LLM_SLOT", "²")
    assert local_llm.request_slot() == local_llm.BACKGROUND_SLOT
    monkeypatch.setenv("MCS_LLM_SLOT", " 1 ")
    assert local_llm.request_slot() == 1


def test_request_slot_rejects_out_of_range(monkeypatch):
    """A slot index at/past the deployed count is invalid — llama.cpp
    treats out-of-range id_slot as UNPINNED, which could land a
    background call on the real-time slot (T19)."""
    for bad in (str(local_llm.SLOT_COUNT), str(local_llm.SLOT_COUNT + 1),
                "99", "9" * 5000):
        monkeypatch.setenv("MCS_LLM_SLOT", bad)
        assert local_llm.request_slot() == local_llm.BACKGROUND_SLOT


def test_probe_rejects_schema_ignored_by_server():
    formats = []

    def send(endpoint, method, body, timeout, deadline=None):
        formats.append(body["response_format"]["type"])
        return 200, {}, json.dumps(_response('{"ok":true}')).encode()

    mode = local_llm.probe_format(local_llm.ENDPOINT, "synthetic",
                                  {"name": "synthetic"}, request_fn=send)
    assert mode == "object"
    assert formats == ["json_schema", "json_object"]


def test_probe_accepts_enforced_schema_marker():
    def send(endpoint, method, body, timeout, deadline=None):
        required = body["response_format"]["json_schema"]["schema"]
        assert required["required"] == ["probe"]
        return 200, {}, json.dumps(
            _response('{"probe":"schema"}')).encode()

    assert local_llm.probe_format(
        local_llm.ENDPOINT, "synthetic", {"name": "synthetic"},
        request_fn=send) == "schema"


@pytest.mark.parametrize(("schema", "content", "expected"), [
    ({"name": "synthetic"}, '{"probe":"schema"}', "object"),
    (None, '{"ok":true}', "plain"),
])
def test_probe_rejects_length_stops(schema, content, expected):
    def send(endpoint, method, body, timeout, deadline=None):
        finish = ("length" if schema is None
                  or body["response_format"]["type"] == "json_schema"
                  else "stop")
        text = content if finish == "length" else '{"ok":true}'
        return 200, {}, json.dumps(_response(text, finish=finish)).encode()

    assert local_llm.probe_format(
        local_llm.ENDPOINT, "synthetic", schema,
        request_fn=send) == expected


@pytest.mark.parametrize("fail", [
    ConnectionRefusedError("synthetic"),
    503,
])
def test_probe_that_reached_no_model_fixes_no_format(fail):
    """A refused connection or a 503 (server loading) is not a "plain"
    verdict: the probe is unobserved and the caller probes again."""
    def send(endpoint, method, body, timeout, deadline=None):
        if isinstance(fail, Exception):
            raise fail
        return fail, {}, b""

    assert local_llm.probe_format(
        local_llm.ENDPOINT, "synthetic", None, request_fn=send) is None


@pytest.mark.parametrize(("status", "text", "finish", "mode",
                          "answered", "statuses"), [
    # a completed 200 proves the endpoint alive and picks the mode
    (200, '{"ok":true}', "stop", "object", True, [200]),
    # server errors are endpoint trouble, never a health signal
    (500, "", "stop", "plain", False, [500]),
    # a pure format-rejection streak stays distinct from 5xx
    (400, "", "stop", "plain", False, [400]),
    # a 200 whose body cannot complete is not health evidence — and the
    # 200 stays in statuses so it cannot pass as a pure rejection streak
    (200, "", "stop", "plain", False, [200]),
    (200, '{"a":1', "length", "plain", False, [200]),
    # a completed answer that fails the format verify still proves the
    # endpoint alive — format selection and health stay separate
    (200, "not json at all", "stop", "plain", True, [200]),
])
def test_probe_error_out_separates_format_from_endpoint_health(
        status, text, finish, mode, answered, statuses):
    """Real probe_format + synthetic request_fn: the wire evidence
    distinguishes usable answers, unusable 200s, 5xx streaks and pure
    format rejections instead of collapsing them into one flag."""
    def send(endpoint, method, body, timeout, deadline=None):
        return status, {}, json.dumps(
            _response(text, finish=finish)).encode()

    err = {}
    assert local_llm.probe_format(
        local_llm.ENDPOINT, "synthetic", None,
        request_fn=send, error_out=err) == mode
    assert err.get("sent") is True
    assert bool(err.get("answered")) is answered
    assert err.get("statuses", []) == statuses


def test_probe_statuses_keep_mixed_rejection_and_unusable_200():
    """A 400 beside an unusable 200 is not a pure format-rejection
    streak: every response status stays in the evidence, in order."""
    def send(endpoint, method, body, timeout, deadline=None):
        rf = (body.get("response_format") or {}).get("type") \
            if isinstance(body, dict) else None
        if rf == "json_schema":
            return 400, {}, b""
        return 200, {}, json.dumps(_response("", finish="stop")).encode()

    err = {}
    assert local_llm.probe_format(
        local_llm.ENDPOINT, "synthetic", {"name": "synthetic"},
        request_fn=send, error_out=err) == "plain"
    assert err["statuses"] == [400, 200]
    assert "answered" not in err


def test_extract_llm_call_pins_background_slot(monkeypatch):
    """The legacy extract path pins the same background slot."""
    monkeypatch.delenv("MCS_LLM_SLOT", raising=False)
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "plain")
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    seen = {}

    def fake_chat(prompt, **kw):
        seen.update(kw)
        return {"status": 200, "text": "{}", "finish_reason": "stop"}

    monkeypatch.setattr(local_llm, "chat", fake_chat)
    extract_llm.llm_extract("test")
    assert seen["extra_payload"] == {"id_slot": local_llm.BACKGROUND_SLOT}


def test_semantic_llm_chat_rejects_parseable_length_truncation(
        monkeypatch):
    """C05: finish_reason=length stays incomplete even when the text
    happens to parse — llm_chat must return None, not the payload."""
    # llm_chat records its failure code and probed format in module state;
    # restore both so later tests that inject their own model start clean
    for name in ("_LLM_FAILURE", "_FMT_MODE", "_FMT_TS"):
        monkeypatch.setattr(semantic_transport, name, getattr(semantic_transport, name))
    monkeypatch.setattr(
        local_llm, "bounded_request",
        _fake_request(_response('{"facts": []}', finish="length")))
    assert semantic_transport.llm_chat("hello") is None


def test_resolve_defaults_and_config_override():
    assert local_llm.resolve(None) == (local_llm.ENDPOINT,
                                     local_llm.MODEL)
    assert local_llm.resolve({}) == (local_llm.ENDPOINT,
                                    local_llm.MODEL)
    assert local_llm.resolve({"local_llm": {
        "url": "http://127.0.0.1:9999/v1/chat/completions",
        "model": "Other-Model"}}) == (
        "http://127.0.0.1:9999/v1/chat/completions", "Other-Model")
    # malformed values keep the pin — a typo can't reroute PHI
    assert local_llm.resolve({"local_llm": {"url": 7, "model": " "}}) \
        == (local_llm.ENDPOINT, local_llm.MODEL)
    assert local_llm.resolve({"local_llm": "junk"}) == \
        (local_llm.ENDPOINT, local_llm.MODEL)


def test_probe_urls_follow_endpoint_authority():
    models, slots = local_llm.probe_urls(local_llm.ENDPOINT)
    assert models == "http://127.0.0.1:8080/v1/models"
    assert slots == "http://127.0.0.1:8080/slots"
    models, slots = local_llm.probe_urls(
        "http://localhost:1234/v1/chat/completions")
    assert models == "http://localhost:1234/v1/models"
    assert slots == "http://localhost:1234/slots"


def test_deep_json_response_is_a_protocol_failure():
    deep = b'{"nested":' + b'[' * 10000 + b'0' + b']' * 10000 + b'}'
    assert local_llm.chat("synthetic", request_fn=lambda *args: (200, {}, deep)) is None


@pytest.mark.parametrize("lane, wire", [(1, 0), (2, 1), (3, 2)])
def test_lane_slot_maps_lane_to_wire(lane, wire):
    assert local_llm.lane_slot(lane) == wire


@pytest.mark.parametrize("bad", [0, 4, "2", None, 2.0, True])
def test_lane_slot_rejects_unknown_lanes(bad):
    """Anything but the three named lanes would reach llama.cpp out of
    range and go UNPINNED — fail closed instead."""
    with pytest.raises(ValueError, match="invalid_llm_lane"):
        local_llm.lane_slot(bad)


def _lock_is_free(path) -> bool:
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def test_turn_without_env_never_touches_a_lock(monkeypatch):
    monkeypatch.delenv(local_llm.TURN_LOCK_ENV, raising=False)
    monkeypatch.setattr(local_llm.fcntl, "flock",
                        lambda *a: pytest.fail("flock without turn lock"))
    response = local_llm.chat("prompt", request_fn=_fake_request(
        _response("{}")))
    assert response["text"] == "{}"


def test_turn_serializes_concurrent_chats_and_releases(tmp_path, monkeypatch):
    """Two backlog callers never decode at once; the flock is dropped
    after each request so a third taker gets it immediately."""
    path = str(tmp_path / "turn.lock")
    monkeypatch.setenv(local_llm.TURN_LOCK_ENV, path)
    monkeypatch.setattr(local_llm, "TURN_LOCK_POLL_S", 0.01)
    spans = []

    def send(endpoint, method, body, timeout, deadline=None):
        start = time.monotonic()
        time.sleep(0.05)
        spans.append((start, time.monotonic()))
        return 200, {}, json.dumps(_response("{}")).encode()

    def worker():
        assert local_llm.chat("prompt", request_fn=send)["text"] == "{}"

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(spans) == 2
    first, second = sorted(spans)
    assert first[1] <= second[0]
    assert _lock_is_free(path)


def test_turn_releases_lock_when_request_raises(tmp_path, monkeypatch):
    path = str(tmp_path / "turn.lock")
    monkeypatch.setenv(local_llm.TURN_LOCK_ENV, path)
    err = {}
    assert local_llm.chat("prompt", request_fn=lambda *a, **k: 1 / 0,
                          error_out=err) is None
    assert err == {"kind": "transport"}
    assert _lock_is_free(path)


def test_turn_deadline_while_held_is_busy(tmp_path, monkeypatch):
    """The deadline passing while another lane holds the turn sends
    nothing and reports the busy (not-sent, endpoint healthy) class."""
    path = str(tmp_path / "turn.lock")
    monkeypatch.setenv(local_llm.TURN_LOCK_ENV, path)
    holder = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        err = {}
        assert local_llm.chat(
            "prompt", deadline=time.monotonic() + 0.1,
            request_fn=lambda *a, **k: pytest.fail("sent while held"),
            error_out=err) is None
        assert err == {"kind": "busy"}
    finally:
        os.close(holder)
    assert _lock_is_free(path)


def test_turn_won_with_too_little_time_left_is_busy(tmp_path, monkeypatch):
    """A turn acquired after the wait ate the time a send needs is not
    sent (busy), so the request cannot time out mid-decode."""
    monkeypatch.setenv(local_llm.TURN_LOCK_ENV, str(tmp_path / "turn.lock"))
    err = {}
    assert local_llm.chat(
        "prompt", deadline=time.monotonic() + 1.0, turn_min_s=5.0,
        request_fn=lambda *a, **k: pytest.fail("sent with too little time"),
        error_out=err) is None
    assert err == {"kind": "busy"}


def test_retire_failed_send_treats_busy_as_never_sent():
    calls = []
    broker = type("B", (), {
        "terminal": lambda self, pid, state, proof=None: calls.append(("terminal", pid, state, proof)),
        "mark_unknown": lambda self, pid, proof: calls.append(("unknown", pid, proof))})()
    local_llm._retire_failed_send(broker, 7, "busy", "")
    local_llm._retire_failed_send(broker, 8, "transport", "")
    assert calls == [("terminal", 7, "not_sent", "busy"), ("unknown", 8, "transport")]


def _hold_turn_for(path, seconds, monkeypatch):
    """Hold the turn flock on a second descriptor and drop it *seconds*
    after the FIRST non-blocking lock attempt (same process: flock
    conflicts across descriptors). Arming the timer at the first attempt,
    not at return, keeps a slow test thread from shifting the hold out of
    the probe's window."""
    holder = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    timer = threading.Timer(seconds, os.close, [holder])
    real_flock = fcntl.flock

    def flock(fd, operation):
        if not timer.is_alive() and not timer.finished.is_set() \
                and operation == (fcntl.LOCK_EX | fcntl.LOCK_NB):
            timer.start()
        return real_flock(fd, operation)

    monkeypatch.setattr(local_llm.fcntl, "flock", flock)
    return timer


def test_probe_turn_won_with_scraps_is_busy_not_sent(tmp_path, monkeypatch):
    """A probe that wins the backlog turn with less than its floor left
    is reported busy (nothing sent) instead of being reaped and cached
    as "plain" for the cooldown."""
    path = str(tmp_path / "turn.lock")
    monkeypatch.setenv(local_llm.TURN_LOCK_ENV, path)
    timer = _hold_turn_for(path, 1.0, monkeypatch)
    try:
        err = {}
        assert local_llm.probe_format(
            "http://127.0.0.1:8080/v1/chat/completions", "m", None,
            timeout=local_llm.PROBE_TURN_MIN_S + 0.5,
            request_fn=lambda *a, **k: pytest.fail("probe sent with scraps"),
            error_out=err) is None
        assert err == {"kind": "busy"}
    finally:
        if timer.is_alive():
            timer.join()
        else:
            timer.cancel()
    assert _lock_is_free(path)


def test_probe_uncontended_turn_is_sent(tmp_path, monkeypatch):
    monkeypatch.setenv(local_llm.TURN_LOCK_ENV, str(tmp_path / "turn.lock"))
    assert local_llm.probe_format(
        "http://127.0.0.1:8080/v1/chat/completions", "m", None, timeout=10,
        request_fn=_fake_request(_response('{"ok": true}'))) == "object"


def test_call_turn_holds_one_slot_across_inner_sends(tmp_path, monkeypatch):
    """One call_turn keeps a single physical turn: inner sends reuse the
    owned slot instead of re-taking the lock, and ownership is released
    on exit."""
    path = str(tmp_path / "turn.lock")
    monkeypatch.setenv(local_llm.TURN_LOCK_ENV, path)
    slots = []

    def send(endpoint, method, body, timeout, deadline=None):
        slots.append(body.get("id_slot"))
        return 200, {}, json.dumps(_response("{}")).encode()

    with local_llm.call_turn(time.monotonic() + 30, 1.0) as held:
        assert held == local_llm.request_slot()
        assert local_llm._OWNED_TURN.get() == held
        local_llm.chat("p", request_fn=send)
        local_llm.chat("p", request_fn=send)
    assert local_llm._OWNED_TURN.get() is None
    assert slots == [held, held]
    assert _lock_is_free(path)


def test_call_turn_waits_out_held_lock_then_sends(tmp_path, monkeypatch):
    """A call_turn that waits out a held GPU turn still gets one slot
    for the whole probe+body sequence."""
    path = str(tmp_path / "turn.lock")
    monkeypatch.setenv(local_llm.TURN_LOCK_ENV, path)
    monkeypatch.setattr(local_llm, "TURN_LOCK_POLL_S", 0.01)
    timer = _hold_turn_for(path, 0.3, monkeypatch)
    slots = []
    try:
        def send(endpoint, method, body, timeout, deadline=None):
            slots.append(body.get("id_slot"))
            return 200, {}, json.dumps(_response("{}")).encode()

        with local_llm.call_turn(time.monotonic() + 5, 1.0) as held:
            assert held == local_llm.request_slot()
            local_llm.chat("p", request_fn=send)
            local_llm.chat("p", request_fn=send)
        assert slots == [held, held]
    finally:
        if timer.is_alive():
            timer.join()
        else:
            timer.cancel()
    assert _lock_is_free(path)


def test_call_turn_yields_none_when_floor_unmet(tmp_path, monkeypatch):
    """When no turn fits the deadline the block still runs — sends then
    acquire their own turn exactly as before (here: busy, nothing sent)."""
    monkeypatch.setenv(local_llm.TURN_LOCK_ENV, str(tmp_path / "turn.lock"))
    err = {}
    with local_llm.call_turn(time.monotonic() + 1.0, 5.0) as held:
        assert held is None
        assert local_llm._OWNED_TURN.get() is None
        assert local_llm.chat(
            "p", deadline=time.monotonic() + 1.0, turn_min_s=5.0,
            request_fn=lambda *a, **k: pytest.fail("sent"),
            error_out=err) is None
    assert err == {"kind": "busy"}


def test_bounded_request_logs_one_allowlisted_metric_line(monkeypatch):
    captured = []
    monkeypatch.setattr(local_llm, "_emit_call_record", captured.append)
    payload = _response('{"a": 1}', finish="stop")
    payload["timings"] = {"prompt_n": 120, "cache_n": 80,
                          "predicted_n": 12, "prompt_ms": 30,
                          "predicted_ms": 20}
    secret = "患者Xの秘密の本文"

    def send(endpoint, method, body, timeout, api_key=None, deadline=None):
        return 200, {}, json.dumps(payload).encode()

    monkeypatch.setattr(local_llm.bounded_http, "bounded_http_request", send)
    body = {"messages": [{"role": "user", "content": secret}]}
    with local_llm.call_route("patient_context.scan"):
        status, _headers, _raw = local_llm.bounded_request(
            local_llm.ENDPOINT, "POST", body, 5)
    assert status == 200
    row, = captured
    assert row["event"] == "local_llm_call"
    assert row["route"] == "patient_context.scan"
    assert row["status"] == 200
    assert row["prompt_n"] == 120
    assert row["cache_n"] == 80
    assert row["predicted_n"] == 12
    assert row["finish_reason"] == "stop"
    assert type(row["seconds"]) in (int, float) and row["seconds"] >= 0
    assert row["prompt_ms"] == 30 and row["predicted_ms"] == 20
    assert set(row) <= {"event", "ts", "route", "seconds", "status",
                        "prompt_n", "cache_n", "predicted_n",
                        "prompt_ms", "predicted_ms",
                        "finish_reason", "error"}
    encoded = json.dumps(row, ensure_ascii=False)
    assert secret not in encoded
    assert "messages" not in row and "prompt" not in row and "content" not in row


@pytest.mark.parametrize("finish,logged", [
    ("length", "length"), ("synthetic-id", None), ("Synthetic_Token.1", None),
    (["stop"], None), (7, None)])
def test_bounded_request_logs_only_known_finish_reasons(monkeypatch, finish, logged):
    """A token-shaped finish_reason the server returns is not a fixed name: only the
    known finish reasons reach the call record, and an unhashable one never raises."""
    captured = []
    monkeypatch.setattr(local_llm, "_emit_call_record", captured.append)
    payload = _response('{"a": 1}', finish=finish)

    def send(endpoint, method, body, timeout, api_key=None, deadline=None):
        return 200, {}, json.dumps(payload).encode()

    monkeypatch.setattr(local_llm.bounded_http, "bounded_http_request", send)
    with local_llm.call_route("extract"):
        status, _headers, _raw = local_llm.bounded_request(
            local_llm.ENDPOINT, "POST", {"messages": [{"role": "user", "content": "x"}]}, 5)
    assert status == 200
    row, = captured
    assert row["finish_reason"] == logged


def test_bounded_request_logs_transport_failure_and_skips_slot_probe(monkeypatch):
    captured = []
    monkeypatch.setattr(local_llm, "_emit_call_record", captured.append)

    def fail(endpoint, method, body, timeout, api_key=None, deadline=None):
        raise OSError("synthetic transport failure")

    monkeypatch.setattr(local_llm.bounded_http, "bounded_http_request", fail)
    with local_llm.call_route("extract"):
        with pytest.raises(OSError):
            local_llm.bounded_request(
                local_llm.ENDPOINT, "POST",
                {"messages": [{"role": "user", "content": "secret"}]}, 5)
    row, = captured
    assert row["route"] == "extract" and row["error"] == "transport"
    assert row["prompt_n"] is None and row["cache_n"] is None
    assert row["predicted_n"] is None and row["finish_reason"] is None

    def get_ok(endpoint, method, body, timeout, api_key=None, deadline=None):
        return 200, {}, b"[]"

    monkeypatch.setattr(local_llm.bounded_http, "bounded_http_request", get_ok)
    local_llm.bounded_request("http://127.0.0.1:8080/slots", "GET", None, 2)
    assert len(captured) == 1


def test_call_route_inherit_preserves_specific_outer_route():
    assert local_llm._metric_route() == "unscoped"
    with local_llm.call_route("ocr"):
        with local_llm.call_route("extract", inherit=True):
            assert local_llm._metric_route() == "ocr"
        assert local_llm._metric_route() == "ocr"
    assert local_llm._metric_route() == "unscoped"


def test_extract_llm_scopes_first_call_route(monkeypatch):
    import extract_llm_engine
    routes = []

    def fake_call(prompt, **kwargs):
        routes.append((local_llm._metric_route(), kwargs.get("kind", "first")))
        return {"symptoms": []}

    monkeypatch.setattr(extract_llm_engine, "_llm_call", fake_call)
    assert extract_llm.llm_extract("なにも記載なし") == {"symptoms": []}
    assert routes == [("extract", "first")]


def test_semantic_llm_chat_scopes_route_to_inference_stage(monkeypatch):
    routes = []

    def fake_chat(prompt, **kwargs):
        routes.append(local_llm._metric_route())
        return {"status": 200, "text": "out", "finish_reason": "stop"}

    monkeypatch.setattr(local_llm, "chat", fake_chat)
    monkeypatch.setattr(semantic_transport, "_long_marks", lambda: {})
    monkeypatch.setattr(semantic_transport, "_FMT_MODE", "plain")
    monkeypatch.setattr(semantic_transport, "_FMT_TS", time.monotonic())
    with semantic_transport.inference_targets():
        semantic_transport.set_inference_target(3, "summary")
        assert semantic_transport.llm_chat("hello") == "out"
    assert routes == ["semantic.summary"]


def test_patient_context_ask_scopes_scan_and_summary_routes(monkeypatch):
    import patient_context_quality_controller as controller
    routes = []

    def fake_chat(prompt, **kwargs):
        routes.append(local_llm._metric_route())
        return {"status": 200, "text": "{}", "finish_reason": "stop", "usage": {}}

    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)
    monkeypatch.setattr(local_llm, "chat", fake_chat)
    monkeypatch.setattr(local_llm, "probe_format", lambda *a, **k: "object")
    monkeypatch.setattr(controller, "_FORMAT_MODES", {})
    deadline = time.monotonic() + 400
    controller._ask({}, {"x": 1}, deadline, lambda: True,
                    schema={}, schema_name="patient_context_scan")
    controller._ask({}, {"x": 1}, deadline, lambda: True,
                    schema={}, schema_name="patient_context_summary")
    assert routes == ["patient_context.scan", "patient_context.summary"]


def test_emit_call_record_appends_one_json_line_to_run_log(monkeypatch):
    import run_log
    writes = []
    monkeypatch.setattr(run_log, "is_captured", lambda: False)
    monkeypatch.setattr(run_log, "append",
                        lambda data_dir, payload: writes.append((data_dir, payload)))
    record = {"event": "local_llm_call", "route": "extract",
              "seconds": 0.1, "prompt_n": 1}
    local_llm._emit_call_record(record)
    (data_dir, payload), = writes
    assert os.path.basename(data_dir) == "data"
    assert payload.endswith(b"\n") and payload.count(b"\n") == 1
    assert json.loads(payload.decode("utf-8")) == record


_CHAT_BODY = {"messages": [{"role": "user", "content": "synthetic"}]}


def _failing_wire(monkeypatch, error):
    def fail(endpoint, method, body, timeout, api_key=None, deadline=None):
        raise error

    monkeypatch.setattr(local_llm.bounded_http, "bounded_http_request", fail)


@pytest.mark.parametrize("error,kind", [
    (local_llm.bounded_http.NotSentTimeout("synthetic"), "not_sent"),
    (ConnectionRefusedError("synthetic"), "unreachable"),
    (urllib.error.URLError(ConnectionRefusedError("synthetic")), "unreachable"),
    (ValueError("request_invalid"), "invalid"),
    (TimeoutError("synthetic"), "transport"),
    (OSError("synthetic"), "transport"),
])
def test_bounded_request_failure_record_tells_unsent_and_refused_from_transport(
        monkeypatch, error, kind):
    captured = []
    monkeypatch.setattr(local_llm, "_emit_call_record", captured.append)
    _failing_wire(monkeypatch, error)
    with local_llm.call_route("extract"):
        with pytest.raises(type(error)):
            local_llm.bounded_request(local_llm.ENDPOINT, "POST", _CHAT_BODY, 5)
    row, = captured
    assert row["error"] == kind and row["status"] is None
    assert row["prompt_n"] is None and row["predicted_n"] is None


@pytest.mark.parametrize("error", [
    local_llm.bounded_http.NotSentTimeout("synthetic"),
    ConnectionRefusedError("synthetic"),
    urllib.error.URLError(ConnectionRefusedError("synthetic")),
    TimeoutError("synthetic"),
    OSError("synthetic"),
])
def test_wire_failure_kind_matches_chat_error_kind(error):
    def request_fn(*_a):
        raise error

    out = {}
    assert local_llm.chat("p", request_fn=request_fn, error_out=out) is None
    assert out["kind"] == local_llm._wire_failure_kind(error)


def test_bounded_request_survives_a_failing_metric_sink(monkeypatch):
    def broken(record):
        raise RuntimeError("synthetic sink failure")

    monkeypatch.setattr(local_llm, "_emit_call_record", broken)
    raw = json.dumps(_response("{}")).encode()
    monkeypatch.setattr(local_llm.bounded_http, "bounded_http_request",
                        lambda *a, **k: (200, {"x": "y"}, raw))
    assert local_llm.bounded_request(local_llm.ENDPOINT, "POST", _CHAT_BODY, 5) \
        == (200, {"x": "y"}, raw)
    refused = ConnectionRefusedError("synthetic")
    _failing_wire(monkeypatch, refused)
    with pytest.raises(ConnectionRefusedError) as caught:
        local_llm.bounded_request(local_llm.ENDPOINT, "POST", _CHAT_BODY, 5)
    assert caught.value is refused

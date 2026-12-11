"""Slot routing: local_llm.request_slot env override (wire ids,
lane - 1) and the extractor's fixed backlog lanes."""
import extract_llm_call_context
import extract_llm_errors
import extract_llm_provider
import json

import extract_llm
import local_llm
import time


def test_request_slot_default(monkeypatch):
    monkeypatch.delenv("MCS_LLM_SLOT", raising=False)
    assert local_llm.request_slot() == local_llm.BACKGROUND_SLOT


def test_request_slot_env_override(monkeypatch):
    """The env carries the wire id (lane - 1), not the lane name."""
    for lane, wire in local_llm.LANES.items():
        monkeypatch.setenv("MCS_LLM_SLOT", str(wire))
        assert local_llm.request_slot() == wire == lane - 1


def test_request_slot_env_invalid(monkeypatch):
    for bad in ("", "x", "-1", "  "):
        monkeypatch.setenv("MCS_LLM_SLOT", bad)
        assert local_llm.request_slot() == local_llm.BACKGROUND_SLOT


def _set_state(monkeypatch, slot=None):
    monkeypatch.setattr(extract_llm, "_SLOT_OVERRIDE", slot)
    monkeypatch.setattr(extract_llm_call_context, '_SLOT_OVERRIDE', extract_llm._SLOT_OVERRIDE)
    monkeypatch.delenv("MCS_LLM_SLOT", raising=False)


def test_choose_slot_default(monkeypatch):
    _set_state(monkeypatch)
    assert extract_llm._choose_slot() == local_llm.BACKGROUND_SLOT


def test_choose_slot_override_wins(monkeypatch):
    _set_state(monkeypatch, slot=local_llm.LANES[3])
    assert extract_llm._choose_slot() == local_llm.LANES[3]


def _capture_bodies():
    bodies = []

    def send(endpoint, method, body, timeout, deadline=None):
        if body is not None:
            # GET observations (the /slots congestion probe since #896) carry no
            # body — only the wire calls below do
            bodies.append(body)
        probe = (body.get("response_format") or {}).get("json_schema", {}) if body else {}
        content = ('{"probe":"schema"}'
                   if probe.get("name") == "mcs_format_probe"
                   else '{"ok": true}')
        reply = {"choices": [{"message": {"content": content},
                              "finish_reason": "stop"}]}
        return 200, {}, json.dumps(reply).encode()

    return bodies, send


def test_probe_format_honors_env_override(monkeypatch):
    """MCS_LLM_SLOT is the documented per-process wire id_slot override —
    the format probe must follow request_slot() like every other call."""
    monkeypatch.setenv("MCS_LLM_SLOT", "1")
    bodies, send = _capture_bodies()
    mode = local_llm.probe_format("http://127.0.0.1:8080/v1/chat/completions",
                                  "m", None, request_fn=send)
    assert mode == "object"
    assert bodies and all(b.get("id_slot") == 1 for b in bodies)


def test_probe_format_out_of_range_env_never_unpinned(monkeypatch):
    """An env override at/past the deployed slot count must not reach
    the wire — llama.cpp treats out-of-range id_slot as unpinned."""
    monkeypatch.setenv("MCS_LLM_SLOT", str(local_llm.SLOT_COUNT + 5))
    bodies, send = _capture_bodies()
    mode = local_llm.probe_format("http://127.0.0.1:8080/v1/chat/completions",
                                  "m", None, request_fn=send)
    assert mode == "object"
    assert bodies and all(b.get("id_slot") == local_llm.BACKGROUND_SLOT
                          for b in bodies)


def test_probe_format_explicit_slot_wins(monkeypatch):
    """A caller's own slot decision takes precedence over the env."""
    monkeypatch.setenv("MCS_LLM_SLOT", "0")
    bodies, send = _capture_bodies()
    mode = local_llm.probe_format("http://127.0.0.1:8080/v1/chat/completions",
                                  "m", None, request_fn=send, slot=1)
    assert mode == "object"
    assert bodies and all(b.get("id_slot") == 1 for b in bodies)


def test_probe_format_bad_slot_falls_back(monkeypatch):
    """A malformed explicit slot must never become an unpinned request —
    llama.cpp treats out-of-range id_slot as unpinned, which could land
    the probe on the real-time slot."""
    monkeypatch.delenv("MCS_LLM_SLOT", raising=False)
    for bad in (-1, "1", 0.5, True):
        bodies, send = _capture_bodies()
        mode = local_llm.probe_format(
            "http://127.0.0.1:8080/v1/chat/completions",
            "m", None, request_fn=send, slot=bad)
        assert mode == "object"
        assert bodies and all(b.get("id_slot") == local_llm.BACKGROUND_SLOT
                              for b in bodies)


def test_extract_probe_format_uses_choose_slot(monkeypatch):
    """extract_llm's probe resolves its slot through _choose_slot — the
    same single point as the extraction calls it precedes."""
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    monkeypatch.setattr(extract_llm, "_FMT_TS", 0.0)
    monkeypatch.setattr(extract_llm_provider, '_FMT_TS', extract_llm._FMT_TS)
    monkeypatch.setattr(extract_llm, "_SLOT_OVERRIDE", local_llm.LANES[3])
    monkeypatch.setattr(extract_llm_call_context, '_SLOT_OVERRIDE', extract_llm._SLOT_OVERRIDE)
    bodies, send = _capture_bodies()
    monkeypatch.setattr(extract_llm, "_opener_request", send)
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    assert extract_llm._probe_format() == "schema"
    assert bodies and all(b.get("id_slot") == local_llm.LANES[3]
                          for b in bodies)


def test_extract_busy_probe_keeps_cached_mode(monkeypatch):
    """A probe that lost the GPU turn (None) is not a verdict: the body
    defers, but the cached mode itself must not be erased."""
    stale = time.monotonic() - extract_llm_provider._PROBE_RETRY_S - 1
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "object")
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    monkeypatch.setattr(extract_llm, "_FMT_TS", stale)
    monkeypatch.setattr(extract_llm_provider, '_FMT_TS', extract_llm._FMT_TS)
    monkeypatch.setattr(local_llm, "probe_format", lambda *a, **k: None)
    monkeypatch.setattr(local_llm, "admitted_probe_format", lambda *a, **k: None)
    assert extract_llm._probe_format() is None
    assert extract_llm_provider._FMT_MODE == "object" and extract_llm_provider._FMT_TS == stale


def test_slot_override_out_of_range_falls_back(monkeypatch):
    """A _SLOT_OVERRIDE past the deployed count must not go unpinned."""
    monkeypatch.setattr(extract_llm, "_SLOT_OVERRIDE",
                        local_llm.SLOT_COUNT)
    monkeypatch.setattr(extract_llm_call_context, '_SLOT_OVERRIDE', extract_llm._SLOT_OVERRIDE)
    monkeypatch.delenv("MCS_LLM_SLOT", raising=False)
    assert extract_llm._choose_slot() == local_llm.BACKGROUND_SLOT

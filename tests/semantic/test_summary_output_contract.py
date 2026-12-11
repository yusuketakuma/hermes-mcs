"""Synthetic output-budget and shape contracts for local semantic summaries."""
import json
import time

import semantic_llm
import semantic_store
import semantic_transport
from semantic_testkit import _seeded


def _wire_response(text, finish="stop"):
    return {"choices": [{"message": {"content": text}, "finish_reason": finish}]}


def _summary_call(fn):
    with semantic_transport.inference_targets(generation=1):
        semantic_transport.set_inference_target(1, "summary")
        return fn()


def _fake_turn(monkeypatch, tmp_path, bodies):
    import local_llm
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)
    monkeypatch.setattr(semantic_transport, "_FMT_PATH", str(tmp_path / "format.json"))
    monkeypatch.setattr(semantic_transport, "_LONG_PATH", str(tmp_path / "long.json"))

    def send(endpoint, method, body, timeout, deadline=None):
        bodies.append(body)
        return 200, {}, json.dumps(_wire_response('{"claims":[],"limitations":[]}', "length")).encode()
    monkeypatch.setattr(local_llm, "bounded_request", send)


def test_summary_length_stays_at_2048_and_becomes_terminal_without_long_retry(monkeypatch, tmp_path):
    bodies = []
    _fake_turn(monkeypatch, tmp_path, bodies)
    endpoint, model = semantic_transport.llm_conf()
    monkeypatch.setattr(semantic_transport, "_SUMMARY_FMT_CACHE", {(endpoint, model): ("plain", time.monotonic())})

    def call():
        return semantic_transport.llm_chat("synthetic summary prompt", timeout=900)

    assert _summary_call(call) is None
    assert [body["max_tokens"] for body in bodies] == [semantic_transport.LLM_SUMMARY_MAX_TOKENS]
    assert semantic_transport.llm_failure_state()[1] == "length_stop"
    assert semantic_transport.llm_failure_state()[2]["length_level"] == 2
    bodies.clear()
    assert _summary_call(call) is None
    assert bodies == []
    assert semantic_transport.llm_failure_state()[1] == "long_ceiling"


def test_legacy_level_one_summary_mark_is_terminal_before_the_budget_gate(monkeypatch, tmp_path):
    bodies = []
    _fake_turn(monkeypatch, tmp_path, bodies)
    endpoint, model = semantic_transport.llm_conf()
    monkeypatch.setattr(semantic_transport, "_SUMMARY_FMT_CACHE", {(endpoint, model): ("plain", time.monotonic())})
    key = semantic_transport._long_key(model, "synthetic summary prompt")
    semantic_transport._long_mark(key, 1)

    def call():
        return semantic_transport.llm_chat("synthetic summary prompt", timeout=30)

    assert _summary_call(call) is None
    assert bodies == []
    assert semantic_transport.llm_failure_state()[1] == "long_ceiling"
    assert semantic_transport._long_marks()[key] == 2


def test_summary_schema_is_used_and_schema_rejection_falls_back_to_object(monkeypatch, tmp_path):
    import local_llm
    bodies = []
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)
    monkeypatch.setattr(semantic_transport, "_FMT_PATH", str(tmp_path / "format.json"))
    monkeypatch.setattr(semantic_transport, "_LONG_PATH", str(tmp_path / "long.json"))
    endpoint, model = semantic_transport.llm_conf()
    monkeypatch.setattr(semantic_transport, "_SUMMARY_FMT_CACHE", {(endpoint, model): ("schema", time.monotonic())})

    def send(endpoint, method, body, timeout, deadline=None):
        bodies.append(body)
        if body.get("response_format", {}).get("type") == "json_schema":
            return 422, {}, b""
        return 200, {}, json.dumps(_wire_response('{"claims":[],"limitations":[]}')).encode()
    monkeypatch.setattr(local_llm, "bounded_request", send)

    def call():
        return semantic_transport.llm_chat("synthetic summary prompt", timeout=900)

    assert _summary_call(call) == '{"claims":[],"limitations":[]}'
    formats = [body.get("response_format") for body in bodies]
    assert [fmt.get("type") if fmt else None for fmt in formats] == ["json_schema", "json_object"]
    assert formats[0]["json_schema"]["name"] == "semantic_summary"
    schema = formats[0]["json_schema"]["schema"]
    assert schema["required"] == ["claims", "limitations"]
    assert schema["properties"]["limitations"]["items"] == {"type": "string"}
    assert all(body["max_tokens"] == semantic_transport.LLM_SUMMARY_MAX_TOKENS for body in bodies)
    key = semantic_transport._format_key(endpoint, model)
    assert key not in semantic_transport._format_marks()


def test_facts_length_retry_is_unchanged(monkeypatch, tmp_path):
    import local_llm
    bodies = []
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)
    monkeypatch.setattr(semantic_transport, "_FMT_PATH", str(tmp_path / "format.json"))
    monkeypatch.setattr(semantic_transport, "_LONG_PATH", str(tmp_path / "long.json"))
    monkeypatch.setattr(semantic_transport, "_FMT_MODE", "plain")
    monkeypatch.setattr(semantic_transport, "_FMT_TS", time.monotonic())

    def send(endpoint, method, body, timeout, deadline=None):
        bodies.append(body)
        finish = "stop" if body["max_tokens"] > semantic_transport.LLM_MAX_TOKENS else "length"
        return 200, {}, json.dumps(_wire_response('{"facts": []}', finish)).encode()
    monkeypatch.setattr(local_llm, "bounded_request", send)

    assert semantic_transport.llm_chat("synthetic facts prompt", timeout=900) == '{"facts": []}'
    assert [body["max_tokens"] for body in bodies] == [
        semantic_transport.LLM_MAX_TOKENS, semantic_transport.LLM_LONG_MAX_TOKENS]


def test_summarize_passes_2048_and_the_repair_reason_is_fixed(tmp_path):
    db = _seeded(tmp_path)
    try:
        bundle = semantic_store.thread_bundle(db.db, 1, 1, [1])
        seen = []

        def llm(prompt, max_tokens=None):
            seen.append((prompt, max_tokens))
            return '{"claims":[],"limitations":[]}'

        summary = semantic_llm.summarize(llm, bundle, 1, [], {}, format_repair="claims_not_list")
        assert summary["claims"] == []
        prompt, tokens = seen[0]
        assert tokens == semantic_transport.LLM_SUMMARY_MAX_TOKENS
        assert "前回はclaimsが配列ではありませんでした" in prompt
        assert "limitations は文字列だけの配列" in prompt
    finally:
        db.close()


def test_invalid_model_text_does_not_count_as_a_schema_rejection(monkeypatch, tmp_path):
    import local_llm
    bodies = []
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)
    monkeypatch.setattr(semantic_transport, "_FMT_PATH", str(tmp_path / "format.json"))
    monkeypatch.setattr(semantic_transport, "_LONG_PATH", str(tmp_path / "long.json"))
    monkeypatch.setattr(semantic_transport, "_SUMMARY_FMT_CACHE", {})

    def send(endpoint, method, body, timeout, deadline=None):
        bodies.append(body)
        return 200, {}, json.dumps(_wire_response("not json")).encode()
    monkeypatch.setattr(local_llm, "bounded_request", send)

    def call():
        return semantic_transport.llm_chat("synthetic summary prompt", timeout=900)

    assert _summary_call(call) == "not json"
    assert len(bodies) == 1
    assert bodies[0]["response_format"]["type"] == "json_schema"
    assert semantic_transport._SUMMARY_FMT_CACHE == {}

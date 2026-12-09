"""Synthetic contracts for the shared structured local-LLM invocation."""
import pytest

import cloud_profile_contract
import llm_admission
import local_llm


def test_probe_format_memory_is_endpoint_model_keyed(monkeypatch):
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)
    probes = []

    def probe(endpoint, model, schema, **kw):
        probes.append((endpoint, model))
        return "object"

    monkeypatch.setattr(local_llm, "probe_format", probe)
    memory = {}
    first = ("http://127.0.0.1:1/v1/chat/completions", "synthetic-a")
    second = ("http://127.0.0.1:2/v1/chat/completions", "synthetic-a")
    third = (first[0], "synthetic-b")
    for endpoint, model in (first, first, second, third, first):
        assert local_llm.probe_format_cached(
            endpoint, model, None, memory=memory, client_route="mcs.semantic") == "object"
    assert probes == [first, second, third]


def test_unconfirmed_plain_probe_is_not_a_cached_verdict(monkeypatch):
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)
    probes = []

    def probe(endpoint, model, schema, error_out=None, **kw):
        probes.append(1)
        error_out["kind"] = "transport"
        return "plain"

    monkeypatch.setattr(local_llm, "probe_format", probe)
    memory = {}
    endpoint = "http://127.0.0.1:1/v1/chat/completions"
    for _ in range(2):
        assert local_llm.probe_format_cached(
            endpoint, "synthetic", None, memory=memory,
            client_route="mcs.extract") is None
    assert len(probes) == 2 and memory == {}


def test_formatted_chat_downgrades_one_rung_with_fixed_success_code(monkeypatch):
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)
    formats = []
    downgraded = []

    def chat(prompt, **kw):
        formats.append(kw["response_format"])
        if len(formats) == 1:
            return {"status": 422, "text": None, "finish_reason": None}
        return {"status": 200, "text": '{"ok": true}', "finish_reason": "stop"}

    monkeypatch.setattr(local_llm, "chat", chat)
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    result = local_llm.formatted_chat(
        "synthetic", endpoint=local_llm.ENDPOINT, model="synthetic", fmt="schema",
        client_route="mcs.extract", schema=schema, schema_name="synthetic_contract",
        on_downgrade=lambda fmt, *_: downgraded.append(fmt))
    assert result.outcome == "answered" and result.acceptance is None
    assert (result.format, result.downgrades, result.sends) == ("object", 1, 2)
    assert downgraded == ["object"]
    assert formats == [
        {"type": "json_schema", "json_schema": {"name": "synthetic_contract", "schema": schema}},
        {"type": "json_object"}]


@pytest.mark.parametrize("response,kind,expected", [
    ({"status": 503, "text": None, "finish_reason": None}, None, "unavailable"),
    ({"status": 200, "text": '{"x":', "finish_reason": "length"}, None, "length_stop"),
    ({"status": 200, "text": "", "finish_reason": "stop"}, None, "empty"),
    ({"status": 400, "text": None, "finish_reason": None}, None, "http_status"),
    (None, "busy", "busy"),
    (None, "unreachable", "unreachable"),
    ({"status": None, "text": None, "finish_reason": None, "admission": "held"}, None, "admission"),
], ids=["503", "length", "empty", "plain-http", "busy", "unreachable", "admission"])
def test_formatted_chat_fixed_result_codes(monkeypatch, response, kind, expected):
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)

    def chat(prompt, error_out=None, **kw):
        if kind is not None:
            error_out["kind"] = kind
        return response

    monkeypatch.setattr(local_llm, "chat", chat)
    result = local_llm.formatted_chat(
        "synthetic", endpoint=local_llm.ENDPOINT, model="synthetic", fmt="plain",
        client_route="mcs.extract")
    assert result.outcome == expected


def test_formatted_chat_can_reset_transport_error_memory_each_send(monkeypatch):
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)
    calls = []

    def chat(prompt, error_out=None, **kw):
        calls.append(1)
        if len(calls) == 1:
            error_out["kind"] = "transport"
            return {"status": 422, "text": None, "finish_reason": None}
        return {"status": 200, "text": '{"ok": true}', "finish_reason": "stop"}

    monkeypatch.setattr(local_llm, "chat", chat)
    result = local_llm.formatted_chat(
        "synthetic", endpoint=local_llm.ENDPOINT, model="synthetic", fmt="object",
        client_route="mcs.extract", reset_error_each_send=True)
    assert result.outcome == "answered" and result.error == {}


def test_patient_context_has_a_backlog_admission_route(tmp_path, monkeypatch):
    broker = llm_admission.Broker(str(tmp_path / "admission.db"), slots=3)
    try:
        assert broker.routes["mcs.patient_context"] == "BACKLOG"
        assert broker.open_epoch(lambda: True)
        acquired = broker.acquire("mcs.patient_context", "BACKLOG")
        assert acquired["admitted"], acquired
        broker.terminal(acquired["permit_id"], "done", proof="synthetic_test")

        monkeypatch.setenv(local_llm.SCHEDULE_ENV, str(tmp_path))
        monkeypatch.setenv(local_llm.WORK_CLASS_ENV, "BACKLOG")
        monkeypatch.setattr(local_llm, "_broker", lambda _path: broker)
        wire = []

        def post(_url, _method, body, _timeout, _deadline):
            valid = broker.token_valid(body["admission_token"], "BACKLOG")
            permit = broker._permit(valid["permit_id"])
            wire.append((permit["client"], permit["physical_slot"], body["id_slot"]))
            return 200, {}, b'{"choices":[{"message":{"content":"synthetic"},"finish_reason":"stop"}]}'

        response = local_llm.admitted_chat(
            "mcs.patient_context", "synthetic", timeout=1, request_fn=post)
        assert response["status"] == 200
        assert wire == [("mcs.patient_context", wire[0][1], wire[0][1])]
        assert wire[0][1] in (1, 2)
    finally:
        broker.close()


def test_resolve_runtime_profile_uses_ordered_then_plain_read(monkeypatch):
    calls = []
    fallback_selection = {"provider": "synthetic", "profile": None}

    def resolve(cfg, *, route, purpose, root=None, ledger=None, ordered=False):
        calls.append(ordered)
        if ordered:
            return None, ["ordered_wait"]
        return fallback_selection, []

    monkeypatch.setattr(cloud_profile_contract, "resolve_profile", resolve)
    selection, errors = cloud_profile_contract.resolve_runtime_profile(
        {}, route="reextract", purpose="backlog")
    assert selection is fallback_selection and errors == []
    assert calls == [True, False]


def test_resolve_runtime_profile_keeps_a_usable_ordered_selection(monkeypatch):
    calls = []
    ordered_selection = {"provider": "synthetic", "profile": None}

    def resolve(cfg, *, route, purpose, root=None, ledger=None, ordered=False):
        calls.append(ordered)
        return (ordered_selection, ["provider_daily_cap"]) if ordered else (None, ["invalid"])

    monkeypatch.setattr(cloud_profile_contract, "resolve_profile", resolve)
    selection, errors = cloud_profile_contract.resolve_runtime_profile(
        {}, route="reextract", purpose="backlog")
    assert selection is ordered_selection and errors == []
    assert calls == [True]


def test_resolve_runtime_profile_falls_back_from_a_blocked_selection(monkeypatch):
    calls = []
    fallback_selection = {"provider": "synthetic", "profile": None}

    def resolve(cfg, *, route, purpose, root=None, ledger=None, ordered=False):
        calls.append(ordered)
        if ordered:
            return {"provider": "ordered", "profile": None}, ["provider_daily_cap"]
        return fallback_selection, []

    monkeypatch.setattr(cloud_profile_contract, "resolve_profile", resolve)
    selection, errors = cloud_profile_contract.resolve_runtime_profile(
        {}, route="reextract", purpose="quality_repair", fallback_on_ordered_block=True)
    assert selection is fallback_selection and errors == []
    assert calls == [True, False]

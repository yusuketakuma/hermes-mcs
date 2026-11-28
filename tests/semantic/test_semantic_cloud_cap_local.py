"""Synthetic semantic cloud requests that used up their resend allowance switch to local work."""
import json
import time

import pytest

import anthropic_client
import cloud_policy
import semantic_runtime
import semantic_transport as transport
from semantic_cloud_testkit import cloud as cloud, direct as direct, rows as rows
from test_cloud_response_recovery import legacy_cloud_routes

PROMPT = "Synthetic facts JSON:"
LOCAL = '{"facts": []}'


def _answer(stop_reason, text):
    def request(self, method, body, timeout, **kwargs):
        request.calls.append(body)
        return 200, {}, json.dumps({
            "model": anthropic_client.MODEL, "stop_reason": stop_reason,
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 10, "output_tokens": 10}}).encode()
    request.calls = []
    return request


def _length_stops(monkeypatch):
    request = _answer("max_tokens", '{"facts": [')
    monkeypatch.setattr(anthropic_client.AnthropicClient, "request", request)
    return request.calls


def _pass(led, cfg, job, local=None, *, fallback=True):
    """One semantic pass on member 1's facts, as the job processor enters it."""
    return transport.backlog_inference(
        led, cfg, job, time.monotonic() + 120, lambda: True, direct,
        local_fallback=(local if local is not None else (lambda prompt, **kw: LOCAL)) if fallback else None,
        fallback_current=(lambda mid: True) if fallback else None)


def _costs(led):
    report = cloud_policy.usage_report(led)
    return {key: report[key] for key in ("monthly_cost_usd", "settled_cost_usd", "max_reserved_cost_usd")}


def _superseded(led):
    return [json.loads(row["meta"])["reservation_id"] for row in rows(led, "cloud_usage_disposition")
            if json.loads(row["meta"])["disposition"] == cloud_policy.SUPERSEDED_LOCAL]


def _reservation_ids(led):
    return [json.loads(row["meta"])["reservation_id"] for row in rows(led, "cloud_usage_reserve")]


def test_one_length_stop_is_not_resent_and_a_deferred_switch_stays_local(cloud, monkeypatch):
    """The same prompt and limit are not resent after one length stop, even in the same pass.

    A local call that cannot run yet keeps the replacement: the next pass reaches local
    work again without a send and adopts no paid answer. Without the fix the second
    call sends the same prompt again (two POSTs) and returns None."""
    led, cfg, job, _ = cloud
    calls = _length_stops(monkeypatch)
    with legacy_cloud_routes(), transport.inference_targets("synthetic-generation"):
        local = []
        with _pass(led, cfg, job, lambda prompt, **kw: local.append(prompt) or LOCAL) as chat:
            transport.set_inference_target(1)
            assert chat(PROMPT) is None and transport.last_llm_failure() == "length_stop"
            before = _costs(led)
            assert chat(PROMPT) == LOCAL
            assert transport.inference_provider() == "local"
        assert len(calls) == 1 and local == [PROMPT]
        reserved = _reservation_ids(led)
        assert _superseded(led) == reserved and len(rows(led, "cloud_usage_result")) == 1
        assert _costs(led) == before

        def unavailable(prompt, **kw):
            raise semantic_runtime.LLMNotSent("llm_unavailable")
        with pytest.raises(semantic_runtime.LLMNotSent, match="llm_unavailable"):
            with _pass(led, cfg, job, unavailable) as chat:
                transport.set_inference_target(1)
                chat(PROMPT)
        with _pass(led, cfg, job) as chat:
            transport.set_inference_target(1)
            assert chat(PROMPT) == LOCAL
            assert transport.inference_receipt() is None
    assert len(calls) == 1 and _reservation_ids(led) == reserved
    assert _superseded(led) == reserved   # one disposition per reservation, never repeated


def test_replaced_request_stays_local_after_the_cloud_profile_changes(cloud, monkeypatch):
    """A local replacement holds after a model and effort change hides it from recovery.

    Pass 1 replaces the length-stopped request, but its local call cannot run. The
    semantic profile then changes, so neither recovery lookup (envelope, or prompt with
    model and effort) finds the row and only the send guard meets its disposition.
    Without the fix that refusal holds the member as cloud_unit_unresolved: the second
    pass raises LLMNotSent instead of returning the local answer."""
    led, cfg, job, _ = cloud
    calls = _length_stops(monkeypatch)

    def unavailable(prompt, **kw):
        raise semantic_runtime.LLMNotSent("llm_unavailable")
    with legacy_cloud_routes(), transport.inference_targets("synthetic-generation"):
        with pytest.raises(semantic_runtime.LLMNotSent, match="llm_unavailable"):
            with _pass(led, cfg, job, unavailable) as chat:
                transport.set_inference_target(1)
                assert chat(PROMPT) is None and transport.last_llm_failure() == "length_stop"
                chat(PROMPT)
        reserved, before = _reservation_ids(led), _costs(led)
        assert len(calls) == 1 and _superseded(led) == reserved
        monkeypatch.setitem(cfg["cloud_llm"], "provider_profiles", {"anthropic": {"backlog": "sonnet-high"}})
        # The change is valid and really moves the selection off the stored request,
        # so recovery misses it and only the send guard meets its disposition.
        selection, errors = cloud_policy.resolve_profile(cfg, route="semantic_backlog", purpose="backlog")
        stored = json.loads(rows(led, "cloud_usage_reserve")[0]["meta"])
        assert not errors and selection is not None
        assert (selection["model"], selection["effort"]) != (stored["model"], stored["effort"])
        with _pass(led, cfg, job) as chat:
            transport.set_inference_target(1)
            assert chat(PROMPT) == LOCAL
            assert transport.inference_provider() == "local"
    assert len(calls) == 1 and _reservation_ids(led) == reserved
    assert _superseded(led) == reserved and _costs(led) == before


def _capped_history(led, cfg, job, monkeypatch):
    """Six paid answers that local validation rejected: the v1.3.1 cap, held ever since."""
    request = _answer("end_turn", "not json")
    monkeypatch.setattr(anthropic_client.AnthropicClient, "request", request)
    with _pass(led, cfg, job) as chat:
        transport.set_inference_target(1)
        for _ in range(cloud_policy.FAILED_SEND_BILLED_LIMIT):
            assert chat(PROMPT) == "not json"
            transport.record_cloud_validation_failure("json_object_invalid")
    assert len(request.calls) == cloud_policy.FAILED_SEND_BILLED_LIMIT
    return request.calls


def test_request_held_at_the_cap_goes_local_after_upgrade(cloud, monkeypatch):
    """Without the fix the capped request stays held as cloud_unit_unresolved."""
    led, cfg, job, _ = cloud
    with legacy_cloud_routes(), transport.inference_targets("synthetic-generation"):
        calls = _capped_history(led, cfg, job, monkeypatch)
        before, reserved = _costs(led), _reservation_ids(led)
        with _pass(led, cfg, job) as chat:
            transport.set_inference_target(1)
            assert chat(PROMPT) == LOCAL
            assert transport.inference_provider() == "local"
    assert len(calls) == cloud_policy.FAILED_SEND_BILLED_LIMIT
    assert _reservation_ids(led) == reserved
    assert len(rows(led, "cloud_usage_result")) == cloud_policy.FAILED_SEND_BILLED_LIMIT
    assert sorted(_superseded(led)) == sorted(reserved) and _costs(led) == before


def test_capped_request_without_local_work_keeps_its_hold(cloud, monkeypatch):
    """The cloud-only lane has no local work: the cap stays a hold and nothing is closed."""
    led, cfg, job, _ = cloud
    with legacy_cloud_routes(), transport.inference_targets("synthetic-generation"):
        calls = _capped_history(led, cfg, job, monkeypatch)
        with pytest.raises(semantic_runtime.LLMNotSent, match="cloud_unit_unresolved"):
            with _pass(led, cfg, job, fallback=False) as chat:
                transport.set_inference_target(1)
                chat(PROMPT)
    assert len(calls) == cloud_policy.FAILED_SEND_BILLED_LIMIT
    assert not rows(led, "cloud_usage_disposition")


def test_capped_request_with_a_usable_paid_answer_of_the_member_is_not_replaced(cloud, monkeypatch):
    """A paid answer local validation never rejected keeps the member held, not replaced."""
    led, cfg, job, _ = cloud
    with legacy_cloud_routes(), transport.inference_targets("synthetic-generation"):
        with _pass(led, cfg, job) as chat:
            transport.set_inference_target(1)
            assert json.loads(chat("Synthetic other chunk JSON:")) == {"facts": []}
        calls = _capped_history(led, cfg, job, monkeypatch)
        with pytest.raises(semantic_runtime.LLMNotSent, match="cloud_unit_unresolved"):
            with _pass(led, cfg, job, lambda prompt, **kw: pytest.fail("local replaced a paid answer")) as chat:
                transport.set_inference_target(1)
                chat(PROMPT)
    assert len(calls) == cloud_policy.FAILED_SEND_BILLED_LIMIT
    assert not rows(led, "cloud_usage_disposition")


def test_process_job_after_a_cloud_length_stop_completes_facts_locally(cloud, monkeypatch):
    """The real job: a cloud-only pass ends at a length stop; the next backlog pass, on
    the closed production route, sends nothing and extracts the facts on this Mac.

    Without the fix the second pass holds the member as cloud_unit_unresolved: the
    job defers (the status assertion fails) and the local model is never asked."""
    from semantic_drain import KIND_FACTS, _job_diagnostics, _process_job, runtime_config
    from semantic_testkit import NO_FACTS, _PassJev, _med_fact, _summary_from_facts
    led, cfg, job, _ = cloud
    calls = _length_stops(monkeypatch)
    scfg = runtime_config(cfg)[0]
    local_prompts = []

    def local(prompt, **kwargs):
        """The local model answers the fixture body: one quoted fact and a summary of it."""
        local_prompts.append(prompt)
        transport._record_inference("local")   # the same trace llm_chat leaves
        if "要約器" in prompt:
            return _summary_from_facts(prompt)
        fact = _med_fact("カロナール", "カロナール300mgを1日3回に変更", "change")
        return json.dumps({"facts": [fact], "category_presence": dict(NO_FACTS, medication="one")},
                          ensure_ascii=False)

    first = _job_diagnostics()
    with legacy_cloud_routes():
        first_status = _process_job(led, scfg, job, _PassJev(), local, time.monotonic() + 900,
                                    lane="backlog", diagnostics=first, cloud_transport=direct,
                                    cloud_only=True)
    sent = len(calls)
    assert sent >= 1 and not local_prompts and not rows(led, "cloud_usage_disposition")
    assert "length_stop" in [json.loads(row["meta"]).get("failure_reason")
                             for row in rows(led, "cloud_usage_validation_failure")]
    reserved, before = _reservation_ids(led), _costs(led)
    second = _job_diagnostics()
    status = _process_job(led, scfg, job, _PassJev(), local, time.monotonic() + 900, lane="backlog",
                          diagnostics=second, cloud_transport=direct)
    observed = {"first_status": first_status, "first": first, "second": second, "sent": sent,
                "superseded": len(_superseded(led)), "local_prompts": len(local_prompts)}
    assert status == "done", observed
    assert len(calls) == sent and local_prompts, observed
    assert _reservation_ids(led) == reserved and _costs(led) == before
    assert set(_superseded(led)) <= set(reserved) and _superseded(led)
    facts = [json.loads(row["meta"])["provider_provenance"] for row in rows(led, KIND_FACTS)
             if row["message_id"] == job["message_id"]]
    assert facts and facts[-1]["providers"] == ["local"] and facts[-1]["complete"] is True, facts

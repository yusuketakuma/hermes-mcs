"""A refused local fallback defers its row instead of aborting the whole extraction pass."""
from contextlib import nullcontext
import json

import pytest

import cloud_backlog_codes
import cloud_inference
import extract_llm as worker
import extract_llm_prepare
import extract_llm_runner
import extraction_context
import extraction_medications
import inference_dependency_loss as dependency_loss
from anthropic_client import AnthropicClient
from test_anthropic_runtime import old, routed as routed, _use_real_cloud_accounting
from test_cloud_response_recovery import legacy_cloud_routes


def test_refused_local_context_defers_the_row_and_the_pass_returns(routed, monkeypatch):
    ledger, cfg, _, _, _ = routed
    old(ledger)
    posts, stale = [], [False]
    _use_real_cloud_accounting(monkeypatch)
    monkeypatch.setattr(worker.cloud_backlog, "request_slot", lambda *_a: nullcontext(True))
    monkeypatch.setattr(worker.cloud_backlog, "owner_alive", lambda: True)
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: None)

    def request(self, method, body, timeout, **kwargs):
        posts.append(1)
        stale[0] = True             # the unit can no longer be verified after the paid answer
        return 200, {}, json.dumps({"model": worker.anthropic_client.MODEL, "stop_reason": "end_turn",
            "content": [{"type": "text", "text": '{"symptoms":[]}'}],
            "usage": {"input_tokens": 10, "output_tokens": 5}}).encode()

    monkeypatch.setattr(AnthropicClient, "request", request)
    owns = extract_llm_runner._owns_current_source
    monkeypatch.setattr(extract_llm_runner, "_owns_current_source",
                        lambda *a, **k: not stale[0] and owns(*a, **k))
    prepare = extract_llm_prepare._prepare_jobs

    def refuse_local(ledger, rows, *args, blocked_reasons=None, **kwargs):
        if kwargs.get("allow_cloud") is False:      # the local re-prepare after the cloud attempt
            blocked_reasons["prepare_context_load_superseded"] = 1
            return [], 0, 1
        return prepare(ledger, rows, *args, blocked_reasons=blocked_reasons, **kwargs)

    monkeypatch.setattr(extract_llm_runner, "_prepare_jobs", refuse_local)

    def infer(_body, *, deadline, provider=None, **_kwargs):
        if provider is not None:
            provider("synthetic prompt", deadline=deadline, max_tokens=100)
        return {"symptoms": []}

    monkeypatch.setattr(worker, "llm_extract", infer)
    monkeypatch.setattr(extract_llm_runner, "llm_extract", worker.llm_extract)
    with legacy_cloud_routes():
        report = worker.run_pending(ledger, limit=1, budget_s=180)
    # The pass returns (it used to raise CloudFallback out of run_pending) and the row waits.
    assert len(posts) == 1 and report["done"] == 0 and report["deferred"] == 1
    assert sum(report["defer_reasons"].values()) == 1
    receipt, = ledger.artifacts("cloud_usage_result")
    assert json.loads(receipt["meta"])["http_class"] == "http_200"


def test_cloud_fallback_code_is_observed_without_free_text():
    assert cloud_backlog_codes._exception_observation(
        cloud_inference.CloudFallback("cloud_local_context_unavailable")) == {
            "class": "CloudFallback", "error_code": "cloud_local_context_unavailable"}
    assert cloud_backlog_codes._exception_observation(
        cloud_inference.CloudFallback("synthetic provider text")) == {"class": "CloudFallback"}


def _claims(ledger):
    return [dict(row) for row in ledger.db.execute(
        "SELECT * FROM fetch_jobs WHERE kind='extract_claim' ORDER BY message_id")]


def _closed_attempts(ledger):
    return [json.loads(row["content"])["state"] for row in ledger.artifacts(worker.CLOUD_ATTEMPT_KIND)]


def _cloud_then_refused_local_switch(monkeypatch, code, local_refusal=None):
    """The cloud attempt ends with ``code``; the local re-prepare then returns
    nothing. With ``local_refusal`` (stage, code) the real re-prepare runs and
    its medication-reference build ('medication') or frame preparation
    ('prepare') raises that code, so prepare records its own refusal reason;
    without it the re-prepare returns nothing and records no refusal, as a
    flagged row whose QC audit was cleaned does. A sent request is a real,
    settled paid answer (reservation and result receipts) over a stub wire."""
    switches, local, posts = [], [], []
    _use_real_cloud_accounting(monkeypatch)
    monkeypatch.setattr(worker.cloud_backlog, "request_slot", lambda *_a: nullcontext(True))
    monkeypatch.setattr(worker.cloud_backlog, "owner_alive", lambda: True)
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: None)

    def request(self, method, body, timeout, **kwargs):
        posts.append(1)
        return 200, {}, json.dumps({"model": worker.anthropic_client.MODEL, "stop_reason": "end_turn",
            "content": [{"type": "text", "text": '{"symptoms":[]}'}],
            "usage": {"input_tokens": 10, "output_tokens": 5}}).encode()

    monkeypatch.setattr(AnthropicClient, "request", request)
    if local_refusal is None:
        prepare = extract_llm_prepare._prepare_jobs

        def empty_local(ledger, rows, *args, blocked_reasons=None, **kwargs):
            if kwargs.get("allow_cloud") is False:      # the local re-prepare after the cloud attempt
                switches.append(rows[0]["message_id"])
                return [], 0, 0
            return prepare(ledger, rows, *args, blocked_reasons=blocked_reasons, **kwargs)

        monkeypatch.setattr(extract_llm_runner, "_prepare_jobs", empty_local)
    else:
        stage, refusal = local_refusal
        current = [None, None]
        pending = extract_llm_prepare._pending_context_frame

        def note_row(db, row, **kwargs):
            # Prepare reads the pending frame of each row before its build and frame.
            current[:] = row.get("_cloud_mode"), row["message_id"]
            return pending(db, row, **kwargs)

        monkeypatch.setattr(extract_llm_prepare, "_pending_context_frame", note_row)
        module, name = ((extraction_medications, "build") if stage == "medication"
                        else (extraction_context, "prepare"))
        real = getattr(module, name)

        def refuse_local(*args, **kwargs):
            if current[0] == "off":      # the local re-prepare after the cloud attempt
                switches.append(current[1])
                raise ValueError(refusal)
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, refuse_local)

    def infer(_body, **kwargs):
        provider = kwargs.get("provider")
        if provider is None:
            local.append(True)
            return {}
        if code != "cloud_send_blocked":
            # A settled paid answer: its reservation and result are recorded.
            provider("synthetic complete request", deadline=kwargs["deadline"], max_tokens=100)
        raise cloud_inference.CloudFallback(code)

    monkeypatch.setattr(worker, "llm_extract", infer)
    monkeypatch.setattr(extract_llm_runner, "llm_extract", worker.llm_extract)
    return switches, local, posts


@pytest.mark.parametrize("code", ["cloud_send_blocked", "cloud_invalid_response"])
def test_an_empty_local_switch_keeps_the_cloud_outcome_without_a_long_hold(routed, monkeypatch, code):
    """#416 review: an empty re-prepare of unknown cause is not input-stable.
    The cloud code is reported as is, an ended paid attempt is still closed,
    and a time-varying block is retried on the next pass."""
    ledger, *_ = routed
    old(ledger)
    switches, local, posts = _cloud_then_refused_local_switch(monkeypatch, code)
    with legacy_cloud_routes():
        first = worker.run_pending(ledger, limit=1, budget_s=180)
    assert switches == [1] and not local
    assert len(posts) == (0 if code == "cloud_send_blocked" else 1)
    assert first["deferred"] == 1 and first["defer_reasons"] == {"cloud_fallback": 1}
    # Before the fix the code was overwritten with cloud_local_context_unavailable.
    assert first["fallback_codes"] == {code: 1}
    assert _closed_attempts(ledger) == (["closed"] if code == "cloud_invalid_response" else [])
    now = worker.time.time()
    assert all(row["next_try"] < now + extract_llm_runner.REVIVE_COOLDOWN_S - 120 for row in _claims(ledger))
    if code == "cloud_send_blocked":
        with legacy_cloud_routes():
            second = worker.run_pending(ledger, limit=1, budget_s=180)
        assert switches == [1, 1] and second["defer_reasons"] == {"cloud_fallback": 1}


@pytest.mark.parametrize("stage,refusal,reason,stable", [
    ("medication", "medication_reference_input_invalid", "prepare_context_medication_input_invalid", True),
    # A record that is no frame at all is only a diagnostic: another model
    # may reuse its own newer frame, so it keeps the normal short cadence.
    ("prepare", "context_snapshot_unreadable", "prepare_context_prepare_snapshot_unreadable", False),
])
def test_a_refused_local_switch_closes_the_cloud_attempt_and_holds_for_its_own_reason(
        routed, monkeypatch, stage, refusal, reason, stable):
    """#416 review: the cloud outcome and the local refusal stay apart. The
    ended paid attempt is closed, the cloud code is counted, and only a
    recorded input-stable local refusal gives the source-bound long hold.
    The input-stable case stubs the build's refusal: it covers the hold
    mechanism, not a stored state run_pending can reach (a BLOB body has no
    source binding and is set aside before any build)."""
    ledger, *_ = routed
    old(ledger)
    # The real local re-prepare maps the refusal of its stage to its reason.
    switches, local, posts = _cloud_then_refused_local_switch(
        monkeypatch, "cloud_invalid_response", local_refusal=(stage, refusal))
    with legacy_cloud_routes():
        report = worker.run_pending(ledger, limit=1, budget_s=180)
    assert switches == [1] and not local and len(posts) == 1
    assert report["deferred"] == 1
    assert report["defer_reasons"] == {reason: 1}
    assert report["fallback_codes"] == {"cloud_invalid_response": 1}
    # The local refusal used to replace the cloud reason, so the attempt stayed open.
    assert _closed_attempts(ledger) == ["closed"]
    now = worker.time.time()
    if stable:
        held, = _claims(ledger)
        assert held["next_try"] > now + extract_llm_runner.REVIVE_COOLDOWN_S - 120
        assert json.loads(held["payload"])["binding"] == dependency_loss.source_binding(ledger.db, 1, 1)
    else:
        # With the unreadable record in the long-hold list this claim waited
        # six hours bound to the source binding.
        assert all(row["next_try"] < now + extract_llm_runner.REVIVE_COOLDOWN_S - 120
                   and "binding" not in json.loads(row["payload"]) for row in _claims(ledger))

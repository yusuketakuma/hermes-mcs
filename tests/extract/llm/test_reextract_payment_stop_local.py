"""The Anthropic account runs out of credit: a re-extraction whose only cloud request was
refused for payment is answered by the local model instead of waiting for a person.

Synthetic fixtures and temp DB only; the provider's HTTP boundary is stubbed."""
from contextlib import nullcontext
import json
import time

import pytest

import anthropic_client
import anthropic_errors
import cloud_policy
import cloud_usage_accounting
import extract_llm as worker
import extract_llm_resident
import extract_llm_runner
import cloud_circuit
from anthropic_client import AnthropicClient, AnthropicError
from anthropic_runtime_testkit import _current_artifacts, _use_real_cloud_accounting, old, routed as routed
from test_cloud_response_recovery import legacy_cloud_routes

REAL_BLOCK_REASON = cloud_policy.block_reason
CREDIT_400 = (400, {}, json.dumps({'type': 'error', 'error': {
    'type': 'invalid_request_error',
    'message': anthropic_errors.CREDIT_BALANCE_400_PREFIX + ' (synthetic).'}}).encode())


def _local_breaker(monkeypatch, seconds):
    for module in (worker, extract_llm_resident, extract_llm_runner):
        monkeypatch.setattr(module, 'circuit_open_s', lambda db: seconds)


def _wire(ledger, monkeypatch):
    old(ledger)
    with ledger.db:   # a settled, history-acknowledged row the background reextract may select
        ledger.db.execute("UPDATE messages SET first_seen=?", (time.time() - 601,))
        ledger.db.execute("UPDATE message_revisions SET observed_at=?", (time.time() - 601,))
        cloud_policy.capture_history_tx(ledger.db, "synthetic-ack", time.time())
    _use_real_cloud_accounting(monkeypatch)
    monkeypatch.setattr(cloud_policy, 'block_reason', REAL_BLOCK_REASON)
    monkeypatch.setattr(worker.cloud_backlog, "request_slot", lambda *_a: nullcontext(True))
    monkeypatch.setattr(worker.cloud_backlog, "owner_alive", lambda: True)
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: None)
    posts, local = [], []

    def request(self, method, body, timeout, **kwargs):
        posts.append(body)
        return CREDIT_400

    monkeypatch.setattr(AnthropicClient, 'request', request)

    def infer(_body, *, deadline, provider=None, **_kwargs):
        if provider is not None:
            provider('synthetic prompt', deadline=deadline, max_tokens=100)
            pytest.fail('a payment stop never answers')
        local.append(True)
        return {'symptoms': []}

    monkeypatch.setattr(worker, 'llm_extract', infer)
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', worker.llm_extract)
    return posts, local


def _payment_stopped_row(ledger, monkeypatch, first_lane):
    """The row's one cloud send met an exhausted credit balance in a pass where the local model
    could not answer (its breaker open, or the cloud-only lane): one reservation, its unbilled
    payment stop, and the cloud circuit latched for a person."""
    posts, local = _wire(ledger, monkeypatch)
    _local_breaker(monkeypatch, 60 if first_lane == 'local_breaker_open' else 0)
    with legacy_cloud_routes():
        first = worker.run_pending(ledger, limit=1, budget_s=180, cloud_only=first_lane == 'cloud_only')
    assert first['done'] == 0 and len(posts) == 1 and not local, first
    reservation, = [json.loads(row['meta']) for row in ledger.artifacts('cloud_usage_reserve')]
    result, = [json.loads(row['meta']) for row in ledger.artifacts('cloud_usage_result')]
    assert result['reservation_id'] == reservation['reservation_id']
    assert (result['http_class'], result['error_kind'], result['usage'], result['anthropic_400_diagnostic']) == (
        'http_400', 'payment_required', None, 'credit_balance')
    assert cloud_usage_accounting._confirmed_anthropic_payment(result, result['model'])
    circuit = cloud_circuit._circuit_state(ledger, kind='cloud_circuit')
    if circuit['failure_class'] != 'payment_required':
        cloud_circuit.record_circuit_result(ledger, AnthropicError('payment_required'), kind='cloud_circuit')
        circuit = cloud_circuit._circuit_state(ledger, kind='cloud_circuit')
    assert circuit['failure_class'] == 'payment_required' and circuit['open_until'] >= 1e29, circuit
    assert not ledger.artifacts('cloud_usage_disposition')
    _local_breaker(monkeypatch, 0)
    return posts, local


@pytest.mark.parametrize('first_lane', ['local_breaker_open', 'cloud_only'])
def test_payment_stopped_row_is_answered_locally(routed, monkeypatch, first_lane):
    ledger = routed[0]
    posts, local = _payment_stopped_row(ledger, monkeypatch, first_lane)
    real, reports = time.time, []
    if first_lane == 'cloud_only':
        for minutes in (2, 4, 6):   # the cloud-only lane keeps ticking while the circuit is latched
            monkeypatch.setattr(time, 'time', lambda minutes=minutes: real() + minutes * 60)
            with legacy_cloud_routes():
                worker.run_pending(ledger, limit=1, budget_s=180, cloud_only=True)
        assert not ledger.db.execute("SELECT 1 FROM fetch_jobs WHERE kind='extract_claim'").fetchall()
    for minutes in (7, 8, 9):   # local passes just past the row's retry backoff
        monkeypatch.setattr(time, 'time', lambda minutes=minutes: real() + minutes * 60)
        with legacy_cloud_routes():
            report = worker.run_pending(ledger, limit=1, budget_s=180)
        reports.append({key: report.get(key) for key in ('done', 'failed', 'selected', 'deferred', 'defer_reasons')})
        if local:
            break
    # The credit stop left nothing paid to wait for: the local model answers the row.
    assert local and _current_artifacts(ledger), reports
    assert not any(json.loads(row['meta']).get('error') for row in _current_artifacts(ledger)), reports
    # No new cloud send and no new reservation while the account is stopped.
    assert len(posts) == 1 and len(ledger.artifacts('cloud_usage_reserve')) == 1


"""The Anthropic account runs out of credit: a semantic member whose only cloud request was
refused for payment is answered by the local model instead of waiting for a person.

Synthetic fixtures and temp DB only; the provider's HTTP boundary is stubbed."""
import json
import time

import pytest

import anthropic_client
import cloud_usage_accounting
import semantic_circuit
import semantic_runtime as runtime
import semantic_transport as transport
from anthropic_client import AnthropicError
from semantic_cloud_testkit import cloud as cloud, direct, rows
from test_cloud_response_recovery import legacy_cloud_routes
from test_semantic_cloud import _member_targets

PROMPT = 'synthetic member prompt'
LOCAL_ANSWER = '{"facts": []}'
CREDIT_400 = (400, {}, json.dumps({'type': 'error', 'error': {
    'type': 'invalid_request_error',
    'message': anthropic_client.CREDIT_BALANCE_400_PREFIX + ' (synthetic).'}}).encode())


def _chat(led, cfg, job, local_fallback):
    with transport.inference_targets('synthetic-gen'):
        with transport.backlog_inference(led, cfg, job, time.monotonic() + 120, lambda: True, direct,
                                         local_fallback=local_fallback) as chat:
            transport.set_inference_target(2)
            return chat(PROMPT)


def _circuit(led):
    return semantic_circuit._circuit_state(led, kind='cloud_circuit')


def _credit_exhausted(led, monkeypatch):
    calls = []

    def request(self, method, body, timeout, **kw):
        calls.append(body)
        return CREDIT_400

    monkeypatch.setattr(anthropic_client.AnthropicClient, 'request', request)
    return calls


def _payment_stopped_member(led, cfg, job, monkeypatch):
    """The member's one cloud send (the cloud-only worker, no local lane) met an exhausted
    credit balance: exactly one reservation, its unbilled payment stop, a latched circuit."""
    _member_targets(led, job)
    calls = _credit_exhausted(led, monkeypatch)
    try:
        with legacy_cloud_routes():
            first = ('returned', _chat(led, cfg, job, None))
    except Exception as error:   # the outcome is reported, the rows below are the precondition
        first = ('raised', type(error).__name__, str(error))
    assert len(calls) == 1, first
    reservation, = [json.loads(row['meta']) for row in rows(led, 'cloud_usage_reserve')]
    result, = [json.loads(row['meta']) for row in rows(led, 'cloud_usage_result')]
    assert result['reservation_id'] == reservation['reservation_id']
    assert (result['http_class'], result['error_kind'], result['usage'], result['anthropic_400_diagnostic']) == (
        'http_400', 'payment_required', None, 'credit_balance')
    assert cloud_usage_accounting._confirmed_anthropic_payment(result, result['model'])
    if _circuit(led)['failure_class'] != 'payment_required':
        semantic_circuit.record_circuit_result(led, AnthropicError('payment_required'), kind='cloud_circuit')
    circuit = _circuit(led)
    assert circuit['failure_class'] == 'payment_required' and circuit['open_until'] >= 1e29, circuit
    assert not rows(led, 'cloud_usage_disposition')
    return calls, first


def test_payment_stopped_member_is_answered_locally(cloud, monkeypatch):
    led, cfg, job, _ = cloud
    calls, first = _payment_stopped_member(led, cfg, job, monkeypatch)
    local = []

    def fallback(prompt, timeout=None):
        local.append(prompt)
        return LOCAL_ANSWER

    try:
        with legacy_cloud_routes():
            answer = _chat(led, cfg, job, fallback)
    except runtime.LLMNotSent as error:
        pytest.fail(repr((str(error), {name: getattr(error, name, None) for name in (
            'unsent', 'worker_wait', 'parked', 'settled_repeat')}, 'first:', repr(first))))
    # The credit stop left nothing paid to wait for: the local model answers the member.
    assert answer == LOCAL_ANSWER and local == [PROMPT]
    # No new cloud send and no new reservation while the account is stopped.
    assert len(calls) == 1 and len(rows(led, 'cloud_usage_reserve')) == 1


def test_credit_stop_parks_the_cloud_only_workers(cloud, monkeypatch):
    """The credit 400 latches the cloud circuit by itself: the cloud-only backlog workers wait
    (or retire) instead of selecting members every minute only to hand each one over."""
    import cloud_backlog_pool
    import cloud_inference
    import cloud_policy
    import mcs_util
    led, cfg, job, _ = cloud
    _member_targets(led, job)
    calls = _credit_exhausted(led, monkeypatch)
    with legacy_cloud_routes():
        assert _chat(led, cfg, job, None) is None   # the cloud-only lane answered nothing
    assert len(calls) == 1
    circuit = _circuit(led)
    assert circuit['failure_class'] == 'payment_required' and circuit['open_until'] >= 1e29, circuit
    with legacy_cloud_routes():
        settings = cloud_inference.resolve_cloud_settings(cfg)
        assert cloud_policy.global_block_reason(led, model=settings['model']) == 'payment_required'
        assert cloud_backlog_pool._backlog_admission(
            mcs_util.HOME, cfg, settings, led, 'semantic_backlog')[1] == 'payment_required'
        assert not cloud_backlog_pool.backlog_admits(mcs_util.HOME, cfg, settings, led)


PLAIN_400 = (400, {}, json.dumps({'type': 'error', 'error': {
    'type': 'invalid_request_error', 'message': 'synthetic request error'}}).encode())
SERVER_500 = (500, {}, json.dumps({'type': 'error', 'error': {'type': 'api_error'}}).encode())


def _stopped_after(led, cfg, job, monkeypatch, response):
    """The member's one cloud send got ``response``; the account stop latched afterwards."""
    _member_targets(led, job)
    calls = []

    def request(self, method, body, timeout, **kw):
        calls.append(body)
        return response

    monkeypatch.setattr(anthropic_client.AnthropicClient, 'request', request)
    try:
        with legacy_cloud_routes():
            _chat(led, cfg, job, None)
    except Exception:   # the outcome is reported by the rows below
        pass
    assert calls and rows(led, 'cloud_usage_result')
    semantic_circuit.record_circuit_result(led, AnthropicError('payment_required'), kind='cloud_circuit')
    assert _circuit(led)['failure_class'] == 'payment_required'
    return calls


def _local_lane(led, cfg, job):
    local = []

    def fallback(prompt, timeout=None):
        local.append(prompt)
        return LOCAL_ANSWER

    with legacy_cloud_routes():
        return _chat(led, cfg, job, fallback), local


def test_unanswered_request_is_released_to_local_during_an_account_stop(cloud, monkeypatch):
    """A request the provider refused with a 400 and no usage (recorded before the credit 400
    was recognised) answered nothing: during the account stop local work replaces it."""
    led, cfg, job, _ = cloud
    calls = _stopped_after(led, cfg, job, monkeypatch, PLAIN_400)
    result, = [json.loads(row['meta']) for row in rows(led, 'cloud_usage_result')]
    assert (result['http_class'], result['usage']) == ('http_400', None)
    answer, local = _local_lane(led, cfg, job)
    assert answer == LOCAL_ANSWER and local == [PROMPT]
    assert len(calls) == 1 and len(rows(led, 'cloud_usage_reserve')) == 1
    assert [json.loads(row['meta'])['disposition'] for row in rows(led, 'cloud_usage_disposition')] == [
        'superseded_local']


def test_possibly_billed_request_stays_held_during_an_account_stop(cloud, monkeypatch):
    """A server error may have run the request and been billed: it stays held, not replaced."""
    led, cfg, job, _ = cloud
    calls = _stopped_after(led, cfg, job, monkeypatch, SERVER_500)
    sent = len(calls)
    assert {(json.loads(row['meta'])['http_class'], json.loads(row['meta'])['usage'])
            for row in rows(led, 'cloud_usage_result')} == {('http_500', None)}
    with pytest.raises(runtime.LLMNotSent):
        _local_lane(led, cfg, job)
    assert len(calls) == sent and not rows(led, 'cloud_usage_disposition')

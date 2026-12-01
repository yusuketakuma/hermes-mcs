"""Synthetic overlapping cloud accounting and circuit recovery."""
from contextlib import closing
import time

import pytest

import cloud_policy
import cloud_usage_record
import openai_client
from anthropic_client import AnthropicClient, AnthropicError, MODEL
from ledger import Ledger
from test_cloud_response_recovery import legacy_cloud_routes
import semantic_circuit


def _reserve(ledger, unit_key='synthetic'):
    cfg = {'cloud_llm': {'mode': 'on', 'project_ids': [1]}}
    return cloud_policy.usage_reserver(ledger, cfg, route='reextract', project_id=1, unit_key=unit_key)(
        AnthropicClient('synthetic').body(unit_key, 100, None), 2)


def _open(ledger, now):
    error = AnthropicError('rate_limited', retryable=True, status=429)
    for _ in range(6):
        semantic_circuit.record_circuit_result(ledger, error, now=now, kind='cloud_circuit')


def test_late_success_is_saved_without_reopening_cloud_sends(tmp_path, monkeypatch):
    clock = [time.time()]
    monkeypatch.setattr(semantic_circuit, '_circuit_now', lambda value: clock[0] if value is None else value)
    monkeypatch.setattr(cloud_policy, 'pricing_valid', lambda *args, **kwargs: True)
    with closing(Ledger(str(tmp_path / 'ledger.db'))) as owner, closing(Ledger(str(tmp_path / 'ledger.db'))) as other:
        # Reservation mechanics exercise the retired route's accounting lane.
        with legacy_cloud_routes():
            reservation = _reserve(owner)
            _open(owner, clock[0])
            cloud_usage_record.record_result(other, reservation, {
                'model': MODEL, 'request_fp': reservation['request_fp'],
                'usage': {'input_tokens': 10, 'output_tokens': 2},
                'http_class': 'http_200', 'request_id': None, 'error_kind': None})
            assert len(owner.artifacts('cloud_usage_result')) == 1
            assert semantic_circuit.circuit_open(owner, now=clock[0], kind='cloud_circuit')
            for model in (MODEL, openai_client.MODEL):
                assert cloud_policy.global_block_reason(owner, model=model) == 'http_429'
            with pytest.raises(AnthropicError, match='budget_exceeded'):
                _reserve(owner, 'synthetic-while-open')
            assert len(owner.artifacts('cloud_usage_reserve')) == 1
            clock[0] += semantic_circuit._CIRCUIT_COOLDOWN_SECONDS
            assert cloud_policy.global_block_reason(owner, model=MODEL) is None
            with pytest.raises(AnthropicError, match='budget_exceeded'):
                _reserve(owner)
            assert _reserve(owner, 'synthetic-after-cooldown')


def test_cloud_explicit_reset_and_expired_success_still_close_circuit(tmp_path):
    with closing(Ledger(str(tmp_path / 'ledger.db'))) as ledger:
        _open(ledger, 1000)
        assert not semantic_circuit.record_circuit_result(ledger, None, now=1001, kind='cloud_circuit', reset=True)
        assert not semantic_circuit.circuit_open(ledger, now=1001, kind='cloud_circuit')
        _open(ledger, 2000)
        assert not semantic_circuit.record_circuit_result(ledger, None, now=2300, kind='cloud_circuit')
        assert not semantic_circuit.circuit_open(ledger, now=2300, kind='cloud_circuit')


def test_jev_success_keeps_existing_reset_behavior(tmp_path):
    with closing(Ledger(str(tmp_path / 'ledger.db'))) as ledger:
        error = AnthropicError('rate_limited', retryable=True, status=429)
        for _ in range(6):
            semantic_circuit.record_circuit_result(ledger, error, now=1000)
        assert not semantic_circuit.record_circuit_result(ledger, None, now=1001)
        assert not semantic_circuit.circuit_open(ledger, now=1001)


@pytest.mark.parametrize('content', [
    '{"consecutive_failures":0,"open_until":0,"failure_class":null,"failure_class":"auth_error"}',
    '{"consecutive_failures":0,"open_until":0,"failure_class":null,"other":NaN}',
    '{"consecutive_failures":3,"open_until":0,"failure_class":"auth_error"}',
    '{"consecutive_failures":3,"open_until":500,"failure_class":"payment_required"}',
])
def test_malformed_cloud_record_stays_held_until_explicit_reset(tmp_path, content):
    with closing(Ledger(str(tmp_path / 'ledger.db'))) as ledger:
        ledger.artifact_add('cloud_circuit', content)
        assert semantic_circuit._circuit_state(ledger, now=1000, kind='cloud_circuit')['failure_class'] == 'pricing_unverified'
        assert semantic_circuit.record_circuit_result(ledger, None, now=1000, kind='cloud_circuit')
        assert semantic_circuit.circuit_open(ledger, now=1000, kind='cloud_circuit')
        assert not semantic_circuit.record_circuit_result(ledger, None, now=1000, kind='cloud_circuit', reset=True)


def test_jev_duplicate_keys_fail_closed_for_the_bounded_cooldown(tmp_path):
    with closing(Ledger(str(tmp_path / 'ledger.db'))) as ledger:
        ledger.artifact_add(semantic_circuit._CIRCUIT_ARTIFACT_KIND,
                            '{"consecutive_failures":1,"consecutive_failures":0,"open_until":0,"failure_class":null}')
        state = semantic_circuit._circuit_state(ledger, now=1000)
        assert state['failure_class'] == 'malformed'
        assert semantic_circuit.circuit_open(ledger, now=state['open_until'] - 1)
        assert not semantic_circuit.circuit_open(ledger, now=state['open_until'] + 1)


def test_cloud_failure_class_change_keeps_the_consecutive_count(tmp_path):
    rate = AnthropicError('rate_limited', retryable=True, status=429)
    server = AnthropicError('transport', retryable=True, status=503)
    with closing(Ledger(str(tmp_path / 'ledger.db'))) as ledger:
        semantic_circuit.record_circuit_result(ledger, rate, now=1000, kind='cloud_circuit')
        semantic_circuit.record_circuit_result(ledger, server, now=1001, kind='cloud_circuit')
        semantic_circuit.record_circuit_result(ledger, rate, now=1002, kind='cloud_circuit')
        semantic_circuit.record_circuit_result(ledger, server, now=1003, kind='cloud_circuit')
        semantic_circuit.record_circuit_result(ledger, rate, now=1004, kind='cloud_circuit')
        assert semantic_circuit.record_circuit_result(ledger, server, now=1005, kind='cloud_circuit')


def test_cloud_refusal_is_a_unit_failure_and_never_opens_the_circuit(tmp_path):
    refusal = AnthropicError('contract_error', 'refusal')
    with closing(Ledger(str(tmp_path / 'ledger.db'))) as ledger:
        for index in range(5):
            assert not semantic_circuit.record_circuit_result(ledger, refusal, now=1000 + index, kind='cloud_circuit')
        assert not semantic_circuit.circuit_open(ledger, now=1010, kind='cloud_circuit')

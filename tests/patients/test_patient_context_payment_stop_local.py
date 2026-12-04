"""The Anthropic account runs out of credit: a patient context unit whose only cloud request
was refused for payment is answered by the local model instead of waiting for a person."""
import json
import uuid

import pytest

import anthropic_client
import anthropic_errors
import cloud_policy
import cloud_usage_accounting
import mcs_requests
import mcs_util
import cloud_circuit
from anthropic_client import AnthropicError
from test_context_cloud_update_identity import cloud as cloud, real_cloud as real_cloud, runtime as runtime
from test_patient_context_cloud_stop_paths import (BODY, _dispositions, _drain, _local_fallback_scans,
                                                   _local_sources, _reservations, _scan_rows, _wire)
from test_patient_context_refresh import seed, step

pytestmark = pytest.mark.usefixtures('audit_before_overview')

CREDIT_400 = (400, {}, json.dumps({'type': 'error', 'error': {
    'type': 'invalid_request_error',
    'message': anthropic_errors.CREDIT_BALANCE_400_PREFIX + ' (synthetic).'}}).encode())


def _circuit(ledger):
    return cloud_circuit._circuit_state(ledger, kind='cloud_circuit')


def _payment_stopped_unit(runtime, cfg, monkeypatch):
    """A fresh source whose one cloud send met an exhausted credit balance while the local
    model had no capacity: the unit holds exactly one reservation, its unbilled payment stop,
    and the cloud circuit is latched for a person."""
    ledger, _, local_calls = runtime
    seed(ledger, body=BODY)
    sent = _wire(monkeypatch, lambda index, payload, limit: CREDIT_400)
    first = step(runtime, cfg=cfg, local_admit=lambda: False)
    assert first['status'] != 'complete' and len(sent) == 1 and not _local_sources(local_calls), first
    reservation, = _reservations(ledger, 'scan:1')
    result, = [json.loads(row['meta']) for row in ledger.artifacts('cloud_usage_result')]
    assert result['reservation_id'] == reservation
    assert (result['http_class'], result['error_kind'], result['usage'], result['anthropic_400_diagnostic']) == (
        'http_400', 'payment_required', None, 'credit_balance')
    assert cloud_usage_accounting._confirmed_anthropic_payment(result, result['model'])
    if _circuit(ledger)['failure_class'] != 'payment_required':
        cloud_circuit.record_circuit_result(ledger, AnthropicError('payment_required'), kind='cloud_circuit')
    circuit = _circuit(ledger)
    assert circuit['failure_class'] == 'payment_required' and circuit['open_until'] >= 1e29, circuit
    assert not _dispositions(ledger)
    return sent


def test_payment_stopped_unit_is_answered_locally(runtime, real_cloud, monkeypatch):
    ledger, clock, local_calls = runtime
    cfg, _ = real_cloud
    sent = _payment_stopped_unit(runtime, cfg, monkeypatch)
    outcomes = []
    for _ in range(4):
        outcomes.append(step(runtime, cfg=cfg))
        clock.wall += 301
        clock.mono += 301
        if _local_sources(local_calls):
            break
    # The credit stop left nothing paid to wait for: the local model answers the source.
    assert _local_sources(local_calls), [(o['status'], o.get('reason'), o.get('cloud_refusal')) for o in outcomes]
    assert _local_sources(local_calls)[0] == sent[0]
    # No new cloud send and no new reservation while the account is stopped.
    assert len(sent) == 1 and len(_reservations(ledger)) == 1



def _human_resume(ledger, monkeypatch, tmp_path):
    """``mcs cloud-llm resume`` confirmed by a person: the receipted control command."""
    monkeypatch.setattr(cloud_policy, 'selected_key', lambda *args, **kwargs: 'synthetic')
    monkeypatch.setattr(mcs_util, 'HOME', str(tmp_path))
    (tmp_path / 'config.json').write_text(json.dumps({
        'mcs_login_id': 'synthetic', 'notify_target': 'synthetic',
        'cloud_llm': {'mode': 'on', 'project_ids': [1], 'provider': 'anthropic'}}))
    receipt = mcs_requests.apply_command(ledger, {
        'version': 1, 'cmd': 'ops.cloud_resume', 'command_id': str(uuid.uuid4()),
        'actor': 'synthetic human', 'human_confirmed': True, 'project_id': None,
        'reason': 'synthetic credit added'})
    assert receipt['outcome'] == 'applied', receipt
    assert _circuit(ledger)['failure_class'] is None


def test_resume_after_local_takeover_neither_resends_nor_adopts(runtime, real_cloud, monkeypatch, tmp_path):
    ledger, clock, local_calls = runtime
    cfg, _ = real_cloud
    sent = _payment_stopped_unit(runtime, cfg, monkeypatch)
    _drain(runtime, cfg, limit=6, until=lambda outcome: bool(_local_fallback_scans(ledger)))
    taken_over = _local_sources(local_calls)
    assert taken_over == [sent[0]]
    _human_resume(ledger, monkeypatch, tmp_path)
    # Credit is back and the cloud answers again; the source was already answered locally.
    resumed = _wire(monkeypatch, lambda index, payload, limit: None)
    _drain(runtime, cfg)
    assert not [payload for payload in resumed if 'source' in payload]
    assert len(_reservations(ledger, 'scan:1')) == 1
    live = [(content, meta) for content, meta in _scan_rows(ledger) if not meta.get('invalidated')]
    assert live and all(meta.get('local_fallback') is True and not meta.get('provider') for _, meta in live)
    assert _local_sources(local_calls)[:len(taken_over)] == taken_over


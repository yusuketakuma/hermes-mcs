"""The real patient worker reaches recovery before its provider request budget."""
import extract_llm_context
import extract_llm_prepare
import extract_llm_provider
import extract_llm_qc
import extract_llm_resident
import extract_llm_runner
import extract_llm_selection
import extract_llm_source_contract
import extract_llm_store

import patient_context_quality_controller
import patient_context_refresh_sources
import patient_context_refresh_state
from contextlib import nullcontext
import json
import time

import pytest

import anthropic_client
import cloud_backlog
import cloud_inference
import cloud_policy
import extract_llm
from test_patient_context_refresh import CFG, runtime, seed, step

from test_cloud_entry_recovery import unrelated_reservation

from test_anthropic_context_refresh import CFG as CLOUD_CFG, cloud as partial_cloud, step as cloud_step

__all__ = ['runtime', 'partial_cloud']


@pytest.mark.parametrize('barrier', ['budget', 'circuit'])
@pytest.mark.parametrize('prior', ['saved', 'unknown', 'fresh'])
def test_patient_resident_next_pass_checks_old_input(runtime, monkeypatch, prior, barrier):
    ledger, clock, local = runtime
    seed(ledger, body='完全合成の住環境の記録。')
    clock.mono = time.monotonic()
    cfg = {**CFG, 'cloud_llm': {'mode': 'on', 'provider': 'anthropic', 'project_ids': [1],
                               'routes': ['patient_context']}}
    monkeypatch.setattr(extract_llm, 'load_config', lambda: cfg)
    monkeypatch.setattr(extract_llm_context, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', extract_llm.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: cfg)
    monkeypatch.setattr(cloud_policy, 'selected_key', lambda *a: 'synthetic-key')
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *a: 'synthetic-key')
    monkeypatch.setattr(cloud_policy, 'pricing_valid', lambda *a, **kw: True)
    monkeypatch.setattr(cloud_inference.writer_lock, 'updater_state', lambda: (False, 1))
    monkeypatch.setattr(extract_llm, '_WRITER_STATE', (False, 1))
    monkeypatch.setattr(extract_llm_runner, '_WRITER_STATE', extract_llm._WRITER_STATE)
    monkeypatch.setattr(extract_llm_source_contract, '_WRITER_STATE', extract_llm._WRITER_STATE)
    monkeypatch.setattr(extract_llm.extract, '_WRITER_STATE', (False, 1))
    monkeypatch.setattr(cloud_backlog, 'owner_alive', lambda: True)
    monkeypatch.setattr(cloud_backlog, 'request_slot', lambda *a: nullcontext(True))
    calls, answers = [], []
    class Interrupted(BaseException):
        pass
    def request(self, method, body, timeout, **kwargs):
        if prior == 'unknown':
            raise Interrupted()
        calls.append(body)
        return 200, {}, json.dumps({'model': body['model'], 'stop_reason': 'end_turn',
            'content': [{'type': 'text', 'text': '{"patient_context":[]}'}],
            'usage': {'input_tokens': 10, 'output_tokens': 2}}).encode()
    monkeypatch.setattr(anthropic_client.AnthropicClient, 'request', request)
    def scan(cfg, source, saved, workday_id, deadline, admit, *, provider=None, local_guard=None, **kwargs):
        # local_guard is the paid-history check the product runs before any local answer (fe132e87)
        answers.append(patient_context_quality_controller._ask(cfg, {'source': 'synthetic resident input'}, deadline, admit,
                                                               provider=provider, local_guard=local_guard))
        # Suspend after accounting before persisting this source's scan cursor.
        raise patient_context_refresh_state.Deferred('synthetic_after_answer')
    monkeypatch.setattr(patient_context_quality_controller, '_scan', scan)
    if prior == 'saved':
        assert step(runtime, cfg=cfg)['status'] == 'deferred'
        assert len(calls) == 1
    elif prior == 'unknown':
        with pytest.raises(Interrupted):
            step(runtime, cfg=cfg)
    if prior == 'fresh':
        unrelated_reservation(ledger, cfg, 'patient_context')
    before = len(calls)
    if barrier == 'budget':
        cfg['cloud_llm']['daily_cost_limit_usd'] = 0
    else:
        monkeypatch.setattr(cloud_policy, 'block_reason', lambda *a, **k: 'circuit_open')
    again = step(runtime, cfg=cfg)
    assert again['status'] == 'deferred' and len(calls) == before
    assert len(ledger.artifacts('cloud_usage_reserve')) == 1
    if prior == 'saved':
        assert answers == [{'patient_context': []}, {'patient_context': []}] and not local
    elif prior == 'unknown':
        assert not answers and not local
    else:
        # A day's cap and a cooling-down circuit are transient: a unit with no cloud work waits
        # for them too instead of being pinned to local (owner decision 2026-11-16).
        assert not local and not answers
        assert again['reason'] == 'patient_context_cloud_deferred:' + (
            'daily_cost_cap' if barrier == 'budget' else 'circuit_open')
        assert again['cloud_refusal'] == again['reason'].partition(':')[2]


def test_send_cap_does_not_reset_a_persisted_cloud_cursor(runtime, partial_cloud, monkeypatch):
    import patient_context_plan as plan
    ledger, _clock, local = runtime
    seed(ledger, body='見出しのない完全合成の居住記録。')
    snapshot = patient_context_refresh_sources._snapshot(ledger.db, 1, CLOUD_CFG)
    meta = {'source_sig': plan.source_signature(snapshot['sources'][0]),
            'contract': snapshot['contract'], 'provider': snapshot['route']['provider'],
            'model': snapshot['route']['provider']['model'], 'provenance': {
                'backend': snapshot['route']['provider']['backend'],
                'model': snapshot['route']['provider']['model'], 'profile': None}}
    with ledger.db:
        patient_context_refresh_state._replace(ledger, patient_context_refresh_state.SCAN, 1,
            {'cursor': 1, 'chunks': 2, 'complete': False, 'facts': []}, meta, 1)
    seen = []
    original = cloud_inference.CloudInferenceUnit
    class Blocked(original):
        def __call__(self, prompt, **kwargs):
            seen.append(prompt)
            assert not self.possibly_sent
            raise cloud_inference.CloudFallback('cloud_send_blocked')
    monkeypatch.setattr(cloud_inference, 'CloudInferenceUnit', Blocked)
    result = cloud_step(runtime)
    assert result['status'] == 'deferred' and result['reason'] == 'patient_context_cloud_budget'
    assert not local and len(seen) == 1
    saved = patient_context_refresh_sources._current_scans(ledger.db, 1, snapshot['sources'], snapshot['route'])[1]
    assert saved['_provider_contract'] == snapshot['route']['provider'] and saved['cursor'] == 1

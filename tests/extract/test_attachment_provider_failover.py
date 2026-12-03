"""A page answered on one cloud provider stays ready whichever provider is chosen later (fully synthetic)."""
import json

import pytest

import attachment_inference as worker
import cloud_policy
import openai_client
import semantic_circuit
from test_attachment_inference import page_store, run
from test_anthropic_runtime import routed
from test_cloud_after_local import local_then_cloud
from test_cloud_response_recovery import legacy_cloud_routes

__all__ = ['page_store', 'routed', 'local_then_cloud']


@pytest.fixture
def two_providers(page_store, monkeypatch):
    ledger, cfg, key, local_calls, anthropic_calls, answers = page_store
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda provider, root=None: 'synthetic-key')
    openai_calls = []

    def request(self, method, body, timeout, **kwargs):
        openai_calls.append(body)
        return 200, {}, json.dumps({'status': 'completed', 'model': body['model'], 'service_tier': 'default',
            'output': [{'type': 'message', 'role': 'assistant', 'content': [
                {'type': 'output_text', 'text': json.dumps(answers['cloud'], ensure_ascii=False)}]}],
            'usage': {'input_tokens': 10, 'output_tokens': 2, 'total_tokens': 12,
                      'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 0}}}).encode()
    monkeypatch.setattr(openai_client.OpenAIClient, 'request', request)
    assert run(ledger, cfg, 'local')['done'] == 1
    cfg['cloud_llm']['mode'] = 'on'
    return ledger, cfg, key, anthropic_calls, openai_calls


def _stop(ledger, provider):
    ledger.db.execute('BEGIN IMMEDIATE')
    with ledger.db:
        semantic_circuit._write_provider_stop_tx(ledger, provider, 'payment_required')


def _resume(ledger):
    ledger.db.execute('BEGIN IMMEDIATE')
    with ledger.db:
        semantic_circuit.reset_cloud_circuits_tx(ledger.db, ('anthropic', 'openai'), 1.0)


def _answered(ledger, cfg, key):
    current = worker.current(ledger.db, 1, key, cfg=cfg)
    assert current['stage'] == 'cloud' and current['ready'] is True
    return current['artifact_id']


def _kept_without_a_send(ledger, cfg, key, artifact_id, calls):
    """The stored answer stays the page's result: no send, no reservation, nothing deferred."""
    sent, reserves = [len(each) for each in calls], len(ledger.artifacts('cloud_usage_reserve'))
    assert _answered(ledger, cfg, key) == artifact_id
    result = run(ledger, cfg, 'cloud')
    assert result['done'] == 0 and result['deferred'] == 0
    assert [len(each) for each in calls] == sent
    assert len(ledger.artifacts('cloud_usage_reserve')) == reserves
    assert _answered(ledger, cfg, key) == artifact_id


def test_a_page_answered_on_the_alternate_stays_ready_after_the_primary_resumes(two_providers):
    ledger, cfg, key, anthropic_calls, openai_calls = two_providers
    cfg['cloud_llm'].update(provider='auto', provider_order=['anthropic', 'openai'])
    _stop(ledger, 'anthropic')
    with legacy_cloud_routes():
        assert run(ledger, cfg, 'cloud')['done'] == 1
        assert len(openai_calls) == 1 and not anthropic_calls
        artifact_id = _answered(ledger, cfg, key)
        _resume(ledger)
        _kept_without_a_send(ledger, cfg, key, artifact_id, [anthropic_calls, openai_calls])
    assert len(openai_calls) == 1 and not anthropic_calls


def test_a_page_answered_before_an_explicit_provider_change_stays_ready(two_providers):
    ledger, cfg, key, anthropic_calls, openai_calls = two_providers
    cfg['cloud_llm']['provider'] = 'anthropic'
    with legacy_cloud_routes():
        assert run(ledger, cfg, 'cloud')['done'] == 1
        assert len(anthropic_calls) == 1 and not openai_calls
        artifact_id = _answered(ledger, cfg, key)
        cfg['cloud_llm']['provider'] = 'openai'
        _kept_without_a_send(ledger, cfg, key, artifact_id, [anthropic_calls, openai_calls])
    assert len(anthropic_calls) == 1 and not openai_calls

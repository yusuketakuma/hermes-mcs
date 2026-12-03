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


def _echo_anthropic_model(monkeypatch, answers, calls):
    from anthropic_client import AnthropicClient

    def request(self, method, body, timeout, **kwargs):
        calls.append(body)
        return 200, {}, json.dumps({'model': body['model'], 'stop_reason': 'end_turn',
            'content': [{'type': 'text', 'text': json.dumps(answers['cloud'], ensure_ascii=False)}],
            'usage': {'input_tokens': 10, 'output_tokens': 2}}).encode()
    monkeypatch.setattr(AnthropicClient, 'request', request)


def _on_anthropic(ledger, cfg):
    cfg['cloud_llm'].update(provider='auto', provider_order=['anthropic', 'openai'])


def _on_the_alternate(ledger, cfg):
    cfg['cloud_llm'].update(provider='auto', provider_order=['anthropic', 'openai'])
    _stop(ledger, 'anthropic')


def _reorder(ledger, cfg):
    cfg['cloud_llm']['provider_order'] = ['openai', 'anthropic']


def _anthropic_profile(ledger, cfg):
    cfg['cloud_llm']['provider_profiles'] = {'anthropic': {'backlog': 'sonnet-high'}}


def _alternate_profile_then_resume(ledger, cfg):
    cfg['cloud_llm']['provider_profiles'] = {'openai': {'backlog': 'sol-medium'}}
    _resume(ledger)


def _explicit_openai(ledger, cfg):
    cfg['cloud_llm']['provider'] = 'openai'


def _back_to_anthropic(ledger, cfg):
    _resume(ledger)
    cfg['cloud_llm']['provider'] = 'anthropic'


# scene: (how the first answer is bought, the change afterwards, who buys again or None when kept)
SCENES = {
    'provider order reversed': (_on_anthropic, _reorder, None),
    'same provider, new profile': (_on_anthropic, _anthropic_profile, 'anthropic'),
    'alternate profile changed, primary back': (_on_the_alternate, _alternate_profile_then_resume, 'anthropic'),
    'stop lifted': (_on_the_alternate, lambda ledger, cfg: _resume(ledger), None),
    'explicit provider changed': (_on_anthropic, _explicit_openai, None),
    'back to the original provider': (_on_the_alternate, _back_to_anthropic, None),
}


@pytest.mark.parametrize('scene', list(SCENES))
def test_a_page_answer_is_current_by_its_providers_contract_alone(two_providers, monkeypatch, scene):
    """Order and failover never make an answer stale; a changed profile of its provider does, and the
    page is then bought again on whichever provider takes new work."""
    ledger, cfg, key, anthropic_calls, openai_calls = two_providers
    answers = {'cloud': {'symptoms': []}}
    _echo_anthropic_model(monkeypatch, answers, anthropic_calls)
    first, change, buyer = SCENES[scene]
    first(ledger, cfg)
    with legacy_cloud_routes():
        assert run(ledger, cfg, 'cloud')['done'] == 1
        artifact_id = _answered(ledger, cfg, key)
        change(ledger, cfg)
        calls = {'anthropic': anthropic_calls, 'openai': openai_calls}
        if buyer is None:
            _kept_without_a_send(ledger, cfg, key, artifact_id, list(calls.values()))
            return
        sent = {name: len(each) for name, each in calls.items()}
        assert worker.current(ledger.db, 1, key, cfg=cfg)['ready'] is False
        result = run(ledger, cfg, 'cloud')
        assert result['done'] == 1 and result['deferred'] == 0
        assert {name: len(each) - sent[name] for name, each in calls.items()} == {
            name: int(name == buyer) for name in calls}
        assert _answered(ledger, cfg, key) > artifact_id


@pytest.mark.parametrize('profile_changed', [False, True])
def test_a_journaled_page_answer_is_used_or_bought_again_after_a_profile_change(
        two_providers, monkeypatch, profile_changed):
    """A paid answer kept in the journal while the writer was busy is recorded, never discarded for
    its contract: the page then uses it, or after its provider's profile changed buys it again."""
    import attachment_ocr
    import attachment_paid_results as journal
    from test_attachment_inference_recovery import _lose_accounting_lock
    ledger, cfg, key, anthropic_calls, openai_calls = two_providers
    _echo_anthropic_model(monkeypatch, {'cloud': {'symptoms': []}}, anthropic_calls)
    _on_anthropic(ledger, cfg)
    unavailable = _lose_accounting_lock(ledger, anthropic_calls, monkeypatch)
    with legacy_cloud_routes():
        assert run(ledger, cfg, 'cloud')['deferred'] == 1
        assert len(journal.pending(attachment_ocr._data_root(ledger))) == 1
        if profile_changed:
            _anthropic_profile(ledger, cfg)
        unavailable[0] = False
        for _ in range(2):
            if run(ledger, cfg, 'cloud')['done']:
                break
        _answered(ledger, cfg, key)
    assert not journal.pending(attachment_ocr._data_root(ledger))
    assert not ledger.artifacts('cloud_usage_disposition')
    assert len(anthropic_calls) == 1 + profile_changed and not openai_calls

"""Cloud recovery preserves verified local scans and the overview retry boundary."""
import json

import pytest

import anthropic_client
import cloud_inference
import cloud_policy
import extract_llm as worker
import extract_llm_prepare
import extract_llm_provider
import mcs_queries
import patient_context_plan as plan
import patient_context_refresh as refresh
import patient_context_refresh_readiness as readiness
import patient_context_refresh_sources as sources
import patient_context_refresh_state as state
from test_context_cloud_update_identity import cloud as cloud, real_cloud as real_cloud, runtime as runtime
from test_patient_context_refresh import document, seed, step

# These tests follow one source through scan, audit and overview in that order.
pytestmark = pytest.mark.usefixtures('audit_before_overview')


_REAL_MODE = extract_llm_provider._cloud_mode
_REAL_SETTINGS = cloud_inference.resolve_cloud_settings


@pytest.mark.parametrize('attempts', [1, 5])
def test_verified_local_scan_does_not_rearm_overview_retry_when_cloud_returns(
        runtime, real_cloud, monkeypatch, attempts):
    led, clock, local_calls = runtime
    cfg, posts = real_cloud
    assert cfg['cloud_llm']['mode'] == 'on'
    assert cfg['cloud_llm']['provider'] == 'anthropic'
    assert cfg['cloud_llm']['project_ids'] == [1]
    configured = json.dumps(cfg, sort_keys=True)
    key = [None]
    monkeypatch.setattr(cloud_policy, 'api_key', lambda *_args: key[0])
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *_args: key[0])
    # The wire fixture pins mode to on. Restore real availability selection so
    # only the credential changes; the configured source contract stays fixed.
    monkeypatch.setattr(worker, '_cloud_mode', _REAL_MODE)
    monkeypatch.setattr(extract_llm_prepare, '_cloud_mode', _REAL_MODE)
    monkeypatch.setattr(cloud_inference, 'resolve_cloud_settings', _REAL_SETTINGS)
    seed(led, body='生活環境: 合成の居住記録。')
    snapshot = sources._snapshot(led.db, 1, cfg, source_keys=[1])
    source, = snapshot['sources']
    known = plan.source_facts(source, source['items'], workday_id='synthetic',
                              discovery='new_report', found_at=clock.wall)
    known_ids = {fact['id'] for fact in known}
    assert known_ids and snapshot['route']['provider']
    assert worker._cloud_mode(led, cfg, 'patient_context', 1) == 'off'

    def known_answer(payload):
        current = next(mcs_queries.patient_context_sources(
            led.db, 1, mid=payload['source_identity']['key'], cfg=cfg))
        assert payload['source_identity']['signature'] == plan.source_signature(current)
        assert payload['source'] == current['body_text']
        items = [{name: item[name] for name in ('category', 'text', 'evidence', 'subject', 'details')
                  if name in item} for item in current['items']]
        assert items
        return {'patient_context': items}

    def local(_owner, prompt, **kwargs):
        assert not led.db.in_transaction
        payload = json.loads(prompt)
        local_calls.append(payload)
        if 'reports' in payload:
            assert payload['reports']
            return {'status': 200, 'finish_reason': 'length', 'text': '{}'}
        return {'status': 200, 'finish_reason': 'stop', 'text': json.dumps(known_answer(payload))}

    def cloud_wire(*args, **kwargs):
        pytest.fail('verified local fallback must not restart cloud inspection')

    monkeypatch.setattr(refresh.local_llm, 'admitted_chat', local)
    monkeypatch.setattr(anthropic_client.AnthropicClient, 'request', cloud_wire)
    for _ in range(60):
        scans = sources._current_scans(led.db, 1, snapshot['sources'], snapshot['route'], cfg=cfg)
        if sources._scan_ready(scans.get(1, {})):
            break
        result = step(runtime, cfg=cfg)
        assert (result['status'] == 'progressed' and result['lane'] in ('B', 'C')
                or (result['status'], result['lane'], result.get('reason'))
                == ('deferred', 'C', 'source_quality_pending')), result
    else:
        pytest.fail('real source scan and quotation audit did not become ready')
    scans = sources._current_scans(led.db, 1, snapshot['sources'], snapshot['route'], cfg=cfg)
    assert sources._scan_ready(scans[1]) and not scans[1].get('_provider_contract')
    assert scans[1]['_source_meta']['local_fallback'] is True
    assert led.synthetic_jev_requests and not posts
    local_chunks = led.artifacts(state.CHUNK, project_id=1)
    assert local_chunks
    for row in local_chunks:
        meta = json.loads(row['meta'])
        assert 'provider' not in meta and meta['contract'] == snapshot['contract']
        assert meta['route_provider'] == snapshot['route']['provider'] and meta['provenance']['backend'] == 'local'

    for index in range(attempts):
        if index:
            clock.wall = document(led, state.PROGRESS)['next_try'] + 1
        result = step(runtime, cfg=cfg)
        assert (result['status'], result['lane'], result['reason']) == ('failed', 'A', 'patient_context_length_stop')
        assert document(led, state.PROGRESS)['attempts'] == index + 1
        assert document(led, state.PROGRESS)['failure_breakdown'] == {'length_stop': index + 1}
    before = document(led, state.PROGRESS)
    assert before['source_scope'] == [1] and before['source_sig'] == snapshot['source_sig']
    assert before['next_try'] > clock.wall and before['failure'] == 'patient_context_length_stop'
    assert sum('reports' in payload for payload in local_calls) == attempts
    assert not posts and document(led) is None

    key[0] = 'synthetic-key'
    assert worker._cloud_mode(led, cfg, 'patient_context', 1) == 'on'
    selected, progress, pending = readiness._pending(
        led.db, 1, cfg, now=clock.wall, cloud_scan=True, source_keys=[1])
    assert selected['source_sig'] == snapshot['source_sig'] and selected['contract'] == snapshot['contract']
    assert not pending['A'] and not pending['B'] and progress['attempts'] == attempts
    result = step(runtime, cfg=cfg, local_admit=lambda: False)
    assert result['status'] == 'deferred' and result['done'] == 0
    assert len(posts) == len(led.artifacts('cloud_usage_reserve')) == len(led.artifacts('cloud_usage_result')) == 0
    scan = document(led, state.SCAN)
    assert scan['complete'] and scan['facts']
    assert {fact['id'] for fact in scan['facts']} == known_ids
    assert all(fact['discovery'] == 'new_report' for fact in scan['facts'])
    after = document(led, state.PROGRESS)
    retry_fields = ('attempts', 'next_try', 'failure', 'checks', 'source_scope', 'source_sig')
    assert {name: after[name] for name in retry_fields} == {name: before[name] for name in retry_fields}
    assert sources._snapshot(led.db, 1, cfg, source_keys=[1])['source_sig'] == snapshot['source_sig']
    assert json.dumps(cfg, sort_keys=True) == configured and not led.db.in_transaction

def test_lane_b_scan_failure_breakdown_counts_and_clears(runtime, real_cloud, monkeypatch):
    """A lane B scan failure records failure_breakdown on the scan row beside
    attempts; a later success replaces the row without the breakdown."""
    led, clock, local_calls = runtime
    cfg, posts = real_cloud
    monkeypatch.setattr(cloud_policy, 'api_key', lambda *_args: None)
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *_args: None)
    monkeypatch.setattr(worker, '_cloud_mode', _REAL_MODE)
    monkeypatch.setattr(extract_llm_prepare, '_cloud_mode', _REAL_MODE)
    monkeypatch.setattr(cloud_inference, 'resolve_cloud_settings', _REAL_SETTINGS)
    seed(led, body='生活環境: 合成の居住記録。')
    assert worker._cloud_mode(led, cfg, 'patient_context', 1) == 'off'
    failing = [True]

    def local(_owner, prompt, **kwargs):
        payload = json.loads(prompt)
        local_calls.append(payload)
        if 'reports' in payload or not failing[0]:
            return {'status': 200, 'finish_reason': 'stop',
                    'text': json.dumps({'patient_context': [
                        {'category': 'living', 'text': '合成の居住記録。',
                         'evidence': '生活環境: 合成の居住記録。'}]})}
        return {'status': 200, 'finish_reason': 'length', 'text': '{}'}

    monkeypatch.setattr(refresh.local_llm, 'admitted_chat', local)
    result = step(runtime, cfg=cfg)
    assert (result['status'], result['lane']) == ('failed', 'B'), result
    assert result['reason'] == 'patient_context_length_stop', result
    snapshot = sources._snapshot(led.db, 1, cfg, source_keys=[1])
    scans = sources._current_scans(led.db, 1, snapshot['sources'], snapshot['route'], cfg=cfg)
    row = scans[1]
    assert row['failure'] == 'patient_context_length_stop' and row['attempts'] == 1
    assert row['failure_breakdown'] == {'length_stop': 1}
    clock.wall = row['next_try'] + 1
    result = step(runtime, cfg=cfg)
    assert (result['status'], result['lane']) == ('failed', 'B'), result
    scans = sources._current_scans(led.db, 1, snapshot['sources'], snapshot['route'], cfg=cfg)
    row = scans[1]
    assert row['attempts'] == 2 and row['failure_breakdown'] == {'length_stop': 2}
    failing[0] = False
    clock.wall = row['next_try'] + 1
    for _ in range(40):
        scans = sources._current_scans(led.db, 1, snapshot['sources'], snapshot['route'], cfg=cfg)
        if sources._scan_ready(scans.get(1, {})):
            break
        step(runtime, cfg=cfg)
    scans = sources._current_scans(led.db, 1, snapshot['sources'], snapshot['route'], cfg=cfg)
    assert not scans[1].get('failure_breakdown') and not scans[1].get('failure')


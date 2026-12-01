"""Synthetic regression cases for patient-context scheduling and source completeness."""
import extract_llm_carry
import extract_llm_context
import extract_llm_errors
import extract_llm_prepare
import extract_llm_provider
import extract_llm_qc
import extract_llm_resident
import extract_llm_runner
import extract_llm_selection
import extract_llm_source_contract
import extract_llm_store

import patient_context_quality_controller
import patient_context_quality_receipts
import patient_context_refresh_sources
import patient_context_refresh_state
import json
import time

import pytest

import extract_llm as worker
import cloud_inference
import cloud_profile_contract
import initial_import_state
from test_patient_context_refresh import CFG, document, finish, runtime, seed, step
from common_testkit import follow_cloud_mode

__all__ = ['runtime']


@pytest.fixture
def cloud_schedule(runtime, monkeypatch):
    led, _, _ = runtime
    cfg = {**CFG, 'cloud_llm': {'mode': 'on', 'project_ids': [1, 2], 'routes': ['patient_context']}}
    monkeypatch.setattr(worker, '_cloud_mode', lambda *_: 'on')
    follow_cloud_mode(monkeypatch, worker)
    monkeypatch.setattr(extract_llm_prepare, '_cloud_mode', worker._cloud_mode)
    class Cloud:
        def __init__(self, ledger, config, **kwargs):
            assert ledger is led
            route = kwargs.get('route') or 'patient_context'
            purpose = 'patient_context' if route == 'patient_context' else 'backlog'
            resolved, errors = cloud_profile_contract.resolve_profile(
                config, route=route, purpose=purpose, root=worker.HOME)
            assert not errors and resolved is not None
            selection = kwargs.get('selection')
            if selection is not None:
                assert dict(selection) == dict(resolved)
            self.contract = cloud_inference.cloud_provider_contract(
                config, route=route, purpose=purpose, selection=resolved)
            self.model = resolved['model']
            self.possibly_sent = False
        def __call__(self, prompt, **kwargs):
            assert not led.db.in_transaction
            payload = json.loads(prompt)
            if 'reports' in payload:
                result = {'fact_ids': [item['id'] for item in payload['reports'][:12]]}
            else:
                source = payload['source']
                result = {'patient_context': [{'category': 'living', 'text': source,
                    'evidence': source, 'subject': 'unspecified', 'details': []}]}
            return {'status': 200, 'finish_reason': 'stop', 'text': json.dumps(result)}
        def commit_guard(self):
            return None
        def discard(self):
            return None
    monkeypatch.setattr(cloud_inference, 'CloudInferenceUnit', Cloud)
    # The stub unit performs no reservation accounting, so paid-origin receipts
    # cannot exist; the financial guard is covered by the real-cloud fixtures.
    monkeypatch.setattr(patient_context_refresh_sources, 'guard_cloud_sources', lambda *_a, **_kw: None)
    return runtime, cfg


def test_cloud_draft_reads_scanned_sources_before_their_audits(cloud_schedule, monkeypatch):
    rt, cfg = cloud_schedule
    led, clock, _ = rt
    import semantic_jev
    import semantic_runtime

    cfg = {**cfg, 'semantic': {**CFG['semantic'], 'project_ids': [1, 2], 'daily_request_budget': 3000}}
    clock.mono = time.monotonic()
    monkeypatch.setattr(worker, 'load_config', lambda: cfg)
    monkeypatch.setattr(extract_llm_context, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', worker.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: cfg)
    monkeypatch.setattr(worker, '_writer_current', lambda **_kwargs: True)
    monkeypatch.setattr(extract_llm_carry, '_writer_current', worker._writer_current)
    monkeypatch.setattr(extract_llm_errors, '_writer_current', worker._writer_current)
    monkeypatch.setattr(extract_llm_resident, '_writer_current', worker._writer_current)
    monkeypatch.setattr(extract_llm_runner, '_writer_current', worker._writer_current)
    monkeypatch.setattr(extract_llm_selection, '_writer_current', worker._writer_current)
    monkeypatch.setattr(extract_llm_source_contract, '_writer_current', worker._writer_current)
    monkeypatch.setattr(semantic_jev, 'api_key', lambda *_: 'synthetic-jev-key')
    monkeypatch.setattr(worker.cloud_policy, 'api_key', lambda *_: 'synthetic-anthropic-key')
    real_client = semantic_jev.JevClient
    requests = []
    def post(body, timeout):
        assert timeout > 0 and not led.db.in_transaction
        requests.append(body)
        answers = {}
        for qid, question in body['questions'].items():
            choices = question['criteria']
            choice = 'supports' if 'supports' in choices else 'complete'
            answers[qid] = {'type': 'choice', 'choice': choice, 'confidence': 1.0,
                            'probabilities': {key: float(key == choice) for key in choices}}
        return 200, {}, json.dumps({'model': semantic_jev.JEV_MODEL, 'answers': answers,
                                    'usage': {'input_tokens': 1, 'output_tokens': 1}}).encode()
    monkeypatch.setattr(semantic_jev, 'JevClient', lambda **kwargs: real_client(post_fn=post, **kwargs))
    seed(led, mid=1, body='生活環境: 合成の記録一。')
    seed(led, mid=2, body='生活環境: 合成の記録二。')
    led.db.execute("UPDATE patients SET fetch_state='complete',fetch_reason=NULL,history_floor=-1 WHERE project_id=1")
    led.db.commit()
    quality_inputs = []
    original_quality = patient_context_quality_controller._quality_step
    def quality(_ledger, pid, _cfg, workday_id, doc, deadline, admit, **kwargs):
        if kwargs.get('source') is not None:
            return original_quality(_ledger, pid, _cfg, workday_id, doc, deadline, admit, **kwargs)
        scope = kwargs['base_meta']['source_scope']
        snapshot = patient_context_refresh_sources._snapshot(led.db, pid, cfg, source_keys=scope)
        scans = patient_context_refresh_sources._current_scans(led.db, pid, snapshot['sources'], snapshot['route'], cfg=cfg)
        quality_inputs.append((scope, {mid: (scans.get(mid, {}).get('complete'), scans.get(mid, {}).get('audited'))
                                      for mid in scope}, snapshot['source_coverage']))
        return 'pending', None
    monkeypatch.setattr(patient_context_quality_controller, '_quality_step', quality)
    lanes = []
    for _ in range(40):
        result = step(rt, cfg=cfg)
        if result.get('lane'):
            lanes.append(result['lane'])
        if quality_inputs:
            break
    assert quality_inputs, 'finite source work must reach quality evaluation'
    # The overview reads both scanned sources while their audits are still due.
    assert quality_inputs[0][0] == [1, 2]
    assert quality_inputs[0][1] == {1: (True, False), 2: (True, False)}
    assert quality_inputs[0][2]['unreflected'] == 0
    assert lanes.count('B') == 2 and 'A' in lanes
    # The audits still run afterwards, once per source.
    for _ in range(40):
        result = step(rt, cfg=cfg)
        if result.get('lane'):
            lanes.append(result['lane'])
        scans = [json.loads(row['content']) for row in led.artifacts(patient_context_refresh_state.SCAN, project_id=1)]
        if len(scans) == 2 and all(scan.get('audited') for scan in scans):
            break
    assert lanes.count('C') >= 2
    assert [request['state']['target']['id'] for request in requests].count('source_facts') == 2
    assert [request['state']['target']['id'] for request in requests].count('source_coverage') == 2
    assert len(requests) == 4
    scan_docs = [json.loads(row['content']) for row in led.artifacts(patient_context_refresh_state.SCAN, project_id=1)]
    audit_keys = {scan['source_quality_audit_key'] for scan in scan_docs}
    assert len(audit_keys) == 2 and all(scan['audited'] for scan in scan_docs)
    usage = [json.loads(row['meta']) for row in led.artifacts('semantic_usage', project_id=1)]
    assert len(usage) == 4 and all(meta['operation'] == 'patient_source_quality' for meta in usage)
    assert {meta['quality_request']['audit_key'] for meta in usage} == audit_keys
    assert all(semantic_runtime.patient_summary_usage_resolved(led.db, 1, meta) for meta in usage)
    assert not led.artifacts(patient_context_refresh_state.QUALITY_PASS, project_id=1)


@pytest.mark.parametrize('fact_source,canonical,allowed', [
    ('legacy', False, True), ('shadow', False, True),
    ('legacy', True, False), ('shadow', True, False),
    ('canonical', True, True), ('canonical', False, False),
])
def test_quality_scope_tracks_actual_fact_provenance_without_notification_enforce(runtime, monkeypatch, fact_source, canonical, allowed):
    import semantic_policy
    led, _, _ = runtime
    seed(led)
    policy = {'mode': 'assist', 'project_ids': [1], 'fact_source': fact_source}
    monkeypatch.setattr(semantic_policy, 'jev_scope_policy', lambda cfg: (policy, []))
    source = {'source': 'chat', 'body_state': 'full', 'body_text': 'synthetic',
              'canonical_context': canonical}
    assert patient_context_quality_receipts._quality_scope_allowed(led.db, 1, {}, [source]) is allowed
    # Jev's patient scope never rejects a record: outside it the check is an out_of_scope skip.
    assert patient_context_quality_receipts._quality_scope_allowed(led.db, 2, {}, [source]) is allowed
    with led.db:
        led.artifact_add_tx('semantic_control', 'paused', project_id=1)
    assert not patient_context_quality_receipts._quality_scope_allowed(led.db, 1, {}, [source])


def test_unapproved_canonical_quality_never_spends_or_falls_back(runtime, monkeypatch):
    import semantic_jev
    led, clock, _ = runtime
    seed(led)
    cfg = {**CFG, 'semantic': {'mode': 'assist', 'fact_source': 'canonical',
                              'project_ids': [1], 'daily_request_budget': 3000}}
    monkeypatch.setattr(semantic_jev, 'api_key', lambda *_: 'synthetic-jev-key')
    monkeypatch.setattr(worker.cloud_policy, 'api_key', lambda *_: 'synthetic-anthropic-key')
    monkeypatch.setattr(semantic_jev, 'JevClient', lambda **_: pytest.fail('unapproved source made a request'))
    assert patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', {}, clock.mono + 600,
                                 lambda: True, cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1)) == ('deferred', None)
    assert not led.artifacts('semantic_usage')


def test_tick_run_lock_does_not_block_fenced_scheduling_or_mark_a_result_published(runtime, monkeypatch):
    led, clock, calls = runtime
    seed(led)
    monkeypatch.setattr(patient_context_refresh_state, 'acquire_run_lock', lambda: None)
    def sleep(seconds):
        clock.mono += seconds
        clock.wall += seconds
    monkeypatch.setattr(patient_context_refresh_state.time, 'sleep', sleep, raising=False)
    result = step(runtime)
    assert result['status'] == 'deferred' and result['reason'] == 'run_lock'
    assert document(led, patient_context_refresh_state.PROGRESS)['last_attempt_unit'] == 1
    assert document(led, patient_context_refresh_state.PROGRESS, pid=0)['units'] == 1
    assert calls and document(led) is None


def test_quality_budget_wait_does_not_prevent_other_patient_progress(cloud_schedule, monkeypatch):
    rt, cfg = cloud_schedule
    led, _, _ = rt
    seed(led, mid=1, pid=1)
    led.db.execute("UPDATE patients SET fetch_state='complete',fetch_reason=NULL,history_floor=-1")
    led.db.commit()
    waits = []
    def wait(_ledger, pid, *_args, **_kwargs):
        waits.append(pid)
        return 'deferred', None
    monkeypatch.setattr(patient_context_quality_controller, '_quality_step', wait)
    for _ in range(30):
        step(rt, cfg=cfg)
        if waits:
            break
    assert waits == [1], 'first patient must actually reach the budget wait'
    seed(led, mid=2, pid=2)
    led.db.execute("UPDATE patients SET fetch_state='complete',fetch_reason=NULL,history_floor=-1")
    led.db.commit()
    assert not led.artifacts(patient_context_refresh_state.SCAN, project_id=2)
    for _ in range(30):
        step(rt, cfg=cfg)
        if led.artifacts(patient_context_refresh_state.SCAN, project_id=2):
            break
    assert led.artifacts(patient_context_refresh_state.SCAN, project_id=2), 'other source work must progress after the wait'
    assert not led.artifacts(patient_context_refresh_state.QUALITY_PASS, project_id=1)


@pytest.mark.parametrize('invalid', ['fetch_pending', 'fetch_unknown', 'capture_pending',
                                    'capture_invalid', 'capture_complete_without_proof'])
def test_incomplete_acquisition_cannot_be_accepted_as_whole_history(runtime, invalid):
    led, clock, _ = runtime
    seed(led, body='生活環境: 完全合成の記録。')
    led.db.execute("UPDATE patients SET fetch_state='complete',fetch_reason=NULL,history_floor=-1 WHERE project_id=1")
    led.db.commit()
    finish(runtime)
    doc = document(led)
    assert doc and doc['summary']
    if invalid.startswith('fetch_'):
        state = 'pending' if invalid == 'fetch_pending' else None
        led.db.execute('UPDATE patients SET fetch_state=? WHERE project_id=1', (state,))
    elif invalid == 'capture_invalid':
        led.db.execute("UPDATE patients SET initial_import='{' WHERE project_id=1")
    else:
        with led.db:
            initial_import_state.start_tx(led, 1, int(clock.wall), clock.wall - 1, boundary_source='server')
        state = initial_import_state.load(led.db, 1)
        if invalid == 'capture_complete_without_proof':
            state['capture_phase'] = 'complete'
        led.db.execute('UPDATE patients SET initial_import=? WHERE project_id=1', (json.dumps(state),))
    led.db.commit()
    led.db.execute('BEGIN')
    try:
        with pytest.raises(ValueError):
            patient_context_refresh_sources._quality_capture(led.db, 1, CFG, '2026-10-17', doc['summary'],
                                     {'model': 'synthetic'}, doc['temporal_view'])
    finally:
        led.db.rollback()
    assert not led.artifacts(patient_context_refresh_state.QUALITY_PASS, project_id=1)

"""Synthetic replay/currentness contracts; no model-quality or production acceptance."""
import semantic_drain_accounting
import semantic_due_selection
import semantic_reprocess
import cloud_inference
import json
import time
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from inference_version import CURRENT_VERSION, VERSION_KEY
import semantic_drain as drain
import semantic_extraction
import semantic_projection
import semantic_policy
import semantic_runtime as runtime
import semantic_store
from semantic_testkit import _cfg, _ledger, _message, _patient
import semantic_audit_rules


@pytest.fixture
def store(tmp_path):
    ledger = _ledger(tmp_path)
    _patient(ledger)
    try:
        yield ledger
    finally:
        ledger.close()


def _save(store, mid=1, pid=1, parent=None):
    store.save_messages([_message(mid, pid=pid, parent=parent,
                                  body=f'完全合成の記録{mid}です。')], project_id=pid)


def _job(store, mid=1, pid=1):
    return store.db.execute("SELECT * FROM fetch_jobs WHERE kind='semantic' "
                             'AND project_id=? AND message_id=?', (pid, mid)).fetchone()


def _replay(store, cfg=None, **kw):
    return drain.reprocess_step(store, cfg or _cfg(loop_mode='off'), **kw)


def _stage_error_reasons(store, errors):
    """Health state reasons the real builder derives from a pass's errors."""
    import health_report
    health = health_report.build_health(store.db, {'errors': list(errors), 'notify': {}},
                                        'partial', cfg={'notify': {'interactive': 'slack'}})
    return health['state_reasons']


def _arrival(store):
    return store.outbox_add('new_messages', 1, {'source': 'unread', 'message_ids': [1]})


def test_replay_is_bounded_and_restartable_for_roots_replies_archives_and_null_full(store):
    _patient(store, 2)
    for mid, pid, parent in [(1, 1, None), (2, 1, 1), (3, 2, None), (4, 1, None)]:
        _save(store, mid, pid, parent)
    with store.db:
        store.db.execute('UPDATE patients SET is_archived=1 WHERE project_id=2')
        store.db.execute('UPDATE messages SET body_state=NULL WHERE message_id=4')
    first = _replay(store, limit=2)
    assert first['cursor'] == 2 and first['processed'] == 2 and first['phase'] == 'seed'
    assert _job(store, 1) is not None and _job(store, 3, 2) is None
    # A fresh call reads the persisted cursor, without any in-memory registry.
    second = _replay(store, limit=2)
    assert second['phase'] == 'verify' and second['complete'] is False
    first_payload = json.loads(_job(store)['payload'])
    assert first_payload['targets'] == [1, 2]
    assert first_payload['reprocess_reasons'] == ['initial_adoption']
    for mid, pid in [(1, 1), (3, 2), (4, 1)]:
        pl = json.loads(_job(store, mid, pid)['payload'])
        assert pl[VERSION_KEY] == '1.0' and pl['notification_free'] is True
    bundle = semantic_store.thread_bundle(store.db, 1, 4)
    assert bundle['content_quality'] == 'full'
    assert store.db.execute('SELECT body_state FROM messages WHERE message_id=4').fetchone()[0] is None


def test_reprocess_seed_records_reasons_key_even_when_empty(store):
    _save(store)
    with store.db:
        store.semantic_seed_tx(1, [1], {
            'source': 'inference_reprocess', 'notification_free': True,
            'inference_generation': 'synthetic-execution'},
            _source_generation='synthetic-source', _reprocess_reasons=[])
    payload = json.loads(_job(store)['payload'])
    assert payload['reprocess_reasons'] == []


def test_job_and_cursor_rollback_together_after_seed_failure(store, monkeypatch):
    _save(store)
    original = store.semantic_seed_tx
    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError('synthetic interruption after seed')
    monkeypatch.setattr(store, 'semantic_seed_tx', fail)
    with pytest.raises(RuntimeError, match='synthetic interruption'):
        _replay(store)
    assert _job(store) is None
    assert 'inference_reprocess' not in drain._sched_state(store)
    assert not store.db.in_transaction


@pytest.mark.parametrize('old_version', [None, '0.1'])
def test_old_generation_requeues_once_and_rejects_old_worker_without_touching_receipts(store, old_version):
    _save(store)
    store.semantic_seed(1, [1], {'source': 'synthetic-old'})
    old = dict(_job(store))
    pl = json.loads(old['payload'])
    if old_version is None:
        pl.pop(VERSION_KEY)
    else:
        pl[VERSION_KEY] = old_version
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET payload=?,state='failed',attempts=6 WHERE job_id=?",
                         (json.dumps(pl), old['job_id']))
    token = runtime.JobToken.from_row(_job(store))
    for kind in ('semantic_usage', 'cloud_usage_reserve', 'notification_command_receipt'):
        store.artifact_add(kind, '{"synthetic_receipt":true}', project_id=1,
                           message_id=1, meta={'reserved': True})
    protected = [tuple(r) for r in store.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')]
    raw = [tuple(r) for r in store.db.execute('SELECT * FROM messages')]
    outbox = [tuple(r) for r in store.db.execute('SELECT * FROM notify_outbox')]
    _replay(store)
    new = _job(store)
    assert new['state'] == 'pending' and new['attempts'] == 0
    new_payload = json.loads(new['payload'])
    assert new_payload[VERSION_KEY] == CURRENT_VERSION
    assert new_payload['reprocess_reasons'] == ['stale_public_version']
    assert not runtime.job_matches(store, token)
    assert not runtime.transition(store, token, 'done')
    assert protected == [tuple(r) for r in store.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')]
    assert raw == [tuple(r) for r in store.db.execute('SELECT * FROM messages')]
    assert outbox == [tuple(r) for r in store.db.execute('SELECT * FROM notify_outbox')]


def test_missing_target_reseed_records_reason(store):
    _save(store, 1)
    _save(store, 2, parent=1)
    _wait_bulk(store)
    row = _job(store)
    pl = json.loads(row['payload'])
    pl['targets'] = [1]
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET payload=? WHERE job_id=?',
                         (json.dumps(pl), row['job_id']))
    with drain._sched_update(store) as sched:
        sched.pop('inference_reprocess', None)
    _replay(store)
    after = json.loads(_job(store)['payload'])
    assert after['targets'] == [1, 2]
    assert 'target_missing' in after['reprocess_reasons']


def test_stale_source_reseed_records_reason(store):
    _save(store)
    _wait_bulk(store)
    row = _job(store)
    pl = json.loads(row['payload'])
    pl['source_generation'] = 'synthetic-stale-source'
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET payload=? WHERE job_id=?',
                         (json.dumps(pl), row['job_id']))
    with drain._sched_update(store) as sched:
        sched.pop('inference_reprocess', None)
    _replay(store)
    after = json.loads(_job(store)['payload'])
    assert after['source_generation'] != 'synthetic-stale-source'
    assert after['reprocess_reasons'] == ['stale_source_generation']


def test_repeated_same_contract_replay_preserves_exhausted_attempts_and_reports_failure(store):
    _save(store)
    _replay(store)
    row = _job(store)
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='failed',attempts=6 WHERE job_id=?", (row['job_id'],))
    for _ in range(6):
        report = _replay(store)
    assert _job(store)['attempts'] == 6 and _job(store)['state'] == 'failed'
    assert report['coverage']['counts'] == {'failed': 1}
    assert report['complete'] is False
    assert report['remaining_stages']


def test_opt_in_proposition_generation_preserves_receipts_and_fences_old_worker(store):
    _save(store)
    base = _cfg(loop_mode='off')
    _replay(store, base)
    old = dict(_job(store))
    token = runtime.JobToken.from_row(_job(store))
    for kind in ('semantic_usage', 'cloud_usage_reserve', 'notification_command_receipt'):
        store.artifact_add(kind, '{"synthetic_receipt":true}', project_id=1,
                           message_id=1, meta={'reserved': True})
    protected = [tuple(row) for row in store.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')]
    cfg = _cfg(loop_mode='off', extra_propositions=['E01'])
    assert runtime.execution_generation(semantic_policy.runtime_config(base)[0]) != \
        runtime.execution_generation(semantic_policy.runtime_config(cfg)[0])
    _replay(store, cfg)
    new = _job(store)
    assert json.loads(new['payload'])['generation'] != json.loads(old['payload'])['generation']
    assert not runtime.job_matches(store, token)
    assert not runtime.transition(store, token, 'done')
    assert [tuple(row) for row in store.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')] == protected


def test_enumeration_and_done_job_are_not_coverage_completion(store):
    _save(store)
    first = _replay(store)
    assert first['phase'] == 'verify' and first['complete'] is False
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='done' WHERE kind='semantic'")
    verified = _replay(store)
    assert verified['coverage']['counts'] == {'repair_required': 1}
    assert verified['complete'] is False


def test_unbound_old_pass_is_held_without_legacy_fallback(store):
    _save(store)
    cfg = _cfg(loop_mode='off')
    scfg, errors = semantic_policy.runtime_config(cfg)
    assert not errors
    # Independent synthetic publication metadata: the test observes the real
    # source/currentness readers, without pretending to measure model accuracy.
    fp = semantic_store.thread_bundle(store.db, 1, 1)['source_fingerprint']
    source = store.db.execute('SELECT content_hash FROM messages WHERE message_id=1').fetchone()[0]
    policy = semantic_policy.policy_fingerprint(scfg)
    binding = {VERSION_KEY: '1.0', 'fingerprint': fp, 'policy_fingerprint': policy,
               'hash': source, 'engine_version': 4,
               'projection_version': semantic_projection.PROJECTION_VERSION}
    store.artifact_add('semantic_summary', '{"claims":[]}', project_id=1, message_id=1, meta=binding)
    store.artifact_add('semantic_audit', '{"status":"PASS"}', project_id=1, message_id=1, meta=binding)
    store.artifact_add('semantic_facts', '{"facts":[]}', project_id=1, message_id=1, meta=binding)
    store.artifact_add('extract_llm', '{"summary":"obsolete"}', project_id=1, message_id=1,
                       meta={**binding, VERSION_KEY: '0.1'})
    old_artifacts = [tuple(row) for row in store.db.execute(
        'SELECT * FROM artifacts ORDER BY artifact_id')]
    old_messages = [tuple(row) for row in store.db.execute('SELECT * FROM messages')]
    old_outbox = [tuple(row) for row in store.db.execute('SELECT * FROM notify_outbox')]
    assert _job(store) is None
    # These old rows have no receipt binding them to one another or the facts.
    report = _waiting(store, cfg)
    assert report['coverage']['counts'] == {'held': 1}
    assert report['complete'] is False and report['phase'] == 'waiting'
    job = dict(_job(store))
    payload = json.loads(job['payload'])
    assert job['state'] == 'pending' and job['attempts'] == 0
    assert payload['targets'] == [1] and payload['origin']['source'] == 'inference_reprocess'
    assert payload['notification_free'] is True and payload['reprocess_only'] is True
    assert payload['execution_generation'] == runtime.execution_generation(scfg)
    assert payload['source_generation'] == store._semantic_source_generation(1, 1)
    assert [tuple(row) for row in store.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')] == old_artifacts
    assert [tuple(row) for row in store.db.execute('SELECT * FROM messages')] == old_messages
    assert [tuple(row) for row in store.db.execute('SELECT * FROM notify_outbox')] == old_outbox
    assert _replay(store, cfg)['coverage']['counts'] == {'held': 1}
    assert dict(_job(store)) == job


@pytest.mark.parametrize('proof_version,patient_state', [
    ('1.0', 'rollup_unverified'), ('0.1', 'pending'), (None, 'pending')])
def test_all_stage_join_keeps_source_proofs_but_waits_for_rollup_witness(store, monkeypatch, proof_version, patient_state):
    import patient_context_refresh
    import rollup
    import rollup_coverage
    _save(store)
    # This unit tests composition of owner proofs, not model generation.
    monkeypatch.setattr(semantic_store, 'reprocess_target_state', lambda *args, **kwargs: 'current')
    monkeypatch.setattr(patient_context_refresh, 'inference_coverage', lambda *args: {
        VERSION_KEY: proof_version, 'complete': True, 'status': 'complete',
        'publication_eligible': False, 'sources': {key: 0 for key in
            ('total', 'eligible', 'scanned', 'audited', 'pending', 'held', 'failed', 'incomplete', 'excluded')},
        'summary': {'current': True, 'published': False}, 'source_sig': 'synthetic', 'contract': {}})
    monkeypatch.setattr(rollup_coverage, 'inference_coverage', lambda *args, **kw: pytest.fail('unproved rollup was used'))
    monkeypatch.setattr(rollup, 'rebuild', lambda *args, **kw: pytest.fail('existing rollup was replaced'))
    for _ in range(3):
        report = _replay(store)
    assert report['coverage']['counts'] == {'current': 1}
    assert report['patient_counts'] == {patient_state: 1}
    assert report['complete'] is False and report['phase'] == 'waiting'
    assert ('rollup_freshness_witness' in report['remaining_stages']) == (patient_state == 'rollup_unverified')
    assert _replay(store)['complete'] is False
    # A new backward-key source still invalidates the cached observation.
    store.save_messages([_message(1, body='完全合成の訂正です。')], project_id=1)
    assert _replay(store)['complete'] is False


@pytest.mark.parametrize('fault,wanted', [
    ('permission', 'permission'), ('scope', 'scope'), ('deleted', 'deleted'),
    ('snippet', 'body_unavailable'), ('unknown', 'body_unavailable'), ('paused', 'paused'),
])
def test_nonprocessable_sources_are_reported_without_admitting_calls_or_jobs(store, fault, wanted):
    _save(store)
    cfg = _cfg(loop_mode='off', project_ids=[] if fault == 'scope' else None)
    with store.db:
        if fault == 'permission':
            store.db.execute("UPDATE patients SET fetch_reason='access_revoked'")
        elif fault in ('deleted', 'snippet', 'unknown'):
            store.db.execute('UPDATE messages SET body_state=?', (fault,))
        elif fault == 'paused':
            store.artifact_add_tx('semantic_control', 'paused', project_id=1)
    _replay(store, cfg)
    verified = _replay(store, cfg)
    assert verified['coverage']['counts'] == {wanted: 1}
    assert _job(store) is None


def test_backlog_alternates_active_and_archived_class_without_http(store):
    _patient(store, 2)
    for mid, pid in [(1, 1), (2, 2)]:
        _save(store, mid, pid)
        store.semantic_seed(pid, [mid], {'source': 'synthetic-replay'})
    with store.db:
        store.db.execute('UPDATE patients SET is_archived=1 WHERE project_id=2')
    chosen = []
    for _ in range(4):
        due = drain._select_due(store, 'backlog', ('semantic',), False, 1)[0]
        chosen.append(due[0]['project_id'])
    assert chosen == [1, 2, 1, 2]
    # Realtime policy still gives active patients the first opportunity.
    assert drain._select_due(store, None, ('semantic',), False, 1)[0][0]['project_id'] == 1


def test_current_empty_cache_never_reuses_legacy_or_future_metadata(store):
    _save(store)
    for version in ('0.1', '1.2'):
        store.artifact_add('semantic_facts', '{"facts":["obsolete"]}',
                           project_id=1, message_id=1,
                           meta={VERSION_KEY: version, 'fingerprint': 'fp'})
    assert semantic_store.current_artifact(store.db, 'semantic_facts', 1, 'fp') is None
    store.artifact_add('semantic_facts', '{"facts":[]}', project_id=1, message_id=1,
                       meta={VERSION_KEY: '1.0', 'fingerprint': 'fp'})
    assert semantic_store.current_artifact(store.db, 'semantic_facts', 1, 'fp')['content'] == {'facts': []}
    old = {'doc_hash': 'doc', 'projection_version': semantic_projection.PROJECTION_VERSION}
    assert not semantic_projection.projection_current(old, 'doc')
    assert semantic_projection.projection_current({**old, VERSION_KEY: '1.0'}, 'doc')
    assert semantic_projection.projection_transition(
        {**old, 'fingerprint': 'fp', 'policy_fingerprint': 'policy'},
        off=False, enabled=True, policy='policy', source_fingerprint='fp', revivable=True)[0] == 'expire'


def test_new_arrival_keeps_notification_eligibility_when_replay_merges(store):
    _save(store)
    event = _arrival(store)
    store.semantic_seed(1, [1], {'source': 'unread', 'event_id': event})
    _replay(store)
    pl = json.loads(_job(store)['payload'])
    assert pl['eligible'] is True and pl['origin']['event_id'] == event
    assert not pl.get('notification_free')
    assert not pl.get('reprocess_only')


def test_replay_checkpoints_skip_card_callback_but_new_arrival_restores_it(store, monkeypatch):
    import extraction_refresh
    _save(store)
    _replay(store)
    callbacks = []
    monkeypatch.setattr(extraction_refresh, 'refresh_extraction_cards',
                        lambda *args, **kw: callbacks.append(args[1:]))
    spec = {'index': 0, 'start': 0, 'end': 2, 'hash': 'synthetic-piece'}
    def persist():
        semantic_extraction._persist_chunk(store, 1, 1, 'synthetic-model',
            'synthetic-fp', 'synthetic-hash', 'synthetic-revision', spec,
            [], 0, 1, generation='synthetic-generation')
    persist()
    assert callbacks == []
    assert not semantic_store.refresh_cards_allowed(store.db, 1, 1)
    store.semantic_seed(1, [1], {'source': 'unread', 'event_id': _arrival(store)})
    persist()
    assert callbacks == [(1, 1)]
    assert semantic_store.refresh_cards_allowed(store.db, 1, 1)
    pl = json.loads(_job(store)['payload'])
    assert not pl.get('reprocess_only') and not pl.get('notification_free')
    assert 'execution_generation' not in pl


def test_off_and_expired_deadline_do_not_advance_or_seed(store):
    _save(store)
    assert _replay(store, _cfg('off'))['status'] == 'off'
    report = _replay(store, deadline=time.monotonic() - 1)
    assert report['cursor'] == 0 and report['processed'] == 0
    assert _job(store) is None


def test_bundle_and_chunk_generations_bind_to_public_version(store, monkeypatch):
    _save(store)
    before = semantic_store.thread_bundle(store.db, 1, 1)['source_fingerprint']
    chunk = semantic_extraction._chunk_generation('synthetic-model', 'synthetic-prompt')
    monkeypatch.setattr(semantic_store, 'CURRENT_VERSION', '1.1')
    monkeypatch.setattr(semantic_extraction, 'CURRENT_VERSION', '1.1')
    assert semantic_store.thread_bundle(store.db, 1, 1)['source_fingerprint'] != before
    assert semantic_extraction._chunk_generation('synthetic-model', 'synthetic-prompt') != chunk


def test_guard_rechecks_permissions_before_commit(store):
    _save(store)
    store.semantic_seed(1, [1], {'source': 'synthetic'})
    token = runtime.JobToken.from_row(_job(store))
    with store.db:
        store.db.execute("UPDATE patients SET fetch_reason='forbidden'")
    with pytest.raises(runtime.RuntimeOff):
        runtime.guard(store, token, deadline=time.monotonic() + 60,
                      expected_config_generation=None, expected_mode='shadow')


def test_guard_cannot_adopt_new_config_under_an_old_execution_domain(store):
    _save(store)
    _replay(store)
    token = runtime.JobToken.from_row(_job(store))
    with pytest.raises(runtime.RuntimeStale, match='execution'):
        runtime.guard(store, token, deadline=time.monotonic() + 60,
                      expected_config_generation=None, expected_mode='shadow',
                      expected_execution_generation='different-contract')


def test_malformed_progress_is_held_without_reset_or_new_job(store):
    _save(store)
    _replay(store)
    sched = drain._sched_state(store)
    sched['inference_reprocess']['cursor'] = 'broken'
    drain._sched_write(store, sched)
    before = dict(_job(store))
    assert _replay(store)['status'] == 'invalid_progress'
    assert drain._sched_state(store)['inference_reprocess']['cursor'] == 'broken'
    assert dict(_job(store)) == before


@pytest.mark.parametrize('changes', [
    {'budget': 1}, {'mode': 'off'}, {'mode': 'assist'}, {'project_ids': []},
    {'attempt_timeout_seconds': 10}, {'job_budget_seconds': 60},
    {'max_attempts_per_try': 1},
])
def test_operational_setting_change_never_grants_a_fresh_attempt_budget(store, changes):
    _save(store)
    base = _cfg(loop_mode='off')
    _replay(store, base)
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='failed',attempts=6 WHERE kind='semantic'")
    before = dict(_job(store))
    updated = _cfg(loop_mode='off', **changes)
    old_contract = runtime.execution_generation(semantic_policy.runtime_config(base)[0])
    assert runtime.execution_generation(semantic_policy.runtime_config(updated)[0]) == old_contract
    _replay(store, updated)
    assert dict(_job(store)) == before


@pytest.mark.parametrize('path', ['priority', 'scan'])
def test_legacy_pending_arrival_keeps_real_intent_and_priority_before_full_walk(store, path):
    _save(store, 1)
    _save(store, 999)
    event = store.outbox_add('new_messages', 1, {'source': 'unread', 'message_ids': [999]})
    store.semantic_seed(1, [999], {'source': 'unread', 'event_id': event})
    old = _job(store, 999)
    payload = json.loads(old['payload'])
    payload.pop(VERSION_KEY)
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET payload=? WHERE job_id=?', (json.dumps(payload), old['job_id']))
    token = runtime.JobToken.from_row(_job(store, 999))
    if path == 'priority':
        report = _replay(store, limit=2)
        assert report['priority_processed'] == 1
        assert drain._sched_state(store)['inference_reprocess']['cursor'] == 1
        selected = drain._select_due(store, 'realtime', ('semantic',), False, 1)[0]
        assert selected and selected[0]['message_id'] == 999
        adopted = drain._adopt_pending_arrival(store, selected[0])
        assert adopted is not None
    else:
        _replay(store)
    current = json.loads(_job(store, 999)['payload'])
    assert current[VERSION_KEY] == CURRENT_VERSION
    assert current['eligible'] is True and current['origin']['event_id'] == event
    assert not current.get('notification_free') and not current.get('reprocess_only')
    assert not runtime.job_matches(store, token)


def test_replay_planning_does_not_hold_a_write_transaction(store, monkeypatch):
    _save(store)
    original = semantic_store.thread_bundle
    calls = []
    def checked(*args, **kwargs):
        assert not store.db.in_transaction
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(semantic_store, 'thread_bundle', checked)
    _replay(store)
    assert calls and _job(store) is not None and not store.db.in_transaction


def test_other_scheduler_update_during_planning_is_never_overwritten(store, monkeypatch):
    _save(store)
    _replay(store)
    path = store.db.execute('PRAGMA database_list').fetchone()[2]
    original = drain._reprocess_target_state
    def concurrent(*args, **kwargs):
        state = original(*args, **kwargs)
        with sqlite3.connect(path) as other:
            other.execute("UPDATE fetch_jobs SET payload=json_set(payload,'$.other_owner',7) WHERE kind='semantic_sched'")
        return state
    monkeypatch.setattr(semantic_store, 'reprocess_target_state', concurrent)
    before = drain._sched_state(store)['inference_reprocess']
    result = _replay(store)
    assert result['status'] == 'source_changed' and result['processed'] == 0
    state = drain._sched_state(store)
    assert state['other_owner'] == 7 and state['inference_reprocess'] == before


def test_source_changes_with_no_projection_invalidate_backward_coverage_but_retries_do_not(store):
    _save(store, 10)
    _replay(store, limit=1)
    before = drain._sched_state(store)
    assert not store.db.execute("SELECT 1 FROM artifacts WHERE kind='semantic_facts_v4'").fetchone()
    # Silent writes still join source tracking while the replay exists.
    _save(store, 1)
    after = drain._sched_state(store)
    assert after['source_epoch'] > before.get('source_epoch', 0)
    result = _replay(store, limit=1)
    assert result['cursor'] == 1 and result['phase'] == 'verify'
    assert result['seed_cursor'] == 10  # A backward arrival is verified without losing the completed seed walk.
    epoch = drain._sched_state(store)['source_epoch']
    _replay(store, limit=1)
    assert drain._sched_state(store)['source_epoch'] == epoch


def test_karte_revision_changes_epoch_but_same_content_fetch_does_not(store):
    _save(store)
    _replay(store)
    start = drain._sched_state(store).get('source_epoch', 0)
    content = {'comment': '完全合成の原記録です。', 'updated_at': '2026-10-26T10:00:00+09:00'}
    assert store.karte_summary_store(1, 10, content)
    changed = drain._sched_state(store)['source_epoch']
    assert changed > start
    assert not store.karte_summary_store(1, 10, content)
    assert drain._sched_state(store)['source_epoch'] == changed
    result = _replay(store)
    assert result['source_epoch'] == changed and result['complete'] is False


def test_source_epoch_requires_caller_transaction_and_old_rollups_survive(store):
    _save(store)
    _replay(store)
    with pytest.raises(ValueError, match='transaction_required'):
        store.bump_inference_source_epoch_tx()
    old = store.artifact_add('patient_rollup', '{"old":true}', project_id=1,
                             meta={VERSION_KEY: '0.1'})
    current = store.artifact_add('patient_rollup', '{}', project_id=1,
                                 meta={VERSION_KEY: CURRENT_VERSION})
    store.artifact_add('semantic_facts_v4', '{}', project_id=1, message_id=1,
                       meta={VERSION_KEY: CURRENT_VERSION})
    store.save_messages([_message(1, body='合成の訂正です。')], project_id=1)
    assert store.db.execute('SELECT content FROM artifacts WHERE artifact_id=?', (old,)).fetchone()[0] == '{"old":true}'
    assert store.db.execute('SELECT 1 FROM artifacts WHERE artifact_id=?', (current,)).fetchone() is None


def test_guard_does_not_treat_a_missing_patient_as_a_permission_refusal(store):
    # Keep the real guard/index contracts while removing only the patient.
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    try:
        store.db.backup(db)
        db.execute('DELETE FROM patients')
        payload = json.dumps({VERSION_KEY: CURRENT_VERSION})
        db.execute("INSERT INTO fetch_jobs(job_id,kind,project_id,message_id,state,attempts,payload) "
                   "VALUES(1,'semantic',1,1,'pending',0,?)", (payload,))
        token = runtime.JobToken.from_row(db.execute('SELECT * FROM fetch_jobs').fetchone())
        runtime.guard(SimpleNamespace(db=db), token, deadline=time.monotonic() + 60,
                      expected_config_generation=None, expected_mode='shadow')
    finally:
        db.close()


def test_reprocess_exception_isolated_from_existing_due_jobs(store, monkeypatch):
    from semantic_testkit import _FakeJev
    _save(store)
    store.semantic_seed(1, [1], {'source': 'synthetic-existing-job'})
    processed = []
    def broken(*args, **kwargs):
        raise RuntimeError('SYNTHETIC_PRIVATE_MARKER')
    def existing(ledger, scfg, job, *args, **kwargs):
        processed.append(job['job_id'])
        assert runtime.transition(ledger, runtime.JobToken.from_row(job), 'done')
        return 'done'
    monkeypatch.setattr(drain, 'reprocess_step', broken)
    monkeypatch.setattr(drain, '_process_job', existing)
    result = {'errors': []}
    output = drain.run_due(store, _cfg(loop_mode='off'), result, time.monotonic() + 300,
                           jev_client=_FakeJev(), llm_fn=lambda *a, **kw: None, max_jobs=1)
    assert processed == [_job(store)['job_id']] and _job(store)['state'] == 'done'
    assert output['inference_reprocess']['status'] == 'error'
    assert 'semantic_reprocess: RuntimeError' in result['errors']
    assert 'SYNTHETIC_PRIVATE_MARKER' not in json.dumps(result)


def test_analysis_adoption_rechecks_without_reseed_or_new_attempt_budget(store):
    _save(store)
    _replay(store)
    before = dict(_job(store))
    with pytest.raises(ValueError, match='transaction_required'):
        store.bump_inference_analysis_epoch_tx(1)
    old = store.artifact_add('patient_rollup', '{"history":true}', project_id=1,
                             meta={VERSION_KEY: '0.1'})
    current = store.artifact_add('patient_rollup', '{}', project_id=1,
                                 meta={VERSION_KEY: CURRENT_VERSION})
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET attempts=3 WHERE job_id=?', (before['job_id'],))
        store.bump_inference_analysis_epoch_tx(1)
    before = dict(_job(store))
    report = _replay(store)
    assert report['analysis_epoch'] == 1 and report['complete'] is False
    assert report['coverage']['counts'] == {'pending': 1}
    assert dict(_job(store)) == before
    assert store.db.execute('SELECT 1 FROM artifacts WHERE artifact_id=?', (old,)).fetchone()
    assert store.db.execute('SELECT 1 FROM artifacts WHERE artifact_id=?', (current,)).fetchone() is None


def test_publication_reuse_and_diagnostics_do_not_advance_analysis_witness(store):
    import semantic_publication
    from semantic_testkit import v2_doc
    _save(store)
    _replay(store)
    revision = store.db.execute('SELECT content_hash FROM messages WHERE message_id=1').fetchone()[0]
    fp = semantic_store.thread_bundle(store.db, 1, 1)['source_fingerprint']
    policy = semantic_policy.policy_fingerprint(semantic_policy.runtime_config(_cfg(loop_mode='off'))[0])
    doc = v2_doc([])
    with store.db:
        first = semantic_publication.publish(store, 1, 1, fp, policy, {'revision': revision}, doc)
    assert first is not None
    epoch = drain._sched_state(store)['analysis_epoch']
    with store.db:
        second = semantic_publication.publish(store, 1, 1, fp, policy, {'revision': revision}, doc)
    assert first == second
    store.artifact_add('semantic_usage', '{"calls":1}', project_id=1)
    store.artifact_add('semantic_diagnostic', '{"status":"observed"}', project_id=1)
    assert drain._sched_state(store)['analysis_epoch'] == epoch


def test_review_held_generation_is_not_revived_by_enumeration(store):
    _save(store)
    _replay(store)
    scfg = semantic_policy.runtime_config(_cfg(loop_mode='off'))[0]
    fp = semantic_store.thread_bundle(store.db, 1, 1)['source_fingerprint']
    store.artifact_add('semantic_audit', '{"status":"NEEDS_REVIEW"}', project_id=1, message_id=1,
        meta={VERSION_KEY: CURRENT_VERSION, 'fingerprint': fp,
              'policy_fingerprint': semantic_policy.policy_fingerprint(scfg)})
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='done',attempts=3 WHERE kind='semantic'")
    before = dict(_job(store))
    for _ in range(4):
        report = _replay(store)
    assert report['complete'] is False
    assert dict(_job(store)) == before


def _waiting(store, cfg=None, *, limit=32):
    for _ in range(32):
        report = _replay(store,cfg,limit=limit)
        if report.get('phase') in ('waiting','complete'):
            return report
    pytest.fail('bounded synthetic replay did not reach its waiting/completed bookmark')


def _write_current_synthetic_pass(store, scfg, pid, mid):
    """Persist a source-bound synthetic fact and summary using the result writer."""

    bundle = semantic_store.thread_bundle(store.db, pid, mid, [mid])
    member = next(item for item in bundle['members'] if item['message_id'] == mid)
    body = member['body_original']
    facts, dropped = semantic_extraction._normalise_facts(
        [{'statement': body, 'kind': 'other', 'evidence_quote': body}], member, body, 0)
    assert not dropped and len(facts) == 1 and facts[0]['evidence_refs']
    summary = {'summary_id': f"sum_{bundle['bundle_id']}", 'input_bundle_id': bundle['bundle_id'],
               'schema_version': semantic_policy.SCHEMA_VERSION, 'target_message_id': mid,
               'claims': [{'claim_id': f'claim_{mid}_0', 'section': 'other', 'text': body,
                           'claim_kind': 'reported_fact', 'fact_refs': [0],
                           'evidence_refs': facts[0]['evidence_refs'], 'status': 'not_stated',
                           'polarity': 'uncertain'}], 'limitations': [], 'code_limitations': [],
               'audit_status': 'PASS'}
    assert semantic_audit_rules.audit_code(bundle, facts, summary) == []
    fp = bundle['source_fingerprint']
    policy = semantic_policy.policy_fingerprint(scfg)
    store.artifact_add('semantic_facts', json.dumps(
        {'facts': facts, 'evidence': {facts[0]['_evidence']['evidence_id']: facts[0]['_evidence']}},
        ensure_ascii=False), project_id=pid, message_id=mid,
        meta={VERSION_KEY: CURRENT_VERSION, 'fingerprint': fp, 'policy_fingerprint': policy,
              'schema': semantic_policy.SCHEMA_VERSION, 'chunks_total': 1, 'dropped_by_cap': 0})
    result = {'summary': summary, 'status': 'PASS', 'findings': [], 'repaired': False,
              'claim_input_binding': drain._claim_input_binding(
                  pid, mid, fp, policy, member['revision'], summary, facts)}
    with store.db:
        drain._write_result(store, pid, mid, result, fp, {mid: member}, 'PASS', policy,
                            scfg['summary_mode'])


def _completed_source(store, monkeypatch, *, cfg=None, pid=1, mid=1):
    """Join independent current semantic/context proofs to a real saved rollup."""
    import patient_context_refresh
    import rollup
    cfg = cfg or _cfg(loop_mode='off')
    _save(store, mid, pid)
    scfg = semantic_policy.runtime_config(cfg)[0]
    _write_current_synthetic_pass(store, scfg, pid, mid)
    monkeypatch.setattr(patient_context_refresh, 'inference_coverage',
                        lambda *args: {VERSION_KEY: CURRENT_VERSION, 'complete': True})
    rollup.rebuild(store, pid, cfg=cfg)
    return cfg


def test_completion_joins_current_proofs_without_rewriting_or_dispatching(store, monkeypatch):
    import rollup
    cfg = _completed_source(store, monkeypatch)
    protected = [tuple(r) for r in store.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')]
    monkeypatch.setattr(rollup, 'rebuild', lambda *a, **k: pytest.fail('completion wrote a rollup'))
    report = _waiting(store, cfg)
    assert report['complete'] is True and report['phase'] == 'complete'
    assert report['coverage']['counts'] == {'current': 1}
    assert report['patient_counts'] == {'current': 1} and report['remaining_stages'] == []
    assert report['proof_status'] == 'current'
    assert report['verified_at'] < report['proof_valid_until']
    assert _job(store) is None
    assert [tuple(r) for r in store.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')] == protected
    changes = store.db.total_changes
    assert _replay(store, cfg)['complete'] is True
    assert store.db.total_changes == changes


def test_model_change_invalidates_completion_until_normal_owner_rebuilds(store, monkeypatch):
    import rollup
    import rollup_scan
    cfg = _completed_source(store, monkeypatch)
    done = _waiting(store, cfg)
    changed = {**cfg, 'local_llm': {'model': 'synthetic-next-model'}}
    report = _waiting(store, changed)
    assert report['complete'] is False and report['patient_counts'] == {'rollup_unverified': 1}
    assert report['seed_cursor'] == done['seed_cursor'] and _job(store) is None
    scan = rollup_scan.scan_dirty_projects(store, cfg=changed)
    assert scan.dirty == (1,)
    rollup.rebuild_many(store, scan.dirty, cfg=changed)
    assert _waiting(store, changed)['complete'] is True


def test_operating_budget_change_reuses_completion_without_reseeding(store, monkeypatch):
    cfg = _completed_source(store, monkeypatch)
    before = _waiting(store, cfg)
    changed = {**cfg, 'semantic': {**cfg['semantic'], 'daily_request_budget': 12,
                                   'until': '2099-01-01T00:00:00+09:00'},
               'cloud_llm': {'window_budget_usd': 3, 'daily_cost_limit_usd': 7}}
    changes = store.db.total_changes
    after = _replay(store, changed)
    assert after['complete'] is True and after['proof_generation'] == before['proof_generation']
    assert after['processed'] == 0 and store.db.total_changes == changes and _job(store) is None


def test_completion_contract_tracks_profiles_but_not_operating_budgets(store, monkeypatch):
    import copy
    import extract_llm

    monkeypatch.setattr(extract_llm.cloud_policy, 'provider_key',
                        lambda provider, *_a, **_kw: 'synthetic-key' if provider == 'openai' else None)
    cfg = _cfg(loop_mode='off')
    cfg['cloud_llm'] = {'provider': 'openai', 'mode': 'on', 'project_ids': [1],
                        'profiles': {'backlog': 'luna-medium', 'quality_repair': 'sol-high'}}
    scfg = semantic_policy.runtime_config(cfg)[0]
    base = drain._reprocess_proof_generation(store, cfg, scfg)
    budget = copy.deepcopy(cfg)
    budget['cloud_llm'].update(daily_cost_limit_usd=7, window_budget_usd=3)
    assert drain._reprocess_proof_generation(store, budget, scfg) == base
    for role, profile in (('backlog', 'sol-medium'), ('quality_repair', 'sol-medium')):
        changed = copy.deepcopy(cfg)
        changed['cloud_llm']['profiles'][role] = profile
        assert drain._reprocess_proof_generation(store, changed, scfg) != base
        changed['cloud_llm']['profiles'][role] = 'unknown-profile'
        with pytest.raises(cloud_inference.CloudFallback):
            drain._reprocess_proof_generation(store, changed, scfg)


def test_completion_contract_keeps_patient_context_dependency_coverage(store, monkeypatch):
    import patient_context_refresh_state as context_state

    cfg = _cfg(loop_mode='off')
    scfg = semantic_policy.runtime_config(cfg)[0]
    base = drain._reprocess_proof_generation(store, cfg, scfg)
    for name in ('_SCAN_CODE', '_SUMMARY_CODE'):
        with monkeypatch.context() as patch:
            patch.setattr(context_state, name, 'f' * 64)
            assert drain._reprocess_proof_generation(store, cfg, scfg) != base
    # The local model only rechecks completion; it is named explicitly.
    changed = {**cfg, 'local_llm': {'model': 'synthetic-other-local'}}
    assert drain._reprocess_proof_generation(store, changed, scfg) != base


@pytest.mark.parametrize('direction', ['expired', 'backward'])
def test_clock_change_invalidates_a_completed_bookmark(store, monkeypatch, direction):
    now = [time.time()]
    monkeypatch.setattr(time, 'time', lambda: now[0])
    cfg = _completed_source(store, monkeypatch)
    before = _waiting(store, cfg)
    now[0] = before['proof_valid_until'] if direction == 'expired' else before['proof_started_at'] - 1
    report = _replay(store, cfg)
    assert report['complete'] is False and report['seed_cursor'] == before['seed_cursor']
    assert _job(store) is None


def test_new_saved_tail_is_discovered_after_completion(store, monkeypatch):
    cfg = _completed_source(store, monkeypatch)
    before = _waiting(store, cfg)
    _save(store, 2)
    report = _replay(store, cfg, limit=1)
    assert report['complete'] is False and report['seed_cursor'] > before['seed_cursor']
    assert _job(store, 2) is not None and _job(store) is None
    assert json.loads(_job(store, 2)['payload'])['notification_free'] is True


def test_patient_proof_race_never_adopts_completion(store, monkeypatch):
    import rollup_coverage
    cfg = _completed_source(store, monkeypatch)
    for _ in range(3):
        report = _replay(store, cfg)
        if report['phase'] == 'verify_patients':
            break
    before = drain._sched_state(store)['inference_reprocess']
    original = rollup_coverage.completion_coverage
    path = store.db.execute('PRAGMA database_list').fetchone()[2]

    def concurrent(db, pid, config):
        proof = original(db, pid, config)
        other = sqlite3.connect(path)
        try:
            with other:
                other.execute("UPDATE messages SET profession='合成の並行訂正' WHERE message_id=1")
        finally:
            other.close()
        return proof

    monkeypatch.setattr(rollup_coverage, 'completion_coverage', concurrent)
    assert _replay(store, cfg) == {'status': 'source_changed', 'complete': False, 'processed': 0}
    assert drain._sched_state(store)['inference_reprocess'] == before


@pytest.mark.parametrize('external', [False, True])
def test_cached_completion_is_sealed_against_local_and_external_writes(store, monkeypatch, external):
    cfg = _completed_source(store, monkeypatch)
    _waiting(store, cfg)
    original = drain._reprocess_bookmark_sealed
    path = store.db.execute('PRAGMA database_list').fetchone()[2]
    before = drain._sched_state(store)['inference_reprocess']

    def changed_before_seal(*args):
        db = sqlite3.connect(path) if external else store.db
        try:
            with db:
                db.execute("UPDATE messages SET profession='合成の採用前訂正' WHERE message_id=1")
        finally:
            if external:
                db.close()
        return original(*args)

    monkeypatch.setattr(drain, '_reprocess_bookmark_sealed', changed_before_seal)
    monkeypatch.setattr(semantic_reprocess, '_reprocess_bookmark_sealed', drain._reprocess_bookmark_sealed)
    assert _replay(store, cfg) == {'status': 'source_changed', 'complete': False, 'processed': 0}
    assert drain._sched_state(store)['inference_reprocess'] == before


def test_expired_partial_patient_proof_restarts_only_verification(store, monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(time, 'time', lambda: now[0])
    cfg = _completed_source(store, monkeypatch)
    _patient(store, 2)
    _completed_source(store, monkeypatch, cfg=cfg, pid=2, mid=2)
    for _ in range(8):
        report = _replay(store, cfg, limit=1)
        if report['phase'] == 'verify_patients' and report['patient_cursor'] == 1:
            break
    assert report['patient_counts'] == {'current': 1}
    highwater = report['seed_cursor']
    now[0] = report['proof_valid_until']
    retry = _replay(store, cfg, limit=1)
    assert retry['complete'] is False and retry['patient_cursor'] == 1
    assert retry['patient_counts'] == {'current': 1} and retry['seed_cursor'] == highwater
    assert _waiting(store, cfg, limit=1)['complete'] is True
    assert _job(store, 1) is None and _job(store, 2, 2) is None


def _saved_old_completion(store, *, phase='complete', malformed=False):
    with drain._sched_update(store) as sched:
        old = dict(sched['inference_reprocess'])
        old.update(phase=phase, complete=phase == 'complete',
                   patient_counts={'current': 'bad' if malformed else 1, 'held': 2},
                   waiting_reasons={'messages': {'failed': 1}, 'patients': {'held': 2}},
                   remaining_stages=['source_or_patient_proof'] if phase == 'waiting' else [])
        old.pop('proof_status', None)
        old.pop('proof_reason', None)
        old.pop('proof_contract', None)
        sched['inference_reprocess'] = old
    return old


@pytest.mark.parametrize('phase', ['complete', 'waiting'])
def test_old_bookmark_waits_without_losing_results_or_reopening_jobs(store, monkeypatch, phase):
    import patient_context_refresh
    import rollup

    _save(store)
    store.semantic_seed(1, [1], {'source': 'synthetic-old'})
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='failed', attempts=6 WHERE kind='semantic'")
    store.artifact_add('patient_rollup', '{"synthetic":"preserve"}', project_id=1,
                       meta={VERSION_KEY: CURRENT_VERSION})
    monkeypatch.setattr(semantic_store, 'reprocess_target_state', lambda *args, **kwargs: 'current')
    monkeypatch.setattr(patient_context_refresh, 'inference_coverage', lambda *args: {
        VERSION_KEY: CURRENT_VERSION, 'complete': True})
    monkeypatch.setattr(rollup, 'rebuild', lambda *args, **kwargs: pytest.fail('rollup must stay unchanged'))
    report = _waiting(store)
    assert report['patient_counts'] == {'rollup_unverified': 1}
    _saved_old_completion(store, phase=phase)
    before_job = dict(_job(store))
    before_rows = [tuple(row) for row in store.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')]
    before_outbox = [tuple(row) for row in store.db.execute('SELECT * FROM notify_outbox ORDER BY event_id')]
    report = _replay(store)
    assert report['phase'] == 'waiting' and report['complete'] is False and report['processed'] == 0
    assert report['patient_counts'] == {'rollup_unverified': 1, 'held': 2}
    assert report['waiting_reasons'] == {'messages': {'failed': 1},
        'patients': {'held': 2, 'rollup_unverified': 1}}
    assert report['proof_status'] == 'rollup_freshness_unverified'
    assert report['proof_reason'] == '患者集約の現行性を確認できません'
    assert 'rollup_freshness_witness' in report['remaining_stages']
    if phase == 'waiting':
        assert 'source_or_patient_proof' in report['remaining_stages']
    # The old bookmark cannot certify the new proof contract. Revalidate it
    # once without reopening the unchanged failed job or replacing its cache.
    again = _waiting(store)
    assert again['phase'] == 'waiting' and again['complete'] is False
    for _ in range(3):
        assert _replay(store)['processed'] == 0
    assert dict(_job(store)) == before_job
    assert [tuple(row) for row in store.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')] == before_rows
    assert [tuple(row) for row in store.db.execute('SELECT * FROM notify_outbox ORDER BY event_id')] == before_outbox


def test_malformed_old_patient_count_is_not_promoted_or_rewritten(store):
    _save(store)
    _waiting(store)
    before = _saved_old_completion(store, malformed=True)
    result = _replay(store)
    assert result == {'status': 'invalid_progress', 'complete': False}
    assert drain._sched_state(store)['inference_reprocess'] == before


def test_old_completion_downgrade_checks_concurrent_epoch(store, monkeypatch):
    _save(store)
    _waiting(store)
    before = _saved_old_completion(store)
    original = drain._sched_update

    @contextmanager
    def race(ledger):
        with original(ledger) as sched:
            sched['source_epoch'] = sched.get('source_epoch', 0) + 1
        with original(ledger) as sched:
            yield sched

    monkeypatch.setattr(drain, '_sched_update', race)
    monkeypatch.setattr(semantic_drain_accounting, '_sched_update', drain._sched_update)
    monkeypatch.setattr(semantic_due_selection, '_sched_update', drain._sched_update)
    monkeypatch.setattr(semantic_reprocess, '_sched_update', drain._sched_update)
    result = _replay(store)
    assert result == {'status': 'source_changed', 'complete': False, 'processed': 0}
    assert drain._sched_state(store)['inference_reprocess'] == before


def test_empty_scope_cannot_claim_unproved_rollup_completion(store):
    with store.db:
        store.db.execute('DELETE FROM patients')
    report = _waiting(store)
    assert report['phase'] == 'waiting' and report['complete'] is False
    assert report['coverage']['counts'] == {} and report['patient_counts'] == {}
    assert report['proof_status'] == 'rollup_freshness_unverified'


def test_incomplete_patient_proof_does_not_block_existing_semantic_job(store, monkeypatch):
    from semantic_testkit import _FakeJev

    _save(store)
    store.semantic_seed(1, [1], {'source': 'synthetic-existing-job'})
    report = _waiting(store)
    assert report['proof_status'] == 'incomplete'
    before_attempts = _job(store)['attempts']
    outbox = [tuple(row) for row in store.db.execute('SELECT * FROM notify_outbox ORDER BY event_id')]
    processed = []

    def existing(ledger, _scfg, job, *args, **kwargs):
        processed.append(job['job_id'])
        assert runtime.transition(ledger, runtime.JobToken.from_row(job), 'done')
        return 'done'

    monkeypatch.setattr(drain, '_process_job', existing)
    result = {'errors': []}
    output = drain.run_due(store, _cfg(loop_mode='off'), result, time.monotonic() + 300,
                           jev_client=_FakeJev(), llm_fn=lambda *a, **kw: None, max_jobs=1)
    assert processed == [_job(store)['job_id']] and _job(store)['state'] == 'done'
    assert _job(store)['attempts'] == before_attempts
    assert output['inference_reprocess']['complete'] is False
    assert output['inference_reprocess']['proof_status'] == 'incomplete'
    assert [tuple(row) for row in store.db.execute('SELECT * FROM notify_outbox ORDER BY event_id')] == outbox


def test_continuous_arrivals_and_adoptions_do_not_starve_the_existing_keyset(store,monkeypatch):
    for mid in range(1,121):
        _save(store,mid)
    monkeypatch.setattr(drain,'_process_job',lambda *a,**k: pytest.fail('planner dispatched an API worker'))
    monkeypatch.setattr(drain,'_reprocess_patient_state',lambda *a: 'pending')
    monkeypatch.setattr(semantic_reprocess, '_reprocess_patient_state', drain._reprocess_patient_state)
    uncapped = _cfg(loop_mode='off', reprocess_daily_job_limit=0, reprocess_patient_daily_limit=0)
    previous = _replay(store,uncapped,limit=7)
    initial = dict(_job(store,1))
    assert previous['cursor']==7 and previous['upper']==120
    seed_highwaters = [previous['seed_cursor']]
    for arrival in range(60):
        _save(store,1000+arrival)
        store.db.execute('BEGIN IMMEDIATE')
        with store.db:
            store.bump_inference_analysis_epoch_tx()
        report = _replay(store,uncapped,limit=7)
        assert report['processed']<=7 and not report['complete']
        if report['phase']==previous['phase'] and report['upper']==previous['upper']:
            assert report['cursor']>=previous['cursor']
        seed_highwaters.append(report['seed_cursor'])
        previous = report
    assert seed_highwaters==sorted(seed_highwaters)
    assert _job(store,120) is not None
    assert dict(_job(store,1))==initial  # No repeated seed or new attempt generation for unchanged input.
    assert report['seed_cursor']>=120 and report['future_upper']==1059
    assert report['tail_pending'] is True
    assert any(_job(store,mid) is not None for mid in range(1000,1060))


@pytest.mark.parametrize('blocked,wanted', [('done','repair_required'),('failed','failed'),('paused','paused')])
def test_same_epoch_waiting_does_not_walk_or_reseed_blocked_inputs(store,monkeypatch,blocked,wanted):
    _save(store)
    _replay(store)
    if blocked=='paused':
        store.artifact_add('semantic_control','paused',project_id=1)
    else:
        token = runtime.JobToken.from_row(_job(store))
        assert runtime.transition(store,token,blocked)
    before = dict(_job(store))
    report = _waiting(store)
    assert report['phase']=='waiting' and report['coverage']['counts']=={wanted:1}
    monkeypatch.setattr(semantic_store,'reprocess_target_state',lambda *a, **kw: pytest.fail('stable waiting rescanned a message'))
    monkeypatch.setattr(drain,'_reprocess_patient_state',lambda *a: pytest.fail('stable waiting rescanned a patient'))
    monkeypatch.setattr(semantic_reprocess, '_reprocess_patient_state', drain._reprocess_patient_state)
    for _ in range(10):
        same = _replay(store,limit=1)
        assert same['phase']=='waiting' and same['processed']==0 and not same['complete']
    assert dict(_job(store))==before


def test_done_same_input_is_not_reopened_even_by_an_explicit_replay_seed(store):
    _save(store)
    _replay(store)
    assert runtime.transition(store,runtime.JobToken.from_row(_job(store)),'done')
    before = dict(_job(store))
    _waiting(store)
    generation = runtime.execution_generation(semantic_policy.runtime_config(_cfg(loop_mode='off'))[0])
    with store.db:
        store.semantic_seed_tx(1,[1],{'source':'inference_reprocess','notification_free':True,
                                     'inference_generation':generation},
            _source_generation=store._semantic_source_generation(1,1))
    assert dict(_job(store))==before
    assert _replay(store)['waiting_reasons']['messages']=={'repair_required':1}


@pytest.mark.parametrize('change', ['source','meaning'])
def test_only_a_new_source_or_meaning_generation_reopens_an_evaluated_input(store,change):
    _save(store)
    _replay(store)
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='failed',attempts=6 WHERE kind='semantic'")
    _waiting(store)
    before = dict(_job(store))
    scoped = _cfg(loop_mode='off',project_ids=[1])
    _waiting(store,scoped)
    assert dict(_job(store))==before
    if change=='source':
        store.save_messages([_message(1,body='完全合成の新しい意味を持つ原文です。')],project_id=1)
        cfg = scoped
    else:
        cfg = _cfg(loop_mode='off',project_ids=[1],calibration_version='synthetic-test-v2')
        assert runtime.execution_generation(semantic_policy.runtime_config(cfg)[0]) != runtime.execution_generation(semantic_policy.runtime_config(scoped)[0])
    _replay(store,cfg)
    current = _job(store)
    assert current['state']=='pending' and current['attempts']==0
    assert json.loads(current['payload'])['generation']!=json.loads(before['payload'])['generation']


@pytest.mark.parametrize('terminal,repairable,wanted', [(1,0,'terminal_gap'),(0,1,'repair_pending')])
def test_patient_dependency_taxonomy_is_not_a_runnable_message_or_current_proof(store,monkeypatch,terminal,repairable,wanted):
    import patient_context_refresh
    _save(store)
    monkeypatch.setattr(semantic_store,'reprocess_target_state',lambda *a, **kw: 'current')
    monkeypatch.setattr(patient_context_refresh,'inference_coverage',lambda *a: {
        VERSION_KEY:CURRENT_VERSION,'complete':False,'publication_eligible':False,'status':'dependency_gap',
        'sources':dict.fromkeys(('total','eligible','scanned','audited','pending','held','failed','incomplete','excluded'),0),
        'dependencies':{'complete':False,'gaps':1,'coverage':{'terminal':terminal,'repairable':repairable,
                        'reasons':{'synthetic_gap':1}}}})
    report = _waiting(store)
    assert report['phase']=='waiting' and not report['complete']
    assert report['patient_counts']=={wanted:1} and report['waiting_reasons']['patients']=={wanted:1}
    assert _job(store) is None
    assert _replay(store)['processed']==0


def test_job_state_epoch_tracks_real_transitions_not_heartbeat_redundancy_or_stale_tokens(store):
    _save(store)
    _replay(store)
    token = runtime.JobToken.from_row(_job(store))
    assert runtime.transition(store,token,'defer')
    assert drain._sched_state(store).get('job_state_epoch',0)==0
    assert runtime.transition(store,runtime.JobToken.from_row(_job(store)),'done')
    assert drain._sched_state(store)['job_state_epoch']==1
    assert not runtime.transition(store,token,'failed')
    assert drain._sched_state(store)['job_state_epoch']==1
    assert runtime.transition(store,runtime.JobToken.from_row(_job(store)),'done')
    assert drain._sched_state(store)['job_state_epoch']==1
    assert runtime.transition(store,runtime.JobToken.from_row(_job(store)),'failed')
    assert drain._sched_state(store)['job_state_epoch']==2
    sched = drain._sched_state(store)
    assert sched.get('source_epoch',0)==0 and sched.get('analysis_epoch',0)==0


def test_job_state_transition_and_epoch_roll_back_together(store):
    _save(store)
    _replay(store)
    token = runtime.JobToken.from_row(_job(store))
    before_job, before_sched = dict(_job(store)), drain._sched_state(store)
    with pytest.raises(RuntimeError,match='synthetic_rollback'):
        with store.db:
            assert runtime.transition_tx(store,token,'done')
            assert drain._sched_state(store)['job_state_epoch']==1
            raise RuntimeError('synthetic_rollback')
    assert dict(_job(store))==before_job and drain._sched_state(store)==before_sched


def test_job_state_change_during_planning_is_fenced_without_losing_the_saved_cursor(store,monkeypatch):
    _save(store)
    _replay(store)
    before = drain._sched_state(store)['inference_reprocess']
    observe = drain._reprocess_target_state
    changed = []
    def concurrent(*args, **kwargs):
        result = observe(*args, **kwargs)
        if not changed:
            assert runtime.transition(store,runtime.JobToken.from_row(_job(store)),'done')
            changed.append(True)
        return result
    monkeypatch.setattr(semantic_store,'reprocess_target_state',concurrent)
    report = _replay(store)
    assert report['status']=='source_changed' and report['processed']==0
    assert drain._sched_state(store)['inference_reprocess']==before
    assert drain._sched_state(store)['job_state_epoch']==1
    done = dict(_job(store))
    _replay(store)
    assert dict(_job(store))==done


@pytest.mark.parametrize('value', ['broken',True,-1,2**63-1])
def test_invalid_or_overflow_job_epoch_refuses_completion_without_resetting_it(store,value):
    _save(store)
    _replay(store)
    sched = drain._sched_state(store)
    sched['job_state_epoch']=value
    drain._sched_write(store,sched)
    assert runtime.transition(store,runtime.JobToken.from_row(_job(store)),'done')
    after = drain._sched_state(store)
    assert after['job_state_epoch']==value and after['job_state_epoch_invalid'] is True
    assert _replay(store)['status']=='invalid_source_epoch'


@pytest.mark.parametrize('inactive', ['missing','no_replay'])
def test_job_transition_never_creates_a_replay_or_epoch_without_an_active_bookmark(store,inactive):
    _save(store)
    store.semantic_seed(1,[1],{'source':'synthetic-job'})
    if inactive=='no_replay':
        drain._sched_write(store,{'other_owner':7})
    before = drain._sched_state(store)
    assert runtime.transition(store,runtime.JobToken.from_row(_job(store)),'done')
    assert drain._sched_state(store)==before


@pytest.mark.parametrize('start_offset', [60, 12 * 3600, 86400 - 1])
def test_initial_replay_resumes_across_midnight_with_budget_and_deadline(store, monkeypatch, start_offset):
    """The first saved-source pass is resumable at any hour; this is not a daily barrier."""
    from ledger import Ledger
    from semantic_jev import JevError

    for mid in (1, 2, 3):
        _save(store, mid)
    db_path = store.db.execute('PRAGMA database_list').fetchone()[2]
    start_day = semantic_store._jst_day_start(1_800_000_000)
    clock = [start_day + start_offset]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    cfg = _cfg(loop_mode='off', budget=3000)

    store.artifact_add('semantic_usage', '{}', meta={'jev_requests': 2999})
    reserve = runtime.manual_usage_reserver(store, operation='jev_value', daily_request_budget=3000)
    reserve({'synthetic': True}, 1)
    assert semantic_store.jev_usage_today(store) == 3000
    with pytest.raises(JevError) as error:
        reserve({'synthetic': True}, 1)
    assert error.value.kind == 'budget_exceeded' and error.value.detail == 'daily_cap'
    old_usage = [tuple(row) for row in store.db.execute(
        "SELECT artifact_id,meta,created_at FROM artifacts WHERE kind='semantic_usage' ORDER BY artifact_id")]

    first = _replay(store, cfg, limit=1, deadline=time.monotonic() + 60)
    assert first['phase'] == 'seed' and first['cursor'] == first['seed_cursor'] == 1
    assert first['processed'] == 1 and first['complete'] is False
    first_payload = _job(store, 1)['payload']
    store.close()

    clock[0] = start_day + 86400
    reopened = Ledger(db_path)
    try:
        assert drain._sched_state(reopened)['inference_reprocess']['cursor'] == 1
        paused = _replay(reopened, cfg, limit=1, deadline=time.monotonic() - 1)
        assert paused['phase'] == 'seed' and paused['cursor'] == paused['seed_cursor'] == 1
        assert paused['processed'] == 0 and paused['complete'] is False
        assert _job(reopened, 1)['payload'] == first_payload and _job(reopened, 2) is None
        assert semantic_store.jev_usage_today(reopened) == 0
        assert ([tuple(row) for row in reopened.db.execute(
            "SELECT artifact_id,meta,created_at FROM artifacts WHERE kind='semantic_usage' ORDER BY artifact_id")]
            == old_usage)

        resumed = _replay(reopened, cfg, limit=1, deadline=time.monotonic() + 60)
        assert resumed['phase'] == 'seed' and resumed['cursor'] == resumed['seed_cursor'] == 2
        assert resumed['processed'] == 1 and resumed['complete'] is False
        assert _job(reopened, 1)['payload'] == first_payload and _job(reopened, 2) is not None
        next_reserve = runtime.manual_usage_reserver(reopened, operation='jev_value', daily_request_budget=3000)
        next_reserve({'synthetic': True}, 1)
        assert semantic_store.jev_usage_today(reopened) == 1
        assert ([tuple(row) for row in reopened.db.execute(
            "SELECT artifact_id,meta,created_at FROM artifacts WHERE kind='semantic_usage' ORDER BY artifact_id")][:2]
            == old_usage)
    finally:
        reopened.close()


def test_continuous_patient_and_reference_arrivals_finish_each_bounded_walk(store, monkeypatch):
    import rollup
    for mid in range(1, 13):
        _save(store, mid)
    monkeypatch.setattr(drain, '_reprocess_patient_state', lambda *args: 'pending')
    monkeypatch.setattr(semantic_reprocess, '_reprocess_patient_state', drain._reprocess_patient_state)
    previous = _replay(store, limit=2)
    initial_upper = previous['upper']
    seen_patient_walk = False
    for arrival in range(60):
        pid = 100 + arrival
        _patient(store, pid)
        _save(store, 1000 + arrival, pid)
        store.artifact_add(rollup.REF_KIND, '{}', project_id=pid, message_id=1000 + arrival)
        report = _replay(store, limit=2)
        assert report['processed'] <= 2 and not report['complete']
        if report['phase'] == previous['phase'] == 'verify' and report['upper'] == previous['upper']:
            assert report['cursor'] >= previous['cursor']
        if report['phase'] == previous['phase'] == 'verify_patients' and report['patient_upper'] == previous['patient_upper']:
            assert report['patient_cursor'] >= previous['patient_cursor']
        seen_patient_walk |= report['phase'] == 'verify_patients'
        previous = report
    assert seen_patient_walk and report['seed_cursor'] >= initial_upper
    assert _job(store, 12) is not None
    assert any(_job(store, 1000 + n, 100 + n) is not None for n in range(60))


def test_model_change_mid_verification_finishes_the_fixed_range_without_completion(store, monkeypatch):
    cfg = _completed_source(store, monkeypatch)
    for pid in range(2, 5):
        _patient(store, pid)
        _completed_source(store, monkeypatch, cfg=cfg, pid=pid, mid=pid)
    for _ in range(12):
        report = _replay(store, cfg, limit=1)
        if report['phase'] == 'verify' and report['cursor'] == 1:
            break
    assert report['phase'] == 'verify' and report['cursor'] == 1
    changed = {**cfg, 'local_llm': {'model': 'synthetic-next-model'}}
    advanced = _replay(store, changed, limit=1)
    assert advanced['phase'] == 'verify' and advanced['cursor'] == 2
    assert advanced['dirty'] and not advanced['complete']
    for _ in range(12):
        advanced = _replay(store, changed, limit=1)
        assert not advanced['complete']
        if advanced['phase'] == 'verify' and advanced['cursor'] == 0:
            break
    assert advanced['phase'] == 'verify' and advanced['cursor'] == 0


def _current_synthetic_patient(_ledger, _row, _cfg, _scfg, witness):
    checked = time.time()
    witness.update(checked_at=checked, valid_until=checked + 3600)
    return 'current'


@pytest.mark.parametrize('with_attachment', [False, True])
def test_full_empty_body_is_blocked_without_admission_and_text_revision_resumes(store, monkeypatch, with_attachment):
    store.save_messages([_message(1, body='')], project_id=1)
    row = store.db.execute('SELECT body_state,body_text FROM messages WHERE message_id=1').fetchone()
    assert tuple(row) == ('full', '')
    if with_attachment:
        with store.db:
            store.db.execute("INSERT INTO attachments(message_id,file_id,name,state) VALUES(1,'synthetic','synthetic.pdf','pending')")
    outbox = [tuple(row) for row in store.db.execute('SELECT * FROM notify_outbox')]
    monkeypatch.setattr(drain, '_reprocess_patient_state', _current_synthetic_patient)
    monkeypatch.setattr(semantic_reprocess, '_reprocess_patient_state', drain._reprocess_patient_state)
    original = semantic_store.thread_bundle
    monkeypatch.setattr(semantic_store, 'thread_bundle', lambda *args, **kwargs: pytest.fail('empty source was admitted'))
    report = _waiting(store)
    assert report['phase'] == 'waiting' and not report['complete']
    assert report['coverage']['counts'] == {'empty_body': 1}
    assert report['waiting_reasons']['messages'] == {'empty_body': 1}
    assert report['patient_counts'] == {'current': 1}
    assert _job(store) is None
    assert [tuple(row) for row in store.db.execute('SELECT * FROM notify_outbox')] == outbox
    monkeypatch.setattr(semantic_store, 'thread_bundle', original)
    store.save_messages([_message(1, body='完全合成の追記です。')], project_id=1)
    next_report = _waiting(store)
    assert next_report['coverage']['counts'] == {'pending': 1}
    assert not next_report['complete'] and _job(store)['state'] == 'pending'
    assert json.loads(_job(store)['payload'])['notification_free'] is True
    assert [tuple(row) for row in store.db.execute('SELECT * FROM notify_outbox')] == outbox


@pytest.mark.parametrize(('state', 'body'), [
    ('full', None), (None, ''), ('unknown', ''), ('partial', ''), ('snippet', ''),
])
def test_unavailable_empty_or_null_body_is_not_reported_as_acquired_empty(store, state, body):
    store.save_messages([_message(1, body='')], project_id=1)
    with store.db:
        store.db.execute('UPDATE messages SET body_state=?,body_text=? WHERE message_id=1', (state, body))
    report = _waiting(store)
    assert report['coverage']['counts'] == {'body_unavailable': 1}
    assert report['waiting_reasons']['messages'] == {'body_unavailable': 1}
    assert not report['complete'] and _job(store) is None


def test_old_waiting_classification_is_rechecked_without_reopening_existing_attempts(store, monkeypatch):
    _save(store)
    _replay(store)
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='failed',attempts=3 WHERE kind='semantic'")
    store.save_messages([_message(2, body='')], project_id=1)
    monkeypatch.setattr(drain, '_reprocess_patient_state', _current_synthetic_patient)
    monkeypatch.setattr(semantic_reprocess, '_reprocess_patient_state', drain._reprocess_patient_state)
    original_target = drain._reprocess_target_state
    original_generation = drain._reprocess_proof_generation
    def old_target(*args, **kwargs):
        state = original_target(*args, **kwargs)
        return 'body_unavailable' if state == 'empty_body' else state

    monkeypatch.setattr(semantic_store, 'reprocess_target_state', old_target)
    monkeypatch.setattr(drain, '_reprocess_proof_generation', lambda *args: original_generation(*args) + '-old')
    monkeypatch.setattr(semantic_reprocess, '_reprocess_proof_generation', drain._reprocess_proof_generation)
    old = _waiting(store, limit=1)
    assert old['coverage']['counts'] == {'failed': 1, 'body_unavailable': 1}
    before_job = dict(_job(store))
    before_outbox = [tuple(row) for row in store.db.execute('SELECT * FROM notify_outbox')]
    monkeypatch.setattr(semantic_store, 'reprocess_target_state', original_target)
    monkeypatch.setattr(drain, '_reprocess_proof_generation', original_generation)
    monkeypatch.setattr(semantic_reprocess, '_reprocess_proof_generation', drain._reprocess_proof_generation)
    rechecked = _waiting(store, limit=1)
    assert rechecked['coverage']['counts'] == {'failed': 1, 'empty_body': 1}
    assert rechecked['waiting_reasons']['messages'] == {'failed': 1, 'empty_body': 1}
    assert rechecked['seed_cursor'] == old['seed_cursor'] and not rechecked['complete']
    assert dict(_job(store)) == before_job and _job(store, 2) is None
    assert [tuple(row) for row in store.db.execute('SELECT * FROM notify_outbox')] == before_outbox


def _current_execution():
    scfg, errors = semantic_policy.runtime_config(_cfg(loop_mode='off'))
    assert not errors
    return runtime.execution_generation(scfg)


def _stale_contract(store, mid=1, pid=1, **extra):
    """Turn the auto-seeded job into a pending contract=1 row bound to a
    foreign execution generation."""
    row = _job(store, mid, pid)
    assert row is not None
    pl = json.loads(row['payload'])
    pl['execution_contract'] = 1
    pl['execution_generation'] = 'f' * 64
    pl.update(extra)
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET payload=? WHERE job_id=?',
                         (json.dumps(pl, ensure_ascii=False, sort_keys=True),
                          row['job_id']))
    return row['job_id']


def _wait_bulk(store):
    report = {}
    for _ in range(6):
        report = _replay(store)
        if report.get('phase') in ('waiting', 'complete'):
            break
    assert report.get('phase') in ('waiting', 'complete')
    return report


def _sched_progress(store):
    return drain._sched_state(store).get('inference_reprocess')


def test_drain_repairs_stale_execution_head_and_reaches_lookahead(store, monkeypatch):
    from semantic_testkit import _FakeJev
    for mid in range(1, 13):
        _save(store, mid)
    _wait_bulk(store)
    _stale_contract(store, 1)
    processed = []

    def fake_process(ledger, scfg, job, *args, **kwargs):
        pl = runtime.parse_payload(job)
        if (pl.get('execution_contract') == 1
                and pl.get('execution_generation')
                != runtime.execution_generation(scfg)):
            return 'stale'
        processed.append(job['job_id'])
        assert runtime.transition(ledger, runtime.JobToken.from_row(job), 'done')
        return 'done'

    monkeypatch.setattr(drain, '_process_job', fake_process)
    result = {'errors': []}
    drain.run_due(store, _cfg(loop_mode='off'), result, time.monotonic() + 300,
                  jev_client=_FakeJev(), llm_fn=lambda *a, **kw: None,
                  max_jobs=12)
    assert len(processed) == 12
    repaired = json.loads(_job(store, 1)['payload'])
    assert _job(store, 1)['state'] == 'done'
    assert repaired['execution_generation'] == _current_execution()
    assert repaired['execution_contract'] == 1


def test_reprocess_job_repairs_once_and_preserves_scope_and_provenance(store):
    _save(store)
    _wait_bulk(store)
    job_id = _stale_contract(store, 1, manual_attempt_limit=3, eligible=True)
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET attempts=3 WHERE job_id=?',
                         (job_id,))
    row = store.db.execute('SELECT * FROM fetch_jobs WHERE job_id=?',
                           (job_id,)).fetchone()
    before_outbox = [tuple(r) for r in store.db.execute('SELECT * FROM notify_outbox')]
    before_artifacts = store.db.execute('SELECT COUNT(*) FROM artifacts').fetchone()[0]
    cursor_before = _sched_progress(store)
    report = semantic_reprocess.reprocess_job(store, _cfg(loop_mode='off'),
                                              dict(row), deadline=time.monotonic() + 60)
    assert report['status'] == 'repaired' and report['processed'] == 1
    after = _job(store, 1)
    pl = json.loads(after['payload'])
    assert after['state'] == 'pending' and after['attempts'] == 0
    assert pl['execution_generation'] == _current_execution()
    assert pl['execution_contract'] == 1 and pl['reprocess_only'] is True
    assert pl['reprocess_reasons'] == ['stale_execution_generation']
    assert pl['targets'] == [1] and pl['source_generation']
    assert 'manual_attempt_limit' not in pl
    assert _sched_progress(store) == cursor_before
    assert [tuple(r) for r in store.db.execute('SELECT * FROM notify_outbox')] == before_outbox
    assert store.db.execute('SELECT COUNT(*) FROM artifacts').fetchone()[0] == before_artifacts
    # A second call sees the new generation: same-ID new-generation is not stale.
    again = semantic_reprocess.reprocess_job(store, _cfg(loop_mode='off'),
                                             dict(after), deadline=time.monotonic() + 60)
    assert again['status'] == 'not_stale'
    assert json.loads(_job(store, 1)['payload']) == pl


def test_reprocess_job_records_source_change_with_execution_change(store):
    _save(store)
    _wait_bulk(store)
    _stale_contract(store, 1, source_generation='synthetic-stale-source')
    row = dict(_job(store, 1))
    report = semantic_reprocess.reprocess_job(store, _cfg(loop_mode='off'),
                                              row, deadline=time.monotonic() + 60)
    assert report['status'] == 'repaired'
    payload = json.loads(_job(store, 1)['payload'])
    assert payload['reprocess_reasons'] == [
        'stale_execution_generation', 'stale_source_generation']


def test_reprocess_job_reply_only_targets_are_not_expanded(store):
    _save(store, 1)
    _save(store, 2, parent=1)
    _wait_bulk(store)
    row = _job(store, 1)
    pl = json.loads(row['payload'])
    pl['targets'] = [2]
    pl['execution_contract'] = 1
    pl['execution_generation'] = 'f' * 64
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET payload=? WHERE job_id=?',
                         (json.dumps(pl), row['job_id']))
    row = dict(_job(store, 1))
    report = semantic_reprocess.reprocess_job(store, _cfg(loop_mode='off'),
                                              row, deadline=time.monotonic() + 60)
    assert report['status'] == 'repaired'
    after = json.loads(_job(store, 1)['payload'])
    assert after['targets'] == [2]


def test_reprocess_job_out_of_scope_permission_and_held(store):
    import semantic_intake_hold as hold
    _save(store)
    _wait_bulk(store)
    _stale_contract(store, 1)
    row = dict(_job(store, 1))
    scoped = semantic_reprocess.reprocess_job(
        store, _cfg(loop_mode='off', project_ids=[2]), row,
        deadline=time.monotonic() + 60)
    assert scoped['status'] == 'excluded'
    store.db.execute('UPDATE patients SET fetch_reason=? WHERE project_id=1',
                     ('forbidden',))
    store.db.commit()
    denied = semantic_reprocess.reprocess_job(store, _cfg(loop_mode='off'), row,
                                              deadline=time.monotonic() + 60)
    assert denied['status'] == 'excluded'
    store.db.execute('UPDATE patients SET fetch_reason=NULL WHERE project_id=1')
    store.db.commit()
    with store.db:
        hold.hold_tx(store, 1, 1, [1],
                     {'source': 'history_import', 'notification_free': True},
                     source_generation=store._semantic_source_generation(1, 1))
    held = semantic_reprocess.reprocess_job(store, _cfg(loop_mode='off'), row,
                                            deadline=time.monotonic() + 60)
    assert held['status'] == 'held'
    assert json.loads(_job(store, 1)['payload'])['execution_generation'] == 'f' * 64


def test_reprocess_job_paused_unverified_and_guards(store, monkeypatch):
    _save(store)
    _save(store, 2)
    _wait_bulk(store)
    _stale_contract(store, 1, targets=[999])
    _stale_contract(store, 2)
    row = dict(_job(store, 1))
    bad = semantic_reprocess.reprocess_job(store, _cfg(loop_mode='off'), row,
                                           deadline=time.monotonic() + 60)
    assert bad['status'] == 'unverified'
    assert json.loads(_job(store, 1)['payload'])['execution_generation'] == 'f' * 64
    row2 = dict(_job(store, 2))
    store.artifact_add('semantic_control', 'paused', project_id=1)
    paused = semantic_reprocess.reprocess_job(store, _cfg(loop_mode='off'), row2,
                                              deadline=time.monotonic() + 60)
    assert paused['status'] == 'paused'
    off = semantic_reprocess.reprocess_job(store, _cfg(mode='off'), row2,
                                           deadline=time.monotonic() + 60)
    assert off['status'] == 'off'
    late = semantic_reprocess.reprocess_job(store, _cfg(loop_mode='off'), row2,
                                            deadline=time.monotonic() - 1)
    assert late['status'] == 'deadline'


def test_reprocess_job_source_changed_when_job_mutates_under_fence(store, monkeypatch):
    _save(store)
    _wait_bulk(store)
    _stale_contract(store, 1)
    row = dict(_job(store, 1))
    real = semantic_reprocess._reservation_sched

    def tamper(ledger):
        sched, entries = real(ledger)
        ledger.db.execute('UPDATE fetch_jobs SET attempts=attempts+1 WHERE job_id=?',
                          (row['job_id'],))
        return sched, entries

    monkeypatch.setattr(semantic_reprocess, '_reservation_sched', tamper)
    report = semantic_reprocess.reprocess_job(store, _cfg(loop_mode='off'), row,
                                              deadline=time.monotonic() + 60)
    assert report['status'] == 'source_changed'
    assert json.loads(_job(store, 1)['payload'])['execution_generation'] == 'f' * 64


def test_drain_repairs_at_most_one_root_per_pass(store, monkeypatch):
    from semantic_testkit import _FakeJev
    _save(store, 1)
    _save(store, 2)
    _wait_bulk(store)
    _stale_contract(store, 1)
    _stale_contract(store, 2)
    held_before = tuple(_job(store, 2))
    processed = []

    def fake_process(ledger, scfg, job, *args, **kwargs):
        pl = runtime.parse_payload(job)
        assert not (pl.get('execution_contract') == 1
                    and pl.get('execution_generation')
                    != runtime.execution_generation(scfg)), \
            'stale-execution job reached processing'
        processed.append(job['job_id'])
        assert runtime.transition(ledger, runtime.JobToken.from_row(job), 'done')
        return 'done'

    monkeypatch.setattr(drain, '_process_job', fake_process)
    result = {'errors': []}
    drain.run_due(store, _cfg(loop_mode='off'), result, time.monotonic() + 300,
                  jev_client=_FakeJev(), llm_fn=lambda *a, **kw: None, max_jobs=4)
    gens = {m: json.loads(_job(store, m)['payload'])['execution_generation']
            for m in (1, 2)}
    assert sorted(gens.values()).count('f' * 64) == 1
    assert _current_execution() in gens.values()
    assert len(processed) == 1
    assert 'semantic_repair_deferred' in result['errors']
    assert tuple(_job(store, 2)) == held_before
    # the designed one-repair-per-pass wait is deferred work, not a fault:
    # the run stays partial (errors non-empty) but health is not degraded
    from collection_diagnostics import classify
    assert {classify(e) for e in result['errors']} == {'deferred'}
    assert 'stage_errors' not in _stage_error_reasons(store, result['errors'])


def test_drain_holds_unverified_repair_candidate(store, monkeypatch):
    from semantic_testkit import _FakeJev
    _save(store)
    _wait_bulk(store)
    _stale_contract(store, 1, targets=[999])
    calls = []

    def fake_process(ledger, scfg, job, *args, **kwargs):
        calls.append(job['job_id'])
        return 'done'

    monkeypatch.setattr(drain, '_process_job', fake_process)
    result = {'errors': []}
    output = drain.run_due(store, _cfg(loop_mode='off'), result,
                           time.monotonic() + 300, jev_client=_FakeJev(),
                           llm_fn=lambda *a, **kw: None, max_jobs=4)
    assert calls == []
    assert output.get('payload_hold_count') == 1
    assert 'semantic: execution_repair_unverified' in result['errors']
    assert json.loads(_job(store, 1)['payload'])['execution_generation'] == 'f' * 64
    # unverified evidence is a real hold and must still degrade health
    assert 'stage_errors' in _stage_error_reasons(store, result['errors'])


def test_drain_repairs_one_root_and_defers_nine_stale(store, monkeypatch):
    """Ten stale-execution heads must not starve later current-generation
    jobs: one repair per pass, the rest take the bounded held cursor."""
    from semantic_testkit import _FakeJev
    for mid in range(1, 13):
        _save(store, mid)
    _wait_bulk(store)
    for mid in range(1, 11):
        _stale_contract(store, mid)
    processed = []

    def fake_process(ledger, scfg, job, *args, **kwargs):
        pl = runtime.parse_payload(job)
        assert not (pl.get('execution_contract') == 1
                    and pl.get('execution_generation')
                    != runtime.execution_generation(scfg)), \
            'stale-execution job reached processing'
        processed.append(job['job_id'])
        assert runtime.transition(ledger, runtime.JobToken.from_row(job), 'done')
        return 'done'

    monkeypatch.setattr(drain, '_process_job', fake_process)
    result = {'errors': []}
    output = drain.run_due(store, _cfg(loop_mode='off'), result,
                           time.monotonic() + 300, jev_client=_FakeJev(),
                           llm_fn=lambda *a, **kw: None, max_jobs=12)
    assert len(processed) == 3
    assert output.get('payload_hold_count') == 9
    gens = {m: json.loads(_job(store, m)['payload'])['execution_generation']
            for m in range(1, 11)}
    assert sorted(gens.values()).count('f' * 64) == 9
    assert sorted(gens.values()).count(_current_execution()) == 1


def test_drain_repairs_one_stale_root_per_pass_with_max_jobs_one(store, monkeypatch):
    """max_jobs=1 across repeated passes repairs exactly one stale root each
    pass and never lets a stale row reach processing."""
    from semantic_testkit import _FakeJev
    for mid in range(1, 4):
        _save(store, mid)
    _wait_bulk(store)
    for mid in range(1, 4):
        _stale_contract(store, mid)
    processed = []

    def fake_process(ledger, scfg, job, *args, **kwargs):
        pl = runtime.parse_payload(job)
        assert not (pl.get('execution_contract') == 1
                    and pl.get('execution_generation')
                    != runtime.execution_generation(scfg)), \
            'stale-execution job reached processing'
        processed.append(job['job_id'])
        assert runtime.transition(ledger, runtime.JobToken.from_row(job), 'done')
        return 'done'

    monkeypatch.setattr(drain, '_process_job', fake_process)
    for _ in range(3):
        result = {'errors': []}
        drain.run_due(store, _cfg(loop_mode='off'), result,
                      time.monotonic() + 300, jev_client=_FakeJev(),
                      llm_fn=lambda *a, **kw: None, max_jobs=1)
    assert len(processed) == 3
    for mid in range(1, 4):
        assert (json.loads(_job(store, mid)['payload'])
                ['execution_generation'] == _current_execution())


def test_reprocess_job_cfg_path_rereads_config_inside_transaction(store, monkeypatch):
    """cfg_path is re-read inside the adoption transaction: a config flip
    between the entry check and the write stops the seed."""
    import mcs_util
    _save(store)
    _wait_bulk(store)
    _stale_contract(store, 1)
    row = dict(_job(store, 1))
    calls = []

    def fake_load(path):
        calls.append(path)
        if len(calls) == 1:
            return _cfg(loop_mode='off')
        return _cfg(mode='off')

    monkeypatch.setattr(mcs_util, 'load_config', fake_load)
    report = semantic_reprocess.reprocess_job(
        store, _cfg(loop_mode='off'), row, deadline=time.monotonic() + 60,
        cfg_path='/synthetic/config.json')
    assert report['status'] == 'off'
    assert len(calls) == 2
    assert (json.loads(_job(store, 1)['payload'])
            ['execution_generation'] == 'f' * 64)


def test_reprocess_job_second_connection_write_fences_adoption(store, tmp_path):
    """A committed write on a second connection between the pre-transaction
    snapshot and lock acquisition must fence the adoption."""
    import ledger as ledger_mod
    import threading
    _save(store)
    _wait_bulk(store)
    _stale_contract(store, 1)
    row = dict(_job(store, 1))
    locked = threading.Event()

    def holder():
        other = ledger_mod.Ledger(str(tmp_path / 'ledger.db'))
        try:
            other.db.execute('BEGIN IMMEDIATE')
            other.db.execute(
                "UPDATE fetch_jobs SET next_try=next_try+1 "
                "WHERE kind='semantic_sched' AND project_id=0 AND message_id=0")
            locked.set()
            time.sleep(0.4)
            other.db.commit()
        finally:
            other.close()

    worker = threading.Thread(target=holder)
    worker.start()
    assert locked.wait(timeout=10)
    report = semantic_reprocess.reprocess_job(
        store, _cfg(loop_mode='off'), row, deadline=time.monotonic() + 60)
    worker.join(timeout=30)
    assert report['status'] == 'source_changed'
    assert (json.loads(_job(store, 1)['payload'])
            ['execution_generation'] == 'f' * 64)


def test_reprocess_job_deadline_covers_lock_wait(store, tmp_path):
    """BEGIN IMMEDIATE may wait behind another writer; the deadline is
    re-checked after the lock is held so an expired wait never seeds."""
    import ledger as ledger_mod
    import threading
    _save(store)
    _wait_bulk(store)
    _stale_contract(store, 1)
    row = dict(_job(store, 1))
    locked = threading.Event()

    def holder():
        other = ledger_mod.Ledger(str(tmp_path / 'ledger.db'))
        try:
            other.db.execute('BEGIN IMMEDIATE')
            locked.set()
            time.sleep(0.6)
            other.db.commit()
        finally:
            other.close()

    worker = threading.Thread(target=holder)
    worker.start()
    assert locked.wait(timeout=10)
    report = semantic_reprocess.reprocess_job(
        store, _cfg(loop_mode='off'), row, deadline=time.monotonic() + 0.3)
    worker.join(timeout=30)
    assert report['status'] == 'deadline'
    assert (json.loads(_job(store, 1)['payload'])
            ['execution_generation'] == 'f' * 64)


def test_reprocess_job_deadline_mid_adoption_rolls_back(store, monkeypatch):
    """A deadline expiring after the first adopt write must roll the whole
    adoption back — never commit a partially re-seeded job."""
    _save(store, 1)
    _save(store, 2, parent=1)
    _wait_bulk(store)
    _stale_contract(store, 1)
    row = dict(_job(store, 1))
    pl_before = row['payload']
    base_changes = store.db.total_changes
    real_monotonic = time.monotonic

    def expire_after_first_write():
        if store.db.total_changes > base_changes:
            return real_monotonic() + 10000
        return real_monotonic()

    monkeypatch.setattr(time, 'monotonic', expire_after_first_write)
    report = semantic_reprocess.reprocess_job(
        store, _cfg(loop_mode='off'), row,
        deadline=real_monotonic() + 60)
    assert report['status'] == 'deadline'
    after = _job(store, 1)
    assert after['payload'] == pl_before
    assert after['state'] == 'pending'


@pytest.mark.parametrize('contract,generation', [
    (True, 'f' * 64), (1.0, 'f' * 64), ('1', 'f' * 64),
    (1, ['not-a-hash']), (1, 'not-a-hash'), (1, None), (1, 12345)])
def test_reprocess_job_strict_contract_boundary(store, contract, generation):
    """Only int contract 1 plus a well-formed stored generation is
    auto-repaired; bool/float/string contracts and broken generations are
    unknown evidence and must be kept untouched."""
    _save(store)
    _wait_bulk(store)
    row = _job(store, 1)
    pl = json.loads(row['payload'])
    pl['execution_contract'] = contract
    pl['execution_generation'] = generation
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET payload=? WHERE job_id=?',
                         (json.dumps(pl), row['job_id']))
    fresh = dict(_job(store, 1))
    report = semantic_reprocess.reprocess_job(store, _cfg(loop_mode='off'),
                                              fresh, deadline=time.monotonic() + 60)
    assert report['status'] == 'not_stale'
    after = json.loads(_job(store, 1)['payload'])
    assert after['execution_contract'] == contract
    assert after['execution_generation'] == generation


@pytest.mark.parametrize('generation', [None, ['x'], 'not-a-hash', 12345])
def test_drain_holds_unverifiable_execution_contract(store, monkeypatch,
                                                     generation):
    """contract=1 without a verifiable stored generation is unknown
    evidence: the bounded held cursor keeps it away from the processor
    and the row is left untouched."""
    from semantic_testkit import _FakeJev
    _save(store)
    _wait_bulk(store)
    row = _job(store, 1)
    pl = json.loads(row['payload'])
    pl['execution_contract'] = 1
    if generation is None:
        pl.pop('execution_generation', None)
    else:
        pl['execution_generation'] = generation
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET payload=? WHERE job_id=?',
                         (json.dumps(pl), row['job_id']))
    processed = []

    def fake_process(ledger, scfg, job, *args, **kwargs):
        processed.append(job['job_id'])
        return 'done'

    monkeypatch.setattr(drain, '_process_job', fake_process)
    result = {'errors': []}
    output = drain.run_due(store, _cfg(loop_mode='off'), result,
                           time.monotonic() + 300, jev_client=_FakeJev(),
                           llm_fn=lambda *a, **kw: None, max_jobs=4)
    assert processed == []
    assert output.get('payload_hold_count') == 1
    assert json.loads(_job(store, 1)['payload']) == pl


def _set_execution_marker(store, mid, pid=1, **markers):
    """Rewrite only the execution marker keys of the seeded job payload."""
    row = _job(store, mid, pid)
    assert row is not None
    pl = json.loads(row['payload'])
    for key in ('execution_contract', 'execution_generation'):
        pl.pop(key, None)
    pl.update(markers)
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET payload=? WHERE job_id=?',
                         (json.dumps(pl, ensure_ascii=False, sort_keys=True),
                          row['job_id']))
    return row['job_id']


@pytest.mark.parametrize('markers', [
    {'execution_contract': True, 'execution_generation': 'CUR'},
    {'execution_contract': 1.0, 'execution_generation': 'CUR'},
    {'execution_contract': '1', 'execution_generation': 'CUR'},
    {'execution_contract': [1], 'execution_generation': 'CUR'},
    {'execution_contract': 2, 'execution_generation': 'CUR'},
    {'execution_contract': 0, 'execution_generation': 'CUR'},
    {'execution_contract': None, 'execution_generation': 'CUR'},
    {'execution_generation': 'CUR'},
])
def test_drain_holds_explicit_malformed_execution_marker(
        store, monkeypatch, markers):
    """An explicit marker fragment that is not the contract form is
    unknown evidence even when its generation equals the expected one:
    held on the bounded cursor, never repaired, processed, or charged."""
    from semantic_testkit import _FakeJev
    _save(store)
    _wait_bulk(store)
    resolved = {key: (_current_execution() if value == 'CUR' else value)
                for key, value in markers.items()}
    _set_execution_marker(store, 1, 1, **resolved)
    before = _job(store, 1)
    payload_before, attempts_before = before['payload'], before['attempts']
    processed, repair_calls = [], []
    real_reprocess = drain.reprocess_job

    def spy(*args, **kwargs):
        repair_calls.append(True)
        return real_reprocess(*args, **kwargs)

    monkeypatch.setattr(drain, 'reprocess_job', spy)

    def fake_process(ledger, scfg, job, *args, **kwargs):
        processed.append(job['job_id'])
        return 'done'

    monkeypatch.setattr(drain, '_process_job', fake_process)
    result = {'errors': []}
    output = drain.run_due(store, _cfg(loop_mode='off'), result,
                           time.monotonic() + 300, jev_client=_FakeJev(),
                           llm_fn=lambda *a, **kw: None, max_jobs=4)
    assert processed == []
    assert repair_calls == []
    assert output.get('payload_hold_count') == 1
    after = _job(store, 1)
    assert after['payload'] == payload_before
    assert after['attempts'] == attempts_before


def test_drain_processes_legacy_and_current_execution_markers(
        store, monkeypatch):
    """Controls: a payload with no marker keys (legitimate legacy) and a
    well-formed contract=1 row bound to the expected generation both
    proceed to the processor."""
    from semantic_testkit import _FakeJev
    _save(store, 1)
    _save(store, 2)
    _wait_bulk(store)
    _set_execution_marker(store, 1, 1)
    _set_execution_marker(store, 2, 1, execution_contract=1,
                          execution_generation=_current_execution())
    processed = []

    def fake_process(ledger, scfg, job, *args, **kwargs):
        processed.append(job['message_id'])
        assert runtime.transition(
            ledger, runtime.JobToken.from_row(job), 'done')
        return 'done'

    monkeypatch.setattr(drain, '_process_job', fake_process)
    result = {'errors': []}
    drain.run_due(store, _cfg(loop_mode='off'), result,
                  time.monotonic() + 300, jev_client=_FakeJev(),
                  llm_fn=lambda *a, **kw: None, max_jobs=4)
    assert sorted(processed) == [1, 2]


def test_drain_caps_repair_evaluations_at_one_per_pass(store, monkeypatch):
    """A read-only repair outcome still spends the single per-pass
    evaluation: the first stale root's paused verdict holds it, later
    stale roots defer without another reprocess call, and a
    current-generation job still processes."""
    from semantic_testkit import _FakeJev
    _patient(store, 2)
    for mid in (1, 2, 3):
        _save(store, mid, pid=2)
    _save(store, 4)
    _wait_bulk(store)
    for mid in (1, 2, 3):
        _stale_contract(store, mid, pid=2)
    store.artifact_add('semantic_control', 'paused', project_id=2)
    current_id = _job(store, 4, 1)['job_id']
    repair_calls, processed = [], []
    real_reprocess = drain.reprocess_job

    def spy(*args, **kwargs):
        repair_calls.append(True)
        return real_reprocess(*args, **kwargs)

    monkeypatch.setattr(drain, 'reprocess_job', spy)

    def fake_process(ledger, scfg, job, *args, **kwargs):
        processed.append(job['job_id'])
        assert runtime.transition(
            ledger, runtime.JobToken.from_row(job), 'done')
        return 'done'

    monkeypatch.setattr(drain, '_process_job', fake_process)
    result = {'errors': []}
    drain.run_due(store, _cfg(loop_mode='off'), result,
                  time.monotonic() + 300, jev_client=_FakeJev(),
                  llm_fn=lambda *a, **kw: None, max_jobs=8)
    assert len(repair_calls) == 1
    assert processed == [current_id]
    assert 'semantic: execution_repair_paused' in result['errors']
    assert 'semantic_repair_deferred' in result['errors']
    # the deferred wait alongside a real repair outcome still degrades
    assert 'stage_errors' in _stage_error_reasons(store, result['errors'])
    assert 'stage_errors' not in _stage_error_reasons(
        store, [e for e in result['errors'] if e == 'semantic_repair_deferred'])
    for mid in (1, 2, 3):
        row = _job(store, mid, 2)
        assert row['state'] == 'pending'
        assert json.loads(row['payload'])['execution_generation'] == 'f' * 64


def test_paused_repair_defers_row_so_remaining_stale_jobs_are_evaluated(store, monkeypatch):
    """A paused/excluded repair still leaves its row with a timed defer;
    later passes can then spend the one repair evaluation on the next
    stale root instead of selecting the same paused root forever."""
    from semantic_testkit import _FakeJev
    _patient(store, 2)
    for mid in (1, 2, 3):
        _save(store, mid, pid=2)
    _save(store, 4)
    _wait_bulk(store)
    stale_ids = [_stale_contract(store, mid, pid=2) for mid in (1, 2, 3)]
    store.artifact_add('semantic_control', 'paused', project_id=2)
    repair_calls = []
    real_reprocess = drain.reprocess_job

    def spy(*args, **kwargs):
        repair_calls.append(args[2]['job_id'] if len(args) > 2 else None)
        return real_reprocess(*args, **kwargs)

    monkeypatch.setattr(drain, 'reprocess_job', spy)

    def fake_process(ledger, scfg, job, *args, **kwargs):
        assert runtime.transition(
            ledger, runtime.JobToken.from_row(job), 'done')
        return 'done'

    monkeypatch.setattr(drain, '_process_job', fake_process)

    def pass_once():
        result = {'errors': []}
        drain.run_due(store, _cfg(loop_mode='off'), result,
                      time.monotonic() + 300, jev_client=_FakeJev(),
                      llm_fn=lambda *a, **kw: None, max_jobs=8)
        return result

    first = pass_once()
    assert len(repair_calls) == 1
    assert 'semantic: execution_repair_paused' in first['errors']
    deferred_until = time.time() + 250
    evaluated = [store.db.execute(
        'SELECT next_try FROM fetch_jobs WHERE job_id=?',
        (job_id,)).fetchone()[0] for job_id in stale_ids]
    assert evaluated[0] > deferred_until
    assert evaluated[1] < time.time()
    assert evaluated[2] < time.time()

    second = pass_once()
    assert len(repair_calls) == 2
    assert 'semantic: execution_repair_paused' in second['errors']
    third = pass_once()
    assert len(repair_calls) == 3
    assert 'semantic: execution_repair_paused' in third['errors']
    rows = [store.db.execute(
        'SELECT state,next_try FROM fetch_jobs WHERE job_id=?',
        (job_id,)).fetchone() for job_id in stale_ids]
    assert [row['state'] for row in rows] == ['pending'] * 3
    assert all(row['next_try'] > deferred_until for row in rows)


def test_guard_rejects_malformed_execution_marker(store):
    """The final side-effect guard treats any explicit non-contract
    marker as stale evidence even when its generation matches, while
    legitimate legacy and valid current payloads pass."""
    _save(store)
    _wait_bulk(store)
    expected = _current_execution()
    guard_kw = dict(deadline=time.monotonic() + 60,
                    expected_config_generation=None, expected_mode='shadow',
                    expected_execution_generation=expected)
    for markers in [
            {'execution_contract': True, 'execution_generation': expected},
            {'execution_contract': 1.0, 'execution_generation': expected},
            {'execution_contract': '1', 'execution_generation': expected},
            {'execution_contract': [1], 'execution_generation': expected},
            {'execution_contract': 2, 'execution_generation': expected},
            {'execution_contract': None, 'execution_generation': expected},
            {'execution_generation': expected}]:
        _set_execution_marker(store, 1, 1, **markers)
        token = runtime.JobToken.from_row(_job(store, 1))
        with pytest.raises(runtime.RuntimeStale, match='execution'):
            runtime.guard(store, token, **guard_kw)
    _set_execution_marker(store, 1, 1)
    runtime.guard(store, runtime.JobToken.from_row(_job(store, 1)), **guard_kw)
    _set_execution_marker(store, 1, 1, execution_contract=1,
                          execution_generation=expected)
    runtime.guard(store, runtime.JobToken.from_row(_job(store, 1)), **guard_kw)


def _history_edit_seed(store, mid):
    with store.db:
        store.semantic_seed_tx(1, [mid], {'source': 'initial_history', 'notification_free': True})
    return json.loads(_job(store, mid)['payload'])


def test_initial_history_edit_does_not_quiet_a_live_arrival_in_the_shared_job(store):
    _save(store, 10)
    _save(store, 30, parent=10)
    with store.db:
        event = store._outbox_insert('new_messages', 1, {'source': 'unread', 'message_ids': [30]})
        store.semantic_seed_tx(1, [30], {'source': 'unread', 'event_id': event})
    payload = _history_edit_seed(store, 10)
    assert payload['targets'] == [10, 30] and payload['eligible'] is True
    assert payload['origin']['event_id'] == event
    assert 'notification_free' not in payload
    # An explicit replay of the live arrival keeps its existing quiet policy.
    with store.db:
        store.semantic_seed_tx(1, [30], {'source': 'replay', 'notification_free': True})
    assert json.loads(_job(store, 10)['payload'])['notification_free'] is True


def test_initial_history_edit_alone_stays_quiet(store):
    _save(store, 10)
    assert _history_edit_seed(store, 10)['notification_free'] is True


def test_reprocess_target_growth_keeps_a_worker_wait_selectable(store):
    """A job left for the resident worker stays the worker's while its unchanged
    thread gains a target; clearing the wait would hide it until its backoff ends."""
    import semantic_transport
    _save(store, 1)
    _save(store, 2, parent=1)
    assert _replay(store, limit=1)['processed'] == 1
    row = _job(store)
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET next_try=?,reason_code=? WHERE job_id=?',
                         (time.time() + 3600, semantic_transport.WORKER_WAIT_REASON, row['job_id']))
    _replay(store, limit=1)
    grown = _job(store)
    assert json.loads(grown['payload'])['targets'] == [1, 2]
    assert grown['state'] == 'pending' and grown['reason_code'] == semantic_transport.WORKER_WAIT_REASON


def test_reprocess_target_growth_keeps_attempts_backoff_and_fences_old_token(store):
    """A later walk slice adding a reply of the same unchanged thread is the same input."""
    _save(store, 1)
    _save(store, 2, parent=1)
    first = _replay(store, limit=1)
    assert first['processed'] == 1
    row = _job(store)
    assert json.loads(row['payload'])['targets'] == [1]
    later = time.time() + 3600
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET attempts=2,next_try=? WHERE job_id=?', (later, row['job_id']))
    token = runtime.JobToken.from_row(_job(store))
    _replay(store, limit=1)
    grown = _job(store)
    assert json.loads(grown['payload'])['targets'] == [1, 2]
    assert grown['state'] == 'pending' and grown['attempts'] == 2
    assert grown['next_try'] == pytest.approx(later)
    assert not runtime.job_matches(store, token)


def test_reprocess_daily_cap_pauses_without_losing_the_keyset_cursor(store):
    for mid in (1, 2, 3):
        _save(store, mid)
    cfg = _cfg(loop_mode='off', reprocess_daily_job_limit=2, reprocess_patient_daily_limit=0)
    report = _replay(store, cfg, limit=10)
    assert report['processed'] == 2 and report['cap_total'] == 2
    assert report['cursor'] == 2 and report['cap_wait_until'] is not None
    assert _job(store, 1) is not None and _job(store, 2) is not None and _job(store, 3) is None
    waiting = _replay(store, cfg, limit=10)
    assert waiting['status'] == 'cap_waiting' and waiting['processed'] == 0
    assert waiting['cursor'] == 2 and _job(store, 3) is None


def _stale_done_repair(store, mid, pid=1):
    """A current-schema job whose stale execution finished without publishable artifacts."""
    _stale_contract(store, mid, pid)
    row = _job(store, mid, pid)
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='done' WHERE job_id=?", (row['job_id'],))


def test_priority_reprocess_seeds_active_repair_before_bulk_cursor(store):
    for mid in range(1, 41):
        _save(store, mid)
    uncapped = _cfg(loop_mode='off', reprocess_daily_job_limit=0, reprocess_patient_daily_limit=0)
    assert _replay(store, uncapped, limit=128)['phase'] == 'verify'
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='done' WHERE kind='semantic'")
    _stale_done_repair(store, 40)
    report = _replay(store, uncapped, limit=4)
    assert report['priority_processed'] == 1 and report['cursor'] == 2
    row = _job(store, 40)
    payload = json.loads(row['payload'])
    assert row['state'] == 'pending' and row['attempts'] == 0
    assert payload['reprocess_reasons'] == ['stale_execution_generation']


def test_priority_reprocess_leaves_half_the_frame_for_the_bulk_cursor(store):
    for mid in range(1, 13):
        _save(store, mid)
    uncapped = _cfg(loop_mode='off', reprocess_daily_job_limit=0, reprocess_patient_daily_limit=0)
    assert _replay(store, uncapped, limit=128)['phase'] == 'verify'
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='done' WHERE kind='semantic'")
    for mid in (10, 11, 12):
        _stale_done_repair(store, mid)
    first = _replay(store, uncapped, limit=4)
    assert first['priority_processed'] == 2 and first['cursor'] == 2
    assert sum(_job(store, mid)['state'] == 'pending' for mid in (10, 11, 12)) == 2
    second = _replay(store, uncapped, limit=4)
    assert second['priority_processed'] == 1 and second['cursor'] == 4
    assert all(_job(store, mid)['state'] == 'pending' for mid in (10, 11, 12))


def test_priority_reprocess_shares_daily_and_patient_caps(store):
    _patient(store, 2)
    for mid in range(1, 7):
        _save(store, mid, pid=1)
    for mid in range(7, 13):
        _save(store, mid, pid=2)
    assert _replay(store, limit=128)['phase'] == 'verify'
    with drain._sched_update(store) as sched:
        sched['inference_reprocess'].update(
            cap_total=0, cap_patients={}, cap_deferred_ids=[], cap_wait_until=None)
    for mid, pid in ((5, 1), (6, 1), (11, 2), (12, 2)):
        _stale_done_repair(store, mid, pid)
    cfg = _cfg(loop_mode='off', reprocess_daily_job_limit=2, reprocess_patient_daily_limit=1)
    report = _replay(store, cfg, limit=8)
    assert report['priority_processed'] == 2 and report['cap_total'] == 2
    assert max(report['cap_patients'].values()) <= 1
    pending = {(mid, pid) for mid, pid in ((5, 1), (6, 1), (11, 2), (12, 2))
               if _job(store, mid, pid)['state'] == 'pending'}
    assert len(pending) == 2
    assert {pid for _mid, pid in pending} == {1, 2}


def test_priority_reprocess_leaves_archived_rows_to_the_bulk_cursor(store):
    _patient(store, 2)
    _save(store, 1, pid=1)
    _save(store, 2, pid=2)
    with store.db:
        store.db.execute('UPDATE patients SET is_archived=1 WHERE project_id=2')
    assert _replay(store, limit=2)['phase'] == 'verify'
    _stale_done_repair(store, 1, 1)
    _stale_done_repair(store, 2, 2)
    first = _replay(store, limit=2)
    assert first['priority_processed'] == 1 and first['cursor'] == 1
    assert _job(store, 1, 1)['state'] == 'pending'
    assert _job(store, 2, 2)['state'] == 'done'
    second = _replay(store, limit=2)
    assert 'priority_processed' not in second and second['cursor'] == 2
    assert _job(store, 2, 2)['state'] == 'pending'


def _legacy_done_without_repair_reason(store, mid, pid=1):
    """A terminal marker-less row whose stored evidence needs no replay."""
    scfg = semantic_policy.runtime_config(_cfg(loop_mode='off'))[0]
    _write_current_synthetic_pass(store, scfg, pid, mid)
    row = _job(store, mid, pid)
    payload = json.loads(row['payload'])
    payload.pop('execution_contract', None)
    payload.pop('execution_generation', None)
    with store.db:
        store.db.execute('UPDATE fetch_jobs SET payload=? WHERE job_id=?',
                         (json.dumps(payload, ensure_ascii=False, sort_keys=True), row['job_id']))


def test_priority_reprocess_marks_no_replay_rows_and_reaches_work_behind_them(store):
    for mid in range(1, 101):
        _save(store, mid)
    uncapped = _cfg(loop_mode='off', reprocess_daily_job_limit=0, reprocess_patient_daily_limit=0)
    assert _replay(store, uncapped, limit=128)['phase'] == 'verify'
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='done' WHERE kind='semantic'")
    for mid in range(69, 101):
        _legacy_done_without_repair_reason(store, mid)
    _stale_done_repair(store, 68)

    first = _replay(store, uncapped, limit=64)
    assert first['priority_scan']['candidates'] == 32
    assert first['priority_scan']['reviewed'] == 32
    assert 'priority_processed' not in first
    for mid in range(69, 101):
        payload = json.loads(_job(store, mid)['payload'])
        assert payload['priority_review']['execution_generation'] == first['execution_generation']

    second = _replay(store, uncapped, limit=64)
    assert second['priority_processed'] == 1
    payload = json.loads(_job(store, 68)['payload'])
    assert payload['reprocess_reasons'] == ['stale_execution_generation']
    assert 'priority_review' not in payload


def test_priority_review_marker_is_not_carried_into_a_reseed(store):
    _save(store, 1)
    uncapped = _cfg(loop_mode='off', reprocess_daily_job_limit=0, reprocess_patient_daily_limit=0)
    assert _replay(store, uncapped, limit=2)['phase'] == 'verify'
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='done' WHERE kind='semantic'")
    _legacy_done_without_repair_reason(store, 1)
    report = _replay(store, uncapped, limit=2)
    payload = json.loads(_job(store, 1)['payload'])
    assert payload['priority_review']['execution_generation'] == report['execution_generation']

    with store.db:
        store.semantic_seed_tx(
            1, [1],
            {'source': 'inference_reprocess', 'notification_free': True,
             'inference_generation': report['execution_generation']},
            _source_generation=payload['source_generation'],
            _reprocess_reasons=['legacy_registry'])
    reseeded = json.loads(_job(store, 1)['payload'])
    assert reseeded['reprocess_reasons'] == ['legacy_registry']
    assert 'priority_review' not in reseeded


def test_priority_scan_skip_is_recorded(store, monkeypatch):
    _save(store, 1)
    uncapped = _cfg(loop_mode='off', reprocess_daily_job_limit=0, reprocess_patient_daily_limit=0)
    assert _replay(store, uncapped, limit=2)['phase'] == 'verify'

    rows, skip = semantic_reprocess._priority_reprocess_rows(
        store.db, 1, '0' * 64, deadline=time.monotonic() - 1)
    assert rows == [] and skip == 'deadline'

    monkeypatch.setattr(semantic_reprocess, '_priority_reprocess_rows',
                        lambda *args, **kwargs: ([], 'deadline'))
    report = _replay(store, uncapped, limit=2)
    assert report['priority_scan']['status'] == 'deadline'
    progress = drain._sched_state(store)['inference_reprocess']
    assert progress['priority_scan']['status'] == 'deadline'


def test_reprocess_patient_cap_defers_later_roots_until_the_next_window(store):
    for mid in (1, 2, 3):
        _save(store, mid)
    cfg = _cfg(loop_mode='off', reprocess_daily_job_limit=0, reprocess_patient_daily_limit=1)
    report = _replay(store, cfg, limit=10)
    assert report['counts']['cap_deferred'] == 2
    assert report['cursor'] == report['seed_cursor'] == 1
    assert report['cap_wait_until'] is not None
    assert _job(store, 1) is not None and _job(store, 2) is None and _job(store, 3) is None
    waiting = _replay(store, cfg, limit=10)
    assert waiting['status'] == 'cap_waiting' and waiting['processed'] == 0


def _jst(day, hour):
    from datetime import datetime
    from site_time import JST
    return datetime(2026, 12, day, hour, tzinfo=JST).timestamp()


def test_reprocess_patient_deferrals_survive_a_daily_cap_stop_over_the_day_change(store, monkeypatch):
    _patient(store, 2)
    for mid, pid in ((1, 1), (2, 1), (3, 2), (4, 2)):
        _save(store, mid, pid)
    clock = [_jst(1, 12)]
    monkeypatch.setattr(time, 'time', lambda: clock[0])
    cfg = _cfg(loop_mode='off', reprocess_daily_job_limit=2, reprocess_patient_daily_limit=1)
    first = _replay(store, cfg, limit=10)
    # Post 2 waits for patient 1's window; the daily cap stops before post 4.
    assert first['cap_deferred_ids'] == [2] and first['cursor'] == 3
    assert _job(store, 2) is None and _job(store, 4, 2) is None
    clock[0] = _jst(2, 9)
    second = _replay(store, cfg, limit=10)
    assert _job(store, 2) is not None and _job(store, 4, 2) is not None
    assert second['cap_day'] == '2026-12-02' and second['cap_total'] == 2
    assert second['cap_deferred_ids'] == [] and second['phase'] == 'verify'


def test_reprocess_cap_day_follows_jst_midnight_not_the_host_zone(monkeypatch):
    monkeypatch.setenv('TZ', 'America/Los_Angeles')
    time.tzset()
    try:
        late = _jst(1, 23)
        assert semantic_reprocess._reprocess_next_day(late) == _jst(2, 0)
        progress = {'phase': 'seed', 'cursor': 0, 'seed_cursor': 0}
        assert semantic_reprocess._reprocess_cap_state(progress, late)['cap_day'] == '2026-12-01'
        assert semantic_reprocess._reprocess_cap_state(progress, _jst(2, 0))['cap_day'] == '2026-12-02'
    finally:
        monkeypatch.undo()
        time.tzset()


def test_concurrent_reprocess_ticks_never_count_one_cap_window_twice(store, monkeypatch):
    for mid in (1, 2, 3):
        _save(store, mid)
    cfg = _cfg(loop_mode='off', reprocess_daily_job_limit=2, reprocess_patient_daily_limit=0)
    target_state = semantic_store.reprocess_target_state
    inner = []

    def racing_state(*args, **kwargs):
        if not inner:
            inner.append(None)
            inner[0] = _replay(store, cfg, limit=10)
        return target_state(*args, **kwargs)

    monkeypatch.setattr(semantic_store, 'reprocess_target_state', racing_state)
    outer = _replay(store, cfg, limit=10)
    assert outer['status'] == 'source_changed' and outer['processed'] == 0
    assert inner[0]['cap_total'] == 2
    progress = semantic_reprocess._sched_state(store)['inference_reprocess']
    assert progress['cap_total'] == 2 and progress['cursor'] == 2
    assert _job(store, 3) is None


def test_status_shows_reprocess_waiting_for_the_cap_window(store):
    import semantic
    assert semantic.status_report(store, _cfg())['reprocess_cap']['status'] == 'unverified'
    for mid in (1, 2, 3):
        _save(store, mid)
    cfg = _cfg(loop_mode='off', reprocess_daily_job_limit=2, reprocess_patient_daily_limit=0)
    report = _replay(store, cfg, limit=10)
    cap = semantic.status_report(store, cfg)['reprocess_cap']
    assert cap['status'] == 'cap_waiting' and cap['wait_until'] == report['cap_wait_until']
    assert cap['adopted'] == 2 and cap['deferred'] == 0


def test_implementation_only_prompt_edit_gives_no_new_attempt_budget(store, monkeypatch):
    import semantic_llm
    _save(store)
    _replay(store)
    with store.db:
        store.db.execute("UPDATE fetch_jobs SET state='failed',attempts=6 WHERE kind='semantic'")
    _waiting(store)
    before = dict(_job(store))
    generation = runtime.execution_generation(semantic_policy.runtime_config(_cfg(loop_mode='off'))[0])
    for name in ('_FACT_V2_PROMPT', '_FACT_V2_REQUEST_FOLLOWING_PROMPT', '_FACT_V2_REPAIR_SUFFIX'):
        monkeypatch.setattr(semantic_llm, name, getattr(semantic_llm, name) + '\n')
    assert runtime.execution_generation(semantic_policy.runtime_config(_cfg(loop_mode='off'))[0]) == generation
    report = _waiting(store)
    assert dict(_job(store)) == before
    assert report['waiting_reasons']['messages'] == {'failed': 1}


def test_reprocess_cap_config_is_validated():
    scfg, errors = semantic_policy.runtime_config(_cfg(loop_mode='off'))
    assert not errors and scfg['reprocess_daily_job_limit'] == 1000
    assert scfg['reprocess_patient_daily_limit'] == 50
    for key, value in (('reprocess_daily_job_limit', -1), ('reprocess_patient_daily_limit', 1001),
                       ('reprocess_daily_job_limit', 1.5)):
        _scfg, errors = semantic_policy.runtime_config(_cfg(loop_mode='off', **{key: value}))
        assert f'config: semantic_{key}_invalid' in errors

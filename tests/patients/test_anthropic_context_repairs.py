"""Synthetic cloud context finite paid repair and adoption contracts."""
import extract_llm_context
import extract_llm_engine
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
import patient_context_refresh_readiness
import patient_context_refresh_sources
import patient_context_refresh_state
import patient_context_plan as context_plan
import mcs_queries
import json
import time
import pytest
import extract_llm as worker
import cloud_inference
import patient_context_refresh as context_refresh
from test_patient_context_refresh import document, seed
import semantic_jev as _source_repair_jev
from common_testkit import follow_cloud_mode
from anthropic_context_testkit import (
    CFG, _REPAIR_BED, _REPAIR_HOME, _SOURCE_REPAIR_CLIENT, _SOURCE_REPAIR_JEV, _SOURCE_REPAIR_PROVIDER, cloud, drain, runtime, source_repair, step
)

__all__ = ["runtime", "cloud", "source_repair"]


@pytest.mark.parametrize("kind", ["patient_context_source_quality_repair_v1",
                                  "patient_context_source_quality_repair_candidate_v1"])
def test_source_repair_slot_is_bound_to_raw_occurrence_across_contract_changes(runtime, kind):
    import patient_context_artifacts as artifacts
    from inference_version import CURRENT_VERSION, VERSION_KEY

    ledger, _clock, _local_calls = runtime
    seed(ledger)
    occurrence = {"source_binding": "a" * 64, "first_seen": 123.0,
                  "scope": {"project_id": 1, "project_type": "medical", "karte_id": None, "is_archived": 0}}
    meta = {VERSION_KEY: CURRENT_VERSION, "repair_input_key": "b" * 64, "source_key": 1,
            "source_sig": "c" * 64, "source_binding": occurrence["source_binding"],
            "source_occurrence_version": 1, "source_occurrence": occurrence, "body_length": 12}
    ledger.artifact_add(kind, '{}', project_id=1, message_id=1, meta=meta)
    def spent(key, current):
        return artifacts.other_repair_spent(ledger.db, 1, 1, key, source_sig="c" * 64,
                                            source_occurrence=current, body_size=12)
    assert not spent("b" * 64, occurrence)  # same key can resume its finite plan
    assert spent("d" * 64, occurrence)      # a new profile cannot create another right
    changed = {**occurrence, "first_seen": 124.0}
    assert not spent("d" * 64, changed)    # a different raw occurrence remains distinct
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET meta=? WHERE kind=? AND project_id=1",
                          (json.dumps({**meta, "source_occurrence": None}), kind))
    with pytest.raises(ValueError):
        spent("d" * 64, occurrence)


@pytest.mark.parametrize('profile', [None, 'sonnet-high'])
def test_source_normal_fail_repairs_all_units_preserving_original_chunks_and_supported_fact(
        runtime, source_repair, monkeypatch, profile):
    if profile:
        monkeypatch.setitem(CFG['cloud_llm'], 'provider_profiles', {'anthropic': {
            'patient_context': profile, 'quality_repair': profile}})
    led, _, _ = runtime
    # Stop before any repair POST, retaining exactly the original extraction.
    for _ in range(20):
        result = step(runtime)
        if led.artifacts('patient_context_source_quality_fail_v1', project_id=1):
            break
        assert result['status'] in ('progressed','deferred')
    else:
        pytest.fail('independent source coverage oracle did not find the omitted bed')
    originals = [tuple(row) for row in led.db.execute('SELECT artifact_id,content,meta FROM artifacts WHERE kind=? ORDER BY artifact_id',
                                                     (patient_context_refresh_state.CHUNK,))]
    supported = {fact['id']:fact for row in originals for fact in json.loads(row[1])['facts']}
    assert {fact['text'] for fact in supported.values()} == {_REPAIR_HOME}
    drain(runtime)
    assert len(source_repair['sent']) == 2
    assert [tuple(row) for row in led.db.execute('SELECT artifact_id,content,meta FROM artifacts WHERE kind=? ORDER BY artifact_id',
                                                (patient_context_refresh_state.CHUNK,))] == originals
    assert len(led.artifacts(patient_context_refresh_state.SOURCE_REPAIR, project_id=1)) == 1
    snapshot = patient_context_refresh_sources._snapshot(led.db, 1, CFG)
    scan = patient_context_refresh_sources._current_scans(led.db, 1, snapshot['sources'], snapshot['route'], cfg=CFG)[1]
    assert scan['accepted_candidate_ref'] and scan['audited']
    facts = list(patient_context_refresh_sources._scan_facts(led.db, 1, snapshot['sources'][0], snapshot['route'], scan))
    assert {fact['text'] for fact in facts} == {_REPAIR_HOME, _REPAIR_BED}
    for fid, fact in supported.items():
        actual = next(value for value in facts if value['id'] == fid)
        # The read adds its temporal interpretation; the stored fact itself is unchanged.
        stored = {key: value for key, value in actual.items() if key != 'temporal'}
        assert patient_context_refresh_state._facts_sig([stored]) == patient_context_refresh_state._facts_sig([fact])
    reserves = led.artifacts('cloud_usage_reserve', project_id=1)
    assert len(reserves) == 2
    assert len({json.loads(row['meta'])['unit_key'] for row in reserves}) == 2
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG)


@pytest.mark.parametrize('case,role,reason', [
    ('takeover', 'local_takeover', context_refresh.CHILD_WAIT_REASON),
    # The patient left the cloud scope: a local lane serves it and no child would repair it.
    ('left_scope', 'local', 'source_quality_deferred'),
    ('left_scope', 'local_takeover', 'source_quality_deferred'),
    # The lane serves the patient outside the cloud scope, and the patient joins it while the
    # unit runs: only a read inside the repair would see the cloud on.
    ('joins_scope', 'local', 'source_quality_deferred'),
])
def test_a_local_lane_never_sends_a_source_quality_repair(runtime, source_repair, monkeypatch, case, role, reason):
    """Reproduction: a takeover lane audited the child's cloud scan, the audit failed and the
    repair went to the cloud from the lane. A local lane neither sends nor reserves a repair and
    keeps the source's quality state as with the cloud off; only where the takeover turned the
    cloud off does the pass report a wait for a child."""
    import sys
    led, clock, _ = runtime
    for _ in range(20):
        result = step(runtime)
        if led.artifacts('patient_context_source_quality_fail_v1', project_id=1):
            break
        assert result['status'] in ('progressed', 'deferred')
    else:
        pytest.fail('independent source coverage oracle did not find the omitted bed')
    sent, reserved = len(source_repair['sent']), len(led.artifacts('cloud_usage_reserve'))
    real = worker._cloud_mode
    if case == 'left_scope':
        monkeypatch.setattr(worker, '_cloud_mode', lambda *args: 'off')
        follow_cloud_mode(monkeypatch, worker)
    elif case == 'joins_scope':
        monkeypatch.setattr(worker, '_cloud_mode', lambda *args: real(*args) if sys._getframe(1).f_globals[
            '__name__'] == 'patient_context_quality_controller' else 'off')
        follow_cloud_mode(monkeypatch, worker)
    outcomes = []
    for _ in range(4):
        clock.mono += context_refresh.CHILD_WAIT_S
        clock.wall += 61   # past the deferred source's retry
        outcomes.append(step(runtime, role=role))
    assert len(source_repair['sent']) == sent and len(led.artifacts('cloud_usage_reserve')) == reserved, outcomes
    assert outcomes[0]['reason'] == reason, outcomes
    # The deferral is recorded on the source like a plain local deferral, so a restarted lane
    # or the other lane does not take it up again at once.
    scan = json.loads(led.artifacts(patient_context_refresh_state.SCAN, project_id=1)[-1]['content'])
    assert scan['quality_state'] == 'deferred' and scan['next_try'] > clock.wall - 61 and not scan['audited'], scan
    monkeypatch.setattr(worker, '_cloud_mode', real)
    # A child pass, once the deferred unit's retry is due, repairs the source in the cloud.
    clock.wall += 3600
    drain(runtime)
    assert len(source_repair['sent']) == sent + 2
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG)


def test_quality_steps_require_the_units_cloud_mode():
    """No caller can leave out the unit's cloud mode, which decides whether a repair is sent."""
    for call in (lambda: patient_context_quality_controller._quality_step(*[None] * 7),
                 lambda: patient_context_quality_controller._quality_repair_candidate(*[None] * 14),
                 lambda: patient_context_quality_controller._source_quality_repair_step(*[None] * 10)):
        with pytest.raises(TypeError, match='cloud_mode'):
            call()


@pytest.mark.parametrize('code', ['patient_context_prompt_capacity', 'nightly_prompt_capacity',
                                  'patient_context_unsplittable_assertion', 'nightly_unsplittable_assertion'])
def test_deterministic_source_repair_scan_refusal_holds_instead_of_paid_retries(runtime, source_repair, monkeypatch, code):
    led, clock, _ = runtime
    for _ in range(20):
        step(runtime)
        if led.artifacts('patient_context_source_quality_fail_v1', project_id=1):
            break
    else:
        pytest.fail('independent source coverage oracle did not find the omitted bed')
    monkeypatch.setattr(patient_context_quality_controller, '_scan',
                        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError(code)))
    held = None
    for _ in range(90):
        step(runtime)
        clock.wall += 61
        snapshot = patient_context_refresh_sources._snapshot(led.db, 1, CFG, hydrate=False)
        scans = patient_context_refresh_sources._current_scans(
            led.db, 1, snapshot['sources'], snapshot['route'], cfg=CFG)
        for scan in scans.values():
            if scan.get('quality_state') == 'held':
                held = scan
        if held is not None:
            break
    assert held is not None and not held.get('audited')
    assert not patient_context_refresh_readiness._ready(held, clock.wall)
    for _ in range(6):
        step(runtime)
        clock.wall += 61
    assert not source_repair['sent']


# Not the full 3 x 4 product: the stop only changes the first send during the
# drain (the run then sends and stores more parts, asserted below), while every
# tamper rewrites the stored proof after the drain and is checked before any
# phase-specific replay. Every tamper runs on the plain answer; each cut answer
# keeps two tampers. This is a reduced sample of the product, not equivalent
# coverage: the plain-answer cases are the strong tamper checks. Each case
# takes about 10-13 s, so the four dropped pairs would add roughly 45 s.
@pytest.mark.parametrize('stop,tamper', [
    ('none', 'answer'), ('none', 'missing_proof'), ('none', 'duplicate_proof'), ('none', 'strip_provider'),
    ('length', 'answer'), ('length', 'strip_provider'),
    ('capacity', 'answer'), ('capacity', 'duplicate_proof'),
])
def test_openai_source_repair_replays_high_response_before_publication(runtime, source_repair, monkeypatch, stop, tamper):
    from contextlib import nullcontext

    led, _, _ = runtime
    monkeypatch.setitem(CFG, 'cloud_llm', {'mode':'on', 'provider':'openai', 'project_ids':[1],
                                           'routes':['patient_context']})
    monkeypatch.setattr(cloud_inference, 'resolve_cloud_settings', lambda cfg: worker.cloud_policy.resolve_settings(cfg, worker.HOME)[0])
    monkeypatch.setattr(worker.cloud_policy, 'provider_key', lambda *_args: 'synthetic-key')
    monkeypatch.setattr(worker.cloud_policy, 'pricing_valid', lambda *args, **kwargs: True)
    monkeypatch.setattr(worker.cloud_backlog, 'request_slot', lambda *_args: nullcontext(True))
    monkeypatch.setattr(worker.cloud_backlog, 'owner_alive', lambda: True)
    sends = []
    real_client = worker.openai_client.OpenAIClient
    class Client(real_client):
        def request(self, method, body, timeout, **kwargs):
            prompt = json.loads(body['input'])
            sends.append(body)
            items = [{'category':'living','subject':'patient','text':text,'evidence':text,'details':[]}
                     for text in (_REPAIR_HOME, _REPAIR_BED) if text in prompt['source']]
            if stop == 'capacity' and len(sends) == 1:
                items = items[:1] * (context_refresh.context_plan.MAX_SCAN_ITEMS + 1)
            length = stop == 'length' and len(sends) == 1
            return 200, {}, json.dumps({'status':'incomplete' if length else 'completed',
                **({'incomplete_details':{'reason':'max_output_tokens'}} if length else {}),
                'model':self.model, 'service_tier':'default',
                'output':[{'type':'message','role':'assistant','content':[{'type':'output_text',
                    'text':json.dumps({'patient_context':items}, ensure_ascii=False)}]}],
                'usage':{'input_tokens':2,'output_tokens':1,'total_tokens':3,
                         'input_tokens_details':{'cached_tokens':0,'cache_write_tokens':0}}}, ensure_ascii=False).encode()
    monkeypatch.setattr(worker.openai_client, 'OpenAIClient', Client)
    class Initial:
        def __init__(self, _ledger, cfg, **kwargs):
            self.current = kwargs['current']
            self.contract = cloud_inference.cloud_provider_contract(cfg, route='patient_context', purpose='patient_context')
            self.model = self.contract['model']
            self.possibly_sent = False
        def guard(self):
            if not self.current():
                raise cloud_inference.CloudFallback('synthetic_stale')
        def commit_guard(self):
            self.guard()
        def discard(self):
            pass
        def __call__(self, prompt, **kwargs):
            self.guard()
            payload = json.loads(prompt)
            if 'reports' in payload:
                answer = {'fact_ids':[row['id'] for row in payload['reports'][:12]]}
            else:
                items = ([{'category':'living','subject':'patient','text':_REPAIR_HOME,
                           'evidence':_REPAIR_HOME,'details':[]}] if _REPAIR_HOME in payload['source'] else [])
                answer = {'patient_context':items}
            self.possibly_sent = True
            return {'status':200, 'finish_reason':'stop', 'text':json.dumps(answer)}
    monkeypatch.setattr(cloud_inference, 'CloudInferenceUnit', lambda *args, **kwargs:
                        _SOURCE_REPAIR_PROVIDER(*args, **kwargs) if kwargs.get('on_reserved_tx') else Initial(*args, **kwargs))
    drain(runtime)
    assert sends and all(body['model'] == 'gpt-6.1-sol' and body['reasoning'] == {'effort':'high'}
                         and body['max_output_tokens'] == 32768 for body in sends)
    slots = led.artifacts(patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE, project_id=1)
    assert slots and all(json.loads(row['meta'])['repair_provider']['model'] == 'gpt-6.1-sol' for row in slots)
    # The stop path was taken: a cut first answer leads to more sends and stored parts.
    assert len(sends) == len(slots) == (2 if stop == 'none' else 4)
    import mcs_view
    for row in slots:
        stored = json.loads(row['content'])
        _meta, visible = mcs_view._artifact_json(row)
        assert 'repair_response' not in stored and '__mcs_internal_proof_v1' not in visible
        if stored['part'] == 0:
            assert '__mcs_internal_proof_v1' in stored
    visible_context = patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG)
    assert visible_context and '__mcs_internal_proof_v1' not in json.dumps(visible_context)
    import notify_views
    card = notify_views._patient_context_list(led.db, 1, 'background', cfg=CFG,
                                               since=None, now=time.time())
    assert '__mcs_internal_proof_v1' not in json.dumps(card)
    header = led.artifacts(patient_context_refresh_state.SOURCE_REPAIR, project_id=1)[0]
    if tamper != 'strip_provider':
        first = next(row for row in slots if json.loads(row['content'])['part'] == 0)
        doc = json.loads(first['content'])
        if tamper == 'answer':
            doc['__mcs_internal_proof_v1']['answer_text'] += ' '
        elif tamper == 'missing_proof':
            doc.pop('__mcs_internal_proof_v1')
        else:
            doc['repair_response'] = doc['__mcs_internal_proof_v1']
        with led.db:
            led.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?', (json.dumps(doc), first['artifact_id']))
        changed = [dict(row) for row in led.artifacts(patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE, project_id=1)]
        with pytest.raises(ValueError):
            patient_context_refresh_sources._verify_source_repair_rows(led.db, 1, 1, json.loads(header['meta']), changed)
    else:
        with led.db:
            for row in [header, *slots]:
                meta = json.loads(row['meta'])
                meta.pop('repair_provider')
                led.db.execute('UPDATE artifacts SET meta=? WHERE artifact_id=?', (json.dumps(meta), row['artifact_id']))
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG) is None


@pytest.mark.parametrize('failure', ['timeout','crash_after_reserve','save_failure'])
def test_uncertain_source_repair_unit_is_never_resent_on_restart_or_another_day(runtime, source_repair, monkeypatch, failure):
    led, clock, _ = runtime
    if failure == 'timeout':
        source_repair['fault'] = 'timeout'
    elif failure == 'crash_after_reserve':
        reserve = worker.cloud_policy.usage_reserver
        def factory(*args, **kwargs):
            original = reserve(*args, **kwargs)
            def uncertain(body, timeout):
                original(body, timeout)
                raise RuntimeError('synthetic process boundary after durable reserve')
            return uncertain
        monkeypatch.setattr(worker.cloud_policy, 'usage_reserver', factory)
    else:
        monkeypatch.setattr(patient_context_refresh_sources, '_source_repair_update_tx',
            lambda *args: (_ for _ in ()).throw(ValueError('context_synthetic_save_failure')))
    for _ in range(25):
        step(runtime)
        if led.artifacts(patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE, project_id=1):
            break
    else:
        pytest.fail('source repair never consumed its unit')
    before = len(source_repair['sent'])
    rights = [tuple(row) for row in led.db.execute('SELECT * FROM artifacts WHERE kind IN (?,?) ORDER BY artifact_id',
        (patient_context_refresh_state.SOURCE_REPAIR, 'cloud_usage_reserve'))]
    for _ in range(3):
        clock.wall += 86400
        step(runtime)
    assert len(source_repair['sent']) == before
    assert [tuple(row) for row in led.db.execute('SELECT * FROM artifacts WHERE kind IN (?,?) ORDER BY artifact_id',
        (patient_context_refresh_state.SOURCE_REPAIR, 'cloud_usage_reserve'))] == rights
    assert not patient_context_refresh_readiness.inference_coverage(led.db, 1, CFG)['complete']
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG) is None


def test_source_repair_sealing_checkpoint_resumes_without_repeating_a_completed_post(runtime, source_repair, monkeypatch):
    led, _, _ = runtime
    original = patient_context_quality_controller._source_repair_seal
    monkeypatch.setattr(patient_context_quality_controller, '_source_repair_seal', lambda *a: ('deferred', None))
    for _ in range(25):
        step(runtime)
        rows = led.artifacts(patient_context_refresh_state.SOURCE_REPAIR, project_id=1)
        if rows and json.loads(rows[0]['content'])['phase'] == 'sealing':
            break
    else:
        pytest.fail('completed source range was not durably marked for seal')
    before = len(source_repair['sent'])
    monkeypatch.setattr(patient_context_quality_controller, '_source_repair_seal', original)
    drain(runtime)
    assert len(source_repair['sent']) == before == 2


def test_paid_source_repair_resumes_after_candidate_save_failure_without_a_second_post(runtime, source_repair, monkeypatch):
    led, clock, _ = runtime
    update = patient_context_refresh_sources._source_repair_update_tx
    monkeypatch.setattr(patient_context_refresh_sources, '_source_repair_update_tx',
                        lambda *_args: (_ for _ in ()).throw(ValueError('synthetic save failure')))
    for _ in range(25):
        step(runtime)
        if led.artifacts('cloud_usage_result', project_id=1):
            break
    else:
        pytest.fail('paid repair did not reach its durable receipt')
    assert len(source_repair['sent']) == 1
    reserved = led.artifacts(patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE, project_id=1)
    assert len(reserved) == 1 and json.loads(reserved[0]['content'])['phase'] == 'reserved'
    assert not patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG)
    monkeypatch.setattr(patient_context_refresh_sources, '_source_repair_update_tx', update)
    clock.wall += 3600  # Keep the existing failed-save backoff; do not erase its state.
    drain(runtime)
    assert len(source_repair['sent']) == len(led.artifacts('cloud_usage_reserve', project_id=1)) == 2
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG)


# 'key' is excluded: verified paid origins may continue without the cloud key
# (see test_keyless_context_paid_history), so key absence alone is not changed evidence.
@pytest.mark.parametrize('tamper', ['duplicate_slot','duplicate_header','receipt','new_revision','scope','budget'])
def test_source_repair_rejects_changed_evidence_before_adoption(runtime, source_repair, monkeypatch, tamper):
    led, clock, _ = runtime
    original = patient_context_quality_controller._source_repair_seal
    monkeypatch.setattr(patient_context_quality_controller, '_source_repair_seal', lambda *a: ('deferred', None))
    for _ in range(25):
        step(runtime)
        if len(source_repair['sent']) == 2:
            break
    else:
        pytest.fail('two source units were not completed')
    if tamper == 'key':
        monkeypatch.setattr(worker.cloud_policy, 'api_key', lambda *a, **k: None)
    elif tamper == 'budget':
        monkeypatch.setattr(worker, 'load_config', lambda: {**CFG, 'semantic':{**CFG['semantic'], 'daily_request_budget':0}})
        monkeypatch.setattr(extract_llm_context, 'load_config', worker.load_config)
        monkeypatch.setattr(extract_llm_prepare, 'load_config', worker.load_config)
        monkeypatch.setattr(extract_llm_provider, 'load_config', worker.load_config)
        monkeypatch.setattr(extract_llm_qc, 'load_config', worker.load_config)
        monkeypatch.setattr(extract_llm_resident, 'load_config', worker.load_config)
        monkeypatch.setattr(extract_llm_runner, 'load_config', worker.load_config)
        monkeypatch.setattr(extract_llm_selection, 'load_config', worker.load_config)
        monkeypatch.setattr(extract_llm_store, 'load_config', worker.load_config)
        monkeypatch.setattr(cloud_inference, 'load_config', lambda: {**CFG, 'semantic':{**CFG['semantic'], 'daily_request_budget':0}})
    with led.db:
        if tamper in ('duplicate_slot','duplicate_header'):
            led.db.execute('INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) '
                           'SELECT kind,project_id,message_id,content,model,meta,created_at FROM artifacts WHERE kind=? LIMIT 1',
                           (patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE if tamper == 'duplicate_slot' else patient_context_refresh_state.SOURCE_REPAIR,))
        elif tamper == 'receipt':
            led.db.execute("UPDATE artifacts SET meta=json_set(meta,'$.request_fp',?) WHERE kind='cloud_usage_result'", ('f' * 64,))
        elif tamper == 'new_revision':
            revision = led.db.execute('SELECT COALESCE(MAX(seq),1) FROM message_revisions WHERE message_id=1').fetchone()[0]
            row = led.db.execute('SELECT content_hash FROM messages WHERE message_id=1').fetchone()
            led.db.execute("INSERT INTO message_revisions VALUES(?,?,?,?,?,?)", (1, revision + 1, row[0], row[0], 'full', clock.wall))
        elif tamper == 'scope':
            led.db.execute('UPDATE patients SET karte_id=99 WHERE project_id=1')
    monkeypatch.setattr(patient_context_quality_controller, '_source_repair_seal', original)
    for _ in range(3):
        clock.wall += 61
        step(runtime)
    assert not any(json.loads(row['content']).get('accepted_candidate_ref') for row in led.artifacts(patient_context_refresh_state.SCAN, project_id=1))
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG) is None


def test_source_repair_never_reinjects_rejected_seed_and_preserves_local_union(runtime, monkeypatch):
    led, clock, _ = runtime
    other = '合成の申し送りです。'
    seed(led, body=_REPAIR_HOME + other + _REPAIR_BED)
    source = list(mcs_queries.patient_context_sources(led.db, 1))[0]
    def record(text):
        return {'category':'living','subject':'patient','text':text,'evidence':text,'details':[]}
    source['items'] = [record(other)]
    protected = context_plan.source_facts(source, [record(_REPAIR_HOME)], workday_id='synthetic', discovery='new_report', found_at=patient_context_refresh_state.time.time())
    asked = []
    def answer(*args, **kwargs):
        asked.append(True)
        return {'patient_context':[record(_REPAIR_BED)]}
    monkeypatch.setattr(patient_context_quality_controller, '_ask', answer)
    repaired = patient_context_quality_controller._scan(CFG, source, {}, 'synthetic', clock.mono + 600, lambda: True,
        source_repair={'codes':['missing'],'protected':protected})
    assert {fact['text'] for fact in repaired['facts']} == {_REPAIR_HOME, _REPAIR_BED}
    assert patient_context_refresh_state._facts_sig([next(f for f in repaired['facts'] if f['id'] == protected[0]['id'])]) == patient_context_refresh_state._facts_sig(protected)
    local = patient_context_quality_controller._scan(CFG, source, {}, 'synthetic', clock.mono + 600, lambda: True)
    assert {fact['text'] for fact in local['facts']} == {other, _REPAIR_BED}
    assert len(asked) == 2


@pytest.mark.parametrize('choice,returned', [('supports', True), ('not_supported', True), ('not_supported', False)])
def test_historical_karte_repair_retains_original_question_and_answer(runtime, cloud, monkeypatch, choice, returned):
    import semantic_audit
    import semantic_policy
    import semantic_runtime
    led, clock, _ = runtime
    seed(led, body='')
    with led.db:
        led.db.execute('UPDATE patients SET karte_id=17 WHERE project_id=1')
    led.karte_summary_store(1, 17, {'comment': _REPAIR_HOME, 'updated_at': '2026-10-16T09:00:00+09:00'})
    source = next(item for item in mcs_queries.patient_context_sources(led.db, 1) if item['source'] == 'karte_summary')
    assert not source['historical']
    record = {'category': 'living', 'subject': 'patient', 'text': _REPAIR_HOME, 'evidence': _REPAIR_HOME, 'details': []}
    facts = context_plan.source_facts(source, [record], workday_id='synthetic', discovery='new_report', found_at=patient_context_refresh_state.time.time())
    assert len(facts) == 1 and facts[0]['historical'] is False
    route = patient_context_refresh_state._route(CFG, 1)
    occurrence = patient_context_refresh_sources._source_occurrence(led.db, 1, source)
    meta = {'source_key': context_plan.source_key(source), 'source_sig': context_plan.source_signature(source),
            'contract': route['contract'], 'provider': route['provider'], 'model': route['provider']['model'], 'provenance': {'backend': route['provider']['backend'], 'model': route['provider']['model'], 'profile': None},
            'source_occurrence_version': 1, 'source_occurrence': occurrence,
            'source_binding': occurrence['source_binding'], 'unit_key': '1' * 64, 'chunk_key': '2' * 64}
    checkpoint = {'complete': True, 'audited': False, 'cursor': 1, 'chunks': 1,
                  'source_occurrence_version': 1, 'source_occurrence': occurrence}
    with led.db:
        patient_context_refresh_state._replace(led, patient_context_refresh_state.CHUNK, 1,
            {'chunk_span': [0, len(source['body_text'])], 'part': 0, 'parts': 1, 'facts': facts}, meta, 0)
        patient_context_refresh_state._replace(led, patient_context_refresh_state.SCAN, 1, checkpoint, meta, 0)
    calls = []
    def judge(body, timeout):
        calls.append(body)
        answers = {}
        for qid, question in body['questions'].items():
            options = question['criteria']
            selected = choice if 'supports' in options else 'complete'
            answers[qid] = {'type': 'choice', 'choice': selected, 'confidence': 1.0,
                           'probabilities': {option: float(option == selected) for option in options}}
        return 200, {}, json.dumps({'model': _source_repair_jev.JEV_MODEL, 'answers': answers,
                                   'usage': {'input_tokens': 1, 'output_tokens': 1}}).encode()
    monkeypatch.setattr(_source_repair_jev, 'JevClient',
                        lambda **kwargs: _SOURCE_REPAIR_JEV(post_fn=judge, **kwargs))
    assert patient_context_quality_controller._quality_step(led, 1, CFG, 'synthetic', {}, clock.mono + 600,
                                         lambda: True, source=source, cloud_mode='on')[0] == 'pending'
    assessment = patient_context_refresh_state._quality_assessment(semantic_policy.runtime_config(CFG)[0])
    led.db.execute('BEGIN')
    try:
        before = patient_context_refresh_sources._source_quality_capture(led.db, 1, CFG, meta['source_key'], assessment)
    finally:
        led.db.rollback()
    fid = facts[0]['id']
    original = semantic_runtime.patient_source_question_evidence(led.db, 1, before['identity'], [fid])
    assert original['answers'][fid]['choice'] == choice and original['references'][fid]
    retained = [tuple(row) for row in led.db.execute('SELECT artifact_id,content,meta FROM artifacts '
        'WHERE kind IN (?,?) ORDER BY artifact_id', ('semantic_usage', 'patient_context_source_quality_v1'))]
    led.karte_summary_store(1, 17, {'comment': '本人は合成の住居へ転居しました。',
                                  'updated_at': '2026-10-17T09:00:00+09:00'})
    historical = next(mcs_queries.patient_context_sources(led.db, 1, mid=meta['source_key']))
    assert historical['historical']
    led.db.execute('BEGIN')
    try:
        after = patient_context_refresh_sources._source_quality_capture(led.db, 1, CFG, meta['source_key'], assessment)
    finally:
        led.db.rollback()
    assert after['identity']['source_input_key'] == before['identity']['source_input_key']
    asked = []
    def response(_cfg, payload, *_args, **_kwargs):
        asked.append(json.loads(json.dumps(payload)))
        return {'patient_context': [record] if returned else []}
    monkeypatch.setattr(patient_context_quality_controller, '_ask', response)
    repaired = patient_context_quality_controller._scan(CFG, historical, {}, 'synthetic', clock.mono + 600, lambda: True,
        source_repair={'codes': ['not_supported'], 'protected': facts if choice == 'supports' else [],
                      'historical_by_id': {fact['id']: {'historical': fact['historical']} for fact in before['facts']}})
    assert len(asked) == 1 and asked[0]['already_found'] == [] and 'historical_by_id' not in asked[0]
    if returned:
        assert len(repaired['facts']) == 1 and repaired['facts'][0]['historical'] is False
        pages = list(semantic_audit.patient_source_quality_pages(historical, repaired['facts'],
            source_input_key=before['identity']['source_input_key'], assessment=assessment))
        assert pages[0]['question_keys'][fid] == before['identity']['question_keys'][fid]
        reused = semantic_runtime.patient_source_question_evidence(led.db, 1, after['identity'], [fid])
        assert reused == original and len(calls) == 1
        if choice == 'supports':
            assert repaired['facts'][0] is facts[0]
    else:
        assert repaired['facts'] == []  # The historical map never reinjects a refused fact.
    assert [tuple(row) for row in led.db.execute('SELECT artifact_id,content,meta FROM artifacts '
        'WHERE kind IN (?,?) ORDER BY artifact_id', ('semantic_usage', 'patient_context_source_quality_v1'))] == retained


def test_source_repair_forbids_the_scan_helpers_hidden_second_question(runtime, monkeypatch):
    led, clock, _ = runtime
    seed(led, body=_REPAIR_HOME)
    source = list(mcs_queries.patient_context_sources(led.db, 1))[0]
    asked = []
    def invalid(*args, **kwargs):
        asked.append(True)
        return {'patient_context':[{'category':'living','subject':'patient','text':'not in source','evidence':'not in source','details':[]}]}
    monkeypatch.setattr(patient_context_quality_controller, '_ask', invalid)
    with pytest.raises(ValueError, match='patient_context_unsupported_items'):
        patient_context_quality_controller._scan(CFG, source, {}, 'synthetic', clock.mono + 600, lambda: True,
            source_repair={'codes':['missing'],'protected':[]})
    assert asked == [True]


def test_unchanged_missing_answer_is_not_rerolled_for_a_staged_source_candidate(runtime, source_repair):
    led, clock, _ = runtime
    source_repair['fault'] = 'omit_bed'
    for _ in range(25):
        step(runtime)
        if len(source_repair['sent']) == 2:
            break
    coverage_requests = sum(request['state']['target']['id'] == 'source_coverage'
                            for request in led.synthetic_jev_requests)
    for _ in range(5):
        clock.wall += 86400
        step(runtime)
    assert len(source_repair['sent']) == 2
    assert sum(request['state']['target']['id'] == 'source_coverage'
               for request in led.synthetic_jev_requests) == coverage_requests == 1
    assert not patient_context_refresh_readiness.inference_coverage(led.db, 1, CFG)['complete']


@pytest.mark.parametrize('changed_row', ['source','other'])
def test_unexpected_trigger_write_cannot_be_blessed_as_a_source_repair_owner_write(runtime, source_repair, changed_row):
    led, clock, _ = runtime
    before_body = led.db.execute('SELECT body_text FROM messages WHERE message_id=1').fetchone()[0]
    led.db.execute('CREATE TEMP TABLE synthetic_side_effect(value INTEGER)')
    led.db.execute('INSERT INTO synthetic_side_effect VALUES(0)')
    change = ("UPDATE messages SET body_text=body_text || '変更' WHERE message_id=1;" if changed_row == 'source'
              else 'UPDATE synthetic_side_effect SET value=value+1;')
    # TEMP keeps this entirely synthetic while allowing the trigger to see
    # the test-only side-effect table on the same connection.
    led.db.execute('CREATE TEMP TRIGGER synthetic_unexpected_repair_write AFTER UPDATE OF content ON artifacts '
        "WHEN OLD.kind='patient_context_source_quality_repair_candidate_v1' "
        "AND json_extract(NEW.content,'$.phase')='complete' BEGIN " + change + ' END')
    led.db.commit()
    for _ in range(25):
        step(runtime)
        if source_repair['sent']:
            break
    for _ in range(3):
        clock.wall += 61
        step(runtime)
    assert len(source_repair['sent']) == 1
    assert led.db.execute('SELECT body_text FROM messages WHERE message_id=1').fetchone()[0] == before_body
    assert led.db.execute('SELECT value FROM synthetic_side_effect').fetchone()[0] == 0
    slots = led.artifacts(patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE, project_id=1)
    assert slots and all(json.loads(row['content'])['phase'] == 'reserved' for row in slots)
    assert not patient_context_refresh_readiness.inference_coverage(led.db, 1, CFG)['complete']


@pytest.mark.parametrize('changed_row', ['source', 'scope', 'other', 'scan', 'progress', 'epoch'])
def test_unexpected_write_during_source_adoption_rolls_back_and_retains_stage(runtime, source_repair, monkeypatch, changed_row):
    led, _, _ = runtime
    with led.db:
        led.db.execute("INSERT INTO fetch_jobs(kind,project_id,message_id,payload,state,next_try,created_at,updated_at) "
                       "VALUES('semantic_sched',0,0,'{\"analysis_epoch\":7}','done',0,1,1)")
    led.db.execute('CREATE TEMP TABLE source_adoption_sentinel(value INTEGER)')
    led.db.execute('INSERT INTO source_adoption_sentinel VALUES(0)')
    led.db.commit()
    condition = ("NEW.kind='patient_context_scan_v1' AND "
                 "json_type(NEW.content,'$.accepted_candidate_ref')='object'")
    table, event = 'artifacts', 'INSERT'
    if changed_row == 'source':
        action = "UPDATE messages SET body_text='synthetic changed during adoption' WHERE message_id=1;"
    elif changed_row == 'scope':
        action = 'UPDATE patients SET karte_id=99 WHERE project_id=1;'
    elif changed_row == 'other':
        action = 'UPDATE source_adoption_sentinel SET value=value+1;'
    elif changed_row == 'scan':
        action = "UPDATE artifacts SET content=json_set(content,'$.audited',json('false')) WHERE artifact_id=NEW.artifact_id;"
    elif changed_row == 'progress':
        condition = (f"NEW.kind='{patient_context_refresh_state.PROGRESS}' AND EXISTS(SELECT 1 FROM artifacts WHERE "
                     "kind='patient_context_scan_v1' AND project_id=1 AND "
                     "json_type(content,'$.accepted_candidate_ref')='object')")
        action = "UPDATE artifacts SET content=json_set(content,'$.summary_pending',json('false')) WHERE artifact_id=NEW.artifact_id;"
    else:
        table, event = 'fetch_jobs', 'UPDATE'
        condition = ("NEW.kind='semantic_sched' AND json_extract(NEW.payload,'$.analysis_epoch')<1000 "
                     "AND EXISTS(SELECT 1 FROM artifacts WHERE kind='patient_context_scan_v1' AND project_id=1 "
                     "AND json_type(content,'$.accepted_candidate_ref')='object')")
        action = "UPDATE fetch_jobs SET payload=json_set(payload,'$.analysis_epoch',1000) WHERE job_id=NEW.job_id;"
    led.db.executescript('CREATE TEMP TRIGGER synthetic_source_adoption AFTER ' + event + ' ON ' + table
                        + ' WHEN ' + condition + ' BEGIN ' + action + ' END;')
    original_replace = patient_context_refresh_state._replace
    observed = []
    def observe(owner, kind, pid, content, meta, mid=None, **kwargs):
        if kind == patient_context_refresh_state.SCAN and content.get('accepted_candidate_ref') is not None:
            assert owner.db.in_transaction
            observed.append({
                'body': owner.db.execute('SELECT body_text FROM messages WHERE message_id=1').fetchone()[0],
                'scope': tuple(owner.db.execute('SELECT project_type,karte_id,is_archived FROM patients WHERE project_id=1').fetchone()),
                'scan': [tuple(row) for row in owner.db.execute('SELECT * FROM artifacts WHERE kind=? AND project_id=1', (patient_context_refresh_state.SCAN,))],
                'progress': [tuple(row) for row in owner.db.execute('SELECT * FROM artifacts WHERE kind=? AND project_id=1', (patient_context_refresh_state.PROGRESS,))],
                'epoch': tuple(owner.db.execute("SELECT job_id,payload FROM fetch_jobs WHERE kind='semantic_sched'").fetchone()),
                'stage': [tuple(row) for row in owner.db.execute('SELECT * FROM artifacts WHERE kind IN (?,?) ORDER BY artifact_id',
                                                               (patient_context_refresh_state.SOURCE_REPAIR, patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE))]})
        return original_replace(owner, kind, pid, content, meta, mid, **kwargs)
    monkeypatch.setattr(patient_context_refresh_state, '_replace', observe)
    for _ in range(35):
        result = step(runtime)
        if observed:
            break
    assert observed and result['status'] == 'source_changed' and result['done'] == 0
    before = observed[0]
    assert led.db.execute('SELECT body_text FROM messages WHERE message_id=1').fetchone()[0] == before['body']
    assert tuple(led.db.execute('SELECT project_type,karte_id,is_archived FROM patients WHERE project_id=1').fetchone()) == before['scope']
    assert led.db.execute('SELECT value FROM source_adoption_sentinel').fetchone()[0] == 0
    assert [tuple(row) for row in led.db.execute('SELECT * FROM artifacts WHERE kind=? AND project_id=1', (patient_context_refresh_state.SCAN,))] == before['scan']
    assert [tuple(row) for row in led.db.execute('SELECT * FROM artifacts WHERE kind=? AND project_id=1', (patient_context_refresh_state.PROGRESS,))] == before['progress']
    assert tuple(led.db.execute("SELECT job_id,payload FROM fetch_jobs WHERE kind='semantic_sched'").fetchone()) == before['epoch']
    assert [tuple(row) for row in led.db.execute('SELECT * FROM artifacts WHERE kind IN (?,?) ORDER BY artifact_id',
                                               (patient_context_refresh_state.SOURCE_REPAIR, patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE))] == before['stage']
    assert len(source_repair['sent']) == 2 and not led.db.in_transaction
    assert not any(json.loads(row['content']).get('accepted_candidate_ref') for row in led.artifacts(patient_context_refresh_state.SCAN, project_id=1))
    assert not patient_context_refresh_readiness.inference_coverage(led.db, 1, CFG)['complete']


@pytest.mark.parametrize('changed', ['claim', 'revision', 'key', 'scope'])
def test_source_repair_losing_its_claim_after_the_budget_reservation_cannot_post(runtime, source_repair, monkeypatch, changed):
    led, clock, _ = runtime
    reserve = worker.cloud_policy.usage_reserver
    def factory(*args, **kwargs):
        original = reserve(*args, **kwargs)
        def changed_after_commit(body, timeout):
            reservation = original(body, timeout)
            assert not led.db.in_transaction
            if changed == 'key':
                monkeypatch.setattr(worker.cloud_policy, 'api_key', lambda *a, **k: None)
            with led.db:
                if changed == 'claim':
                    led.db.execute("UPDATE fetch_jobs SET payload=json_set(payload,'$.token','synthetic-other-owner') WHERE kind=?",
                                   (patient_context_refresh_state.QUALITY_CLAIM,))
                elif changed == 'revision':
                    seq = led.db.execute('SELECT COALESCE(MAX(seq),1) FROM message_revisions WHERE message_id=1').fetchone()[0]
                    digest = led.db.execute('SELECT content_hash FROM messages WHERE message_id=1').fetchone()[0]
                    led.db.execute('INSERT INTO message_revisions VALUES(?,?,?,?,?,?)',
                                   (1, seq + 1, digest, digest, 'full', clock.wall))
                elif changed == 'scope':
                    led.db.execute('UPDATE patients SET karte_id=99 WHERE project_id=1')
            return reservation
        return changed_after_commit
    monkeypatch.setattr(worker.cloud_policy, 'usage_reserver', factory)
    for _ in range(25):
        step(runtime)
        if led.artifacts(patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE, project_id=1):
            break
    assert not source_repair['sent']
    headers = led.artifacts(patient_context_refresh_state.SOURCE_REPAIR, project_id=1)
    slots = led.artifacts(patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE, project_id=1)
    reserves = led.artifacts('cloud_usage_reserve', project_id=1)
    results = led.artifacts('cloud_usage_result', project_id=1)
    assert len(headers) == len(slots) == len(reserves) == len(results) == 1
    slot = json.loads(slots[0]['meta'])
    reservation, result = json.loads(reserves[0]['meta']), json.loads(results[0]['meta'])
    assert json.loads(slots[0]['content'])['phase'] == 'reserved'
    assert slot['reservation_artifact_id'] == reserves[0]['artifact_id']
    assert slot['reservation_id'] == reservation['reservation_id'] == result['reservation_id']
    assert result['http_class'] == 'not_sent' and result['cost_usd'] == '0'
    assert worker.cloud_policy.usage_report(led)['unresolved_requests'] == 0
    original = [(item['artifact_id'], item['content'], item['meta']) for item in (headers[0], slots[0], reserves[0])]
    # The original input keeps its spent right and unresolved unit slot. A real
    # new revision may start B separately; it cannot redispatch this old unit.
    for _ in range(2):
        clock.wall += 61
        step(runtime)
    assert [tuple(led.db.execute('SELECT artifact_id,content,meta FROM artifacts WHERE artifact_id=?', (aid,)).fetchone())
            for aid, _content, _meta in original] == original
    assert led.db.execute("SELECT COUNT(*) FROM artifacts WHERE kind='cloud_usage_reserve' "
                          "AND json_extract(meta,'$.owner.repair_input_key')=?",
                          (slot['repair_input_key'],)).fetchone()[0] == 1
    assert not patient_context_refresh_readiness.inference_coverage(led.db, 1, CFG)['complete']


@pytest.mark.parametrize('stop', ['length_once','capacity_once','thinking_length_once'])
def test_source_repair_persists_a_known_stop_before_continuing_finite_children(runtime, source_repair, stop):
    led, clock, _ = runtime
    source_repair['fault'] = stop
    for _ in range(25):
        step(runtime)
        if source_repair['sent']:
            break
    slots = led.artifacts(patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE, project_id=1)
    assert len(slots) == 1 and json.loads(slots[0]['content'])['phase'] == 'split'
    original_unit = json.loads(slots[0]['meta'])['unit_key']
    header = led.artifacts(patient_context_refresh_state.SOURCE_REPAIR, project_id=1)[0]
    assert json.loads(header['content'])['split'] == 1
    clock.wall += 86400
    drain(runtime)
    reservations = [json.loads(row['meta']) for row in led.artifacts('cloud_usage_reserve', project_id=1)]
    assert len(reservations) == len(source_repair['sent'])
    assert len({row['unit_key'] for row in reservations}) == len(reservations)
    assert sum(row['unit_key'] == original_unit for row in reservations) == 1
    results = led.artifacts('cloud_usage_result', project_id=1)
    assert len(results) == len(reservations)
    assert all(json.loads(row['meta'])['error_kind'] is None for row in results)
    assert len(led.artifacts(patient_context_refresh_state.SOURCE_REPAIR, project_id=1)) == 1
    assert patient_context_refresh_readiness.inference_coverage(led.db, 1, CFG)['complete']


@pytest.mark.parametrize('stage', ['summary', 'repair'])
def test_thinking_only_length_holds_summary_and_consumes_no_second_repair(runtime, cloud, monkeypatch, stage):
    led, clock, _ = runtime
    facts = [{'id':fid,'category':'living','text':f'完全合成の居住記録{fid}です。',
              'source':'chat','project_id':1,'message_id':1,'posted_at':None,
              'posted_at_ts':1,'subject':'patient'} for fid in ('a','b')]
    seed(led, body=''.join(fact['text'] for fact in facts))
    calls, results = [], []

    def post(body, timeout):
        assert not led.db.in_transaction
        calls.append(body)
        return 200, {}, json.dumps({'model':body['model'],'stop_reason':'max_tokens',
            'content':[{'type':'thinking','thinking':'synthetic-hidden'}],
            'usage':{'input_tokens':10,'output_tokens':10}}).encode()

    client = _SOURCE_REPAIR_CLIENT('synthetic', post_fn=post)

    def length_only(prompt, *, deadline, max_tokens):
        return client.complete(prompt, deadline=deadline, max_tokens=max_tokens,
            after_result=lambda reservation, meta, **_answer:results.append(meta), reserve_fn=lambda *args: None)

    deadline = clock.mono + 600
    if stage == 'summary':
        with pytest.raises(ValueError, match='patient_context_length_stop'):
            patient_context_quality_controller._summary(CFG, facts, deadline, lambda:True, provider=length_only)
    else:
        # Seed the negative assessment/owner boundary; retain the real one-use repair reservation.
        from contextlib import nullcontext
        monkeypatch.setattr(patient_context_quality_receipts, '_quality_owns', lambda *args:True)
        monkeypatch.setattr(patient_context_quality_receipts, '_quality_failed', lambda *args:True)
        monkeypatch.setattr(patient_context_quality_receipts, '_quality_answers', lambda *args:{
            'a':{'choice':'supports','confidence':1},'b':{'choice':'important_missing','confidence':1}})
        monkeypatch.setattr(worker.cloud_policy, 'pricing_valid', lambda *args, **kwargs: True)
        monkeypatch.setattr(worker.writer_lock, 'updater_state', lambda: (False, 1))
        monkeypatch.setattr(worker.cloud_backlog, 'owner_alive', lambda: True)
        monkeypatch.setattr(worker.cloud_backlog, 'request_slot', lambda *_: nullcontext(True))
        monkeypatch.setattr(worker.anthropic_client.AnthropicClient, 'request',
                            lambda _self, method, body, timeout, **kwargs: post(body, timeout))
        monkeypatch.setattr(cloud_inference, 'CloudInferenceUnit', _SOURCE_REPAIR_PROVIDER)
        identity = {'fact_ids':['a','b'],'input_key':'1'*64,'audit_key':'2'*64,
                    'candidate_key':'3'*64,'failure_key':'4'*64}
        doc = {'summary':[{'text':facts[0]['text'],'fact_ids':['a']}]}
        args = (led, 1, CFG, 'synthetic-night', doc, identity, 'synthetic-claim',
                lambda *args:True, deadline, lambda:True, facts, {}, .9, {'groups':[],'relations':[]})
        assert patient_context_quality_controller._quality_repair_candidate(*args, cloud_mode='on') == ('held', None)
        assert len(led.artifacts(patient_context_refresh_state.QUALITY_REPAIR, project_id=1)) == 1
        results.extend(json.loads(row['meta']) for row in led.artifacts('cloud_usage_result', project_id=1))
        assert patient_context_quality_controller._quality_repair_candidate(*args, cloud_mode='on') == ('held', None)
        assert not led.artifacts(patient_context_refresh_state.QUALITY_REPAIR_CANDIDATE, project_id=1)
    assert len(calls) == len(results) == 1 and results[0]['error_kind'] is None
    assert results[0]['usage']['output_tokens'] == 10 and 'synthetic-hidden' not in json.dumps(results)
    assert document(led) is None and not led.artifacts(patient_context_refresh_state.QUALITY_PASS, project_id=1)


@pytest.mark.parametrize('changed', ['revision','first_seen','scope'])
def test_new_raw_occurrence_restarts_b_without_deleting_prior_original_chunks(runtime, cloud, changed):
    led, clock, _ = runtime
    seed(led, body='見出しのない完全合成の居住記録。')
    drain(runtime)
    for generation in (2, 3):
        old = [tuple(row) for row in led.db.execute('SELECT artifact_id,content,meta FROM artifacts WHERE kind=? ORDER BY artifact_id',
                                                   (patient_context_refresh_state.CHUNK,))]
        with led.db:
            if changed == 'revision':
                led.db.execute('BEGIN IMMEDIATE')
                before = context_refresh.dependency_loss.capture_tx(led.db, 1, 1)
                context_refresh.dependency_loss.record_tx(led.db, before)
                previous = led.db.execute('SELECT COALESCE(MAX(seq),1) FROM message_revisions WHERE message_id=1').fetchone()[0]
                body_hash = led.db.execute('SELECT content_hash FROM messages WHERE message_id=1').fetchone()[0]
                led.db.execute('INSERT INTO message_revisions VALUES(?,?,?,?,?,?)',
                               (1, previous + 1, body_hash, body_hash, 'full', clock.wall))
            elif changed == 'first_seen':
                led.db.execute('UPDATE messages SET first_seen=first_seen+1 WHERE message_id=1')
            else:
                led.db.execute('UPDATE patients SET karte_id=? WHERE project_id=1', (generation,))
        assert patient_context_refresh_readiness._pending(led.db, 1, CFG)[2]['B']
        assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG) is None
        if changed == 'revision':
            assert step(runtime)['reason'] == 'patient_context_waiting'
            assert [tuple(row) for row in led.db.execute(
                'SELECT artifact_id,content,meta FROM artifacts WHERE kind=? ORDER BY artifact_id',
                (patient_context_refresh_state.CHUNK,))] == old
            return
        if changed == 'scope':
            # A different patient scope is a new context generation.
            clock.wall += 3 * 60 * 60
            clock.mono += 3 * 60 * 60
        drain(runtime)
        current = {row[0]:tuple(row) for row in led.db.execute('SELECT artifact_id,content,meta FROM artifacts WHERE kind=?',
                                                             (patient_context_refresh_state.CHUNK,))}
        assert all(current[row[0]] == row for row in old)
        assert len(current) == len(old) + 1
        assert patient_context_refresh_readiness.inference_coverage(led.db, 1, CFG)['complete']
    keys = [json.loads(row['meta'])['unit_key'] for row in led.artifacts(patient_context_refresh_state.CHUNK, project_id=1)]
    assert len(keys) == len(set(keys)) == 3


def test_scope_aba_holds_an_unproven_original_cursor_without_reposting_or_overwriting(runtime, cloud):
    led, clock, _ = runtime
    seed(led, body='見出しのない完全合成の居住記録。')
    drain(runtime)
    with led.db:
        led.db.execute('UPDATE patients SET karte_id=99 WHERE project_id=1')
    # Rebuild the new scope; the later return to the old scope stays immediate.
    clock.wall += 3 * 60 * 60
    clock.mono += 3 * 60 * 60
    drain(runtime)
    originals = [tuple(row) for row in led.db.execute('SELECT artifact_id,content,meta FROM artifacts WHERE kind=? ORDER BY artifact_id',
                                                     (patient_context_refresh_state.CHUNK,))]
    calls = len(cloud[0])
    with led.db:
        led.db.execute('UPDATE patients SET karte_id=NULL WHERE project_id=1')
    step(runtime)
    assert len(cloud[0]) == calls
    assert [tuple(row) for row in led.db.execute('SELECT artifact_id,content,meta FROM artifacts WHERE kind=? ORDER BY artifact_id',
                                                (patient_context_refresh_state.CHUNK,))] == originals
    checkpoint = led.artifacts(patient_context_refresh_state.SCAN, project_id=1)[-1]
    stored = json.loads(checkpoint['content'])
    assert stored['held'] and stored['failure'] == 'patient_context_original_unit_unverified'
    assert not patient_context_refresh_readiness.inference_coverage(led.db, 1, CFG)['complete']


@pytest.mark.parametrize('field', ['invalidated','source_key'])
def test_new_occurrence_marker_never_uses_duplicate_metadata_as_legacy(runtime, cloud, field):
    led, _, _ = runtime
    seed(led, body='見出しのない完全合成の居住記録。')
    drain(runtime)
    original = led.db.execute('SELECT artifact_id,meta FROM artifacts WHERE kind=?', (patient_context_refresh_state.CHUNK,)).fetchone()
    value = '0' if field == 'invalidated' else '1'
    malformed = '{"' + field + '":' + value + ',' + original['meta'][1:-1] + ',"' + field + '":' + value + '}'
    with led.db:
        led.db.execute('UPDATE artifacts SET meta=? WHERE artifact_id=?', (malformed, original['artifact_id']))
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG) is None
    assert not patient_context_refresh_readiness.inference_coverage(led.db, 1, CFG)['complete']


def summary_repair_wire(runtime, monkeypatch, tmp_path, *, answered=None):
    """Seed one patient whose overview audit fails, with a real paid repair unit; needs the ``cloud`` fixture.

    Returns the list of repair POST bodies. ``answered()`` runs once, inside the
    first repair POST, as its answer is on its way back."""
    from contextlib import nullcontext

    led, _, _ = runtime
    monkeypatch.setitem(CFG, 'cloud_llm', {'mode': 'on', 'provider': 'openai', 'project_ids': [1],
                                           'routes': ['patient_context']})
    monkeypatch.setattr(worker, 'HOME', str(tmp_path))
    monkeypatch.setattr(extract_llm_engine, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_prepare, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_provider, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_resident, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_selection, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_source_contract, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_store, 'HOME', worker.HOME)
    monkeypatch.setattr(cloud_inference, 'resolve_cloud_settings', lambda cfg: worker.cloud_policy.resolve_settings(cfg, worker.HOME)[0])
    monkeypatch.setattr(worker.cloud_policy, 'provider_key', lambda *_args: 'synthetic-key')
    monkeypatch.setattr(worker.cloud_policy, 'pricing_valid', lambda *args, **kwargs: True)
    monkeypatch.setattr(worker.writer_lock, 'updater_state', lambda: (False, 1))
    monkeypatch.setattr(worker.cloud_backlog, 'request_slot', lambda *_args: nullcontext(True))
    monkeypatch.setattr(worker.cloud_backlog, 'owner_alive', lambda: True)

    class Initial:
        def __init__(self, _ledger, cfg, **kwargs):
            self.current = kwargs['current']
            self.contract = cloud_inference.cloud_provider_contract(cfg, route='patient_context', purpose='patient_context')
            self.model = self.contract['model']
            self.possibly_sent = False

        def guard(self):
            if not self.current():
                raise cloud_inference.CloudFallback('synthetic_stale')

        def commit_guard(self):
            self.guard()

        def discard(self):
            pass

        def __call__(self, prompt, **kwargs):
            self.guard()
            payload = json.loads(prompt)
            if 'reports' in payload:
                assert len(payload['reports']) == 2
                answer = {'fact_ids': [payload['reports'][0]['id']]}
            else:
                answer = {'patient_context': [
                    {'category': 'living', 'subject': 'patient', 'text': text,
                     'evidence': text, 'details': []}
                    for text in (_REPAIR_HOME, _REPAIR_BED) if text in payload['source']]}
            self.possibly_sent = True
            return {'status': 200, 'finish_reason': 'stop', 'text': json.dumps(answer)}

    monkeypatch.setattr(cloud_inference, 'CloudInferenceUnit', lambda *args, **kwargs:
                        _SOURCE_REPAIR_PROVIDER(*args, **kwargs)
                        if kwargs.get('purpose') == 'quality_repair' else Initial(*args, **kwargs))
    sends = []
    hooks = [answered] if answered is not None else []
    real_client = worker.openai_client.OpenAIClient

    class Client(real_client):
        def request(self, method, body, timeout, **kwargs):
            assert timeout > 0 and not led.db.in_transaction
            prompt = json.loads(body['input'])
            assert prompt['previous'] and prompt['findings'] and len(prompt['reports']) == 2
            sends.append(body)
            answer = json.dumps({'fact_ids': [row['id'] for row in prompt['reports']]})
            if hooks:
                hooks.pop()()
            return 200, {}, json.dumps({'status': 'completed', 'model': self.model, 'service_tier': 'default',
                'output': [{'type': 'message', 'role': 'assistant', 'content': [
                    {'type': 'output_text', 'text': answer}]}],
                'usage': {'input_tokens': 2, 'output_tokens': 1, 'total_tokens': 3,
                          'input_tokens_details': {'cached_tokens': 0, 'cache_write_tokens': 0}}}).encode()

    monkeypatch.setattr(worker.openai_client, 'OpenAIClient', Client)

    def judge(body, timeout):
        assert timeout > 0 and not led.db.in_transaction
        led.synthetic_jev_requests.append(body)
        answers = {}
        for qid, question in body['questions'].items():
            options = question['criteria']
            choice = ('supports' if 'supports' in options else
                      'complete' if 'complete' in options else 'important_missing')
            assert choice in options
            answers[qid] = {'type': 'choice', 'choice': choice, 'confidence': 1.0,
                            'probabilities': {option: float(option == choice) for option in options}}
        return 200, {}, json.dumps({'model': _source_repair_jev.JEV_MODEL, 'answers': answers,
                                   'usage': {'input_tokens': 1, 'output_tokens': 1}}).encode()

    monkeypatch.setattr(_source_repair_jev, 'JevClient', lambda **kwargs: _SOURCE_REPAIR_JEV(post_fn=judge, **kwargs))
    seed(led, body=_REPAIR_HOME + _REPAIR_BED)
    return sends


def publish_summary_repair(runtime, monkeypatch, tmp_path, *, save_interrupted=False, before_repair=None):
    """Drive one synthetic paid summary repair to publication; needs the ``cloud`` fixture.

    ``before_repair(sends)`` runs once the summary's audit failed, before the repair is asked."""
    led, _, _ = runtime
    sends = summary_repair_wire(runtime, monkeypatch, tmp_path)
    if save_interrupted:
        prove = patient_context_quality_receipts._new_summary_repair_response
        monkeypatch.setattr(patient_context_quality_receipts, '_new_summary_repair_response',
                            lambda *_args: (_ for _ in ()).throw(ValueError('synthetic save failure')))
        for _ in range(25):
            step(runtime)
            if led.artifacts('cloud_usage_result', project_id=1):
                break
        else:
            pytest.fail('paid summary repair did not reach its durable receipt')
        assert len(sends) == 1 and not led.artifacts(patient_context_refresh_state.QUALITY_REPAIR_CANDIDATE, project_id=1)
        monkeypatch.setattr(patient_context_quality_receipts, '_new_summary_repair_response', prove)
        runtime[1].wall += 3600
    if before_repair is not None:
        for _ in range(25):
            if led.artifacts(patient_context_refresh_state.QUALITY_FAIL, project_id=1):
                break
            step(runtime)
        else:
            pytest.fail('the summary audit did not fail')
        assert not sends
        before_repair(sends)
    drain(runtime)
    assert len(sends) == 1
    return sends


@pytest.mark.parametrize('role,left_scope,reason', [
    ('local_takeover', False, context_refresh.CHILD_WAIT_REASON),
    ('local_takeover', True, 'summary_quality_deferred'),
    ('local', True, 'summary_quality_deferred'),
])
def test_a_local_lane_never_sends_a_summary_quality_repair(runtime, cloud, monkeypatch, tmp_path, role, left_scope, reason):
    """Reproduction: the overview's audit failed and a takeover lane sent its repair to the
    cloud. A local lane defers it as with the cloud off; a child pass then makes it once."""
    led, clock, _ = runtime

    def takeover(sends):
        reserved = len(led.artifacts('cloud_usage_reserve'))
        real = worker._cloud_mode
        if left_scope:
            monkeypatch.setattr(worker, '_cloud_mode', lambda *args: 'off')
            follow_cloud_mode(monkeypatch, worker)
        outcomes = []
        for _ in range(4):
            clock.mono += context_refresh.CHILD_WAIT_S
            clock.wall += 61
            outcomes.append(step(runtime, role=role))
        assert not sends and len(led.artifacts('cloud_usage_reserve')) == reserved, outcomes
        waited = [outcome for outcome in outcomes if outcome.get('lane') == 'A' and outcome['status'] == 'deferred']
        assert waited and {outcome['reason'] for outcome in waited} == {reason}, outcomes
        progress = patient_context_refresh_state._latest(led.db, patient_context_refresh_state.PROGRESS, 1)[0]
        assert progress['quality_state'] == 'deferred', progress
        monkeypatch.setattr(worker, '_cloud_mode', real)
        clock.wall += 3600   # the deferred unit's retry is due for the child

    publish_summary_repair(runtime, monkeypatch, tmp_path, before_repair=takeover)


@pytest.mark.parametrize('save_interrupted', [False, True])
def test_openai_summary_high_repair_is_audited_published_and_rechecked(runtime, cloud, monkeypatch, tmp_path, save_interrupted):
    """A paid repair remains bound to its response through publication and later reads."""
    led, _, _ = runtime
    sends = publish_summary_repair(runtime, monkeypatch, tmp_path, save_interrupted=save_interrupted)
    assert sends[0]['model'] == 'gpt-6.1-sol' and sends[0]['reasoning'] == {'effort': 'high'}
    assert sends[0]['max_output_tokens'] == 32768
    assert led.artifacts(patient_context_refresh_state.QUALITY_FAIL, project_id=1)
    assert led.artifacts(patient_context_refresh_state.QUALITY_PASS, project_id=1)
    candidates = led.artifacts(patient_context_refresh_state.QUALITY_REPAIR_CANDIDATE, project_id=1)
    assert len(candidates) == 1
    candidate = candidates[0]
    content, candidate_meta = json.loads(candidate['content']), json.loads(candidate['meta'])
    assert candidate_meta['repair_version'] == 1 and len(content['fact_ids']) == 2
    assert '__mcs_internal_proof_v1' in content and 'repair_response' not in content
    import mcs_view
    _meta, visible = mcs_view._artifact_json(candidate)
    assert '__mcs_internal_proof_v1' not in visible
    doc, meta = patient_context_refresh_state._latest(led.db, patient_context_refresh_state.KIND, 1)
    assert [entry['fact_ids'][0] for entry in doc['summary']] == content['fact_ids']
    assert meta['quality_repair_ref']['artifact_id'] == candidate['artifact_id']
    visible_context = patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG)
    assert visible_context and '__mcs_internal_proof_v1' not in json.dumps(visible_context)
    import notify_views
    card = notify_views._patient_context_list(led.db, 1, 'background', cfg=CFG,
                                               since=None, now=time.time())
    assert '__mcs_internal_proof_v1' not in json.dumps(card)
    step(runtime)
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG) and len(sends) == 1

    content['__mcs_internal_proof_v1']['answer_text'] += ' '
    with led.db:
        led.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?',
                       (json.dumps(content), candidate['artifact_id']))
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG) is None
    assert len(sends) == 1


def _paid_answer_closed(led):
    """Whether a paid answer was ended by a disposition, as its own row or inline in its result."""
    return bool(led.artifacts('cloud_usage_disposition')) or any(
        'disposition' in json.loads(row['meta']) for row in led.artifacts('cloud_usage_result'))


def _answer_changes(led, clock, change):
    """What happens while the repair answer is on its way back: the pass's deadline passes
    (``deadline_wall_ahead``: with the wall clock stepped 5 s further ahead), or the patient
    is paused (a real stop, the control)."""
    def answered():
        if change.startswith('deadline'):
            clock.mono += 601   # a pass's deadline is its start + 600; the answer is already in
            if change == 'deadline_wall_ahead':
                clock.wall += 606
        else:
            led.artifact_add(mcs_queries.SEMANTIC_CONTROL_KIND, 'paused', 1)
    return answered


@pytest.mark.parametrize('change', ['deadline', 'deadline_wall_ahead', 'paused'])
def test_a_summary_repair_answer_received_as_the_deadline_passes_is_stored_unless_another_check_fails(
        runtime, cloud, monkeypatch, tmp_path, change):
    """The paid overview repair answer arrives, then the pass's deadline passes before it is
    stored. Only the deadline is lifted for the checks after the answer: the candidate is
    stored in that pass, nothing closes the paid answer, and the overview is published without
    a second POST. The pass's generation lease, a wall-clock lease, still covers that store
    when the wall clock has run ahead of the monotonic one (``deadline_wall_ahead``; without
    the longer lease the received check refuses for admission and closes the answer). A pause
    at the same moment still refuses the store and closes it (control)."""
    led, clock, _ = runtime
    sends = summary_repair_wire(runtime, monkeypatch, tmp_path, answered=_answer_changes(led, clock, change))
    for _ in range(25):
        if led.artifacts(patient_context_refresh_state.QUALITY_FAIL, project_id=1):
            break
        step(runtime)
    else:
        pytest.fail('the summary audit did not fail')
    assert not sends
    for _ in range(10):
        if sends:
            break
        step(runtime)
    assert len(sends) == 1
    candidates = led.artifacts(patient_context_refresh_state.QUALITY_REPAIR_CANDIDATE, project_id=1)
    if change == 'paused':
        assert _paid_answer_closed(led) and not candidates
        return
    # Fails without the received-answer window: the checks after the answer refused it for
    # the deadline alone, so the pass held the spent repair and stored no candidate.
    assert len(candidates) == 1
    assert not _paid_answer_closed(led)
    clock.wall += 61   # past the retry of the pass that ran out of time
    drain(runtime)
    assert len(sends) == 1
    assert led.artifacts(patient_context_refresh_state.QUALITY_PASS, project_id=1)
    _doc, meta = patient_context_refresh_state._latest(led.db, patient_context_refresh_state.KIND, 1)
    assert meta['quality_repair_ref']['artifact_id'] == candidates[0]['artifact_id']
    assert not _paid_answer_closed(led)


@pytest.mark.parametrize('change', ['deadline', 'paused'])
def test_a_source_repair_answer_received_as_the_deadline_passes_is_stored_unless_another_check_fails(
        runtime, source_repair, change):
    """The first paid source repair unit's answer arrives, then the pass's deadline passes
    before it is stored. Only the deadline is lifted for the checks after the answer: the unit
    is stored in that pass, nothing closes the paid answer, and the next passes send only the
    second unit. A pause at the same moment still refuses the store and closes it (control)."""
    led, clock, _ = runtime
    for _ in range(20):
        result = step(runtime)
        if led.artifacts('patient_context_source_quality_fail_v1', project_id=1):
            break
        assert result['status'] in ('progressed', 'deferred')
    else:
        pytest.fail('independent source coverage oracle did not find the omitted bed')
    assert not source_repair['sent']
    source_repair['answered'] = _answer_changes(led, clock, change)
    for _ in range(10):
        if source_repair['sent']:
            break
        step(runtime)
    assert len(source_repair['sent']) == 1 and 'answered' not in source_repair
    phases = [json.loads(row['content'])['phase']
              for row in led.artifacts(patient_context_refresh_state.SOURCE_REPAIR_CANDIDATE, project_id=1)]
    if change == 'paused':
        assert _paid_answer_closed(led) and phases == ['reserved']
        return
    # Fails without the received-answer window: the checks after the answer refused it for
    # the deadline alone, so the unit's slot stayed reserved with nothing stored.
    assert phases and 'reserved' not in phases
    assert not _paid_answer_closed(led)
    clock.wall += 61   # past the retry of the pass that ran out of time
    drain(runtime)
    assert len(source_repair['sent']) == 2
    assert len(led.artifacts('cloud_usage_reserve', project_id=1)) == 2
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG)
    assert not _paid_answer_closed(led)

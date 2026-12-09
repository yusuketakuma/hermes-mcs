"""Synthetic first-failed-gate diagnostics preserve recovery and fact-stage holds."""
import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest

import cloud_backlog_codes
import semantic_fact_stages as facts
import semantic_job_assessment
import semantic_job_run
import semantic_summary_stages as summary
from inference_version import CURRENT_VERSION, VERSION_KEY


@pytest.fixture
def empty_candidate(monkeypatch):
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE artifacts (artifact_id INTEGER PRIMARY KEY,kind,project_id,message_id,content,meta)')
    content = {'target_message_id': 1, 'claims': [{'synthetic': True}]}
    marker = {VERSION_KEY: CURRENT_VERSION, 'fingerprint': 'fp', 'empty_repair': True,
              'policy_fingerprint': 'policy', 'repair_count': 1}
    meta = {VERSION_KEY: CURRENT_VERSION, 'schema': summary.SCHEMA_VERSION, 'stage': 'empty_repair',
            'fingerprint': 'fp', 'policy_fingerprint': 'policy', 'publication_mode': 'assist',
            'target_revision': 'revision', 'repair_artifact_id': 1, 'claim_input_binding': 'binding',
            'prior': [], 'provider_provenance': {'synthetic': True}, 'audit_state': 'ready',
            'partial_answers': {}}
    calls = []
    monkeypatch.setattr(summary, '_summary_producer', lambda *_: calls.append('producer') or {'synthetic': True})
    monkeypatch.setattr(summary, '_claim_input_binding', lambda *_: calls.append('binding') or 'binding')
    monkeypatch.setattr(summary, '_empty_repair_prior', lambda *_: calls.append('prior') or [])
    monkeypatch.setattr(summary, '_summary_provenance', lambda *_: calls.append('proof') or {'synthetic': True})

    def seed(candidate_content=content, candidate_meta=meta, marker_content=None, marker_meta=marker):
        db.execute('DELETE FROM artifacts')
        if marker_meta is not None:
            db.execute('INSERT INTO artifacts VALUES (1,?,1,1,?,?)',
                       (summary.KIND_REPAIR, json.dumps(marker_content or {'target_message_id': 1}),
                        json.dumps(marker_meta)))
        if candidate_meta is not None:
            db.execute('INSERT INTO artifacts VALUES (2,?,1,1,?,?)',
                       (summary.KIND_CANDIDATE, json.dumps(candidate_content), json.dumps(candidate_meta)))
        db.commit()
        calls.clear()

    yield db, content, meta, marker, calls, seed
    db.close()


@pytest.mark.parametrize('where,key,value,reason,calls', [
    ('marker', 'fingerprint', 9, 'marker_invalid', []),
    ('marker', 'fingerprint', 'other', 'marker_binding', []),
    ('marker', 'invalidated', True, 'marker_currentness', []),
    ('candidate', 'stale', True, 'candidate_currentness', ['producer']),
    ('candidate', 'target_revision', 'other', 'candidate_binding', ['producer']),
    ('candidate', 'repair_artifact_id', True, 'marker_link', ['producer']),
    ('marker', 'repair_count', 2, 'marker_link', ['producer']),
    ('content', 'claims', [], 'claims_invalid', ['producer']),
    ('candidate', 'claim_input_binding', 'other', 'claim_binding', ['producer', 'binding']),
    ('candidate', 'prior', ['synthetic-private-detail'], 'prior_unverified', ['producer', 'binding', 'prior']),
    ('candidate', 'provider_provenance', {'synthetic-private-detail': True}, 'provenance_unverified',
     ['producer', 'binding', 'prior', 'proof']),
    ('candidate', 'audit_state', 'waiting', 'audit_not_ready', ['producer', 'binding', 'prior', 'proof']),
    ('candidate', 'partial_answers', {'synthetic-private-detail': True}, 'audit_not_ready',
     ['producer', 'binding', 'prior', 'proof']),
])
def test_empty_repair_first_failed_gate_is_read_only(empty_candidate, where, key, value, reason, calls):
    db, content, meta, marker, observed, seed = empty_candidate
    content, meta, marker = copy.deepcopy(content), copy.deepcopy(meta), copy.deepcopy(marker)
    {'content': content, 'candidate': meta, 'marker': marker}[where][key] = value
    seed(content, meta, marker_meta=marker)
    before = db.total_changes
    statements = []
    db.set_trace_callback(statements.append)
    diag = {}
    assert summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                         reason_out=diag) == (None, True)
    assert diag == {'code': 'empty_repair_' + reason}
    assert diag['code'] in cloud_backlog_codes._SEMANTIC_STOP_REASONS
    assert observed == calls
    assert db.total_changes == before
    # past the marker gates, a candidate linked to the marker gets one more
    # read: a committed result of it
    expected = 2 if (where == 'marker' and key != 'repair_count') or key == 'repair_artifact_id' else 3
    assert len(statements) == expected and all(s.startswith('SELECT ') for s in statements)
    assert 'synthetic-private-detail' not in json.dumps(diag)


@pytest.mark.parametrize('case,reason,reserved', [
    ('no_marker', 'marker_missing', True),
    ('no_rows', 'marker_missing', False),
    ('bad_content', 'candidate_invalid', True),
    ('bad_marker', 'marker_invalid', True),
])
def test_empty_missing_records_preserve_reservation(empty_candidate, case, reason, reserved):
    db, content, meta, marker, _, seed = empty_candidate
    seed(None if case == 'bad_content' else content,
         None if case == 'no_rows' else meta,
         marker_meta=None if case in ('no_rows', 'no_marker') else ([] if case == 'bad_marker' else marker))
    diag = {}
    assert summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                         reason_out=diag) == (None, reserved)
    assert diag == {'code': 'empty_repair_' + reason}


def _redone_pre_audit(db, meta, content, artifact_id, **changes):
    redone = dict(meta, stage='pre_audit', **changes)
    redone.pop('repair_artifact_id')
    db.execute('INSERT INTO artifacts VALUES (?,?,1,1,?,?)',
               (artifact_id, summary.KIND_CANDIDATE, json.dumps(content), json.dumps(redone)))
    db.commit()


@pytest.mark.parametrize('earlier_pre_audit', [False, True])
def test_marker_without_its_result_releases_the_target(empty_candidate, earlier_pre_audit):
    """A repair that left no candidate (an empty or missing result, or a stop after dispatch)
    reserves nothing: the spent repair stays on its marker and the target is summarized once
    without a repair, instead of being held for good on an earlier pre-audit candidate."""
    db, content, meta, _, calls, seed = empty_candidate
    seed(content, None)
    if earlier_pre_audit:
        _redone_pre_audit(db, meta, dict(content, claims=[]), 0)
    before = db.total_changes
    diag = {}
    assert summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                         reason_out=diag) == (None, False)
    assert diag == {'code': 'empty_repair_result_missing'}
    assert calls == [] and db.total_changes == before


@pytest.mark.parametrize('superseded', [False, True])
def test_markers_own_candidate_is_judged_under_a_later_pre_audit_candidate(empty_candidate, monkeypatch,
                                                                           superseded):
    """A pre-audit candidate written after a superseded release does not hold the target on
    its own binding: the candidate linked to the marker is validated."""
    db, content, meta, _, calls, seed = empty_candidate
    seed(content, meta)
    _redone_pre_audit(db, meta, content, 5)
    if superseded:
        monkeypatch.setattr(summary, '_empty_repair_prior', lambda *_: ['synthetic-newer-pair'])
        monkeypatch.setattr(summary, '_empty_repair_prior_superseded', lambda *_: True)
    diag = {}
    result = summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                             reason_out=diag)
    if superseded:
        assert result == (None, False) and diag == {'code': 'empty_repair_prior_superseded'}
    else:
        recovered, reserved = result
        assert reserved is True and recovered['content'] == content and recovered['meta'] == meta
        assert diag == {}


@pytest.mark.parametrize('bound_to_facts', [True, False])
def test_fact_rewrite_is_judged_on_the_markers_own_candidate(empty_candidate, monkeypatch, bound_to_facts):
    """A fact row written after the reservation releases the target only when the marker's
    own candidate is not bound to the current facts, whatever a later pre-audit candidate holds."""
    db, content, meta, _, calls, seed = empty_candidate
    seed(content, meta if bound_to_facts else dict(meta, claim_input_binding='synthetic-earlier-facts'))
    _redone_pre_audit(db, meta, content, 5, claim_input_binding='synthetic-earlier-facts')
    monkeypatch.setattr(summary.semantic_store, 'facts_rewritten_after', lambda *_: True)
    diag = {}
    result = summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                             reason_out=diag, fact_kind='synthetic-facts')
    if bound_to_facts:
        recovered, reserved = result
        assert reserved is True and recovered['content'] == content and diag == {}
    else:
        assert result == (None, False) and diag == {'code': 'empty_repair_over_earlier_facts'}


def test_empty_recovery_preserves_legacy_tuple_and_does_not_report_failure(empty_candidate):
    db, content, meta, _, calls, seed = empty_candidate
    seed()
    before = db.total_changes
    diag = {}
    recovered, reserved = summary._empty_repair_candidate(
        db, 1, 1, 'fp', 'policy', 'revision', 'assist', [], reason_out=diag)
    assert reserved is True and recovered['content'] == content and recovered['meta'] == meta
    assert diag == {} and db.total_changes == before
    assert calls == ['producer', 'binding', 'prior', 'proof']
    assert summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', []) == (recovered, True)


@pytest.mark.parametrize('tamper', [None, 'claims', 'before_candidate', 'pending', 'no_repair',
                                    'summary_hash', 'policy'])
def test_committed_empty_repair_result_reserves_nothing(empty_candidate, tamper):
    """A final result committed from the candidate releases it; anything less keeps it held."""
    db, content, meta, _, calls, seed = empty_candidate
    stale = copy.deepcopy(meta)
    stale['prior'] = ['earlier-result']          # the committed result changed the prior pair
    seed(content, stale)
    stored = dict(content, claims=[{'synthetic': 'other'}]) if tamper == 'claims' else content
    status = 'PENDING' if tamper == 'pending' else 'PASS'
    audit = {'status': status, 'findings': [], 'target_message_id': 1}
    audit_meta = {VERSION_KEY: CURRENT_VERSION, 'fingerprint': 'fp',
                  'policy_fingerprint': 'other' if tamper == 'policy' else 'policy',
                  'audit_status': status, 'repair_count': 0 if tamper == 'no_repair' else 1,
                  'summary_artifact_id': 0 if tamper == 'before_candidate' else 3,
                  'summary_hash': 'invalid' if tamper == 'summary_hash' else summary.mcs_util.payload_hash(stored)}
    db.execute('INSERT INTO artifacts VALUES (0,?,1,1,?,?)', (summary.KIND_SUMMARY, json.dumps(stored), '{}'))
    db.execute('INSERT INTO artifacts VALUES (3,?,1,1,?,?)', (summary.KIND_SUMMARY, json.dumps(stored), '{}'))
    db.execute('INSERT INTO artifacts VALUES (4,?,1,1,?,?)',
               (summary.KIND_AUDIT, json.dumps(audit), json.dumps(audit_meta)))
    db.commit()
    diag = {}
    result = summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                             reason_out=diag)
    if tamper is None:
        assert result == (None, False) and diag == {'code': 'empty_repair_consumed'}
    else:
        assert result == (None, True) and diag == {'code': 'empty_repair_prior_unverified'}


def test_consumed_empty_repair_is_judged_on_its_own_candidate(empty_candidate):
    """A redone pre-audit candidate written after the committed result does not hide it."""
    db, content, meta, _, calls, seed = empty_candidate
    seed(content, meta)
    audit = {'status': 'PASS', 'findings': [], 'target_message_id': 1}
    audit_meta = {VERSION_KEY: CURRENT_VERSION, 'fingerprint': 'fp', 'policy_fingerprint': 'policy',
                  'audit_status': 'PASS', 'repair_count': 1, 'summary_artifact_id': 3,
                  'summary_hash': summary.mcs_util.payload_hash(content)}
    redone = dict(meta, stage='pre_audit')
    redone.pop('repair_artifact_id')
    for artifact_id, kind, body, body_meta in (
            (3, summary.KIND_SUMMARY, content, {}), (4, summary.KIND_AUDIT, audit, audit_meta),
            (5, summary.KIND_CANDIDATE, content, redone)):
        db.execute('INSERT INTO artifacts VALUES (?,?,1,1,?,?)',
                   (artifact_id, kind, json.dumps(body), json.dumps(body_meta)))
    db.commit()
    diag = {}
    assert summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                         reason_out=diag) == (None, False)
    assert diag == {'code': 'empty_repair_consumed'}


def test_empty_repair_candidate_of_an_earlier_local_model_is_not_recovered(empty_candidate, monkeypatch):
    db, content, meta, _, calls, seed = empty_candidate
    seed(content, meta)
    seen = []
    monkeypatch.setattr(summary.semantic_store, 'producer_current',
                        lambda kind, model, row_meta: seen.append((kind, row_meta)) or False)
    diag = {}
    assert summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                         reason_out=diag) == (None, False)
    assert diag == {'code': 'empty_repair_candidate_producer'}
    assert seen == [(summary.KIND_CANDIDATE, meta)]
    assert calls == ['producer', 'binding', 'prior', 'proof']


@pytest.mark.parametrize('key,value', [('policy_fingerprint', 'earlier-policy'),
                                       ('publication_mode', 'shadow'), ('schema', 'earlier-schema')])
@pytest.mark.parametrize('state', ['ready', 'inflight'])
def test_empty_repair_candidate_of_an_earlier_policy_releases_the_target(empty_candidate, key, value, state):
    """A candidate bound to another policy, summary mode or schema can never be recovered:
    with nothing recorded it releases the target instead of holding it for good."""
    db, content, meta, _, calls, seed = empty_candidate
    seed(content, dict(meta, **{key: value, 'audit_state': state}))
    before = db.total_changes
    diag = {}
    assert summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                         reason_out=diag) == (None, False)
    assert diag == {'code': 'empty_repair_candidate_policy'}
    assert db.total_changes == before


@pytest.mark.parametrize('record', [
    {'audit_state': 'held', 'partial_answers': {
        'answers': {'c1': {'choice': 'not_supported', 'confidence': 0.95}},
        'findings': [{'code': 'claim_not_supported', 'claim': 'c1'}]}},
    {'audit_state': 'ready', 'partial_answers': {'synthetic': True}},
    {'audit_state': 'waiting', 'partial_answers': {}},
])
def test_earlier_policy_candidate_with_a_record_stays_held(empty_candidate, record):
    db, content, meta, _, calls, seed = empty_candidate
    seed(content, dict(meta, publication_mode='shadow', **record))
    diag = {}
    assert summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                         reason_out=diag) == (None, True)
    assert diag == {'code': 'empty_repair_candidate_binding'}


def test_earlier_model_repair_is_released_under_a_redone_pre_audit_candidate(empty_candidate, monkeypatch):
    """The producer is judged on the marker's own candidate, not on a later pre-audit one."""
    db, content, meta, _, calls, seed = empty_candidate
    seed(content, meta)
    redone = dict(meta, stage='pre_audit')
    redone.pop('repair_artifact_id')
    db.execute('INSERT INTO artifacts VALUES (5,?,1,1,?,?)',
               (summary.KIND_CANDIDATE, json.dumps(content), json.dumps(redone)))
    db.commit()
    monkeypatch.setattr(summary.semantic_store, 'producer_current',
                        lambda kind, model, row_meta: row_meta.get('stage') != 'empty_repair')
    diag = {}
    assert summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                         reason_out=diag) == (None, False)
    assert diag == {'code': 'empty_repair_candidate_producer'}


@pytest.mark.parametrize('record', [
    {'audit_state': 'held', 'partial_answers': {'answers': {}, 'findings': []}},
    {'audit_state': 'inflight', 'partial_answers': {'answers': {}, 'findings': []}},
    {'audit_state': 'held', 'partial_answers': {
        'answers': {'c1': {'choice': 'not_supported', 'confidence': 0.95}},
        'findings': [{'code': 'claim_not_supported', 'claim': 'c1'}],
    }},
])
def test_recorded_negative_of_an_earlier_model_is_not_released(empty_candidate, monkeypatch, record):
    db, content, meta, _, calls, seed = empty_candidate
    claim_content = {'target_message_id': 1, 'claims': [{'claim_id': 'c1'}, {'claim_id': 'c2'}]}
    seed(claim_content, dict(meta, **record))
    monkeypatch.setattr(summary.semantic_store, 'producer_current', lambda *_: False)
    diag = {}
    assert summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                         reason_out=diag) == (None, True)
    assert diag == {'code': 'empty_repair_audit_not_ready'}


@pytest.mark.parametrize('where,key,value,reason', [
    ('candidate', 'audit_state', 'waiting', 'audit_not_ready'),
    ('candidate', 'audit_state', None, 'audit_not_ready'),
    ('candidate', 'audit_state', 'done', 'audit_not_ready'),
    ('candidate', 'partial_answers', None, 'audit_not_ready'),
    ('candidate', 'partial_answers', [], 'audit_not_ready'),
    ('candidate', 'partial_answers', '', 'audit_not_ready'),
    ('candidate', 'partial_answers', False, 'audit_not_ready'),
    ('candidate', 'invalidated', True, 'candidate_currentness'),
    ('candidate', 'stale', True, 'candidate_currentness'),
    ('candidate', VERSION_KEY, '0', 'candidate_currentness'),
    # another schema, policy or summary mode with nothing recorded releases
    # the target (test_empty_repair_candidate_of_an_earlier_policy_releases_the_target)
    ('candidate', 'target_revision', 'other', 'candidate_binding'),
    ('marker_content', 'target_message_id', 2, 'marker_link'),
    ('marker', 'policy_fingerprint', 'other', 'marker_link'),
    ('marker', 'repair_count', 2, 'marker_link'),
    ('content', 'target_message_id', 2, 'claims_invalid'),
    ('content', 'claims', [], 'claims_invalid'),
    ('candidate', 'claim_input_binding', 'other', 'claim_binding'),
    ('candidate', 'prior', ['unverified'], 'prior_unverified'),
    ('candidate', 'provider_provenance', {'tampered': True}, 'provenance_unverified'),
])
@pytest.mark.parametrize('followed_by_pre_audit', [False, True])
def test_unrecoverable_earlier_model_candidate_never_releases_reservation(
        empty_candidate, where, key, value, reason, followed_by_pre_audit):
    from semantic_transport import local_model_scope
    db, content, meta, marker, _, seed = empty_candidate
    content = copy.deepcopy(content)
    meta = copy.deepcopy(meta)
    marker = copy.deepcopy(marker)
    marker_content = {'target_message_id': 1}
    {'content': content, 'candidate': meta, 'marker': marker,
     'marker_content': marker_content}[where][key] = value
    seed(content, meta, marker_content=marker_content, marker_meta=marker)
    db.execute('ALTER TABLE artifacts ADD COLUMN model')
    db.execute("UPDATE artifacts SET model='synthetic-old-model' WHERE kind=?", (summary.KIND_CANDIDATE,))
    if followed_by_pre_audit:
        redone = {VERSION_KEY: CURRENT_VERSION, 'schema': summary.SCHEMA_VERSION, 'stage': 'pre_audit',
                  'fingerprint': 'fp', 'policy_fingerprint': 'policy', 'publication_mode': 'assist',
                  'target_revision': 'revision'}
        db.execute('INSERT INTO artifacts(artifact_id,kind,project_id,message_id,content,meta,model) '
                   'VALUES (5,?,1,1,?,?,?)',
                   (summary.KIND_CANDIDATE, json.dumps({'target_message_id': 1, 'claims': [{'synthetic': True}]}),
                    json.dumps(redone), 'synthetic-new-model'))
    db.commit()
    with local_model_scope('synthetic-new-model'):
        diag = {}
        result = summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                                 reason_out=diag)
    # A later pre-audit candidate does not hide the marker's own candidate:
    # that one is judged, and its own first failed gate keeps the hold.
    assert result == (None, True)
    assert diag == {'code': 'empty_repair_' + reason}


def test_non_dict_earlier_model_candidate_content_stays_held(empty_candidate):
    from semantic_transport import local_model_scope
    db, _, meta, _, _, seed = empty_candidate
    seed(['not-a-dict'], meta)
    db.execute('ALTER TABLE artifacts ADD COLUMN model')
    db.execute("UPDATE artifacts SET model='synthetic-old-model' WHERE kind=?", (summary.KIND_CANDIDATE,))
    db.commit()
    with local_model_scope('synthetic-new-model'):
        diag = {}
        result = summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                                 reason_out=diag)
    assert result == (None, True) and diag == {'code': 'empty_repair_candidate_invalid'}


def test_empty_repair_candidate_follows_the_local_model_actually_in_use(empty_candidate):
    """Changing the scoped local model, not a stub, decides whether the candidate is recovered."""
    from semantic_transport import local_model_scope
    db, content, meta, _, calls, seed = empty_candidate
    seed(content, meta)
    db.execute('ALTER TABLE artifacts ADD COLUMN model')
    db.execute("UPDATE artifacts SET model='synthetic-old-model' WHERE kind=?", (summary.KIND_CANDIDATE,))
    db.commit()

    def run():
        diag = {}
        result = summary._empty_repair_candidate(db, 1, 1, 'fp', 'policy', 'revision', 'assist', [],
                                                 reason_out=diag)
        return result, diag

    with local_model_scope('synthetic-old-model'):
        (recovered, reserved), diag = run()
    assert reserved is True and recovered['content'] == content and diag == {}
    calls.clear()
    with local_model_scope('synthetic-new-model'):
        result, diag = run()
    assert result == (None, False) and diag == {'code': 'empty_repair_candidate_producer'}
    assert calls == ['producer', 'binding', 'prior', 'proof']


def test_empty_validation_exception_hides_error_text():
    class Unavailable:
        def execute(self, *_):
            raise sqlite3.OperationalError('synthetic-private-detail')
    diag = {}
    assert summary._empty_repair_candidate(Unavailable(), 1, 1, 'fp', 'policy', 'rev', 'assist', [],
                                         reason_out=diag) == (None, True)
    assert diag == {'code': 'empty_repair_validation_unavailable'}


@pytest.mark.parametrize('proof,reason', [
    (None, 'fact_repaired_producer_unverified'),
    ({'base': [{'contract': 'previous'}]}, 'fact_repaired_contract_changed'),
])
def test_fact_repaired_cache_hold_does_not_dispatch(monkeypatch, proof, reason):
    previous = {'content': {'synthetic': True}, 'meta': {'repaired': True}}
    monkeypatch.setattr(facts, 'current_artifact', lambda *_: previous)
    monkeypatch.setattr(facts.semantic_facts, 'cached_facts_plan', lambda *_: (previous, True, False))
    monkeypatch.setattr(facts.semantic_transport, 'inference_contract', lambda: 'current')
    monkeypatch.setattr(facts.v4, '_repaired_projection_producer', lambda *_: proof)
    def forbidden(*_, **__):
        pytest.fail('a held repaired cache must not dispatch or write')
    early, found, build = facts._fact_v2_document(
        SimpleNamespace(db=object(), artifact_add=forbidden), {}, 1, 1, 'fp', 'policy',
        'canonical', forbidden, forbidden, 100)
    assert early == {'outcome': 'incomplete', 'v2_doc': None, 'diagnostic_reason': reason}
    assert found is build is None
    assert semantic_job_assessment._fact_stop_reason(early) == reason


@pytest.mark.parametrize('failure,outcome,reason', [
    ('deadline', 'incomplete', 'fact_extract_deadline'),
    ('model', 'retryable', 'fact_extract_model'),
    ('synthetic-private-detail', 'incomplete', 'fact_extract_incomplete'),
])
def test_fact_extraction_failure_keeps_outcome_and_one_attempt(monkeypatch, failure, outcome, reason):
    monkeypatch.setattr(facts, 'current_artifact', lambda *_: None)
    monkeypatch.setattr(facts.time, 'monotonic', lambda: 1)
    monkeypatch.setattr(facts.semantic_facts, 'cached_facts_plan', lambda *_: (None, False, False))
    monkeypatch.setattr(facts.semantic_transport, 'inference_contract', lambda: None)
    records, attempts = [], []
    monkeypatch.setattr(facts.v4, 'record_stage', lambda *args: records.append(args[-2:]))
    def extract(*args, **kwargs):
        attempts.append(True)
        return {'extraction_complete': False, 'failure_reason': failure}
    monkeypatch.setattr(facts.semantic_extraction, 'extract_facts_v2', extract)
    early, found, build = facts._fact_v2_document(
        SimpleNamespace(db=object()), {}, 1, 1, 'fp', 'policy', 'canonical', None, None, 100)
    assert early == {'outcome': outcome, 'v2_doc': None, 'diagnostic_reason': reason}
    assert found is build is None
    assert attempts == [True] and records == [('s0_prep', 'done'), ('s1_extract', 'start')]


@pytest.mark.parametrize('untrusted', ['synthetic-private-detail', None, [], {'private': True}])
def test_fact_reason_whitelist_rejects_arbitrary_details(untrusted):
    assert semantic_job_assessment._fact_stop_reason({'outcome': 'incomplete', 'diagnostic_reason': untrusted}) == 'fact_stage_incomplete'


@pytest.mark.parametrize('failure', ['private-exception-text', None, [], {'private': True}])
def test_empty_reason_whitelist_precedes_job_diagnostic(failure):
    diagnostics = summary._job_diagnostics()
    summary._why(diagnostics, semantic_job_run._fixed_stop_reason(failure, 'empty_repair_unverified'))
    assert diagnostics['code'] == 'empty_repair_unverified'


@pytest.mark.parametrize('reason,rebuilt,complete', [
    ('synthetic-private-detail', {'synthetic': True}, True),
    (None, None, True),
    (None, {'synthetic': True}, False),
    (None, {'synthetic': False}, True),
])
def test_fact_cached_rebuild_gate_retains_hold_without_dispatch(monkeypatch, reason, rebuilt, complete):
    previous = {'content': {'synthetic': True}, 'meta': {}}
    monkeypatch.setattr(facts, 'current_artifact', lambda *_: previous)
    monkeypatch.setattr(facts.semantic_facts, 'cached_facts_plan', lambda *_: (previous, False, False))
    monkeypatch.setattr(facts.semantic_transport, 'inference_contract', lambda: 'current')
    rebuilds = []
    def rebuild(*args, producer_out, contracts_out):
        rebuilds.append(True)
        producer_out['complete'] = complete
        return rebuilt, reason
    monkeypatch.setattr(facts.semantic_extraction, 'rebuild_facts_v2_cached', rebuild)
    early, found, build = facts._fact_v2_document(
        SimpleNamespace(db=object()), {}, 1, 1, 'fp', 'policy', 'canonical', None, None, 100)
    assert early == {'outcome': 'incomplete', 'v2_doc': None,
                     'diagnostic_reason': 'fact_cached_rebuild_unverified'}
    assert found is build is None and rebuilds == [True]


@pytest.mark.parametrize('available,expected_outcome,expected_reason', [
    (False, 'incomplete', 'fact_audit_deadline'),
    (True, 'retryable', 'fact_audit_wait'),
])
def test_fact_audit_wait_preserves_outcome_and_no_additional_requests(
        monkeypatch, available, expected_outcome, expected_reason):
    doc = {'synthetic': True}
    audit = {'status': 'PENDING', 'evaluated': False, 'findings': []}
    monkeypatch.setattr(facts.semantic_facts, 'doc_hash', lambda *_: 'synthetic-hash')
    monkeypatch.setattr(facts, 'current_artifact', lambda *_: None)
    monkeypatch.setattr(facts.semantic_audit, 'cached_fact_audit', lambda *_: audit if available else None)
    monkeypatch.setattr(facts.semantic_audit, 'canonical_audit_disposition', lambda *_: 'wait')
    monkeypatch.setattr(facts.time, 'monotonic', lambda: 100)
    records = []
    monkeypatch.setattr(facts.v4, 'record_stage', lambda *args, **kwargs: records.append(args[-2:]))
    early, found, build = facts._fact_canonical_audit(
        SimpleNamespace(db=object()), {}, {}, 1, 1, 'fp', 'policy', 'canonical', doc, None,
        SimpleNamespace(last_error=None), None, 100)
    assert early == {'outcome': expected_outcome, 'v2_doc': doc, 'diagnostic_reason': expected_reason}
    assert found is build is None
    assert records == ([('s2_fact_audit', 'unevaluated')] if available else [])

"""Synthetic ownership and shared-budget tests for patient summary quality."""
import extract_llm_carry
import extract_llm_context
import extract_llm_engine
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
import patient_context_quota
from inference_version import VERSION_KEY
import patient_context_quality_receipts
import patient_context_refresh_readiness
import patient_context_refresh_sources
import patient_context_refresh_state
import time
import os
import writer_lock
import json

import pytest

import patient_context_refresh as refresh
import patient_context_refresh_save
import patient_context_refresh_selection
import patient_context_refresh_unit
import patient_context_refresh_work
import extract_llm as worker
import cloud_inference
import semantic_jev
import semantic_runtime as semantic_runtime
from test_patient_context_refresh import runtime as runtime, seed, finish, step, document, CFG
from semantic_jev import JevError
from extract_testkit import _ledger, _message
from common_testkit import follow_cloud_mode

_REAL_CLOUD_PROVIDER = cloud_inference.CloudInferenceUnit


REQUEST_IDENTITY = {'input_key': '1' * 64, 'candidate_key': '2' * 64,
                    'failure_key': '3' * 64, 'audit_key': '4' * 64}
REQUEST_BODY = {'state': {'target': {'facts': [{'id': 'q0', 'fact': {'id': 'a' * 64}}]}},
                'questions': {'q0': {}}}


def test_expired_quality_claim_is_reclaimed_and_removed(tmp_path, monkeypatch):
    led = _ledger(tmp_path)
    lock = tmp_path / 'quality-lock'
    lock.write_text('x')
    fd = os.open(lock, os.O_RDONLY)
    monkeypatch.setattr(patient_context_refresh_state, 'acquire_run_lock', lambda: os.dup(fd))
    try:
        now = time.time()
        stale = json.dumps({'token': 'stale', 'input_key': '0' * 64})
        with led.db:
            led.db.execute("INSERT INTO fetch_jobs(kind,project_id,message_id,payload,state,next_try,created_at,updated_at) "
                           "VALUES(?,?,0,?,'pending',?,?,?)",
                           (patient_context_refresh_state.QUALITY_CLAIM, 1, stale, now - 1, now - 100, now - 100))
        current_calls = []
        def current(*args):
            current_calls.append(args)
            return True
        claim = patient_context_quality_receipts._quality_claim(
            led, 2, '1' * 64, time.monotonic() + 60, current)
        assert claim is not None and (2,) in current_calls
        rows = led.db.execute("SELECT project_id FROM fetch_jobs WHERE kind=? ORDER BY project_id",
                              (patient_context_refresh_state.QUALITY_CLAIM,)).fetchall()
        assert [row[0] for row in rows] == [2]
    finally:
        os.close(fd)
        led.close()


def test_context_refuses_borrowed_transaction_without_touching_it(tmp_path):
    led = _ledger(tmp_path)
    try:
        led.db.execute('CREATE TABLE synthetic_tx_marker(value TEXT)')
        led.db.commit()
        led.db.execute("INSERT INTO synthetic_tx_marker VALUES('pending')")
        result = refresh.run_due(led, {}, deadline=time.monotonic() + 300, admit=lambda: True)
        assert result == {'status': 'deferred', 'done': 0, 'reason': 'transaction_active'}
        assert led.db.in_transaction
        assert led.db.execute('SELECT count(*) FROM synthetic_tx_marker').fetchone()[0] == 1
        led.db.rollback()
        assert led.db.execute('SELECT count(*) FROM synthetic_tx_marker').fetchone()[0] == 0
    finally:
        led.close()


def test_patient_summary_usage_is_shared_bounded_and_owned(tmp_path):
    led = _ledger(tmp_path)
    try:
        guards = []
        reserve = semantic_runtime.patient_summary_usage_reserver(led, project_id=1,
            guard=lambda stage: guards.append((stage, led.db.in_transaction)), daily_request_budget=2, identity=REQUEST_IDENTITY)
        reservation = reserve(REQUEST_BODY, 2.0)
        assert reservation is not None
        assert guards == [('jev_reserve', True), ('jev_reserved', True)]
        [row] = led.artifacts('semantic_usage')
        assert row['project_id'] == 1
        # An overview's check may use the whole daily budget, the backlog reserve included.
        second = semantic_runtime.patient_summary_usage_reserver(led, project_id=2, guard=lambda _: None,
            daily_request_budget=2, identity=REQUEST_IDENTITY)
        assert second(REQUEST_BODY, 2.0) is not None
        other = semantic_runtime.patient_summary_usage_reserver(led, project_id=3, guard=lambda _: None,
            daily_request_budget=2, identity=REQUEST_IDENTITY)
        with pytest.raises(JevError) as caught:
            other(REQUEST_BODY, 2.0)
        assert caught.value.kind == 'budget_exceeded' and caught.value.detail == 'daily_cap'
        assert len(led.artifacts('semantic_usage')) == 2
        assert not led.db.in_transaction
    finally:
        led.close()


def test_patient_summary_usage_keeps_borrowed_transaction_and_rejects_changed_scope(tmp_path):
    led = _ledger(tmp_path)
    try:
        led.db.execute('CREATE TABLE synthetic_tx_marker(value TEXT)')
        led.db.commit()
        led.db.execute("INSERT INTO synthetic_tx_marker VALUES('pending')")
        reserve = semantic_runtime.patient_summary_usage_reserver(led, project_id=1, guard=lambda _: None,
                                                         daily_request_budget=3000, identity=REQUEST_IDENTITY)
        with pytest.raises(RuntimeError, match='patient_summary_transaction_active'):
            reserve(REQUEST_BODY, 2.0)
        assert led.db.in_transaction and led.db.execute('SELECT count(*) FROM synthetic_tx_marker').fetchone()[0] == 1
        led.db.rollback()
        def revoked(stage):
            if stage == 'jev_reserved':
                raise ValueError('synthetic_scope_changed')
        reserve = semantic_runtime.patient_summary_usage_reserver(led, project_id=1, guard=revoked,
                                                         daily_request_budget=3000, identity=REQUEST_IDENTITY)
        with pytest.raises(ValueError, match='synthetic_scope_changed'):
            reserve(REQUEST_BODY, 2.0)
        assert not led.artifacts('semantic_usage') and not led.db.in_transaction
    finally:
        led.close()


def test_overview_quality_goes_before_the_backlog_reserve_and_source_checks(tmp_path):
    from semantic_policy import BACKLOG_BUDGET_RESERVE, patient_context_jev_cap
    import math
    # Source checks stop where the semantic backlog stops; an overview's check may use the reserve.
    assert patient_context_jev_cap(3000, 'source') == 3000 - math.ceil(3000 * BACKLOG_BUDGET_RESERVE) == 2700
    assert patient_context_jev_cap(3000, 'summary') == 3000
    import semantic_jev
    assert patient_context_jev_cap(10 ** 9, 'summary') == semantic_jev.DAILY_REQUEST_LIMIT
    led = _ledger(tmp_path)
    try:
        with led.db:
            led.artifact_add_tx('semantic_usage', '{}', meta={'jev_requests': 2700})
        overview = semantic_runtime.patient_summary_usage_reserver(led, project_id=1, guard=lambda _: None,
                                                         daily_request_budget=3000, identity=REQUEST_IDENTITY)
        assert overview(REQUEST_BODY, 2.0) is not None
        realtime = semantic_runtime.manual_usage_reserver(led, operation='jev_value', daily_request_budget=3000)
        assert realtime({'synthetic': True}, 2.0) is not None
        with led.db:
            led.artifact_add_tx('semantic_usage', '{}', meta={'jev_requests': 298})
        other = semantic_runtime.patient_summary_usage_reserver(led, project_id=2, guard=lambda _: None,
            daily_request_budget=3000, identity=REQUEST_IDENTITY)
        with pytest.raises(JevError) as refused:
            other(REQUEST_BODY, 2.0)
        assert refused.value.detail == 'daily_cap'
    finally:
        led.close()


def test_quality_identity_binds_actual_body_and_revision_not_just_stored_hash(tmp_path):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        led.save_messages([_message(1, '生活環境: 合成の居住記録。', project_id=1)])
        led.db.execute('BEGIN')
        snapshot = patient_context_refresh_sources._snapshot(led.db, 1, {}, hydrate=True)
        source = next(s for s in snapshot['sources'] if s['source'] == 'chat')
        selected, _, state, facts, quality_state = patient_context_refresh_sources._all_facts(
            led.db, 1, snapshot, '2026-10-27', include_all=True)
        assert facts
        summary = [{'text': refresh.context_selection.summary_text(selected[0]), 'fact_ids': [selected[0]['id']]}]
        original = patient_context_refresh_sources._quality_input(led.db, 1, snapshot, facts, quality_state, summary, {'model': 'synthetic'}, state)
        changed = {**source, 'body_text': source['body_text'] + '\n\n別の合成追記。'}
        changed_snapshot = {**snapshot, 'sources': [changed]}
        with pytest.raises(ValueError, match='patient_summary_quality_source'):
            patient_context_refresh_sources._quality_input(led.db, 1, changed_snapshot, facts, quality_state, summary,
                                   {'model': 'synthetic'}, state)
        led.db.rollback()
        max_seq = led.db.execute('SELECT COALESCE(MAX(seq),0) FROM message_revisions WHERE message_id=1').fetchone()[0]
        led.db.execute('INSERT INTO message_revisions(message_id,seq,content_hash,body_state,observed_at) '
                       'VALUES(1,?,?,?,?)', (max_seq + 1, source['content_hash'], 'full', time.time()))
        led.db.commit()
        led.db.execute('BEGIN')
        snapshot = patient_context_refresh_sources._snapshot(led.db, 1, {}, hydrate=True)
        revision_changed = patient_context_refresh_sources._quality_input(led.db, 1, snapshot, facts, quality_state, summary,
                                                  {'model': 'synthetic'}, state)
        assert revision_changed['input_key'] != original['input_key']
        changed_assessment = patient_context_refresh_sources._quality_input(led.db, 1, snapshot, facts, quality_state, summary,
                                                   {'model': 'synthetic-new'}, state)
        assert changed_assessment['input_key'] == revision_changed['input_key']
        assert changed_assessment['audit_key'] != revision_changed['audit_key']
        assert changed_assessment['failure_key'] != revision_changed['failure_key']
        led.db.rollback()
    finally:
        led.close()


def test_quality_identity_includes_fact_outside_selection_cap(tmp_path):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        led.save_messages([_message(mid, f'生活環境: 合成の居住記録{mid}。', project_id=1)
                           for mid in range(1, 258)])
        led.db.execute('BEGIN')
        snapshot = patient_context_refresh_sources._snapshot(led.db, 1, {}, hydrate=True)
        selected, total, state, all_facts, quality_state = patient_context_refresh_sources._all_facts(
            led.db, 1, snapshot, '2026-10-27', include_all=True)
        assert total == len(all_facts) == 257 and len(selected) == 256
        summary = [{'text': refresh.context_selection.summary_text(selected[0]), 'fact_ids': [selected[0]['id']]}]
        queries = []
        led.db.set_trace_callback(queries.append)
        try:
            identity = patient_context_refresh_sources._quality_input(led.db, 1, snapshot, all_facts, quality_state, summary,
                                              {'model': 'synthetic'}, state)
        finally:
            led.db.set_trace_callback(None)
        assert len([sql for sql in queries if 'message_revisions' in sql]) == 1
        omitted = {fact['id'] for fact in all_facts} - {fact['id'] for fact in selected}
        assert len(omitted) == 1 and omitted <= set(identity['fact_ids'])
        led.db.rollback()
    finally:
        led.close()


def test_quality_audit_binds_display_order_but_failure_identity_does_not(tmp_path):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        led.save_messages([_message(mid, f'生活環境: 合成の記録{mid}。', project_id=1) for mid in (1, 2)])
        led.db.execute('BEGIN')
        snapshot = patient_context_refresh_sources._snapshot(led.db, 1, {}, hydrate=True)
        selected, _, state, all_facts, quality_state = patient_context_refresh_sources._all_facts(
            led.db, 1, snapshot, '2026-10-27', include_all=True)
        assert len(selected) == len(all_facts) == 2
        summary = [{'text': refresh.context_selection.summary_text(fact), 'fact_ids': [fact['id']]}
                   for fact in selected]
        first = patient_context_refresh_sources._quality_input(led.db, 1, snapshot, all_facts, quality_state, summary,
                                       {'model': 'synthetic'}, state)
        reversed_order = patient_context_refresh_sources._quality_input(led.db, 1, snapshot, all_facts, quality_state,
                                                list(reversed(summary)), {'model': 'synthetic'}, state)
        assert first['candidate_key'] == reversed_order['candidate_key']
        assert first['failure_key'] == reversed_order['failure_key']
        assert first['audit_key'] != reversed_order['audit_key']
        led.db.rollback()
    finally:
        led.close()


def test_quality_denominator_keeps_historical_karte(tmp_path):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        led.db.execute('UPDATE patients SET karte_id=123 WHERE project_id=1')
        led.db.commit()
        for number in (1, 2):
            led.artifact_add('karte_summary', json.dumps({'comment': f'生活環境: 合成記録{number}。',
                'updated_at': f'2026-10-{number:02}T00:00:00+09:00'}, ensure_ascii=False),
                project_id=1, meta={'karte_id': 123})
        led.db.execute('BEGIN')
        snapshot = patient_context_refresh_sources._snapshot(led.db, 1, {}, hydrate=True)
        selected, total, state, all_facts, quality_state = patient_context_refresh_sources._all_facts(
            led.db, 1, snapshot, '2026-10-27', include_all=True)
        assert total == len(selected) == 1 and len(all_facts) == 2
        assert sum(bool(fact.get('historical')) for fact in all_facts) == 1
        summary = [{'text': refresh.context_selection.summary_text(selected[0]), 'fact_ids': [selected[0]['id']]}]
        identity = patient_context_refresh_sources._quality_input(led.db, 1, snapshot, all_facts, quality_state, summary,
                                          {'model': 'synthetic'}, state)
        assert len(identity['fact_ids']) == 2
        led.db.rollback()
    finally:
        led.close()


def test_quality_read_rejects_expired_proof_and_foreign_database(runtime, tmp_path, monkeypatch):
    import patient_context_refresh_sources

    led, clock, _ = runtime
    led.ensure_patient(1)
    def read(reader):
        return reader.db.execute('SELECT project_id FROM patients ORDER BY project_id').fetchall()
    _, matches = patient_context_quality_receipts._quality_read(led, clock.mono + 60, read)
    assert matches()
    clock.mono += 60
    assert not matches()

    foreign_path = tmp_path / 'foreign'
    foreign_path.mkdir()
    foreign = _ledger(foreign_path)
    try:
        foreign.ensure_patient(2)
        candidate = patient_context_refresh_sources._candidate_reader
        monkeypatch.setattr(patient_context_refresh_sources, '_candidate_reader',
                            lambda _owner, deadline: candidate(foreign, deadline))
        with pytest.raises(ValueError, match='patient_summary_quality_source_changed'):
            patient_context_quality_receipts._quality_read(led, clock.mono + 60, read)
    finally:
        foreign.close()


def test_quality_answer_checkpoint_is_claimed_idempotent_and_source_fenced(tmp_path, monkeypatch):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        monkeypatch.setattr(patient_context_refresh_state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
        identity = {'input_key': 'a' * 64, 'candidate_key': 'd' * 64, 'failure_key': 'f' * 64,
                    'audit_key': 'b' * 64, 'fact_ids': ['c' * 64]}
        claim = patient_context_quality_receipts._quality_claim(led, 1, identity['input_key'], time.monotonic() + 60, lambda *_: True)
        assert claim is not None
        assert patient_context_quality_receipts._quality_claim(led, 1, identity['input_key'], time.monotonic() + 60, lambda *_: True) is None
        answers = {'c' * 64: {'choice': 'important_missing', 'confidence': 0.95}}
        state = patient_context_refresh_state
        with led.db:
            published = state._replace(led, state.KIND, 1, {}, {'published': True})
            newest = state._replace(led, state.KIND, 1, {}, {'published': False}, keep=published)
        with pytest.raises(ValueError, match='patient_summary_quality_source_changed'):
            patient_context_quality_receipts._quality_store_answers(
                led, 1, identity, claim, answers, lambda writes=0: writes == 0, 0.8, set())
        assert not patient_context_quality_receipts._quality_failed(led.db, 1, identity)
        assert patient_context_quality_receipts._quality_store_answers(led, 1, identity, claim, answers, lambda *_: True, 0.8, set())
        assert patient_context_quality_receipts._quality_store_answers(led, 1, identity, claim, answers, lambda *_: True, 0.8, set())
        # The failure record alone leaves the published overview kept beside the newer one: the repair
        # that needs this record may still pass. The unit drops it when it saves `held` or `failed`.
        assert [row[0] for row in state._overview_rows(led.db, 1)] == [newest, published]
        assert state._shown_row(led.db, 1)[0] == published
        assert patient_context_quality_receipts._quality_failed(led.db, 1, identity)
        assert patient_context_quality_receipts._quality_failure_allows_remainder(led.db, 1, identity)
        assert not patient_context_quality_receipts._quality_failure_allows_remainder(led.db, 1, {**identity, 'audit_key': '9' * 64})
        assert len(led.artifacts(patient_context_refresh_state.QUALITY)) == 1
        with pytest.raises(ValueError, match='patient_summary_quality_answers_conflict'):
            patient_context_quality_receipts._quality_store_answers(led, 1, identity, claim,
                                           {'c' * 64: {'choice': 'omission_ok', 'confidence': 0.95}},
                                           lambda *_: True, 0.8, set())
        with pytest.raises(ValueError, match='patient_summary_quality_source_changed'):
            patient_context_quality_receipts._quality_store_answers(led, 1, identity, claim, answers, lambda *_: False, 0.8, set())
        assert patient_context_quality_receipts._quality_answers(led.db, 1, identity['audit_key'], ['c' * 64]) == answers
        patient_context_quality_receipts._quality_release(led, 1, identity['input_key'], claim)
        assert not led.db.execute('SELECT 1 FROM fetch_jobs WHERE kind=?', (patient_context_refresh_state.QUALITY_CLAIM,)).fetchone()
    finally:
        led.close()


def test_quality_acquire_retries_briefly_then_gives_up(monkeypatch):
    tries, sleeps = [], []
    def contended():
        tries.append(1)
        return None if len(tries) < 3 else os.open(os.devnull, os.O_RDONLY)
    monkeypatch.setattr(patient_context_refresh_state, 'acquire_run_lock', contended)
    monkeypatch.setattr(patient_context_refresh_state.time, 'sleep', lambda s: sleeps.append(s), raising=False)
    fd = patient_context_quality_receipts._acquire(current=lambda: True)
    assert fd is not None and len(tries) == 3 and sleeps == [writer_lock.RUN_LOCK_POLL_S] * 2
    os.close(fd)

    monkeypatch.setattr(patient_context_refresh_state, 'acquire_run_lock', lambda: None)
    sleeps.clear()
    assert patient_context_quality_receipts._acquire(current=lambda: True) is None
    assert sum(sleeps) == pytest.approx(patient_context_quality_receipts._QUALITY_LOCK_WAIT_S)

    checks = []
    def lost_while_waiting():
        checks.append(1)
        return len(checks) < 2
    sleeps.clear()
    assert patient_context_quality_receipts._acquire(current=lost_while_waiting) is None
    # The ownership check is asked at the start and keeps its ten-second cadence while the lock
    # is tried at the shared interval.
    assert checks == [1, 1] and sum(sleeps) == pytest.approx(patient_context_quality_receipts._QUALITY_FENCE_EVERY_S)
    sleeps.clear()
    assert patient_context_quality_receipts._acquire(current=lambda: False) is None and not sleeps


def test_quality_pass_requires_every_source_bound_question(tmp_path, monkeypatch):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        monkeypatch.setattr(patient_context_refresh_state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
        identity = {'input_key': 'a' * 64, 'candidate_key': 'd' * 64, 'failure_key': 'f' * 64,
                    'audit_key': 'b' * 64, 'fact_ids': ['c' * 64, 'e' * 64]}
        claim = patient_context_quality_receipts._quality_claim(led, 1, identity['input_key'], time.monotonic() + 60, lambda *_: True)
        patient_context_quality_receipts._quality_store_answers(led, 1, identity, claim,
            {'c' * 64: {'choice': 'supports', 'confidence': 0.99}}, lambda *_: True, 0.9, {'c' * 64})
        with pytest.raises(ValueError, match='patient_summary_quality_incomplete'):
            patient_context_quality_receipts._quality_mark_pass(led, 1, identity, claim, {'c' * 64}, lambda *_: True, 0.9)
        assert not patient_context_quality_receipts._quality_passed(led.db, 1, identity)
        patient_context_quality_receipts._quality_store_answers(led, 1, identity, claim,
            {'e' * 64: {'choice': 'omission_ok', 'confidence': 0.99}}, lambda *_: True, 0.9, {'c' * 64})
        assert patient_context_quality_receipts._quality_mark_pass(led, 1, identity, claim, {'c' * 64}, lambda *_: True, 0.9)
        assert patient_context_quality_receipts._quality_passed(led.db, 1, identity)
        # A PASS marker alone must not survive a partial restore of its answers.
        led.db.execute("DELETE FROM artifacts WHERE kind=? AND json_extract(meta,'$.fact_id')=?",
                       (patient_context_refresh_state.QUALITY, 'e' * 64))
        led.db.commit()
        with pytest.raises(ValueError, match='patient_summary_quality_incomplete'):
            patient_context_quality_receipts._quality_mark_pass(led, 1, identity, claim, {'c' * 64}, lambda *_: True, 0.9)
        patient_context_quality_receipts._quality_release(led, 1, identity['input_key'], claim)
    finally:
        led.close()


def test_quality_gate_uses_choice_not_confidence(tmp_path, monkeypatch):
    """Expected choices pass below the confidence threshold; wrong choices still fail."""
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        monkeypatch.setattr(patient_context_refresh_state, 'acquire_run_lock',
                            lambda: os.open(os.devnull, os.O_RDONLY))
        base = {'candidate_key': 'd' * 64, 'failure_key': 'f' * 64,
                'fact_ids': ['c' * 64, 'e' * 64]}
        identity = {**base, 'input_key': '1' * 64, 'audit_key': '2' * 64}
        claim = patient_context_quality_receipts._quality_claim(
            led, 1, identity['input_key'], time.monotonic() + 60, lambda *_: True)
        patient_context_quality_receipts._quality_store_answers(led, 1, identity, claim,
            {'c' * 64: {'choice': 'supports', 'confidence': 0.4},
             'e' * 64: {'choice': 'omission_ok', 'confidence': 0.5}},
            lambda *_: True, 0.9, {'c' * 64})
        assert not patient_context_quality_receipts._quality_failed(led.db, 1, identity)
        assert patient_context_quality_receipts._quality_mark_pass(
            led, 1, identity, claim, {'c' * 64}, lambda *_: True, 0.9)
        assert patient_context_quality_receipts._quality_passed(led.db, 1, identity)
        patient_context_quality_receipts._quality_release(led, 1, identity['input_key'], claim)
        identity = {**base, 'input_key': '3' * 64, 'audit_key': '4' * 64}
        claim = patient_context_quality_receipts._quality_claim(
            led, 1, identity['input_key'], time.monotonic() + 60, lambda *_: True)
        patient_context_quality_receipts._quality_store_answers(led, 1, identity, claim,
            {'c' * 64: {'choice': 'supports', 'confidence': 0.99},
             'e' * 64: {'choice': 'supports', 'confidence': 0.99}},
            lambda *_: True, 0.9, {'c' * 64})
        assert patient_context_quality_receipts._quality_failed(led.db, 1, identity)
        patient_context_quality_receipts._quality_release(led, 1, identity['input_key'], claim)
    finally:
        led.close()


def test_quality_retry_and_hard_failure_stay_distinct_from_budget_defer(tmp_path, monkeypatch):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        monkeypatch.setattr(patient_context_refresh_state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
        identity = {'input_key': 'a' * 64, 'candidate_key': 'd' * 64, 'failure_key': 'f' * 64,
                    'audit_key': 'b' * 64, 'fact_ids': ['c' * 64]}
        claim = patient_context_quality_receipts._quality_claim(led, 1, identity['input_key'], time.monotonic() + 60, lambda *_: True)
        page = 'e' * 64
        before = patient_context_quality_receipts._quality_retry(led.db, 1, identity['audit_key'], page)
        assert before == {'attempts': 0, 'next_try': 0, 'held': False}
        # Resource/budget deferrals do not write a failure record.
        with pytest.raises(ValueError):
            patient_context_quality_receipts._quality_record_failure(led, 1, identity, claim, page, 'resource', lambda *_: True)
        assert patient_context_quality_receipts._quality_retry(led.db, 1, identity['audit_key'], page) == before
        patient_context_quality_receipts._quality_record_failure(led, 1, identity, claim, page, 'retry', lambda *_: True)
        state = patient_context_quality_receipts._quality_retry(led.db, 1, identity['audit_key'], page)
        assert state['attempts'] == 1 and state['next_try'] > time.time() and not state['held']
        patient_context_quality_receipts._quality_record_failure(led, 1, identity, claim, page, 'failed', lambda *_: True)
        state = patient_context_quality_receipts._quality_retry(led.db, 1, identity['audit_key'], page)
        assert state['attempts'] == 2 and state['held']
        patient_context_quality_receipts._quality_release(led, 1, identity['input_key'], claim)
    finally:
        led.close()


@pytest.mark.parametrize('kind', [patient_context_refresh_state.QUALITY, patient_context_refresh_state.QUALITY_FAIL, patient_context_refresh_state.QUALITY_PASS,
                                  patient_context_refresh_state.QUALITY_RETRY, patient_context_refresh_state.QUALITY_REPAIR])
def test_malformed_quality_receipt_never_looks_like_absent_work(tmp_path, kind):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        artifact = led.artifact_add(kind, '{}', project_id=1, meta={})
        led.db.execute("UPDATE artifacts SET meta='{broken' WHERE artifact_id=?", (artifact,))
        led.db.commit()
        with pytest.raises(ValueError, match='patient_summary_quality_metadata_invalid'):
            patient_context_quality_receipts._quality_integrity(led.db, 1)
    finally:
        led.close()


def _quality_receipt_meta(input_key):
    return {VERSION_KEY: patient_context_refresh_state.CURRENT_VERSION,
            'input_key': input_key, 'candidate_key': '2' * 64,
            'failure_key': '3' * 64, 'audit_key': '4' * 64}


def test_summary_prior_failure_matches_input_and_newer_pass_resolves_it(tmp_path):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        input_key, other_key = 'a' * 64, 'b' * 64
        led.artifact_add(patient_context_refresh_state.QUALITY_FAIL, '{}', project_id=1,
                         meta=_quality_receipt_meta(input_key))
        assert patient_context_quality_receipts._summary_prior_quality_failure(led.db, 1, input_key)
        assert not patient_context_quality_receipts._summary_prior_quality_failure(led.db, 1, other_key)
        led.artifact_add(patient_context_refresh_state.QUALITY_PASS, '{}', project_id=1,
                         meta={key: value for key, value in _quality_receipt_meta(input_key).items()
                               if key != 'failure_key'})
        assert not patient_context_quality_receipts._summary_prior_quality_failure(led.db, 1, input_key)
        led.artifact_add(patient_context_refresh_state.QUALITY_FAIL, '{}', project_id=1,
                         meta=_quality_receipt_meta(input_key))
        assert patient_context_quality_receipts._summary_prior_quality_failure(led.db, 1, input_key)
    finally:
        led.close()


def test_summary_prior_failure_resolves_across_input_representations(tmp_path):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        input_key, alias_key = 'a' * 64, 'b' * 64
        led.artifact_add(patient_context_refresh_state.QUALITY_FAIL, '{}', project_id=1,
                         meta=_quality_receipt_meta(input_key))
        assert patient_context_quality_receipts._summary_prior_quality_failure(led.db, 1, (alias_key, input_key))
        led.artifact_add(patient_context_refresh_state.QUALITY_PASS, '{}', project_id=1,
                         meta={key: value for key, value in _quality_receipt_meta(alias_key).items()
                               if key != 'failure_key'})
        assert not patient_context_quality_receipts._summary_prior_quality_failure(led.db, 1, (alias_key, input_key))
        led.artifact_add(patient_context_refresh_state.QUALITY_FAIL, '{}', project_id=1,
                         meta=_quality_receipt_meta(input_key))
        assert patient_context_quality_receipts._summary_prior_quality_failure(led.db, 1, (alias_key, input_key))
    finally:
        led.close()


def test_summary_prior_failure_row_without_provable_input_fails_closed(tmp_path):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        input_key, other_key = 'a' * 64, 'b' * 64
        artifact = led.artifact_add(patient_context_refresh_state.QUALITY_FAIL, '{}', project_id=1,
                                    meta=_quality_receipt_meta(other_key))
        led.db.execute("UPDATE artifacts SET meta='{broken' WHERE artifact_id=?", (artifact,))
        led.db.commit()
        assert patient_context_quality_receipts._summary_prior_quality_failure(led.db, 1, input_key)
        led.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?",
                       (json.dumps({VERSION_KEY: patient_context_refresh_state.CURRENT_VERSION}), artifact))
        led.db.commit()
        assert patient_context_quality_receipts._summary_prior_quality_failure(led.db, 1, input_key)
    finally:
        led.close()


def _overview_input_key(led, cfg, workday_id, *, source_keys=None):
    led.db.execute('BEGIN')
    try:
        snapshot = patient_context_refresh_sources._snapshot(led.db, 1, cfg, hydrate=True, source_keys=source_keys)
        _, _, _, all_facts, quality_state = patient_context_refresh_sources._all_facts(
            led.db, 1, snapshot, workday_id, include_all=True, cfg=cfg)
        return patient_context_refresh_sources._quality_input_key(led.db, 1, snapshot, all_facts, quality_state)
    finally:
        led.db.rollback()


def _record_summary_failure(led, clock, input_key):
    identity = {'input_key': input_key, 'candidate_key': 'b' * 64,
                'failure_key': 'c' * 64, 'audit_key': 'd' * 64, 'fact_ids': ['e' * 64]}
    claim = patient_context_quality_receipts._quality_claim(led, 1, input_key, clock.mono + 60, lambda *_: True)
    assert claim is not None
    patient_context_quality_receipts._quality_store_answers(
        led, 1, identity, claim, {'e' * 64: {'choice': 'important_missing', 'confidence': 1.0}},
        lambda *_: True, 0.9, set())
    patient_context_quality_receipts._quality_release(led, 1, input_key, claim)


def test_same_input_failure_keeps_the_overview_out_of_publication(runtime):
    led, clock, _ = runtime
    seed(led, body='生活環境: 合成の初回記録。')
    finish(runtime)
    _, first_meta = patient_context_refresh_state._latest(led.db, patient_context_refresh_state.KIND, 1)
    assert first_meta['published'] is True
    input_key = _overview_input_key(led, CFG, first_meta['workday_id'], source_keys=first_meta.get('source_scope'))
    _record_summary_failure(led, clock, input_key)
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG) is None


def test_changed_input_publishes_without_waiting_for_an_old_input_failure(runtime):
    led, clock, _ = runtime
    seed(led, body='生活環境: 合成の初回記録。')
    finish(runtime)
    _, first_meta = patient_context_refresh_state._latest(led.db, patient_context_refresh_state.KIND, 1)
    assert first_meta['published'] is True
    input_key = _overview_input_key(led, CFG, first_meta['workday_id'], source_keys=first_meta.get('source_scope'))
    _record_summary_failure(led, clock, input_key)

    seed(led, mid=2, body='生活環境: 合成の追加記録。')
    clock.wall += patient_context_quota.INTERVAL
    for _ in range(40):
        outcome = step(runtime)
        _, meta = patient_context_refresh_state._latest(led.db, patient_context_refresh_state.KIND, 1)
        if meta['source_sig'] != first_meta['source_sig']:
            assert meta['published'] is True
            assert 'quality_audit_key' not in meta
            assert 'quality_input_key' not in meta
            assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=CFG) is not None
            return
        assert (outcome['status'] == 'progressed'
                or outcome.get('reason') in ('summary_quality_deferred', 'source_quality_deferred')), outcome
    pytest.fail('changed synthetic input never produced a new overview')


@pytest.fixture
def quality_owner(runtime, monkeypatch):
    import semantic_candidate
    import semantic_jev
    led, clock, _ = runtime
    clock.mono = time.monotonic()
    seed(led, body='生活環境: 完全合成の居住記録。')
    finish(runtime)
    doc = document(led)
    assert doc and doc['summary']
    cfg = {**CFG, 'cloud_llm': {'mode': 'off'},
           'semantic': {'mode': 'assist', 'project_ids': [1], 'daily_request_budget': 3000}}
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
    monkeypatch.setattr(worker, '_writer_current', lambda **kwargs: True)
    monkeypatch.setattr(extract_llm_carry, '_writer_current', worker._writer_current)
    monkeypatch.setattr(extract_llm_errors, '_writer_current', worker._writer_current)
    monkeypatch.setattr(extract_llm_resident, '_writer_current', worker._writer_current)
    monkeypatch.setattr(extract_llm_runner, '_writer_current', worker._writer_current)
    monkeypatch.setattr(extract_llm_selection, '_writer_current', worker._writer_current)
    monkeypatch.setattr(extract_llm_source_contract, '_writer_current', worker._writer_current)
    monkeypatch.setattr(worker.cloud_policy, 'api_key', lambda *_: 'synthetic-anthropic-key')
    monkeypatch.setattr(semantic_jev, 'api_key', lambda *_: 'synthetic-jev-key')
    monkeypatch.setattr(semantic_candidate, 'loaded_source_contract', lambda: {'synthetic': 'b' * 64})
    sends, behavior = [], {}
    client = semantic_jev.JevClient
    def post(body, timeout):
        assert not led.db.in_transaction and timeout > 0
        sends.append(list(body['questions']))
        if behavior.get('timeout') or behavior.get('partial') and len(sends) > 1:
            raise TimeoutError('synthetic response lost')
        answers = {}
        for index, (qid, question) in enumerate(body['questions'].items()):
            criteria = question['criteria']
            choice = ('supports' if 'supports' in criteria else 'omission_ok')
            if behavior.get('negative') or behavior.get('partial'):
                choice = 'not_supported' if 'not_supported' in criteria else 'important_missing'
            if behavior.get('partial') and index == 1:
                choice = 'invalid'
            answers[qid] = {'type': 'choice', 'choice': choice, 'confidence': 1.0,
                'probabilities': {option: float(option == choice) for option in criteria}}
        return 200, {}, json.dumps({'model': semantic_jev.JEV_MODEL, 'answers': answers,
                                    'usage': {'input_tokens': 1, 'output_tokens': 1}}).encode()
    def make_client(**kwargs):
        assert kwargs['max_attempts'] == 1, 'a timeout cannot silently repeat a quality judgement'
        return client(post_fn=post, **kwargs)
    monkeypatch.setattr(semantic_jev, 'JevClient', make_client)
    return led, clock, cfg, doc, sends, behavior


def test_cloud_stop_defers_quality_step_and_resume_reevaluates(quality_owner, monkeypatch):
    """`cloud-llm stop` holds the Jev check as deferred — never the sticky
    'held' — so after resume the same step runs and reaches the send path."""
    import cloud_policy
    led, clock, cfg, doc, sends, _ = quality_owner
    monkeypatch.setattr(cloud_policy, 'stopped', lambda *_: True)
    with patient_context_refresh_state.capture_quality_detail() as detail:
        status, _ = patient_context_quality_controller._quality_step(
            led, 1, cfg, '2026-10-17', doc, clock.mono + 600, lambda: True,
            cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert status == 'deferred' and not sends and detail['code'] == 'cloud_stopped'
    monkeypatch.setattr(cloud_policy, 'stopped', lambda *_: False)
    status, identity = patient_context_quality_controller._quality_step(
        led, 1, cfg, '2026-10-17', doc, clock.mono + 600, lambda: True,
        cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert status == 'pending' and len(sends) == 1


def test_retry_hold_is_reported_separately_from_a_timed_retry(quality_owner):
    import semantic_policy
    led, clock, cfg, doc, sends, _ = quality_owner
    scfg, errors = semantic_policy.semantic_config(cfg, key_present=True)
    assert not errors
    assessment = patient_context_refresh_state._quality_assessment(scfg)
    led.db.execute('BEGIN')
    try:
        captured = patient_context_refresh_sources._quality_capture(
            led.db, 1, cfg, '2026-10-17', doc['summary'], assessment, doc['temporal_view'])
    finally:
        led.db.rollback()
    identity = captured['identity']
    page_key = patient_context_refresh_state._digest(identity['fact_ids'])
    led.artifact_add(patient_context_refresh_state.QUALITY_RETRY,
        json.dumps({'attempts': 6, 'next_try': 0, 'held': True}, separators=(',', ':')),
        project_id=1, meta={VERSION_KEY: patient_context_refresh_state.CURRENT_VERSION,
                            'input_key': identity['input_key'], 'audit_key': identity['audit_key'],
                            'page_key': page_key})
    with patient_context_refresh_state.capture_quality_detail() as detail:
        status, _ = patient_context_quality_controller._quality_step(
            led, 1, cfg, '2026-10-17', doc, clock.mono + 600, lambda: True,
            cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert status == 'deferred' and detail['code'] == 'retry_held' and not sends


# The unit pass and the modules its stages were split into.
_REFRESH_MODULES = (refresh, patient_context_refresh_selection, patient_context_refresh_unit,
                    patient_context_refresh_work, patient_context_refresh_save)


def test_every_recorded_quality_gate_is_a_fixed_reportable_code():
    import ast
    notes = {"_note", "note", "refused", "record_quality_detail", "_quality_source_changed"}
    codes = set(patient_context_quality_controller._REPAIR_STOPS.values())
    # A quality step's own Deferred codes are reported too; the unit's other deferrals are not details.
    for module, names in ((patient_context_quality_controller, notes | {"Deferred"}),
                          (patient_context_quality_receipts, notes | {"Deferred"}),
                          *((module, notes) for module in _REFRESH_MODULES)):
        for node in ast.walk(ast.parse(open(module.__file__, encoding="utf-8").read())):
            if (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and (node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)) in names):
                codes.add(node.args[0].value)
            elif isinstance(node, ast.FunctionDef) and node.name == "_quality_save_refusal":
                codes.update(child.value.value for child in ast.walk(node) if isinstance(child, ast.Return)
                             and isinstance(child.value, ast.Constant) and isinstance(child.value.value, str))
    assert {"cloud_stopped", "witness_mismatch", "save_policy_changed", "patient_summary_quality_lock"} <= codes
    assert all(patient_context_refresh_state.bounded_quality_detail(code) == code for code in codes)
    # the gate codes are notes only: none is raised as an error code
    gates = {code for code in patient_context_refresh_state.QUALITY_DETAIL_CODES if not code.startswith("patient_")}
    raised = {code for module in (patient_context_quality_controller, patient_context_quality_receipts, *_REFRESH_MODULES)
              for code in _raised_value_errors(module)}
    assert not gates & raised


def _raised_value_errors(module):
    import ast
    for node in ast.walk(ast.parse(open(module.__file__, encoding="utf-8").read())):
        if (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and isinstance(node.exc.func, ast.Name)
                and node.exc.func.id == "ValueError" and node.exc.args and isinstance(node.exc.args[0], ast.Constant)):
            yield node.exc.args[0].value


def test_quality_owner_calls_jev_once_and_rechecks_saved_pass(quality_owner):
    led, clock, cfg, doc, sends, _ = quality_owner
    status, identity = patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600, lambda: True,
            cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert status == 'pending' and len(sends) == 1
    assert len(led.artifacts('semantic_usage')) == 1
    status, identity = patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600, lambda: True,
            cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert status == 'passed' and len(sends) == 1 and patient_context_quality_receipts._quality_passed(led.db, 1, identity)
    answers = led.artifacts(patient_context_refresh_state.QUALITY)
    assert {json.loads(row['meta'])['fact_id'] for row in answers} == set(identity['fact_ids'])
    assert len(answers) == len(identity['fact_ids']) == 2
    answer = answers[0]
    led.db.execute('DELETE FROM artifacts WHERE artifact_id=?', (answer['artifact_id'],))
    led.db.commit()
    with pytest.raises(ValueError, match='patient_summary_quality_unresolved_request'):
        patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600, lambda: True,
            cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert len(sends) == 1


def test_requested_cloud_with_missing_key_falls_back_to_local(runtime, monkeypatch):
    led, _, local_calls = runtime
    seed(led, body='生活環境: 完全合成の居住記録。')
    cfg = {**CFG, 'cloud_llm': {'mode': 'on', 'project_ids': [1], 'routes': ['patient_context']}}
    monkeypatch.setattr(worker.cloud_policy, 'api_key', lambda *_: None)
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
    monkeypatch.setattr(semantic_jev, 'api_key', lambda *_: None)
    result = refresh.run_due(led, cfg, deadline=runtime[1].mono + 600, admit=lambda: True)
    assert result['status'] == 'progressed' and local_calls
    assert patient_context_refresh_state._route(cfg, 1)['provider'] == cloud_inference.cloud_provider_contract(cfg, route='patient_context', purpose='patient_context')
    for _ in range(60):
        result = step(runtime, cfg=cfg)
        if result['status'] == 'complete':
            break
    assert result['status'] == 'complete'
    assert patient_context_refresh_readiness.context_view_input(led.db, 1, cfg=cfg)


@pytest.fixture
def repair(tmp_path, monkeypatch):
    from contextlib import nullcontext
    led = _ledger(tmp_path)
    led.ensure_patient(1)
    monkeypatch.setattr(patient_context_refresh_state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
    assessment = {'model': 'synthetic'}
    facts = [
        {'id': fid, 'project_id': 1, 'category': 'living', 'posted_at': None, 'subject': 'patient',
         'text': text, 'quote': text, 'details': [], 'view_bucket': 'current'}
        for fid, text in [('a' * 64, '合成の現在情報。'), ('b' * 64, '合成の重要な変更。')]]
    summary = [{'text': facts[0]['quote'], 'fact_ids': [facts[0]['id']]}]
    input_key = 'c' * 64
    candidate_key = patient_context_refresh_state._digest(sorted((row['fact_ids'][0], row['text']) for row in summary))
    identity = {'input_key': input_key, 'candidate_key': candidate_key,
                'failure_key': patient_context_refresh_state._digest([input_key, candidate_key, assessment]),
                'audit_key': 'd' * 64, 'fact_ids': [f['id'] for f in facts]}
    claim = patient_context_quality_receipts._quality_claim(led, 1, input_key, time.monotonic() + 600, lambda *_: True)
    patient_context_quality_receipts._quality_store_answers(led, 1, identity, claim,
        {facts[0]['id']: {'choice': 'supports', 'confidence': 0.99},
         facts[1]['id']: {'choice': 'important_missing', 'confidence': 0.99}}, lambda *_: True, 0.8,
        {facts[0]['id']})
    responses, sent, enabled, current = [facts[1]['id']], [], [True], [True]
    repair_cfg = {'cloud_llm': {'mode': 'on', 'provider': 'anthropic', 'project_ids': [1]}}
    monkeypatch.setattr(worker, '_cloud_mode', lambda *_: 'on' if enabled[0] else 'off')
    follow_cloud_mode(monkeypatch, worker)
    monkeypatch.setattr(extract_llm_prepare, '_cloud_mode', worker._cloud_mode)
    monkeypatch.setattr(worker.cloud_policy, 'budget_block_reason', lambda *args, **kwargs: None)
    monkeypatch.setattr(worker.cloud_policy, 'provider_key', lambda *_args: 'synthetic-key')
    monkeypatch.setattr(worker.cloud_policy, 'pricing_valid', lambda *args, **kwargs: True)
    monkeypatch.setattr(worker.writer_lock, 'updater_state', lambda: (False, 1))
    monkeypatch.setattr(worker.cloud_backlog, 'owner_alive', lambda: True)
    monkeypatch.setattr(worker.cloud_backlog, 'request_slot', lambda *_args: nullcontext(True))
    monkeypatch.setattr(worker, 'load_config', lambda: repair_cfg)
    monkeypatch.setattr(extract_llm_context, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_prepare, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_provider, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_qc, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_resident, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_runner, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_selection, 'load_config', worker.load_config)
    monkeypatch.setattr(extract_llm_store, 'load_config', worker.load_config)
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: repair_cfg)
    def capture(db, pid, cfg, workday_id, repaired, contract, projection, *, route=None, source_keys=None):
        assert source_keys is None
        assert db.in_transaction and pid == 1 and contract == assessment
        key = patient_context_refresh_state._digest(sorted((row['fact_ids'][0], row['text']) for row in repaired))
        return {'identity': {**identity, 'candidate_key': key,
                 'failure_key': patient_context_refresh_state._digest([input_key, key, assessment]), 'audit_key': 'e' * 64}}
    monkeypatch.setattr(patient_context_refresh_sources, '_quality_capture', capture)
    def request(_client, method, body, timeout, *, deadline, max_bytes):
        assert method == 'POST' and timeout > 0 and not led.db.in_transaction and current[0]
        [logical] = led.artifacts(patient_context_refresh_state.QUALITY_REPAIR, project_id=1)
        [financial] = led.artifacts('cloud_usage_reserve', project_id=1)
        logical_meta, financial_meta = json.loads(logical['meta']), json.loads(financial['meta'])
        assert logical_meta['reservation_artifact_id'] == financial['artifact_id']
        assert logical_meta['reservation_id'] == financial_meta['reservation_id']
        assert logical_meta['request_fp'] == financial_meta['request_fp']
        sent.append(json.loads(body['messages'][0]['content']))
        if responses[0] == 'timeout':
            raise TimeoutError('synthetic transport uncertainty')
        return 200, {}, json.dumps({'model': body['model'], 'stop_reason': 'end_turn',
            'content': [{'type': 'text', 'text': json.dumps({'fact_ids': responses})}],
            'usage': {'input_tokens': 2, 'output_tokens': 1}}).encode()
    monkeypatch.setattr(worker.anthropic_client.AnthropicClient, 'request', request)
    monkeypatch.setattr(cloud_inference, 'CloudInferenceUnit', _REAL_CLOUD_PROVIDER)
    def run():
        return patient_context_quality_controller._quality_repair_candidate(led, 1, repair_cfg, '2026-10-27',
            {'summary': summary, 'temporal_view': {}}, identity, claim, lambda *_: current[0],
            time.monotonic() + 600, lambda: True, facts, assessment, 0.8,
            {'groups': {}, 'relations': []},
            cloud_mode=worker._cloud_mode(led, repair_cfg, 'patient_context', 1))
    yield led, run, facts, responses, sent, enabled, current
    led.close()


def test_failed_candidate_repairs_once_and_resume_reuses_saved_ids(repair):
    led, run, facts, _, sent, _, _ = repair
    worker.load_config()['cloud_llm']['provider_profiles'] = {
        'anthropic': {'patient_context': 'sonnet-high', 'quality_repair': 'sonnet-high'}}
    status, result = run()
    assert status == 'candidate' and result['fact_ids'] == [facts[1]['id']]
    assert len(sent) == 1 and sent[0]['findings'] == [{'fact_id': facts[1]['id'], 'code': 'important_missing'}]
    assert len(led.artifacts(patient_context_refresh_state.QUALITY_REPAIR)) == 1
    [saved] = led.artifacts(patient_context_refresh_state.QUALITY_REPAIR_CANDIDATE)
    stored = json.loads(saved['content'])
    proof = stored.pop(patient_context_refresh_state._INTERNAL_PROOF, None)
    assert stored == {'fact_ids': [facts[1]['id']]}
    reservation, = led.artifacts('cloud_usage_reserve', project_id=1)
    assert json.loads(reservation['meta'])['profile'] == 'sonnet-high'
    assert proof is not None and result.get('repair_ref')
    assert '合成の重要な変更。' not in saved['content']
    assert run() == ('candidate', result) and len(sent) == 1


@pytest.mark.parametrize('change_answer', [False, True])
def test_repair_reservation_revalidates_only_its_original_answers(repair, monkeypatch, change_answer):
    from contextlib import closing
    import sqlite3

    led, run, _, _, sent, _, _ = repair
    path = led.db.execute('PRAGMA database_list').fetchone()[2]
    marker = led.artifact_add('synthetic_other', '{}', project_id=2)
    acquire = patient_context_quality_receipts._acquire
    changed = []

    def intervene(*args, **kwargs):
        if not changed:
            with closing(sqlite3.connect(path)) as other, other:
                if change_answer:
                    rows = other.execute("UPDATE artifacts SET content='{}' WHERE kind=? AND project_id=1",
                                         (patient_context_refresh_state.QUALITY,)).rowcount
                    assert rows > 0
                else:
                    other.execute("UPDATE artifacts SET content='changed' WHERE artifact_id=?", (marker,))
            changed.append(True)
        return acquire(*args, **kwargs)

    monkeypatch.setattr(patient_context_quality_receipts, '_acquire', intervene)
    status, result = run()
    assert changed
    if change_answer:
        assert status == 'deferred' and not sent
        assert not led.artifacts('cloud_usage_reserve')
    else:
        assert status == 'candidate' and len(sent) == 1
        assert run() == ('candidate', result) and len(sent) == 1


@pytest.mark.parametrize('damage', ['none', 'answer', 'receipt', 'audit'])
def test_distinct_summary_repair_requires_exact_response_and_receipt(monkeypatch, damage):
    original = {'input_key': 'a' * 64, 'audit_key': 'b' * 64, 'failure_key': 'c' * 64}
    repaired = {'candidate_key': 'd' * 64, 'audit_key': 'e' * 64}
    fact_id = 'f' * 64
    text = json.dumps({'fact_ids': [fact_id]})
    proof = {'version': 1, 'answer_text': text, 'reservation_artifact_id': 17,
             'reservation_id': '1' * 32, 'contract': {'backend': 'openai', 'model': 'synthetic', 'prompt': '2' * 16},
             'workday_id': 'synthetic-night', 'original_audit_key': original['audit_key'],
             'original_ids': ['3' * 64], 'receipt_sig': '4' * 64}
    content = {'fact_ids': [fact_id], '__mcs_internal_proof_v1': proof}
    meta = {'input_key': original['input_key'], 'original_failure_key': original['failure_key'],
            'candidate_key': repaired['candidate_key'], 'audit_key': repaired['audit_key']}
    def evidence(_db, **kwargs):
        assert kwargs['prompt'] == 'synthetic prompt'
        assert kwargs['owner'] == {'workday_id': 'synthetic-night', 'source_sig': original['input_key']}
        return {'witness': '4' * 64}
    monkeypatch.setattr(cloud_inference, 'verify_cloud_repair_evidence', evidence)
    if damage == 'answer':
        proof['answer_text'] = json.dumps({'fact_ids': ['5' * 64]})
    elif damage == 'receipt':
        proof['receipt_sig'] = '6' * 64
    elif damage == 'audit':
        meta['audit_key'] = '7' * 64
    if damage == 'none':
        assert patient_context_quality_receipts._summary_repair_response(None, 1, original, repaired, content, meta, 'synthetic prompt') == proof
    else:
        with pytest.raises(ValueError):
            patient_context_quality_receipts._summary_repair_response(None, 1, original, repaired, content, meta, 'synthetic prompt')


def test_private_repair_proof_only_uses_reserved_field():
    proof = {'answer_text': 'synthetic-private-answer'}
    assert patient_context_quality_receipts._repair_response({'__mcs_internal_proof_v1': proof}) == proof
    assert patient_context_quality_receipts._repair_response({'fact_ids': ['a' * 64]}) is None
    for value in ({'repair_response': proof},
                  {'repair_response': proof, '__mcs_internal_proof_v1': proof}):
        with pytest.raises(ValueError):
            patient_context_quality_receipts._repair_response(value)


def test_private_repair_candidate_is_omitted_from_view_and_aggregate_export():
    import export_schema
    import mcs_view

    content = {'fact_ids': ['a' * 64],
               '__mcs_internal_proof_v1': {'answer_text': 'synthetic-private-answer'}}
    _meta, visible = mcs_view._artifact_json({'meta': '{}', 'content': json.dumps(content)})
    assert visible == {'fact_ids': ['a' * 64]}
    record = {'type': 'message', 'contract': 'mcs-read-model/1',
              'snapshot_generation_id': 'synthetic-generation', 'project_id': 1, 'message_id': 1,
              '__mcs_internal_proof_v1': content['__mcs_internal_proof_v1']}
    projected = export_schema.project_record(record)
    assert projected['content_omitted'] is True and 'synthetic-private-answer' not in json.dumps(projected)
    with pytest.raises(ValueError):
        export_schema.validate_record(record)


def test_summary_repair_slot_is_not_reset_by_profile_or_ambiguous_legacy(repair):
    led, _run, _facts, _responses, _sent, _enabled, _current = repair
    from inference_version import CURRENT_VERSION, VERSION_KEY
    led.artifact_add(patient_context_refresh_state.QUALITY_REPAIR, '{}', project_id=1,
                     meta={VERSION_KEY: CURRENT_VERSION, 'input_key': '1' * 64,
                           'candidate_key': '2' * 64, 'repair_scope': '3' * 64})
    assert patient_context_quality_receipts._other_summary_repair_spent(led.db, 1, {'input_key': '4' * 64, 'repair_scope': '3' * 64})
    assert not patient_context_quality_receipts._other_summary_repair_spent(led.db, 1, {'input_key': '4' * 64, 'repair_scope': '5' * 64})
    led.artifact_add(patient_context_refresh_state.QUALITY_REPAIR, '{}', project_id=1,
                     meta={VERSION_KEY: CURRENT_VERSION, 'input_key': '6' * 64, 'candidate_key': '7' * 64})
    assert patient_context_quality_receipts._other_summary_repair_spent(led.db, 1, {'input_key': '4' * 64, 'repair_scope': '5' * 64})


@pytest.mark.parametrize('strip_candidate_marker', [False, True])
def test_summary_profiled_repair_cannot_hide_by_dropping_its_publication_ref(repair, strip_candidate_marker):
    led, _run, _facts, _responses, _sent, _enabled, _current = repair
    identity = {'input_key':'a' * 64, 'audit_key':'b' * 64}
    candidate_meta = {'input_key':identity['input_key'], 'audit_key':identity['audit_key']}
    if not strip_candidate_marker:
        candidate_meta['repair_version'] = 1
    led.artifact_add(patient_context_refresh_state.QUALITY_REPAIR_CANDIDATE, json.dumps({'fact_ids':['c' * 64]}),
                     project_id=1, meta=candidate_meta)
    led.artifact_add('cloud_usage_reserve', '{}', project_id=1, meta={
        'route':'patient_context', 'unit_key':'summary_quality_repair',
        'owner':{'source_sig':identity['input_key']}, 'profile':'sol-high'})
    assert not patient_context_refresh_readiness._summary_repair_publication(led.db, 1, {}, {}, {}, {'identity':identity}, {}, {})


def test_summary_high_repair_retains_response_receipt_for_resume(repair, monkeypatch, tmp_path):
    from contextlib import nullcontext

    led, _run, facts, _responses, _sent, _enabled, _current = repair
    cfg = {'cloud_llm': {'mode':'on', 'provider':'openai', 'provider_order':['openai'],
                         'project_ids':[1]}}
    monkeypatch.setattr(worker, 'HOME', str(tmp_path))
    monkeypatch.setattr(extract_llm_engine, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_prepare, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_provider, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_resident, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_selection, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_source_contract, 'HOME', worker.HOME)
    monkeypatch.setattr(extract_llm_store, 'HOME', worker.HOME)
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
    monkeypatch.setattr(worker.cloud_policy, 'provider_key', lambda *_args: 'synthetic-key')
    monkeypatch.setattr(worker.cloud_policy, 'pricing_valid', lambda *args, **kwargs: True)
    monkeypatch.setattr(worker.cloud_policy, 'block_reason', lambda *args, **kwargs: None)
    monkeypatch.setattr(worker.writer_lock, 'updater_state', lambda: (False, 1))
    monkeypatch.setattr(worker.cloud_backlog, 'request_slot', lambda *_args: nullcontext(True))
    monkeypatch.setattr(worker.cloud_backlog, 'owner_alive', lambda: True)
    monkeypatch.setattr(cloud_inference, 'CloudInferenceUnit', _REAL_CLOUD_PROVIDER)
    posts = []
    real_client = worker.openai_client.OpenAIClient
    class Client(real_client):
        def request(self, method, body, timeout, **kwargs):
            posts.append(body)
            return 200, {}, json.dumps({'status':'completed', 'model':self.model, 'service_tier':'default',
                'output':[{'type':'message','role':'assistant','content':[{'type':'output_text',
                    'text':json.dumps({'fact_ids':[facts[1]['id']]})}]}],
                'usage':{'input_tokens':2,'output_tokens':1,'total_tokens':3,
                         'input_tokens_details':{'cached_tokens':0,'cache_write_tokens':0}}}).encode()
    monkeypatch.setattr(worker.openai_client, 'OpenAIClient', Client)
    fail = json.loads(led.artifacts(patient_context_refresh_state.QUALITY_FAIL)[0]['meta'])
    identity = {key:fail[key] for key in ('input_key','candidate_key','failure_key','audit_key')}
    identity['fact_ids'] = [fact['id'] for fact in facts]
    claim_row = led.db.execute('SELECT payload,next_try FROM fetch_jobs WHERE kind=? AND project_id=1',
                               (patient_context_refresh_state.QUALITY_CLAIM,)).fetchone()
    claim = (json.loads(claim_row['payload'])['token'], claim_row['next_try'])
    summary = [{'text':facts[0]['quote'], 'fact_ids':[facts[0]['id']]}]
    def run(night):
        return patient_context_quality_controller._quality_repair_candidate(led, 1, cfg, night,
            {'summary':summary, 'temporal_view':{}}, identity, claim, lambda *_: True,
            time.monotonic() + 600, lambda: True, facts, {'model':'synthetic'}, 0.8,
            {'groups':{}, 'relations':[]}, cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    status, candidate = run('synthetic-night')
    assert status == 'candidate' and len(posts) == 1 and candidate['repair_ref']
    assert posts[0]['model'] == 'gpt-6.1-sol' and posts[0]['reasoning'] == {'effort':'high'}
    assert posts[0]['max_output_tokens'] == 32768
    status, resumed = run('synthetic-next-night')
    assert status == 'candidate' and resumed['repair_ref'] == candidate['repair_ref'] and len(posts) == 1
    row = led.artifacts(patient_context_refresh_state.QUALITY_REPAIR_CANDIDATE)[0]
    content = json.loads(row['content'])
    content['__mcs_internal_proof_v1']['answer_text'] += ' '
    with led.db:
        led.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?', (json.dumps(content), row['artifact_id']))
    assert run('synthetic-next-night') == ('held', None) and len(posts) == 1


def test_local_summary_repair_is_deterministic_and_spends_nothing(repair):
    led, run, facts, _, sent, enabled, _ = repair
    enabled[0] = False
    status, candidate = run()
    assert status == 'candidate' and candidate['fact_ids'] == [facts[1]['id'], facts[0]['id']]
    assert 'repair_ref' not in candidate
    assert not sent
    assert not led.artifacts(patient_context_refresh_state.QUALITY_REPAIR)
    assert not led.artifacts(patient_context_refresh_state.QUALITY_REPAIR_CANDIDATE)
    assert not led.artifacts('cloud_usage_reserve', project_id=1)


def test_local_summary_repair_is_not_repeated_after_its_candidate_fails(repair):
    led, run, _, _, sent, enabled, _ = repair
    enabled[0] = False
    status, candidate = run()
    assert status == 'candidate'
    identity = candidate['identity']
    with led.db:
        led.artifact_add_tx(patient_context_refresh_state.QUALITY_FAIL, '{}', project_id=1,
            meta={VERSION_KEY: patient_context_refresh_state.CURRENT_VERSION,
                  'input_key': identity['input_key'], 'candidate_key': identity['candidate_key'],
                  'failure_key': identity['failure_key'], 'audit_key': identity['audit_key']})
    assert run() == ('failed', None)
    assert not sent and not led.artifacts(patient_context_refresh_state.QUALITY_REPAIR)


def test_exact_repair_prompt_over_cost_cap_does_not_spend_repair(repair, monkeypatch):
    led, run, _, _, sent, _, _ = repair
    seen = []
    def unavailable(_ledger, _settings, **kwargs):
        seen.append(kwargs)
        return 'daily_cost_cap'
    monkeypatch.setattr(worker.cloud_policy, 'budget_block_reason', unavailable)
    assert run() == ('deferred', None) and not sent and not led.artifacts(patient_context_refresh_state.QUALITY_REPAIR)
    # The ordered-resolution probe calls budget_block_reason without the
    # candidate's token accounting; the repair's own call carries input_bound.
    precheck = [call for call in seen if 'input_bound' in call]
    assert precheck and precheck[0]['max_tokens'] == precheck[0]['selection']['max_tokens'] \
        and precheck[0]['input_bound'] > 0


def test_unknown_after_send_spends_repair_and_does_not_retry(repair):
    led, run, _, responses, sent, _, _ = repair
    responses[:] = ['timeout']
    assert run() == ('held', None) and len(sent) == 1
    assert len(led.artifacts(patient_context_refresh_state.QUALITY_REPAIR)) == 1
    [reservation] = led.artifacts('cloud_usage_reserve', project_id=1)
    [result] = led.artifacts('cloud_usage_result', project_id=1)
    assert json.loads(result['meta'])['reservation_id'] == json.loads(reservation['meta'])['reservation_id']
    assert json.loads(result['meta'])['http_class'] == 'transport'
    original = [(r['artifact_id'], r['content'], r['meta']) for r in (reservation, result)]
    assert run() == ('held', None) and len(sent) == 1
    assert [(r['artifact_id'], r['content'], r['meta']) for r in
            (led.artifacts('cloud_usage_reserve', project_id=1)[0],
             led.artifacts('cloud_usage_result', project_id=1)[0])] == original


@pytest.mark.parametrize('refusal', ['capacity', 'budget_race', 'run_lock', 'hook_failure'])
def test_summary_repair_reservation_refusal_keeps_both_allowances_unspent(repair, monkeypatch, refusal):
    from contextlib import nullcontext
    led, run, _, _, sent, _, _ = repair
    sleeps = []
    with monkeypatch.context() as limited:
        if refusal == 'capacity':
            limited.setattr(worker.cloud_backlog, 'request_slot', lambda *_: nullcontext(False))
        elif refusal == 'budget_race':
            limited.setattr(worker.cloud_policy, 'budget_block_reason',
                            lambda owner, *_args, **_kwargs: 'daily_cap' if owner.db.in_transaction else None)
        elif refusal == 'run_lock':
            limited.setattr(patient_context_refresh_state, 'acquire_run_lock', lambda: None)
            # The production wait sleeps between retries; add the sleeps up instead.
            limited.setattr(patient_context_refresh_state.time, 'sleep', lambda s: sleeps.append(s), raising=False)
        else:
            led.db.execute("CREATE TRIGGER synthetic_repair_failure AFTER INSERT ON artifacts "
                           "WHEN NEW.kind='patient_context_summary_quality_repair_v1' "
                           "BEGIN SELECT RAISE(ABORT,'synthetic reservation abort'); END")
            led.db.commit()
        assert run() == ('deferred', None) and not sent
        # run_lock defers only after the whole retry loop, not through the deadline return.
        assert sum(sleeps) == pytest.approx(
            patient_context_quality_receipts._QUALITY_LOCK_WAIT_S if refusal == 'run_lock' else 0)
        assert not led.db.in_transaction
        assert not led.artifacts(patient_context_refresh_state.QUALITY_REPAIR, project_id=1)
        assert not led.artifacts('cloud_usage_reserve', project_id=1)
        assert not led.artifacts('cloud_usage_result', project_id=1)
    if refusal == 'hook_failure':
        led.db.execute('DROP TRIGGER synthetic_repair_failure')
        led.db.commit()
    assert run()[0] == 'candidate' and len(sent) == 1
    assert len(led.artifacts(patient_context_refresh_state.QUALITY_REPAIR, project_id=1)) == 1
    assert len(led.artifacts('cloud_usage_reserve', project_id=1)) == 1


@pytest.mark.parametrize('bad', ['same', 'unknown'])
def test_same_or_unknown_selection_is_not_a_candidate(repair, bad):
    led, run, facts, responses, sent, _, _ = repair
    responses[:] = [facts[0]['id'] if bad == 'same' else 'f' * 64]
    assert run() == ('held', None) and len(sent) == 1
    assert len(led.artifacts(patient_context_refresh_state.QUALITY_REPAIR)) == 1
    assert not led.artifacts(patient_context_refresh_state.QUALITY_REPAIR_CANDIDATE)


def test_changed_scope_before_send_does_not_spend_repair(repair):
    led, run, _, _, sent, _, current = repair
    current[0] = False
    assert run() == ('deferred', None) and not sent and not led.artifacts(patient_context_refresh_state.QUALITY_REPAIR)


def test_partial_audit_does_not_start_repair(repair):
    led, run, facts, _, sent, _, _ = repair
    rows = led.artifacts(patient_context_refresh_state.QUALITY, project_id=1)
    target = next(row for row in rows if json.loads(row["meta"]).get("fact_id") == facts[0]["id"])
    led.db.execute("DELETE FROM artifacts WHERE artifact_id=?", (target["artifact_id"],))
    led.db.commit()
    assert run() == ("deferred", None)
    assert not sent and not led.artifacts(patient_context_refresh_state.QUALITY_REPAIR)


def test_corrupt_repair_receipt_does_not_grant_a_new_attempt(repair):
    led, run, _, _, sent, _, _ = repair
    led.db.execute("INSERT INTO artifacts(kind,project_id,content,meta,created_at) VALUES(?,?,?,?,?)",
                   (patient_context_refresh_state.QUALITY_REPAIR, 1, '{}', '{', time.time()))
    led.db.commit()
    assert run() == ('held', None)
    assert not sent


@pytest.mark.parametrize('fault', ['checkpoint', 'timeout', 'partial'])
def test_unknown_quality_request_survives_later_tick_reopen_day_and_cleanup(quality_owner, monkeypatch, fault):
    from contextlib import closing
    import ledger
    import history_retention
    led, clock, cfg, doc, sends, behavior = quality_owner
    if fault == 'checkpoint':
        behavior['negative'] = True
        original = patient_context_quality_receipts._quality_store_answers
        def denied(*args, **kwargs):
            with monkeypatch.context() as patch:
                patch.setattr(patient_context_refresh_state, 'acquire_run_lock', lambda: None)
                patch.setattr(patient_context_refresh_state.time, 'sleep', lambda *_: None, raising=False)
                return original(*args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(patient_context_quality_receipts, '_quality_store_answers', denied)
            with pytest.raises(patient_context_refresh_state.Deferred, match='patient_summary_quality_lock'):
                patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600, lambda: True,
            cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
        assert not led.artifacts(patient_context_refresh_state.QUALITY) and not led.artifacts(patient_context_refresh_state.QUALITY_FAIL)
    else:
        behavior[fault] = True
        assert patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600,
                                     lambda: True, cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))[0] == 'unknown'
        assert not led.artifacts(patient_context_refresh_state.QUALITY_SKIP)
    count = 2 if fault == 'partial' else 1
    assert len(sends) == count
    if fault == 'partial':
        assert len(led.artifacts(patient_context_refresh_state.QUALITY)) == len(led.artifacts(patient_context_refresh_state.QUALITY_FAIL)) == 1
        assert sends[0] == ['q0', 'q1'] and sends[1] == ['q1']
    clock.wall += 9 * 86400
    history_retention.prune_history(led.db, now=time.time() + 9 * 86400)
    # A resolved negative can be pruned from usage; its immutable QUALITY/FAIL remains.
    assert len(led.artifacts('semantic_usage')) >= 1
    path = led.db.execute('PRAGMA database_list').fetchone()[2]
    with closing(ledger.Ledger(path)) as reopened:
        status, _ = patient_context_quality_controller._quality_step(reopened, 1, cfg, '2026-10-17', doc,
                                           clock.mono + 600, lambda: True,
                                           cloud_mode=worker._cloud_mode(reopened, cfg, 'patient_context', 1))
        assert status == 'unknown'
    assert len(sends) == count
    assert not led.artifacts(patient_context_refresh_state.QUALITY_PASS)


def test_reservation_stopped_before_its_post_is_sealed_and_asked_again(quality_owner, monkeypatch):
    import sqlite3
    from contextlib import closing
    led, clock, cfg, doc, sends, _ = quality_owner
    path = led.db.execute('PRAGMA database_list').fetchone()[2]

    def key(*_):
        # The key rotates once the reservation is committed, before the client's POST.
        with closing(sqlite3.connect(path)) as other:
            committed = other.execute("SELECT COUNT(*) FROM artifacts WHERE kind='semantic_usage'").fetchone()[0]
        return 'synthetic-rotated-key' if committed else 'synthetic-jev-key'
    monkeypatch.setattr(semantic_jev, 'api_key', key)
    with pytest.raises(semantic_runtime.RuntimeStale):
        patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600,
            lambda: True, cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert not sends
    (meta,) = [json.loads(row['meta']) for row in led.artifacts('semantic_usage')]
    assert meta['quality_result'] == {'answers': {}, 'invalid': [], 'not_sent': 'runtime_stale'}
    monkeypatch.setattr(semantic_jev, 'api_key', lambda *_: 'synthetic-jev-key')
    status, _ = patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600,
        lambda: True, cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert status == 'pending' and len(sends) == 1
    assert len(led.artifacts('semantic_usage')) == 2


def test_unsent_reservation_is_not_rewritten_once_the_writer_generation_expires(quality_owner, monkeypatch):
    import sqlite3
    from contextlib import closing
    led, clock, cfg, doc, sends, _ = quality_owner
    path = led.db.execute('PRAGMA database_list').fetchone()[2]

    def generation(**_):
        # An update replaces this code once the reservation is committed, before the client's POST.
        with closing(sqlite3.connect(path)) as other:
            committed = other.execute("SELECT COUNT(*) FROM artifacts WHERE kind='semantic_usage'").fetchone()[0]
        return not committed
    monkeypatch.setattr(worker, '_writer_current', generation)
    with pytest.raises(semantic_runtime.RuntimeStale):
        patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600,
            lambda: True, cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert not sends
    (meta,) = [json.loads(row['meta']) for row in led.artifacts('semantic_usage')]
    # The expired generation does not seal it: it stays unresolved, as code from before this release left it.
    assert 'quality_result' not in meta
    monkeypatch.setattr(worker, '_writer_current', lambda **_: True)
    status, _ = patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600,
        lambda: True, cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    # Its outcome is unknown to the current generation, so the question is never sent again.
    assert status == 'unknown' and not sends
    assert len(led.artifacts('semantic_usage')) == 1


def test_answer_received_after_the_deadline_is_kept_and_reused(quality_owner, monkeypatch):
    led, clock, cfg, doc, sends, _ = quality_owner
    post = semantic_jev.JevClient

    def slow(**kwargs):
        client = post(**kwargs)
        sent = client._post_fn

        def late(body, timeout):
            # The answer arrives once the step's deadline has passed.
            clock.mono += 601
            clock.wall += 601
            return sent(body, timeout)
        client._post_fn = late
        return client
    monkeypatch.setattr(semantic_jev, 'JevClient', slow)
    status, _ = patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600,
        lambda: True, cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert status == 'pending' and len(sends) == 1
    (meta,) = [json.loads(row['meta']) for row in led.artifacts('semantic_usage')]
    assert semantic_runtime.patient_summary_usage_resolved(led.db, 1, meta)
    monkeypatch.setattr(semantic_jev, 'JevClient', post)
    status, identity = patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600,
        lambda: True, cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert status == 'passed' and len(sends) == 1
    assert patient_context_quality_receipts._quality_passed(led.db, 1, identity)


@pytest.mark.parametrize('moment', ['entrance', 'inserted'])
def test_reservation_reaching_the_commit_margin_is_rolled_back_and_asked_next_run(quality_owner, monkeypatch, moment):
    led, clock, cfg, doc, sends, _ = quality_owner
    deadline = clock.mono + 600
    add, reserver = led.artifact_add_tx, semantic_runtime.patient_summary_usage_reserver
    inserted = []

    def margin_reached():
        clock.mono = deadline - patient_context_refresh_state.COMMIT_MARGIN + 0.25

    def spied(kind, *args, **kwargs):
        artifact_id = add(kind, *args, **kwargs)
        if kind == 'semantic_usage':
            inserted.append(artifact_id)
            if moment == 'inserted':
                margin_reached()
        return artifact_id

    def reserving(*args, **kwargs):
        reserve = reserver(*args, **kwargs)

        def entered(body, timeout):
            if moment == 'entrance':
                margin_reached()
            return reserve(body, timeout)
        return entered
    monkeypatch.setattr(led, 'artifact_add_tx', spied)
    monkeypatch.setattr(semantic_runtime, 'patient_summary_usage_reserver', reserving)
    with pytest.raises(patient_context_refresh_state.Deferred, match='patient_summary_quality_lock'):
        patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, deadline,
            lambda: True, cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    # Without the commit-margin check the reservation commits and is then sealed as not sent.
    assert not sends and not led.artifacts('semantic_usage')
    # Reached at the entrance, the reservation is refused before its INSERT runs.
    assert len(inserted) == (moment == 'inserted')
    monkeypatch.setattr(led, 'artifact_add_tx', add)
    monkeypatch.setattr(semantic_runtime, 'patient_summary_usage_reserver', reserver)
    status, _ = patient_context_quality_controller._quality_step(led, 1, cfg, '2026-10-17', doc, clock.mono + 600,
        lambda: True, cloud_mode=worker._cloud_mode(led, cfg, 'patient_context', 1))
    assert status == 'pending' and len(sends) == 1
    (meta,) = [json.loads(row['meta']) for row in led.artifacts('semantic_usage')]
    assert semantic_runtime.patient_summary_usage_resolved(led.db, 1, meta)


@pytest.mark.parametrize("code,reason,failure,child_wait,expected", [
    ("deadline", "source_quality_unavailable:deadline", None, False, {"quality_detail": "deadline"}),
    ("deadline", "summary_quality_deferred", None, False, {"quality_detail": "deadline"}),
    ("deadline", "patient_context_capacity_or_deadline", None, False, {}),
    ("deadline", "source_quality_deferred", "patient_context_length_stop", False, {}),
    ("deadline", "source_quality_deferred", None, True, {}),
    (None, "source_quality_deferred", None, False, {}),
    ("free text 本文", "source_quality_deferred", None, False, {"quality_detail": "unclassified"}),
])
def test_quality_detail_field_only_reports_a_quality_deferral(code, reason, failure, child_wait, expected):
    # the early deadline return and the final return share this rule
    assert refresh._quality_detail_field(code, reason, failure=failure, child_wait=child_wait) == expected


def test_summary_pass_for_another_candidate_does_not_clear_failed_candidate(tmp_path):
    from extract_testkit import _ledger
    from inference_version import CURRENT_VERSION
    ledger = _ledger(tmp_path)
    try:
        input_key = 'a' * 64
        fail_candidate, pass_candidate = 'b' * 64, 'c' * 64
        audit = 'd' * 64
        base = {VERSION_KEY: CURRENT_VERSION, 'input_key': input_key, 'audit_key': audit}
        ledger.artifact_add(patient_context_refresh_state.QUALITY_FAIL, '{}', project_id=1,
                            meta={**base, 'candidate_key': fail_candidate})
        assert patient_context_quality_receipts._summary_prior_quality_failure(ledger.db, 1, input_key)
        ledger.artifact_add(patient_context_refresh_state.QUALITY_PASS, '{}', project_id=1,
                            meta={**base, 'candidate_key': pass_candidate})
        assert patient_context_quality_receipts._summary_prior_quality_failure(ledger.db, 1, input_key)
        ledger.artifact_add(patient_context_refresh_state.QUALITY_PASS, '{}', project_id=1,
                            meta={**base, 'candidate_key': fail_candidate})
        assert not patient_context_quality_receipts._summary_prior_quality_failure(ledger.db, 1, input_key)
        other_candidate = '9' * 64
        ledger.artifact_add(patient_context_refresh_state.QUALITY_FAIL, '{}', project_id=1,
                            meta={**base, 'candidate_key': other_candidate})
        assert patient_context_quality_receipts._summary_prior_quality_failure(ledger.db, 1, input_key)
        ledger.artifact_add(patient_context_refresh_state.QUALITY_PASS, '{}', project_id=1,
                            meta={**base, 'candidate_key': other_candidate})
        assert not patient_context_quality_receipts._summary_prior_quality_failure(ledger.db, 1, input_key)
    finally:
        ledger.close()


def test_summary_skip_evidence_ignores_failure_from_another_input(tmp_path):
    from extract_testkit import _ledger
    from inference_version import CURRENT_VERSION
    ledger = _ledger(tmp_path)
    try:
        old_input, current_input = 'a' * 64, 'e' * 64
        candidate, audit = 'b' * 64, 'f' * 64
        ledger.artifact_add(patient_context_refresh_state.QUALITY_FAIL, '{}', project_id=1,
                            meta={VERSION_KEY: CURRENT_VERSION, 'input_key': old_input,
                                  'candidate_key': candidate, 'audit_key': audit})
        identity = {'input_key': current_input, 'candidate_key': candidate, 'audit_key': audit,
                    'fact_ids': [], 'purpose': 'summary', 'failure_key': '0' * 64}
        assert not patient_context_quality_receipts._summary_prior_quality_failure(ledger.db, 1, current_input)
        assert patient_context_quality_receipts._quality_skip_evidence(ledger.db, 1, identity, set(), 0.5)
    finally:
        ledger.close()


def _overview_save_meta_for_quality_test(led, input_key, identity, *, skipped):
    from types import SimpleNamespace
    cfg = {'extract': {'patient_context': {'enabled': True, 'publication': True}}}
    snapshot = {'source_sig': 'source-sig', 'sources': [],
                'route': {'contract': 'scan-contract', 'provider': None, 'local_model_pinned': False},
                'dependencies': {'complete': True}, 'acquisition': {'complete': True},
                'attachment_coverage': {'complete': True}}
    result = {'facts_sig': 'facts-sig', 'summary': [], 'temporal_view': {'groups': {}, 'relations': []}}
    unit = SimpleNamespace(ledger=led, cfg=cfg, pid=1, snapshot=snapshot, result=result, progress={},
                           frozen_scan_sig='scan-sig', meta={}, generation_plan={}, source_keys=None,
                           quality_required=True, quality_identity=identity, quality_skipped=skipped,
                           summary_input_key=input_key)
    led.db.execute('BEGIN')
    try:
        patient_context_refresh_save._save_overview(unit)
        led.db.commit()
    finally:
        if led.db.in_transaction:
            led.db.rollback()
    return patient_context_refresh_state._latest(led.db, patient_context_refresh_state.KIND, 1)[1]


def test_repaired_candidate_pass_does_not_publish_the_failed_old_candidate(tmp_path):
    from extract_testkit import _ledger
    from inference_version import CURRENT_VERSION
    ledger = _ledger(tmp_path)
    try:
        ledger.ensure_patient(1)
        input_key = 'a' * 64
        old_candidate, repaired_candidate = 'b' * 64, 'c' * 64
        base = {VERSION_KEY: CURRENT_VERSION, 'input_key': input_key, 'audit_key': 'd' * 64}
        ledger.artifact_add(patient_context_refresh_state.QUALITY_FAIL, '{}', project_id=1,
                            meta={**base, 'candidate_key': old_candidate})
        ledger.artifact_add(patient_context_refresh_state.QUALITY_PASS, '{}', project_id=1,
                            meta={**base, 'candidate_key': repaired_candidate})
        repaired_identity = {'input_key': input_key, 'candidate_key': repaired_candidate, 'audit_key': 'e' * 64}
        old_identity = {'input_key': input_key, 'candidate_key': old_candidate, 'audit_key': 'f' * 64}
        assert _overview_save_meta_for_quality_test(
            ledger, input_key, repaired_identity, skipped=False)['published'] is True
        assert _overview_save_meta_for_quality_test(
            ledger, input_key, old_identity, skipped=True)['published'] is False
    finally:
        ledger.close()

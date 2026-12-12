"""Exercise durable scan progress through the real context scheduler entry."""

from contextlib import closing

import patient_context_refresh_readiness
import patient_context_refresh_sources
import patient_context_refresh_state
import sqlite3

import pytest

import patient_context_refresh as refresh
import patient_context_refresh_selection as refresh_selection
import patient_context_schedule as schedule
from test_patient_context_refresh import CFG, document, runtime as runtime, seed, step


def global_state(led):
    return patient_context_refresh_state._latest(led.db, patient_context_refresh_state.PROGRESS, 0)[0]


def test_slow_first_patient_does_not_restart_the_prefix(runtime, monkeypatch):
    led, clock, _ = runtime
    for pid in (1, 2):
        seed(led, mid=pid, pid=pid)
    original = patient_context_refresh_readiness._pending
    checked = []

    def pending(db, pid, cfg, **kwargs):
        checked.append(pid)
        if pid == 1:
            clock.mono += 50
        return original(db, pid, cfg, **kwargs)

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    first = step(runtime, seconds=20)
    assert first['status'] == 'deferred' and first['reason'] == 'patient_context_scan_incomplete'
    assert global_state(led)['patient_scan']['activity_after'][2] == 1
    assert document(led, patient_context_refresh_state.PROGRESS, pid=1) is None
    second = step(runtime, seconds=600)
    assert second['status'] == 'progressed' and checked[:2] == [1, 2]
    assert document(led, patient_context_refresh_state.PROGRESS, pid=2)['last_attempt_unit'] == 1


def test_interrupted_activity_sql_still_reaches_fair_turn(runtime, monkeypatch):
    led, _, _ = runtime
    seed(led, mid=1, pid=1)
    original = schedule.plan
    turns = []

    def plan(db, state):
        turn = state['turn'] if state else 0
        turns.append(turn)
        if turn != 3:
            raise sqlite3.OperationalError('interrupted')
        return original(db, state)

    monkeypatch.setattr(schedule, 'plan', plan)
    for expected in (1, 2, 3):
        result = step(runtime)
        assert result['status'] == 'deferred'
        assert global_state(led)['patient_scan']['turn'] == expected
    assert step(runtime)['status'] == 'progressed'
    assert turns == [0, 1, 2, 3]


def test_bookmark_preserves_lane_rotation_metadata_and_does_not_grow_artifacts(runtime, monkeypatch):
    led, _, _ = runtime
    seed(led, mid=1, pid=1, proof=False)
    patient_context_refresh_state._replace(led, patient_context_refresh_state.PROGRESS, 0, {'cursor': 6, 'units': 12, 'other': 'synthetic'}, {'extra': 'retained'})
    led.db.commit()
    timeout = led.db.execute('PRAGMA busy_timeout').fetchone()[0]
    for _ in range(3):
        assert step(runtime)['status'] == 'deferred'
        assert led.db.execute('PRAGMA busy_timeout').fetchone()[0] == timeout
    content, meta = patient_context_refresh_state._latest(led.db, patient_context_refresh_state.PROGRESS, 0)
    assert (content['cursor'], content['units'], content['other'], meta['extra']) == (6, 12, 'synthetic', 'retained')
    assert led.db.execute('SELECT COUNT(*) FROM artifacts WHERE kind=? AND project_id=0', (patient_context_refresh_state.PROGRESS,)).fetchone()[0] == 1
    assert not led.db.in_transaction


def test_malformed_bookmark_is_held_without_reset(runtime):
    led, _, _ = runtime
    seed(led, mid=1, pid=1)
    saved = {'cursor': 8, 'units': 14, 'patient_scan': {'version': False}}
    patient_context_refresh_state._replace(led, patient_context_refresh_state.PROGRESS, 0, saved, {})
    led.db.commit()
    assert step(runtime)['status'] == 'deferred'
    assert global_state(led) == saved


def test_partial_pass_never_reports_complete(runtime, monkeypatch):
    monkeypatch.setattr(refresh_selection, '_CANDIDATE_LIMIT', 8)
    led, _, _ = runtime
    for pid in range(1, 14):
        seed(led, mid=pid, pid=pid)
    checked = []
    original = patient_context_refresh_readiness._pending

    def pending(db, pid, cfg, **kwargs):
        snapshot, progress, _ = original(db, pid, cfg, **kwargs)
        snapshot['unfinished'] = False
        checked.append(pid)
        return snapshot, progress, {'A': False, 'B': False, 'C': False}

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    result = step(runtime)
    assert result['status'] == 'deferred' and result['reason'] == 'patient_context_scan_incomplete'
    assert 0 < result['scanned'] <= 8 and len(checked) < 13


def test_candidate_reader_keeps_borrowed_transaction_and_cancellation_handler(runtime):
    led, clock, _ = runtime
    seed(led, mid=1, pid=1)
    calls = []
    led.db.set_progress_handler(lambda: calls.append(True) or 0, 1)
    led.db.execute('BEGIN')
    try:
        with patient_context_refresh_sources._candidate_reader(led, clock.mono + 600) as reader:
            assert reader.db is not led.db and reader.db.in_transaction
            assert reader.db.execute('SELECT project_id FROM patients').fetchone()[0] == 1
            with pytest.raises(sqlite3.OperationalError):
                reader.db.execute('DELETE FROM patients')
        assert led.db.in_transaction
        before = len(calls)
        led.db.execute('SELECT 1').fetchone()
        assert len(calls) > before
        assert refresh.run_due(led, CFG, deadline=clock.mono+600, admit=lambda: True)['reason'] == 'transaction_active'
    finally:
        led.db.rollback()
        led.db.set_progress_handler(None, 0)


def test_saved_global_cas_detects_competing_owner(runtime):
    led, clock, _ = runtime
    expected = patient_context_refresh_state._latest(led.db, patient_context_refresh_state.PROGRESS, 0)
    other = {'cursor': 7, 'units': 3}
    patient_context_refresh_state._replace(led, patient_context_refresh_state.PROGRESS, 0, other, {})
    led.db.commit()
    assert refresh._advance_patient_scan(led, expected, schedule.advance_turn(None), clock.mono+600, lambda: True) is None
    assert global_state(led) == other


def test_reader_cancels_rows_and_keeps_complete_callback(runtime):
    led, clock, _ = runtime
    seed(led, mid=1, pid=1)
    with patient_context_refresh_sources._candidate_reader(led, clock.mono+600) as reader:
        cursor = reader.db.execute('SELECT project_id FROM patients')
        reader.db.scan_until = clock.mono
        with pytest.raises(patient_context_refresh_sources._ScanInterrupted):
            cursor.fetchone()
    callbacks = []
    def complete(pid):
        callbacks.append(pid)
        return False
    # Whole-patient work still honors the callback; a proven source scope does not need it.
    assert not patient_context_refresh_readiness._inference_ready(
        led, 1, CFG, deadline=clock.mono + 600, complete=complete)
    assert callbacks == [1]
    assert patient_context_refresh_readiness._inference_ready(
        led, 1, CFG, deadline=clock.mono + 600, complete=lambda pid: True)
    assert step(runtime, complete=complete)['status'] == 'progressed'
    assert callbacks == [1]


def test_source_edit_after_candidate_read_is_rejected_before_inference(runtime, monkeypatch):
    led, _, calls = runtime
    seed(led, mid=1, pid=1)
    original = patient_context_refresh_readiness._pending
    edited = []

    def pending(db, pid, cfg, **kwargs):
        outcome = original(db, pid, cfg, **kwargs)
        if not edited:
            led.db.execute('UPDATE messages SET content_hash=? WHERE message_id=1', ('f' * 64,))
            led.db.commit()
            edited.append(True)
        return outcome

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    assert step(runtime)['status'] == 'source_changed'
    assert calls == [] and document(led, patient_context_refresh_state.PROGRESS, pid=1) is None
    assert not led.db.in_transaction


def test_coverage_probe_is_small_and_requires_every_snapshot_patient(runtime):
    led, clock, _ = runtime
    for pid in (1, 2, 3):
        seed(led, mid=pid, pid=pid)
    with patient_context_refresh_sources._candidate_reader(led, clock.mono+600) as reader:
        queries = []
        reader.db.set_trace_callback(queries.append)
        assert not refresh._scan_covered(reader.db, {1, 2})
        assert refresh._scan_covered(reader.db, {1, 2, 3})
        assert len(queries) == 2
        assert all('LIMIT 1' in query and 'COUNT' not in query for query in queries)


def test_selection_reuses_the_pending_scan_read(runtime, monkeypatch):
    """One stored-scan read serves _pending's due check and the scope
    listing — a second identical read would be pure duplicate work."""
    led, _, _ = runtime
    seed(led, mid=1, pid=1)
    reads = []
    original = patient_context_refresh_sources._current_scans
    original_select = refresh._select_patient

    def counted(*args, **kwargs):
        reads.append(1)
        return original(*args, **kwargs)

    during = []
    def select(*args, **kwargs):
        start = len(reads)
        outcome = original_select(*args, **kwargs)
        during.append(len(reads) - start)
        return outcome

    monkeypatch.setattr(patient_context_refresh_sources, '_current_scans', counted)
    monkeypatch.setattr(refresh, '_select_patient', select)
    result = step(runtime)
    assert result['status'] == 'progressed'
    # Each _pending performs exactly one stored read; the scope listing
    # reuses it instead of running another identical _current_scans.
    assert during == [result['scan_reads']] >= [1]


def test_scan_stats_split_interrupts_from_ordinary_incompletion(runtime, monkeypatch):
    """CAS/contention interrupts are counted apart from a normal
    finite-slice 'incomplete' — same reason, distinguishable counters."""
    led, _, _ = runtime
    seed(led, mid=1, pid=1)
    monkeypatch.setattr(refresh_selection, '_advance_patient_scan', lambda *a, **k: None)
    result = step(runtime)
    assert result['status'] == 'deferred' and result['reason'] == 'patient_context_scan_incomplete'
    assert result['scan_interrupts'] == 1 and result['scan_reads'] == 0
    assert result['covered'] is False and result['waiting'] == 0


def test_scan_read_failure_counts_as_an_interrupt(runtime, monkeypatch):
    """SQLite/OS aborts end the scan early exactly like contention —
    they are 'interrupted', not a normal finite-slice 'incomplete'."""
    led, _, _ = runtime
    seed(led, mid=1, pid=1)

    def pending(db, pid, cfg, **kwargs):
        raise sqlite3.OperationalError('synthetic read failure')

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    result = step(runtime)
    assert result['status'] == 'deferred' and result['reason'] == 'patient_context_scan_incomplete'
    assert result['scan_interrupts'] == 1 and result['covered'] is False


def test_scan_bookmark_failure_counts_as_an_interrupt(runtime, monkeypatch):
    led, _, _ = runtime
    seed(led, mid=1, pid=1)

    def advance(*args, **kwargs):
        raise ValueError('patient_scan_bookmark_invalid')

    monkeypatch.setattr(refresh_selection, '_advance_patient_scan', advance)
    result = step(runtime)
    assert result['status'] == 'deferred'
    assert result['scan_interrupts'] == 1


def test_finite_slice_incompletion_is_not_an_interrupt(runtime, monkeypatch):
    monkeypatch.setattr(refresh_selection, '_CANDIDATE_LIMIT', 8)
    led, _, _ = runtime
    for pid in range(1, 14):
        seed(led, mid=pid, pid=pid)
    original = patient_context_refresh_readiness._pending

    def pending(db, pid, cfg, **kwargs):
        snapshot, progress, _ = original(db, pid, cfg, **kwargs)
        snapshot['unfinished'] = False
        return snapshot, progress, {'A': False, 'B': False, 'C': False}

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    result = step(runtime)
    assert result['status'] == 'deferred' and result['reason'] == 'patient_context_scan_incomplete'
    assert result['scan_interrupts'] == 0
    assert result['scanned'] > 0 and result['scan_reads'] <= result['scanned']


def _advance_observed(led, clock, *, deadline=None, admit=lambda: True, observed=None):
    expected = patient_context_refresh_state._latest(
        led.db, patient_context_refresh_state.PROGRESS, 0)
    out = {} if observed is None else observed
    result = refresh._advance_patient_scan(
        led, expected, schedule.advance_turn(None),
        clock.mono + 600 if deadline is None else deadline,
        admit, observed_out=out)
    return result, out


def test_advance_scan_refusal_classifies_each_denial(runtime, monkeypatch):
    import extract_llm
    led, clock, _ = runtime
    seed(led, mid=1, pid=1)

    _, out = _advance_observed(led, clock, deadline=clock.mono - 1)
    assert out['scan_refusal'] == 'deadline'

    _, out = _advance_observed(led, clock, admit=lambda: False)
    assert out['scan_refusal'] == 'admission'

    monkeypatch.setattr(extract_llm, '_writer_current', lambda full: False)
    _, out = _advance_observed(led, clock)
    assert out['scan_refusal'] == 'writer_generation'

    # The post-write recheck reports the same fixed writer reason.
    seq = iter([True, False])
    monkeypatch.setattr(extract_llm, '_writer_current', lambda full: next(seq, False))
    _, out = _advance_observed(led, clock)
    assert out['scan_refusal'] == 'writer_generation'


def test_advance_scan_refusal_bookmark_cas_on_stale_expected(runtime):
    led, clock, _ = runtime
    seed(led, mid=1, pid=1)
    expected = patient_context_refresh_state._latest(
        led.db, patient_context_refresh_state.PROGRESS, 0)
    content, meta = expected
    patient_context_refresh_state._replace(
        led, patient_context_refresh_state.PROGRESS, 0,
        {**content, 'cursor': 9}, meta)
    led.db.commit()
    observed = {}
    assert refresh._advance_patient_scan(
        led, expected, schedule.advance_turn(None), clock.mono + 600,
        lambda: True, observed_out=observed) is None
    assert observed['scan_refusal'] == 'bookmark_cas'
    assert global_state(led)['cursor'] == 9


def test_select_scan_refusal_distinguishes_interrupt_kinds(runtime, monkeypatch):
    led, _, _ = runtime
    seed(led, mid=1, pid=1)
    monkeypatch.setattr(refresh_selection, '_advance_patient_scan', lambda *a, **k: None)
    result = step(runtime)
    assert result['scan_refusal'] == 'scan_interrupted'
    assert result['scan_interrupts'] == 1


def test_select_scan_refusal_classifies_read_failures(runtime, monkeypatch):
    led, _, _ = runtime
    seed(led, mid=1, pid=1)

    def pending(db, pid, cfg, **kwargs):
        raise OSError('synthetic io failure')

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    result = step(runtime)
    assert result['scan_refusal'] == 'read_io'
    assert result['scan_interrupts'] == 1


def _slow_plan(monkeypatch, clock):
    """A candidate query that runs past its time limit: the clock moves while SQLite steps."""
    original = schedule.plan
    real_time = patient_context_refresh_state.time

    def ticking():
        clock.mono += 0.01
        return clock.mono

    def plan(db, state):
        monkeypatch.setattr(patient_context_refresh_state, 'time',
                            type(real_time)(time=real_time.time, monotonic=ticking))
        try:
            db.execute('WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c LIMIT 100000000) '
                       'SELECT count(*) FROM c').fetchone()
        finally:
            monkeypatch.setattr(patient_context_refresh_state, 'time', real_time)
        return original(db, state)

    monkeypatch.setattr(schedule, 'plan', plan)


def test_a_candidate_query_stopped_at_its_time_limit_is_an_incomplete_scan(runtime, monkeypatch):
    led, clock, _ = runtime
    seed(led, mid=1, pid=1)
    _slow_plan(monkeypatch, clock)
    result = step(runtime)
    assert result['status'] == 'deferred' and result['reason'] == 'patient_context_scan_incomplete'
    assert result['scan_refusal'] == 'scan_interrupted' and 'scan_sqlite_error' not in result
    assert result['scan_interrupts'] == 1
    # The cancelled query still used its turn.
    assert global_state(led)['patient_scan']['turn'] == 1


def test_an_interrupt_before_the_time_limit_stays_a_read_failure(runtime, monkeypatch):
    led, _, _ = runtime
    seed(led, mid=1, pid=1)
    original = schedule.plan

    def plan(db, state):
        db.set_progress_handler(lambda: 1, 1)
        return original(db, state)

    monkeypatch.setattr(schedule, 'plan', plan)
    result = step(runtime)
    assert result['status'] == 'deferred' and result['scan_interrupts'] == 1
    assert result['scan_refusal'] == 'read_sqlite' and result['scan_sqlite_error'] == 'SQLITE_INTERRUPT'


def test_a_busy_read_reports_its_sqlite_error_name(runtime, monkeypatch, tmp_path):
    led, _, _ = runtime
    seed(led, mid=1, pid=1)
    path = tmp_path / 'synthetic-busy.db'
    with closing(sqlite3.connect(path, isolation_level=None)) as holder, \
            closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as other:
        holder.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.OperationalError) as caught:
            other.execute('BEGIN IMMEDIATE')
        holder.rollback()
    busy = caught.value

    def pending(db, pid, cfg, **kwargs):
        raise busy

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    result = step(runtime)
    assert result['scan_refusal'] == 'scan_interrupted' and result['scan_sqlite_error'] == 'SQLITE_BUSY'


def test_a_read_failure_without_an_sqlite_name_is_unclassified(runtime, monkeypatch):
    led, _, _ = runtime
    seed(led, mid=1, pid=1)

    def pending(db, pid, cfg, **kwargs):
        raise sqlite3.OperationalError('synthetic read failure')

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    result = step(runtime)
    assert result['scan_refusal'] == 'read_sqlite' and result['scan_sqlite_error'] == 'unclassified'


def test_select_scan_refusal_classifies_bookmark_value_errors(runtime, monkeypatch):
    led, _, _ = runtime
    seed(led, mid=1, pid=1)

    def advance(*args, **kwargs):
        raise ValueError('patient_scan_source_invalid')

    monkeypatch.setattr(refresh_selection, '_advance_patient_scan', advance)
    result = step(runtime)
    assert result['scan_refusal'] == 'invalid_source'
    assert result['scan_interrupts'] == 1


@pytest.mark.parametrize('errorcode,refusal', [
    (sqlite3.SQLITE_INTERRUPT, 'read_sqlite'),
    (sqlite3.SQLITE_BUSY, 'scan_interrupted'),
    (sqlite3.SQLITE_LOCKED, 'scan_interrupted'),
    (sqlite3.SQLITE_CORRUPT, 'read_sqlite'),
])
def test_select_scan_refusal_separates_lock_waits_from_read_faults(runtime, monkeypatch, errorcode, refusal):
    """Lock waits are interrupted scans; other SQLite failures keep the read-fault reason."""
    led, _, _ = runtime
    seed(led, mid=1, pid=1)

    def plan(*args, **kwargs):
        exc = sqlite3.OperationalError('synthetic')
        exc.sqlite_errorcode = errorcode
        raise exc

    monkeypatch.setattr(schedule, 'plan', plan)
    result = step(runtime)
    assert result['scanned'] == 0
    assert result['scan_refusal'] == refusal
    assert result['scan_interrupts'] == 1


def test_select_scan_refusal_absent_on_finite_completion(runtime, monkeypatch):
    monkeypatch.setattr(refresh_selection, '_CANDIDATE_LIMIT', 8)
    led, _, _ = runtime
    for pid in range(1, 14):
        seed(led, mid=pid, pid=pid)
    original = patient_context_refresh_readiness._pending

    def pending(db, pid, cfg, **kwargs):
        snapshot, progress, _ = original(db, pid, cfg, **kwargs)
        snapshot['unfinished'] = False
        return snapshot, progress, {'A': False, 'B': False, 'C': False}

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    result = step(runtime)
    assert result['status'] == 'deferred'
    assert result['scan_interrupts'] == 0 and 'scan_refusal' not in result


def test_wait_counter_records_no_eligible_source_without_pending_read(runtime, monkeypatch):
    led, _, calls = runtime
    seed(led, mid=1, pid=1)
    monkeypatch.setattr(patient_context_refresh_readiness, '_eligible_source_keys', lambda *a, **k: ())
    result = step(runtime)
    assert result['wait_no_eligible_sources'] == result['scanned'] == 1
    assert result['scan_reads'] == 0 and not calls
    assert result['wait_no_due_lane'] == result['wait_readiness_unverified'] == 0


@pytest.mark.parametrize('refusal', ['no_due_lane', 'readiness_unverified', 'dependency_incomplete'])
def test_wait_counters_follow_existing_branches_and_can_overlap(runtime, monkeypatch, refusal):
    led, _, calls = runtime
    seed(led, mid=1, pid=1)
    original = patient_context_refresh_readiness._pending

    def pending(*args, **kwargs):
        snapshot, progress, _ = original(*args, **kwargs)
        snapshot['unfinished'] = True
        if refusal == 'dependency_incomplete':
            snapshot['dependencies']['complete'] = False
        return snapshot, progress, {'A': False, 'B': refusal != 'no_due_lane', 'C': False}

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    monkeypatch.setattr(patient_context_refresh_readiness, '_observe_readiness',
                        lambda *a, **k: (False, None, None))
    result = step(runtime)
    assert result['status'] == 'deferred' and not calls
    assert result['wait_' + refusal] == 1
    assert result['wait_no_eligible_sources'] == result['wait_generation_quota'] == 0
    if refusal == 'dependency_incomplete':
        assert result['wait_readiness_unverified'] == 1
        assert result['waiting'] == 1  # Branch hits overlap; they are not a partition.


def test_wait_counter_records_generation_quota_without_inference(runtime, monkeypatch):
    led, _, calls = runtime
    seed(led, body='', proof=False)
    monkeypatch.setattr(refresh_selection, '_generation_plan', lambda *a, **k: {
        'needed': True, 'input_key': 'a' * 64, 'catchup': False})
    monkeypatch.setattr(refresh.context_quota, 'inspect', lambda *a, **k: {'allowed': False})
    result = step(runtime)
    assert result['status'] == 'deferred' and result['wait_generation_quota'] == 1
    assert result['wait_readiness_unverified'] == 0 and not calls


def _plan_stub(monkeypatch):
    monkeypatch.setattr(refresh_selection, '_generation_plan', lambda *a, **k: {
        'needed': True, 'input_key': 'a' * 64, 'catchup': False})


def test_generation_quota_reason_and_records_reach_the_pass_result(runtime, monkeypatch):
    led, _, calls = runtime
    seed(led, body='', proof=False)
    _plan_stub(monkeypatch)
    monkeypatch.setattr(refresh.context_quota, 'inspect', lambda *a, **k: {
        'allowed': False, 'reason': 'patient_context_generation_unverified', 'unverified_records': 3})
    result = step(runtime)
    assert result['wait_generation_quota'] == 1 and not calls
    assert result['generation_reason'] == 'patient_context_generation_unverified'
    assert result['unverified_records'] == 3


def test_unreadable_generation_record_error_is_reported_with_its_reason(runtime, monkeypatch):
    led, _, calls = runtime
    seed(led, body='', proof=False)

    def unreadable(*args, **kwargs):
        raise ValueError('patient_context_generation_unverified')

    monkeypatch.setattr(refresh_selection, '_generation_plan', unreadable)
    result = step(runtime)
    assert result['wait_generation_quota'] == 1 and not calls
    assert result['generation_reason'] == 'patient_context_generation_unverified'


def test_unverified_reason_outranks_another_patients_quota_reason():
    out = {}
    refresh._note_generation_denial(out, {'reason': 'patient_context_generation_interval', 'unverified_records': 0})
    refresh._note_generation_denial(out, {'reason': 'patient_context_generation_unverified', 'unverified_records': 3})
    refresh._note_generation_denial(out, {'reason': 'patient_context_generation_interval', 'unverified_records': 9})
    assert out == {'generation_reason': 'patient_context_generation_unverified', 'unverified_records': 3}
    refresh._note_generation_denial(out, {'reason': 'patient_context_generation_unverified', 'unverified_records': 5})
    assert out['unverified_records'] == 5
    refresh._note_generation_denial(out, {'allowed': False})
    assert out['generation_reason'] == 'patient_context_generation_unverified'


def test_generation_reason_is_rolled_back_with_the_skipped_patient(runtime, monkeypatch):
    led, _, calls = runtime
    seed(led, body='', proof=False)
    _plan_stub(monkeypatch)
    monkeypatch.setattr(refresh.context_quota, 'inspect', lambda *a, **k: {
        'allowed': False, 'reason': 'patient_context_generation_unverified', 'unverified_records': 3})

    def broken(*args, **kwargs):
        raise ValueError('patient_context_synthetic_unreadable')

    original = patient_context_refresh_readiness._pending

    def pending(*args, **kwargs):
        snapshot, progress, due = original(*args, **kwargs)
        snapshot['unfinished'] = True
        # A stays due so the quota denies it; B stays due so the pass goes on to readiness.
        return snapshot, progress, {'A': True, 'B': True, 'C': False}

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    monkeypatch.setattr(patient_context_refresh_readiness, '_observe_readiness', broken)
    result = step(runtime)
    assert result['wait_generation_quota'] == 0 and not calls
    assert 'generation_reason' not in result and 'unverified_records' not in result


def test_a_full_rotation_with_nothing_due_backs_off(runtime, monkeypatch):
    """Every patient checked, none due: the pass says so with its own reason and the pacing waits a minute."""
    import cloud_backlog_codes
    led, _, _ = runtime
    for pid in range(1, 4):
        seed(led, mid=pid, pid=pid)
    original = patient_context_refresh_readiness._pending

    def pending(*args, **kwargs):
        snapshot, progress, due = original(*args, **kwargs)
        snapshot['unfinished'] = False
        return snapshot, progress, dict.fromkeys(due, False)

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    monkeypatch.setattr(patient_context_refresh_readiness, '_observe_readiness',
                        lambda *a, **k: (True, None, None))
    result = step(runtime)
    assert (result['status'], result['reason']) == ('complete', refresh.NOTHING_DUE_REASON), result
    assert result['scanned'] == 3 and result['covered'] and not result['waiting']
    assert cloud_backlog_codes._context_retry_delay(result) == 60
    assert cloud_backlog_codes._context_pass_observation(result)['reason'] == refresh.NOTHING_DUE_REASON


def test_a_partial_slice_with_nothing_due_does_not_back_off(runtime, monkeypatch):
    """Nine patients, 8 candidate slots, none due: unvisited patients may be due, so the next slice is not delayed.

    The fair turn re-yields already-checked patients within one pass, so 2 of the 8
    candidate slots are spent on repeats and 6 patients are scanned."""
    import cloud_backlog_codes
    monkeypatch.setattr(refresh_selection, '_CANDIDATE_LIMIT', 8)
    led, _, _ = runtime
    posted_at = '2026-09-19T00:00:00+09:00'
    for pid in range(1, 10):
        seed(led, mid=pid, pid=pid, posted_at=posted_at)
    original = patient_context_refresh_readiness._pending

    def pending(*args, **kwargs):
        snapshot, progress, due = original(*args, **kwargs)
        snapshot['unfinished'] = False
        return snapshot, progress, dict.fromkeys(due, False)

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    monkeypatch.setattr(patient_context_refresh_readiness, '_observe_readiness',
                        lambda *a, **k: (True, None, None))
    result = step(runtime)
    assert (result['status'], result['reason']) == ('deferred', 'patient_context_scan_incomplete'), result
    assert result['scanned'] == 6 and not result['covered'] and not result['waiting']
    assert cloud_backlog_codes._context_retry_delay(result) == 5


def test_extraction_waiting_patients_do_not_hide_a_progressable_patient(runtime, monkeypatch):
    led, _, _ = runtime
    for pid in range(1, 22):
        seed(led, mid=pid, pid=pid)
    original = patient_context_refresh_readiness._eligible_source_keys

    def eligible(reader, pid, cfg, snapshot, **kwargs):
        if pid < 21:
            return ()
        return original(reader, pid, cfg, snapshot, **kwargs)

    monkeypatch.setattr(patient_context_refresh_readiness, '_eligible_source_keys', eligible)
    result = step(runtime)
    assert result['status'] == 'progressed', result
    assert result['wait_no_eligible_sources'] == 20


@pytest.mark.parametrize('blocked', [set(range(1, 7)), set(), {1, 3, 5}])
def test_waiting_prefix_reaches_seventh_patient_in_one_pass(runtime, monkeypatch, blocked):
    led, _, calls = runtime
    for pid in range(1, 8):
        seed(led, mid=pid, pid=pid, proof=pid not in blocked)
    original = patient_context_refresh_readiness._pending

    def pending(db, pid, cfg, **kwargs):
        snapshot, progress, due = original(db, pid, cfg, **kwargs)
        if pid < 7:
            snapshot['unfinished'] = True
            due = dict.fromkeys(due, False)
        return snapshot, progress, due

    monkeypatch.setattr(patient_context_refresh_readiness, '_pending', pending)
    result = step(runtime)
    assert result['status'] == 'progressed', result
    assert document(led, patient_context_refresh_state.PROGRESS, pid=7)['last_attempt_unit'] == 1
    assert result['wait_no_eligible_sources'] == len(blocked)
    assert result['wait_no_due_lane'] == 6 - len(blocked)
    assert len(calls) == 1


def test_default_scan_budget_resumes_after_repeated_fair_turns(runtime):
    import cloud_backlog_codes
    led, _, calls = runtime
    for pid in range(1, 50):
        seed(led, mid=pid, pid=pid, proof=pid == 49)
    # Activity and ID order coincide. Sixteen of the 64 turns revisit patients.
    first = step(runtime)
    assert not calls and not first['covered'] and not first['scan_interrupts']
    record = cloud_backlog_codes._context_pass_observation(first)
    assert record['scanned'] == record['wait_no_eligible_sources'] == 48
    assert global_state(led)['patient_scan']['fair_after'] == 16
    second = step(runtime)
    assert second['status'] == 'progressed' and second['scanned'] == 1
    assert document(led, patient_context_refresh_state.PROGRESS, pid=49)['last_attempt_unit'] == 1

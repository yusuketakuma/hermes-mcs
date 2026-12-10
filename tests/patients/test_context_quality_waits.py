"""Synthetic waits of unsettled overview checks and of quality claims a busy lock left unreleased."""
import json
import os
import time
from types import SimpleNamespace

import pytest

import patient_context_quality_controller
import patient_context_quality_receipts as receipts
import patient_context_refresh_readiness as readiness
import patient_context_refresh_save as save
import patient_context_refresh_sources as sources
import patient_context_refresh_state as state
from anthropic_context_testkit import CFG, cloud, runtime, step
from extract_testkit import _ledger
from test_patient_context_refresh import document, seed, stamp

pytestmark = pytest.mark.usefixtures('audit_before_overview')

__all__ = ["runtime", "cloud"]


def _overview_with_verdict(runtime, monkeypatch, verdict):
    """Publish one synthetic overview, then make its check answer ``verdict``; returns the call log and the plan.

    ``plan[0]`` is what the next check does: a verdict, an exception to raise, or ``None`` to run the
    real check. The clock starts at a fixed night hour, so the hour of the fixture never matters."""
    led, clock, _ = runtime
    clock.wall = stamp('2026-10-18T01:00:00')
    seed(led, body='本人の生活環境: 完全合成の居住記録。')
    for _ in range(8):
        step(runtime)
        if document(led):
            break
    assert document(led)
    calls, plan = [], [verdict]
    original = patient_context_quality_controller._quality_step

    def quality_step(*args, **kwargs):
        if plan[0] is None:
            return original(*args, **kwargs)
        calls.append(plan[0])
        if isinstance(plan[0], Exception):
            raise plan[0]
        return plan[0], None

    monkeypatch.setattr(patient_context_quality_controller, '_quality_step', quality_step)
    result = step(runtime)
    assert result['reason'] == 'summary_quality_' + verdict and calls == [verdict]
    return calls, plan


def _advance(runtime, seconds):
    _, clock, _ = runtime
    clock.wall += seconds
    clock.mono += seconds


def _progress(led):
    return document(led, state.PROGRESS)


def _past_wait(runtime):
    led, clock, _ = runtime
    progress = _progress(led)
    _advance(runtime, max(progress['next_try'], progress.get('quality_wait_until') or 0) - clock.wall + 1)


def test_a_failed_overview_check_is_not_asked_again_on_the_same_input(runtime, cloud, monkeypatch):
    led, clock, _ = runtime
    calls, _ = _overview_with_verdict(runtime, monkeypatch, 'failed')
    progress = _progress(led)
    assert progress['quality_state'] == 'failed' and progress['quality_hold_key']
    assert progress['quality_wait_until'] is None
    for seconds in (61, 600, 1200, 3600):
        _advance(runtime, seconds)
        for _ in range(3):
            assert step(runtime).get('reason') != 'summary_quality_failed'
    assert calls == ['failed']
    # The verdict's input changes (here the workday the facts are read on): asked again at once.
    _advance(runtime, stamp('2026-10-19T00:30:00') - clock.wall)
    assert step(runtime)['reason'] == 'summary_quality_failed' and calls == ['failed'] * 2


@pytest.mark.parametrize('verdict', ['failed', 'held'])
def test_the_wait_never_reaches_the_progress_a_unit_saves(runtime, cloud, monkeypatch, verdict):
    led, _, _ = runtime
    _overview_with_verdict(runtime, monkeypatch, verdict)
    stored = _progress(led)
    if verdict == 'held':
        # A later wait than the plain retry time, as after a repeated verdict.
        stored['quality_wait_until'] = stored['next_try'] + 600
        with led.db:
            state._replace(led, state.PROGRESS, 1, stored, {})
    seen, original = [], readiness._pending

    def pending(*args, **kwargs):
        result = original(*args, **kwargs)
        seen.append(result[1:])
        return result

    monkeypatch.setattr(readiness, '_pending', pending)
    _advance(runtime, 61)
    assert step(runtime).get('reason') != 'summary_quality_' + verdict
    # Lane A waits, and the row another lane of this patient would save is the stored one.
    assert seen and all(not lanes['A'] and progress == stored for progress, lanes in seen)


def test_a_failed_overview_check_runs_again_when_a_source_is_added(runtime, cloud, monkeypatch):
    led, _, _ = runtime
    calls, _ = _overview_with_verdict(runtime, monkeypatch, 'failed')
    _advance(runtime, 61)
    assert step(runtime).get('reason') != 'summary_quality_failed' and calls == ['failed']
    seed(led, mid=2, body='本人の生活環境: 完全合成の二件目の記録。')
    for _ in range(12):
        if step(runtime).get('reason') == 'summary_quality_failed':
            break
    assert calls == ['failed'] * 2


def test_a_held_overview_check_waits_longer_each_time_on_the_same_input(runtime, cloud, monkeypatch):
    led, _, _ = runtime
    calls, _ = _overview_with_verdict(runtime, monkeypatch, 'held')
    for expected in (60, 120, 240):
        progress = _progress(led)
        assert progress['quality_state'] == 'held'
        assert progress['quality_wait_until'] - progress['last_attempt'] == pytest.approx(expected)
        # Not before the wait: the plain retry time alone would have released it after 60 s.
        _advance(runtime, 61)
        if expected > 61:
            assert step(runtime).get('reason') != 'summary_quality_held'
        _past_wait(runtime)
        count = len(calls)
        assert step(runtime)['reason'] == 'summary_quality_held' and len(calls) == count + 1


def test_an_unrelated_deferral_keeps_the_doubling(runtime, cloud, monkeypatch):
    led, _, _ = runtime
    calls, plan = _overview_with_verdict(runtime, monkeypatch, 'held')
    _past_wait(runtime)
    assert step(runtime)['reason'] == 'summary_quality_held'
    key = _progress(led)['quality_hold_key']
    assert _progress(led)['quality_repeats'] == 1
    plan[0] = state.Deferred('patient_summary_quality_lock')
    _past_wait(runtime)
    assert step(runtime)['reason'] == 'summary_quality_unavailable:patient_summary_quality_lock'
    progress = _progress(led)
    assert progress['quality_state'] == 'held'
    assert progress['quality_hold_key'] == key and progress['quality_repeats'] == 1
    plan[0] = 'held'
    _past_wait(runtime)
    assert step(runtime)['reason'] == 'summary_quality_held'
    progress = _progress(led)
    assert progress['quality_repeats'] == 2
    assert progress['quality_wait_until'] - progress['last_attempt'] == pytest.approx(240)
    assert calls[:2] == ['held', 'held'] and isinstance(calls[2], state.Deferred) and calls[3:] == ['held']


def test_the_wait_doubles_up_to_three_hours_and_restarts_on_another_input(monkeypatch):
    monkeypatch.setattr(state, 'time', SimpleNamespace(time=lambda: 1000.0))
    u = SimpleNamespace(progress={}, summary_quality_key='k' * 64, now=1000.0)
    waits = []
    for _ in range(10):
        save._save_summary_quality_wait(u, 'held', 60)
        waits.append(u.progress['quality_wait_until'] - u.now)
    assert waits == [60, 120, 240, 480, 960, 1920, 3840, 7680, 3 * 3600, 3 * 3600]
    assert state.SUMMARY_QUALITY_WAIT_MAX_S == 3 * 3600
    # A deferral that is no verdict keeps the binding and its count.
    before = dict(u.progress)
    save._save_summary_quality_wait(u, 'unavailable', 60)
    save._save_summary_quality_wait(u, 'deferred', 60)
    assert u.progress == before
    u.summary_quality_key = 'j' * 64
    save._save_summary_quality_wait(u, 'held', 60)
    assert u.progress['quality_repeats'] == 0 and u.progress['quality_wait_until'] == u.now + 60
    save._save_summary_quality_wait(u, 'failed', 60)
    assert u.progress['quality_wait_until'] is None
    # A verdict whose input could not be read binds nothing.
    u.summary_quality_key = None
    save._save_summary_quality_wait(u, 'held', 60)
    assert not {'quality_hold_key', 'quality_repeats', 'quality_wait_until'} & set(u.progress)


def test_a_check_longer_than_the_wait_still_waits_after_its_save(runtime, cloud, monkeypatch):
    led, clock, _ = runtime
    calls, _ = _overview_with_verdict(runtime, monkeypatch, 'held')
    _past_wait(runtime)
    answer = patient_context_quality_controller._quality_step

    def slow_step(*args, **kwargs):
        clock.wall += 300
        return answer(*args, **kwargs)

    monkeypatch.setattr(patient_context_quality_controller, '_quality_step', slow_step)
    assert step(runtime)['reason'] == 'summary_quality_held' and len(calls) == 2
    progress = _progress(led)
    # The second verdict waits 120 s from its save; counted from the unit's start it would be over.
    assert progress['quality_wait_until'] - progress['last_attempt'] == pytest.approx(420)
    _advance(runtime, progress['quality_wait_until'] - clock.wall - 10)
    assert step(runtime).get('reason') != 'summary_quality_held' and len(calls) == 2
    _past_wait(runtime)
    assert step(runtime)['reason'] == 'summary_quality_held' and len(calls) == 3


def test_the_save_reads_nothing_for_the_wait_inside_its_transaction(runtime, cloud, monkeypatch):
    led, _, _ = runtime
    inside, seen = [], []
    records = save._save_records

    def save_records(u):
        # Only the save of a deferred overview: a saved one reads its scans for its own proof, and a
        # source audit's hold reads its source's scan.
        assert led.db.in_transaction
        inside.append(u.lane == 'A' and u.deferred_reason is not None)
        try:
            return records(u)
        finally:
            inside.pop()

    for name in ('_current_scans', '_summary_quality_state_key'):
        def spy(*args, _original=getattr(sources, name), _name=name, **kwargs):
            seen.append((_name, any(inside)))
            return _original(*args, **kwargs)
        monkeypatch.setattr(sources, name, spy)
    monkeypatch.setattr(save, '_save_records', save_records)
    _overview_with_verdict(runtime, monkeypatch, 'failed')
    assert _progress(led)['quality_hold_key']
    assert ('_summary_quality_state_key', False) in seen
    assert not [entry for entry in seen if entry[1]]


def test_a_passing_check_drops_the_wait(runtime, cloud, monkeypatch):
    led, _, _ = runtime
    _, plan = _overview_with_verdict(runtime, monkeypatch, 'unknown')
    assert _progress(led)['quality_hold_key']
    plan[0] = None
    _advance(runtime, 61)
    for _ in range(30):
        if 'quality_state' not in _progress(led):
            break
        step(runtime)
    progress = _progress(led)
    assert not {'quality_state', 'quality_hold_key', 'quality_repeats', 'quality_wait_until'} & set(progress)


def test_the_wait_applies_only_to_the_input_it_was_given_on():
    snapshot = {'source_sig': 's' * 64, 'sources': []}
    overview = ({'summary': [{'text': '合成', 'fact_ids': ['f']}]}, {'published': False})
    now = state.time.time()
    workday = state.workday_window(now)[0]

    def bound(verdict, **extra):
        key = sources._summary_quality_state_key(CFG, snapshot, {}, overview, verdict, workday)
        return {'quality_state': verdict, 'quality_hold_key': key, 'next_try': now - 1, **extra}

    failed = bound('failed', quality_wait_until=None)
    assert readiness._summary_quality_wait(failed, CFG, snapshot, {}, overview, now)['_quality_held'] is True
    assert not readiness._ready(readiness._summary_quality_wait(failed, CFG, snapshot, {}, overview, now), now)
    changed = ({**overview[0], 'summary': []}, overview[1])
    assert readiness._summary_quality_wait(failed, CFG, snapshot, {}, changed, now) == failed
    assert readiness._summary_quality_wait(failed, CFG, {**snapshot, 'source_sig': 't' * 64}, {}, overview, now) == failed
    assert readiness._summary_quality_wait(failed, {**CFG, 'synthetic': 1}, snapshot, {}, overview, now) == failed
    assert readiness._summary_quality_wait(failed, CFG, snapshot, {}, overview, None) == failed

    held = bound('held', quality_wait_until=now + 500)
    assert readiness._summary_quality_wait(held, CFG, snapshot, {}, overview, now)['next_try'] == now + 500
    assert readiness._summary_quality_wait(held, CFG, snapshot, {}, changed, now)['next_try'] == now - 1
    # A row saved before the key existed waits by its retry time alone.
    legacy = {'quality_state': 'failed', 'next_try': now - 1}
    assert readiness._summary_quality_wait(legacy, CFG, snapshot, {}, overview, now) == legacy


def _claims(led):
    return led.db.execute("SELECT project_id,payload FROM fetch_jobs WHERE kind=? ORDER BY project_id",
                          (state.QUALITY_CLAIM,)).fetchall()


def test_a_claim_left_by_a_busy_lock_is_released_by_the_next_claim(tmp_path, monkeypatch):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        led.ensure_patient(2)
        monkeypatch.setattr(receipts, '_unreleased', [])
        monkeypatch.setattr(state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
        claim = receipts._quality_claim(led, 1, '1' * 64, time.monotonic() + 60, lambda *_: True)
        assert claim is not None
        with monkeypatch.context() as busy:
            busy.setattr(receipts, '_acquire', lambda *_a, **_k: None)
            receipts._quality_release(led, 1, '1' * 64, claim)
        # The lease still stands, but this process remembers it.
        assert [row[0] for row in _claims(led)] == [1] and len(receipts._unreleased) == 1
        writes = []

        def current(*args):
            writes.append(args)
            return True

        other = receipts._quality_claim(led, 2, '2' * 64, time.monotonic() + 60, current)
        assert other is not None
        # The release is one of the claim's own writes, counted by its fence.
        assert writes[-1] == (2,)
        assert [(pid, json.loads(payload)['input_key']) for pid, payload in _claims(led)] == [(2, '2' * 64)]
        assert receipts._unreleased == []
        # The same patient can be claimed again at once instead of waiting for the lease to end.
        receipts._quality_release(led, 2, '2' * 64, other)
        assert receipts._quality_claim(led, 1, '1' * 64, time.monotonic() + 60, lambda *_: True) is not None
    finally:
        led.close()


def test_a_claim_left_by_a_busy_lock_is_released_by_the_next_release(tmp_path, monkeypatch):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        led.ensure_patient(2)
        monkeypatch.setattr(receipts, '_unreleased', [])
        monkeypatch.setattr(state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
        first = receipts._quality_claim(led, 1, '1' * 64, time.monotonic() + 60, lambda *_: True)
        second = receipts._quality_claim(led, 2, '2' * 64, time.monotonic() + 60, lambda *_: True)
        led.db.execute('BEGIN')
        receipts._quality_release(led, 1, '1' * 64, first)   # a caller's open transaction: left for later
        led.db.rollback()
        assert len(_claims(led)) == 2 and len(receipts._unreleased) == 1
        receipts._quality_release(led, 2, '2' * 64, second)
        assert _claims(led) == [] and receipts._unreleased == []
    finally:
        led.close()


def test_a_release_refused_by_a_busy_database_is_left_for_the_next_release(tmp_path, monkeypatch):
    """Reproduction: a busy BEGIN IMMEDIATE in the release replaced the unit's committed result."""
    import sqlite3
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        led.ensure_patient(2)
        monkeypatch.setattr(receipts, '_unreleased', [])
        monkeypatch.setattr(state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
        first = receipts._quality_claim(led, 1, '1' * 64, time.monotonic() + 60, lambda *_: True)
        second = receipts._quality_claim(led, 2, '2' * 64, time.monotonic() + 60, lambda *_: True)
        path = led.db.execute('PRAGMA database_list').fetchone()[2]
        writer = sqlite3.connect(path, isolation_level=None)
        try:
            writer.execute('BEGIN IMMEDIATE')
            led.db.execute('PRAGMA busy_timeout=1')
            receipts._quality_release(led, 1, '1' * 64, first)   # must not raise
        finally:
            writer.rollback()
            writer.close()
        assert len(_claims(led)) == 2 and len(receipts._unreleased) == 1
        receipts._quality_release(led, 2, '2' * 64, second)
        assert _claims(led) == [] and receipts._unreleased == []
    finally:
        led.close()


def test_an_unreleased_claim_another_owner_now_holds_is_left_alone(tmp_path, monkeypatch):
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        led.ensure_patient(2)
        monkeypatch.setattr(receipts, '_unreleased', [])
        monkeypatch.setattr(state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
        claim = receipts._quality_claim(led, 1, '1' * 64, time.monotonic() + 60, lambda *_: True)
        with monkeypatch.context() as busy:
            busy.setattr(receipts, '_acquire', lambda *_a, **_k: None)
            receipts._quality_release(led, 1, '1' * 64, claim)
        # The lease was taken over (e.g. after it ended): only the token that owns it may delete it.
        foreign = json.dumps({'token': 'f' * 32, 'input_key': '1' * 64})
        with led.db:
            led.db.execute('UPDATE fetch_jobs SET payload=? WHERE kind=? AND project_id=1',
                           (foreign, state.QUALITY_CLAIM))
        assert receipts._quality_claim(led, 2, '2' * 64, time.monotonic() + 60, lambda *_: True) is not None
        assert [row[0] for row in _claims(led)] == [1, 2]
    finally:
        led.close()

def test_a_repeated_source_quality_deferral_waits_longer_on_the_same_input(monkeypatch):
    written = []
    monkeypatch.setattr(sources, '_source_quality_state_key', lambda *args, **kwargs: 'source-key')
    monkeypatch.setattr(sources, '_current_scans', lambda *args, **kwargs: {})
    monkeypatch.setattr(state, '_replace', lambda ledger, kind, pid, content, meta, mid=None: written.append(content) or 1)
    source = {'message_id': 1}
    saved = {'complete': True, '_chunks_sig': 'chunks'}

    def call(row, now):
        u = SimpleNamespace(ledger=SimpleNamespace(db=None), cfg={}, pid=1, saved=row, source=source,
                            snapshot={'route': {}}, deferred_reason='source_quality_deferred',
                            source_quality_unknown_held=False, source_quality_reask_at=None,
                            now=now, meta={}, rescan=False)
        save._save_audit_hold(u)
        return written[-1]

    first = call(saved, 1000.0)
    assert first['quality_repeats'] == 0 and first['next_try'] - 1000.0 == 60
    second = call({**first, '_chunks_sig': 'chunks'}, 1060.0)
    assert second['quality_repeats'] == 1 and second['next_try'] - 1060.0 == 120
    third = call({**second, '_chunks_sig': 'chunks'}, 1180.0)
    assert third['quality_repeats'] == 2 and third['next_try'] - 1180.0 == 240
    changed = call({**third, '_chunks_sig': 'chunks', 'quality_hold_key': 'other'}, 1420.0)
    assert changed['quality_repeats'] == 0 and changed['next_try'] - 1420.0 == 60

    u = SimpleNamespace(ledger=SimpleNamespace(db=None), cfg={}, pid=1,
                        saved={**third, '_chunks_sig': 'chunks'}, source=source,
                        snapshot={'route': {}}, deferred_reason='source_quality_pending',
                        source_quality_unknown_held=False, source_quality_reask_at=None,
                        now=1500.0, meta={}, rescan=False)
    save._save_audit_hold(u)
    assert written[-1]['quality_repeats'] == 0 and written[-1]['next_try'] == 1500.0

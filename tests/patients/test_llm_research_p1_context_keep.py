"""Synthetic acceptance of the run-lock wait after a finished context inference (p1)."""

import patient_context_refresh_state
import json
import os
import sqlite3

import pytest

import inference_version as inference
import patient_context_refresh as context_refresh
import writer_lock
from test_patient_context_refresh import document, runtime, seed, step

__all__ = ["runtime"]   # the shared fixture is used by name below


TWO_CHUNKS = '合成記録の第一の区間。' * 240 + '\n' + '合成記録の第二の区間。' * 240


def contended_lock(monkeypatch, clock, *, grant_after, on_try=None):
    """Return the try list of a lock stub that yields None for the first tries."""
    tries = []
    def acquire():
        tries.append(1)
        if on_try is not None:
            on_try(len(tries))
        return os.open(os.devnull, os.O_RDONLY) if len(tries) > grant_after else None
    def sleep(seconds):
        clock.mono += seconds
        clock.wall += seconds
    monkeypatch.setattr(patient_context_refresh_state, 'acquire_run_lock', acquire)
    monkeypatch.setattr(patient_context_refresh_state.time, 'sleep', sleep, raising=False)
    return tries


@pytest.fixture
def other(runtime):
    led, _, _ = runtime
    conn = sqlite3.connect(led.db.execute('PRAGMA database_list').fetchone()[2])
    yield conn
    conn.close()


def test_source_edit_during_lock_wait_is_not_published(runtime, monkeypatch, other):
    led, clock, calls = runtime
    seed(led)
    def edit(n):
        if n == 3:
            other.execute("UPDATE messages SET content_hash='edited-while-waiting' WHERE message_id=1")
            other.commit()
    contended_lock(monkeypatch, clock, grant_after=3, on_try=edit)
    assert step(runtime)['status'] == 'source_changed'
    assert document(led) is None and len(calls) == 1


def test_scan_row_inserted_during_lock_wait_is_not_published(runtime, monkeypatch, other):
    led, clock, calls = runtime
    seed(led)
    def insert(n):
        if n == 3:
            other.execute('INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) '
                          "VALUES (?,1,1,'{}','',?,0)",
                          (patient_context_refresh_state.SCAN, json.dumps({inference.VERSION_KEY: inference.CURRENT_VERSION})))
            other.commit()
    contended_lock(monkeypatch, clock, grant_after=3, on_try=insert)
    assert step(runtime)['status'] == 'source_changed'
    assert document(led) is None and len(calls) == 1


def test_context_published_by_another_process_during_lock_wait_is_not_overwritten(
        runtime, monkeypatch, other):
    """A second lane-3 process that selected the same patient and saved
    first moves the KIND/PROGRESS version; our stale inputs must not
    overwrite its result even though source and scans are unchanged."""
    led, clock, calls = runtime
    seed(led)
    def publish(n):
        if n == 3:
            other.execute('INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) '
                          "VALUES (?,1,NULL,'{\"version\": 1}','',?,0)",
                          (patient_context_refresh_state.KIND, json.dumps({inference.VERSION_KEY: inference.CURRENT_VERSION})))
            other.commit()
    contended_lock(monkeypatch, clock, grant_after=3, on_try=publish)
    assert step(runtime)['status'] == 'source_changed'
    assert len(calls) == 1
    rows = led.db.execute('SELECT content FROM artifacts WHERE kind=? AND project_id=1',
                          (patient_context_refresh_state.KIND,)).fetchall()
    assert [r[0] for r in rows] == ['{"version": 1}']


def test_withdrawn_admission_stops_the_wait_at_the_next_check(runtime, monkeypatch):
    led, clock, _ = runtime
    seed(led)
    withdrawn = []
    tries = contended_lock(monkeypatch, clock, grant_after=999,
                           on_try=lambda n: withdrawn.append(1) if n == 3 else None)
    started = clock.mono
    result = step(runtime, admit=lambda: not withdrawn)
    assert result == {'status': 'deferred', 'done': 0, 'reason': 'run_lock', 'lock_wait_s': 1,
                      'work_ms': 0}
    # The withdrawal is seen at the check one second into the wait (step adds a second of its own).
    assert round(clock.mono - started - 1, 6) == 1.0
    # The lock is tried at the shared interval; the admission is asked once a second.
    assert 3 < len(tries) <= 2 + 1 / writer_lock.RUN_LOCK_POLL_S and document(led) is None
    # An admission already withdrawn when the wait starts ends it before the first sleep.
    del tries[:]
    assert step(runtime, admit=lambda: not tries)['lock_wait_s'] == 0 and len(tries) == 2


def test_run_lock_is_first_requested_after_inference(runtime, monkeypatch):
    led, clock, _ = runtime
    seed(led)
    events = []
    chat = context_refresh.local_llm.admitted_chat
    monkeypatch.setattr(context_refresh.local_llm, 'admitted_chat',
                        lambda *a, **k: (events.append('chat'), chat(*a, **k))[1])
    contended_lock(monkeypatch, clock, grant_after=0, on_try=lambda n: events.append('lock'))
    assert step(runtime)['status'] == 'progressed'
    assert events[0] == 'chat' and 'lock' in events and 'lock' not in events[:events.index('chat') + 1]


def test_lock_wait_stays_inside_the_unit_deadline(runtime, monkeypatch):
    led, clock, _ = runtime
    seed(led)
    chat = context_refresh.local_llm.admitted_chat
    def slow(*a, **k):
        clock.mono += 580
        return chat(*a, **k)
    monkeypatch.setattr(context_refresh.local_llm, 'admitted_chat', slow)
    contended_lock(monkeypatch, clock, grant_after=99)
    before = clock.mono + 580
    result = step(runtime, seconds=600)
    assert result['status'] == 'deferred' and result['reason'] == 'run_lock'
    # the deadline, not the 60 s cap, ended the wait
    assert clock.mono - 1 - before <= 20 and result['lock_wait_s'] == 20 - patient_context_refresh_state.COMMIT_MARGIN
    assert document(led) is None


def test_lane_b_cursor_survives_short_contention(runtime, monkeypatch):
    led, clock, calls = runtime
    seed(led, body=TWO_CHUNKS)
    del calls[:]
    contended_lock(monkeypatch, clock, grant_after=12)
    result = step(runtime)
    assert result['status'] == 'progressed' and result['lane'] == 'B'
    assert result['lock_wait_s'] == 2 and len(calls) == 1
    assert document(led, patient_context_refresh_state.SCAN)['cursor'] == 1
    first = calls[0]['source']
    assert step(runtime)['lane'] == 'B' and calls[-1]['source'] != first


def test_lane_b_local_result_is_kept_past_the_cap_and_saved_without_a_second_call(runtime, monkeypatch):
    led, clock, calls = runtime
    seed(led, body=TWO_CHUNKS)
    del calls[:]
    contended_lock(monkeypatch, clock, grant_after=999)
    result = step(runtime)
    assert result == {'status': 'deferred', 'done': 0, 'reason': 'run_lock', 'lock_wait_s': 60,
                      'work_ms': 0}
    assert document(led, patient_context_refresh_state.SCAN) is None and len(calls) == 1
    # The next pass resumes the kept local result: a free lock saves chunk 0 without asking again.
    monkeypatch.setattr(patient_context_refresh_state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
    resumed = step(runtime)
    assert resumed['status'] == 'progressed' and resumed['lane'] == 'B'
    assert len(calls) == 1 and document(led, patient_context_refresh_state.SCAN)['cursor'] == 1
    # The pass after it is a new unit: the next chunk.
    assert step(runtime)['lane'] == 'B'
    assert len(calls) == 2 and calls[1]['source'] != calls[0]['source']


def test_progressed_result_reports_zero_wait_when_lock_is_free(runtime):
    led, _, _ = runtime
    seed(led)
    result = step(runtime)
    assert result['status'] == 'progressed' and result['lock_wait_s'] == 0


def test_progressed_result_reports_where_the_pass_spent_its_time(runtime, monkeypatch):
    led, clock, _ = runtime
    seed(led)
    chat = context_refresh.local_llm.admitted_chat

    def slow_chat(*args, **kwargs):
        clock.mono += 9
        return chat(*args, **kwargs)

    monkeypatch.setattr(context_refresh.local_llm, 'admitted_chat', slow_chat)
    result = step(runtime)
    assert result['status'] == 'progressed'
    # The inference falls into the work between the selection and the save stage.
    assert (result['scan_ms'], result['work_ms'], result['save_ms']) == (0, 9000, 0)

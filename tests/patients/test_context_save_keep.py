"""Synthetic acceptance of what a save keeps: a local result across the run-lock wait, and no failure with an audit hold."""
import os
import sqlite3
from types import SimpleNamespace

import pytest

import extract_llm
import patient_context_refresh_readiness as readiness
import patient_context_refresh_save as save
import patient_context_refresh_sources as sources
import patient_context_refresh_state as state
from test_llm_research_p1_context_keep import TWO_CHUNKS, contended_lock
from test_patient_context_refresh import document, runtime, seed, step

__all__ = ["runtime"]   # the shared fixture is used by name below


@pytest.fixture
def other(runtime):
    led, _, _ = runtime
    conn = sqlite3.connect(led.db.execute('PRAGMA database_list').fetchone()[2])
    yield conn
    conn.close()


def test_kept_local_result_is_not_saved_once_its_source_changed(runtime, monkeypatch, other):
    led, clock, calls = runtime
    seed(led, body=TWO_CHUNKS)
    del calls[:]
    contended_lock(monkeypatch, clock, grant_after=999)
    assert step(runtime)['reason'] == 'run_lock' and len(calls) == 1
    # Another process edits the source while the local result waits suspended.
    other.execute("UPDATE messages SET content_hash='edited-while-kept' WHERE message_id=1")
    other.commit()
    monkeypatch.setattr(state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
    assert step(runtime)['status'] == 'source_changed'
    assert document(led, state.SCAN) is None and len(calls) == 1


@pytest.mark.parametrize('changed', ['before_resume', 'under_the_lock'])
def test_kept_local_result_is_not_saved_after_the_writer_changed(runtime, monkeypatch, changed):
    led, clock, calls = runtime
    seed(led, body=TWO_CHUNKS)
    del calls[:]
    contended_lock(monkeypatch, clock, grant_after=999)
    assert step(runtime)['reason'] == 'run_lock' and len(calls) == 1
    # An update between the suspension and the resume, or one the resume check did not see yet and
    # the save transaction does: the kept result is not saved by the new code.
    monkeypatch.setattr(extract_llm, '_writer_current', (lambda **_: False) if changed == 'before_resume'
                        else (lambda **_: not led.db.in_transaction))
    monkeypatch.setattr(state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
    assert step(runtime)['status'] == 'source_changed'
    assert document(led, state.SCAN) is None and len(calls) == 1


def test_an_audit_hold_does_not_keep_the_scan_failure(monkeypatch):
    written = []
    monkeypatch.setattr(sources, '_source_quality_state_key', lambda *args, **kwargs: 'source-key')
    monkeypatch.setattr(sources, '_current_scans', lambda *args, **kwargs: {})
    monkeypatch.setattr(state, '_replace', lambda ledger, kind, pid, content, meta, mid=None: written.append(content) or 1)
    saved = {'complete': True, '_chunks_sig': 'chunks', 'facts': [], 'checks': 'synthetic-checks',
             'retry_generation': 1, 'retry_model': 'synthetic',
             'failure': 'patient_context_audit_mismatch', 'held': True, 'attempts': 5,
             'failure_at': 900.0, 'next_try': 99999.0}
    u = SimpleNamespace(ledger=SimpleNamespace(db=None), cfg={}, pid=1, saved=saved, source={'message_id': 1},
                        snapshot={'route': {}}, deferred_reason='source_quality_deferred',
                        source_quality_unknown_held=False, source_quality_reask_at=None,
                        now=1000.0, meta={}, rescan=False)
    save._save_audit_hold(u)
    row = written[-1]
    assert not {'failure', 'held', 'attempts', 'failure_at'} & set(row)
    # The retry signal and the scan itself stay; only the hold's own wait decides when the audit runs again.
    assert {key: row[key] for key in ('complete', 'facts', 'checks', 'retry_generation', 'retry_model')} == {
        'complete': True, 'facts': [], 'checks': 'synthetic-checks', 'retry_generation': 1,
        'retry_model': 'synthetic'}
    assert row['audited'] is False and row['quality_state'] == 'deferred' and row['next_try'] == 1060.0
    assert not readiness._ready(row, 1059.0) and readiness._ready(row, 1060.0)

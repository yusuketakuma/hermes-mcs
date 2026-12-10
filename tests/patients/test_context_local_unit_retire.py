"""A local unit stored past its checkpoint is scanned again; a row changing under an audit read defers it (#874)."""
import json
import os
import sqlite3

import pytest

import patient_context_refresh_sources
import patient_context_refresh_state as state
import patient_context_refresh_work
from test_llm_research_p1_context_keep import TWO_CHUNKS, contended_lock
from test_patient_context_refresh import document, runtime, seed, step

__all__ = ['runtime']   # the shared fixture is used by name below

# These tests follow one source through scan and audit in that order.
pytestmark = pytest.mark.usefixtures('audit_before_overview')


@pytest.fixture
def other(runtime):
    led, _, _ = runtime
    conn = sqlite3.connect(led.db.execute('PRAGMA database_list').fetchone()[2])
    yield conn
    conn.close()


def _chunks(led):
    return [(row['artifact_id'], json.loads(row['meta'])) for row in led.artifacts(state.CHUNK)]


def _store_checkpoint(led, db, content):
    """Replace the stored scan checkpoint of the only source with ``content``; returns the one it had."""
    row = led.artifacts(state.SCAN)[-1]
    db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?',
               (json.dumps(content, ensure_ascii=False), row['artifact_id']))
    db.commit()
    return json.loads(row['content'])


def _first_unit_stored_past_its_checkpoint(runtime):
    """Scan the first unit locally, then let the checkpoint fall back before it, as a lost checkpoint would."""
    led, _, calls = runtime
    seed(led, body=TWO_CHUNKS)
    del calls[:]
    assert step(runtime)['lane'] == 'B' and len(calls) == 1
    (stray_id, stray), = _chunks(led)
    content = json.loads(led.artifacts(state.SCAN)[-1]['content'])
    assert content['cursor'] == 1 and not content['complete']
    _store_checkpoint(led, led.db, {**content, 'cursor': 0, 'facts': []})
    return stray_id, stray, content


def test_local_unit_stored_past_its_checkpoint_is_scanned_again(runtime):
    led, _, calls = runtime
    stray_id, stray, _ = _first_unit_stored_past_its_checkpoint(runtime)
    first = calls[0]['source']
    # The stray unit first leaves every selection; nothing is asked and the source is not held.
    outcome = step(runtime)
    assert outcome['status'] == 'source_changed', outcome
    assert len(calls) == 1
    assert _chunks(led) == [(stray_id, {**stray, 'invalidated': True})]
    assert not document(led, state.SCAN).get('failure')
    # The next pass asks the local model for that unit again and its save replaces the stray rows.
    outcome = step(runtime)
    assert (outcome['status'], outcome['lane']) == ('progressed', 'B'), outcome
    assert len(calls) == 2 and calls[1]['source'] == first
    assert document(led, state.SCAN)['cursor'] == 1
    (unit_id, unit), = _chunks(led)
    assert unit_id != stray_id and unit['unit_key'] == stray['unit_key'] and not unit.get('invalidated')
    # The scan then continues with the second unit.
    assert step(runtime)['lane'] == 'B' and len(calls) == 3 and calls[2]['source'] != first


def test_a_stray_local_unit_is_retired_only_under_the_run_lock(runtime, monkeypatch):
    led, _, calls = runtime
    stray_id, stray, _ = _first_unit_stored_past_its_checkpoint(runtime)
    monkeypatch.setattr(state, 'acquire_run_lock', lambda: None)
    outcome = step(runtime)
    assert (outcome['status'], outcome['reason']) == ('deferred', 'run_lock'), outcome
    assert len(calls) == 1 and _chunks(led) == [(stray_id, stray)]
    assert not document(led, state.SCAN).get('failure')


def test_a_checkpoint_that_moves_before_the_lock_keeps_its_unit(runtime, monkeypatch, other):
    led, clock, calls = runtime
    stray_id, stray, checkpoint = _first_unit_stored_past_its_checkpoint(runtime)
    first = calls[0]['source']
    # Another writer restores the checkpoint past the unit just before this pass takes the lock.
    contended_lock(monkeypatch, clock, grant_after=0,
                   on_try=lambda n: n == 1 and _store_checkpoint(led, other, checkpoint))
    outcome = step(runtime)
    assert outcome['status'] == 'source_changed', outcome
    assert len(calls) == 1 and _chunks(led) == [(stray_id, stray)]
    # The checkpoint now passes the unit: the next pass scans the second unit.
    monkeypatch.setattr(state, 'acquire_run_lock', lambda: os.open(os.devnull, os.O_RDONLY))
    assert step(runtime)['lane'] == 'B' and len(calls) == 2 and calls[1]['source'] != first
    assert (stray_id, stray) in _chunks(led)


class _ChangedWhileRead:
    """The sources module as the work sees it, except that every audit read of a scan's units races a writer."""

    def __getattr__(self, name):
        return getattr(patient_context_refresh_sources, name)

    @staticmethod
    def _source_chunks(*args, **kwargs):
        raise ValueError('patient_context_artifact_changed')


def test_a_row_changing_under_the_audit_read_defers_the_audit(runtime, monkeypatch):
    led, _, _ = runtime
    seed(led)
    assert step(runtime)['lane'] == 'B' and document(led, state.SCAN)['complete']
    monkeypatch.setattr(patient_context_refresh_work, 'patient_context_refresh_sources', _ChangedWhileRead())
    outcome = step(runtime)
    assert (outcome['status'], outcome['lane'], outcome['reason']) == (
        'deferred', 'C', 'patient_context_source_changed'), outcome
    saved = document(led, state.SCAN)
    assert not saved.get('failure') and not saved.get('audited') and not saved.get('attempts')
    # The next read sees settled rows and the audit completes.
    monkeypatch.setattr(patient_context_refresh_work, 'patient_context_refresh_sources', patient_context_refresh_sources)
    outcome = step(runtime)
    assert (outcome['status'], outcome['lane']) == ('progressed', 'C'), outcome
    assert document(led, state.SCAN)['audited'] is True

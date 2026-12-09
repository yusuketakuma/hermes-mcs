"""Borrowed read-only snapshots keep the original failure after SQLite unwinds them (temp DB + stubs)."""
from contextlib import closing
import sqlite3

import pytest

import attachment_report_reader
import care_event_sources
import ocr_document_reader
import patient_context_refresh_sources
import patient_context_view
import patient_search
import patient_timeline_view


class SyntheticFailure(Exception):
    pass


# (module, function the snapshot wraps, call that opens the snapshot, error for a write inside it)
READERS = [
    (patient_search, '_search', lambda db: patient_search.search(db, 1, 'term'), 'patient_search_read_changed'),
    (attachment_report_reader, '_read', lambda db: attachment_report_reader.read_page(db, 1, [1], cfg={}),
     'attachment_report_read_changed'),
    (ocr_document_reader, '_read', lambda db: ocr_document_reader.read(db, 1, cfg={}), 'ocr_document_read_changed'),
    (patient_context_view, '_evidence', lambda db: patient_context_view.evidence(db, 1, cfg={}),
     'patient_context_read_changed'),
]
IDS = [module.__name__ for module, *_ in READERS]
# The care-event view reads inline, so only its source collection can be replaced.
UNWOUND = READERS + [(care_event_sources, 'collect', lambda db: patient_timeline_view.care_events(db, 1, cfg={}),
                      'patient_context_read_changed')]


@pytest.fixture
def db(tmp_path):
    with closing(sqlite3.connect(str(tmp_path / 'synthetic.db'))) as connection:
        connection.execute('CREATE TABLE t(x INTEGER)')
        connection.commit()
        yield connection


@pytest.mark.parametrize('module,inner,call,changed', UNWOUND, ids=IDS + ['patient_timeline_view'])
def test_original_failure_survives_an_automatic_rollback(db, monkeypatch, module, inner, call, changed):
    def unwound(db, *args, **kwargs):
        db.execute('ROLLBACK')      # what SQLite does on an interrupt, a full disk or an I/O error
        raise SyntheticFailure('synthetic')
    monkeypatch.setattr(module, inner, unwound)
    with pytest.raises(SyntheticFailure):
        call(db)
    assert not db.in_transaction


@pytest.mark.parametrize('module,inner,call,changed', READERS, ids=IDS)
def test_a_write_inside_the_snapshot_fails_and_is_undone(db, monkeypatch, module, inner, call, changed):
    def writes(db, *args, **kwargs):
        db.execute('INSERT INTO t VALUES(1)')
        return {}
    monkeypatch.setattr(module, inner, writes)
    with pytest.raises(RuntimeError, match=changed):
        call(db)
    assert not db.in_transaction
    assert db.execute('SELECT COUNT(*) FROM t').fetchone() == (0,)


@pytest.mark.parametrize('module,inner,call,changed', READERS, ids=IDS)
def test_a_clean_read_returns_and_releases(db, monkeypatch, module, inner, call, changed):
    monkeypatch.setattr(module, inner, lambda db, *args, **kwargs: {'read': True})
    assert call(db) == {'read': True}
    assert not db.in_transaction


def test_scan_read_owner_keeps_the_original_failure_and_retires_its_proofs(db):
    with pytest.raises(SyntheticFailure):
        with patient_context_refresh_sources._scan_read_owner(db, 1) as proof_for:
            db.execute('ROLLBACK')
            raise SyntheticFailure('synthetic')
    assert not db.in_transaction
    with pytest.raises(RuntimeError, match='patient_context_read_changed'):
        proof_for({'sources': [], 'route': None}, {})

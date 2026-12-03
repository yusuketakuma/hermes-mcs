"""Synthetic: a no-op source write must not leave a rollup dirty forever."""
import json

import pytest

from extract_testkit import _message, _hash
from common_testkit import ledger_fixture
import rollup
import rollup_source_pages
import rollup_builder
import rollup_scan


db = ledger_fixture(name="db", patients=(1,))


def _setup(db, now):
    db.save_messages([_message(mid=1, body="合成の投稿",
                               posted_at="2026-09-20T10:00:00+09:00")])
    db.artifact_add("extract_v1", json.dumps({"symptoms": []}),
                    project_id=1, message_id=1, meta={"hash": _hash(db, 1)})
    aid = rollup.rebuild(db, 1)
    assert rollup_scan.dirty_projects(db) == []
    now[0] += 60
    return aid


def _content(db):
    return db.db.execute("SELECT content FROM artifacts WHERE kind=?",
                         (rollup_builder.KIND,)).fetchone()[0]


def test_llm_error_row_then_rebuild_is_clean(db, monkeypatch):
    now = [1_790_000_000.0]
    monkeypatch.setattr(rollup_source_pages.time, "time", lambda: now[0])
    aid = _setup(db, now)
    content = _content(db)
    db.artifact_add("extract_llm", json.dumps({"error": "timeout"}),
                    project_id=1)
    assert rollup_scan.dirty_projects(db) == [1]
    now[0] += 60
    assert rollup.rebuild(db, 1) == aid
    assert _content(db) == content
    assert rollup_scan.dirty_projects(db) == []


def test_unchanged_resave_then_rebuild_is_clean(db, monkeypatch):
    now = [1_790_000_000.0]
    monkeypatch.setattr(rollup_source_pages.time, "time", lambda: now[0])
    aid = _setup(db, now)
    db.save_messages([_message(mid=1, body="合成の投稿",   # unchanged
                               posted_at="2026-09-20T10:00:00+09:00")])
    assert rollup_scan.dirty_projects(db) == []
    now[0] += 60
    assert rollup.rebuild(db, 1) == aid
    assert rollup_scan.dirty_projects(db) == []


@pytest.mark.parametrize('field,value', [
    ('sender_name', '別の合成名'), ('sender_id', 2), ('sender_type', 'synthetic'),
    ('posted_at', '2026-09-21T10:00:00+09:00'), ('parent_id', 2),
])
def test_metadata_changes_are_immediately_dirty(db, monkeypatch, field, value):
    now = [1_790_000_000.0]
    monkeypatch.setattr(rollup_source_pages.time, 'time', lambda: now[0])
    _setup(db, now)
    before = _hash(db, 1)
    message = _message(mid=1, body='合成の投稿', posted_at='2026-09-20T10:00:00+09:00')
    setattr(message, field, value)
    db.save_messages([message])
    assert _hash(db, 1) == before
    assert rollup_scan.dirty_projects(db) == [1]


def test_deletion_possibility_changes_are_immediate(db, monkeypatch):
    now = [1_790_000_000.0]
    monkeypatch.setattr(rollup_source_pages.time, 'time', lambda: now[0])
    _setup(db, now)
    older = _message(mid=2, body='古い合成投稿', posted_at='2026-09-19T00:00:00+09:00')
    db.save_messages([older])
    with db.db:
        db.db.execute('UPDATE messages SET updated_seen=? WHERE message_id=2',
                      (now[0] - rollup_builder.STALE_DAYS * 86400 + 5,))
    rollup.rebuild(db, 1)
    assert json.loads(_content(db))['unrefreshed_message_ids'] == []
    now[0] += 10
    db.save_messages([_message(mid=1, body='合成の投稿', posted_at='2026-09-20T10:00:00+09:00')])
    assert rollup_scan.dirty_projects(db) == [1]
    rollup.rebuild(db, 1)
    assert json.loads(_content(db))['unrefreshed_message_ids'] == [2]
    now[0] += 10
    db.save_messages([older])
    assert rollup_scan.dirty_projects(db) == [1]
    rollup.rebuild(db, 1)
    assert json.loads(_content(db))['unrefreshed_message_ids'] == []


def test_registered_data_state_change_is_immediately_dirty(db, monkeypatch):
    import registered_data
    now = [1_790_000_000.0]
    monkeypatch.setattr(rollup_source_pages.time, 'time', lambda: now[0])
    registered = {'total': 1, 'records': [{'state': 'complete'}]}
    monkeypatch.setattr(registered_data, 'registered_data', lambda *a: registered)
    _setup(db, now)
    registered['records'][0]['state'] = 'stale'
    assert rollup_scan.dirty_projects(db) == [1]


def test_patient_scope_change_is_immediately_dirty(db, monkeypatch):
    now = [1_790_000_000.0]
    monkeypatch.setattr(rollup_source_pages.time, 'time', lambda: now[0])
    _setup(db, now)
    with db.db:
        db.db.execute('UPDATE patients SET patient_name=? WHERE project_id=1', ('合成対象',))
    assert rollup_scan.dirty_projects(db) == [1]


@pytest.mark.parametrize('change', ['new', 'edit', 'delete'])
def test_message_changes_are_immediately_dirty(db, monkeypatch, change):
    now = [1_790_000_000.0]
    monkeypatch.setattr(rollup_source_pages.time, 'time', lambda: now[0])
    _setup(db, now)
    message = _message(mid=2 if change == 'new' else 1,
                       body='' if change == 'delete' else '変更後の合成投稿',
                       state='deleted' if change == 'delete' else 'full')
    db.save_messages([message])
    assert rollup_scan.dirty_projects(db) == [1]


def test_karte_observation_refresh_is_immediately_dirty(db, monkeypatch):
    now = [1_790_000_000.0]
    monkeypatch.setattr(rollup_source_pages.time, 'time', lambda: now[0])
    _setup(db, now)
    with db.db:
        db.db.execute('UPDATE patients SET karte_id=11 WHERE project_id=1')
    db.karte_summary_store(1, 11, None)
    rollup.rebuild(db, 1)
    now[0] += 10
    db.karte_summary_store(1, 11, None)
    assert rollup_scan.dirty_projects(db) == [1]


def test_reobservation_does_not_call_the_heavy_builder(db, monkeypatch):
    now = [1_790_000_000.0]
    monkeypatch.setattr(rollup_source_pages.time, 'time', lambda: now[0])
    _setup(db, now)
    before = _content(db)
    calls = []
    original = rollup.build_rollup

    def build(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(rollup, 'build_rollup', build)
    db.save_messages([_message(mid=1, body='合成の投稿', posted_at='2026-09-20T10:00:00+09:00')])
    rollup.rebuild_many(db, rollup_scan.dirty_projects(db))
    assert calls == []
    assert _content(db) == before


def test_unrefreshed_ids_are_a_capped_staleness_heuristic():
    day = 86400
    now = 1_790_000_000.0
    fresh = now - day
    stale = fresh - rollup_builder.STALE_DAYS * day - 1
    rows = [(1, fresh), (2, stale), (3, None)] + [(i, stale) for i in range(4, 40)]
    # Newest-first input anchors on the newest row; NULL legacy stamps count as unrefreshed.
    assert rollup_builder._unrefreshed_ids(rows, now) == [2, 3] + list(range(4, 22))
    assert rollup_builder._unrefreshed_ids([(1, fresh), (2, fresh - rollup_builder.STALE_DAYS * day + 1)], now) == []
    # A NULL newest stamp falls back to the caller's clock.
    assert rollup_builder._unrefreshed_ids([(1, None), (2, stale)], now) == [1, 2]
    assert rollup_builder._unrefreshed_ids([], now) == []


def test_tombstone_is_not_excluded_from_unrefreshed_ids(db, monkeypatch):
    now = [1_790_000_000.0]
    monkeypatch.setattr(rollup_source_pages.time, 'time', lambda: now[0])
    _setup(db, now)
    db.save_messages([_message(mid=2, body='古い合成投稿', posted_at='2026-09-19T00:00:00+09:00')])
    with db.db:
        db.db.execute("UPDATE messages SET updated_seen=?, body_state='deleted', body_text='' "
                      "WHERE message_id=2", (now[0] - rollup_builder.STALE_DAYS * 86400 - 120,))
    rollup.rebuild(db, 1)
    content = json.loads(_content(db))
    assert content['unrefreshed_message_ids'] == [2]
    assert 'possibly_deleted' not in content

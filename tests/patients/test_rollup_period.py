"""Synthetic medication-period rollup contracts at the snapshot date."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import inference_version as inference
from extract_testkit import _message, _hash
from common_testkit import ledger_fixture
import rollup
import rollup_source_pages
import rollup_builder
import rollup_scan


JST = timezone(timedelta(hours=9))


db = ledger_fixture(name="db", patients=(1,))


def _add_period(db, mid, period, body="合成薬を内服"):
    db.save_messages([_message(
        mid=mid, body=body,
        posted_at=f"2026-09-{18 + mid:02d}T00:00:00+09:00")])
    db.artifact_add("extract_v1", json.dumps({"med_periods": [period]}),
                    project_id=1, message_id=mid,
                    meta={"hash": _hash(db, mid), inference.VERSION_KEY: inference.CURRENT_VERSION})


@pytest.mark.parametrize(("period", "body"), [
    ({"raw": "9/1-9/14", "start": "2026-09-01", "end": "2026-09-14"},
     "合成薬を9/1-9/14に内服"),
    ({"raw": "9/25-10/5", "start": "2026-09-25", "end": "2026-10-05"},
     "合成薬を9/25-10/5に開始予定"),
    ({"raw": "9/1-9/30"}, "合成薬の9/1-9/30を記録"),
    ({"raw": "9/1-9/30", "start": "2026-09-01", "end": "2026-09-30"},
     "合成薬を9/1-9/30に開始予定"),
])
def test_noncurrent_periods_are_not_current(db, monkeypatch, period, body):
    monkeypatch.setattr(rollup_source_pages.time, "time",
                        lambda: datetime(2026, 9, 20, 12, tzinfo=JST).timestamp())
    _add_period(db, 1, period, body)

    assert "med_period_candidate" not in rollup.build_rollup(db.db, 1)


def test_active_period_survives_newer_planned_period(db, monkeypatch):
    monkeypatch.setattr(rollup_source_pages.time, "time",
                        lambda: datetime(2026, 9, 20, 12, tzinfo=JST).timestamp())
    active = {"raw": "9/15-9/24", "start": "2026-09-15", "end": "2026-09-24"}
    future = {"raw": "9/25-10/5", "start": "2026-09-25", "end": "2026-10-05"}
    _add_period(db, 1, active)
    _add_period(db, 2, future, "合成薬を9/25-10/5に開始予定")

    assert rollup.build_rollup(db.db, 1)["med_period_candidate"] == active


def test_period_boundary_rebuilds_without_a_new_message(db, monkeypatch):
    current = [datetime(2026, 9, 20, 12, tzinfo=JST).timestamp()]
    monkeypatch.setattr(rollup_source_pages.time, "time", lambda: current[0])
    period = {"raw": "9/21-9/22", "start": "2026-09-21", "end": "2026-09-22"}
    _add_period(db, 1, period)
    rollup.rebuild(db, 1)
    assert "med_period_candidate" not in rollup.build_rollup(db.db, 1)

    current[0] = datetime(2026, 9, 21, 0, tzinfo=JST).timestamp()
    assert rollup_scan.dirty_projects(db) == [1]
    rollup.rebuild(db, 1)
    assert rollup.build_rollup(db.db, 1)["med_period_candidate"] == period

    current[0] = datetime(2026, 9, 23, 0, tzinfo=JST).timestamp()
    assert rollup_scan.dirty_projects(db) == [1]
    rollup.rebuild(db, 1)
    assert "med_period_candidate" not in rollup.build_rollup(db.db, 1)


def _rollup_rows(db):
    return db.db.execute(
        "SELECT artifact_id, content, meta FROM artifacts WHERE kind=?"
        " AND project_id=1", (rollup_builder.KIND,)).fetchall()


def test_unchanged_rebuild_writes_nothing(db, monkeypatch):
    now = [datetime(2026, 9, 20, 12, tzinfo=JST).timestamp()]
    monkeypatch.setattr(rollup_source_pages.time, "time", lambda: now[0])
    _add_period(db, 1, {"raw": "9/1-9/30", "start": "2026-09-01",
                        "end": "2026-09-30"})
    aid = rollup.rebuild(db, 1)
    before = [tuple(r) for r in _rollup_rows(db)]
    now[0] += 60
    assert rollup.rebuild(db, 1) == aid
    assert [tuple(r) for r in _rollup_rows(db)] == before

    # a new message changes the content → rewritten
    db.save_messages([_message(mid=5, body="合成の追加投稿",
                               posted_at="2026-09-20T10:00:00+09:00")])
    assert rollup.rebuild(db, 1) != aid
    assert len(_rollup_rows(db)) == 1


@pytest.mark.parametrize("meta_patch", [
    {"period_check_version": rollup_builder.PERIOD_CHECK_VERSION - 1},
    {"next_med_period_check": 1.0},   # stale/expired stamp
])
def test_meta_mismatch_forces_rewrite(db, monkeypatch, meta_patch):
    monkeypatch.setattr(rollup_source_pages.time, "time",
                        lambda: datetime(2026, 9, 20, 12, tzinfo=JST).timestamp())
    _add_period(db, 1, {"raw": "9/1-9/30", "start": "2026-09-01",
                        "end": "2026-09-30"})
    aid = rollup.rebuild(db, 1)
    meta = json.loads(_rollup_rows(db)[0]["meta"])
    meta.update(meta_patch)
    with db.db:
        db.db.execute("UPDATE artifacts SET meta=? WHERE artifact_id=?",
                      (json.dumps(meta), aid))
    assert rollup.rebuild(db, 1) != aid
    assert json.loads(_rollup_rows(db)[0]["meta"])["period_check_version"] \
        == rollup_builder.PERIOD_CHECK_VERSION


def test_concurrent_delete_rejects_stale_rebuild_then_retry_reinserts(db, monkeypatch):
    _add_period(db, 1, {"raw": "9/1-9/30"})
    original_id = rollup.rebuild(db, 1)
    sources = [tuple(row) for row in db.db.execute(
        "SELECT artifact_id,content,meta FROM artifacts WHERE kind='extract_v1'")]
    message = tuple(db.db.execute(
        "SELECT body_text,content_hash FROM messages WHERE message_id=1").fetchone())
    other = sqlite3.connect(db.db.execute("PRAGMA database_list").fetchone()[2])
    real = rollup.build_rollup

    def build_then_delete(ledger, pid, *, cfg=None, **kw):
        d = real(ledger, pid, cfg=cfg, **kw)
        with other:
            deleted = other.execute("DELETE FROM artifacts WHERE artifact_id=?", (original_id,))
            assert deleted.rowcount == 1
        return d

    try:
        monkeypatch.setattr(rollup, "build_rollup", build_then_delete)
        with pytest.raises(rollup_builder.RollupSourceChanged, match="^inference_rollup_source_changed$"):
            rollup.rebuild(db, 1)
        assert _rollup_rows(db) == []
        assert not db.db.in_transaction
        assert [tuple(row) for row in db.db.execute(
            "SELECT artifact_id,content,meta FROM artifacts WHERE kind='extract_v1'")] == sources
        assert tuple(db.db.execute(
            "SELECT body_text,content_hash FROM messages WHERE message_id=1").fetchone()) == message
        monkeypatch.setattr(rollup, "build_rollup", real)
        replacement_id = rollup.rebuild(db, 1)
        assert replacement_id != original_id
        assert [row["artifact_id"] for row in _rollup_rows(db)] == [replacement_id]
    finally:
        other.close()


def test_pre9_rollup_keys_read_as_current_names_until_rebuilt(db, monkeypatch):
    monkeypatch.setattr(rollup_source_pages.time, "time",
                        lambda: datetime(2026, 9, 20, 12, tzinfo=JST).timestamp())
    period = {"raw": "9/15-9/24", "start": "2026-09-15", "end": "2026-09-24"}
    _add_period(db, 1, period)
    aid = rollup.rebuild(db, 1)
    content = json.loads(_rollup_rows(db)[0]["content"])
    content["current_med_period"] = content.pop("med_period_candidate")
    content["possibly_deleted"] = content.pop("unrefreshed_message_ids")
    meta = {"period_check_version": 8}
    old_content, old_meta = json.dumps(content), json.dumps(meta)
    with db.db:
        db.db.execute("UPDATE artifacts SET content=?, meta=? WHERE artifact_id=?",
                      (old_content, old_meta, aid))
    read = rollup.current_cached_refs(db.db, 1, content, meta)
    assert read["med_period_candidate"] == period
    assert read["unrefreshed_message_ids"] == []
    assert "current_med_period" not in read and "possibly_deleted" not in read
    assert rollup_scan.dirty_projects(db) == [1]
    new_id = rollup.rebuild(db, 1)
    rows = {row["artifact_id"]: row for row in _rollup_rows(db)}
    assert new_id != aid and set(rows) == {aid, new_id}
    assert (rows[aid]["content"], rows[aid]["meta"]) == (old_content, old_meta)
    assert json.loads(rows[new_id]["meta"])[inference.VERSION_KEY] == inference.CURRENT_VERSION
    rebuilt = json.loads(rows[new_id]["content"])
    assert rebuilt["med_period_candidate"] == period
    assert "current_med_period" not in rebuilt and "possibly_deleted" not in rebuilt

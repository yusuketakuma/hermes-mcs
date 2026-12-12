"""Ledger upkeep for long-running installs: FTS trigger scope, artifact
kind/time index, WAL size limit, change-gated snapshot publish, backup
deadline, log discovery, age-based retention, daily maintenance and
bounded worker reaping. Temp ledgers and synthetic rows only."""
import json
import os
import signal
import sqlite3

import ledger_schema
import ledger_relation_guards
import subprocess
import sys
import time
from contextlib import closing, suppress

import pytest

import worker_process
import ledger
import snapshots
import local_backup
import maintenance
import history_retention
from extract_testkit import _ledger, _message

DAY = 86400


# ---------- M4: FTS update trigger fires on indexed columns only ----------

def _fts_rows(db, mid):
    return db.db.execute(
        "SELECT body_text FROM messages_fts WHERE rowid=?", (mid,)).fetchall()


def test_fts_trigger_ignores_bookkeeping_updates(tmp_path):
    db = _ledger(tmp_path)
    db.save_messages([_message(1, body="alpha")])
    with db.db:   # drop the index row: only a real indexed change restores it
        db.db.execute("DELETE FROM messages_fts WHERE rowid=1")
    with db.db:
        db.db.execute("UPDATE messages SET updated_seen=updated_seen+1, "
                      "reply_count=3 WHERE message_id=1")
    assert _fts_rows(db, 1) == []
    with db.db:
        db.db.execute("UPDATE messages SET body_text='beta' WHERE message_id=1")
    assert [r[0] for r in _fts_rows(db, 1)] == ["beta"]
    with db.db:
        db.db.execute("UPDATE messages SET sender_name='other' WHERE message_id=1")
    assert db.db.execute("SELECT sender_name FROM messages_fts WHERE rowid=1"
                         ).fetchone()[0] == "other"
    db.close()


def test_old_unconditional_trigger_is_replaced_on_open(tmp_path):
    path = tmp_path / "ledger.db"
    ledger.Ledger(str(path)).close()
    with closing(sqlite3.connect(path)) as raw, raw:
        raw.execute("DROP TRIGGER messages_au")
        raw.execute("""CREATE TRIGGER messages_au AFTER UPDATE ON messages BEGIN
            UPDATE messages_fts SET body_text=new.body_text,
              sender_name=new.sender_name WHERE rowid=old.message_id; END""")
    with closing(ledger.Ledger(str(path))) as db:
        sql = db.db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' "
                            "AND name='messages_au'").fetchone()[0]
        assert ledger_schema._FTS_AU_MARK in sql and "WHEN" in sql
        # still exactly one trigger of that name, and the version is unchanged
        assert db.db.execute("PRAGMA user_version").fetchone()[0] == ledger.SCHEMA_VERSION


def test_artifact_kind_time_index_and_wal_limit(tmp_path):
    db = _ledger(tmp_path)
    plan = " ".join(r[3] for r in db.db.execute(
        "EXPLAIN QUERY PLAN SELECT meta FROM artifacts "
        "WHERE kind='semantic_usage' AND created_at>=?", (0,)))
    assert "idx_artifacts_kind_created" in plan
    assert db.db.execute("SELECT 1 FROM sqlite_master WHERE type='index' "
                         "AND name='idx_messages_posted_ts'").fetchone()
    assert db.db.execute("PRAGMA journal_size_limit").fetchone()[0] \
        == ledger.JOURNAL_SIZE_LIMIT
    db.close()


def test_relation_recount_is_skipped_while_fresh(tmp_path):
    path = tmp_path / "ledger.db"
    with closing(ledger.Ledger(str(path))) as db, db.db:
        for suffix in ("ins", "upd"):
            db.db.execute(f"DROP TRIGGER g1_attachments_msg_{suffix}")
        db.db.execute("INSERT INTO attachments(message_id) VALUES(999)")
    ledger.Ledger(str(path)).close()    # audit: shadow, marker recorded
    with closing(ledger.Ledger(str(path))) as db:
        statements = []
        db.db.set_trace_callback(statements.append)
        assert ledger_relation_guards.relation_guards_current(db.db) is True
        assert not any("COUNT(*) FROM attachments" in s for s in statements)



def test_relation_marker_moves_on_a_backfilled_lower_id_parent(tmp_path):
    with closing(ledger.Ledger(str(tmp_path / "ledger.db"))) as db, db.db:
        db.db.execute("INSERT INTO messages(message_id) VALUES(500)")
        before = ledger_relation_guards._relation_marker(db.db)
        # an older parent backfilled below MAX(message_id) can resolve an orphan
        db.db.execute("INSERT INTO messages(message_id) VALUES(100)")
        assert ledger_relation_guards._relation_marker(db.db) != before

# ---------- H4: snapshot only when changed / stale ----------

@pytest.fixture
def snapdir(tmp_path, monkeypatch):
    out = tmp_path / "snapshots"
    monkeypatch.setattr(maintenance, "SNAPSHOT_DIR", str(out))
    return out


def test_snapshot_publishes_only_on_change_dirty_or_age(tmp_path, snapdir):
    db = _ledger(tmp_path)
    path = str(tmp_path / "ledger.db")
    db.save_messages([_message(1)])
    assert maintenance.refresh_snapshot(path) == "published"
    first = (snapdir / "ledger-snapshot.db").stat().st_ino
    assert maintenance.refresh_snapshot(path) == "unchanged"
    # tick bookkeeping alone is no content change
    db.finish_run(db.begin_run(None), "ok")
    assert maintenance.refresh_snapshot(path) == "unchanged"
    assert (snapdir / "ledger-snapshot.db").stat().st_ino == first
    # RC4: appended rows wait out the interval, then publish
    db.save_messages([_message(2)])
    assert maintenance.refresh_snapshot(path) == "deferred"
    assert (snapdir / "ledger-snapshot.db").stat().st_ino == first
    interval = time.time() + maintenance.SNAPSHOT_MIN_INTERVAL_S + 1
    assert maintenance.refresh_snapshot(path, now=interval) == "published"
    assert maintenance.refresh_snapshot(path, force=True) == "published"
    later = time.time() + maintenance.SNAPSHOT_MAX_AGE_S + 1
    assert maintenance.refresh_snapshot(path, now=later) == "published"
    (snapdir / "ledger-snapshot.db").unlink()
    assert maintenance.refresh_snapshot(path, now=later) == "published"
    db.close()


def test_dirty_flag_waits_out_the_interval_unless_urgent(tmp_path, snapdir):
    db = _ledger(tmp_path)
    path = str(tmp_path / "ledger.db")
    db.save_messages([_message(1)])
    now = time.time()
    assert maintenance.refresh_snapshot(path, now=now) == "published"
    copy = snapdir / "ledger-snapshot.db"
    first = copy.stat().st_ino
    # a background mark (extraction refresh, OCR, card redraw) never reads
    # as 'unchanged', but waits like an append-only change
    assert maintenance.refresh_snapshot(path, dirty=True, now=now + 1) == "deferred"
    db.save_messages([_message(2)])
    assert maintenance.refresh_snapshot(path, dirty=True, now=now + 2) == "deferred"
    assert copy.stat().st_ino == first
    later = now + maintenance.SNAPSHOT_MIN_INTERVAL_S + 1
    assert maintenance.refresh_snapshot(path, dirty=True, now=later) == "published"
    second = copy.stat().st_ino
    assert second != first
    assert maintenance.refresh_snapshot(path, dirty=True, now=later + 1) == "deferred"
    # a human operation writes a command receipt: publish without the wait
    with db.db:
        db.db.execute("INSERT INTO command_receipts VALUES('c1','h',1,NULL,'applied','{}',?)",
                      (later,))
    assert maintenance.refresh_snapshot(path, dirty=True, now=later + 2) == "published"
    assert maintenance.refresh_snapshot(path, force=True, now=later + 3) == "published"
    # an unreadable last-publish record publishes right away
    os.unlink(maintenance._snapshot_sig_path())
    assert maintenance.refresh_snapshot(path, dirty=True, now=later + 4) == "published"
    db.close()


@pytest.mark.parametrize(("elapsed", "dirty", "sig", "expected"), [
    (899, False, {"t": 1}, False),
    (899, True, {"t": 1}, False),
    (900, True, {"t": 1}, True),
    (901, True, {"t": 1}, True),
    (901, False, {"t": 1}, False),
    (899, True, {"t": 2}, False),       # appended-only content growth still waits
    (901, True, {"t": 2}, True),
    (1, True, {"u": 2}, True),          # more than appended rows is urgent
])
def test_commands_urgent_dirty_truth_table(tmp_path, elapsed, dirty, sig, expected):
    dest = tmp_path / "ledger-snapshot.db"
    dest.write_bytes(b"copy")
    previous = {"sig": {"t": 1}, "published_at": 1000.0}
    assert maintenance._commands_urgent(previous, sig, str(dest), dirty=dirty,
                                        now=1000.0 + elapsed) is expected


def test_commands_dirty_only_publish_waits_exactly_the_interval(tmp_path, snapdir):
    """A dirty mark without a signature change is due once the publish interval passes."""
    db = _ledger(tmp_path)
    path = str(tmp_path / "ledger.db")
    db.save_messages([_message(1)])
    now = time.time()
    assert maintenance.refresh_snapshot(path, now=now) == "published"
    just_before = now + maintenance.SNAPSHOT_MIN_INTERVAL_S - 1
    assert maintenance.refresh_snapshot(path, dirty=True, now=just_before,
                                        commands_retry=True) == "deferred"
    just_after = now + maintenance.SNAPSHOT_MIN_INTERVAL_S + 1
    assert maintenance.commands_publish_due(path, dirty=True, now=just_after) is True
    assert maintenance.refresh_snapshot(path, dirty=True, now=just_after,
                                        commands_retry=True) == "published"
    db.close()


def test_publish_deferrable_matches_the_interval_decision(tmp_path, snapdir):
    db = _ledger(tmp_path)
    path = str(tmp_path / "ledger.db")
    db.save_messages([_message(1)])
    now = time.time()
    # no published copy yet: the tick must keep its publish reserve
    assert maintenance.snapshot_publish_deferrable(path, now=now) is False
    assert maintenance.refresh_snapshot(path, now=now) == "published"
    db.save_messages([_message(2)])
    assert maintenance.snapshot_publish_deferrable(path, now=now + 1) is True
    later = now + maintenance.SNAPSHOT_MIN_INTERVAL_S
    assert maintenance.snapshot_publish_deferrable(path, now=later) is False
    assert maintenance.snapshot_publish_deferrable(
        path, now=now + 1, deadline=time.monotonic() - 1) is False
    # an urgent key already moved: keep the reserve so this tick publishes
    with db.db:
        db.db.execute("INSERT INTO command_receipts VALUES('c1','h',1,NULL,'applied','{}',?)",
                      (now,))
    assert maintenance.snapshot_publish_deferrable(path, now=now + 2) is False
    # a caller without a publish reserve holds even an urgent change; the
    # marker stays, so the next reserved publish still sees the move
    marker = open(maintenance._snapshot_sig_path()).read()
    assert maintenance.refresh_snapshot(path, publish=False, now=now + 3) == "deferred"
    assert open(maintenance._snapshot_sig_path()).read() == marker
    assert maintenance.refresh_snapshot(path, now=now + 4) == "published"
    os.unlink(maintenance._snapshot_sig_path())
    assert maintenance.snapshot_publish_deferrable(path, now=now + 5) is False
    db.close()


def test_reopening_the_ledger_and_list_count_churn_leave_the_copy_alone(tmp_path, snapdir):
    db = _ledger(tmp_path)
    path = str(tmp_path / "ledger.db")
    db.save_messages([_message(1)])
    now = time.time()
    assert maintenance.refresh_snapshot(path, now=now) == "published"
    db.close()
    # every worker opens the ledger: an open that moved the schema cookie
    # would read as an urgent change and copy the whole ledger each time
    db = ledger.Ledger(path)
    assert maintenance.snapshot_publish_deferrable(path, now=now + 1) is True
    assert maintenance.refresh_snapshot(path, now=now + 1) == "unchanged"
    # the patient-list count cache is rewritten from tables the marker watches
    with db.db:
        db.db.execute("INSERT INTO patient_list_stats VALUES(5,1,1,'synthetic',1,NULL,0,0,0,?)",
                      (now,))
    assert maintenance.refresh_snapshot(path, now=now + 2) == "unchanged"
    with db.db:
        db.db.execute("DELETE FROM patient_list_stats")
    assert maintenance.snapshot_publish_deferrable(path, now=now + 3) is True
    assert maintenance.refresh_snapshot(path, now=now + 3) == "unchanged"
    db.close()


@pytest.mark.parametrize("change", ["patient", "request", "receipt", "schema",
                                    "rowid_fell", "new_table"])
def test_urgent_snapshot_changes_skip_the_interval(tmp_path, snapdir, change):
    db = _ledger(tmp_path)
    path = str(tmp_path / "ledger.db")
    db.save_messages([_message(1)])
    with db.db:
        db.db.execute("CREATE TABLE synthetic_rows(x)")
        db.db.execute("INSERT INTO synthetic_rows VALUES(1),(2)")
    now = time.time()
    assert maintenance.refresh_snapshot(path, now=now) == "published"
    first = (snapdir / "ledger-snapshot.db").stat().st_ino
    db.save_messages([_message(2)])     # an append alone would wait
    with db.db:
        if change == "patient":
            db.db.execute("INSERT INTO patients(project_id,patient_name) VALUES(77,'合成 太郎')")
        elif change == "request":
            db.db.execute("INSERT INTO requests(project_id,source_message_id,source_hash,title,"
                          "status,revision,created_at,updated_at) "
                          "VALUES(1,1,'h','合成の依頼','open',1,?,?)", (now, now))
        elif change == "receipt":
            db.db.execute("INSERT INTO command_receipts VALUES('c1','h',1,NULL,'applied','{}',?)",
                          (now,))
        elif change == "schema":
            db.db.execute("CREATE INDEX synthetic_idx ON synthetic_rows(x)")
        elif change == "rowid_fell":
            db.db.execute("DELETE FROM synthetic_rows WHERE rowid=2")
        else:
            db.db.execute("CREATE TABLE synthetic_extra(x)")
    assert maintenance.refresh_snapshot(path, now=now + 1) == "published"
    assert (snapdir / "ledger-snapshot.db").stat().st_ino != first
    db.close()


def test_appended_rows_publish_without_a_usable_marker(tmp_path, snapdir):
    db = _ledger(tmp_path)
    path = str(tmp_path / "ledger.db")
    db.save_messages([_message(1)])
    now = time.time()
    assert maintenance.refresh_snapshot(path, now=now) == "published"
    db.save_messages([_message(2)])
    # a clock that went back is not "recent": publish toward fresh
    assert maintenance.refresh_snapshot(path, now=now - 10) == "published"
    db.save_messages([_message(3)])
    (snapdir / maintenance.SNAPSHOT_SIG_NAME).unlink()
    assert maintenance.refresh_snapshot(path, now=now) == "published"
    db.close()


def test_rows_appended_only_rules():
    old = {"": 5, "messages": 3, "jobs": None, "patients@content": "a"}
    assert maintenance._rows_appended_only(old, {**old, "messages": 4, "jobs": 1})
    assert not maintenance._rows_appended_only(old, {**old, "messages": 2})
    assert not maintenance._rows_appended_only(old, {**old, "messages": None})
    assert not maintenance._rows_appended_only(old, {**old, "patients@content": "b"})
    assert not maintenance._rows_appended_only(old, {**old, "": 6})
    assert not maintenance._rows_appended_only(old, {**old, "extra": 1})
    assert not maintenance._rows_appended_only(None, old)
    assert not maintenance._rows_appended_only({**old, "messages": True}, {**old, "messages": 4})


def test_published_age_reads_the_copy_mtime(tmp_path, snapdir):
    assert maintenance.snapshot_published_age_s() is None
    snapdir.mkdir()
    copy = snapdir / "ledger-snapshot.db"
    copy.write_bytes(b"")
    os.utime(copy, (1000.0, 1000.0))
    assert maintenance.snapshot_published_age_s(now=1600.0) == 600.0
    assert maintenance.snapshot_published_age_s(now=900.0) == 0.0


def test_snapshot_failed_publish_is_reported(tmp_path, snapdir, monkeypatch):
    _ledger(tmp_path).close()
    monkeypatch.setattr(maintenance, "publish_snapshot", lambda *_a, **_k: False)
    assert maintenance.refresh_snapshot(str(tmp_path / "ledger.db")) is None


def test_snapshot_stops_at_the_callers_hard_deadline(tmp_path, snapdir, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(1)])
    db.close()
    path = str(tmp_path / "ledger.db")
    assert maintenance.refresh_snapshot(path, deadline=time.monotonic() - 1) is None
    seen = {}

    def verify(_tmp, *, deadline, **_kwargs):
        seen["deadline"] = deadline
        return False
    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", verify)
    # The min-window gate defers tiny budgets before the copy; this test checks
    # deadline propagation, so lift the gate.
    monkeypatch.setattr(snapshots, "SNAPSHOT_MIN_WINDOW_S", 0.0)
    hard = time.monotonic() + 5
    assert maintenance.refresh_snapshot(path, deadline=hard) is None
    assert seen["deadline"] == hard - snapshots.SNAPSHOT_WORK_TAIL_S
    assert not (snapdir / "ledger-snapshot.db").exists()


def test_signature_iteration_expiry_does_not_publish_or_change_marker(tmp_path, snapdir, monkeypatch):
    path = tmp_path / "ledger.db"
    with closing(ledger.Ledger(str(path))) as db:
        db.ensure_patient(1)
        db.ensure_patient(2)
    snapdir.mkdir()
    marker = snapdir / maintenance.SNAPSHOT_SIG_NAME
    marker.write_text('{"sig": {}, "published_at": 1}')
    clock = [0.0]
    dumps = maintenance.json.dumps

    def expire(*args, **kwargs):
        value = dumps(*args, **kwargs)
        clock[0] = 10.0
        return value

    monkeypatch.setattr(maintenance, "monotonic", lambda: clock[0])
    monkeypatch.setattr(maintenance.json, "dumps", expire)
    monkeypatch.setattr(maintenance, "publish_snapshot", lambda *a, **kw: pytest.fail("expired copy"))
    assert maintenance.refresh_snapshot(str(path), force=True, deadline=10.0) is None
    assert marker.read_text() == '{"sig": {}, "published_at": 1}'


def test_signature_sql_progress_expiry_does_not_publish(tmp_path, monkeypatch):
    path = tmp_path / "ledger.db"
    with closing(sqlite3.connect(path)) as con:
        con.execute("CREATE TABLE patients(project_id, project_type, patient_name, disease, station_name, url)")
        con.executemany("INSERT INTO patients VALUES (?, '', '', '', '', '')", [(i,) for i in range(2000)])
        con.commit()
    clock, traces = [0.0], []
    connect = sqlite3.connect

    class Connection(sqlite3.Connection):
        def set_progress_handler(self, callback, instructions):
            def expire():
                clock[0] = 0.5
                return callback()
            self.set_trace_callback(traces.append)
            return super().set_progress_handler(expire, instructions)

    monkeypatch.setattr(maintenance, "monotonic", lambda: clock[0])
    monkeypatch.setattr(maintenance.sqlite3, "connect",
                        lambda *a, **kw: connect(*a, factory=Connection, **kw))
    monkeypatch.setattr(maintenance, "publish_snapshot", lambda *a, **kw: pytest.fail("expired copy"))
    assert maintenance.refresh_snapshot(str(path), deadline=0.5) is None
    assert any(sql == "PRAGMA busy_timeout=500" for sql in traces)
    assert clock[0] == 0.5


def test_unreadable_signature_still_requests_fresh_copy(tmp_path, monkeypatch):
    calls = []

    def publish(path, *, deadline, _lock_fd, verification_context=None):
        assert snapshots._verified_publication_lock(maintenance.SNAPSHOT_DIR, _lock_fd)
        calls.append({"deadline": deadline})
        return False

    monkeypatch.setattr(maintenance, "publish_snapshot", publish)
    monkeypatch.setattr(snapshots, "SNAPSHOT_MIN_WINDOW_S", 0.0)
    deadline = time.monotonic() + 10
    assert maintenance.refresh_snapshot(str(tmp_path / "missing.db"), deadline=deadline) is None
    assert calls == [{"deadline": deadline}]


def test_snapshot_copy_completes_under_concurrent_writes(tmp_path, monkeypatch):
    path = str(tmp_path / "busy.db")
    with closing(sqlite3.connect(path)) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE t(x BLOB)")
        with con:   # several backup steps (4096 pages each)
            con.executemany("INSERT INTO t VALUES(randomblob(4000))",
                            [()] * 6000)
        con.execute("CREATE TABLE snapshot_meta(singleton INTEGER PRIMARY "
                    "KEY, generation_id TEXT, generated_at REAL)")
    writer = sqlite3.connect(path, isolation_level=None)
    real = snapshots.monotonic

    def clock():   # another connection commits between every backup step
        writer.execute("INSERT INTO t VALUES(1)")
        return real()
    monkeypatch.setattr(snapshots, "monotonic", clock)
    candidate = str(tmp_path / "candidate.db")
    try:
        snapshots._prepare_snapshot(path, candidate, real() + 60)
    finally:
        writer.close()
    with closing(sqlite3.connect(candidate)) as snap, closing(sqlite3.connect(path)) as source:
        copied_count = snap.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        assert 6000 <= copied_count < source.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    monkeypatch.setattr(snapshots, "monotonic", real)
    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate",
                        lambda _p, *, deadline, **_kwargs: True)
    out = snapshots.publish_snapshot(path, str(tmp_path / "snap"), deadline=real() + 120)
    assert out is not None
    timing = snapshots.last_timing()        # the margin is visible on success too
    assert set(timing) == {"copy_s", "verify_s", "budget_s", "publication_s", "total_s"}
    assert 0 <= timing["verify_s"] <= timing["budget_s"]
    # a later refused publish leaves no stale success timing behind
    monkeypatch.setattr(snapshots, "monotonic", real)
    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate",
                        lambda _p, *, deadline, **_kwargs: False)
    assert snapshots.publish_snapshot(path, str(tmp_path / "snap"), deadline=real() + 120) is None
    assert snapshots.last_timing() == {}
    with closing(sqlite3.connect(out)) as snap:
        assert snap.execute("SELECT COUNT(*) FROM t").fetchone()[0] >= 6000


def test_snapshot_verify_budget_grows_with_size(tmp_path, monkeypatch):
    small = tmp_path / "small.db"
    small.write_bytes(b"x")
    assert snapshots.snapshot_verify_timeout_s(str(small)) == pytest.approx(
        snapshots.SNAPSHOT_VERIFY_TIMEOUT_S, abs=0.01)
    monkeypatch.setattr(ledger.os.path, "getsize", lambda _p: 4 * 1024 ** 3)
    big = snapshots.snapshot_verify_timeout_s(str(small))
    assert snapshots.SNAPSHOT_VERIFY_TIMEOUT_S < big <= (
        snapshots.SNAPSHOT_VERIFY_TIMEOUT_S + snapshots.SNAPSHOT_VERIFY_EXTRA_MAX_S)
    # a production-sized ledger (~300 MB) keeps headroom over a loaded quick_check
    monkeypatch.setattr(ledger.os.path, "getsize", lambda _p: 300 * 1024 ** 2)
    assert snapshots.snapshot_verify_timeout_s(str(small)) >= 90


def test_snapshot_work_deadline_reserves_verify_budget_and_tail(tmp_path, monkeypatch):
    db = tmp_path / "ledger.db"
    db.write_bytes(b"x")
    deadline = 1000.0
    monkeypatch.setattr(ledger.os.path, "getsize", lambda _p: 0)
    assert snapshots.snapshot_work_deadline(deadline, str(db)) == pytest.approx(
        deadline - snapshots.SNAPSHOT_VERIFY_TIMEOUT_S - snapshots.SNAPSHOT_WORK_TAIL_S)
    monkeypatch.setattr(ledger.os.path, "getsize", lambda _p: 4 * 1024 ** 3)
    assert snapshots.snapshot_work_deadline(deadline, str(db)) == pytest.approx(
        deadline - snapshots.SNAPSHOT_VERIFY_TIMEOUT_S - snapshots.SNAPSHOT_VERIFY_EXTRA_MAX_S
        - snapshots.SNAPSHOT_WORK_TAIL_S)


# ---------- M7: backup respects the hard deadline ----------

def test_backup_copy_stops_at_the_deadline(tmp_path, monkeypatch):
    """An underestimated copy is abandoned at the deadline mid-copy — it
    never runs on to verify past the watchdog — and leaves no backup."""
    db = _ledger(tmp_path)
    db.save_messages([_message(i, body="x" * 2000) for i in range(1, 200)])
    db.close()
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    monkeypatch.setattr(local_backup, "BACKUP_STEP_PAGES", 1)
    monkeypatch.setattr(local_backup, "backup_copy_time_needed_s", lambda _p: 0.0,
                        raising=False)
    clock = iter([0.0, 0.0])   # revalidation preflight and copy budget see time left
    monkeypatch.setattr(local_backup, "monotonic", lambda: next(clock, 100.0))
    verified, valid = [], local_backup._valid
    monkeypatch.setattr(local_backup, "_valid",
                        lambda p, d: verified.append(p) or valid(p, None))
    with pytest.raises(maintenance.MaintenanceError,
                       match="backup_deadline_exceeded"):
        local_backup.daily_backup(str(tmp_path / "ledger.db"), deadline=50.0)
    assert not any(p.endswith(".db.tmp") for p in verified)
    assert not list(backups.glob("ledger-*"))


def test_broken_backup_check_uses_the_check_window_then_replaces(tmp_path, monkeypatch):
    """Checking an unmarked same-day backup uses the available check window;
    when the file is broken, its replacement is budgeted after that check."""
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 10.0)
    dest = backups / f"ledger-{time.strftime('%Y%m%d')}.db"
    dest.write_bytes(b"not a database")
    checked, valid = {}, local_backup._valid

    def record(path, deadline):
        checked.setdefault(path, deadline)
        return valid(path, deadline)
    monkeypatch.setattr(local_backup, "_valid", record)
    deadline = time.monotonic() + 600
    assert local_backup.daily_backup(str(tmp_path / "ledger.db"),
                                    deadline=deadline) is None
    assert checked[str(dest)] == pytest.approx(
        deadline - local_backup.BACKUP_CHECK_SLACK_S)
    assert local_backup.valid_mcs_db(str(dest))


def test_overrunning_check_leaves_replacement_for_a_later_window(tmp_path, monkeypatch):
    """A same-day check that runs past its cut-off does not start a replacement
    outside the deadline; the broken file waits for a later window."""
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    dest = backups / f"ledger-{time.strftime('%Y%m%d')}.db"
    dest.write_bytes(b"not a database")
    clock = [0.0]
    monkeypatch.setattr(local_backup, "monotonic", lambda: clock[0])
    valid = local_backup._valid

    def check(path, deadline):
        if path == str(dest):
            clock[0] = deadline + 1.0     # overran its cut-off by 1s
            return False
        return valid(path, None)
    monkeypatch.setattr(local_backup, "_valid", check)
    assert local_backup.daily_backup(str(tmp_path / "ledger.db"),
                                    deadline=100.0) == "skipped_deadline"
    assert dest.read_bytes() == b"not a database"


def test_backup_skips_when_time_left_cannot_cover_the_ledger(tmp_path, monkeypatch):
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    path = str(tmp_path / "ledger.db")
    assert local_backup.daily_backup(path, deadline=time.monotonic() + 1) \
        == "skipped_deadline"
    assert not list(backups.glob("ledger-*.db"))
    assert local_backup.daily_backup(path, deadline=time.monotonic() + 600) is None
    assert len(list(backups.glob("ledger-*.db"))) == 1


def _split_backup_clock(monkeypatch):
    clock = {"now": time.monotonic()}
    monkeypatch.setattr(local_backup, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(local_backup, "backup_copy_time_needed_s", lambda _p: 2.0,
                        raising=False)
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 100.0,
                        raising=False)
    return clock


def test_backup_copy_is_staged_when_only_the_copy_fits_the_window(tmp_path, monkeypatch):
    """A ledger whose copy fits but whose copy+verify does not must not be
    written and thrown away: the completed copy remains staged instead."""
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    clock0 = _split_backup_clock(monkeypatch)["now"]
    path = str(tmp_path / "ledger.db")

    assert local_backup.daily_backup(path, deadline=clock0 + 10.0) == "staged"

    staged = list(backups.glob("ledger-*.staged.db.tmp"))
    assert len(staged) == 1
    assert staged[0].stat().st_mode & 0o777 == 0o600
    assert not list(backups.glob("ledger-*.db"))


def test_backup_does_not_start_a_copy_that_cannot_fit_the_window(tmp_path, monkeypatch):
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    clock0 = _split_backup_clock(monkeypatch)["now"]
    monkeypatch.setattr(local_backup, "backup_copy_time_needed_s", lambda _p: 10.0,
                        raising=False)

    assert local_backup.daily_backup(str(tmp_path / "ledger.db"), deadline=clock0 + 5.0) \
        == "skipped_deadline"

    assert not backups.exists() or list(backups.iterdir()) == []


def test_a_verify_deadline_after_the_copy_keeps_the_completed_copy(tmp_path, monkeypatch):
    """An estimate can only bound the scan; if verification still meets the
    deadline, the finished copy must remain staged instead of being thrown away."""
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    clock = {"now": time.monotonic()}
    monkeypatch.setattr(local_backup, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(local_backup, "backup_copy_time_needed_s", lambda _p: 1.0,
                        raising=False)
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 0.0,
                        raising=False)
    valid = local_backup._valid

    def verify_timeout(candidate, deadline):
        if str(candidate).endswith(local_backup.BACKUP_COPY_TMP_SUFFIX):
            clock["now"] = deadline + 1.0
            return False
        return valid(candidate, deadline)
    monkeypatch.setattr(local_backup, "_valid", verify_timeout)
    deadline = clock["now"] + 10.0

    assert local_backup.daily_backup(str(tmp_path / "ledger.db"), deadline=deadline) == "staged"

    assert len(list(backups.glob("ledger-*.staged.db.tmp"))) == 1


def test_staged_backup_survives_a_verify_deadline_and_is_not_recopied(tmp_path, monkeypatch):
    """Verification cannot resume mid-scan, but the completed copy can:
    a deadline during verify leaves the same staged file for the next window."""
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    clock = _split_backup_clock(monkeypatch)
    clock0 = clock["now"]
    path = str(tmp_path / "ledger.db")
    assert local_backup.daily_backup(path, deadline=clock0 + 10.0) == "staged"
    (staged,) = backups.glob("ledger-*.staged.db.tmp")
    staged_ino = staged.stat().st_ino
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 0.0,
                        raising=False)
    valid = local_backup._valid

    def verify_timeout(candidate, deadline):
        if str(candidate) == str(staged):
            clock["now"] = deadline + 1.0
            return False
        return valid(candidate, deadline)
    monkeypatch.setattr(local_backup, "_valid", verify_timeout)
    clock["now"] = clock0

    assert local_backup.daily_backup(path, deadline=clock0 + 20.0) == "staged"

    assert staged.exists() and staged.stat().st_ino == staged_ino
    assert len(list(backups.glob("ledger-*.staged.db.tmp"))) == 1
    monkeypatch.setattr(local_backup, "_valid", valid)
    clock["now"] = clock0
    assert local_backup.daily_backup(path, deadline=clock0 + 30.0) is None
    assert not staged.exists()
    today = backups / f"ledger-{time.strftime('%Y%m%d')}.db"
    assert local_backup.valid_mcs_db(str(today))
    assert local_backup.marker_matches(str(today))


def test_verify_deadline_is_recorded_and_the_same_window_does_not_restart(
        tmp_path, monkeypatch):
    """A truncated quick_check leaves a lower-bound measurement; the next
    estimate must refuse the same too-short window instead of scanning again."""
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    monkeypatch.setattr(local_backup, "BACKUP_MEASURE_MIN_BYTES", 0, raising=False)
    clock = {"now": time.monotonic()}
    monkeypatch.setattr(local_backup, "monotonic", lambda: clock["now"])
    real_verify_estimate = local_backup.backup_verify_time_needed_s
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 0.0,
                        raising=False)
    path = str(tmp_path / "ledger.db")
    valid = local_backup._valid
    verify_calls = []

    def verify_timeout(candidate, deadline):
        if str(candidate).endswith(local_backup.LEDGER_STAGED_SUFFIX):
            verify_calls.append(deadline)
            if len(verify_calls) == 1:
                clock["now"] = deadline + 1.0
                return False
        return valid(candidate, deadline)
    monkeypatch.setattr(local_backup, "_valid", verify_timeout)
    clock0 = clock["now"]

    assert local_backup.daily_backup(path, deadline=clock0 + 20.0) == "staged"
    (staged,) = backups.glob("ledger-*.staged.db.tmp")
    state = json.loads((tmp_path / "ledger-backup-performance.json").read_text())
    assert state["verify_failed"]["bytes"] == staged.stat().st_size
    assert state["verify_failed"]["seconds"] >= 20.0

    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", real_verify_estimate,
                        raising=False)
    clock["now"] = clock0
    assert local_backup.daily_backup(path, deadline=clock0 + 20.0) == "staged"
    assert len(verify_calls) == 1
    assert staged.exists()


def test_verify_estimate_uses_slow_successes_and_abort_lower_bounds(
        tmp_path, monkeypatch):
    """The fallback covers the observed quiet/congested spread; measurements
    already near that worst case get bounded headroom, not another doubling."""
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    size = 2_400_000_000
    monkeypatch.setattr(local_backup.os.path, "getsize", lambda _path: size)
    performance = tmp_path / "ledger-backup-performance.json"
    fallback = (size / local_backup.BACKUP_RATE_BPS * 2.0
                + local_backup.BACKUP_VERIFY_MARGIN_S)

    assert local_backup.backup_verify_time_needed_s("synthetic.db") == pytest.approx(fallback)
    now = time.time()
    performance.write_text(json.dumps({
        "verify": {"bytes": size, "seconds": 150.0, "at": now}}))
    assert local_backup.backup_verify_time_needed_s("synthetic.db") == pytest.approx(197.5)
    performance.write_text(json.dumps({
        "verify": {"bytes": size, "seconds": 150.0, "at": now},
        "verify_failed": {"bytes": size, "seconds": 160.0, "at": now}}))
    assert local_backup.backup_verify_time_needed_s("synthetic.db") == pytest.approx(210.0)


def test_staged_backup_publishes_under_the_copy_date_after_midnight(tmp_path, monkeypatch):
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    clock0 = _split_backup_clock(monkeypatch)["now"]
    day = {"stamp": "20261230"}
    monkeypatch.setattr(local_backup.time, "strftime", lambda _fmt: day["stamp"])
    path = str(tmp_path / "ledger.db")
    assert local_backup.daily_backup(path, deadline=clock0 + 10.0) == "staged"
    day["stamp"] = "20261231"
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 0.0,
                        raising=False)

    assert local_backup.daily_backup(path, deadline=clock0 + 30.0) is None

    assert (backups / "ledger-20261230.db").exists()
    assert not (backups / "ledger-20261231.db").exists()


def test_a_newer_verified_backup_makes_staged_copy_obsolete(tmp_path, monkeypatch):
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    today = backups / f"ledger-{time.strftime('%Y%m%d')}.db"
    today.write_bytes(b"synthetic published backup")
    local_backup._write_ok_marker(str(today))
    staged = backups / f"ledger-{time.strftime('%Y%m%d')}-abc.staged.db.tmp"
    staged.write_bytes(b"synthetic staged copy")

    assert local_backup.daily_backup(str(tmp_path / "ledger.db")) is None

    assert not staged.exists() and today.exists()


def test_verify_that_cannot_fit_is_not_started_and_staged_remains(tmp_path, monkeypatch):
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    clock = _split_backup_clock(monkeypatch)
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 100.0,
                        raising=False)
    path = str(tmp_path / "ledger.db")
    assert local_backup.daily_backup(path, deadline=clock["now"] + 10.0) == "staged"
    (staged,) = backups.glob("ledger-*.staged.db.tmp")

    def forbidden(_path, _deadline):
        pytest.fail("verification started without its estimated window")
    monkeypatch.setattr(local_backup, "_valid", forbidden)

    assert local_backup.daily_backup(path, deadline=clock["now"] + 20.0) == "staged"
    assert staged.exists()


def test_only_the_newest_staged_copy_is_kept(tmp_path, monkeypatch):
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 100.0,
                        raising=False)
    today = time.strftime("%Y%m%d")
    older = backups / f"ledger-{today}-older.staged.db.tmp"
    newer = backups / f"ledger-{today}-newer.staged.db.tmp"
    older.write_bytes(b"old")
    newer.write_bytes(b"new")
    now = time.time()
    os.utime(older, (now - 10, now - 10))
    os.utime(newer, (now, now))

    assert local_backup.daily_backup(str(tmp_path / "ledger.db"),
                                    deadline=time.monotonic() + 20.0) == "staged"

    assert not older.exists() and newer.exists()


def test_stale_staged_copy_is_discarded_instead_of_published(tmp_path, monkeypatch):
    source = tmp_path / "ledger.db"
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    staged = backups / f"ledger-{time.strftime('%Y%m%d')}-abc.staged.db.tmp"
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(staged)) as dst:
        src.backup(dst)
    os.utime(staged, (1000.0, 1000.0))

    assert local_backup.daily_backup(str(source)) is None

    assert not staged.exists()


def test_staged_copy_is_discarded_after_a_day_even_without_a_newer_source(tmp_path, monkeypatch):
    """The staging file's disk use is bounded even when the ledger itself is quiet."""
    source = tmp_path / "ledger.db"
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    staged = backups / f"ledger-{time.strftime('%Y%m%d')}-abc.staged.db.tmp"
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(staged)) as dst:
        src.backup(dst)
    old = time.time() - local_backup.BACKUP_STAGED_STALE_S - 60
    os.utime(staged, (old, old))
    os.utime(source, (old, old))
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 1000.0,
                        raising=False)

    assert local_backup.daily_backup(str(source), deadline=time.monotonic() + 10.0) == "staged"

    assert not staged.exists()


def test_a_sidecar_appearing_during_staged_verify_discards_the_copy(tmp_path, monkeypatch):
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    clock = _split_backup_clock(monkeypatch)
    path = str(tmp_path / "ledger.db")
    assert local_backup.daily_backup(path, deadline=clock["now"] + 10.0) == "staged"
    (staged,) = backups.glob("ledger-*.staged.db.tmp")
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 0.0,
                        raising=False)
    valid = local_backup._valid

    def add_sidecar(candidate, deadline):
        if str(candidate) == str(staged):
            with open(str(staged) + "-wal", "wb") as sidecar:
                sidecar.write(b"synthetic wal")
        return valid(candidate, deadline)
    monkeypatch.setattr(local_backup, "_valid", add_sidecar)

    with pytest.raises(maintenance.MaintenanceError, match="backup_static_snapshot_required"):
        local_backup.daily_backup(path, deadline=clock["now"] + 30.0)

    assert not staged.exists() and not list(backups.glob("ledger-*.db"))


def test_corrupt_staged_copy_is_discarded_and_reported(tmp_path, monkeypatch):
    _ledger(tmp_path).close()
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    staged = backups / f"ledger-{time.strftime('%Y%m%d')}-abc.staged.db.tmp"
    staged.write_bytes(b"not a database")

    with pytest.raises(maintenance.MaintenanceError, match="backup_verify_failed"):
        local_backup.daily_backup(str(tmp_path / "ledger.db"))

    assert not staged.exists()


def test_ledger_staged_backup_present_tracks_the_completed_copy(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    staged = backups / f"ledger-{time.strftime('%Y%m%d')}-abc.staged.db.tmp"

    assert local_backup.ledger_staged_backup_present() is False
    staged.write_bytes(b"synthetic")
    assert local_backup.ledger_staged_backup_present() is True
    staged.unlink()
    assert local_backup.ledger_staged_backup_present() is False


def test_successful_backup_records_copy_and_verify_measurements(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    monkeypatch.setattr(local_backup, "BACKUP_MEASURE_MIN_BYTES", 0, raising=False)
    path = tmp_path / "ledger.db"
    _ledger(tmp_path).close()

    assert local_backup.daily_backup(str(path)) is None

    performance = tmp_path / "ledger-backup-performance.json"
    state = json.loads(performance.read_text())
    size = path.stat().st_size
    assert state["copy"]["bytes"] == size and state["copy"]["seconds"] >= 0
    assert state["verify"]["bytes"] == size and state["verify"]["seconds"] >= 0
    assert performance.stat().st_mode & 0o777 == 0o600
    assert local_backup.backup_time_needed_s(str(path)) == pytest.approx(
        local_backup.backup_copy_time_needed_s(str(path))
        + local_backup.backup_verify_time_needed_s(str(path)))


def test_backup_estimates_use_fresh_measurements_and_fall_back_when_state_is_bad(
        tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    path = tmp_path / "ledger.db"
    _ledger(tmp_path).close()
    size = path.stat().st_size
    performance = tmp_path / "ledger-backup-performance.json"

    def fallback():
        return (size / local_backup.BACKUP_RATE_BPS * local_backup.BACKUP_COPY_MEASURE_FACTOR
                + local_backup.BACKUP_MARGIN_S,
                size / local_backup.BACKUP_RATE_BPS * local_backup.BACKUP_VERIFY_FALLBACK_FACTOR
                + local_backup.BACKUP_VERIFY_MARGIN_S)

    copy_fallback, verify_fallback = fallback()
    assert local_backup.backup_copy_time_needed_s(str(path)) == pytest.approx(copy_fallback)
    assert local_backup.backup_verify_time_needed_s(str(path)) == pytest.approx(verify_fallback)
    performance.write_text("{broken")
    assert local_backup.backup_copy_time_needed_s(str(path)) == pytest.approx(copy_fallback)
    now = time.time()
    stale = {"copy": {"bytes": size * 2, "seconds": 4, "at": now},
             "verify": {"bytes": size * 2, "seconds": 8, "at": now}}
    performance.write_text(json.dumps(stale))
    assert local_backup.backup_copy_time_needed_s(str(path)) == pytest.approx(
        2.0 * local_backup.BACKUP_COPY_MEASURE_FACTOR + local_backup.BACKUP_MARGIN_S)
    assert local_backup.backup_verify_time_needed_s(str(path)) == pytest.approx(
        4.0 * local_backup.BACKUP_VERIFY_MEASURE_FACTOR + local_backup.BACKUP_VERIFY_MARGIN_S)
    stale["copy"]["at"] = now - 10
    stale["copy_failed"] = {"bytes": size * 2, "seconds": 4, "at": now}
    performance.write_text(json.dumps(stale))
    assert local_backup.backup_copy_time_needed_s(str(path)) == pytest.approx(
        2.0 * local_backup.BACKUP_COPY_FAILURE_FACTOR + local_backup.BACKUP_MARGIN_S)
    stale["copy_failed"]["at"] = now - local_backup.BACKUP_COPY_FAILURE_MAX_AGE_S - 1
    performance.write_text(json.dumps(stale))
    assert local_backup.backup_copy_time_needed_s(str(path)) == pytest.approx(
        2.0 * local_backup.BACKUP_COPY_MEASURE_FACTOR + local_backup.BACKUP_MARGIN_S)
    stale["copy"]["at"] = stale["verify"]["at"] = (
        now - local_backup.BACKUP_MEASUREMENT_MAX_AGE_S - 1)
    performance.write_text(json.dumps(stale))
    assert local_backup.backup_copy_time_needed_s(str(path)) == pytest.approx(copy_fallback)
    assert local_backup.backup_verify_time_needed_s(str(path)) == pytest.approx(verify_fallback)


def test_validated_backup_without_marker_rearms_the_fast_path(tmp_path, monkeypatch):
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    path = str(tmp_path / "ledger.db")
    _ledger(tmp_path).close()
    assert local_backup.daily_backup(path) is None
    (made,) = backups.glob("ledger-*.db")
    marker = made.with_name(made.name + ".ok")
    marker.unlink()                 # a same-day backup from before the marker
    checks = []
    real = local_backup.valid_mcs_db
    monkeypatch.setattr(local_backup, "valid_mcs_db",
                        lambda *a, **k: checks.append(1) or real(*a, **k))
    assert local_backup.daily_backup(path) is None
    assert marker.exists() and len(checks) == 1
    assert local_backup.daily_backup(path) is None
    assert len(checks) == 1         # the next tick skips the full check


def test_same_day_backup_recheck_budgets_only_the_check(tmp_path, monkeypatch):
    """A markerless same-day copy needs only quick_check time for its own
    revalidation; the replacement copy is budgeted only if that check fails."""
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    path = str(tmp_path / "ledger.db")
    _ledger(tmp_path).close()
    assert local_backup.daily_backup(path) is None
    (made,) = backups.glob("ledger-*.db")
    made.with_name(made.name + ".ok").unlink()

    monkeypatch.setattr(local_backup, "backup_copy_time_needed_s", lambda _p: 1000.0,
                        raising=False)
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 10.0,
                        raising=False)
    valid = local_backup._valid
    check_deadlines = []

    def checked(candidate, deadline):
        check_deadlines.append(deadline)
        return valid(candidate, deadline)
    monkeypatch.setattr(local_backup, "_valid", checked)
    deadline = time.monotonic() + 100.0

    assert local_backup.daily_backup(path, deadline=deadline) is None
    assert len(check_deadlines) == 1
    assert check_deadlines[0] == pytest.approx(
        deadline - local_backup.BACKUP_CHECK_SLACK_S)


def test_same_day_backup_recheck_is_not_started_outside_the_check_window(tmp_path, monkeypatch):
    """A scan whose own estimate cannot fit is not started; the replacement
    budget is then decided separately instead of spending the window on it."""
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    path = str(tmp_path / "ledger.db")
    _ledger(tmp_path).close()
    assert local_backup.daily_backup(path) is None
    (made,) = backups.glob("ledger-*.db")
    made.with_name(made.name + ".ok").unlink()

    monkeypatch.setattr(local_backup, "backup_copy_time_needed_s", lambda _p: 1000.0,
                        raising=False)
    monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 50.0,
                        raising=False)

    def forbidden(candidate, deadline):
        if str(candidate) == str(made):
            pytest.fail("same-day recheck started without its estimated window")
        return False
    monkeypatch.setattr(local_backup, "_valid", forbidden)

    assert local_backup.daily_backup(path, deadline=time.monotonic() + 20.0) \
        == "skipped_deadline"

# ---------- M1: child and LINE WORKS logs rotate ----------

def test_default_rotation_keeps_child_logs_and_skips_shared_links(tmp_path, monkeypatch):
    import run_log
    home = tmp_path / "mcs"
    data = home / "data"
    (data / "lineworks_state").mkdir(parents=True)
    monkeypatch.setattr(maintenance, "HOME", str(home))
    monkeypatch.setattr(maintenance, "LOG_MAX", 3)
    child = data / "extract-0.log"
    service = data / "lineworks_state" / "service.stderr.log"
    outside = tmp_path / "outside.log"
    for path in (child, service, outside):
        path.write_bytes(b"synthetic old writer output\n")
    (data / "linked.log").symlink_to(outside)
    run_log.append(data, b"canonical output\n")
    run_log.enable_rotation(data, legacy_writers_closed=True)
    result = maintenance.rotate_log()
    assert result["rotated"]
    assert (data / result["archive"]).read_bytes() == b"canonical output\n"
    assert (data / run_log.LOG).read_bytes() == b""
    assert child.read_bytes() == service.read_bytes() == outside.read_bytes() == b"synthetic old writer output\n"
    assert not (data / "extract-0.log.1").exists()
    assert not (data / "linked.log.1").exists()


# ---------- retention ----------

def _seed_history(db, now):
    old, new = now - 100 * DAY, now - DAY
    rows = [(old, old, "ok"), (old, old, "ok"), (old, old, "failed"),
            (new, new, "ok")]
    for started, finished, status in rows:
        db.db.execute("INSERT INTO runs(started_at,finished_at,status) VALUES(?,?,?)",
                      (started, finished, status))
    db.db.execute("INSERT INTO read_marks(project_id,snapshot_ts,marked_at,status) "
                  "VALUES(1,1,?,'confirmed'),(1,2,?,'confirmed')", (old, new))
    for kind, state, at in (("session_expired", "accepted", old),
                            ("run_failed", "accepted", old),
                            ("run_failed", "pending", old),
                            ("session_expired", "accepted", new),
                            ("new_messages", "accepted", old),
                            ("semantic_notice", "accepted", old)):
        db.db.execute("INSERT INTO notify_outbox(kind,payload,state,created_at,"
                      "updated_at) VALUES(?,'{}',?,?,?)", (kind, state, at, at))
    for kind, age in (("semantic_drain_run", 40 * DAY), ("semantic_drain_run", DAY),
                      ("semantic_usage", 8 * DAY), ("semantic_usage", 60),
                      ("cloud_usage_result", 63 * DAY), ("cloud_usage_result", DAY),
                      ("semantic_bundle", 400 * DAY)):
        meta = json.dumps({"operation": "classification", "jev_requests": 1,
                           "reserved": True}) if kind == "semantic_usage" else None
        db.db.execute("INSERT INTO artifacts(kind,content,meta,created_at) "
                      "VALUES(?,'{}',?,?)", (kind, meta, now - age))
    import inference_version
    current = json.dumps({inference_version.VERSION_KEY: inference_version.CURRENT_VERSION})
    for project_id, meta, age in (
            (1, '{}', 50 * DAY), (1, '{}', 40 * DAY), (1, current, 40 * DAY),
            (2, '{}', 40 * DAY), (3, '{}', DAY),
            (4, '{}', 60 * DAY), (4, '{"old": 2}', 50 * DAY)):  # no current-generation row
        db.db.execute("INSERT INTO artifacts(kind,project_id,content,meta,created_at) "
                      "VALUES('patient_rollup',?,'{}',?,?)", (project_id, meta, now - age))
    db.db.commit()


def test_prune_history_keeps_references_and_audit_rows(tmp_path):
    db = _ledger(tmp_path)
    now = time.time()
    db.save_messages([_message(1, body="a")])
    db.save_messages([_message(1, body="edited")])   # message_revisions rows
    _seed_history(db, now)
    unknown_usage = db.db.execute("INSERT INTO artifacts(kind,content,created_at) "
                                  "VALUES('semantic_usage','{}',?)", (now - 100 * DAY,)).lastrowid
    referenced = db.db.execute(
        "SELECT event_id FROM notify_outbox WHERE kind='run_failed' "
        "AND state='accepted'").fetchone()[0]
    db.db.execute("INSERT INTO notification_task_reminders(request_id,stage,"
                  "due_date,event_id,created_at) VALUES(1,'due','d',?,0)",
                  (referenced,))
    db.db.commit()
    revisions = db.db.execute("SELECT COUNT(*) FROM message_revisions").fetchone()[0]
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as con:
        out = history_retention.prune_history(con, now)
    assert out == {"runs": 2, "read_marks": 1, "alerts": 1,
                   "unsent_renders": 0, "view_manifests": 0,
                   "drain_runs": 1, "usage_receipts": 1, "cloud_usage_receipts": 1,
                   "patient_rollups": 2, "analysis_artifacts": 0}
    assert sorted(r[0] for r in db.db.execute("SELECT status FROM runs")) \
        == ["failed", "ok"]           # newest per status survives
    left = {(r[0], r[1]) for r in db.db.execute(
        "SELECT kind,state FROM notify_outbox")}
    assert ("run_failed", "accepted") in left      # still referenced
    assert ("run_failed", "pending") in left       # unfinished
    assert ("new_messages", "accepted") in left    # dedupe evidence
    assert ("semantic_notice", "accepted") in left
    assert db.db.execute("SELECT COUNT(*) FROM artifacts WHERE kind='semantic_bundle'"
                         ).fetchone()[0] == 1
    # Per patient: the current generation plus only the newest older-generation fallback.
    kept = {(r[0], r[1], round((now - r[2]) / DAY)) for r in db.db.execute(
        "SELECT project_id,meta,created_at FROM artifacts WHERE kind='patient_rollup'")}
    import inference_version
    current = json.dumps({inference_version.VERSION_KEY: inference_version.CURRENT_VERSION})
    assert kept == {(1, '{}', 40), (1, current, 40), (2, '{}', 40), (3, '{}', 1), (4, '{"old": 2}', 50)}
    assert [r[0] for r in db.db.execute(
        "SELECT created_at FROM artifacts WHERE kind='cloud_usage_result'"
    )] == [now - DAY]
    assert db.db.execute("SELECT COUNT(*) FROM message_revisions"
                         ).fetchone()[0] == revisions > 0
    assert db.db.execute("SELECT meta FROM artifacts WHERE artifact_id=?", (unknown_usage,)).fetchone()[0] is None
    assert db.db.execute("SELECT COUNT(*) FROM artifacts WHERE kind='semantic_usage'").fetchone()[0] == 2
    db.close()


def test_held_sends_pinning_old_attachments_are_counted(tmp_path):
    db = _ledger(tmp_path)
    now = time.time()
    db.db.execute("INSERT INTO messages(message_id,project_id) VALUES(7,1)")
    db.db.execute("INSERT INTO attachments(message_id,file_id,local_path,bytes,state,"
                  "downloaded_at) VALUES(7,'f','/x',10,'downloaded',?)", (now - 60 * DAY,))
    db.db.execute("INSERT INTO notify_outbox(kind,payload,state,next_try,created_at) "
                  "VALUES('new_messages',?,'failed',NULL,?)",
                  (json.dumps({"message_ids": [7]}), now - 40 * DAY))
    db.db.commit()
    assert maintenance.held_pinned_attachments(db.db, now) == {"count": 1, "bytes": 10}
    assert maintenance.held_pinned_attachments(db.db, now - 20 * DAY)["count"] == 0
    db.close()


# ---------- M3: daily upkeep ----------

def test_db_maintenance_runs_daily_and_weekly_once(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(1)])
    _seed_history(db, time.time())
    db.close()
    monkeypatch.setattr(maintenance, "DB_MAINT_STATE", str(tmp_path / "maint.json"))
    path = str(tmp_path / "ledger.db")
    out = maintenance.db_maintenance(path)
    assert out["pruned"]["runs"] == 2 and out["fts"] == "optimized"
    assert out["checkpoint"]["busy"] == 0
    assert maintenance.db_maintenance(path) is None          # done for today
    state = json.loads((tmp_path / "maint.json").read_text())
    assert maintenance.db_maintenance(path, now=state["daily_at"] + DAY + 1) \
        .get("fts") is None                                  # weekly only
    assert oct((tmp_path / "maint.json").stat().st_mode & 0o777) == "0o600"


def test_a_checkpoint_held_off_by_a_reader_is_retried_next_tick(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(1)])
    db.close()
    monkeypatch.setattr(maintenance, "DB_MAINT_STATE", str(tmp_path / "maint.json"))
    path = str(tmp_path / "ledger.db")
    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM messages").fetchone()
    writer = sqlite3.connect(path)
    with writer:
        writer.execute("UPDATE messages SET sender_name='synthetic' WHERE message_id=1")
    writer.close()
    out = maintenance.db_maintenance(path)
    assert out["checkpoint"]["busy"] != 0
    assert json.loads((tmp_path / "maint.json").read_text())["checkpoint_pending"] is True
    reader.rollback()
    reader.close()
    out = maintenance.db_maintenance(path)              # same day: checkpoint only
    assert out == {"checkpoint": {"busy": 0, "log": 0, "done": 0}}
    assert "checkpoint_pending" not in json.loads((tmp_path / "maint.json").read_text())
    assert maintenance.db_maintenance(path) is None


def test_a_checkpoint_that_raises_is_still_retried(tmp_path, monkeypatch):
    _ledger(tmp_path).close()
    monkeypatch.setattr(maintenance, "DB_MAINT_STATE", str(tmp_path / "maint.json"))
    real = sqlite3.connect

    class Failing:
        def __init__(self, con):
            self._con = con

        def __getattr__(self, name):
            return getattr(self._con, name)

        def __enter__(self):
            return self._con.__enter__()

        def __exit__(self, *exc):
            return self._con.__exit__(*exc)

        def execute(self, sql, *args):
            if "wal_checkpoint" in sql:
                raise sqlite3.OperationalError("synthetic I/O error")
            return self._con.execute(sql, *args)
    monkeypatch.setattr(maintenance.sqlite3, "connect",
                        lambda *a, **k: Failing(real(*a, **k)))
    path = str(tmp_path / "ledger.db")
    with pytest.raises(sqlite3.OperationalError):
        maintenance.db_maintenance(path)
    state = json.loads((tmp_path / "maint.json").read_text())
    assert state["checkpoint_pending"] is True and "daily_at" in state
    monkeypatch.setattr(maintenance.sqlite3, "connect", real)
    assert maintenance.db_maintenance(path)["checkpoint"]["busy"] == 0


def test_db_maintenance_waits_for_time(tmp_path, monkeypatch):
    _ledger(tmp_path).close()
    monkeypatch.setattr(maintenance, "DB_MAINT_STATE", str(tmp_path / "maint.json"))
    assert maintenance.db_maintenance(
        str(tmp_path / "ledger.db"), deadline=time.monotonic() + 1) \
        == {"skipped": "deadline"}
    assert not (tmp_path / "maint.json").exists()


# ---------- low: a killed worker is reaped within a bound ----------

def test_reap_returns_when_a_descendant_keeps_the_pipe(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_process, "REAP_TIMEOUT_S", 0.5)
    ready = tmp_path / "descendant-ready"
    descendant = ("from pathlib import Path; import sys, time; "
                  "Path(sys.argv[1]).write_text('ready'); time.sleep(30)")
    code = ("import subprocess, sys, time; "
            f"subprocess.Popen([sys.executable, '-c', {descendant!r}, {str(ready)!r}]); "
            "time.sleep(30)")
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)
    try:
        # Prove that the pipe is inherited before exercising the reap bound.
        ready_deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < ready_deadline:
            assert proc.poll() is None, "synthetic parent exited before readiness"
            time.sleep(0.01)
        assert ready.is_file(), "synthetic descendant must have started"
        proc.kill()
        started = time.monotonic()
        worker_process.reap_worker(proc)
        assert time.monotonic() - started < 5
    finally:
        with suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()

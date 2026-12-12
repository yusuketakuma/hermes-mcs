"""A failed tick still keeps the local daily backup, and an unread walk
cut by the deadline records the patients it never fetched. Synthetic
ledger and adapter stubs only; no MCS request, Keychain or send."""
import collection_stages
import session_recovery
import command_drain
import health_report
import mcs_contract
import os
import sys
import time
from types import SimpleNamespace
from datetime import datetime

import pytest

import ledger
import local_backup
import maintenance
import mcs_adapter
import notify_flush
import run_check
from run_check_stage_testkit import _patch_run_check
from ingest_testkit import _message, _unread_patient, _ledger, _att, _msg_at


def _tick_world(tmp_path, monkeypatch, failure, *, overdue):
    """A full tick whose unread listing fails with ``failure``."""
    calls = []

    class Adapter(mcs_adapter.MCSAdapter):
        def _get(self, path, params=None, extend_session=True):
            calls.append(path)
            raise failure

        def _request(self, *args, **kwargs):
            pytest.fail("external request forbidden")

    data = tmp_path / "data"
    (data / "backups").mkdir(parents=True)
    config = tmp_path / "config.json"
    config.write_text('{"deep_history":false}', encoding="utf-8")
    for name, value in {
        "HOME": tmp_path, "DB": data / "ledger.db",
        "ATTACH_DIR": data / "attachments", "LOCKFILE": data / "run.lock",
        "CONF_PATH": config, "CACHE": tmp_path / "absent-token.json",
        "HEALTH_FILE": data / "health.json",
    }.items():
        _patch_run_check(monkeypatch, name, str(value))
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(data / "backups"))
    for name, value in {
        "SNAPSHOT_DIR": data / "snapshots", "LOGFILE": data / "run.log",
    }.items():
        monkeypatch.setattr(maintenance, name, str(value))
    if overdue:
        old = data / "backups" / "ledger-20000101.db"
        old.write_bytes(b"synthetic old backup")
        stamp = time.time() - local_backup.BACKUP_OVERDUE_S - 3600
        os.utime(old, (stamp, stamp))
    backups = []
    monkeypatch.setattr(local_backup, "daily_backup",
                        lambda db: backups.append(db) or "ok")
    drain = command_drain.drain_commands
    monkeypatch.setattr(command_drain, "drain_commands", lambda db, result:
                        drain(db, result, str(data / "cmd")))
    monkeypatch.setattr(run_check, "MCSAdapter", Adapter)
    monkeypatch.setattr(session_recovery, 'attempt_relogin',
                        lambda *a, **k: "keychain_locked")
    monkeypatch.setattr(notify_flush, "flush", lambda *a, **k:
                        pytest.fail("notification forbidden"))
    monkeypatch.setattr(sys, "argv", ["run_check", "--no-notify", "--no-backfill"])
    return calls, backups


FAILURES = {
    "mcs_error": (mcs_contract.MCSError("network_error", retryable=True), 1),
    "session": (mcs_contract.SessionExpired("session_expired"), 2),
    "crash": (RuntimeError("synthetic crash"), 1),
}


@pytest.mark.parametrize("kind", sorted(FAILURES))
def test_overdue_backup_still_runs_when_mcs_fails(tmp_path, monkeypatch, capsys, kind):
    failure, code = FAILURES[kind]
    calls, backups = _tick_world(tmp_path, monkeypatch, failure, overdue=True)
    assert run_check.main() == code
    capsys.readouterr()
    assert backups == [run_check.DB]                  # the local backup is kept
    assert calls == ["/projects"]                     # no extra MCS request


@pytest.mark.parametrize("kind", sorted(FAILURES))
def test_failed_tick_without_a_backup_makes_the_first_copy(tmp_path, monkeypatch,
                                                           capsys, kind):
    failure, code = FAILURES[kind]
    calls, backups = _tick_world(tmp_path, monkeypatch, failure, overdue=False)
    assert run_check.main() == code                   # exit codes unchanged
    capsys.readouterr()
    assert backups == [run_check.DB]  # no backup yet means the first copy is due
    assert calls == ["/projects"]


def test_backup_failure_after_mcs_failure_keeps_the_run_result(tmp_path, monkeypatch,
                                                              capsys):
    failure, code = FAILURES["mcs_error"]
    _tick_world(tmp_path, monkeypatch, failure, overdue=True)

    def broken(db):
        raise maintenance.MaintenanceError("backup_verify_failed")
    monkeypatch.setattr(local_backup, "daily_backup", broken)
    assert run_check.main() == code
    out = capsys.readouterr().out
    assert "backup: backup_verify_failed" in out and "network_error" in out


# ---------- unread walk cut by the deadline ----------

def test_patients_never_fetched_before_the_deadline_are_incomplete(tmp_path, monkeypatch):
    db = ledger.Ledger(str(tmp_path / "ledger.db"))
    clock = {"now": 0.0}
    monkeypatch.setattr(run_check.time, "monotonic", lambda: clock["now"])
    fetched = []

    def fetch(pid, ts):
        fetched.append(pid)
        clock["now"] = 10.0                          # the deadline passes here
        return mcs_contract.MessageBatch(messages=[], reached=True)
    adapter = SimpleNamespace(
        list_unread=lambda: mcs_contract.UnreadSnapshot(
            timestamp=123, patients=[_unread_patient(1), _unread_patient(2),
                                     _unread_patient(3)]),
        fetch_unread_messages=fetch,
        fetch_unread_replies=lambda *_: mcs_contract.ReplyBatch([], []),
        mark_patient_read=lambda *a, **k: pytest.fail("no ack"))
    result = {"errors": [], "incomplete": [], "messages": 0,
              "new_messages": 0, "marked_read": []}
    collection_stages.stage_unread(adapter, db, result,
                           5.0, db.begin_run(None), mark_read=False)
    assert fetched == [1]
    assert result["incomplete"] == [2, 3]
    assert "deadline_exceeded" in result["errors"]
    assert health_report.collection(result)["collection"] == "incomplete"
    # nothing is recorded about them: never fetched is not 'no messages'
    assert db.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    db.close()


def test_an_unread_walk_within_the_deadline_stays_complete(tmp_path):
    db = ledger.Ledger(str(tmp_path / "ledger.db"))
    adapter = SimpleNamespace(
        list_unread=lambda: mcs_contract.UnreadSnapshot(
            timestamp=123, patients=[_unread_patient(1)]),
        fetch_unread_messages=lambda *_: mcs_contract.MessageBatch(
            messages=[_message(unread=True)], reached=True),
        fetch_unread_replies=lambda *_: mcs_contract.ReplyBatch([], []),
        mark_patient_read=lambda *a, **k: None)
    result = {"errors": [], "incomplete": [], "messages": 0,
              "new_messages": 0, "marked_read": []}
    collection_stages.stage_unread(adapter, db, result,
                           time.monotonic() + 30, db.begin_run(None), mark_read=False)
    assert result["incomplete"] == [] and result["errors"] == []
    assert health_report.collection(result)["collection"] == "ok"
    db.close()


# ---------- the failure epilogue itself cannot write the run row ----------

@pytest.mark.parametrize("kind", sorted(FAILURES))
def test_run_row_write_failure_still_writes_health_and_keeps_exit_code(
        tmp_path, monkeypatch, capsys, kind):
    import sqlite3
    failure, code = FAILURES[kind]
    _tick_world(tmp_path, monkeypatch, failure, overdue=False)
    real = ledger.Ledger.finish_run

    def locked(self, run_id, status, *a, **k):
        if status in ("failed", "session_expired"):
            raise sqlite3.OperationalError("database is locked")
        return real(self, run_id, status, *a, **k)
    monkeypatch.setattr(ledger.Ledger, "finish_run", locked)
    assert run_check.main() == code
    out = capsys.readouterr().out
    assert "run_record_failed" in out
    assert os.path.exists(health_report.HEALTH_FILE)


@pytest.mark.parametrize("held", [True, False])
def test_run_lock_lost_keeps_its_write_contract_when_the_record_fails(
        tmp_path, monkeypatch, capsys, held):
    import sqlite3
    _tick_world(tmp_path, monkeypatch, AssertionError("unused"), overdue=True)

    def lose_lock(*a, **k):
        raise run_check.RunLockLost(held=held)
    monkeypatch.setattr(run_check, "_stage_fetch", lose_lock)
    writes = []
    real = ledger.Ledger.finish_run

    def record(self, run_id, status, *a, **k):
        writes.append(status)
        if status == "partial":
            raise sqlite3.OperationalError("database is locked")
        return real(self, run_id, status, *a, **k)
    monkeypatch.setattr(ledger.Ledger, "finish_run", record)
    backups = []
    monkeypatch.setattr(local_backup, "daily_backup", lambda db: backups.append(db) or "ok")
    assert run_check.main() == 1
    out = capsys.readouterr().out
    assert backups == []                               # never housekeeping on lock loss
    if held:
        assert writes == ["partial"] and "run_record_failed" in out
        assert os.path.exists(health_report.HEALTH_FILE)    # health only
    else:
        assert writes == [] and not os.path.exists(health_report.HEALTH_FILE)


def test_housekeeping_does_not_start_attachment_prune_after_the_deadline(monkeypatch):
    import recovery_postcheck
    import run_check_housekeeping
    import snapshots

    monkeypatch.setattr(snapshots, "snapshot_work_deadline", lambda deadline, _db: deadline)
    monkeypatch.setattr(run_check_housekeeping.local_backup, "daily_backup",
                        lambda *_a, **_k: "skipped_deadline")
    monkeypatch.setattr(run_check_housekeeping.local_backup, "daily_homecare_backup",
                        lambda **_k: None)
    monkeypatch.setattr(recovery_postcheck, "verify_pending", lambda: None)
    monkeypatch.setattr(run_check_housekeeping.maintenance, "db_maintenance",
                        lambda *_a, **_k: None)
    monkeypatch.setattr(run_check_housekeeping.local_backup, "prune_operation_backups",
                        lambda *_a, **_k: 0)
    monkeypatch.setattr(run_check_housekeeping.maintenance, "prune_leftovers", lambda: 0)
    calls = []
    monkeypatch.setattr(run_check_housekeeping.maintenance, "prune_attachments",
                        lambda db: calls.append(db) or 0)

    run_check_housekeeping.housekeeping(
        {"errors": []}, db="synthetic.db", deadline=time.monotonic() - 1.0)

    assert calls == []


# Regressions: attachment 401 on an expired session, and the self-probe
# dropping a latest post in the same second as the stored watermark.
def _states(db):
    return [tuple(r) for r in db.db.execute(
        "SELECT state,attempts FROM attachments")]


def _raise_401(*a):
    raise mcs_contract.MCSError("http_error", status=401)


def test_expired_session_401_keeps_attachment_pending(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    m = _message()
    m.attachments = [_att("file0")]
    db.save_messages([m])
    monkeypatch.setattr(collection_stages, 'ATTACH_DIR', str(tmp_path))
    monkeypatch.setattr(health_report, 'attachment_free_mb', lambda path=None: 10000)  # independent of the host's free disk
    adapter = SimpleNamespace(download=_raise_401,
                              _probe_session_ok=lambda: False)
    with pytest.raises(mcs_contract.SessionExpired):
        collection_stages.stage_attachments(adapter, db, {"errors": []},
                                    time.monotonic() + 100)
    assert _states(db) == [("pending", 0)]
    db.close()


def test_401_with_live_session_is_recorded(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    m = _message()
    m.attachments = [_att("file0")]
    db.save_messages([m])
    monkeypatch.setattr(collection_stages, 'ATTACH_DIR', str(tmp_path))
    monkeypatch.setattr(health_report, 'attachment_free_mb', lambda path=None: 10000)  # independent of the host's free disk
    adapter = SimpleNamespace(download=_raise_401,
                              _probe_session_ok=lambda: True)
    result = {"errors": []}
    collection_stages.stage_attachments(adapter, db, result, time.monotonic() + 100)
    assert _states(db) == [("failed", 1)]
    db.close()


def test_self_probe_stores_same_second_latest_post(tmp_path):
    db = _ledger(tmp_path)
    ts = "2026-10-04T00:00:00+09:00"
    db.upsert_patient_info(_unread_patient(90))
    db.save_messages([_msg_at(100, 90, ts, unread=False)])
    own = _msg_at(101, 90, ts, unread=False)

    class Adapter:
        def fetch_latest(self, pid):
            return {"message_id": 101, "is_self_only": True}

        def fetch_history(self, pid, since, max_pages=10, start_page=1):
            # mirror MCSAdapter.fetch_history: items with ts <= since drop
            keep = [x for x in [own] if datetime.fromisoformat(x.posted_at).timestamp() > since]
            return mcs_contract.MessageBatch(keep, pages=1, reached=True)

    result = {"errors": [], "new_messages": 0}
    collection_stages.stage_self_probe(Adapter(), db, result,
                               time.monotonic() + 300, run_id=1)
    assert db.has_message(101)
    assert result["new_messages"] == 1
    assert db.probe_marker(90) in (None, 101)
    db.close()


@pytest.mark.parametrize('diagnostic_failure', [False, True])
def test_sqlite_crash_exports_fixed_fields_without_exception_text(
        tmp_path, monkeypatch, capsys, diagnostic_failure):
    import json
    import sqlite3

    secret = 'SYNTHETIC_PATIENT_AND_TOKEN_NEVER_EXPORT'
    failure = sqlite3.OperationalError(secret)
    failure._mcs_message_write_failure = {
        'phase': 'message_write_reserve', 'sqlite_errorcode': sqlite3.SQLITE_BUSY,
        'sqlite_errorname': 'SQLITE_BUSY', 'transaction_open_before': False,
        'elapsed_s': .01, 'at': 100., 'body': secret,
    }
    _tick_world(tmp_path, monkeypatch, failure, overdue=False)
    if diagnostic_failure:
        def broken(_value):
            raise RuntimeError(secret)
        monkeypatch.setattr(run_check, 'message_write_failure_diagnostic', broken)
    assert run_check.main() == 1
    output = capsys.readouterr().out
    assert secret not in output
    result = json.loads(output.splitlines()[-1])
    assert result['ok'] is False and 'crash: OperationalError' in result['errors']
    if diagnostic_failure:
        assert result['sqlite_failure'] is None
    else:
        assert result['sqlite_failure'] == {
            'phase': 'message_write_reserve', 'sqlite_errorcode': sqlite3.SQLITE_BUSY,
            'sqlite_errorname': 'SQLITE_BUSY', 'transaction_open_before': False,
            'elapsed_s': .01, 'at': 100.,
        }


def test_report_open_transaction_recovers_a_leaked_transaction():
    """A leaked transaction is rolled back so _fail_run/_write_health still record."""
    class FakeDB:
        in_transaction = True
        def __init__(self):
            self.calls = []
        def rollback(self):
            self.calls.append("rollback")
            self.in_transaction = False
    db = FakeDB()
    result = {"errors": [], "ok": True}
    assert run_check._report_open_transaction(SimpleNamespace(db=db), result) is False
    assert db.calls == ["rollback"]
    assert result["errors"] == ["tick: transaction_open_rolled_back"]
    assert result["ok"] is True


def test_report_open_transaction_still_suppresses_when_rollback_fails(capsys):
    class FakeDB:
        in_transaction = True
        def rollback(self):
            raise RuntimeError("synthetic lock")
    result = {"errors": [], "ok": True}
    assert run_check._report_open_transaction(SimpleNamespace(db=FakeDB()), result) is True
    assert result["errors"] == ["tick: transaction_open"]
    assert result["ok"] is False
    assert "transaction_open" in capsys.readouterr().out


def test_rotate_logs_surfaces_rotation_refusal(monkeypatch):
    """A refused rotation (rotation never enabled) reaches run errors instead
    of staying invisible, so a fresh state cannot silently disable rotation."""
    monkeypatch.setattr(maintenance, "rotate_log",
                        lambda: {"rotated": False, "reason": "legacy_writers_unknown"})
    result = {"errors": []}
    run_check._rotate_logs(result)
    assert result["errors"] == ["log_rotate: legacy_writers_unknown"]


def test_rotate_logs_quiet_when_under_cap_or_rotated(monkeypatch):
    monkeypatch.setattr(maintenance, "rotate_log", lambda: {"rotated": False})
    result = {"errors": []}
    run_check._rotate_logs(result)
    assert result["errors"] == []
    monkeypatch.setattr(maintenance, "rotate_log", lambda: None)
    run_check._rotate_logs(result)
    assert result["errors"] == []

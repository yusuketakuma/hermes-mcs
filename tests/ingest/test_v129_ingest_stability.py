"""v1.0.29 ingest stability: a constraint error quarantines one data/cmd
command, crash sites carry type + file:line only, rotation runs every
tick, and health carries fixed-code early warnings with counts only.
Synthetic files + a temp DB only."""
import json
import os
import sqlite3
import uuid

import pytest

import health_report
import collection_diagnostics
import command_drain
import local_backup
import maintenance
import run_check
from common_testkit import ledger_fixture


db = ledger_fixture(name="db")


def _command(path):
    path.write_text(json.dumps({
        "version": 1, "cmd": "ops.retry", "command_id": str(uuid.uuid4()),
        "actor": "operator:synthetic", "human_confirmed": True, "job_id": 1}))


def test_constraint_error_quarantines_the_command_and_the_next_one_runs(db, tmp_path, monkeypatch):
    import mcs_requests
    cmd = tmp_path / "cmd"
    cmd.mkdir()
    _command(cmd / "a.json")
    _command(cmd / "b.json")
    calls = []

    def apply(ledger, req):
        calls.append(req["command_id"])
        if len(calls) == 1:
            raise sqlite3.IntegrityError("synthetic constraint")
        return {"outcome": "applied"}

    monkeypatch.setattr(mcs_requests, "apply_command", apply)
    result = {"errors": []}
    command_drain.drain_commands(db, result, cmd_dir=str(cmd))
    assert len(calls) == 2
    assert sorted(p.name for p in cmd.iterdir()) == ["a.json.invalid"]
    assert result["errors"] == ["cmd_invalid: apply_failed IntegrityError"]


def test_api_misuse_error_propagates_and_keeps_the_command(db, tmp_path, monkeypatch):
    import mcs_requests
    cmd = tmp_path / "cmd"
    cmd.mkdir()
    _command(cmd / "a.json")

    def apply(ledger, req):
        raise sqlite3.ProgrammingError("Cannot operate on a closed database.")

    monkeypatch.setattr(mcs_requests, "apply_command", apply)
    with pytest.raises(sqlite3.ProgrammingError):
        command_drain.drain_commands(db, {"errors": []}, cmd_dir=str(cmd))
    assert sorted(p.name for p in cmd.iterdir()) == ["a.json"]


def test_crash_site_is_type_and_innermost_basename_line():
    def inner():
        raise RuntimeError("/Users/someone/secret text")
    try:
        inner()
    except RuntimeError as e:
        site = collection_diagnostics.crash_site(e)
    assert site.startswith("RuntimeError@test_v129_ingest_stability.py:")
    assert site.rsplit(":", 1)[1].isdigit()
    assert "secret" not in site and "/" not in site


def test_rotation_runs_even_when_housekeeping_is_not_due(monkeypatch):
    rotated = []
    monkeypatch.setattr(maintenance, "rotate_log", lambda: rotated.append(1))
    monkeypatch.setattr(local_backup, "backup_overdue", lambda: False)
    monkeypatch.setattr(run_check, "_housekeeping", lambda r: pytest.fail("not due"))
    result = {"errors": []}
    run_check._overdue_housekeeping(result)
    assert rotated == [1] and result["errors"] == []


def test_early_warnings_are_codes_and_numbers_only(db, tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "cmd").mkdir(parents=True, exist_ok=True)
    (data / "cmd" / "x.json.invalid").write_text("{}")
    monkeypatch.setattr(health_report, "HOME", str(tmp_path))
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "ledger-20260101.db").write_bytes(b"x" * 10)
    (backups / "hand-copy.db").write_bytes(b"y" * 7)
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    monkeypatch.setattr(maintenance, "SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    monkeypatch.setattr(health_report, "WAL_WARN_BYTES", -1)
    monkeypatch.setattr(health_report, "disk_floor_mb", lambda: 512)
    monkeypatch.setattr(health_report, "prev_health",
                        lambda: {"snapshot_verify_slow_runs": 1})
    main = next(r for r in db.db.execute("PRAGMA database_list") if r[1] == "main")[2]
    if not os.path.exists(main + "-wal"):
        with open(main + "-wal", "ab"):
            pass
    result = {"snapshot_timing": {"copy_s": 1.0, "verify_s": 7.0, "budget_s": 10.0}}
    free = 512 + health_report.ATTACH_DISK_MARGIN_MB + 1
    out = health_report.early_warnings(db.db, result, free)
    assert out["cmd_quarantined"] == 1
    assert isinstance(out["ledger_wal_bytes"], int)
    assert out["snapshot_verify_slow_runs"] == 2
    assert out["manual_backup_bytes"] == 7
    assert out["warnings"] == ["cmd_quarantined", "ledger_wal_large",
                               "snapshot_verify_near_budget", "disk_space_low_soon"]
    assert str(tmp_path) not in json.dumps(out)
    # a fast verify resets the streak; no publish carries it forward
    result["snapshot_timing"]["verify_s"] = 1.0
    assert health_report.early_warnings(db.db, result, None)["snapshot_verify_slow_runs"] == 0
    assert health_report.early_warnings(db.db, {}, None)["snapshot_verify_slow_runs"] == 1
    assert os.path.exists(backups / "hand-copy.db")       # never deleted


@pytest.mark.parametrize("age, stale", [(None, False), (1800.0, False),
                                        (health_report.SNAPSHOT_STALE_WARN_S + 1, True)])
def test_early_warnings_report_published_snapshot_age(db, tmp_path, monkeypatch, age, stale):
    monkeypatch.setattr(health_report, "HOME", str(tmp_path))
    monkeypatch.setattr(health_report, "prev_health", lambda: {})
    monkeypatch.setattr(maintenance, "snapshot_published_age_s", lambda: age)
    out = health_report.early_warnings(db.db, {}, None)
    assert out["snapshot_age_s"] == (None if age is None else round(age))
    assert ("snapshot_stale" in out["warnings"]) is stale


def test_quarantine_count_reads_only_the_queues_and_is_bounded(tmp_path, monkeypatch):
    data = tmp_path / "data"
    for queue in ("cmd", "cmd_int", "cmd_results"):
        (data / queue).mkdir(parents=True)
    (data / "cmd" / "a.json.invalid").write_text("{}")
    (data / "cmd_int" / "b.json.invalid").write_text("{}")
    (data / "cmd_results" / "c.json.invalid").write_text("{}")   # not a queue
    assert health_report.quarantined_commands(str(data)) == 2
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.json.invalid").write_text("{}")
    (data / "cmd").rename(tmp_path / "old_cmd")
    (data / "cmd").symlink_to(outside, target_is_directory=True)
    assert health_report.quarantined_commands(str(data)) is None   # never followed
    (data / "cmd").unlink()
    monkeypatch.setattr(health_report, "QUARANTINE_SCAN_MAX", 0)
    assert health_report.quarantined_commands(str(data)) is None   # bound reached
    ticks = [0.0]

    def monotonic():                      # each read advances the clock 10s
        ticks[0] += 10.0
        return ticks[0]

    monkeypatch.setattr(health_report, "QUARANTINE_SCAN_MAX", 2048)
    monkeypatch.setattr(health_report.time, "monotonic", monotonic)
    assert health_report.quarantined_commands(str(data)) is None   # time bound

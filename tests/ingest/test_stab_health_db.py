"""Health and housekeeping for long-running installs: a semantic backlog
whose drainer only defers, a dead local LLM, cached coverage counts,
backup deadline skips and the change-gated snapshot. Temp ledger,
temp health file and stubs only."""
import llm_availability
import health_report
import health_alert_text
import json
import os
import time

import pytest

import local_backup
import maintenance
import run_check
from run_check_stage_testkit import _patch_run_check
from inference_version import CURRENT_VERSION, VERSION_KEY
from ingest_testkit import _ledger, _message

ON = {"semantic": {"mode": "shadow", "project_ids": [], "summary_mode": "shadow"}}
H = 3600


@pytest.fixture
def health_file(tmp_path, monkeypatch):
    path = tmp_path / "health.json"
    monkeypatch.setattr(health_report, 'HEALTH_FILE', str(path))

    def write(**block):
        path.write_text(json.dumps(block))
    return write


def _sem_job(db, mid, *, next_try, updated_at, state="pending", kind="semantic"):
    db.db.execute(
        "INSERT INTO fetch_jobs(kind,project_id,message_id,payload,state,"
        "next_try,created_at,updated_at) VALUES(?,1,?,'{}',?,?,?,?)",
        (kind, mid, state, next_try, updated_at - 60, updated_at))
    db.db.commit()


def test_deferring_drainer_no_longer_hides_a_semantic_stall(tmp_path, health_file):
    db = _ledger(tmp_path)
    now = time.time()
    # the drainer keeps deferring: updated_at fresh, next_try a minute out
    _sem_job(db, 1, next_try=now + 60, updated_at=now - 30)
    marks = {}
    assert health_report.backlog_stalls(db.db, ON, now, marks=marks) == []
    assert marks["semantic_due_since"] == now          # episode starts now
    health_file(stall_marks={"semantic_due_since": now - 7 * H})
    assert health_report.backlog_stalls(db.db, ON, now) == ["semantic_backlog_stalled"]
    # a job finished inside the window: the backlog moves
    _sem_job(db, 2, next_try=now, updated_at=now - H, state="done")
    assert health_report.backlog_stalls(db.db, ON, now) == []
    db.close()


def test_due_episode_ends_when_no_job_is_due(tmp_path, health_file):
    db = _ledger(tmp_path)
    now = time.time()
    health_file(stall_marks={"semantic_due_since": now - 7 * H})
    _sem_job(db, 1, next_try=now + 6 * H, updated_at=now)   # scheduled later
    marks = {}
    assert health_report.backlog_stalls(db.db, ON, now, marks=marks) == []
    assert marks["semantic_due_since"] is None
    db.close()


def _legacy_extract(db, mid, *, exhausted):
    import extract_llm
    digest = db.db.execute("SELECT content_hash FROM messages WHERE message_id=?",
                           (mid,)).fetchone()[0]
    meta = {VERSION_KEY: CURRENT_VERSION, "hash": digest, "extract_version": extract_llm.EXTRACT_VERSION}
    content = {"summary": "s", "symptoms": [{"text": "a"}, {"text": "b"}]}
    if exhausted:
        meta.update(error=True, attempts=5, next_try=0)
        content = {"_error": True}
    db.artifact_add(extract_llm.KIND, json.dumps(content), project_id=1,
                    message_id=mid, meta=meta)


@pytest.mark.parametrize(("down_for", "due", "alerted"), [
    (3600, "semantic", True), (3599, "semantic", False),
    (None, "semantic", False), (7200, None, False),
    # the default semantic-off install: pending legacy extraction is
    # eligible messages, not fetch_jobs
    (7200, "legacy", True),
    # extract_qc runs on Jev, not the local model
    (7200, "extract_qc", False),
    # legacy extraction already settled, or out of attempts: nothing runnable
    (7200, "legacy_done", False), (7200, "legacy_exhausted", False),
])
def test_local_llm_down_uses_the_llm_health_record(
        tmp_path, health_file, monkeypatch, down_for, due, alerted):
    db = _ledger(tmp_path)
    now = time.time()
    monkeypatch.setattr(llm_availability, 'llm_down_for_s',
                        lambda _ledger, now=None: down_for, raising=False)
    cfg = {}
    if due == "semantic":
        cfg = ON
        _sem_job(db, 1, next_try=now, updated_at=now)
    elif due == "extract_qc":
        _sem_job(db, 1, next_try=now, updated_at=now, kind="extract_qc")
    elif due and due.startswith("legacy"):
        db.save_messages([_message(1, body="synthetic note")], project_id=1)
        if due != "legacy":
            _legacy_extract(db, 1, exhausted=due == "legacy_exhausted")
    reasons = health_report.backlog_stalls(db.db, cfg, now)
    assert ("local_llm_down" in reasons) is alerted
    assert "llm_endpoint_down" not in reasons   # the retired fallback reason is never emitted
    db.close()


def test_health_carries_stall_marks_and_caches_coverage(tmp_path, health_file, monkeypatch):
    import extract_llm
    db = _ledger(tmp_path)
    now = time.time()
    source = health_report.ledger_key(db.db)
    health_file(stall_marks={"semantic_due_since": now - H},
                extract_v2_coverage={
                    "extract_version": extract_llm.EXTRACT_VERSION,
                    "current": 5, "eligible": 9, "poison_gated": 0,
                    "ratio": 0.5556, "counted_at": now - 60, "source": source})
    _sem_job(db, 1, next_try=now, updated_at=now)
    health = health_report.build_health(db.db, {"errors": [], "notify": {}}, "ok", cfg=ON)
    assert health["stall_marks"]["semantic_due_since"] == pytest.approx(now - H)
    assert health["extract_v2_coverage"]["eligible"] == 9      # cached
    # another ledger, an old count or a new extract version is recounted
    monkeypatch.setattr(health_report, 'COVERAGE_COUNT_S', 30)
    health = health_report.build_health(db.db, {"errors": [], "notify": {}}, "ok", cfg=ON)
    assert health["extract_v2_coverage"]["eligible"] == 0
    assert health["extract_v2_coverage"]["source"] == source
    db.close()


def test_housekeeping_passes_the_watchdog_deadline_and_records_a_skip(
        tmp_path, health_file, monkeypatch):
    seen = {}

    def backup(db_path, **kw):
        seen.update(kw)
        return "skipped_deadline"
    monkeypatch.setattr(local_backup, "daily_backup", backup)
    monkeypatch.setattr(maintenance, "db_maintenance", lambda *a, **k: None)
    monkeypatch.setattr(maintenance, "rotate_log", lambda: None)
    monkeypatch.setattr(maintenance, "prune_attachments", lambda *a: 0)
    monkeypatch.setattr(maintenance, "prune_leftovers", lambda: 0)
    monkeypatch.setattr(run_check, "_WATCHDOG_EXIT_AT", time.monotonic() + 100)
    result = {"errors": []}
    run_check._housekeeping(result)
    assert result == {"errors": [], "backup_skipped": "deadline"}
    import snapshots
    snapshot_deadline = (run_check._WATCHDOG_EXIT_AT - run_check.HARD_DEADLINE_MARGIN_S
                         - health_report.HEALTH_SQL_BUDGET_S - run_check.HEALTH_PUBLISH_RESERVE_S)
    assert seen["deadline"] == pytest.approx(
        snapshots.snapshot_work_deadline(snapshot_deadline, run_check.DB))
    db = _ledger(tmp_path)
    monkeypatch.setattr(local_backup, "newest_backup_age_s", lambda: None)
    health = health_report.build_health(db.db, dict(result, notify={}), "ok", cfg={})
    assert "backup_deferred_deadline" in health["state_reasons"]
    assert health["disk_low"] is False and health["overall"] == "degraded"
    # a same-day backup exists: one late tick is not an incident
    monkeypatch.setattr(local_backup, "newest_backup_age_s", lambda: 3 * H)
    health = health_report.build_health(db.db, dict(result, notify={}), "ok", cfg={})
    assert "backup_deferred_deadline" not in health["state_reasons"]
    db.close()



def test_housekeeping_deadline_leaves_health_observation_time(tmp_path, health_file, monkeypatch):
    """A backup that consumes the housekeeping deadline still leaves the
    health window after the snapshot decision."""
    db = _ledger(tmp_path)
    try:
        source = db.db.execute("PRAGMA database_list").fetchone()[2]
        _patch_run_check(monkeypatch, "DB", source)
        import snapshots
        real_monotonic = time.monotonic
        started = real_monotonic()
        monkeypatch.setattr(run_check, "_WATCHDOG_EXIT_AT", started + 150.0)
        clock = {"at": started, "real": started}

        def monotonic():
            return clock["at"] + (real_monotonic() - clock["real"])
        monkeypatch.setattr(run_check.time, "monotonic", monotonic)
        monkeypatch.setattr(maintenance, "monotonic", monotonic)
        monkeypatch.setattr(snapshots, "monotonic", monotonic)
        backup_deadlines = []

        def backup_until_deadline(_path, *, deadline):
            backup_deadlines.append(deadline)
            clock.update(at=deadline - 0.001, real=real_monotonic())
            return None
        monkeypatch.setattr(local_backup, "daily_backup", backup_until_deadline)
        monkeypatch.setattr(local_backup, "daily_homecare_backup", lambda **_: None)
        monkeypatch.setattr(maintenance, "db_maintenance", lambda *a, **k: None)
        monkeypatch.setattr(maintenance, "prune_attachments", lambda *a: 0)
        monkeypatch.setattr(maintenance, "prune_leftovers", lambda: 0)
        result = {"errors": [], "incomplete": [], "notify": {}}
        run_check._housekeeping(result)

        import notify_cards
        import notify_cmds
        import notify_spool
        monkeypatch.setattr(notify_cmds, "drain_int_commands", lambda *a, **k: None)
        monkeypatch.setattr(notify_spool, "publish_flags", lambda *a, **k: None)
        monkeypatch.setattr(notify_spool, "publish_restore_holds", lambda *a, **k: None)
        monkeypatch.setattr(maintenance, "SNAPSHOT_DIR", str(tmp_path / "snapshots"))
        monkeypatch.setattr(local_backup, "local_backup_status", lambda **_: {
            "state": "verified", "newest_age_s": 60, "observed_at": time.time()})
        snapshot_deadline = started + 105.0
        assert backup_deadlines[0] == pytest.approx(
            snapshots.snapshot_work_deadline(snapshot_deadline, source))
        assert snapshot_deadline - backup_deadlines[0] == pytest.approx(
            snapshots.snapshot_verify_timeout_s(source) + snapshots.SNAPSHOT_WORK_TAIL_S)
        with db.db:
            notify_cards.mark_snapshot_dirty(db.db)
        run_id = db.begin_run(None)
        status = run_check._finish_run(db, {}, result, run_id, started + 140.0)
        assert status == "ok"
        assert result["snapshot_state"] in ("deferred", "published")
        assert not any(error.startswith("snapshot:") for error in result["errors"])
        run_check._write_health(db, result, status, run_id=run_id, cfg={})
        health = result["health"]
        assert health["cards"]["pending"] == 0
        assert health["cards"]["observation"]["stop"] == "complete"
        assert health["stall_check"]["status"] == "recorded"
        assert health["extract_v2_coverage"]["status"] == "recorded"
    finally:
        db.close()


@pytest.mark.parametrize("age, alerted", [
    (None, False), (local_backup.BACKUP_OVERDUE_S - 60, False),
    (local_backup.BACKUP_OVERDUE_S + 60, True)])
def test_a_stale_daily_backup_degrades_health_whatever_the_cause(
        tmp_path, health_file, monkeypatch, age, alerted):
    db = _ledger(tmp_path)
    monkeypatch.setattr(local_backup, "local_backup_status", lambda *, now: {
        "state": "missing" if age is None else "verified", "newest_age_s": age,
        "observed_at": now})
    health = health_report.build_health(db.db, {"errors": [], "notify": {}}, "ok", cfg={})
    assert ("backup_local_overdue" in health["state_reasons"]) is alerted
    if alerted:
        assert health["overall"] == "degraded"
        rows = health_alert_text._reason_rows(health, ["backup_local_overdue"])
        assert rows[0].startswith("・日次ローカルバックアップが2日以上更新されていません")
        assert "mcs_local_backup.py list --verify" in rows[1]
    # a deadline skip already reports the stale copy under its own reason
    monkeypatch.setattr(local_backup, "newest_backup_age_s", lambda: age)
    health = health_report.build_health(
        db.db, {"errors": [], "notify": {}, "backup_skipped": "deadline"}, "ok", cfg={})
    assert "backup_local_overdue" not in health["state_reasons"]
    db.close()

def test_missing_daily_backup_becomes_overdue_only_after_the_episode(
        tmp_path, health_file, monkeypatch):
    """A fresh install with no backup is not immediately stale, but a
    continuously missing daily backup becomes visible on the existing
    backup_local_overdue path."""
    db = _ledger(tmp_path)
    monkeypatch.setattr(local_backup, "local_backup_status", lambda *, now: {
        "state": "missing", "newest_age_s": None, "observed_at": now})
    health = health_report.build_health(db.db, {"errors": [], "notify": {}}, "ok", cfg={})
    assert "backup_local_overdue" not in health["state_reasons"]
    assert health["stall_marks"]["backup_local_missing_since"] is not None

    health_file(stall_marks={
        "backup_local_missing_since": time.time() - local_backup.BACKUP_OVERDUE_S - 60})
    health = health_report.build_health(db.db, {"errors": [], "notify": {}}, "ok", cfg={})
    assert "backup_local_overdue" in health["state_reasons"]
    assert health["overall"] == "degraded"
    db.close()


def test_staged_daily_backup_is_progress_until_the_verified_copy_is_overdue(
        tmp_path, monkeypatch):
    """A completed copy waiting for verification is progress, not a skipped
    backup; the existing overdue threshold still bounds the wait."""
    db = _ledger(tmp_path)
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    published = backups / f"ledger-{time.strftime('%Y%m%d')}.db"
    published.write_bytes(b"synthetic published backup")
    staged = backups / f"ledger-{time.strftime('%Y%m%d')}-ab.staged.db.tmp"
    staged.write_bytes(b"synthetic staged copy")

    def age_published(age):
        at = time.time() - age
        os.utime(published, (at, at))
        local_backup._write_ok_marker(str(published))

    try:
        age_published(86400 + 60)       # past the one-tick deferral grace
        health = health_report.build_health(
            db.db, {"errors": [], "notify": {}, "backup_skipped": "deadline"}, "ok", cfg={})
        assert health["backup"]["local"]["staged"] is True
        assert "backup_deferred_deadline" not in health["state_reasons"]
        assert "backup_local_overdue" not in health["state_reasons"]

        age_published(local_backup.BACKUP_OVERDUE_S + 60)
        health = health_report.build_health(
            db.db, {"errors": [], "notify": {}, "backup_skipped": "deadline"}, "ok", cfg={})
        assert health["backup"]["local"]["staged"] is True
        assert "backup_local_overdue" in health["state_reasons"]
    finally:
        db.close()


def test_backup_followup_note_clears_staged_when_no_copy_remains():
    result = {"backup_staged": True, "backup_skipped": "deadline"}
    run_check._note_backup_followup(result, "skipped_disk_low")
    assert result == {"backup_skipped": "disk_low"}


@pytest.mark.parametrize("present", [False, True, None])
def test_finish_backup_validation_matches_the_staged_flag_to_the_copy(
        tmp_path, monkeypatch, present):
    db = _ledger(tmp_path)
    try:
        result = {"errors": [], "notify": {}, "backup_staged": True,
                  "backup_skipped": "deadline"}

        def failed_backup(_path, **kw):
            raise maintenance.MaintenanceError("backup_verify_failed")
        monkeypatch.setattr(run_check.local_backup, "daily_backup", failed_backup)
        monkeypatch.setattr(run_check.local_backup, "ledger_staged_backup_present",
                            lambda: present)
        run_id = db.begin_run(None)

        status = run_check._finish_backup_validation(db, result, run_id, "ok", None)

        assert status == "partial"
        assert ("backup_staged" in result) is (present is not False)
        assert result["backup_skipped"] == "deadline"
        assert result["errors"] == ["backup: backup_verify_failed"]
    finally:
        db.close()


def test_finish_backup_validation_leaves_return_margin_without_run_overshoot(
        tmp_path, monkeypatch):
    """The post-finish copy/verify deadline is inside the run deadline, so a
    bounded stop can return before overshoot is recorded."""
    db = _ledger(tmp_path)
    try:
        started = time.monotonic()
        clock = {"now": started}
        deadline = started + run_check.RUN_DEADLINE_S
        result = {"errors": [], "notify": {}, "backup_staged": True,
                  "backup_skipped": "deadline"}
        seen = []

        def backup(_path, **kw):
            seen.append(kw.get("deadline"))
            clock["now"] = deadline - 0.1
            return "staged"

        with monkeypatch.context() as patch:
            patch.setattr(run_check.time, "monotonic", lambda: clock["now"])
            patch.setattr(run_check.local_backup, "daily_backup", backup)
            status = run_check._finish_backup_validation(db, result, None, "ok", deadline)

        assert status == "ok"
        assert seen == [pytest.approx(deadline - 10.0)]
        assert result["run"]["overshoot_s"] == 0
        health = health_report.build_health(db.db, result, "ok", cfg={})
        assert health["run"]["overshoot_s"] == 0
        assert "run_deadline_exceeded" not in health["state_reasons"]
    finally:
        db.close()


def test_finish_snapshot_then_backup_validation_uses_the_run_budget_rest(
        tmp_path, monkeypatch):
    """A backup deferred by the housekeeping window is retried after the
    finish snapshot, before the ordinary run deadline rather than past it."""
    db = _ledger(tmp_path)
    try:
        import notify_cards
        import notify_cmds
        import notify_spool
        import snapshots
        source = db.db.execute("PRAGMA database_list").fetchone()[2]
        _patch_run_check(monkeypatch, "DB", source)
        started = time.monotonic()
        finish_deadline = started + 480.0
        monkeypatch.setattr(run_check, "_WATCHDOG_EXIT_AT", started + 540.0)
        backup_deadlines = []

        def backup(_path, **kw):
            backup_deadlines.append(kw.get("deadline"))
            return "skipped_deadline" if len(backup_deadlines) == 1 else None
        monkeypatch.setattr(local_backup, "daily_backup", backup)
        monkeypatch.setattr(local_backup, "daily_homecare_backup", lambda **_: None)
        monkeypatch.setattr(maintenance, "db_maintenance", lambda *a, **k: None)
        monkeypatch.setattr(maintenance, "prune_attachments", lambda *a: 0)
        monkeypatch.setattr(maintenance, "prune_leftovers", lambda: 0)
        result = {"errors": [], "incomplete": [], "notify": {}}
        run_check._housekeeping(result)
        assert result["backup_skipped"] == "deadline"

        monkeypatch.setattr(notify_cmds, "drain_int_commands", lambda *a, **k: None)
        monkeypatch.setattr(notify_spool, "publish_flags", lambda *a, **k: None)
        monkeypatch.setattr(notify_spool, "publish_restore_holds", lambda *a, **k: None)
        monkeypatch.setattr(notify_cards, "snapshot_dirty", lambda _l: False)
        monkeypatch.setattr(maintenance, "refresh_snapshot", lambda *a, **k: "unchanged")
        run_id = db.begin_run(None)
        status = run_check._finish_run(db, {}, result, run_id, finish_deadline)
        status = run_check._finish_backup_validation(
            db, result, run_id, status, finish_deadline)

        assert status == "ok"
        assert len(backup_deadlines) == 2
        snapshot_deadline = (started + 540.0 - run_check.HARD_DEADLINE_MARGIN_S
                             - health_report.HEALTH_SQL_BUDGET_S
                             - run_check.HEALTH_PUBLISH_RESERVE_S)
        assert backup_deadlines[0] == pytest.approx(
            snapshots.snapshot_work_deadline(snapshot_deadline, source))
        assert backup_deadlines[1] == pytest.approx(finish_deadline - 10.0)
        assert "backup_skipped" not in result
        assert "backup_validation" in result["stage_elapsed_s"]
    finally:
        db.close()


def test_finish_backup_validation_publishes_a_real_staged_copy(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    try:
        import notify_cards
        import notify_cmds
        import notify_spool
        source = db.db.execute("PRAGMA database_list").fetchone()[2]
        backups = tmp_path / "backups"
        _patch_run_check(monkeypatch, "DB", source)
        monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
        started = time.monotonic()
        monkeypatch.setattr(run_check, "_WATCHDOG_EXIT_AT", started + 540.0)
        monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 1000.0,
                            raising=False)
        monkeypatch.setattr(local_backup, "daily_homecare_backup", lambda **_: None)
        monkeypatch.setattr(maintenance, "db_maintenance", lambda *a, **k: None)
        monkeypatch.setattr(maintenance, "prune_attachments", lambda *a: 0)
        monkeypatch.setattr(maintenance, "prune_leftovers", lambda: 0)
        result = {"errors": [], "incomplete": [], "notify": {}}
        run_check._housekeeping(result)
        assert result["backup_staged"] is True
        (staged,) = backups.glob("ledger-*.staged.db.tmp")

        monkeypatch.setattr(local_backup, "backup_verify_time_needed_s", lambda _p: 0.0,
                            raising=False)
        monkeypatch.setattr(notify_cmds, "drain_int_commands", lambda *a, **k: None)
        monkeypatch.setattr(notify_spool, "publish_flags", lambda *a, **k: None)
        monkeypatch.setattr(notify_spool, "publish_restore_holds", lambda *a, **k: None)
        monkeypatch.setattr(notify_cards, "snapshot_dirty", lambda _l: False)
        monkeypatch.setattr(maintenance, "refresh_snapshot", lambda *a, **k: "unchanged")
        run_id = db.begin_run(None)
        status = run_check._finish_run(db, {}, result, run_id, started + 480.0)
        status = run_check._finish_backup_validation(
            db, result, run_id, status, started + 480.0)

        published = backups / f"ledger-{time.strftime('%Y%m%d')}.db"
        assert status == "ok"
        assert local_backup.valid_mcs_db(str(published))
        assert local_backup.marker_matches(str(published))
        assert not staged.exists()
        assert "backup_staged" not in result and "backup_skipped" not in result
        assert "backup_validation" in result["stage_elapsed_s"]
    finally:
        db.close()


def test_disarm_clears_the_hard_deadline(monkeypatch):
    run_check._arm_watchdog(time.monotonic() + 600, 60)
    try:
        assert run_check._hard_deadline() is not None
    finally:
        run_check._disarm_watchdog()
    assert run_check._hard_deadline() is None


@pytest.mark.parametrize(("dirty", "state", "cleared", "errors"), [
    (False, "unchanged", False, []),
    (True, "published", True, []),
    (True, "deferred", False, []),      # a background mark waits; the flag stays
    (False, None, False, ["snapshot: RuntimeError"]),
])
@pytest.mark.parametrize("hard", [None, 530.0])
def test_finish_run_publishes_by_change_and_clears_dirty_only_on_publish(
        tmp_path, monkeypatch, dirty, state, cleared, errors, hard):
    import notify_cards
    import notify_spool
    import notify_cmds
    db = _ledger(tmp_path)
    run_id = db.begin_run(None)
    calls = {}
    monkeypatch.setattr(run_check, "_hard_deadline", lambda: hard)
    monkeypatch.setattr(notify_cmds, "drain_int_commands", lambda *a, **k: None)
    monkeypatch.setattr(notify_spool, "publish_flags", lambda *a, **k: None)
    monkeypatch.setattr(notify_spool, "publish_restore_holds", lambda *a, **k: None)
    monkeypatch.setattr(notify_cards, "snapshot_dirty", lambda _l: dirty)
    monkeypatch.setattr(notify_cards, "clear_snapshot_dirty",
                        lambda _l, _g: calls.setdefault("cleared", True))

    def refresh(_path, *, dirty, deadline=None, verification_context=None, publish=True):
        calls["dirty"] = dirty
        calls["deadline"] = deadline
        return state
    monkeypatch.setattr(maintenance, "refresh_snapshot", refresh)
    result = {"errors": [], "incomplete": [], "notify": {}}
    status = run_check._finish_run(db, {}, result, run_id, time.monotonic() + 60)
    assert calls["dirty"] is dirty
    assert calls["deadline"] == (None if hard is None else 495.0)
    assert calls.get("cleared", False) is cleared
    assert result["errors"] == errors
    assert status == ("partial" if errors else "ok")
    db.close()


@pytest.mark.parametrize("failure", ["signature_deadline", "copy_timeout", "validator_timeout"])
def test_snapshot_failure_leaves_health_time_and_preserves_prior_publication(
        tmp_path, monkeypatch, failure):
    import notify_cards
    import notify_cmds
    import notify_spool
    import snapshots
    from pathlib import Path

    db = _ledger(tmp_path)
    try:
        source = db.db.execute("PRAGMA database_list").fetchone()[2]
        destination = tmp_path / "snapshots"
        published = snapshots.publish_snapshot(source, str(destination))
        assert published is not None
        old_snapshot = Path(published).read_bytes()
        monkeypatch.setattr(maintenance, "SNAPSHOT_DIR", str(destination))
        marker = Path(maintenance._snapshot_sig_path())
        marker.write_text(json.dumps({"sig": "synthetic-old", "published_at": 100}))
        old_marker = marker.read_bytes()
        health_path = tmp_path / "health.json"
        health_path.write_text(json.dumps({"at": 100, "unread_at": 100,
                                          "semantic_jobs": {"pending": 999}}))
        monkeypatch.setattr(health_report, "HEALTH_FILE", str(health_path))
        _patch_run_check(monkeypatch, "DB", source)
        monkeypatch.setattr(run_check, "_WATCHDOG_EXIT_AT", 540.0)
        monkeypatch.setattr(notify_cmds, "drain_int_commands", lambda *a, **k: None)
        monkeypatch.setattr(notify_spool, "publish_flags", lambda *a, **k: None)
        monkeypatch.setattr(notify_spool, "publish_restore_holds", lambda *a, **k: None)
        monkeypatch.setattr(notify_cards, "snapshot_dirty", lambda _: True)
        cleared = []
        monkeypatch.setattr(notify_cards, "clear_snapshot_dirty",
                            lambda *a: cleared.append(True))
        # deadline=495 minus the gate window (SNAPSHOT_MIN_WINDOW_GATE_S=450)
        # leaves clock <= 45 for the copy to start; 30 keeps the timeouts positive.
        clock = [500.0 if failure == "signature_deadline" else 30.0]
        monkeypatch.setattr(run_check.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(maintenance, "monotonic", lambda: clock[0])
        monkeypatch.setattr(snapshots, "monotonic", lambda: clock[0])

        def prepare(_source, _tmp, deadline, _fd, _state):
            assert failure != "signature_deadline", "expired snapshot started a copy"
            assert deadline == 495.0
            if failure == "copy_timeout":
                clock[0] = deadline
                snapshots._fail("copy_timeout")
                return False
            clock[0] += 176.031
            return True

        def verify(_path, *, deadline, **kwargs):
            assert failure == "validator_timeout"
            assert deadline == 495.0 - snapshots.SNAPSHOT_WORK_TAIL_S
            remaining = deadline - clock[0]
            clock[0] = deadline
            snapshots._fail("validator_timeout", verify_s=remaining, budget_s=remaining)
            return False

        monkeypatch.setattr(snapshots, "_prepare_in_child", prepare)
        monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", verify)
        run_id = db.begin_run(None)
        result = {"errors": [], "incomplete": [], "notify": {}}
        status = run_check._finish_run(db, {}, result, run_id, 480.0)
        assert status == "partial"
        assert result["snapshot"] is False and result["snapshot_state"] is None
        assert result["snapshot_failure"]["reason"] == failure
        assert Path(published).read_bytes() == old_snapshot
        assert marker.read_bytes() == old_marker and not cleared
        assert run_check._hard_deadline() - clock[0] >= 30.0
        run_check._write_health(db, result, status, run_id=run_id, cfg={})
        health = json.loads(health_path.read_text())
        assert health["at"] > 100 and health["unread_at"] == health["at"]
        assert health["semantic_jobs"]["pending"] == 0
        assert health["notify"]["incomplete_parts"]["total"] == 0
        assert health["run_status"] == "partial"
        assert run_check._hard_deadline() == 530.0
    finally:
        db.close()

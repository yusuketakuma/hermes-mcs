"""Repo-contained, fully synthetic released-schema upgrade/recovery matrix.

DDL origins and the limits of historical evidence are in origins.json. Tests
need neither Git history nor a live database. Service/Git boundaries in public
rollback are stubbed; SQLite migration, backup, consent, replacement,
reconciliation, locks and updater bookkeeping remain real.
"""
from ops_testkit import patch_lifecycle_lookup
import update_apply
import update_cli
import update_execution
import update_planning
import update_preflight
import update_recovery
import update_repository
import update_restore
import update_runtime_migration
import update_services

import environment_diagnostics
from ops_testkit import select_updater_service_python
import mcs_util
import service_management
import runtime_inspection
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from typing import TypedDict

import pytest

import ledger
import local_backup
import maintenance
import restore_evidence
import os
import mcs_setup
import mcs_update
import mcs_view
import notify_spool
import notify_transport
from ops_testkit import _seed_consent


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "schema_upgrade"
ORIGINS = json.loads((FIXTURES / "origins.json").read_text(encoding="utf-8"))
RELEASES = ORIGINS["releases"]
HISTORICAL = [*RELEASES, *ORIGINS["pre_release_shapes"]]
ATTACHMENT = b"synthetic attachment data\n"
INITIAL_IMPORT = json.dumps({
    "version": 1, "cohort_id": "0" * 32, "boundary_ts": 1700000000,
    "boundary_source": "server", "started_at": 50,
    "capture_phase": "held", "saved_count": 0, "updated_at": 100,
}, sort_keys=True)


class Origin(TypedDict):
    release: str
    fixture: str
    fixture_sha256: str
    schema_version: int


Records = dict[str, tuple[
    tuple[str, ...], list[tuple[str | int | float | bytes | None, ...]]]]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)


def _historical(root: Path, origin: Origin, *, runtime_sql: str = "") -> Path:
    """Build a genuine historical shape without calling the current writer."""
    root.mkdir(mode=0o700, parents=True)
    path = root / "ledger.db"
    ddl = (FIXTURES / origin["fixture"]).read_bytes()
    assert hashlib.sha256(ddl).hexdigest() == origin["fixture_sha256"]
    with closing(sqlite3.connect(path)) as db:
        db.executescript(ddl.decode() + "\n" + runtime_sql)
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript((FIXTURES / "core-seed.sql").read_text())
        if origin["schema_version"] >= 7:
            db.execute("UPDATE patients SET is_archived=1 WHERE project_id=102")
            db.execute("UPDATE messages SET notified_at=111 WHERE message_id=201")
        tables = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "notification_cards" in tables:
            db.executescript((FIXTURES / "notification-seed.sql").read_text())
        if "message_metadata" in tables:
            db.executescript((FIXTURES / "metadata-seed.sql").read_text())
        if "thread_read_marks" in tables:
            db.execute("INSERT INTO thread_read_marks VALUES(201,101,202,'confirmed',111)")
        db.commit()
        assert db.execute("PRAGMA user_version").fetchone()[0] == origin["schema_version"]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        columns = {r[1] for r in db.execute("PRAGMA table_info(fetch_jobs)")}
        assert ("reason_code" in columns) is (origin["schema_version"] >= 9)
        if origin["schema_version"] >= 9:
            db.execute("UPDATE fetch_jobs SET reason_code='network_error' WHERE job_id=502")
        if origin["schema_version"] >= 10:
            db.execute("UPDATE patients SET initial_import=? WHERE project_id=102",
                       (INITIAL_IMPORT,))
            assert db.execute(
                "SELECT initial_import FROM patients WHERE project_id=102"
            ).fetchone()[0] == INITIAL_IMPORT
        db.commit()
    (root / "attachments").mkdir()
    (root / "attachments" / "synthetic.txt").write_bytes(ATTACHMENT)
    assert ledger.valid_mcs_db(str(path))
    return path


def _records(path: Path) -> Records:
    """Capture every original column, not just counts or handpicked fields."""
    with closing(_connect(path)) as db:
        tables = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' AND name NOT GLOB 'messages_fts_*' "
            "AND name != 'snapshot_meta' AND name != 'ledger_relation_recount' ORDER BY name")]
        return {
            table: (
                tuple(r[1] for r in db.execute(f"PRAGMA table_info({table})")),
                db.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall(),
            ) for table in tables}


def _preserved(path: Path, expected: Records) -> None:
    with closing(_connect(path)) as db:
        for table, (columns, rows) in expected.items():
            names = ",".join(f'"{column}"' for column in columns)
            assert db.execute(
                f'SELECT {names} FROM "{table}" ORDER BY rowid').fetchall() == rows, table
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute(
            "SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'upgrade' "
            "ORDER BY rowid").fetchall() == [(201,), (202,)]
        for html, digest in db.execute("SELECT body_html,content_hash FROM messages"):
            assert hashlib.sha256(html.encode()).hexdigest() == digest
        attachment = db.execute(
            "SELECT local_path,bytes,sha256 FROM attachments WHERE attachment_id=401"
        ).fetchone()
        assert (path.parent / attachment[0]).read_bytes() == ATTACHMENT
        assert attachment[1:] == (len(ATTACHMENT), hashlib.sha256(ATTACHMENT).hexdigest())


def test_v130_enforced_relations_survive_upgrade(tmp_path):
    origin = next(row for row in RELEASES if row["release"] == "v1.3.0")
    guards = FIXTURES / "v1.3.0-runtime-guards.sql"
    assert _sha(guards) == "e525fde7e423b96aae6e3e44a4e1c7648d80139b722ae300a0928acff1bc31ac"
    path = _historical(tmp_path / "guarded", origin, runtime_sql=guards.read_text())
    before = _records(path)
    modes = "SELECT relation,mode FROM ledger_relation_guards ORDER BY relation"
    expected_modes = [("artifacts", "enforce"), ("attachments", "enforce")]
    with closing(_connect(path)) as source:
        assert source.execute(modes).fetchall() == expected_modes
    with closing(ledger.Ledger(str(path))) as upgraded:
        assert upgraded.db.execute("PRAGMA user_version").fetchone()[0] == ledger.SCHEMA_VERSION
        assert [tuple(r) for r in upgraded.db.execute(modes)] == expected_modes
        for relation in ("artifacts", "attachments"):
            with pytest.raises(sqlite3.IntegrityError, match=f"g1: {relation} message relation"):
                upgraded.db.execute(f"INSERT INTO {relation}(message_id) VALUES(999)")
    _preserved(path, before)


@pytest.mark.parametrize("origin", HISTORICAL, ids=lambda o: o["release"])
def test_released_schema_upgrade_preserves_original_records(tmp_path, origin):
    source = _historical(tmp_path / "source", origin)
    original_hash = _sha(source)
    expected = _records(source)
    working = tmp_path / "working"
    shutil.copytree(source.parent, working)
    migrated = working / source.name

    db = ledger.Ledger(str(migrated))
    try:
        assert db.db.execute("PRAGMA user_version").fetchone()[0] == ledger.SCHEMA_VERSION
        assert [tuple(row) for row in db.db.execute(
            "SELECT job_id,reason_code FROM fetch_jobs ORDER BY job_id")
        ] == [(501, None), (502, "network_error" if origin["schema_version"] >= 9 else None)]
    finally:
        db.close()

    _preserved(migrated, expected)
    assert _sha(source) == original_hash
    assert ledger.valid_mcs_db(str(migrated))
    once = _records(migrated)
    reopened = ledger.Ledger(str(migrated))
    reopened.close()
    _preserved(migrated, once)
    # Exercise the real trigger-maintained index after migration as well.
    writer = ledger.Ledger(str(migrated))
    try:
        with writer.db:
            writer.db.execute("UPDATE messages SET body_text='synthetic indexprobe' "
                              "WHERE message_id=202")
        assert [r[0] for r in writer.db.execute(
            "SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'indexprobe'")
        ] == [202]
    finally:
        writer.close()


@pytest.mark.parametrize("origin", HISTORICAL, ids=lambda o: o["release"])
def test_released_backup_snapshot_and_restore_are_nonmutating(tmp_path, monkeypatch, origin):
    source = _historical(tmp_path / "source", origin)
    expected, original_hash = _records(source), _sha(source)
    backups = tmp_path / "backups"
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(backups))
    monkeypatch.setattr(maintenance.time, "strftime", lambda fmt: "synthetic-stamp")
    # Both interfaces must handle the genuine old static schema, not a
    # latest-schema database with only its user_version changed.
    backup = Path(local_backup.preupdate_backup(str(source)))
    local_backup.daily_backup(str(source))
    daily = backups / "ledger-synthetic-stamp.db"
    snapshot = Path(ledger.publish_snapshot(str(source), str(tmp_path / "snapshots")))
    for copy in (backup, daily, snapshot):
        with closing(_connect(copy)) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == origin["schema_version"]
        shutil.copytree(source.parent / "attachments", copy.parent / "attachments",
                        dirs_exist_ok=True)
        _preserved(copy, expected)
        assert ledger.valid_mcs_db(str(copy))
    assert _sha(source) == original_hash
    reader = mcs_view.View(str(snapshot))
    try:
        assert [item["message_id"] for item in reader.read(
            "thread", project=101, message_id=201)["items"]] == [202]
    finally:
        reader.close()
    # Manual restore uses the verified backup in a new ephemeral root.
    restored = tmp_path / "restored"
    restored.mkdir()
    shutil.copy2(backup, restored / "ledger.db")
    shutil.copytree(source.parent / "attachments", restored / "attachments")
    backup_hash = _sha(backup)
    db = ledger.Ledger(str(restored / "ledger.db"))
    db.close()
    _preserved(restored / "ledger.db", expected)
    assert _sha(source) == original_hash
    assert _sha(backup) == backup_hash


@pytest.fixture
def updater(tmp_path, monkeypatch):
    """Point every updater-owned path at this test's private root."""
    root = tmp_path / "update"
    root.mkdir(mode=0o700)
    data = root / "data"
    data.mkdir(mode=0o700)
    from test_runtime_compatibility import _facts
    (root / "venv/bin").mkdir(parents=True)
    selected = root / "venv/bin/python3"
    selected.touch()
    selected.chmod(0o700)
    # The independent recovery interpreter lives outside the updated tree.
    recovery = tmp_path / "recovery-runtime/bin/python3"
    recovery.parent.mkdir(parents=True)
    recovery.touch()
    recovery.chmod(0o700)
    agents = root / "agents"
    agents.mkdir(mode=0o700)
    import plistlib
    (agents / "org.mcs.recovery.plist").write_bytes(plistlib.dumps(
        {"ProgramArguments": [str(recovery), "synthetic-recovery.py"]}))
    monkeypatch.setattr(mcs_setup, "HOME", str(root))
    monkeypatch.setattr(mcs_setup, "HERMES_PY", str(selected))
    monkeypatch.setattr(mcs_setup, "AGENTS_DIR", str(agents))
    monkeypatch.setattr(runtime_inspection, "probe_python", lambda exe: _facts())
    paths = {
        "HOME": root, "AGENTS_DIR": agents,
        "REPO": root, "DATA": data, "LEDGER": data / "ledger.db",
        "STATE_PATH": data / "update_state.json", "UPDATE_LOCK": data / "update.lock",
        "RUN_LOCK": data / "run.lock", "MARKER_PATH": data / "update_in_progress",
        "REPORT_PATH": data / "recovery_report.json",
        "RESTORE_REPORT_PATH": data / "restore_report.json",
        "MANIFEST_PATH": data / "service_manifest.json", "BACKUP_DIR": data / "backups",
    }
    for name, path in paths.items():
        patch_lifecycle_lookup(monkeypatch, mcs_update, name, str(path))
    select_updater_service_python(monkeypatch, mcs_update, str(selected))
    monkeypatch.setattr(mcs_util, 'load_config', lambda: {})
    monkeypatch.setattr(mcs_update, "_enqueue_notice", lambda *a, **kw: True)
    monkeypatch.setattr(update_apply, '_enqueue_notice', mcs_update._enqueue_notice)
    monkeypatch.setattr(update_cli, '_enqueue_notice', mcs_update._enqueue_notice)
    monkeypatch.setattr(update_recovery, '_enqueue_notice', mcs_update._enqueue_notice)
    monkeypatch.setattr(update_runtime_migration, '_enqueue_notice', mcs_update._enqueue_notice)
    monkeypatch.setattr(update_services, '_enqueue_notice', mcs_update._enqueue_notice)
    monkeypatch.setattr(mcs_update, "_services_reconcile", lambda: None)
    monkeypatch.setattr(update_recovery, '_services_reconcile', mcs_update._services_reconcile)
    monkeypatch.setattr(update_restore, '_services_reconcile', mcs_update._services_reconcile)
    monkeypatch.setattr(update_runtime_migration, '_services_reconcile', mcs_update._services_reconcile)
    monkeypatch.setattr(service_management, 'retire_to_snapshot', lambda manifest, **_service_kwargs: [])
    monkeypatch.setattr(environment_diagnostics, "check_environment", lambda cfg, **facts: ([], []))
    monkeypatch.setattr(mcs_update, "_agent_pid", lambda label: 12345)
    monkeypatch.setattr(update_execution, '_agent_pid', mcs_update._agent_pid)
    monkeypatch.setattr(update_services, '_agent_pid', mcs_update._agent_pid)
    return mcs_update


@pytest.mark.parametrize("origin", HISTORICAL, ids=lambda o: o["release"])
def test_released_schema_update_rollback_requires_bound_consent(
        tmp_path, monkeypatch, updater, origin):
    source = _historical(tmp_path / "source", origin)
    expected, original_hash = _records(source), _sha(source)
    live = Path(updater.LEDGER)
    shutil.copy2(source, live)
    shutil.copytree(source.parent / "attachments", live.parent / "attachments")
    monkeypatch.setattr(local_backup, "BACKUP_DIR", updater.BACKUP_DIR)
    backup = Path(local_backup.preupdate_backup(str(live)))
    backup_hash = _sha(backup)
    db = ledger.Ledger(str(live))
    with db.db:
        db.db.execute(
            "INSERT INTO messages(message_id,project_id,body_html,body_text,"
            "body_state,content_hash,posted_at_ts,first_seen) "
            "VALUES(203,101,'<p>synthetic later</p>','synthetic later','full',?,"
            "1788220920,200)", (hashlib.sha256(b"<p>synthetic later</p>").hexdigest(),))
    db.close()
    live_hash = _sha(live)
    head, resets, restarts = ["b" * 40], [], []
    tracked = "mcs/notify/notify_cards.py"
    content = b"CARD_LAYOUT = 2\n"
    blob = hashlib.sha1(f"blob {len(content)}\0".encode() + content,
                        usedforsecurity=False).hexdigest()
    cards = Path(updater.REPO) / tracked
    cards.parent.mkdir(parents=True)
    cards.write_bytes(content)

    def git_out(args, **kwargs):
        assert args == ["reset", "--hard", "a" * 40]
        resets.append(args)
        head[0] = "a" * 40
        return ""

    def git(args, timeout=None):
        # Both synthetic endpoints and the index contain the same layout-2
        # source as the worktree; layout and content guards remain active.
        if args == ["show", "a" * 40 + ":" + tracked]:
            out = content.decode()
        elif args in (["ls-tree", "-rz", "a" * 40], ["ls-tree", "-rz", "b" * 40]):
            out = f"100644 blob {blob}\t{tracked}\0"
        elif args == ["ls-files", "--stage", "-v", "-z"]:
            out = f"H 100644 {blob} 0\t{tracked}\0"
        else:
            assert args in [
                ["diff", "--cached", "--raw", "--no-renames", "--no-ext-diff",
                 "--no-textconv", "--no-abbrev", "--no-relative", "-z", visibility, "b" * 40]
                for visibility in ("--ita-visible-in-index", "--ita-invisible-in-index")]
            out = ""  # No staged differences or intent-to-add entries.
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(updater, "_git", git)
    monkeypatch.setattr(update_apply, '_git', updater._git)
    monkeypatch.setattr(update_cli, '_git', updater._git)
    monkeypatch.setattr(update_planning, '_git', updater._git)
    monkeypatch.setattr(update_preflight, '_git', updater._git)
    monkeypatch.setattr(update_recovery, '_git', updater._git)
    monkeypatch.setattr(update_repository, '_git', updater._git)
    monkeypatch.setattr(update_restore, '_git', updater._git)
    monkeypatch.setattr(update_runtime_migration, '_git', updater._git)
    monkeypatch.setattr(updater, "_git_out", git_out)
    monkeypatch.setattr(update_apply, '_git_out', updater._git_out)
    monkeypatch.setattr(update_planning, '_git_out', updater._git_out)
    monkeypatch.setattr(update_preflight, '_git_out', updater._git_out)
    monkeypatch.setattr(update_recovery, '_git_out', updater._git_out)
    monkeypatch.setattr(update_repository, '_git_out', updater._git_out)
    monkeypatch.setattr(update_restore, '_git_out', updater._git_out)
    monkeypatch.setattr(updater, "_head_sha", lambda: head[0])
    monkeypatch.setattr(update_apply, '_head_sha', updater._head_sha)
    monkeypatch.setattr(update_execution, '_head_sha', updater._head_sha)
    monkeypatch.setattr(update_recovery, '_head_sha', updater._head_sha)
    monkeypatch.setattr(update_repository, '_head_sha', updater._head_sha)
    monkeypatch.setattr(update_restore, '_head_sha', updater._head_sha)
    monkeypatch.setattr(update_runtime_migration, '_head_sha', updater._head_sha)
    monkeypatch.setattr(updater, "_tree_clean", lambda: True)
    monkeypatch.setattr(update_apply, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(update_execution, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(update_preflight, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(update_recovery, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(update_restore, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(update_runtime_migration, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(updater, "quiesce", lambda: updater._write_marker())
    monkeypatch.setattr(update_apply, 'quiesce', updater.quiesce)
    monkeypatch.setattr(update_recovery, 'quiesce', updater.quiesce)
    monkeypatch.setattr(updater, "restart_agents",
                        lambda bounce=True: restarts.append(bounce) or [])
    monkeypatch.setattr(update_apply, 'restart_agents', updater.restart_agents)
    monkeypatch.setattr(update_recovery, 'restart_agents', updater.restart_agents)
    monkeypatch.setattr(update_runtime_migration, 'restart_agents', updater.restart_agents)
    state = updater.journal_store.default_state()
    bump = origin["schema_version"] < ledger.SCHEMA_VERSION
    state["applied"] = [{
        "tag": origin["release"], "sha": "b" * 40, "prev_sha": "a" * 40,
        "schema_bump": bump, "backup_path": str(backup), "at": 100}]
    updater.journal_store.save_state(updater.STATE_PATH, state)

    if not bump:
        latest = _records(live)
        assert updater.rollback("synthetic-rollback") == 0
        assert head[0] == "a" * 40 and restarts == [True]
        assert not Path(updater.RESTORE_REPORT_PATH).exists()
        _preserved(live, latest)
        assert _sha(source) == original_hash and _sha(backup) == backup_hash
        return

    assert updater.rollback("synthetic-rollback") == 2
    assert _sha(live) == live_hash
    assert _sha(backup) == backup_hash
    assert restarts == []
    assert Path(updater.MARKER_PATH).exists()
    marker = notify_spool.restore_awaiting_consent(str(live.parent))
    report = json.loads(Path(updater.RESTORE_REPORT_PATH).read_text())
    assert marker["report_id"] == report["report_id"]
    assert report["backup_schema"] == origin["schema_version"]
    assert report["backup_sha256"] == backup_hash
    assert report["stored_since_backup"]["messages"] == 1
    assert "synthetic-rollback" not in updater.journal_store.load_state(updater.STATE_PATH)["executed"]
    with closing(sqlite3.connect(live)) as con:
        con.row_factory = sqlite3.Row
        denied = notify_transport.apply_transport_begin(
            con, {"command_id": "synthetic-begin-while-held"}, {})
        assert denied["granted"] is False
        assert denied["error"] == "denied_restore_pending"
    _seed_consent(str(live), str(backup), report=report)

    assert updater.recover_interrupted() == 1
    assert len(resets) >= 1
    assert restarts == []
    assert Path(updater.MARKER_PATH).exists()
    restored_marker = notify_spool.restore_pending(str(live.parent))
    assert restored_marker is not None
    assert restored_marker["phase"] == "restored"
    assert restored_marker["report_id"] == report["report_id"]
    assert restored_marker["backup_path"] == str(backup)
    after = updater.journal_store.load_state(updater.STATE_PATH)
    assert after["applying"]["rollback"] is True
    assert after["applying"]["restore_incomplete"] is True
    assert after["restore_consent"]["report_id"] == report["report_id"]
    assert "synthetic-rollback" not in after["executed"]
    with closing(_connect(live)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == origin["schema_version"]
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2
    # No incompatible writer was opened: original tables, FTS, metadata,
    # attachment records and files survive the copy without reconciliation edits.
    _preserved(live, expected)
    assert _sha(live) == backup_hash
    assert _sha(backup) == backup_hash and _sha(source) == original_hash
    assert all(not Path(str(live) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
    with closing(sqlite3.connect(live)) as con:
        con.row_factory = sqlite3.Row
        denied = notify_transport.apply_transport_begin(
            con, {"command_id": "synthetic-begin-after-held-copy"}, {})
        assert denied["granted"] is False
        assert denied["error"] == "denied_restore_pending"
    stable = (_sha(live), Path(updater.STATE_PATH).read_bytes(),
              Path(updater.RESTORE_REPORT_PATH).read_bytes(), restored_marker)
    assert updater.recover_interrupted() == 1
    assert (_sha(live), Path(updater.STATE_PATH).read_bytes(),
            Path(updater.RESTORE_REPORT_PATH).read_bytes(),
            notify_spool.restore_pending(str(live.parent))) == stable
    assert restarts == [] and Path(updater.MARKER_PATH).exists()
    _preserved(live, expected)
    assert _sha(backup) == backup_hash and _sha(source) == original_hash


def test_same_schema_restored_witness_reconciles_then_resumes(
        tmp_path, monkeypatch, updater):
    """A same-schema post-swap witness can finish actual reconciliation.

    Build the approved post-swap state with the real staging primitive under
    both updater locks. No schema number/guard/reconcile stub or forced old-DB
    writer open is used; old-writer binary compatibility is not asserted.
    """
    origin = RELEASES[-1]
    source = _historical(tmp_path / "source", origin)
    # Create the current schema through the real migration, not a version pragma.
    migrated = ledger.Ledger(str(source))
    migrated.close()
    expected, original_hash = _records(source), _sha(source)
    live = Path(updater.LEDGER)
    shutil.copy2(source, live)
    shutil.copytree(source.parent / "attachments", live.parent / "attachments")
    monkeypatch.setattr(local_backup, "BACKUP_DIR", updater.BACKUP_DIR)
    backup = Path(local_backup.preupdate_backup(str(live)))
    backup_hash = _sha(backup)
    db = ledger.Ledger(str(live))
    try:
        with db.db:
            db.db.execute(
                "INSERT INTO messages(message_id,project_id,body_html,body_text,"
                "body_state,content_hash,posted_at_ts,first_seen) "
                "VALUES(203,101,'<p>synthetic later</p>','synthetic later','full',?,"
                "1788220920,200)", (hashlib.sha256(b"<p>synthetic later</p>").hexdigest(),))
    finally:
        db.close()
    report = _seed_consent(str(live), str(backup))
    assert restore_evidence.find_restore_consent(report, live_path=str(live)) is not None
    assert report["backup_schema"] == ledger.SCHEMA_VERSION
    restarts = []
    monkeypatch.setattr(updater, "_head_sha", lambda: "a" * 40)
    monkeypatch.setattr(update_apply, '_head_sha', updater._head_sha)
    monkeypatch.setattr(update_execution, '_head_sha', updater._head_sha)
    monkeypatch.setattr(update_recovery, '_head_sha', updater._head_sha)
    monkeypatch.setattr(update_repository, '_head_sha', updater._head_sha)
    monkeypatch.setattr(update_restore, '_head_sha', updater._head_sha)
    monkeypatch.setattr(update_runtime_migration, '_head_sha', updater._head_sha)
    monkeypatch.setattr(updater, "_tree_clean", lambda: True)
    monkeypatch.setattr(update_apply, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(update_execution, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(update_preflight, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(update_recovery, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(update_restore, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(update_runtime_migration, '_tree_clean', updater._tree_clean)
    monkeypatch.setattr(updater, "restart_agents",
                        lambda bounce=True: restarts.append(bounce) or [])
    monkeypatch.setattr(update_apply, 'restart_agents', updater.restart_agents)
    monkeypatch.setattr(update_recovery, 'restart_agents', updater.restart_agents)
    monkeypatch.setattr(update_runtime_migration, 'restart_agents', updater.restart_agents)
    state = updater.journal_store.default_state()
    entry = {"tag": origin["release"], "sha": "b" * 40, "prev_sha": "a" * 40,
             "schema_bump": False, "backup_path": str(backup), "at": 100}
    state["applied"] = [entry]
    state["applying"] = updater._rollback_applying(entry, "b" * 40, "synthetic-rollback")
    state["applying"]["restore_incomplete"] = True
    state["stages"] = [{"stage": "rollback", "at": 100}]
    update_fd = updater.acquire_update_lock()
    assert update_fd is not None
    run_fd = None
    try:
        run_fd = updater._acquire_run_lock_wait()
        assert run_fd is not None
        updater._consent_hold(state, updater.RestoreConsentPending(report), str(backup))
        updater._write_marker()
        updater._replace_database(
            str(backup), report["backup_sha256"],
            lambda: notify_spool.mark_restored(
                updater.DATA, backup_path=str(backup), by="mcs_update",
                report_id=report["report_id"]))
    finally:
        try:
            if run_fd is not None:
                os.close(run_fd)
        finally:
            os.close(update_fd)
    with closing(_connect(live)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == ledger.SCHEMA_VERSION
    _preserved(live, expected)
    assert updater.recover_interrupted() == 0
    assert restarts == [True]
    assert not Path(updater.MARKER_PATH).exists()
    assert notify_spool.restore_pending(str(live.parent)) is None
    after = updater.journal_store.load_state(updater.STATE_PATH)
    assert after["applying"] is None
    assert after["stages"] == []
    assert after["executed"]["synthetic-rollback"]["result"] == "rolled_back"
    with closing(_connect(live)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == ledger.SCHEMA_VERSION
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2
        event = con.execute(
            "SELECT state,next_try,progress FROM notify_outbox WHERE event_id=802"
        ).fetchone()
        assert event[0:2] == ("failed", None)
        assert json.loads(event[2])["hold_reason"] == "restore_text_unverified"
        if "notification_restore_holds" in expected:
            assert con.execute(
                "SELECT reason FROM notification_restore_holds WHERE hold_id=903"
            ).fetchone()[0] == "synthetic-historical-hold"
    # Reconciliation intentionally changes only disputed delivery records.
    durable = {table: rows for table, rows in expected.items()
               if table != "notify_outbox" and not table.startswith("notification_")}
    _preserved(live, durable)
    assert _sha(backup) == backup_hash
    assert _sha(source) == original_hash


@pytest.mark.parametrize("invalid", ["future", "corrupt", "incompatible", "interrupted"])
def test_invalid_recovery_candidate_is_refused_without_replacing_live(
        tmp_path, updater, invalid):
    source = _historical(tmp_path / "source", RELEASES[-1])
    live = Path(updater.LEDGER)
    shutil.copy2(source, live)
    candidate = tmp_path / "candidate.db"
    shutil.copy2(source, candidate)
    if invalid == "corrupt":
        candidate.write_bytes(b"fully synthetic non-SQLite bytes")
    else:
        with closing(sqlite3.connect(candidate)) as db:
            if invalid == "future":
                db.execute(f"PRAGMA user_version={ledger.SCHEMA_VERSION + 1}")
            elif invalid == "incompatible":
                db.execute("ALTER TABLE patients DROP COLUMN project_type")
            else:
                db.execute("CREATE TABLE attachments_v1(synthetic TEXT)")
            db.commit()
    original_hash, candidate_hash = _sha(live), _sha(candidate)

    assert not ledger.valid_mcs_db(str(candidate))
    with pytest.raises(updater.UpdateError, match="backup_invalid"):
        updater._restore_db(str(candidate))
    assert _sha(live) == original_hash
    assert _sha(candidate) == candidate_hash
    assert notify_spool.restore_pending(str(live.parent)) is None
    if invalid != "incompatible":
        with pytest.raises((ledger.MigrationError, sqlite3.DatabaseError)):
            ledger.Ledger(str(candidate))
        assert _sha(candidate) == candidate_hash

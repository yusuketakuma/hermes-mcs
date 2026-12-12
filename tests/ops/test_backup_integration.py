"""Explicit backup settings render safely and health reads only synthetic records."""
import lifecycle_io
import service_management
import scheduled_jobs
import json
from dataclasses import asdict
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

import mcs_backup
import backup_evidence
from backup_config import validate_backup_config
import mcs_setup
import health_report
from ledger import Ledger
from test_mcs_backup import NOW, world as world


@pytest.fixture
def backup_settings(tmp_path, monkeypatch):
    root, destination, scratch = (tmp_path / name for name in ("local", "external", "scratch"))
    for directory in (root, destination, scratch, root / "data", root / "snapshots"):
        directory.mkdir(mode=0o700)
    identity = destination.stat()
    policy = backup_evidence.BackupPolicy(
        destination=str(destination), destination_device=identity.st_dev,
        destination_inode=identity.st_ino, scratch_dir=str(scratch),
        policy_id="fictional", key_custody_confirmed=True, allow_os_openssl=True,
        max_snapshots=2, deletion="manual", max_rpo_seconds=200,
        max_snapshot_bytes=1024 * 1024)
    path = root / "policy.json"
    path.write_text(json.dumps({**asdict(policy), "scheduled": True}))
    path.chmod(0o600)
    monkeypatch.setattr(health_report, "HOME", str(root))
    monkeypatch.setattr(health_report.time, "time", lambda: 100)
    config = {"backup": {
        "enabled": True, "policy": str(path), "snapshot_dir": str(root / "snapshots"),
        "schedule": "17 3 * * *", "verify_interval_s": 60, "drill_interval_s": 120}}
    return root, config


def test_disabled_backup_never_reads_policy_or_keys(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("disabled backup must not inspect storage or keys")
    monkeypatch.setattr(backup_evidence, "load_policy", forbidden)
    monkeypatch.setattr(mcs_backup, "_keychain_read", forbidden)
    assert health_report.backup_health({}, 100) == {"state": "disabled", "reasons": []}
    assert service_management.service_substitutions({}, paths=mcs_setup._service_paths())["BACKUP_ENABLED"] == "0"


def test_backup_configuration_requires_owner_paths_schedule_and_intervals(backup_settings):
    _, config = backup_settings
    settings = config["backup"]
    assert validate_backup_config(settings) is None
    for key in ("policy", "snapshot_dir", "schedule", "verify_interval_s", "drill_interval_s"):
        incomplete = {k: v for k, v in settings.items() if k != key}
        assert validate_backup_config(incomplete) is not None
    for schedule in ("60 3 * * *", "17 24 * * *", "*/5 * * * *", "17 3 * * 1"):
        assert validate_backup_config({**settings, "schedule": schedule}) is not None
    subs = service_management.service_substitutions(config, paths=mcs_setup._service_paths())
    assert subs["BACKUP_ENABLED"] == "1"
    assert subs["BACKUP_POLICY"] == settings["policy"]
    assert subs["BACKUP_SNAPSHOT_DIR"] == settings["snapshot_dir"]


def test_backup_health_requires_drill_and_keeps_records_out_of_output(
        backup_settings, monkeypatch):
    root, config = backup_settings
    state_path = root / "data" / "backup_state.json"
    state = {"v": 1, "policy_id": "fictional", "last_offsite_at": 100,
             "last_verify_at": 100, "source_last_successful_run": 100,
             "receipt": {"bundle": "PRIVATE_PATH_CANARY", "sha256": "a" * 64}}
    state_path.write_text(json.dumps(state))
    state_path.chmod(0o600)
    def forbidden(*args, **kwargs):
        pytest.fail("health must not read keys")
    monkeypatch.setattr(mcs_backup, "_keychain_read", forbidden)
    assert health_report.backup_health(config, 100)["reasons"] == ["backup_drill_at_unknown"]
    state["last_drill_at"] = 100
    state_path.write_text(json.dumps(state))
    health = health_report.backup_health(config, 100)
    assert health["state"] == "ok"
    assert "PRIVATE_PATH_CANARY" not in json.dumps(health)
    assert "policy_id" not in health
    assert "backup_verify_at_stale" in health_report.backup_health(config, 161)["reasons"]
    assert "backup_rpo_exceeded" in health_report.backup_health(config, 301)["reasons"]
    monkeypatch.setattr(health_report, "attachment_free_mb", lambda: 10000)
    monkeypatch.setattr(health_report, "prev_health", lambda: {})
    with_db = Ledger(str(root / "data" / "synthetic.db"))
    try:
        state["last_action_status"] = "failed"
        state_path.write_text(json.dumps(state))
        report = health_report.build_health(with_db.db, {"errors": []}, "ok", cfg=config)
        assert report["overall"] == "degraded"
        assert report["backup"]["reasons"] == ["backup_failed"]
        assert report["backup"]["failure_code"] is None       # cause not recorded
        state.update(last_error="backup_retention_capacity")
        state_path.write_text(json.dumps(state))
        detail = health_report.backup_health(config, 100)
        assert detail["reasons"] == ["backup_failed"]
        assert detail["failure_code"] == "backup_retention_capacity"
        assert "backup_not_verified" in report["state_reasons"]
    finally:
        with_db.close()


def test_backup_health_surfaces_method_generations_immutability_and_escrow_overdue(
        backup_settings):
    root, config = backup_settings
    policy_path = root / "policy.json"
    document = json.loads(policy_path.read_text())
    document["generation_retention"] = {"daily": 1, "weekly": 1, "monthly": 1}
    document["cloud"] = {
        "endpoint": "https://backup.invalid", "bucket": "facility-backups",
        "region": "ap-northeast-1", "region_jurisdiction": "jp", "url_style": "path",
        "write_access_key_env": "CLOUD_WRITE_ACCESS", "write_secret_key_env": "CLOUD_WRITE_SECRET",
        "read_access_key_env": "CLOUD_READ_ACCESS", "read_secret_key_env": "CLOUD_READ_SECRET",
        "timeout_seconds": 5, "require_object_lock": True, "min_retention_seconds": 60}
    document["independent_escrow_interval_seconds"] = 10
    policy_path.write_text(json.dumps({**document, "scheduled": True}))
    policy_path.chmod(0o600)
    state = {"v": 1, "policy_id": "fictional", "last_offsite_at": 100,
             "last_verify_at": 100, "last_drill_at": 100,
             "source_last_successful_run": 100,
             "cloud_objects": {
                 "snapshot-" + "a" * 32 + ".mcsb": {
                     "object": "snapshot-" + "a" * 32 + ".mcsb",
                     "sha256": "a" * 64, "size": 10, "uploaded_at": 100,
                     "object_lock_retain_until": 200,
                     "object_lock_mode": "COMPLIANCE"},
                 "snapshot-" + "c" * 32 + ".mcsb": {
                     "object": "snapshot-" + "c" * 32 + ".mcsb",
                     "sha256": "c" * 64, "size": 10, "uploaded_at": 10,
                     "object_lock_retain_until": 50,
                     "object_lock_mode": "COMPLIANCE"}}}
    state_path = root / "data" / "backup_state.json"
    state_path.write_text(json.dumps(state))
    state_path.chmod(0o600)

    health = health_report.backup_health(config, 100)

    assert health["methods"]["offsite"]["meets_required_generations"] is False
    assert health["methods"]["cloud"]["generation_count"] == 2
    assert health["methods"]["cloud"]["immutable_count"] == 1
    assert health["methods"]["cloud"]["latest_at"] == 100
    assert "backup_generation_retention_short" in health["reasons"]
    assert health["independent_escrow_overdue"] is True
    assert "backup_escrow_drill_overdue" in health["reasons"]
    assert "CLOUD_READ_SECRET" not in json.dumps(health)


def _generation_health_state(root, config):
    policy_path = root / "policy.json"
    document = json.loads(policy_path.read_text())
    document["generation_retention"] = {"daily": 1, "weekly": 1, "monthly": 1}
    policy_path.write_text(json.dumps(document))
    policy_path.chmod(0o600)
    state = {"v": 1, "policy_id": "fictional", "last_offsite_at": 100,
             "last_verify_at": 100, "last_drill_at": 100,
             "source_last_successful_run": 100}
    state_path = root / "data" / "backup_state.json"
    state_path.write_text(json.dumps(state))
    state_path.chmod(0o600)
    return state_path


def test_embedded_generation_and_cloud_proofs_migrate_to_bounded_shards(backup_settings):
    root, config = backup_settings
    state_path = _generation_health_state(root, config)
    bundle = "snapshot-" + "a" * 32 + ".mcsb"
    proof = {"sha256": "a" * 64, "created_at": 90, "verified_at": 95,
             "format_version": 3}
    cloud = {"object": bundle, "sha256": "a" * 64, "size": 10,
             "uploaded_at": 100, "object_lock_retain_until": 200,
             "object_lock_mode": "COMPLIANCE"}
    state = json.loads(state_path.read_text())
    state.update(generation_receipts={bundle: proof}, cloud_objects={bundle: cloud})
    state_path.write_text(json.dumps(state))
    state_path.chmod(0o600)
    policy, _disabled = backup_evidence.load_policy(config["backup"]["policy"])
    records = backup_evidence.open_records(str(root / "data"), policy)

    migrated = backup_evidence.migrate_generation_receipts(records, state)
    migrated = backup_evidence.migrate_cloud_objects(records, migrated)

    assert "generation_receipts" not in migrated
    assert "cloud_objects" not in migrated
    assert backup_evidence.read_generation_proofs(records, migrated)[bundle] == proof
    assert backup_evidence.read_cloud_object_proofs(records, migrated)[bundle] == cloud
    assert (root / "data/generation_receipts" / (bundle + ".json")).stat().st_size < 1024
    assert (root / "data/cloud_objects" / (bundle + ".json")).stat().st_size < 1024


def _health_state_without_generation_policy(root):
    state = {"v": 1, "policy_id": "fictional", "last_offsite_at": 100,
             "last_verify_at": 100, "last_drill_at": 100,
             "source_last_successful_run": 100}
    state_path = root / "data" / "backup_state.json"
    state_path.write_text(json.dumps(state))
    state_path.chmod(0o600)


def test_corrupt_offsite_proof_is_health_degraded_without_retention_policy(backup_settings):
    root, config = backup_settings
    _health_state_without_generation_policy(root)
    directory = root / "data" / "generation_receipts"
    directory.mkdir(mode=0o700)
    corrupt = directory / ("snapshot-" + "b" * 32 + ".mcsb.json")
    corrupt.write_text("not-json")
    corrupt.chmod(0o600)

    health = health_report.backup_health(config, 100)

    assert health["state"] == "degraded"
    assert "backup_generation_evidence_invalid" in health["reasons"]
    assert health["methods"]["offsite"]["evidence_error"] is True


def test_corrupt_cloud_proof_is_health_degraded_without_retention_policy(backup_settings):
    root, config = backup_settings
    _health_state_without_generation_policy(root)
    policy_path = root / "policy.json"
    document = json.loads(policy_path.read_text())
    document["cloud"] = {
        "endpoint": "https://backup.invalid", "bucket": "facility-backups",
        "region": "ap-northeast-1", "region_jurisdiction": "jp", "url_style": "path",
        "write_access_key_env": "CLOUD_WRITE_ACCESS", "write_secret_key_env": "CLOUD_WRITE_SECRET",
        "read_access_key_env": "CLOUD_READ_ACCESS", "read_secret_key_env": "CLOUD_READ_SECRET",
        "timeout_seconds": 5, "require_object_lock": True, "min_retention_seconds": 60}
    policy_path.write_text(json.dumps(document))
    policy_path.chmod(0o600)
    directory = root / "data" / "cloud_objects"
    directory.mkdir(mode=0o700)
    corrupt = directory / ("snapshot-" + "b" * 32 + ".mcsb.json")
    corrupt.write_text("not-json")
    corrupt.chmod(0o600)

    health = health_report.backup_health(config, 100)

    assert health["state"] == "degraded"
    assert "backup_generation_evidence_invalid" in health["reasons"]
    assert health["methods"]["cloud"]["evidence_error"] is True


def test_offsite_generation_shortage_does_not_hide_corrupt_cloud_proof(backup_settings):
    root, config = backup_settings
    _generation_health_state(root, config)
    policy_path = root / "policy.json"
    document = json.loads(policy_path.read_text())
    document["cloud"] = {
        "endpoint": "https://backup.invalid", "bucket": "facility-backups",
        "region": "ap-northeast-1", "region_jurisdiction": "jp", "url_style": "path",
        "write_access_key_env": "CLOUD_WRITE_ACCESS", "write_secret_key_env": "CLOUD_WRITE_SECRET",
        "read_access_key_env": "CLOUD_READ_ACCESS", "read_secret_key_env": "CLOUD_READ_SECRET",
        "timeout_seconds": 5, "require_object_lock": True, "min_retention_seconds": 60}
    policy_path.write_text(json.dumps(document))
    policy_path.chmod(0o600)
    directory = root / "data" / "cloud_objects"
    directory.mkdir(mode=0o700)
    corrupt = directory / ("snapshot-" + "b" * 32 + ".mcsb.json")
    corrupt.write_text("not-json")
    corrupt.chmod(0o600)

    health = health_report.backup_health(config, 100)

    assert health["state"] == "degraded"
    assert "backup_generation_evidence_invalid" in health["reasons"]
    assert "backup_generation_retention_short" in health["reasons"]


def test_staged_daily_backup_copy_is_not_local_generation_evidence(backup_settings):
    root, config = backup_settings
    backups = root / "data" / "backups"
    backups.mkdir(mode=0o700)
    (backups / "ledger-20261212-ab.staged.db.tmp").write_bytes(b"synthetic staged copy")
    policy, _disabled = backup_evidence.load_policy(config["backup"]["policy"])

    methods = backup_evidence.generation_methods(str(root / "data"), policy, {})

    assert methods["local"]["generation_count"] == 0
    assert methods["local"]["latest_at"] is None


def test_compressed_daily_backup_copy_is_local_generation_evidence(backup_settings):
    root, config = backup_settings
    backups = root / "data" / "backups"
    backups.mkdir(mode=0o700)
    (backups / "ledger-20261211.db.xz").write_bytes(b"synthetic compressed copy")
    (backups / "ledger-20261211.db.xz.sha256").write_bytes(b"0" * 64)
    (backups / "ledger-20261212.db").write_bytes(b"synthetic copy")
    policy, _disabled = backup_evidence.load_policy(config["backup"]["policy"])

    methods = backup_evidence.generation_methods(str(root / "data"), policy, {})

    assert methods["local"]["generation_count"] == 2


def test_same_day_plain_and_compressed_copies_count_as_one_generation(backup_settings):
    root, config = backup_settings
    backups = root / "data" / "backups"
    backups.mkdir(mode=0o700)
    # an interrupted compression leaves both forms of the same day behind
    (backups / "ledger-20261211.db.xz").write_bytes(b"synthetic compressed copy")
    (backups / "ledger-20261211.db.xz.sha256").write_bytes(b"0" * 64)
    (backups / "ledger-20261211.db").write_bytes(b"synthetic plain copy")
    (backups / "ledger-20261212.db").write_bytes(b"synthetic copy")
    policy, _disabled = backup_evidence.load_policy(config["backup"]["policy"])

    methods = backup_evidence.generation_methods(str(root / "data"), policy, {})

    assert methods["local"]["generation_count"] == 2


def test_unproven_offsite_file_is_not_counted_as_generation_evidence(backup_settings):
    root, config = backup_settings
    _generation_health_state(root, config)
    garbage = root.parent / "external" / ("snapshot-" + "b" * 32 + ".mcsb")
    garbage.write_bytes(b"not a proven backup generation")
    garbage.chmod(0o600)

    health = health_report.backup_health(config, 100)

    offsite = health["methods"]["offsite"]
    assert offsite["generation_count"] == 0
    assert offsite["unproven_file_count"] == 1
    assert offsite["meets_required_generations"] is False
    assert health["state"] == "degraded"
    assert "backup_generation_retention_short" in health["reasons"]


def test_offsite_scan_failure_is_retention_unknown_not_ok(backup_settings, monkeypatch):
    root, config = backup_settings
    _generation_health_state(root, config)
    monkeypatch.setattr(backup_evidence, "_scan_generation_names", lambda *args, **kwargs: None)

    health = health_report.backup_health(config, 100)

    offsite = health["methods"]["offsite"]
    assert offsite["generation_count"] is None
    assert offsite["unproven_file_count"] is None
    assert offsite["meets_required_generations"] is None
    assert health["state"] == "degraded"
    assert "backup_generation_retention_unknown" in health["reasons"]


def test_backup_health_without_generation_policy_does_not_judge(backup_settings):
    root, config = backup_settings
    state = {"v": 1, "policy_id": "fictional", "last_offsite_at": 100,
             "last_verify_at": 100, "last_drill_at": 100,
             "source_last_successful_run": 100}
    state_path = root / "data" / "backup_state.json"
    state_path.write_text(json.dumps(state))
    state_path.chmod(0o600)

    health = health_report.backup_health(config, 100)

    assert health["methods"]["offsite"]["required_tier_counts"] is None
    assert health["methods"]["offsite"]["meets_required_generations"] is None
    assert "backup_generation_retention_short" not in health["reasons"]


def test_invalid_private_policy_is_a_safe_failed_health_state(backup_settings):
    root, config = backup_settings
    (root / "policy.json").chmod(0o644)
    assert health_report.backup_health(config, 100) == {
        "state": "failed", "reasons": ["backup_io_or_policy_failed"]}


def test_explicit_static_path_and_two_hours_are_shared_by_both_schedulers(
        backup_settings, monkeypatch):
    from types import SimpleNamespace
    from mcs_standalone.runtime import Runtime
    root, cfg = backup_settings
    backup = cfg["backup"]
    backup["snapshot"] = str(root / "snapshots/ledger-snapshot.db")
    del backup["snapshot_dir"]
    backup["schedule"] = "17 3,15 * * *"
    jobs = scheduled_jobs.configured_cron_jobs(cfg)
    assert jobs[:-1] == scheduled_jobs.CRON_JOBS
    assert jobs[-1][1:] == ("17 3,15 * * *", "mcs_offsite.sh")
    calendars = [{"Hour": 3, "Minute": 17}, {"Hour": 15, "Minute": 17}]
    assert scheduled_jobs.calendar_entries(backup["schedule"]) == calendars
    independent = Runtime(root, {**cfg, "runtime_mode": "standalone"})
    assert dict(independent.schedules)["mcs_offsite"] == calendars
    assert len(independent.schedules) == len(scheduled_jobs.CRON_JOBS) + 1
    entries = []
    calls = []
    monkeypatch.setattr(mcs_setup, "SCRIPTS_DIR", str(root / "scripts"))

    def hermes(argv, **kwargs):
        calls.append(argv)
        if argv[2] == "list":
            text = "\n".join(
                f"  {entry['id']}\n    Name: {entry['name']}\n"
                f"    Schedule: {entry['schedule']}\n    Script: {entry['script']}"
                for entry in entries) if entries else "No scheduled jobs."
            return SimpleNamespace(returncode=0, stdout=text, stderr="")
        if argv[2] == "create":
            entries.append({"id": f"{len(entries) + 1:06x}",
                            "name": argv[argv.index("--name") + 1],
                            "schedule": argv[3], "script": argv[argv.index("--script") + 1]})
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(lifecycle_io, 'run_bounded', hermes)
    monkeypatch.setattr(mcs_setup.subprocess, "run", hermes)
    problems, _ = service_management.sync_cron({'cron': []}, 'synthetic-hermes', {'cron': []}, lambda _: None, False, jobs=jobs)
    assert problems == 0
    offsite = [call for call in calls if call[2] == "create" and call[3] == backup["schedule"]]
    assert len(offsite) == 1
    assert offsite[0][offsite[0].index("--script") + 1] == "mcs_offsite.sh"


@pytest.mark.parametrize("schedule", ["0 2,14 * * *", "59 0,23 * * *",
                                     "17 " + ",".join(map(str, range(24))) + " * * *"])
def test_bounded_explicit_hour_lists_are_representable(backup_settings, schedule):
    _, cfg = backup_settings
    cfg["backup"]["schedule"] = schedule
    assert validate_backup_config(cfg["backup"]) is None
    assert len(scheduled_jobs.calendar_entries(schedule)) == len(schedule.split()[1].split(","))


@pytest.mark.parametrize("schedule", [
    "17 3,3 * * *", "17 3,03 * * *", "17 3,24 * * *",
    "17 3, * * *", "17 * * * *", "17 */12 * * *",
    "*/5 3,15 * * *", "60 3,15 * * *", "17 3,15 1 * *",
    "17 " + ",".join(["1"] * 25) + " * * *",
])
def test_invalid_or_unbounded_backup_cadence_never_creates_jobs(backup_settings, schedule):
    _, cfg = backup_settings
    cfg["backup"]["schedule"] = schedule
    with pytest.raises(ValueError, match="backup_config_invalid"):
        scheduled_jobs.configured_cron_jobs(cfg)


@pytest.mark.parametrize("sources", [
    {}, {"snapshot": "relative.db"}, {"snapshot": ""},
    {"snapshot": True}, {"snapshot": "/synthetic/static.db", "snapshot_dir": "/synthetic"},
])
def test_explicit_source_selector_cannot_be_missing_relative_or_ambiguous(
        backup_settings, sources):
    _, cfg = backup_settings
    del cfg["backup"]["snapshot_dir"]
    cfg["backup"].update(sources)
    with pytest.raises(ValueError, match="backup_config_invalid"):
        service_management.service_substitutions(cfg, paths=mcs_setup._service_paths())


@pytest.mark.parametrize("mode", ["hermes", "standalone"])
@pytest.mark.parametrize("age", ["fresh", "stale", "unknown"])
def test_rendered_wrapper_consumes_only_explicit_static_generation(
        world, monkeypatch, tmp_path, mode, age):
    import ledger
    daily, _, _, policy = world
    if age != "fresh":
        with sqlite3.connect(daily) as db:
            db.execute("UPDATE runs SET finished_at=?",
                       (NOW - 86401 if age == "stale" else None,))
    published = ledger.publish_snapshot(str(daily), str(tmp_path / "published ' snapshots"))
    assert Path(published).name == "ledger-snapshot.db"
    source = Path(published)
    before = (hashlib.sha256(source.read_bytes()).hexdigest(), source.stat().st_mtime_ns)
    root = tmp_path / "local"
    (root / "data").mkdir(mode=0o700, parents=True)
    (root / "venv/bin").mkdir(parents=True)
    repo = Path(__file__).resolve().parents[2]
    import run_log_install
    recovery = root / "private-recovery"
    run_log_install.prepare(root, repo, recovery, promote=True)
    calls = tmp_path / "wrapper-argv.json"
    driver = root / "venv/bin/python3"
    driver.write_text(
        f"#!{sys.executable}\n"
        "import json,os,runpy,sys\n"
        "if sys.argv[1:2] == ['-I']:\n"
        "    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
        f"runpy.run_path({str(repo / 'tests/conftest.py')!r})\n"
        "import mcs_backup\n"
        f"mcs_backup.time.time=lambda:{NOW!r}\n"
        f"with open({str(calls)!r},'w') as stream:json.dump(sys.argv[1:],stream)\n"
        "sys.exit(mcs_backup.main(sys.argv[2:],keychain_reader=lambda:bytes(range(32))))\n")
    driver.chmod(0o700)
    policy_path = root / "owner ' policy.json"
    policy_path.write_text(json.dumps({**asdict(policy), "scheduled": True}))
    policy_path.chmod(0o600)
    cfg = {"runtime_mode": mode, "backup": {
        "enabled": True, "policy": str(policy_path), "snapshot": str(source),
        "schedule": "17 3,15 * * *", "verify_interval_s": 3600, "drill_interval_s": 86400}}
    monkeypatch.setattr(mcs_setup, "HOME", str(root))
    monkeypatch.setattr(mcs_setup, "RECOVERY_DIR", str(recovery))
    monkeypatch.setattr(mcs_setup, "HERMES_PY", str(driver))
    wrapper = root / "wrapper.sh"
    wrapper.write_text(dict(service_management.rendered_scripts(service_management.service_substitutions(cfg, paths=mcs_setup._service_paths()), paths=mcs_setup._service_paths()))[
        "mcs_offsite.sh"])
    result = subprocess.run(["/bin/bash", str(wrapper)], capture_output=True, text=True,
                            env=dict(os.environ), timeout=30, check=False)
    argv = json.loads(calls.read_text())
    assert argv[0] == str(repo / "mcs/ops/mcs_backup.py")
    assert argv[argv.index("--snapshot") + 1] == str(source)
    assert "--snapshot-dir" not in argv and "--scheduled" in argv
    assert (hashlib.sha256(source.read_bytes()).hexdigest(), source.stat().st_mtime_ns) == before
    assert policy.max_rpo_seconds == 86400
    local = backup_evidence.status(str(root / "data"), policy)
    if age == "fresh":
        assert result.returncode == 0 and result.stdout == "" and result.stderr == ""
        assert local["source_last_successful_run"] == NOW and local["within_rpo"] is True
        state = backup_evidence.open_records(str(root / "data"), policy).load("backup_state.json")
        assert state["receipt"]["last_successful_run"] == NOW
    else:
        assert result.returncode == 1 and "backup or recovery verification requires attention (exit 1)" in result.stdout
        assert local["last_attempt_failed"] is True and local["last_offsite_at"] is None
        assert local["within_rpo"] is None
        assert not list(Path(policy.destination).glob("snapshot-*.mcsb"))
        assert health_report.backup_health(cfg, NOW)["state"] != "healthy"
    with pytest.raises(backup_evidence.BackupError, match="backup_no_valid_daily_snapshot"):
        backup_evidence.latest_snapshot(str(source.parent))


def test_standalone_host_owns_only_explicit_offsite_schedule(backup_settings):
    from mcs_standalone.runtime import Runtime

    root, config = backup_settings
    cfg = {**config, "runtime_mode": "standalone"}
    enabled = Runtime(root, cfg)
    assert dict(enabled.schedules)["mcs_offsite"] == [{"Minute": 17, "Hour": 3}]
    assert enabled.argv["mcs_offsite"][-1] == str(root / "scripts" / "mcs_offsite.sh")
    disabled = Runtime(root, {"runtime_mode": "standalone"})
    assert "mcs_offsite" not in disabled.argv
    assert len(disabled.schedules) == len(scheduled_jobs.CRON_JOBS)
    assert len(enabled.schedules) == len(disabled.schedules) + 1


def test_hermes_offsite_registration_and_disable_preserve_shared_jobs(
        backup_settings, monkeypatch):
    from types import SimpleNamespace

    _, config = backup_settings
    entries = [{"id": f"synthetic-{i}", "name": name, "schedule": schedule, "script": script}
               for i, (name, schedule, script) in enumerate(scheduled_jobs.CRON_JOBS)]
    entries.append({"id": "shared", "name": "shared external",
                    "schedule": "0 0 * * *", "script": "external.sh"})
    calls = []
    monkeypatch.setattr(service_management, 'inspect_cron', lambda _: [dict(row) for row in entries])
    def execute(argv, **kwargs):
        calls.append(argv)
        if argv[2] == "create":
            entries.append({"id": "synthetic-offsite", "name": argv[argv.index("--name") + 1],
                            "schedule": argv[3], "script": argv[argv.index("--script") + 1]})
        elif argv[2] == "remove":
            entries[:] = [row for row in entries if row["id"] != argv[3]]
        else:
            pytest.fail("unexpected synthetic cron operation")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(lifecycle_io, 'run_bounded', execute)
    enabled_manifest = {"cron": []}
    problems, _ = service_management.sync_cron({}, 'synthetic-hermes', enabled_manifest, lambda _: None, False, jobs=scheduled_jobs.configured_cron_jobs(config))
    assert problems == 0
    assert len(calls) == 1 and calls[0][2] == "create"
    assert calls[0][3] == "17 3 * * *"
    assert enabled_manifest["cron"][-1]["script"] == "mcs_offsite.sh"
    disabled_manifest = {"cron": []}
    problems, _ = service_management.sync_cron(enabled_manifest, 'synthetic-hermes', disabled_manifest, lambda _: None, False, jobs=scheduled_jobs.configured_cron_jobs({}))
    assert problems == 0
    assert calls[-1] == ["synthetic-hermes", "cron", "remove", "synthetic-offsite"]
    assert entries[-1]["id"] == "shared"
    assert len(entries) == len(scheduled_jobs.CRON_JOBS) + 1


@pytest.mark.parametrize("attempt", [None, {"status": "started"}])
def test_fresh_manual_drill_does_not_hide_due_or_unverified_periodic_drill(backup_settings, attempt):
    root, config = backup_settings
    policy_path = Path(config["backup"]["policy"])
    policy = json.loads(policy_path.read_text())
    policy["periodic_drill"] = {"interval_seconds": 60, "max_steps": 100000,
                                "max_seconds": 30, "max_records": 10, "retain_plaintext": True}
    policy_path.write_text(json.dumps(policy))
    state = {"v": 1, "policy_id": "fictional", "last_offsite_at": 100,
             "last_verify_at": 100, "last_drill_at": 100, "source_last_successful_run": 100}
    if attempt is not None:
        state["periodic_drill_attempt"] = attempt
    state_path = root / "data/backup_state.json"
    state_path.write_text(json.dumps(state))
    state_path.chmod(0o600)
    health = health_report.backup_health(config, 100)
    assert health["state"] == "degraded"
    assert health["reasons"] == ["backup_drill_at_stale" if attempt is None else "backup_drill_at_unknown"]
    assert health["periodic_drill_due"] is (True if attempt is None else None)

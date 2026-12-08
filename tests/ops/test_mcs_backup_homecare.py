"""Fully synthetic grouped ledger+home-care encrypted backup contracts."""
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import sqlite3

import pytest

import backup_evidence
import homecare_modules
import homecare_store
import local_backup
import mcs_backup as backup
import mcs_restore
import pharmacy_module
from test_mcs_backup import (KEY, _cli_args, _create, _read_v3_inner,
                              _rewrite_v3_inner, world as world)


def _paired_homecare(world, monkeypatch):
    """Create a synthetic live home-care DB and its same-day static local backup."""
    snapshot = Path(world[0])
    live = snapshot.parent.parent / "homecare.db"
    homecare_store.connect(live, [homecare_modules.CORE, pharmacy_module.MODULE]).close()
    monkeypatch.setattr(local_backup, "HOMECARE_DB", str(live))
    assert local_backup.daily_homecare_backup() is None
    paired = snapshot.parent / "homecare-20261003.db"
    assert paired.is_file()
    return live, paired


def _resumed_grouped_restore(world, tmp_path, name):
    policy = world[3]
    receipt = _create(world)
    parent = tmp_path / name
    parent.mkdir(mode=0o700)
    target = parent / "data"
    backup.restore(receipt["bundle"], receipt["sha256"], policy,
                   lambda: KEY, destination=str(target))
    plan = mcs_restore.plan(str(target), source_sha256=receipt["sha256"])
    approval = mcs_restore.approve(
        str(target), source_sha256=receipt["sha256"], plan_sha256=plan["plan_sha256"],
        confirm_human=True, actor="synthetic-owner", reason="synthetic recovery reviewed",
        custody_ref="synthetic-custody", delivery_policy="hold_all")
    resumed = mcs_restore.resume(
        str(target), receipt_sha256=approval["receipt_sha256"], confirm_human=True,
        actor="synthetic-owner", reason="synthetic recovery reviewed")
    assert resumed["writers_resumed"] is True
    return target, receipt, approval


def test_grouped_roundtrip_drill_restores_same_generation_homecare(world, monkeypatch):
    _live, paired = _paired_homecare(world, monkeypatch)
    snapshot, _source, _attachment, policy = world
    receipt = _create(world)
    inner = _read_v3_inner(Path(receipt["bundle"]), Path(world[3].scratch_dir))

    assert receipt["format_version"] == 3
    assert inner["group"] == {
        "kind": "local_daily_generation", "generation": "20261003",
        "pairing": "same_generation_date",
        "attachment_payloads_included": True,
        "attachment_payload_scope": "downloaded_current_payloads",
        "homecare_files_included": False,
        "homecare_files_status": "unsupported_format_absent"}
    assert [member["role"] for member in inner["members"]] == ["ledger", "homecare", "attachment"]
    assert inner["members"][1]["sha256"] == backup.file_sha256(paired)
    assert receipt["format_version"] == 3
    assert receipt["group_generation"] == "20261003"

    target = Path(policy.scratch_dir) / "group-drill"
    report = backup.verify(receipt["bundle"], receipt["sha256"], policy,
                           lambda: KEY, drill_destination=str(target))

    assert report["backup_format"] == 3
    assert report["group"]["generation"] == "20261003"
    assert backup.file_sha256(target / "ledger.db") == backup.file_sha256(snapshot)
    assert backup.file_sha256(target / "homecare.db") == backup.file_sha256(paired)
    drill = json.loads((target / "drill.json").read_text())
    assert set(drill) == {"v", "sha256", "plain_sha256", "verified_at", "inventory",
                          "restore_pending", "attachment_payloads_included", "backup_format"}
    evidence = json.loads((target / "bundle_members.json").read_text())
    homecare = evidence["members"][1]
    assert homecare["file"] == "homecare.db"
    assert homecare["inventory"]["migrations"]["core"] >= 1
    assert set(homecare["inventory"]["counts"]) == set(backup_evidence.HOMECARE_COUNT_TABLES)
    assert homecare["inventory"]["counts"]["patients"] == 0


def test_grouped_restore_places_homecare_beside_legacy_held_ledger(world, monkeypatch, tmp_path):
    _live, paired = _paired_homecare(world, monkeypatch)
    snapshot, _source, _attachment, policy = world
    receipt = _create(world)
    parent = tmp_path / "new-terminal"
    parent.mkdir(mode=0o700)
    target = parent / "data"

    report = backup.restore(receipt["bundle"], receipt["sha256"], policy,
                            lambda: KEY, destination=str(target))

    assert report["backup_format"] == 3
    assert backup.file_sha256(target / "ledger.db") == backup.file_sha256(snapshot)
    assert backup.file_sha256(target / "homecare.db") == backup.file_sha256(paired)
    restore_report = json.loads((target / "restore.json").read_text())
    assert set(restore_report) == {"v", "sha256", "plain_sha256", "verified_at", "inventory",
                                   "restore_pending", "attachment_payloads_included", "backup_format"}
    evidence = json.loads((target / "bundle_members.json").read_text())
    assert evidence["backup_format"] == 3
    assert evidence["group"]["pairing"] == "same_generation_date"

    plan = mcs_restore.plan(str(target), source_sha256=receipt["sha256"])
    approval = mcs_restore.approve(
        str(target), source_sha256=receipt["sha256"], plan_sha256=plan["plan_sha256"],
        confirm_human=True, actor="synthetic-owner", reason="synthetic recovery reviewed",
        custody_ref="synthetic-custody", delivery_policy="hold_all")
    assert approval["receipt_sha256"]


def test_grouped_writers_resumed_allows_normal_live_database_writes(world, monkeypatch, tmp_path):
    _paired_homecare(world, monkeypatch)
    target, _receipt, _approval = _resumed_grouped_restore(world, tmp_path, "live-terminal")
    assert mcs_restore.writers_resumed(str(target)) is True

    with sqlite3.connect(target / "ledger.db") as db:
        db.execute("PRAGMA user_version=1")
    with sqlite3.connect(target / "homecare.db") as db:
        db.execute("PRAGMA user_version=1")
    os.link(target / "attachments" / "1", target / "attachments" / "1.jpg")
    assert mcs_restore.writers_resumed(str(target)) is True
    (target / "attachments" / "1").unlink()

    assert mcs_restore.writers_resumed(str(target)) is True


def test_grouped_writers_resumed_rejects_homecare_delete_or_replace(world, monkeypatch, tmp_path):
    _paired_homecare(world, monkeypatch)
    target, _receipt, approval = _resumed_grouped_restore(world, tmp_path, "deleted-homecare")
    original = (target / "homecare.db").read_bytes()
    (target / "homecare.db").unlink()

    assert mcs_restore.writers_resumed(str(target)) is False
    with pytest.raises(mcs_restore.RestoreConsentError, match="restore_member_identity_mismatch"):
        mcs_restore.resume(
            str(target), receipt_sha256=approval["receipt_sha256"], confirm_human=True,
            actor="synthetic-owner", reason="synthetic recovery reviewed")

    replacement = target / "replacement.db"
    replacement.write_bytes(original)
    replacement.chmod(0o600)
    replacement.replace(target / "homecare.db")

    assert mcs_restore.writers_resumed(str(target)) is False
    with pytest.raises(mcs_restore.RestoreConsentError):
        mcs_restore.resume(
            str(target), receipt_sha256=approval["receipt_sha256"], confirm_human=True,
            actor="synthetic-owner", reason="synthetic recovery reviewed")


def test_tampered_grouped_homecare_blocks_restore_plan(world, monkeypatch, tmp_path):
    _paired_homecare(world, monkeypatch)
    policy = world[3]
    receipt = _create(world)
    parent = tmp_path / "tampered-terminal"
    parent.mkdir(mode=0o700)
    target = parent / "data"
    backup.restore(receipt["bundle"], receipt["sha256"], policy,
                   lambda: KEY, destination=str(target))
    with (target / "homecare.db").open("r+b") as db:
        db.write(b"tampered synthetic homecare prefix")

    with pytest.raises(mcs_restore.RestoreConsentError, match="restore_database_hash_mismatch"):
        mcs_restore.plan(str(target), source_sha256=receipt["sha256"])


def test_missing_grouped_homecare_blocks_restore_plan(world, monkeypatch, tmp_path):
    _paired_homecare(world, monkeypatch)
    policy = world[3]
    receipt = _create(world)
    parent = tmp_path / "missing-terminal"
    parent.mkdir(mode=0o700)
    target = parent / "data"
    backup.restore(receipt["bundle"], receipt["sha256"], policy,
                   lambda: KEY, destination=str(target))
    (target / "homecare.db").unlink()

    with pytest.raises(mcs_restore.RestoreConsentError, match="restore_database_hash_mismatch"):
        mcs_restore.plan(str(target), source_sha256=receipt["sha256"])


def test_attachments_intermediate_symlink_blocks_restore_plan(world, tmp_path):
    policy = world[3]
    receipt = _create(world)
    parent = tmp_path / "symlink-terminal"
    parent.mkdir(mode=0o700)
    target = parent / "data"
    backup.restore(receipt["bundle"], receipt["sha256"], policy,
                   lambda: KEY, destination=str(target))
    evidence = json.loads((target / "bundle_members.json").read_text())
    attachment = next(member for member in evidence["members"] if member["role"] == "attachment")
    member = target / attachment["file"]
    payload = member.read_bytes()
    member.unlink()
    member.parent.rmdir()
    evil = tmp_path / "evil-attachments"
    evil.mkdir(mode=0o700)
    evil_member = evil / member.name
    evil_member.write_bytes(payload)
    evil_member.chmod(0o600)
    (target / "attachments").symlink_to(evil, target_is_directory=True)

    with pytest.raises(mcs_restore.RestoreConsentError):
        mcs_restore.plan(str(target), source_sha256=receipt["sha256"])


def test_foreign_attachment_payload_blocks_restore_plan(world, tmp_path):
    policy = world[3]
    receipt = _create(world)
    parent = tmp_path / "foreign-attachment-terminal"
    parent.mkdir(mode=0o700)
    target = parent / "data"
    backup.restore(receipt["bundle"], receipt["sha256"], policy,
                   lambda: KEY, destination=str(target))
    foreign = target / "attachments" / "999"
    foreign.write_bytes(b"foreign synthetic payload")
    foreign.chmod(0o600)

    with pytest.raises(mcs_restore.RestoreConsentError, match="restore_metadata_mismatch"):
        mcs_restore.plan(str(target), source_sha256=receipt["sha256"])


def test_foreign_homecare_blocks_explicit_snapshot_restore_plan(world, tmp_path):
    policy = world[3]
    receipt = _create(world)
    parent = tmp_path / "foreign-homecare-terminal"
    parent.mkdir(mode=0o700)
    target = parent / "data"
    backup.restore(receipt["bundle"], receipt["sha256"], policy,
                   lambda: KEY, destination=str(target))
    foreign = target / "homecare.db"
    foreign.write_bytes(b"foreign synthetic homecare")
    foreign.chmod(0o600)

    with pytest.raises(mcs_restore.RestoreConsentError, match="restore_metadata_mismatch"):
        mcs_restore.plan(str(target), source_sha256=receipt["sha256"])


@pytest.mark.parametrize("replace_file", [False, True])
def test_post_resume_existing_attachment_tamper_is_rejected(world, monkeypatch, tmp_path, replace_file):
    _paired_homecare(world, monkeypatch)
    target, _receipt, _approval = _resumed_grouped_restore(world, tmp_path, "tampered-attachment")
    attachment = target / "attachments" / "1"
    original = attachment.read_bytes()
    mutated = bytes([original[0] ^ 1]) + original[1:]
    assert len(mutated) == len(original)
    if replace_file:
        attachment.unlink()
        attachment.write_bytes(mutated)
        attachment.chmod(0o600)
    else:
        with attachment.open("r+b") as stream:
            stream.write(mutated)

    assert mcs_restore.writers_resumed(str(target)) is False


def test_restore_publishes_ledger_after_paired_members(world, monkeypatch, tmp_path):
    _paired_homecare(world, monkeypatch)
    receipt = _create(world)
    parent = tmp_path / "ordering-terminal"
    parent.mkdir(mode=0o700)
    target = parent / "data"
    published = []
    real_link = os.link

    def observing_link(src, dst, *, src_dir_fd=None, dst_dir_fd=None,
                       follow_symlinks=True):
        published.append(Path(dst).name)
        return real_link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd,
                         follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", observing_link)
    backup.restore(receipt["bundle"], receipt["sha256"], world[3],
                   lambda: KEY, destination=str(target))

    assert published[-1] == "ledger.db"
    assert set(published) == {"ledger.db", "homecare.db", "1"}

    published.clear()
    drill = Path(world[3].scratch_dir) / "ordered-drill"
    backup.verify(receipt["bundle"], receipt["sha256"], world[3], lambda: KEY,
                  drill_destination=str(drill))

    assert published[-1] == "ledger.db"
    assert set(published) == {"ledger.db", "homecare.db", "1"}


def test_missing_same_generation_homecare_fails_closed(world, monkeypatch):
    _live, paired = _paired_homecare(world, monkeypatch)
    paired.unlink()

    with pytest.raises(backup_evidence.BackupError, match="backup_homecare_pair_required"):
        backup.offsite(str(world[0]), world[3], lambda: KEY)
    assert list(Path(world[3].destination).iterdir()) == []


def test_mismatched_homecare_generation_is_never_silently_paired(world, monkeypatch):
    _live, paired = _paired_homecare(world, monkeypatch)
    mismatched = paired.with_name("homecare-20261004.db")
    paired.rename(mismatched)

    with pytest.raises(backup_evidence.BackupError, match="backup_homecare_generation_mismatch"):
        backup.offsite(str(world[0]), world[3], lambda: KEY,
                       homecare_snapshot=str(mismatched))
    with pytest.raises(backup_evidence.BackupError, match="backup_homecare_pair_required"):
        backup.offsite(str(world[0]), world[3], lambda: KEY)
    assert list(Path(world[3].destination).iterdir()) == []


def test_group_size_cap_counts_ledger_and_homecare_together(world, monkeypatch):
    _live, paired = _paired_homecare(world, monkeypatch)
    snapshot = Path(world[0])
    too_small = replace(world[3], max_snapshot_bytes=snapshot.stat().st_size + paired.stat().st_size - 1)

    with pytest.raises(backup_evidence.BackupError, match="backup_group_size_exceeded"):
        backup.offsite(str(snapshot), too_small, lambda: KEY)
    assert list(Path(world[3].destination).iterdir()) == []


def test_invalid_homecare_member_fails_before_publication(world, monkeypatch):
    _live, paired = _paired_homecare(world, monkeypatch)
    paired.write_bytes(Path(world[0]).read_bytes())

    with pytest.raises(backup_evidence.BackupError, match="backup_homecare_schema_invalid"):
        backup.offsite(str(world[0]), world[3], lambda: KEY)
    assert list(Path(world[3].destination).iterdir()) == []


def test_invalid_homecare_migration_identity_is_rejected(world, monkeypatch):
    live, paired = _paired_homecare(world, monkeypatch)
    paired.unlink()
    with sqlite3.connect(live) as db:
        db.execute("INSERT INTO schema_migrations VALUES('bad!',1,'x','x',0)")
    assert local_backup.daily_homecare_backup() is None

    with pytest.raises(backup_evidence.BackupError, match="backup_homecare_schema_invalid"):
        backup.offsite(str(world[0]), world[3], lambda: KEY)
    assert list(Path(world[3].destination).iterdir()) == []


def test_gapped_homecare_module_migrations_are_rejected(world, monkeypatch):
    live, paired = _paired_homecare(world, monkeypatch)
    paired.unlink()
    with sqlite3.connect(live) as db:
        db.execute("DELETE FROM schema_migrations WHERE module='pharmacy' AND number=1")
    assert local_backup.daily_homecare_backup() is None

    with pytest.raises(backup_evidence.BackupError, match="backup_homecare_schema_invalid"):
        backup.offsite(str(world[0]), world[3], lambda: KEY)
    assert list(Path(world[3].destination).iterdir()) == []


def test_changed_homecare_migration_hash_is_rejected(world, monkeypatch):
    live, paired = _paired_homecare(world, monkeypatch)
    paired.unlink()
    with sqlite3.connect(live) as db:
        db.execute("UPDATE schema_migrations SET sha256='changed' WHERE module='core' AND number=1")
    assert local_backup.daily_homecare_backup() is None

    with pytest.raises(backup_evidence.BackupError, match="backup_homecare_schema_invalid"):
        backup.offsite(str(world[0]), world[3], lambda: KEY)
    assert list(Path(world[3].destination).iterdir()) == []


def test_unknown_homecare_migration_module_is_rejected(world, monkeypatch):
    _live, paired = _paired_homecare(world, monkeypatch)
    with sqlite3.connect(paired) as db:
        db.execute("INSERT INTO schema_migrations VALUES('future',1,'x','x',0)")

    with pytest.raises(backup_evidence.BackupError, match="backup_homecare_schema_invalid"):
        backup_evidence.homecare_inventory_snapshot(paired)


def test_signed_wrong_homecare_inventory_is_rejected(world, monkeypatch):
    _paired_homecare(world, monkeypatch)
    receipt = _create(world)
    path = Path(receipt["bundle"])
    _rewrite_v3_inner(
        path, Path(world[3].scratch_dir),
        lambda inner: inner["members"][1]["inventory"]["counts"].__setitem__("patients", 1))

    with pytest.raises(backup_evidence.BackupError, match="backup_inventory_mismatch"):
        backup.verify(str(path), backup.file_sha256(path), world[3], lambda: KEY)


def test_readiness_plan_reports_paired_homecare_inventory(world, monkeypatch, tmp_path):
    _paired_homecare(world, monkeypatch)
    snapshot, _source, _attachment, policy = world
    owner = tmp_path / "owner"
    owner.mkdir(mode=0o700)
    policy_path = owner / "policy.json"
    policy_path.write_text(json.dumps({**asdict(policy), "scheduled": False}))
    policy_path.chmod(0o600)
    records = tmp_path / "records"
    records.mkdir(mode=0o700)

    report = backup_evidence.plan(policy_path, snapshot=str(snapshot), state_dir=str(records))

    assert report["blockers"] == []
    assert report["inspection_status"] == "complete"
    facts = report["facts"]
    assert facts["group_generation"] == "20261003"
    assert facts["homecare_inventory"]["migrations"]["core"] >= 1
    assert facts["homecare_inventory_complete"] is True
    assert facts["homecare_files_included"] is False
    assert facts["attachment_payloads_included"] is True


def test_periodic_drill_retains_and_records_validated_group(world, monkeypatch, tmp_path):
    _paired_homecare(world, monkeypatch)
    policy = replace(world[3], periodic_drill=backup_evidence.PeriodicDrill(
        interval_seconds=60, max_steps=100_000_000, max_seconds=30,
        max_records=10, retain_plaintext=True))
    receipt = _create((*world[:3], policy))
    root = tmp_path / "records"
    root.mkdir(mode=0o700)
    records = backup_evidence.open_records(str(root), policy)
    with backup_evidence.record_lock(records):
        backup_evidence.record_success(
            records, backup_evidence.read_state(records, policy), "offsite", receipt)
    with backup_evidence.record_lock(records):
        result = backup._periodic_drill(records, policy, KEY, key_source="keychain")

    assert result == {"status": "complete", "due": False}
    slot = Path(policy.scratch_dir) / "periodic-drill"
    assert (slot / "held/ledger.db").is_file()
    assert (slot / "held/homecare.db").is_file()
    assert (slot / "held/bundle_members.json").is_file()
    assert (slot / "work/payload.gz").is_file()
    state = backup_evidence.read_state(records, policy)
    record = records.load(state["periodic_drill_attempt"]["record"])
    assert record["report"]["backup_format"] == 3
    assert record["report"]["group"]["generation"] == "20261003"
    assert "members" not in record["report"]
    members = json.loads((slot / "held/bundle_members.json").read_text())["members"]
    assert members[1]["role"] == "homecare"


def test_readiness_plan_blocks_missing_same_generation_pair(world, monkeypatch, tmp_path):
    _live, paired = _paired_homecare(world, monkeypatch)
    paired.unlink()
    snapshot, _source, _attachment, policy = world
    owner = tmp_path / "owner"
    owner.mkdir(mode=0o700)
    policy_path = owner / "policy.json"
    policy_path.write_text(json.dumps({**asdict(policy), "scheduled": False}))
    policy_path.chmod(0o600)

    report = backup_evidence.plan(policy_path, snapshot=str(snapshot))

    assert report["status"] == "blocked"
    assert "backup_homecare_pair_required" in report["blockers"]
    assert report["inspection_status"] != "complete"


def test_cli_offsite_accepts_explicit_same_generation_pair(world, monkeypatch, tmp_path, capsys):
    _live, paired = _paired_homecare(world, monkeypatch)
    args = _cli_args(world, tmp_path)

    assert backup.main([
        "offsite", *args, "--keychain", "--snapshot", str(world[0]),
        "--homecare-snapshot", str(paired)], keychain_reader=lambda: KEY) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["format_version"] == 3
    assert result["group_generation"] == "20261003"
    state = json.loads((tmp_path / "records/backup_state.json").read_text())
    assert result["member_sha256"]["homecare"]
    assert "member_sha256" not in state["receipt"]


def test_fixed_external_snapshot_fails_closed_when_state_evidences_homecare(world, monkeypatch, tmp_path, capsys):
    """A non-generation fixed source cannot prove a same-day pair when home-care is active."""
    _paired_homecare(world, monkeypatch)
    external = tmp_path / "external-fixed"
    external.mkdir(mode=0o700)
    fixed = external / "fixed-static.db"
    fixed.write_bytes(Path(world[0]).read_bytes())
    fixed.chmod(0o600)
    state_root = Path(world[0]).parent.parent
    args = _cli_args(world, tmp_path)
    args[-1] = str(state_root)
    before = set(Path(world[3].destination).glob("snapshot-*.mcsb"))

    assert backup.main([
        "offsite", *args, "--keychain", "--snapshot", str(fixed)],
        keychain_reader=lambda: KEY) == 1

    assert json.loads(capsys.readouterr().out)["error"] == "backup_homecare_pair_required"
    assert set(Path(world[3].destination).glob("snapshot-*.mcsb")) == before

    owner = tmp_path / "owner-fixed"
    owner.mkdir(mode=0o700)
    policy_path = owner / "policy.json"
    policy_path.write_text(json.dumps({**asdict(world[3]), "scheduled": False}))
    policy_path.chmod(0o600)
    report = backup_evidence.plan(policy_path, snapshot=str(fixed), state_dir=str(state_root))
    assert report["status"] == "blocked"
    assert "backup_homecare_pair_required" in report["blockers"]

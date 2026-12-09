"""Copies a human-approved operation takes before it writes: placement, room check and the receipt-allowlisted prune — synthetic ledger only."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest

import backup_names
import local_backup
import maintenance
import run_check
from common_testkit import make_ledger

KEEP = local_backup.OPERATION_BACKUP_KEEP_S
NOW = 1_900_000_000.0


@pytest.fixture
def world(tmp_path, monkeypatch):
    led = make_ledger(tmp_path, data_dir=True)
    data = tmp_path / "data"
    elsewhere = tmp_path / "default-backups"
    # Nothing may fall back to the module default when a directory is given.
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(elsewhere))
    usage = local_backup.shutil.disk_usage(tmp_path)
    monkeypatch.setattr(local_backup.shutil, "disk_usage",
                        lambda _: type(usage)(usage.total, usage.used, 16 * 1024**3))
    yield SimpleNamespace(led=led, data=data, db=str(data / "ledger.db"),
                          backups=data / "backups", elsewhere=elsewhere)
    led.close()


def _copy(world, kind="ocr_ack"):
    return Path(local_backup.operation_backup(world.db, kind, backup_dir=str(world.backups)))


def _receipt(world, backup, outcome="applied", raw=None):
    receipt = raw if raw is not None else json.dumps({"kind": "synthetic", "backup": backup})
    with world.led.db:
        world.led.db.execute("INSERT INTO command_receipts VALUES(?,?,?,?,?,?,?)",
                             (str(uuid.uuid4()), "0" * 64, None, None, outcome, receipt, NOW))


def _age(path, seconds):
    os.utime(path, (NOW - seconds, NOW - seconds))


def _prune(world):
    return local_backup.prune_operation_backups(world.db, backup_dir=str(world.backups), now=NOW)


def test_operation_copy_is_a_verified_private_ledger_copy_only_in_the_given_directory(world):
    path = _copy(world)
    assert path.parent == world.backups and path.is_file()
    assert path.stat().st_mode & 0o777 == 0o600
    assert world.backups.stat().st_mode & 0o777 == 0o700
    assert backup_names.backup_class(path.name) == "operation"
    assert backup_names.restorable(path.name)
    assert path.name.startswith("op-ocr_ack-")
    assert local_backup.valid_mcs_db(str(path))
    assert not world.elsewhere.exists()
    assert [n for n in os.listdir(world.backups)] == [path.name]   # no staging left behind
    cancel = _copy(world, "notification_cancel")
    assert backup_names.backup_class(cancel.name) == "operation"
    with pytest.raises(ValueError, match="operation_backup_kind_invalid"):
        local_backup.operation_backup(world.db, "../ocr_ack", backup_dir=str(world.backups))


def test_operation_copies_are_listed_with_the_other_generations(world, monkeypatch):
    path = _copy(world)
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(world.backups))
    assert [(n, kind) for n, kind, _ in local_backup.generations()] == [(path.name, "operation")]
    assert local_backup.backup_bytes_by_class()["operation"] == path.stat().st_size


def test_low_disk_rejects_with_the_command_token_before_writing(world, monkeypatch):
    monkeypatch.setattr(local_backup.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(ValueError, match="^backup_disk_low$"):
        _copy(world)
    assert list(world.backups.iterdir()) == []


def test_failed_verification_keeps_the_commands_token(world, monkeypatch):
    monkeypatch.setattr(local_backup, "_valid", lambda path, deadline: False)
    with pytest.raises(ValueError, match="^backup_verification_failed$"):
        _copy(world)
    assert list(world.backups.iterdir()) == []


def test_a_committed_copy_is_kept_through_the_retention_and_deleted_after(world):
    path = _copy(world)
    _receipt(world, f"backups/{path.name}")
    _age(path, KEEP)
    assert _prune(world) == 0 and path.exists()
    _age(path, KEEP + 1)
    assert _prune(world) == 1 and not path.exists()


def test_relative_and_absolute_receipt_paths_both_name_their_copy(world):
    relative, absolute = _copy(world), _copy(world, "notification_cancel")
    _receipt(world, f"backups/{relative.name}")
    _receipt(world, str(absolute))
    for path in (relative, absolute):
        _age(path, KEEP + 60)
    assert _prune(world) == 2
    assert list(world.backups.iterdir()) == []


def test_copies_no_applied_receipt_names_are_never_deleted(world):
    uncommitted, rejected, young, unreadable = (_copy(world) for _ in range(4))
    _receipt(world, f"backups/{rejected.name}", outcome="rejected")
    _receipt(world, f"backups/{young.name}")
    _receipt(world, None, raw='{"backup": "backups/' + unreadable.name + '", "backup": "x"}')
    _receipt(world, None, raw='not json backups/' + unreadable.name + ' op-')
    # An applied receipt naming a file outside the operation class is not a licence either.
    hand = world.backups / "op-copy-by-hand.db"
    hand.write_bytes(b"synthetic")
    _receipt(world, str(hand))
    old_place = world.data / "ocr_alert_acknowledgements" / str(uuid.uuid4()) / "before-abc.db"
    old_place.parent.mkdir(parents=True)
    old_place.write_bytes(b"synthetic")
    _receipt(world, str(old_place.relative_to(world.data)))
    for path in (uncommitted, rejected, unreadable, hand, old_place):
        _age(path, KEEP + 60)
    _age(young, KEEP - 60)
    assert _prune(world) == 0
    assert all(p.exists() for p in (uncommitted, rejected, young, unreadable, hand, old_place))


def test_a_copy_with_sqlite_sidecars_is_kept(world):
    path = _copy(world)
    _receipt(world, f"backups/{path.name}")
    _age(path, KEEP + 60)
    Path(str(path) + "-wal").write_bytes(b"")
    assert _prune(world) == 0 and path.exists()


def test_an_unreadable_ledger_deletes_nothing(world, tmp_path):
    path = _copy(world)
    _receipt(world, f"backups/{path.name}")
    _age(path, KEEP + 60)
    broken = tmp_path / "data" / "not-a-ledger.db"
    broken.write_bytes(b"synthetic, not sqlite")
    for db in (str(broken), str(tmp_path / "data" / "missing.db")):
        assert local_backup.prune_operation_backups(db, backup_dir=str(world.backups), now=NOW) == 0
    assert local_backup.prune_operation_backups(world.db, backup_dir=str(world.backups),
                                                now=NOW, deadline=0.0) == 0
    assert path.exists()


def test_no_expired_copy_never_opens_the_ledger(world, monkeypatch):
    young = _copy(world)
    _age(young, KEEP - 60)
    monkeypatch.setattr(local_backup, "_applied_operation_backups",
                        lambda *a: pytest.fail("ledger opened without an expired copy"))
    assert _prune(world) == 0
    assert local_backup.prune_operation_backups(
        world.db, backup_dir=str(world.backups / "absent"), now=NOW) == 0


def test_housekeeping_records_pruned_operation_copies(monkeypatch):
    monkeypatch.setattr(local_backup, "daily_backup", lambda *a, **k: None)
    monkeypatch.setattr(local_backup, "daily_homecare_backup", lambda **k: None)
    monkeypatch.setattr(maintenance, "db_maintenance", lambda *a, **k: None)
    monkeypatch.setattr(maintenance, "prune_attachments", lambda *a: 0)
    monkeypatch.setattr(maintenance, "prune_leftovers", lambda: 0)
    calls = []
    monkeypatch.setattr(local_backup, "prune_operation_backups",
                        lambda db, **k: calls.append((db, k)) or 2)
    result = {"errors": []}
    run_check._housekeeping(result)
    assert result == {"errors": [], "operation_backups_pruned": 2}
    assert calls == [(run_check.DB, {"deadline": run_check._hard_deadline()})]

    def broken(*a, **k):
        raise PermissionError("synthetic")
    monkeypatch.setattr(local_backup, "prune_operation_backups", broken)
    result = {"errors": []}
    run_check._housekeeping(result)
    assert result == {"errors": ["operation_backup_prune: PermissionError"]}

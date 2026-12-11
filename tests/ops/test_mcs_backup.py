"""Real OS OpenSSL with synthetic SQLite; never live HOME, keys or services."""
from contextlib import closing
from dataclasses import asdict, replace
import gzip
import hashlib
import hmac
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import threading

import pytest

import ledger
import local_backup
import maintenance
import mcs_backup as backup
import mcs_restore
import backup_evidence
import held_restore
import mcs_view
import notify_spool
import notify_transport
import retention_prune
import mcs_util
from test_ledger_recovery_contract import _build_fixture

NOW = 1791000000.0
# Published synthetic test material, NOT a production encryption key.
KEY = bytes(range(32))


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(backup.time, "time", lambda: NOW)
    source_dir = tmp_path / "source"
    source_dir.mkdir(mode=0o700)
    source, attachment = _build_fixture(source_dir)
    db = ledger.Ledger(str(source))
    run = db.begin_run(None)
    db.finish_run(run, "ok")
    with db.db:
        db.db.execute(
            "INSERT INTO requests(project_id,source_message_id,source_hash,title,"
            "status,revision,created_at,updated_at) "
            "VALUES(1,1,'synthetic','synthetic request','open',1,?,?)", (NOW, NOW))
        db.db.execute(
            "INSERT INTO command_receipts(command_id,payload_hash,outcome,"
            "receipt_json,processed_at) VALUES('synthetic','synthetic','applied','{}',?)",
            (NOW,))
    db.close()
    # Production attachment_download stores payloads as absolute
    # <data>/attachments/<attachment_id>; keep the backup fixture on that shape.
    data_dir = source_dir / "data"
    payload_dir = data_dir / "attachments"
    payload_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    data_dir.chmod(0o700)
    payload_dir.chmod(0o700)
    original = attachment["attachments"] / "document.txt"
    with sqlite3.connect(source) as con:
        attachment_id = con.execute(
            "SELECT attachment_id FROM attachments WHERE file_id='file-1'").fetchone()[0]
        payload = payload_dir / str(attachment_id)
        payload.write_bytes(original.read_bytes())
        payload.chmod(0o600)
        con.execute("UPDATE attachments SET local_path=? WHERE attachment_id=?",
                    (str(payload), attachment_id))
        con.commit()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(source_dir / "backups"))
    monkeypatch.setattr(maintenance.time, "strftime", lambda *args: "20261003")
    # This fixture exercises backup contracts, not ambient disk capacity.
    usage = maintenance.shutil.disk_usage(source_dir)
    monkeypatch.setattr(maintenance.shutil, "disk_usage",
                        lambda _: type(usage)(usage.total, usage.used, 16 * 1024**3))
    assert local_backup.daily_backup(str(source)) is None
    snapshot = source_dir / "backups" / "ledger-20261003.db"
    destination, scratch = tmp_path / "medium", tmp_path / "local"
    destination.mkdir(mode=0o700)
    scratch.mkdir(mode=0o700)
    st = destination.stat()
    policy = backup_evidence.BackupPolicy(
        destination=str(destination), destination_device=st.st_dev,
        destination_inode=st.st_ino, scratch_dir=str(scratch),
        policy_id="synthetic-policy", key_custody_confirmed=True,
        allow_os_openssl=True, max_snapshots=4, deletion="manual",
        max_rpo_seconds=86400, max_snapshot_bytes=8 * 1024 * 1024)
    return snapshot, source, attachment, policy


def test_periodic_drill_fingerprint_keeps_the_legacy_policy_shape():
    policy = backup_evidence.BackupPolicy(
        destination="/medium", destination_device=123, destination_inode=456,
        scratch_dir="/scratch", policy_id="synthetic-policy", key_custody_confirmed=True,
        allow_os_openssl=True, max_snapshots=4, deletion="manual",
        max_rpo_seconds=86400, max_snapshot_bytes=8 * 1024 * 1024)
    assert backup_evidence.periodic_drill_fingerprint(policy) == \
        "df9b5b5f8384ed0788e418a0ee08bdfd3a588647dadf2dfbce647711f28dd770"


def _create(world):
    snapshot, _, _, policy = world
    return backup.offsite(str(snapshot), policy, lambda: KEY)


def _parts(path):
    data = Path(path).read_bytes()
    size = int.from_bytes(data[8:12], "big")
    return json.loads(data[12:12 + size]), data[12 + size:-32]


def _loopback_cloud(world, tmp_path, monkeypatch, *, lock_until="2099-01-01T00:00:00Z",
                    periodic_source=None):
    from test_backup_cloud import _S3Stub, _Server, _loopback_socket_guard

    _loopback_socket_guard(monkeypatch)
    home = tmp_path / "cloud-home"
    home.mkdir(mode=0o700, exist_ok=True)
    env = home / ".env"
    env.write_text("CLOUD_W_A=write-access\nCLOUD_W_S=write-secret\n"
                   "CLOUD_R_A=read-access\nCLOUD_R_S=read-secret\n")
    env.chmod(0o600)
    monkeypatch.setattr(mcs_util, "HOME", str(home))
    state = {"objects": {}, "requests": [], "lock_until": lock_until}
    server = _Server(("127.0.0.1", 0), _S3Stub)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    cloud = backup_evidence.CloudPolicy(
        endpoint=f"http://127.0.0.1:{server.server_address[1]}", bucket="bkt",
        region="ap-northeast-1", region_jurisdiction="jp", url_style="path",
        write_access_key_env="CLOUD_W_A", write_secret_key_env="CLOUD_W_S",
        read_access_key_env="CLOUD_R_A", read_secret_key_env="CLOUD_R_S",
        timeout_seconds=2, require_object_lock=True, min_retention_seconds=60)
    periodic = world[3].periodic_drill
    if periodic_source is not None:
        periodic = backup_evidence.PeriodicDrill(
            interval_seconds=1, max_steps=10_000_000, max_seconds=5.0,
            max_records=10, retain_plaintext=True, source=periodic_source)
    policy = replace(world[3], cloud=cloud, periodic_drill=periodic)
    return server, state, policy, thread


def _write_policy(policy, tmp_path):
    policy_path = tmp_path / "cloud-policy.json"
    policy_path.write_text(json.dumps(asdict(policy)))
    policy_path.chmod(0o600)
    records = tmp_path / "cloud-records"
    records.mkdir(mode=0o700, exist_ok=True)
    return ["--policy", str(policy_path), "--state-dir", str(records)], records


def test_cloud_upload_success_is_recorded_independently(world, tmp_path, capsys, monkeypatch):
    server, state, policy, thread = _loopback_cloud(world, tmp_path, monkeypatch)
    try:
        args, records_dir = _write_policy(policy, tmp_path)
        assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                           keychain_reader=lambda: KEY) == 0
        output = json.loads(capsys.readouterr().out)
        assert output["cloud_upload"]["status"] == "ok"
        stored = json.loads((records_dir / "backup_state.json").read_text())
        assert stored["last_offsite_at"] == output["created_at"]
        assert stored["last_cloud_upload_status"] == "ok"
        assert stored["last_cloud_upload_at"] == output["created_at"]
        assert len(state["objects"]) == 1
        record_objects = backup_evidence.read_cloud_object_proofs(
            backup_evidence.open_records(str(records_dir), policy), stored)
        cloud_object = record_objects[Path(output["bundle"]).name]
        assert cloud_object["sha256"] == output["sha256"]
        assert cloud_object["object_lock_mode"] == "COMPLIANCE"
        assert "cloud_objects" not in stored
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_cloud_upload_failure_does_not_revoke_local_success(world, tmp_path, capsys, monkeypatch):
    server, _state, policy, thread = _loopback_cloud(
        world, tmp_path, monkeypatch, lock_until=None)
    try:
        args, records_dir = _write_policy(policy, tmp_path)
        assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                           keychain_reader=lambda: KEY) == 1
        output = json.loads(capsys.readouterr().out)
        assert output["cloud_upload"] == {
            "status": "failed", "error": "backup_cloud_object_lock_missing"}
        stored = json.loads((records_dir / "backup_state.json").read_text())
        assert stored["last_offsite_at"] == output["created_at"]
        assert stored["last_action_status"] == "ok"
        assert stored["last_cloud_upload_status"] == "failed"
        assert stored["last_cloud_error"] == "backup_cloud_object_lock_missing"
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_cloud_periodic_drill_receipt_decrypts_and_places_members(world, tmp_path, capsys, monkeypatch):
    server, _state, policy, thread = _loopback_cloud(
        world, tmp_path, monkeypatch, periodic_source="cloud")
    try:
        args, records_dir = _write_policy(policy, tmp_path)
        assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                           keychain_reader=lambda: KEY) == 0
        receipt = json.loads(capsys.readouterr().out)
        records = backup_evidence.open_records(str(records_dir), policy)
        with backup_evidence.record_lock(records):
            drill = backup._periodic_drill(records, policy, KEY, key_source="keychain")
        assert drill["status"] == "complete"
        slot = Path(policy.scratch_dir) / "periodic-drill"
        assert backup.file_sha256(slot / "held" / "ledger.db") == backup.file_sha256(world[0])
        assert backup.file_sha256(slot / "held" / "attachments" / "1") == hashlib.sha256(
            b"synthetic attachment for recovery").hexdigest()
        assert (slot / "downloaded.mcsb").read_bytes() == Path(receipt["bundle"]).read_bytes()
        assert notify_spool.restore_awaiting_consent(str(slot / "held"))
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_round_trip_drill_preserves_db_and_holds_delivery(world):
    snapshot, source, attachment, policy = world
    source_hash = backup.file_sha256(source)
    receipt = _create(world)
    target = Path(policy.scratch_dir) / "drill"

    report = backup.verify(receipt["bundle"], receipt["sha256"], policy,
                           lambda: KEY, drill_destination=str(target))

    assert backup.file_sha256(source) == source_hash
    assert backup.file_sha256(target / "ledger.db") == backup.file_sha256(snapshot)
    assert backup.file_sha256(target / "attachments" / "1") == hashlib.sha256(
        b"synthetic attachment for recovery").hexdigest()
    assert report["inventory"]["counts"] == {
        "patients": 1, "messages": 2, "attachments": 1, "fetch_jobs": 0,
        "notify_outbox": 0, "requests": 1, "command_receipts": 1}
    assert report["inventory"]["metrics"]["incomplete_reply_roots"] == 0
    assert report["inventory"]["last_successful_run"] == NOW
    assert report["attachment_payloads_included"]
    assert notify_spool.restore_awaiting_consent(str(target))
    with closing(sqlite3.connect(
            (target / "ledger.db").as_uri() + "?mode=ro&immutable=1",
            uri=True)) as db:
        db.row_factory = sqlite3.Row
        assert db.execute(
            "SELECT parent_id FROM messages WHERE message_id=2").fetchone()[0] == 1
        assert db.execute(
            "SELECT sha256 FROM attachments").fetchone()[0] == attachment["files"][0]["sha256"]
        denied = notify_transport.apply_transport_begin(
            db, {"command_id": "synthetic-begin"}, {})
        assert denied["granted"] is False
        assert denied["error"] == "denied_restore_pending"
        assert db.execute("SELECT COUNT(*) FROM notification_delivery_attempts").fetchone()[0] == 0
    reader = ledger.LedgerReader(str(target / "ledger.db"))
    try:
        assert {row["message_id"] for row in reader.search("recovery")} == {1, 2}
    finally:
        reader.close()
    snapshot_path = ledger.publish_snapshot(str(target / "ledger.db"),
                                            str(target / "snapshots"))
    view = mcs_view.View(snapshot_path)
    try:
        assert view.read("thread", project=1, message_id=1)["items"][0]["message_id"] == 2
    finally:
        view.close()
    assert {p.name for p in Path(policy.scratch_dir).iterdir()} == {"drill"}


def test_private_output_and_no_plaintext_or_credentials(world):
    snapshot, _, _, policy = world
    (snapshot.parent / "config.json").write_text("SYNTHETIC_CREDENTIAL_SENTINEL")
    receipt = _create(world)
    report = backup.verify(receipt["bundle"], receipt["sha256"], policy, lambda: KEY)
    bundle = Path(receipt["bundle"])

    assert bundle.stat().st_mode & 0o777 == 0o600
    assert bundle.parent.stat().st_mode & 0o777 == 0o700
    assert b"SQLite format 3" not in bundle.read_bytes()
    assert b"SYNTHETIC_CREDENTIAL_SENTINEL" not in bundle.read_bytes()
    assert "synthetic patient" not in json.dumps(report)
    assert "recovery root" not in json.dumps(report)
    assert list(Path(policy.scratch_dir).iterdir()) == []
    assert list(Path(policy.destination).iterdir()) == [bundle]


@pytest.mark.parametrize("change", [
    "magic", "length", "manifest", "salt", "ciphertext", "tag",
    "truncate", "append", "enc_hash", "policy", "kdf",
])
def test_tampering_is_rejected_before_decryption(world, monkeypatch, change):
    receipt = _create(world)
    path = Path(receipt["bundle"])
    data = bytearray(path.read_bytes())
    size = int.from_bytes(data[8:12], "big")
    if change in ("enc_hash", "policy", "kdf"):
        manifest = json.loads(data[12:12 + size])
        field = {"enc_hash": "enc_sha256", "policy": "policy_id", "kdf": "suite"}[change]
        manifest[field] = "tampered"
        raw = backup._canonical(manifest)
        data = bytearray(data[:8] + len(raw).to_bytes(4, "big") + raw + data[12 + size:])
    elif change == "truncate":
        del data[-45:]
    elif change == "append":
        data.extend(b"unexpected")
    else:
        index = {"magic": 0, "length": 8, "manifest": 20,
                 "salt": 12 + size + 8, "ciphertext": 12 + size + 40,
                 "tag": len(data) - 1}[change]
        data[index] ^= 1
    path.write_bytes(data)

    def forbidden_decrypt(*args, **kwargs):
        pytest.fail("unauthenticated ciphertext reached OpenSSL")

    monkeypatch.setattr(backup, "_openssl", forbidden_decrypt)
    # Even with an attacker-replaced checksum, actual HMAC must reject.
    with pytest.raises(backup_evidence.BackupError):
        backup.verify(str(path), backup.file_sha256(path), world[3], lambda: KEY)
    assert list(Path(world[3].scratch_dir).iterdir()) == []


def test_wrong_key_fails_real_authentication_before_decryption(world, monkeypatch):
    receipt = _create(world)

    def forbidden_decrypt(*args, **kwargs):
        pytest.fail("wrong key reached decryption")

    monkeypatch.setattr(backup, "_openssl", forbidden_decrypt)
    with pytest.raises(backup_evidence.BackupError, match="authentication"):
        backup.verify(receipt["bundle"], receipt["sha256"], world[3],
                      lambda: b"x" * 32)


def test_old_valid_bundle_cannot_replace_pinned_generation(world):
    old, new = _create(world), _create(world)
    with pytest.raises(backup_evidence.BackupError, match="receipt_mismatch"):
        backup.verify(old["bundle"], new["sha256"], world[3], lambda: KEY)


@pytest.mark.parametrize("value", ["", "not-a-digest"])
def test_missing_trusted_receipt_fails_closed(world, value):
    with pytest.raises(backup_evidence.BackupError, match="trusted_receipt"):
        backup.verify("never-opened", value, world[3], lambda: KEY)


@pytest.mark.parametrize("changes", [
    {"key_custody_confirmed": False}, {"allow_os_openssl": False},
    {"max_snapshots": 0}, {"max_rpo_seconds": 0}, {"max_snapshot_bytes": 0},
    {"policy_id": ""}, {"deletion": "automatic"},
    {"destination_inode": 0},
])
def test_absent_owner_decisions_or_replaced_mount_fail_closed(world, changes):
    snapshot, _, _, policy = world
    with pytest.raises(backup_evidence.BackupError):
        backup.offsite(str(snapshot), replace(policy, **changes), lambda: KEY)
    assert list(Path(policy.destination).iterdir()) == []


@pytest.mark.parametrize("key", [b"", b"short", b"x" * 33, None])
def test_absent_or_invalid_key_fails_closed(world, key):
    with pytest.raises(backup_evidence.BackupError, match="key_required"):
        backup.offsite(str(world[0]), world[3], lambda: key)


def test_missing_or_public_destination_is_not_created_or_chmodded(world):
    snapshot, _, _, policy = world
    dest = Path(policy.destination)
    dest.chmod(0o755)
    with pytest.raises(backup_evidence.BackupError, match="directory_not_private"):
        backup.offsite(str(snapshot), policy, lambda: KEY)
    assert dest.stat().st_mode & 0o777 == 0o755
    dest.rmdir()
    with pytest.raises(FileNotFoundError):
        backup.offsite(str(snapshot), policy, lambda: KEY)
    assert not dest.exists()


def test_retention_capacity_never_deletes_existing_generation(world):
    snapshot, _, _, policy = world
    receipt = _create(world)
    with pytest.raises(backup_evidence.BackupError, match="retention_capacity"):
        backup.offsite(str(snapshot), replace(policy, max_snapshots=1), lambda: KEY)
    assert backup.file_sha256(receipt["bundle"]) == receipt["sha256"]


@pytest.mark.parametrize("failure", ["interrupt", "readback", "post_replace"])
def test_failed_atomic_publication_preserves_previous_generation(world, monkeypatch, failure):
    receipt = _create(world)
    publish = backup.publish_tmp

    def fail(tmp, dest, mode=None):
        assert Path(tmp).stat().st_mode & 0o777 == 0o600
        assert b"SQLite format 3" not in Path(tmp).read_bytes()
        assert not Path(dest).exists()
        if failure == "interrupt":
            raise OSError("synthetic interrupted transfer")
        if failure == "post_replace":
            publish(tmp, dest, mode)
            raise OSError("synthetic directory fsync failure")
        with open(tmp, "r+b") as handle:
            handle.write(b"corrupt")
        publish(tmp, dest, mode)

    monkeypatch.setattr(backup, "publish_tmp", fail)
    with pytest.raises((OSError, backup_evidence.BackupError)):
        _create(world)
    assert [p.name for p in Path(world[3].destination).iterdir()] == [
        Path(receipt["bundle"]).name]
    assert backup.file_sha256(receipt["bundle"]) == receipt["sha256"]
    assert list(Path(world[3].scratch_dir).iterdir()) == []


def test_openssl_unavailable_leaves_no_artifact(world, monkeypatch):
    monkeypatch.setattr(backup, "OPENSSL", "/nonexistent/synthetic-openssl")
    with pytest.raises(backup_evidence.BackupError, match="cipher_unavailable"):
        _create(world)
    assert list(Path(world[3].destination).iterdir()) == []
    assert list(Path(world[3].scratch_dir).iterdir()) == []


def test_subprocess_never_gets_key_in_arguments_or_environment(world, monkeypatch):
    run = backup.subprocess.run
    seen = []

    def inspect(args, **kwargs):
        assert KEY.hex() not in repr(args)
        assert KEY.hex() not in repr(kwargs.get("env"))
        assert kwargs["env"] == {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
        if "-pass" in args:
            assert args[args.index("-pass") + 1] == "stdin"
            assert kwargs["input"] == KEY.hex().encode() + b"\n"
            seen.append(args)
        return run(args, **kwargs)

    monkeypatch.setattr(backup.subprocess, "run", inspect)
    receipt = _create(world)
    backup.verify(receipt["bundle"], receipt["sha256"], world[3], lambda: KEY)
    assert len(seen) == 3
    assert sum("-d" in args for args in seen) == 2


def test_drill_never_overwrites_existing_directory(world):
    receipt = _create(world)
    target = Path(world[3].scratch_dir) / "existing"
    target.mkdir()
    (target / "ledger.db").write_bytes(b"synthetic original")
    with pytest.raises(backup_evidence.BackupError, match="new_local_directory"):
        backup.verify(receipt["bundle"], receipt["sha256"], world[3], lambda: KEY,
                      drill_destination=str(target))
    assert (target / "ledger.db").read_bytes() == b"synthetic original"


def test_drill_cannot_publish_plaintext_to_backup_medium(world):
    receipt = _create(world)
    with pytest.raises(backup_evidence.BackupError, match="new_local_directory"):
        backup.verify(receipt["bundle"], receipt["sha256"], world[3], lambda: KEY,
                      drill_destination=str(Path(world[3].destination) / "drill"))


def test_drill_failure_leaves_no_partial_destination(world, monkeypatch):
    receipt = _create(world)
    target = Path(world[3].scratch_dir) / "drill"

    def fail(*args, **kwargs):
        assert notify_spool.restore_pending(str(target))
        raise OSError("synthetic publication failure")

    monkeypatch.setattr(backup.os, "link", fail)
    with pytest.raises(OSError):
        backup.verify(receipt["bundle"], receipt["sha256"], world[3], lambda: KEY,
                      drill_destination=str(target))
    assert not target.exists()


def _fixture_payload_path(world) -> Path:
    with closing(sqlite3.connect(world[1])) as db:
        return Path(db.execute(
            "SELECT local_path FROM attachments WHERE attachment_id=1").fetchone()[0])


def test_attachment_payload_limit_fails_closed(world):
    payload = _fixture_payload_path(world)
    max_bytes = world[0].stat().st_size + payload.stat().st_size - 1
    policy = replace(world[3], max_snapshot_bytes=max_bytes)

    with pytest.raises(backup_evidence.BackupError, match="attachment_payload_invalid"):
        backup.offsite(str(world[0]), policy, lambda: KEY)
    assert list(Path(policy.destination).iterdir()) == []


def test_missing_attachment_payload_fails_closed(world):
    _fixture_payload_path(world).unlink()

    with pytest.raises(backup_evidence.BackupError, match="attachment_payload_missing"):
        backup.offsite(str(world[0]), world[3], lambda: KEY)
    assert list(Path(world[3].destination).iterdir()) == []


def test_tampered_attachment_payload_hash_fails_closed(world):
    payload = _fixture_payload_path(world)
    payload.write_bytes(b"x" * payload.stat().st_size)

    with pytest.raises(backup_evidence.BackupError, match="attachment_payload_invalid"):
        backup.offsite(str(world[0]), world[3], lambda: KEY)
    assert list(Path(world[3].destination).iterdir()) == []


def test_attachment_v3_manifest_scope_and_member_receipt(world):
    receipt = _create(world)

    assert receipt["format_version"] == 3
    assert receipt["member_sha256"]["attachment:1"] == hashlib.sha256(
        b"synthetic attachment for recovery").hexdigest()
    report = backup.verify(receipt["bundle"], receipt["sha256"], world[3], lambda: KEY)
    assert report["backup_format"] == 3
    assert report["attachment_payloads_included"] is True
    assert report["group"]["attachment_payload_scope"] == "downloaded_current_payloads"
    assert report["group"]["homecare_files_included"] is False
    assert report["group"]["homecare_files_status"] == "unsupported_format_absent"


def test_v3_outer_header_hides_member_metadata_and_scales_to_1000_attachments(world, tmp_path):
    snapshot, source, _attachment, policy = world
    with sqlite3.connect(snapshot) as db:
        first_path = Path(db.execute(
            "SELECT local_path FROM attachments WHERE attachment_id=1").fetchone()[0])
        payload_dir = first_path.parent
        one_sha = hashlib.sha256(b"x").hexdigest()
        for attachment_id in range(2, 1001):
            payload = payload_dir / str(attachment_id)
            payload.write_bytes(b"x")
            payload.chmod(0o600)
            db.execute(
                "INSERT INTO attachments(message_id,file_id,name,url,local_path,"
                "bytes,sha256,state,downloaded_at,created_at) "
                "VALUES(1,?,?,?,?,1,?,'downloaded',0,0)",
                (f"file-{attachment_id}", f"a{attachment_id}",
                 "https://invalid.test/file", str(payload), one_sha))
        db.commit()

    receipt = _create(world)

    records_root = tmp_path / "records-1000"
    records_root.mkdir(mode=0o700)
    records = backup_evidence.open_records(str(records_root), policy)
    with backup_evidence.record_lock(records):
        updated = backup_evidence.record_success(
            records, backup_evidence.read_state(records, policy), "offsite", receipt)
    assert "member_sha256" not in updated["receipt"]
    assert (records_root / "backup_state.json").stat().st_size < backup_evidence.MAX_RECORD_BYTES
    proofs = backup_evidence.read_generation_proofs(records, updated)
    assert proofs[Path(receipt["bundle"]).name]["sha256"] == receipt["sha256"]
    with pytest.raises(backup_evidence.BackupError, match="backup_record_invalid"):
        records.write("oversized.json", {"v": 1, "padding": "x" * backup_evidence.MAX_RECORD_BYTES})
    assert not (records_root / "oversized.json").exists()

    raw = Path(receipt["bundle"]).read_bytes()
    assert raw.startswith(backup.MAGIC)
    header_size = int.from_bytes(raw[len(backup.MAGIC):len(backup.MAGIC) + 4], "big")
    header = raw[len(backup.MAGIC) + 4:len(backup.MAGIC) + 4 + header_size]
    outer = json.loads(header)
    assert set(outer) == {"v", "suite", "mac_salt", "created_at", "policy_id",
                          "enc_sha256", "enc_size"}
    assert header_size < backup.MAX_HEADER
    for forbidden in ("group", "members", "payload_sha256", "payload_size",
                      "inventory", "patients", "messages", "attachment_id",
                      "local_path", "content_size"):
        assert forbidden not in outer
        assert forbidden.encode() not in header

    report = backup.verify(receipt["bundle"], receipt["sha256"], policy, lambda: KEY)
    assert sum(member["role"] == "attachment" for member in report["members"]) == 1000
    drill = Path(policy.scratch_dir) / "drill-1000"
    drill_report = backup.verify(receipt["bundle"], receipt["sha256"], policy,
                                 lambda: KEY, drill_destination=str(drill))
    assert sum(member["role"] == "attachment" for member in drill_report["members"]) == 1000
    assert len(list((drill / "attachments").iterdir())) == 1000

    adopt_parent = tmp_path / "adopt-1000"
    adopt_parent.mkdir(mode=0o700)
    adopt = adopt_parent / "data"
    backup.restore(receipt["bundle"], receipt["sha256"], policy,
                   lambda: KEY, destination=str(adopt))
    assert len(list((adopt / "attachments").iterdir())) == 1000
    plan = mcs_restore.plan(str(adopt), source_sha256=receipt["sha256"])
    approval = mcs_restore.approve(
        str(adopt), source_sha256=receipt["sha256"], plan_sha256=plan["plan_sha256"],
        confirm_human=True, actor="synthetic-owner", reason="synthetic recovery reviewed",
        custody_ref="synthetic-custody", delivery_policy="hold_all")
    resumed = mcs_restore.resume(
        str(adopt), receipt_sha256=approval["receipt_sha256"], confirm_human=True,
        actor="synthetic-owner", reason="synthetic recovery reviewed")
    assert resumed["writers_resumed"] is True
    assert mcs_restore.writers_resumed(str(adopt)) is True


def test_generation_proof_shards_over_previous_cap_remain_readable(world, tmp_path):
    records_root = tmp_path / "records-many-proofs"
    records_root.mkdir(mode=0o700)
    records = backup_evidence.open_records(str(records_root), world[3])
    directory = records_root / "generation_receipts"
    directory.mkdir(mode=0o700)
    proof = {"sha256": "a" * 64, "created_at": 90, "verified_at": 95,
             "format_version": 3}
    source = directory / "source.tmp"
    source.write_text(json.dumps({"v": 1, "proof": proof}, separators=(",", ":")))
    source.chmod(0o600)
    for index in range(10001):
        name = "snapshot-" + f"{index:032x}" + ".mcsb.json"
        os.link(source, directory / name)
    source.unlink()

    proofs = backup_evidence.read_generation_proofs(records, {})

    assert len(proofs) == 10001
    assert proofs["snapshot-" + f"{10000:032x}" + ".mcsb"] == proof


def test_corrupt_historical_proof_shards_do_not_block_recording_new_successes(
        world, tmp_path):
    receipt = _create(world)
    records_root = tmp_path / "records-corrupt-proof"
    records_root.mkdir(mode=0o700)
    policy = world[3]
    records = backup_evidence.open_records(str(records_root), policy)
    corrupt_name = "snapshot-" + "b" * 32 + ".mcsb"
    for dirname in ("generation_receipts", "cloud_objects"):
        directory = records_root / dirname
        directory.mkdir(mode=0o700)
        corrupt = directory / (corrupt_name + ".json")
        corrupt.write_text("not-json")
        corrupt.chmod(0o600)

    state = backup_evidence.read_state(records, policy)
    updated = backup_evidence.record_success(records, state, "offsite", receipt)

    assert updated["last_offsite_status"] == "ok"
    assert updated["receipt"]["sha256"] == receipt["sha256"]
    cloud_result = {
        "object": "snapshot-" + "c" * 32 + ".mcsb",
        "sha256": "c" * 64, "size": 10, "uploaded_at": NOW,
        "object_lock_retain_until": NOW + 100,
        "object_lock_mode": "COMPLIANCE"}
    updated = backup_evidence.record_cloud_success(records, updated, cloud_result)
    assert updated["last_cloud_upload_status"] == "ok"
    assert updated["last_cloud_object"] == cloud_result["object"]

    # The corruption is not hidden: evidence consumers still fail closed.
    with pytest.raises(backup_evidence.BackupError, match="backup_record_invalid"):
        backup_evidence.read_generation_proofs(records, updated)
    with pytest.raises(backup_evidence.BackupError, match="backup_record_invalid"):
        backup_evidence.read_cloud_object_proofs(records, updated)


def test_noncanonical_member_evidence_fails_closed(world, tmp_path):
    receipt = _create(world)
    parent = tmp_path / "evidence-canonical"
    parent.mkdir(mode=0o700)
    target = parent / "data"
    backup.restore(receipt["bundle"], receipt["sha256"], world[3],
                   lambda: KEY, destination=str(target))
    evidence_path = target / "bundle_members.json"
    evidence = json.loads(evidence_path.read_text())
    evidence_path.write_text(json.dumps(evidence, sort_keys=True))
    evidence_path.chmod(0o600)

    with pytest.raises(mcs_restore.RestoreConsentError, match="restore_metadata_mismatch"):
        mcs_restore.plan(str(target), source_sha256=receipt["sha256"])


def test_member_evidence_size_cap_fails_closed(world, tmp_path, monkeypatch):
    receipt = _create(world)
    parent = tmp_path / "evidence-cap"
    parent.mkdir(mode=0o700)
    target = parent / "data"
    backup.restore(receipt["bundle"], receipt["sha256"], world[3],
                   lambda: KEY, destination=str(target))
    monkeypatch.setattr(mcs_restore, "MAX_MEMBER_EVIDENCE_BYTES", 100)

    with pytest.raises(mcs_restore.RestoreConsentError, match="restore_record_too_large"):
        mcs_restore.plan(str(target), source_sha256=receipt["sha256"])


def test_tampered_attachment_after_restore_blocks_adoption(world, tmp_path):
    receipt = _create(world)
    target = tmp_path / "new-terminal" / "data"
    target.parent.mkdir(mode=0o700)
    report = backup.restore(receipt["bundle"], receipt["sha256"], world[3],
                            lambda: KEY, destination=str(target))
    assert report["backup_format"] == 3
    attachment = target / "attachments" / "1"
    attachment.write_bytes(b"tampered synthetic attachment")

    with pytest.raises(mcs_restore.RestoreConsentError, match="restore_database_hash_mismatch"):
        mcs_restore.plan(str(target), source_sha256=receipt["sha256"])


def test_missing_attachment_after_restore_blocks_adoption(world, tmp_path):
    receipt = _create(world)
    target = tmp_path / "new-terminal" / "data"
    target.parent.mkdir(mode=0o700)
    backup.restore(receipt["bundle"], receipt["sha256"], world[3],
                   lambda: KEY, destination=str(target))
    (target / "attachments" / "1").unlink()

    with pytest.raises(mcs_restore.RestoreConsentError, match="restore_database_hash_mismatch"):
        mcs_restore.plan(str(target), source_sha256=receipt["sha256"])


def test_stale_snapshot_and_stale_receipt_fail_rpo(world, monkeypatch):
    receipt = _create(world)
    monkeypatch.setattr(backup.time, "time", lambda: NOW + 86401)
    with pytest.raises(backup_evidence.BackupError, match="rpo"):
        _create(world)
    with pytest.raises(backup_evidence.BackupError, match="rpo"):
        backup.verify(receipt["bundle"], receipt["sha256"], world[3], lambda: KEY)


def test_ssd_prune_opt_in_deletes_only_unretained_verified_generations(world, monkeypatch):
    records_dir = Path(world[3].scratch_dir) / "records"
    records_dir.mkdir(mode=0o700)
    prune = backup_evidence.SsdPrunePolicy(enabled=True, daily=1, weekly=1, monthly=1)
    policy = replace(world[3], ssd_prune=prune, max_rpo_seconds=200000)
    records = backup_evidence.open_records(str(records_dir), policy)
    with backup_evidence.record_lock(records):
        state = backup_evidence.read_state(records, policy)
        first = backup.offsite(str(world[0]), policy, lambda: KEY)
        state = backup_evidence.record_success(records, state, "offsite", first)
        monkeypatch.setattr(backup.time, "time", lambda: NOW + 3600)
        second = backup.offsite(str(world[0]), policy, lambda: KEY)
        state = backup_evidence.record_success(records, state, "offsite", second)
        result = retention_prune.prune_ssd_generations(records, policy, state)

    assert result == {"status": "ok", "deleted": 1}
    assert not Path(first["bundle"]).exists()
    assert Path(second["bundle"]).exists()


def test_ssd_prune_ignores_future_media_mtime_and_uses_receipt_created_at(world, monkeypatch):
    records_dir = Path(world[3].scratch_dir) / "records"
    records_dir.mkdir(mode=0o700)
    prune = backup_evidence.SsdPrunePolicy(enabled=True, daily=2, weekly=1, monthly=1)
    policy = replace(world[3], ssd_prune=prune, max_rpo_seconds=200000)
    records = backup_evidence.open_records(str(records_dir), policy)
    with backup_evidence.record_lock(records):
        state = backup_evidence.read_state(records, policy)
        first = backup.offsite(str(world[0]), policy, lambda: KEY)
        state = backup_evidence.record_success(records, state, "offsite", first)
        monkeypatch.setattr(backup.time, "time", lambda: NOW + 86400)
        second = backup.offsite(str(world[0]), policy, lambda: KEY)
        state = backup_evidence.record_success(records, state, "offsite", second)
        monkeypatch.setattr(backup.time, "time", lambda: NOW + 172800)
        third = backup.offsite(str(world[0]), policy, lambda: KEY)
        state = backup_evidence.record_success(records, state, "offsite", third)
        future = NOW + 10 * 86400
        os.utime(first["bundle"], (future, future))
        result = retention_prune.prune_ssd_generations(records, policy, state)

    assert result == {"status": "ok", "deleted": 1}
    assert not Path(first["bundle"]).exists()
    assert Path(second["bundle"]).exists()
    assert Path(third["bundle"]).exists()


def test_ssd_prune_without_complete_verification_deletes_nothing(world, monkeypatch):
    records_dir = Path(world[3].scratch_dir) / "records"
    records_dir.mkdir(mode=0o700)
    prune = backup_evidence.SsdPrunePolicy(enabled=True, daily=1, weekly=1, monthly=1)
    policy = replace(world[3], ssd_prune=prune)
    records = backup_evidence.open_records(str(records_dir), policy)
    with backup_evidence.record_lock(records):
        state = backup_evidence.read_state(records, policy)
        first = backup.offsite(str(world[0]), policy, lambda: KEY)
        state = backup_evidence.record_success(records, state, "offsite", first)
        monkeypatch.setattr(backup.time, "time", lambda: NOW + 3600)
        second = backup.offsite(str(world[0]), policy, lambda: KEY)
        state = backup_evidence.record_success(records, state, "offsite", second)
        backup_evidence.delete_generation_proof(records, Path(second["bundle"]).name)
        result = retention_prune.prune_ssd_generations(records, policy, state)

    assert result["status"] == "unverified"
    assert result["deleted"] == 0
    assert Path(first["bundle"]).exists()
    assert Path(second["bundle"]).exists()


def test_expired_generation_requires_explicit_human_receipt_path(world, tmp_path, capsys, monkeypatch):
    receipt = _create(world)
    monkeypatch.setattr(backup.time, "time", lambda: NOW + 86401)
    with pytest.raises(backup_evidence.BackupError, match="rpo"):
        backup.verify(receipt["bundle"], receipt["sha256"], world[3], lambda: KEY)

    args = _cli_args(world, tmp_path)
    target = str(Path(world[3].scratch_dir) / "expired-drill")
    assert backup.main([
        "drill", *args, "--keychain", "--bundle", receipt["bundle"],
        "--sha256", receipt["sha256"], "--destination", target,
        "--allow-expired-generation"], keychain_reader=lambda: KEY) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["status"] == "rejected"
    assert refused["error"] == "backup_expired_generation_requires_human_approval"
    preview = refused["expired_generation_preview"]
    assert preview["created_at"] == receipt["created_at"]
    assert preview["last_successful_run"] == receipt["last_successful_run"]
    assert preview["source_age_seconds"] >= world[3].max_rpo_seconds
    assert preview["max_rpo_seconds"] == world[3].max_rpo_seconds
    assert preview["data_after_last_successful_run_not_in_bundle"] is True
    assert preview["possible_missing_range"] == {
        "after_last_successful_run": True, "through_preview_at": preview["preview_at"]}
    assert not Path(target).exists()
    target = str(Path(world[3].scratch_dir) / "expired-drill-approved")
    assert backup.main([
        "drill", *args, "--keychain", "--bundle", receipt["bundle"],
        "--sha256", receipt["sha256"], "--destination", target,
        "--allow-expired-generation", "--confirm-human", "--reason",
        "synthetic disaster recovery of a named old generation"],
        keychain_reader=lambda: KEY) == 0
    report = json.loads(capsys.readouterr().out)
    evidence = report["expired_generation_override"]
    assert evidence["data_after_last_successful_run_not_in_bundle"] is True
    assert evidence["max_rpo_seconds"] == world[3].max_rpo_seconds
    state = json.loads((tmp_path / "records" / "backup_state.json").read_text())
    approval = state["last_expired_generation_approval"]
    assert approval["receipt_sha256"] == receipt["sha256"]
    assert "synthetic disaster recovery" not in json.dumps(state)


def test_expired_generation_restore_can_complete_adoption(world, tmp_path, monkeypatch):
    receipt = _create(world)
    monkeypatch.setattr(backup.time, "time", lambda: NOW + 86401)
    parent = tmp_path / "expired-adoption"
    parent.mkdir(mode=0o700)
    target = parent / "data"

    report = backup.restore(receipt["bundle"], receipt["sha256"], world[3],
                            lambda: KEY, destination=str(target), allow_expired=True)

    assert report["expired_generation_override"]["data_after_last_successful_run_not_in_bundle"] is True
    plan = mcs_restore.plan(str(target), source_sha256=receipt["sha256"])
    approval = mcs_restore.approve(
        str(target), source_sha256=receipt["sha256"], plan_sha256=plan["plan_sha256"],
        confirm_human=True, actor="synthetic-owner", reason="synthetic expired recovery reviewed",
        custody_ref="synthetic-custody", delivery_policy="hold_all")
    resumed = mcs_restore.resume(
        str(target), receipt_sha256=approval["receipt_sha256"], confirm_human=True,
        actor="synthetic-owner", reason="synthetic expired recovery reviewed")
    assert resumed["writers_resumed"] is True
    assert mcs_restore.writers_resumed(str(target)) is True


def test_missing_successful_run_cannot_claim_rpo(world):
    with closing(sqlite3.connect(world[0])) as db:
        db.execute("DELETE FROM runs")
        db.commit()
    with pytest.raises(backup_evidence.BackupError, match="rpo"):
        _create(world)


def test_nonfunctional_cipher_is_not_published(world, monkeypatch):
    monkeypatch.setattr(backup, "OPENSSL", "/usr/bin/true")
    with pytest.raises(backup_evidence.BackupError, match="format_invalid"):
        _create(world)
    assert list(Path(world[3].destination).iterdir()) == []


def test_inner_manifest_capacity_fails_before_bundle_creation(world, monkeypatch):
    policy = world[3]
    monkeypatch.setattr(backup, "MAX_INNER_HEADER", 100)
    before = set(Path(policy.destination).iterdir())

    with pytest.raises(backup_evidence.BackupError, match="backup_inner_manifest_too_large"):
        backup.offsite(str(world[0]), policy, lambda: KEY)

    assert set(Path(policy.destination).iterdir()) == before


def _legacy_v1_bundle(world, tmp_path: Path) -> Path:
    compressed = gzip.compress(world[0].read_bytes(), mtime=0)
    encrypted = _crypt_bytes(compressed, tmp_path, decrypt=False)
    inventory = backup_evidence.inventory_snapshot(world[0])
    manifest = {
        "v": 1, "suite": backup.SUITE, "mac_salt": os.urandom(32).hex(),
        "created_at": NOW, "policy_id": world[3].policy_id,
        "plain_sha256": backup.file_sha256(world[0]),
        "plain_size": world[0].stat().st_size,
        "enc_sha256": hashlib.sha256(encrypted).hexdigest(),
        "enc_size": len(encrypted), "inventory": inventory}
    header = backup._canonical(manifest)
    bundle = tmp_path / ("snapshot-" + "d" * 32 + ".mcsb")
    payload = backup.MAGIC + len(header).to_bytes(4, "big") + header + encrypted
    mac_key = backup._mac_key(KEY, bytes.fromhex(manifest["mac_salt"]))
    bundle.write_bytes(payload + hmac.digest(mac_key, payload, "sha256"))
    return bundle


def test_legacy_v1_bundle_still_verifies(world, tmp_path):
    bundle = _legacy_v1_bundle(world, tmp_path)

    report = backup.verify(str(bundle), backup.file_sha256(bundle), world[3], lambda: KEY)

    assert report["backup_format"] == 1
    assert report["plain_sha256"] == backup.file_sha256(world[0])
    assert report["attachment_payloads_included"] is False


def test_pre_member_evidence_binding_remains_resumed_after_update(world, tmp_path):
    bundle = _legacy_v1_bundle(world, tmp_path)
    sha256 = backup.file_sha256(bundle)
    parent = tmp_path / "legacy-adoption"
    parent.mkdir(mode=0o700)
    target = parent / "data"
    backup.restore(str(bundle), sha256, world[3], lambda: KEY, destination=str(target))
    plan = mcs_restore.plan(str(target), source_sha256=sha256)
    mcs_restore.approve(
        str(target), source_sha256=sha256, plan_sha256=plan["plan_sha256"],
        confirm_human=True, actor="synthetic-owner", reason="synthetic recovery reviewed",
        custody_ref="synthetic-custody", delivery_policy="hold_all")

    approval_path = target / mcs_restore.APPROVAL
    receipt = json.loads(approval_path.read_text())
    legacy_binding = dict(receipt["binding"])
    legacy_binding.pop("members_sha256")
    receipt["binding"] = legacy_binding
    receipt["plan_sha256"] = mcs_util.payload_hash(legacy_binding)
    approval_path.write_text(json.dumps(receipt, sort_keys=True))
    approval_path.chmod(0o600)
    legacy_sha256 = hashlib.sha256(approval_path.read_bytes()).hexdigest()

    resumed = mcs_restore.resume(
        str(target), receipt_sha256=legacy_sha256, confirm_human=True,
        actor="synthetic-owner", reason="synthetic recovery reviewed")

    assert resumed["writers_resumed"] is True
    assert mcs_restore.writers_resumed(str(target)) is True


def test_authenticated_wrong_plain_checksum_still_fails_closed(world, tmp_path):
    receipt = _create(world)
    path = Path(receipt["bundle"])
    _rewrite_v3_inner(path, tmp_path,
                      lambda inner: inner["members"][0].update(sha256="0" * 64))
    target = Path(world[3].scratch_dir) / "drill"
    with pytest.raises(backup_evidence.BackupError, match="plain_checksum"):
        backup.verify(str(path), backup.file_sha256(path), world[3], lambda: KEY,
                      drill_destination=str(target))
    assert not target.exists()


def test_untrusted_enum_text_is_not_exposed_by_inventory(world):
    with closing(sqlite3.connect(world[0])) as db:
        db.execute("UPDATE patients SET fetch_state='SYNTHETIC_PRIVATE_TEXT'")
        db.commit()
    receipt = _create(world)
    report = backup.verify(receipt["bundle"], receipt["sha256"], world[3], lambda: KEY)
    assert "SYNTHETIC_PRIVATE_TEXT" not in json.dumps(report)
    assert report["inventory"]["states"]["patients"]["other"] == 1


_FETCH_JOB_KINDS_AND_STATES = (
    ("reply", "pending"), ("thread", "pending"), ("history", "pending"),
    ("history_head", "pending"), ("reconcile", "pending"),
    ("discovery", "pending"), ("semantic", "pending"),
    ("extract_claim", "pending"), ("extract_qc", "pending"),
    ("semantic_sched", "done"), ("extract_stale_gc", "done"),
    ("intervention_source_reconcile", "done"),
    ("semantic_intake_unstored_epoch_v1", "done"),
    ("semantic_intake_unstored_v1", "pending"),
    ("semantic_intake_unstored_root_v1", "pending"),
    ("semantic_intake_archive_v1", "done"),
    ("patient_context_summary_quality_claim", "pending"),
)


def test_inventory_counts_real_patient_notify_and_job_states(world):
    with closing(sqlite3.connect(world[0])) as db:
        db.execute("DELETE FROM patients")
        db.execute("DELETE FROM notify_outbox")
        db.execute("DELETE FROM fetch_jobs")
        for i, state in enumerate(
                ("pending", "complete", "incomplete", "forbidden",
                 "SYNTHETIC_UNKNOWN_STATE")):
            db.execute(
                "INSERT INTO patients(project_id,fetch_state,last_seen,"
                "created_at) VALUES(?,?,0,0)", (100 + i, state))
        for i, state in enumerate(("pending", "accepted", "failed", "suppressed")):
            db.execute(
                "INSERT INTO notify_outbox(kind,project_id,payload,state,"
                "created_at,updated_at) VALUES('synthetic',?,'{}',?,0,0)",
                (200 + i, state))
        for kind, state in _FETCH_JOB_KINDS_AND_STATES:
            db.execute(
                "INSERT INTO fetch_jobs(kind,project_id,message_id,payload,"
                "state,created_at,updated_at) VALUES(?,?,0,'{}',?,0,0)",
                (kind, 300 + len(kind), state))
        db.execute(
            "INSERT INTO fetch_jobs(kind,project_id,message_id,payload,"
            "state,created_at,updated_at) "
            "VALUES('SYNTHETIC_UNKNOWN_KIND',400,0,'{}','pending',0,0)")
        db.commit()
    receipt = _create(world)
    report = backup.verify(receipt["bundle"], receipt["sha256"], world[3], lambda: KEY)
    inventory = report["inventory"]
    # v2 の正常状態集合には "failed" は無く、残存する旧値は other に数える
    assert inventory["states"]["patients"] == {
        "pending": 1, "complete": 1, "incomplete": 1,
        "forbidden": 1, "other": 1}
    assert inventory["states"]["notify_outbox"] == {
        "pending": 1, "accepted": 1, "failed": 1, "suppressed": 1, "other": 0}
    assert "SYNTHETIC_UNKNOWN_STATE" not in json.dumps(report)
    jobs = inventory["jobs"]
    for kind, state in _FETCH_JOB_KINDS_AND_STATES:
        assert jobs[kind][state] == 1
        assert set(jobs[kind]) == {"pending", "done", "failed", "other"}
    assert jobs["other"]["pending"] == 1  # SYNTHETIC_UNKNOWN_KIND only
    assert all(jobs[kind]["other"] == 0 for kind, _ in _FETCH_JOB_KINDS_AND_STATES)


def _re_mac_bundle(path: Path, manifest: dict, ciphertext: bytes) -> None:
    header = backup._canonical(manifest)
    payload = backup.MAGIC + len(header).to_bytes(4, "big") + header + ciphertext
    mac_key = hashlib.pbkdf2_hmac(
        "sha256", KEY, b"MCS backup MAC v1\0" + bytes.fromhex(manifest["mac_salt"]),
        600000, dklen=32)
    path.write_bytes(payload + hmac.digest(mac_key, payload, "sha256"))


def _crypt_bytes(data: bytes, tmp_path: Path, *, decrypt: bool) -> bytes:
    source = tmp_path / ("crypt-in-" + os.urandom(4).hex())
    target = tmp_path / ("crypt-out-" + os.urandom(4).hex())
    source.write_bytes(data)
    backup._openssl(source, target, KEY, decrypt=decrypt)
    data = target.read_bytes()
    source.unlink()
    target.unlink()
    return data


def _read_v3_inner(path: Path, tmp_path: Path) -> dict:
    _manifest, ciphertext = _parts(path)
    payload = gzip.decompress(_crypt_bytes(ciphertext, tmp_path, decrypt=True))
    magic_len = len(backup.GROUP_PAYLOAD_MAGIC_V3)
    assert payload[:magic_len] == backup.GROUP_PAYLOAD_MAGIC_V3
    inner_size = int.from_bytes(payload[magic_len:magic_len + 4], "big")
    return json.loads(payload[magic_len + 4:magic_len + 4 + inner_size])


def _rewrite_v3_inner(path: Path, tmp_path: Path, mutate) -> dict:
    manifest, ciphertext = _parts(path)
    payload = gzip.decompress(_crypt_bytes(ciphertext, tmp_path, decrypt=True))
    magic_len = len(backup.GROUP_PAYLOAD_MAGIC_V3)
    assert payload[:magic_len] == backup.GROUP_PAYLOAD_MAGIC_V3
    inner_size = int.from_bytes(payload[magic_len:magic_len + 4], "big")
    inner_start = magic_len + 4
    inner_end = inner_start + inner_size
    inner = json.loads(payload[inner_start:inner_end])
    mutate(inner)
    inner_json = backup._canonical(inner)
    rewritten = (payload[:magic_len] + len(inner_json).to_bytes(4, "big")
                 + inner_json + payload[inner_end:])
    encrypted = _crypt_bytes(gzip.compress(rewritten, mtime=0), tmp_path, decrypt=False)
    manifest["enc_sha256"] = hashlib.sha256(encrypted).hexdigest()
    manifest["enc_size"] = len(encrypted)
    _re_mac_bundle(path, manifest, encrypted)
    return inner


def test_legacy_generation_inventory_still_verifies(world, tmp_path):
    receipt = _create(world)
    path = Path(receipt["bundle"])
    mutated = _rewrite_v3_inner(
        path, tmp_path,
        lambda inner: inner["members"][0].update(
            inventory=backup_evidence.inventory_snapshot(Path(world[0]), version=1)))
    report = backup.verify(str(path), backup.file_sha256(path), world[3],
                           lambda: KEY)
    assert report["inventory"]["states"]["patients"] == mutated[
        "members"][0]["inventory"]["states"]["patients"]


def test_tampered_legacy_inventory_is_still_rejected(world, tmp_path):
    receipt = _create(world)
    path = Path(receipt["bundle"])
    def tamper(inner):
        inner["members"][0]["inventory"] = backup_evidence.inventory_snapshot(
            Path(world[0]), version=1)
        inner["members"][0]["inventory"]["states"]["patients"]["other"] += 1

    _rewrite_v3_inner(path, tmp_path, tamper)
    with pytest.raises(backup_evidence.BackupError, match="inventory_mismatch"):
        backup.verify(str(path), backup.file_sha256(path), world[3], lambda: KEY)


def test_snapshot_and_copy_limits_leave_no_published_output(world, tmp_path):
    snapshot, _, _, policy = world
    with pytest.raises(backup_evidence.BackupError):
        backup.offsite(str(snapshot), replace(policy, max_snapshot_bytes=1), lambda: KEY)
    with pytest.raises(backup_evidence.BackupError, match="copy_size"):
        held_restore.copy_private(snapshot, tmp_path / "copy", 1)
    assert list(Path(policy.destination).iterdir()) == []
    assert not (tmp_path / "copy").exists()


def test_symlinked_snapshot_is_rejected(world, tmp_path):
    link = tmp_path / "symlink.db"
    link.symlink_to(world[0])
    with pytest.raises(backup_evidence.BackupError, match="static_snapshot"):
        backup.offsite(str(link), world[3], lambda: KEY)


@pytest.mark.parametrize("invalid", ["foreign_key", "garbage", "sidecar"])
def test_invalid_static_source_fails_before_encryption(world, invalid):
    snapshot = world[0]
    if invalid == "foreign_key":
        with closing(sqlite3.connect(snapshot)) as db:
            db.executescript(
                "CREATE TABLE synthetic_parent(id INTEGER PRIMARY KEY);"
                "CREATE TABLE synthetic_child(id INTEGER REFERENCES synthetic_parent(id));"
                "INSERT INTO synthetic_child VALUES(42);")
    elif invalid == "garbage":
        snapshot.write_bytes(b"not sqlite")
    else:
        Path(str(snapshot) + "-wal").write_bytes(b"synthetic WAL")
    with pytest.raises(backup_evidence.BackupError):
        _create(world)
    assert list(Path(world[3].destination).iterdir()) == []


@pytest.mark.parametrize("executable", [
    path for path in ("/usr/bin/openssl", "/opt/homebrew/bin/openssl")
    if Path(path).exists()
])
def test_standard_openssl_interoperability(world, tmp_path, monkeypatch, executable):
    receipt = _create(world)
    manifest, encrypted = _parts(receipt["bundle"])
    ciphertext = tmp_path / "cipher"
    ciphertext.write_bytes(encrypted)
    # Independently decrypt the standard payload, not the Python decrypt helper.
    help_result = subprocess.run(
        [executable, "enc", "-help"], capture_output=True,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, timeout=10)
    salt_args = (["-saltlen", "8"] if b"-saltlen" in
                 help_result.stdout + help_result.stderr else [])
    result = subprocess.run(
        [executable, "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "600000",
         "-md", "sha256", "-pass", "stdin", "-in", str(ciphertext),
         *salt_args],
        input=KEY.hex().encode() + b"\n", capture_output=True,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, timeout=30)
    assert result.returncode == 0
    payload = gzip.decompress(result.stdout)
    assert payload.startswith(backup.GROUP_PAYLOAD_MAGIC_V3)
    offset = len(backup.GROUP_PAYLOAD_MAGIC_V3)
    inner_size = int.from_bytes(payload[offset:offset + 4], "big")
    assert 0 < inner_size <= backup.MAX_INNER_HEADER
    inner = json.loads(payload[offset + 4:offset + 4 + inner_size])
    assert set(inner) == {"v", "group", "members"}
    offset += 4 + inner_size
    assert payload[offset:offset + world[0].stat().st_size] == world[0].read_bytes()
    # Independently recompute the full-file MAC including the IV's salt.
    data = Path(receipt["bundle"]).read_bytes()
    mac_key = hashlib.pbkdf2_hmac(
        "sha256", KEY, b"MCS backup MAC v1\0" + bytes.fromhex(manifest["mac_salt"]),
        600000, dklen=32)
    assert hmac.digest(mac_key, data[:-32], "sha256") == data[-32:]
    # Reverse interoperability: another installed OpenSSL encrypts, OS decrypts.
    monkeypatch.setattr(backup, "OPENSSL", executable)
    second = _create(world)
    monkeypatch.setattr(backup, "OPENSSL", "/usr/bin/openssl")
    assert backup.verify(second["bundle"], second["sha256"], world[3],
                         lambda: KEY)["plain_sha256"] == backup.file_sha256(world[0])


@pytest.mark.parametrize("independent", [False, True])
def test_cli_explicit_policy_fd_receipt_and_drill(world, tmp_path, independent):
    snapshot, _, _, policy = world
    # Subprocess uses the real clock; make fixture freshness relative to it.
    with closing(sqlite3.connect(snapshot)) as db:
        db.execute("UPDATE runs SET finished_at=1")
        db.commit()
    policy = replace(policy, max_rpo_seconds=100 * 365 * 86400)
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(asdict(policy)))
    policy_path.chmod(0o600)
    records = tmp_path / "records"
    records.mkdir(mode=0o700)
    module = Path(__file__).resolve().parents[2] / "mcs" / "ops" / "mcs_backup.py"
    command = [sys.executable, str(module), "--policy", str(policy_path),
               "--state-dir", str(records), "--key-fd", "0"]
    result = subprocess.run(
        [*command, "offsite", "--snapshot", str(snapshot)],
        input=KEY, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout.decode()
    receipt = json.loads(result.stdout)
    target = Path(policy.scratch_dir) / "cli-drill"
    result = subprocess.run(
        [*command, "drill", "--bundle", receipt["bundle"], "--sha256", receipt["sha256"],
         "--destination", str(target),
         *(["--independent-escrow", "--confirm-human", "--reason", "synthetic independent retrieval"]
           if independent else [])], input=KEY, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout.decode()
    assert json.loads(result.stdout)["restore_pending"] is True
    state = json.loads((records / "backup_state.json").read_text())
    if independent:
        assert state["last_escrow_drill_at"] == state["last_drill_at"]
    else:
        assert "last_escrow_drill_at" not in state
    assert state["last_verify_key_source"] == "key_fd"
    proof = json.loads((records / state["last_drill_record"]).read_text())
    assert proof["key_source"] == "key_fd"
    status = backup_evidence.status(str(records), policy)
    assert status["last_escrow_drill_at"] == (state["last_drill_at"] if independent else None)
    assert proof["escrow_custody_confirmed"] is independent
    assert (proof["escrow_reason_sha256"] is not None) is independent
    assert "synthetic independent retrieval" not in json.dumps(proof)
    assert proof["outbound_attempts"] == 0
    assert proof["recovery_scope"] == "collect_only"
    assert notify_spool.restore_awaiting_consent(str(target))
    assert (target / "ledger.db").stat().st_mode & 0o777 == 0o600
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in target.rglob("*") if p.is_file())


def _cli_args(world, tmp_path, *, scheduled=False):
    policy_path = tmp_path / "owner-policy.json"
    policy_path.write_text(json.dumps({**asdict(world[3]), "scheduled": scheduled}))
    policy_path.chmod(0o600)
    records = tmp_path / "records"
    records.mkdir(mode=0o700, exist_ok=True)
    return ["--policy", str(policy_path), "--state-dir", str(records)]


def _fake_keychain(monkeypatch, *, collision=False):
    """Inject the credential writer's process seam; no actual security command can be launched."""
    import lifecycle_io
    entries, calls = {}, []

    def run(argv, *, input_text=None, **kwargs):
        calls.append((argv, input_text))
        assert KEY.hex() not in repr(argv)
        if argv == ["security", "-i"]:
            assert isinstance(input_text, str)
            command = shlex.split(input_text)
            service, account, value = (command[command.index(flag) + 1]
                                       for flag in ("-s", "-a", "-w"))
            if collision:
                entries.setdefault(("mcs-backup", "other-owner"), "ff" * 32)
            entries[service, account] = value
            return subprocess.CompletedProcess(argv, 0, "", "")
        service = argv[argv.index("-s") + 1]
        account = argv[argv.index("-a") + 1] if "-a" in argv else None
        if argv[1] == "delete-generic-password":
            entries.pop((service, account), None)
            return subprocess.CompletedProcess(argv, 0, "", "")
        found = [value for (s, a), value in entries.items()
                 if s == service and (account is None or a == account)]
        return subprocess.CompletedProcess(argv, 0 if found else 44,
                                            found[0] + "\n" if found else "", "")

    monkeypatch.setattr(lifecycle_io, "run_bounded", run)
    monkeypatch.setattr(backup.os, "urandom", lambda size: bytes(range(size)))

    def reader():
        value = next((v for (s, _), v in entries.items() if s == "mcs-backup"), None)
        return bytes.fromhex(value) if value is not None else None

    return entries, calls, reader


def test_keygen_reuses_scoped_setup_writer_and_displays_only_human_escrow(tmp_path,
                                                                       monkeypatch, capsys):
    entries, calls, reader = _fake_keychain(monkeypatch)
    args = ["keygen", "--state-dir", str(tmp_path)]
    assert backup.main(args, keychain_reader=reader) == 1
    assert KEY.hex() not in capsys.readouterr().out
    assert not entries and not calls
    args += ["--show-escrow", "--confirm-human", "--reason", "synthetic escrow action"]
    assert backup.main(args, keychain_reader=reader) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["service"] == "mcs-backup"
    assert result["escrow_key_hex"] == KEY.hex()
    witness = json.loads((tmp_path / "key_escrow.json").read_text())
    assert witness["status"] == "stored" and witness["escrow_displayed"] is True
    assert witness["custody_confirmed"] is False
    assert KEY.hex() not in json.dumps(witness)
    assert (tmp_path / "key_escrow.json").stat().st_mode & 0o777 == 0o600
    prior = dict(entries)
    assert backup.main(args, keychain_reader=reader) == 1
    assert KEY.hex() not in capsys.readouterr().out and entries == prior


def test_keygen_never_replaces_existing_service_key(tmp_path):
    calls = []

    def store(*args, **kwargs):
        calls.append(args)
        return True

    with pytest.raises(backup_evidence.BackupError, match="key_already_exists"):
        backup.keygen(str(tmp_path), show_escrow=True, confirm_human=True,
                      reason="synthetic", keychain_reader=lambda: KEY,
                      keychain_store=store)
    assert not calls and not (tmp_path / "key_escrow.json").exists()


def test_keygen_racing_service_key_is_preserved_with_pending_witness(tmp_path, monkeypatch):
    entries, _, reader = _fake_keychain(monkeypatch, collision=True)
    with pytest.raises(backup_evidence.BackupError, match="keychain_store_failed"):
        backup.keygen(str(tmp_path), show_escrow=True, confirm_human=True,
                      reason="synthetic", keychain_reader=reader)
    assert entries == {("mcs-backup", "other-owner"): "ff" * 32}
    witness = json.loads((tmp_path / "key_escrow.json").read_text())
    assert witness["status"] == "pending" and not witness["escrow_displayed"]
    with pytest.raises(backup_evidence.BackupError, match="escrow_already_exists"):
        backup.keygen(str(tmp_path), show_escrow=True, confirm_human=True,
                      reason="synthetic", keychain_reader=reader)


def test_keygen_failed_readback_never_returns_or_records_key(tmp_path, monkeypatch):
    monkeypatch.setattr(backup.os, "urandom", lambda size: bytes(range(size)))
    reads = iter([None, b"x" * 32])
    with pytest.raises(backup_evidence.BackupError, match="readback_failed"):
        backup.keygen(str(tmp_path), show_escrow=True, confirm_human=True,
                      reason="synthetic", keychain_reader=lambda: next(reads),
                      keychain_store=lambda *args, **kwargs: True)
    text = (tmp_path / "key_escrow.json").read_text()
    assert KEY.hex() not in text and json.loads(text)["status"] == "pending"
    assert json.loads(text)["reason"] == "synthetic"



def test_keygen_records_bounded_human_reason_in_witness(tmp_path, monkeypatch):
    entries, _, reader = _fake_keychain(monkeypatch)
    with pytest.raises(backup_evidence.BackupError, match="human_escrow_required"):
        backup.keygen(str(tmp_path), show_escrow=True, confirm_human=True,
                      reason="r" * 2001, keychain_reader=reader)
    assert not entries and not (tmp_path / "key_escrow.json").exists()
    reason = "synthetic " + "r" * 1990
    backup.keygen(str(tmp_path), show_escrow=True, confirm_human=True,
                  reason=reason, keychain_reader=reader)
    witness = json.loads((tmp_path / "key_escrow.json").read_text())
    assert witness["reason"] == reason and witness["status"] == "stored"
    assert backup_evidence.open_records(str(tmp_path)).load("key_escrow.json")["reason"] == reason

@pytest.mark.parametrize("rc,stdout,expected", [
    (44, b"", None), (0, KEY.hex().encode() + b"\n", KEY),
    (36, b"synthetic locked stderr", "unavailable"),
    (0, b"invalid-key", "key_invalid")])
def test_dedicated_keychain_reader_has_exact_key_and_failure_boundaries(monkeypatch,
                                                                     rc, stdout, expected):
    def run(argv, **kwargs):
        assert argv == ["/usr/bin/security", "find-generic-password",
                        "-s", "mcs-backup", "-w"]
        assert kwargs["env"] == {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
        return subprocess.CompletedProcess(argv, rc, stdout, b"synthetic stderr")

    monkeypatch.setattr(backup.subprocess, "run", run)
    if isinstance(expected, str):
        with pytest.raises(backup_evidence.BackupError, match=expected):
            backup._keychain_read()
    else:
        assert backup._keychain_read() == expected


def test_new_terminal_restore_holds_before_db_publication_and_keeps_original(world,
                                                                         tmp_path, monkeypatch):
    receipt = _create(world)
    parent = tmp_path / "new-terminal"
    parent.mkdir(mode=0o700)
    target = parent / "data"
    original_hash = backup.file_sha256(world[1])
    link = backup.os.link
    seen = []

    def publish(source, destination):
        assert notify_spool.restore_awaiting_consent(str(target))
        assert not Path(destination).exists()
        seen.append("held")
        return link(source, destination)

    monkeypatch.setattr(backup.os, "link", publish)
    report = backup.restore(receipt["bundle"], receipt["sha256"], world[3],
                            lambda: KEY, destination=str(target))
    assert len(seen) == 2 and report["restore_pending"] is True
    assert backup.file_sha256(target / "attachments" / "1") == hashlib.sha256(
        b"synthetic attachment for recovery").hexdigest()
    assert backup.file_sha256(world[1]) == original_hash
    assert backup.file_sha256(target / "ledger.db") == backup.file_sha256(world[0])
    assert target.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in target.rglob("*") if p.is_file())
    assert notify_spool.restore_awaiting_consent(str(target))["phase"] == "awaiting_consent"


@pytest.mark.parametrize("invalid", ["existing", "medium", "public_parent", "symlink_parent"])
def test_restore_rejects_non_new_or_non_private_destinations_without_changes(world,
                                                                          tmp_path, invalid):
    parent = tmp_path / "terminal"
    parent.mkdir(mode=0o700)
    target = parent / "data"
    if invalid == "existing":
        target.mkdir(mode=0o700)
        (target / "ledger.db").write_bytes(b"synthetic original ledger")
    elif invalid == "medium":
        target = Path(world[3].destination) / "data"
    elif invalid == "public_parent":
        parent.chmod(0o755)
    else:
        link = tmp_path / "link-parent"
        link.symlink_to(parent)
        target = link / "data"
    with pytest.raises(backup_evidence.BackupError):
        backup.restore("not opened", "0" * 64, world[3],
                       lambda: KEY, destination=str(target))
    if invalid == "existing":
        assert (target / "ledger.db").read_bytes() == b"synthetic original ledger"
    else:
        assert not target.exists()


def test_restore_racing_ledger_is_not_overwritten_or_deleted(world, tmp_path, monkeypatch):
    receipt = _create(world)
    target = tmp_path / "fresh-data"
    link = backup.os.link

    def race(source, destination):
        if Path(destination).name == "ledger.db":
            Path(destination).write_bytes(b"synthetic concurrent ledger")
        return link(source, destination)

    monkeypatch.setattr(backup.os, "link", race)
    with pytest.raises(FileExistsError):
        backup.restore(receipt["bundle"], receipt["sha256"], world[3],
                       lambda: KEY, destination=str(target))
    assert (target / "ledger.db").read_bytes() == b"synthetic concurrent ledger"
    assert notify_spool.restore_awaiting_consent(str(target))


def test_restore_copy_failure_cleans_only_its_new_destination(world, tmp_path, monkeypatch):
    receipt = _create(world)
    target = tmp_path / "fresh-data"
    copy = held_restore.copy_private

    def fail(source, destination, limit):
        if destination.parent == target:
            assert notify_spool.restore_awaiting_consent(str(target))
            raise OSError("synthetic copy failure")
        return copy(source, destination, limit)

    monkeypatch.setattr(held_restore, "copy_private", fail)
    with pytest.raises(OSError):
        backup.restore(receipt["bundle"], receipt["sha256"], world[3],
                       lambda: KEY, destination=str(target))
    assert not target.exists()


def test_cli_persists_receipt_verify_drill_restore_and_redacted_status(world, tmp_path, capsys):
    args = _cli_args(world, tmp_path)
    state_dir = tmp_path / "records"
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                       keychain_reader=lambda: KEY) == 0
    receipt = json.loads(capsys.readouterr().out)
    trust = ["--bundle", receipt["bundle"], "--sha256", receipt["sha256"]]
    assert backup.main(["verify", *args, "--keychain", *trust],
                       keychain_reader=lambda: KEY) == 0
    assert KEY.hex() not in capsys.readouterr().out
    drill = Path(world[3].scratch_dir) / "recorded-drill"
    restore = tmp_path / "terminal-data"
    for action, target in (("drill", drill), ("restore", restore)):
        assert backup.main([action, *args, "--keychain", *trust,
                            "--destination", str(target)], keychain_reader=lambda: KEY) == 0
        assert KEY.hex() not in capsys.readouterr().out
    state = json.loads((state_dir / "backup_state.json").read_text())
    assert state["receipt"]["sha256"] == receipt["sha256"]
    assert state["last_offsite_at"] == state["last_verify_at"] == NOW
    assert state["last_drill_at"] == state["last_restore_at"] == NOW
    reports = list((state_dir / "drills").glob("*.json"))
    assert len(reports) == 2
    for path in [state_dir / "backup_state.json", *reports]:
        text = path.read_text()
        assert KEY.hex() not in text and "synthetic patient" not in text
        assert path.stat().st_mode & 0o777 == 0o600
    before = {p: p.stat().st_mtime_ns for p in state_dir.rglob("*")}
    assert backup.main(["status", *args], keychain_reader=lambda: pytest.fail("status read key")) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["within_rpo"] is True and result["rpo_seconds"] == 0
    assert "receipt" not in result and KEY.hex() not in json.dumps(result)
    assert before == {p: p.stat().st_mtime_ns for p in state_dir.rglob("*")}


def test_cli_failure_keeps_last_successful_receipt_and_verification(world, tmp_path, capsys):
    args = _cli_args(world, tmp_path)
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                       keychain_reader=lambda: KEY) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert backup.main(["verify", *args, "--keychain", "--bundle", receipt["bundle"],
                        "--sha256", "0" * 64], keychain_reader=lambda: KEY) == 1
    assert KEY.hex() not in capsys.readouterr().out
    state = json.loads((tmp_path / "records" / "backup_state.json").read_text())
    assert state["receipt"]["sha256"] == receipt["sha256"]
    assert "last_verify_at" not in state and state["last_action_status"] == "failed"
    assert backup_evidence.status(str(tmp_path / "records"), world[3])["last_attempt_failed"] is True


def test_status_without_records_is_unknown_and_read_only(world, tmp_path):
    state_dir = tmp_path / "records"
    state_dir.mkdir(mode=0o700)
    result = backup_evidence.status(str(state_dir), world[3])
    assert result["within_rpo"] is None and result["rpo_seconds"] is None
    assert list(state_dir.iterdir()) == []


def test_state_policy_mismatch_or_untrusted_location_fails_before_cipher(world, tmp_path, capsys):
    args = _cli_args(world, tmp_path)
    state = tmp_path / "records" / "backup_state.json"
    state.write_text(json.dumps({"v": 1, "policy_id": "another-policy"}))
    state.chmod(0o600)
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                       keychain_reader=lambda: pytest.fail("policy mismatch read key")) == 1
    assert "policy_mismatch" in capsys.readouterr().out
    assert list(Path(world[3].destination).iterdir()) == []
    with pytest.raises(backup_evidence.BackupError, match="separate_trusted"):
        backup_evidence.status(world[3].destination, world[3])


def test_scheduled_offsite_uses_latest_static_daily_snapshot_with_explicit_policy(world,
                                                                               tmp_path, capsys):
    args = _cli_args(world, tmp_path, scheduled=True)
    latest = world[0].parent / "ledger-20261004.db"
    latest.write_bytes(world[0].read_bytes())
    invalid = world[0].parent / "ledger-20261005.db"
    invalid.write_bytes(b"synthetic invalid snapshot")
    assert backup.main(["offsite", *args, "--scheduled", "--keychain",
                        "--snapshot-dir", str(world[0].parent)],
                       keychain_reader=lambda: KEY) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert backup.verify(receipt["bundle"], receipt["sha256"], world[3],
                         lambda: KEY)["plain_sha256"] == backup.file_sha256(latest)


@pytest.mark.parametrize("layout", ["absent", "empty"])
def test_scheduled_offsite_before_the_first_daily_snapshot_waits_without_failure(
        world, tmp_path, capsys, layout):
    args = _cli_args(world, tmp_path, scheduled=True)
    daily = tmp_path / "first-daily"
    if layout == "empty":
        daily.mkdir(mode=0o700)
    assert backup.main(["offsite", *args, "--scheduled", "--keychain", "--snapshot-dir", str(daily)],
                       keychain_reader=lambda: pytest.fail("nothing to send read the key")) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "waiting_first_snapshot"}
    status = backup_evidence.status(str(tmp_path / "records"), world[3])
    assert status["last_attempt_failed"] is False and status["last_failure_code"] is None
    assert not (tmp_path / "records" / "backup_state.json").exists()
    assert list(Path(world[3].destination).iterdir()) == []


def test_scheduled_offsite_still_fails_for_an_invalid_snapshot_or_one_lost_after_success(
        world, tmp_path, capsys):
    args = _cli_args(world, tmp_path, scheduled=True)
    daily = tmp_path / "daily"
    daily.mkdir(mode=0o700)
    (daily / "ledger-20261004.db").write_bytes(b"synthetic invalid snapshot")
    command = ["offsite", *args, "--scheduled", "--keychain", "--snapshot-dir", str(daily)]
    assert backup.main(command, keychain_reader=lambda: KEY) == 1
    assert "backup_no_valid_daily_snapshot" in capsys.readouterr().out
    assert backup_evidence.status(str(tmp_path / "records"), world[3])["last_attempt_failed"] is True
    # After a first success, a snapshot directory that empties is a real failure.
    assert backup.main(["offsite", *args, "--scheduled", "--keychain",
                        "--snapshot-dir", str(world[0].parent)], keychain_reader=lambda: KEY) == 0
    capsys.readouterr()
    (daily / "ledger-20261004.db").unlink()
    assert backup.main(command, keychain_reader=lambda: KEY) == 1
    assert "backup_no_valid_daily_snapshot" in capsys.readouterr().out
    assert backup_evidence.status(str(tmp_path / "records"), world[3])["last_attempt_failed"] is True


def test_later_verify_success_does_not_hide_offsite_failure(world, tmp_path, capsys):
    args = _cli_args(world, tmp_path)
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                       keychain_reader=lambda: KEY) == 0
    receipt = json.loads(capsys.readouterr().out)
    missing = str(tmp_path / "missing-snapshot.db")
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", missing],
                       keychain_reader=lambda: KEY) == 1
    assert backup.main(["verify", *args, "--keychain", "--bundle", receipt["bundle"],
                        "--sha256", receipt["sha256"]], keychain_reader=lambda: KEY) == 0
    capsys.readouterr()
    result = backup_evidence.status(str(tmp_path / "records"), world[3])
    assert result["last_action"] == "verify" and result["last_attempt_failed"] is True
    assert result["last_offsite_attempt_at"] == NOW
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                       keychain_reader=lambda: KEY) == 0
    assert backup_evidence.status(str(tmp_path / "records"), world[3])["last_attempt_failed"] is False


# ---------- failure cause: only finite known codes are recorded ----------

def _failure(tmp_path, world):
    status = backup_evidence.status(str(tmp_path / "records"), world[3])
    state = json.loads((tmp_path / "records" / "backup_state.json").read_text())
    return status, state


def test_capacity_failure_records_its_code_and_success_clears_it(world, tmp_path, capsys):
    args = _cli_args(world, tmp_path)
    policy_path = Path(args[1])
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                       keychain_reader=lambda: KEY) == 0
    policy_path.write_text(json.dumps({**asdict(world[3]), "max_snapshots": 1,
                                       "scheduled": False}))
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                       keychain_reader=lambda: KEY) == 1
    capsys.readouterr()
    status, state = _failure(tmp_path, world)
    assert status["last_attempt_failed"] is True
    assert status["last_failure_code"] == "backup_retention_capacity"
    assert state["last_error"] == state["last_offsite_error"] == "backup_retention_capacity"
    policy_path.write_text(json.dumps({**asdict(world[3]), "scheduled": False}))
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                       keychain_reader=lambda: KEY) == 0
    capsys.readouterr()
    status, state = _failure(tmp_path, world)
    assert status["last_attempt_failed"] is False and status["last_failure_code"] is None
    assert "last_error" not in state and "last_offsite_error" not in state


def test_cipher_unavailable_is_recorded_and_survives_a_later_verify(world, tmp_path,
                                                                   monkeypatch, capsys):
    args = _cli_args(world, tmp_path)
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                       keychain_reader=lambda: KEY) == 0
    receipt = json.loads(capsys.readouterr().out)
    real = backup.OPENSSL
    monkeypatch.setattr(backup, "OPENSSL", str(tmp_path / "no-openssl"))
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                       keychain_reader=lambda: KEY) == 1
    monkeypatch.setattr(backup, "OPENSSL", real)
    assert backup.main(["verify", *args, "--keychain", "--bundle", receipt["bundle"],
                        "--sha256", receipt["sha256"]], keychain_reader=lambda: KEY) == 0
    status, state = _failure(tmp_path, world)
    assert status["last_attempt_failed"] is True
    assert status["last_failure_code"] == "backup_cipher_unavailable"
    assert "last_error" not in state                  # the verify itself succeeded


@pytest.mark.parametrize("raised", [
    backup_evidence.BackupError("backup_/private/PRIVATE_PATH_CANARY"),
    backup_evidence.BackupError("PRIVATE_PATH_CANARY"),
    OSError("/private/PRIVATE_PATH_CANARY"),
    ValueError("PRIVATE_PATH_CANARY"),
])
def test_unknown_failure_text_is_never_recorded_as_a_code(world, tmp_path, monkeypatch,
                                                         capsys, raised):
    args = _cli_args(world, tmp_path)

    def boom(*a, **k):
        raise raised
    monkeypatch.setattr(backup, "offsite", boom)
    assert backup.main(["offsite", *args, "--keychain", "--snapshot", str(world[0])],
                       keychain_reader=lambda: KEY) == 1
    output = capsys.readouterr()
    assert "PRIVATE_PATH_CANARY" not in output.out + output.err
    assert json.loads(output.out)["error"] == "backup_io_or_policy_failed"
    status, state = _failure(tmp_path, world)
    assert status["last_failure_code"] == "backup_io_or_policy_failed"
    assert "PRIVATE_PATH_CANARY" not in json.dumps(state)


def test_tampered_recorded_code_is_not_published(world, tmp_path):
    records = tmp_path / "records"
    records.mkdir(mode=0o700)
    state = records / "backup_state.json"
    state.write_text(json.dumps({"v": 1, "policy_id": world[3].policy_id,
                                 "last_action": "offsite", "last_action_status": "failed",
                                 "last_offsite_status": "failed",
                                 "last_offsite_error": "PRIVATE_PATH_CANARY",
                                 "last_error": "backup_not_a_known_code"}))
    state.chmod(0o600)
    status = backup_evidence.status(str(records), world[3])
    assert status["last_attempt_failed"] is True and status["last_failure_code"] is None


@pytest.mark.parametrize("field", ["last_error", "last_offsite_error"])
@pytest.mark.parametrize("value,expected", [
    ("backup_retention_capacity", "backup_retention_capacity"),
    ("backup_unknown_code", None), (None, None), (["backup_retention_capacity"], None),
    ({"code": "backup_retention_capacity"}, None), (True, None), (7, None), (1.5, None),
])
def test_recorded_cause_of_any_shape_never_crashes_status(world, tmp_path, field,
                                                          value, expected):
    records = tmp_path / "records"
    records.mkdir(mode=0o700)
    state = {"v": 1, "policy_id": world[3].policy_id, "last_action": "verify"}
    if field == "last_offsite_error":
        state.update(last_offsite_status="failed", last_action_status="failed",
                     last_error="backup_cipher_failed")   # offsite cause wins
    else:
        state.update(last_action_status="failed")
    state[field] = value
    (records / "backup_state.json").write_text(json.dumps(state))
    (records / "backup_state.json").chmod(0o600)
    status = backup_evidence.status(str(records), world[3])
    assert status["last_attempt_failed"] is True
    assert status["last_failure_code"] == expected


def test_every_raised_backup_code_is_in_the_known_set():
    import ast
    sources = [Path(module.__file__).read_text(encoding="utf-8")
               for module in (backup, backup_evidence)]
    raised = {node.args[0].value for source in sources for node in ast.walk(ast.parse(source))
              if isinstance(node, ast.Call)
              and ((isinstance(node.func, ast.Name)
                    and node.func.id in ("BackupError", "_InspectionBudgetExhausted"))
                   or (isinstance(node.func, ast.Attribute)
                       and node.func.attr == "BackupError"))
              and node.args and isinstance(node.args[0], ast.Constant)}
    assert raised and raised <= backup_evidence.FAILURE_CODES
    assert "backup_io_or_policy_failed" in backup_evidence.FAILURE_CODES


@pytest.mark.parametrize("count_error", [None, sqlite3.OperationalError, OSError, ValueError])
def test_offsite_verify_and_escrow_proofs_are_distinct(world, tmp_path, capsys, monkeypatch, count_error):
    args = _cli_args(world, tmp_path)
    assert backup.main(['offsite', *args, '--keychain', '--snapshot', str(world[0])],
                       keychain_reader=lambda: KEY) == 0
    receipt = json.loads(capsys.readouterr().out)
    state_path = tmp_path / 'records' / 'backup_state.json'
    assert 'last_verify_at' not in json.loads(state_path.read_text())
    target = str(Path(world[3].scratch_dir) / 'keychain-drill')
    if count_error:
        from contextlib import contextmanager
        original_connection = backup_evidence._inventory_connection

        @contextmanager
        def connection(path, *args):
            if path == Path(target) / 'ledger.db':
                raise count_error('synthetic count unavailable')
            with original_connection(path, *args) as db:
                yield db

        monkeypatch.setattr(backup_evidence, '_inventory_connection', connection)
    assert backup.main(['drill', *args, '--keychain', '--bundle', receipt['bundle'],
                        '--sha256', receipt['sha256'], '--destination', target],
                       keychain_reader=lambda: KEY) == 0
    capsys.readouterr()
    state = json.loads(state_path.read_text())
    assert state['last_verify_key_source'] == 'keychain'
    drill_record = json.loads((tmp_path / 'records' / state['last_drill_record']).read_text())
    assert drill_record['outbound_attempts'] == 0
    assert drill_record['held_render_count'] == (None if count_error else 0)
    assert state['last_drill_at'] == NOW
    assert state['last_action_status'] == 'ok'
    assert 'last_escrow_drill_at' not in state
    # Verifying an older snapshot must not roll back offsite freshness.
    records = backup_evidence.open_records(str(tmp_path / 'records'), world[3])
    older = {'verified_at': NOW, 'inventory': {'last_successful_run': NOW - 60}}
    backup_evidence.record_success(records, state, 'verify', older, key_source='key_fd')
    latest = json.loads(state_path.read_text())
    assert latest['source_last_successful_run'] == NOW
    assert latest['last_verified_source_at'] == NOW - 60
    result = backup_evidence.status(str(tmp_path / 'records'), world[3])
    assert result['recovery_scope'] == 'collect_only'
    assert result['expired_bundle_override_available'] is True
    assert result['bundle_age_seconds'] == result['snapshot_data_lag_seconds'] == 0


def test_restore_count_includes_pending_parts_of_delivered_cards(tmp_path):
    with sqlite3.connect(tmp_path / 'ledger.db') as db:
        db.execute('CREATE TABLE notification_renders(delivery_id TEXT,state TEXT)')
        db.execute('CREATE TABLE notification_render_parts(delivery_id TEXT,state TEXT)')
        db.executemany('INSERT INTO notification_renders VALUES (?,?)',
                       [('a','delivered'), ('b','delivered'), ('c','cancelled'), ('d','queued')])
        db.executemany('INSERT INTO notification_render_parts VALUES (?,?)',
                       [('a','pending'), ('a','unknown'), ('b','delivered'), ('c','held')])
    assert backup_evidence.held_render_count(str(tmp_path)) == 2


def test_restore_count_old_schema_is_unknown(tmp_path):
    with sqlite3.connect(tmp_path / 'ledger.db') as db:
        db.execute('CREATE TABLE notification_renders(state TEXT)')
        db.execute('CREATE TABLE notification_render_parts(delivery_id TEXT,state TEXT)')
    assert backup_evidence.held_render_count(str(tmp_path)) is None


def test_held_render_count_accepts_relative_restore_destination(tmp_path, monkeypatch):
    destination = tmp_path / 'relative-restored'
    destination.mkdir()
    with sqlite3.connect(destination / 'ledger.db') as db:
        db.execute('CREATE TABLE notification_renders(delivery_id TEXT, state TEXT)')
        db.execute("INSERT INTO notification_renders VALUES('synthetic-delivery','held')")
    monkeypatch.chdir(tmp_path)
    assert backup_evidence.held_render_count('relative-restored') == 1


@pytest.mark.parametrize("flags", [[], ["--confirm-human"], ["--reason", "synthetic"],
                                      ["--confirm-human", "--reason", " "]])
def test_independent_escrow_requires_explicit_attestation_before_key_access(tmp_path, flags):
    with pytest.raises(SystemExit) as stopped:
        backup.main(["drill", "--policy", str(tmp_path / "unused.json"),
                     "--state-dir", str(tmp_path), "--key-fd", "0",
                     "--bundle", "synthetic", "--sha256", "a" * 64,
                     "--destination", str(tmp_path / "new"), "--independent-escrow", *flags],
                    keychain_reader=lambda: pytest.fail("key access"))
    assert stopped.value.code == 2
    assert list(tmp_path.iterdir()) == []


def test_legacy_fd_timestamp_does_not_claim_independent_key_custody(world, tmp_path):
    records = tmp_path / "legacy-records"
    records.mkdir(mode=0o700)
    raw = json.dumps({"v": 1, "policy_id": world[3].policy_id,
                      "last_drill_at": 100, "last_escrow_drill_at": 100})
    state = records / "backup_state.json"
    state.write_text(raw)
    state.chmod(0o600)
    report = backup_evidence.status(str(records), world[3])
    assert report["last_drill_at"] == 100
    assert report["last_escrow_drill_at"] is None
    assert state.read_text() == raw

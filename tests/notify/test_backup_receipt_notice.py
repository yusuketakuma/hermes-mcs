"""Synthetic backup receipt handoff and operational rendering tests."""
from dataclasses import asdict
import json
from pathlib import Path
import sys

import pytest

import backup_evidence
import backup_receipt_notice
from ledger import Ledger
import mcs_backup
import mcs_util
import notify_flush
import notify_sender
import notify_system_text

SHA256 = "a" * 64
BUNDLE = "snapshot-" + "b" * 32 + ".mcsb"
CREATED_AT = 1791000000.0


@pytest.fixture
def led(tmp_path):
    ledger = Ledger(str(tmp_path / "ledger.db"))
    yield ledger
    ledger.close()


def _receipt(tmp_path):
    return {
        "bundle": str(tmp_path / "private-patient-path" / BUNDLE),
        "sha256": SHA256,
        "created_at": CREATED_AT,
        "policy_id": "synthetic-policy",
        "last_successful_run": CREATED_AT - 60,
    }


def test_per_save_handoffs_are_redacted_enqueued_and_consumed(led, tmp_path):
    shas = []
    for index in range(2):
        sha = str(index) * 64
        shas.append(sha)
        receipt = {**_receipt(tmp_path), "sha256": sha, "created_at": CREATED_AT + index}
        payload = backup_receipt_notice.write_receipt_handoff(str(tmp_path), receipt)
        assert payload == {
            "v": 1,
            "notice_id": "backup-receipt-" + sha,
            "bundle": BUNDLE,
            "sha256": sha,
            "created_at": CREATED_AT + index,
            "policy_id": "synthetic-policy",
        }
    folder = tmp_path / backup_receipt_notice.HANDOFF_DIR
    assert sorted(path.name for path in folder.iterdir()) == [sha + ".json" for sha in shas]

    assert backup_receipt_notice.enqueue_receipt_handoffs(led, str(tmp_path)) == 2
    assert backup_receipt_notice.enqueue_receipt_handoffs(led, str(tmp_path)) == 0
    assert list(folder.iterdir()) == []
    payloads = [json.loads(row["payload"]) for row in led.db.execute(
        "SELECT payload FROM notify_outbox ORDER BY event_id")]
    assert [payload["sha256"] for payload in payloads] == shas
    serialized = json.dumps(payloads)
    assert str(tmp_path) not in serialized and "private-patient-path" not in serialized


def test_offsite_cli_writes_per_save_handoff_before_success_record(tmp_path, monkeypatch, capsys):
    state = tmp_path / "state"
    destination = tmp_path / "destination"
    scratch = tmp_path / "scratch"
    for path in (state, destination, scratch):
        path.mkdir(mode=0o700)
    identity = destination.stat()
    policy = backup_evidence.BackupPolicy(
        destination=str(destination), destination_device=identity.st_dev,
        destination_inode=identity.st_ino, scratch_dir=str(scratch),
        policy_id="synthetic-policy", key_custody_confirmed=True, allow_os_openssl=True,
        max_snapshots=2, deletion="manual", max_rpo_seconds=200,
        max_snapshot_bytes=1024 * 1024)
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(asdict(policy)), encoding="utf-8")
    policy_path.chmod(0o600)
    monkeypatch.setattr(mcs_backup, "offsite", lambda *args, **kwargs: _receipt(tmp_path))

    rc = mcs_backup.main([
        "offsite", "--policy", str(policy_path), "--state-dir", str(state),
        "--keychain", "--snapshot", str(tmp_path / "snapshot.db")],
        keychain_reader=lambda: bytes(range(32)))

    assert rc == 0
    assert json.loads(capsys.readouterr().out)["sha256"] == SHA256
    handoff = state / backup_receipt_notice.HANDOFF_DIR / (SHA256 + ".json")
    assert json.loads(handoff.read_text(encoding="utf-8"))["bundle"] == BUNDLE
    assert str(tmp_path) not in handoff.read_text(encoding="utf-8")
    assert json.loads((state / "backup_state.json").read_text(encoding="utf-8"))["receipt"]["sha256"] == SHA256


def test_handoff_write_requires_a_valid_receipt_and_private_directory(tmp_path):
    with pytest.raises(ValueError, match="backup_receipt_invalid"):
        backup_receipt_notice.write_receipt_handoff(str(tmp_path), {"sha256": "not-a-sha"})
    folder = tmp_path / backup_receipt_notice.HANDOFF_DIR
    folder.mkdir()
    folder.chmod(0o755)
    with pytest.raises(ValueError, match="backup_receipt_handoff_not_private"):
        backup_receipt_notice.write_receipt_handoff(str(tmp_path), _receipt(tmp_path))


def test_invalid_or_incomplete_handoff_is_not_enqueued(led, tmp_path):
    payload = backup_receipt_notice.write_receipt_handoff(str(tmp_path), _receipt(tmp_path))
    path = tmp_path / backup_receipt_notice.HANDOFF_DIR / (payload["sha256"] + ".json")
    path.write_text(json.dumps({**payload, "sha256": "not-a-sha"}), encoding="utf-8")

    assert backup_receipt_notice.enqueue_receipt_handoffs(led, str(tmp_path)) == 0
    assert led.db.execute("SELECT COUNT(*) FROM notify_outbox").fetchone()[0] == 0


def test_invalid_handoffs_do_not_consume_the_flush_limit(led, tmp_path):
    folder = tmp_path / backup_receipt_notice.HANDOFF_DIR
    folder.mkdir(mode=0o700)
    for index in range(backup_receipt_notice.MAX_HANDOFFS_PER_FLUSH):
        invalid = folder / (format(index, "02x") * 32 + ".json")
        invalid.write_text("{}", encoding="utf-8")
    valid_sha = "f" * 64
    backup_receipt_notice.write_receipt_handoff(
        str(tmp_path), {**_receipt(tmp_path), "sha256": valid_sha})

    assert backup_receipt_notice.enqueue_receipt_handoffs(led, str(tmp_path)) == 1
    assert json.loads(led.db.execute(
        "SELECT payload FROM notify_outbox").fetchone()["payload"])["sha256"] == valid_sha
    assert len(list(folder.iterdir())) == backup_receipt_notice.MAX_HANDOFFS_PER_FLUSH


def test_backup_receipt_rendering_has_exact_operational_content(tmp_path):
    payload = backup_receipt_notice.payload_from_receipt(_receipt(tmp_path))
    assert payload is not None
    text = notify_system_text._system_event_text("backup_receipt", payload)

    assert text == "\n".join([
        "[MCSLOG] ✅ 外部backupのSHA控え",
        "影響: 復元用bundleを照合するための控えの写しです。",
        "次の操作: この通知への対応は不要です。正式な独立保管先と認めるかはオーナーの決定に従ってください。",
        "対象: " + BUNDLE,
        "SHA-256: " + SHA256,
        "作成: 2026-10-03T13:00:00+09:00",
        "policy_id: synthetic-policy",
        "コード: backup_receipt",
    ])


def test_backup_receipts_from_different_save_days_are_not_dropped(led, monkeypatch):
    first = dict(_receipt(Path("/synthetic")), sha256="1" * 64, created_at=CREATED_AT)
    second = dict(_receipt(Path("/synthetic")), sha256="2" * 64, created_at=CREATED_AT + 86400)
    for receipt in (first, second):
        payload = backup_receipt_notice.payload_from_receipt(receipt)
        led.outbox_add("backup_receipt", None, payload)
    monkeypatch.setattr(notify_flush, "_config", lambda: {"notify_system_target": "local"})
    monkeypatch.setattr(mcs_util, "hermes_exe", lambda _: sys.executable)
    sent = []
    monkeypatch.setattr(notify_sender, "send", lambda argv, content, *a, **k: sent.append(content))

    result = notify_flush.flush(led)

    assert result["sent"] == 2 and result["suppressed"] == 0 and result["failed"] == 0
    assert len(sent) == 2
    assert "SHA-256: " + "1" * 64 in sent[0]
    assert "SHA-256: " + "2" * 64 in sent[1]
    assert led.db.execute(
        "SELECT COUNT(*) FROM notify_outbox WHERE kind='backup_receipt' AND state='accepted'"
    ).fetchone()[0] == 2


def test_flush_uses_system_outbox_without_direct_backup_send(led, tmp_path, monkeypatch):
    backup_receipt_notice.write_receipt_handoff(str(tmp_path), _receipt(tmp_path))
    monkeypatch.setattr(notify_flush, "_config", lambda: {"notify_system_target": "local"})
    monkeypatch.setattr(mcs_util, "hermes_exe", lambda _: sys.executable)
    sent = []
    monkeypatch.setattr(notify_sender, "send", lambda argv, content, *a, **k: sent.append(content))

    result = notify_flush.flush(led)

    assert result["sent"] == 1 and result["failed"] == 0
    assert len(sent) == 1
    assert BUNDLE in sent[0] and SHA256 in sent[0] and "synthetic-policy" in sent[0]
    assert str(tmp_path) not in sent[0]
    assert "private-patient-path" not in sent[0]
    assert "last_successful_run" not in sent[0]


def test_same_day_backup_receipts_keep_each_sha_and_dedup_only_same_receipt(led, monkeypatch):
    receipts = [
        ("0" * 64, "snapshot-" + format(0, "032x") + ".mcsb"),
        ("0" * 64, "snapshot-" + format(0, "032x") + ".mcsb"),
        ("1" * 64, "snapshot-" + format(1, "032x") + ".mcsb"),
    ]
    for index, (sha, bundle) in enumerate(receipts):
        led.outbox_add("backup_receipt", None, {
            "v": 1, "notice_id": "backup-receipt-" + sha,
            "bundle": bundle,
            "sha256": sha, "created_at": CREATED_AT + index,
            "policy_id": "synthetic-policy"})
    monkeypatch.setattr(notify_flush, "_config", lambda: {"notify_system_target": "local"})
    monkeypatch.setattr(mcs_util, "hermes_exe", lambda _: sys.executable)
    sent = []
    monkeypatch.setattr(notify_sender, "send", lambda argv, content, *a, **k: sent.append(content))

    result = notify_flush.flush(led)

    assert result["sent"] == 2 and result["suppressed"] == 1 and result["failed"] == 0
    assert len(sent) == 2
    assert "SHA-256: " + "0" * 64 in sent[0]
    assert "重複整理: 同じ種類の通知は今日すでに2件記録され" in sent[0]
    assert "SHA-256: " + "1" * 64 in sent[1]
    rows = led.db.execute(
        "SELECT state,payload FROM notify_outbox WHERE kind='backup_receipt' ORDER BY event_id").fetchall()
    assert [row["state"] for row in rows] == ["accepted", "suppressed", "accepted"]
    assert json.loads(rows[0]["payload"])["ops_aggregate"]["count"] == 2
    assert "ops_aggregate" not in json.loads(rows[2]["payload"])

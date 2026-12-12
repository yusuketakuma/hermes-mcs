"""Rotation-copy compression: proof-chained lzma artifacts, rotation awareness
and the decompress restore path — synthetic bytes and temporary dirs only."""
import lzma
import os
import time
from time import monotonic

import pytest

import local_backup
import maintenance

NOW = 2_000_000_000.0


@pytest.fixture
def backups(tmp_path, monkeypatch):
    d = tmp_path / "backups"
    d.mkdir()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(d))
    monkeypatch.setattr(local_backup, "_backup_performance_path",
                        lambda: str(tmp_path / "perf.json"))
    return d


def _copy(d, day, payload=b"synthetic backup bytes", age_s=0):
    path = d / f"ledger-{day}.db"
    path.write_bytes(payload)
    os.utime(path, (NOW - age_s, NOW - age_s))
    local_backup._write_ok_marker(str(path))
    return path


def test_compression_replaces_the_copy_with_a_proven_compressed_form(backups):
    payload = b"synthetic ledger bytes " * 400
    path = _copy(backups, "20260101", payload, age_s=86400)
    mtime = os.stat(path).st_mtime_ns
    assert local_backup.compress_rotation_copy(str(path)) == "compressed"
    assert not path.exists()
    xz = backups / "ledger-20260101.db.xz"
    proof = backups / "ledger-20260101.db.xz.sha256"
    assert xz.exists() and proof.exists()
    assert lzma.decompress(xz.read_bytes()) == payload
    import hashlib
    assert proof.read_text() == hashlib.sha256(payload).hexdigest()
    assert os.stat(xz).st_mtime_ns == mtime   # backup freshness semantics survive
    assert local_backup._verified_unchanged(str(xz))


def test_compressed_copy_roundtrips_byte_identical_through_the_restore_path(backups, tmp_path):
    payload = os.urandom(2048) + b"\x00" * 4096
    path = _copy(backups, "20260101", payload)
    local_backup.compress_rotation_copy(str(path))
    dest = tmp_path / "restored.db"
    local_backup.decompress_rotation_copy(str(backups / "ledger-20260101.db.xz"), str(dest))
    assert dest.read_bytes() == payload


def test_a_corrupted_compressed_copy_fails_verification_and_decode(backups, tmp_path):
    path = _copy(backups, "20260101", b"payload " * 200)
    local_backup.compress_rotation_copy(str(path))
    xz = backups / "ledger-20260101.db.xz"
    raw = bytearray(xz.read_bytes())
    raw[len(raw) // 2] ^= 0xFF
    xz.write_bytes(bytes(raw))
    assert not local_backup.verify_compressed_copy(str(xz))
    with pytest.raises(maintenance.MaintenanceError):
        local_backup.decompress_rotation_copy(str(xz), str(tmp_path / "out.db"))


def test_a_missing_proof_sidecar_never_validates(backups):
    path = _copy(backups, "20260101")
    local_backup.compress_rotation_copy(str(path))
    os.unlink(backups / "ledger-20260101.db.xz.sha256")
    assert not local_backup.verify_compressed_copy(str(backups / "ledger-20260101.db.xz"))


def test_inventory_counts_compressed_days_once_and_rotation_removes_the_family(backups):
    for day in ("20260101", "20260102", "20260103"):
        _copy(backups, day, b"payload " * 100)
    local_backup.compress_rotation_copy(str(backups / "ledger-20260101.db"))
    files = local_backup._daily_backups()
    assert len(files) == 3
    assert files[0].endswith(".db.xz")
    assert files[1].endswith(".db") and files[2].endswith(".db")
    # rotation drop of the compressed day removes copy, marker and proof
    for victim in (backups / "ledger-20260101.db.xz", backups / "ledger-20260101.db.xz.ok",
                   backups / "ledger-20260101.db.xz.sha256"):
        assert victim.exists()
    for member in local_backup._rotation_family(files[0]):
        if os.path.lexists(member):
            os.unlink(member)
    assert local_backup._daily_backups()[0].endswith("20260102.db")


def test_the_newest_generation_is_never_compressed(backups, monkeypatch):
    monkeypatch.setattr(local_backup, "BACKUP_KEEP", 3)
    for day in ("20260101", "20260102", "20260103"):
        _copy(backups, day, b"payload " * 100)
    compressed = local_backup.compress_rotated_backups("ledger")
    assert compressed == 2
    remaining = sorted(p.name for p in backups.iterdir() if p.name.endswith((".db", ".db.xz")))
    assert remaining == ["ledger-20260101.db.xz", "ledger-20260102.db.xz", "ledger-20260103.db"]


def test_an_unverified_copy_is_not_compressed(backups):
    path = _copy(backups, "20260101")
    path.write_bytes(b"rewritten after verification")   # marker no longer matches
    assert local_backup.compress_rotation_copy(str(path)) == "skipped"
    assert path.exists() and not (backups / "ledger-20260101.db.xz").exists()


def test_an_interrupted_attempt_recovers_by_removing_the_duplicated_source(backups):
    payload = b"payload " * 100
    path = _copy(backups, "20260101", payload)
    xz = backups / "ledger-20260101.db.xz"
    import hashlib
    xz.write_bytes(lzma.compress(payload, preset=1))
    (backups / "ledger-20260101.db.xz.sha256").write_text(hashlib.sha256(payload).hexdigest())
    local_backup._write_ok_marker(str(xz))
    assert local_backup.compress_rotation_copy(str(path)) == "compressed"
    assert not path.exists() and xz.exists()


def test_a_deadline_that_cannot_fit_defers_compression(backups):
    path = _copy(backups, "20260101", b"payload " * 100)
    assert local_backup.compress_rotation_copy(str(path), deadline=monotonic()) == "skipped_deadline"
    assert path.exists()


def test_compressed_revalidation_repairs_a_stale_marker(backups):
    path = _copy(backups, "20260101", b"payload " * 100)
    local_backup.compress_rotation_copy(str(path))
    xz = str(backups / "ledger-20260101.db.xz")
    os.unlink(xz + ".ok")
    assert not local_backup._verified_unchanged(xz)
    assert local_backup._revalidate_compressed_copy(xz, None)
    assert local_backup._verified_unchanged(xz)


def test_daily_backup_compresses_only_older_generations(tmp_path, monkeypatch):
    d = tmp_path / "backups"
    d.mkdir()
    monkeypatch.setattr(local_backup, "BACKUP_DIR", str(d))
    monkeypatch.setattr(local_backup, "_backup_performance_path",
                        lambda: str(tmp_path / "perf.json"))
    # two old verified days already retained
    for day in ("20260101", "20260102"):
        _copy(d, day, b"old payload " * 100)
    import sqlite3
    db = sqlite3.connect(str(tmp_path / "ledger.db"))
    db.execute("CREATE TABLE t (id INTEGER)")
    db.commit()
    db.close()
    published = []

    def fake_publish(db_path, tmp, dest, deadline=None, valid=None):
        import shutil
        shutil.copy(db_path, tmp)
        os.replace(tmp, dest)
        published.append(dest)
    monkeypatch.setattr(local_backup, "publish_backup", fake_publish)
    monkeypatch.setattr(local_backup, "_valid", lambda *a, **k: True)
    monkeypatch.setattr(local_backup, "prune_preupdate_backups", lambda *a, **k: 0)
    assert local_backup.daily_backup(str(tmp_path / "ledger.db")) is None
    names = sorted(p.name for p in d.iterdir() if p.name.endswith((".db", ".db.xz")))
    today = time.strftime("%Y%m%d")
    assert names == ["ledger-20260101.db.xz", "ledger-20260102.db.xz", f"ledger-{today}.db"]

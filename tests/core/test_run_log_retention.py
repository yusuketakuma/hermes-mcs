"""Rotation keeps a bounded number of old log copies and never one the state still names — synthetic logs only."""
import json
import os
import time
import uuid

import pytest

import run_log


@pytest.fixture
def data(tmp_path):
    path = tmp_path / "data"
    path.mkdir(mode=0o700)
    return path


def _fake_archive(backups, age_s):
    path = backups / (uuid.uuid4().hex + ".bin")
    path.write_bytes(b"synthetic old log\n")
    path.chmod(0o600)
    stamp = time.time() - age_s
    os.utime(path, (stamp, stamp))
    return path


def test_rotation_keeps_the_newest_copies_and_every_referenced_one(data, monkeypatch):
    monkeypatch.setattr(run_log, "ARCHIVE_KEEP", 3)
    legacy = data / "run.log"
    legacy.write_bytes(b"synthetic legacy line\n")
    legacy.chmod(0o600)
    assert run_log.migrate(data, ["run.log"])["imported"] == ["run.log"]
    backups = data / run_log.BACKUPS
    imported = backups / json.loads((data / run_log.STATE).read_text())["sources"]["run.log"]["backup"]
    os.utime(imported, (1, 1))                       # older than every archive: still kept
    other = backups / "operator-note.txt"
    other.write_bytes(b"synthetic")
    os.utime(other, (1, 1))
    fakes = [_fake_archive(backups, 10_000 - n) for n in range(6)]   # oldest first
    run_log.enable_rotation(data, legacy_writers_closed=True)
    run_log.append(data, b"synthetic current line\n")
    result = run_log.rotate(data, 1)
    archive = data / result["archive"]
    assert archive.read_bytes().endswith(b"synthetic current line\n")
    assert imported.is_file() and other.is_file() and (backups / run_log.STATE).is_file()
    assert [path.exists() for path in fakes] == [False] * 4 + [True] * 2
    assert archive.exists()
    # The cap holds on every rotation: the next one removes the oldest remaining copy.
    run_log.append(data, b"synthetic second line\n")
    second = data / run_log.rotate(data, 1)["archive"]
    assert second.exists() and archive.exists() and not fakes[4].exists() and fakes[5].exists()


def test_no_rotation_prunes_nothing(data, monkeypatch):
    monkeypatch.setattr(run_log, "ARCHIVE_KEEP", 0)
    run_log.append(data, b"synthetic\n")
    fake = _fake_archive(data / run_log.BACKUPS, 10_000)
    assert run_log.rotate(data, 1)["reason"] == "legacy_writers_unknown"
    run_log.enable_rotation(data, legacy_writers_closed=True)
    assert run_log.rotate(data, 1 << 20) == {"rotated": False}
    assert fake.exists()


def test_referenced_names_cover_pending_writes_and_fail_closed_on_unknown_shapes():
    stage, nxt, archive, source = (uuid.uuid4().hex + ".bin" for _ in range(4))
    state = {"version": 1, "rotation_ready": True,
             "pending": {"kind": "append", "stage": stage, "next_source": {"backup": nxt}},
             "sources": {"run.log": {"backup": source}}}
    assert {stage, nxt, source} <= run_log._referenced(state)
    state["pending"] = {"kind": "rotate", "archive": archive}
    assert {archive, source} <= run_log._referenced(state)
    assert run_log._referenced({**state, "pending": ["not", "a", "dict"]}) is None
    assert run_log._referenced({**state, "pending": {"kind": "append", "next_source": "x"}}) is None
    assert run_log._referenced({**state, "sources": {"run.log": "not a record"}}) is None
    assert run_log._prune_archives(-1, {**state, "sources": {"run.log": None}}) == 0

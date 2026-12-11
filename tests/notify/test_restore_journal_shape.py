"""Malformed but parseable journal rows never prove that a restored send did not happen."""
import json
import notify_journal

import pytest

import notify_spool
import notify_reconcile
from notify_reconcile_testkit import CFG, NOW, _journal_claim, world as world
from adapters.common import journal


def test_restore_and_worker_share_journal_phase_contract():
    assert notify_journal.PHASES == journal.PHASES


@pytest.mark.parametrize("damage", ["unknown", "array", "object", "unterminated"])
def test_parseable_damage_keeps_restore_hold(world, damage):
    world.seed()
    world.dispatch()
    spec = world.spec(world.render()["delivery_id"])
    dirs = notify_spool.notify_dirs(str(world.data))
    aid = _journal_claim(dirs["discord_state"], "synthetic", spec)
    phase = {"unknown": "start-corrupt", "array": [], "object": {},
             "unterminated": "claimed"}[damage]
    row = {"attempt_id": aid, "delivery_id": spec["delivery_id"], "phase": phase}
    path = world.data / "discord_state" / "journal-synthetic.jsonl"
    with path.open("ab") as handle:
        handle.write(json.dumps(row).encode() + (b"" if damage == "unterminated" else b"\n"))
    notify_spool.mark_restored(str(world.data), now=NOW)
    attempts, incomplete = notify_journal.scan_journals(dirs)
    assert incomplete and attempts[aid]["tainted"]
    assert attempts[aid]["rows"][-1] == row
    result = notify_reconcile.reconcile_after_restore(world.led, CFG, now=NOW)
    assert result["journal_incomplete"] and result["counts"].get("not_sent", 0) == 0
    assert world.holds() and world.card()["delivery_state"] == "delivery_unknown"
    assert notify_spool.restore_pending(str(world.data)) is not None


def test_unreadable_deep_spec_is_not_a_reconcile_crash(world):
    dirs = notify_spool.notify_dirs(str(world.data))
    did = "a" * 32
    path = world.data / "discord_render" / (did + ".json")
    path.write_bytes(b"[" * 20000 + b"]" * 20000)
    assert notify_reconcile._read_spec(dirs, did) is None


def test_duplicate_phase_cannot_hide_a_started_send_after_restore(world):
    world.seed()
    world.dispatch()
    spec = world.spec(world.render()["delivery_id"])
    dirs = notify_spool.notify_dirs(str(world.data))
    aid = _journal_claim(dirs["discord_state"], "synthetic", spec)
    path = world.data / "discord_state" / "journal-synthetic.jsonl"
    with path.open("ab") as handle:
        handle.write(b'{"attempt_id":' + json.dumps(aid).encode()
                     + b',"phase":"started","phase":"begin"}\n')
    before = path.read_bytes()
    notify_spool.mark_restored(str(world.data), now=NOW)
    _, incomplete = notify_journal.scan_journals(dirs)
    assert incomplete
    result = notify_reconcile.reconcile_after_restore(world.led, CFG, now=NOW)
    assert result["journal_incomplete"]
    assert result["counts"].get("not_sent", 0) == 0
    assert world.holds() and world.card()["delivery_state"] == "delivery_unknown"
    assert notify_spool.restore_pending(str(world.data)) is not None
    assert path.read_bytes() == before


def test_scan_state_fixed_vocabulary(tmp_path):
    """The shared observation helper names exactly one fixed state per read."""
    import json
    import notify_journal
    from notify_scope import SUPPORTED_TRANSPORTS
    dirs = {}
    for t in SUPPORTED_TRANSPORTS:
        state = tmp_path / (t + "_state")
        state.mkdir()
        dirs[t + "_state"] = str(state)
    state, attempts = notify_journal.scan_state(dirs)
    assert state == "clean" and attempts == {}
    row = {"v": 1, "worker_id": "w", "ts": 1.0, "attempt_id": "a1",
           "delivery_id": "d1", "phase": "result", "result": "failed"}
    (tmp_path / "discord_state" / "journal-w.jsonl").write_text(json.dumps(row) + "\n")
    state, attempts = notify_journal.scan_state(dirs)
    assert state == "clean" and "a1" in attempts
    with open(tmp_path / "discord_state" / "journal-w.jsonl", "ab") as fh:
        fh.write(b'{"attempt_id":"a2","phase":"star')
    state, _ = notify_journal.scan_state(dirs)
    assert state == "incomplete"
    state, _ = notify_journal.scan_state(dirs, max_bytes=1)
    assert state == "read_limited"


def test_scan_state_absent_only_with_missing_ok(tmp_path):
    """absent is reserved for observers that explicitly tolerate missing dirs."""
    import notify_journal
    from notify_scope import SUPPORTED_TRANSPORTS
    dirs = {t + "_state": str(tmp_path / (t + "_state")) for t in SUPPORTED_TRANSPORTS}
    state, _ = notify_journal.scan_state(dirs, missing_ok=True)
    assert state == "absent"
    state, _ = notify_journal.scan_state(dirs)
    assert state == "unreadable"

"""Snapshot verification gate: the run lock is released while the online
backup copy and fenced child validation run, then reacquired and
identity-checked before publication proceeds. Any verification failure
forbids terminal writes."""
import fcntl
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import command_drain
import session_recovery
import run_stage_budget
import run_snapshot_gate
import run_derive
import run_command_modes
import local_backup
import maintenance
import notify_cards
import notify_card_maintenance
import notify_cmds
import notify_spool
import run_check
import snapshots
import writer_lock
from extract_testkit import _ledger, _message
from run_check_stage_testkit import _patch_run_check, _point_run_check_at


def _env(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(1, body="合成の経過記録")])
    monkeypatch.setattr(maintenance, "SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    updater = {"state": (False, 7)}
    monkeypatch.setattr(writer_lock, "updater_state", lambda: updater["state"])
    lock_path = str(tmp_path / "run.lock")
    _patch_run_check(monkeypatch, "LOCKFILE", lock_path)
    lock_fd = run_check.acquire_run_lock(lock_path)
    assert lock_fd is not None
    # Same point _main captures it: right after Ledger-open, run lock held.
    return db, updater, lock_fd, run_snapshot_gate._db_identity(db)


def _publish(db, tmp_path, lock_fd, state, baseline=None, context="default", deadline=None):
    snapshots._reset_status()
    with snapshots._publication_lock(maintenance.SNAPSHOT_DIR) as fence:
        assert fence is not None
        return snapshots._publish_snapshot_locked(
            str(tmp_path / "ledger.db"), maintenance.SNAPSHOT_DIR, fence,
            deadline=deadline,
            verification_context=(
                run_snapshot_gate._verification_context_factory(
                    db, lock_fd, state, baseline if baseline is not None
                    else run_snapshot_gate._db_identity(db))
                if context == "default" else context))


def _probe(tmp_path):
    return os.open(str(tmp_path / "run.lock"), os.O_RDONLY)


def _dest():
    return os.path.join(maintenance.SNAPSHOT_DIR, "ledger-snapshot.db")


def test_gate_releases_run_lock_during_copy_and_child_validation(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    probe = _probe(tmp_path)
    held = {}
    original = snapshots._valid_snapshot_candidate

    def validating(*args, **kwargs):
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held["during"] = True
        else:
            held["during"] = False
            fcntl.flock(probe, fcntl.LOCK_UN)
        return original(*args, **kwargs)

    copy_held = {}
    original_prepare = snapshots._prepare_in_child

    def copying(*args, **kwargs):
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            copy_held["during"] = True
        else:
            copy_held["during"] = False
            fcntl.flock(probe, fcntl.LOCK_UN)
        return original_prepare(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_prepare_in_child", copying)
    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    assert _publish(db, tmp_path, lock_fd, state, baseline,
                    deadline=time.monotonic() + 300) is not None
    assert copy_held["during"] is False                  # run.lock was free during the copy
    assert held["during"] is False                       # run.lock was free in the window
    assert {key: state[key] for key in ("allowed", "attempted")} == {"allowed": True, "attempted": True}
    assert "reason" not in state and state["verify_window_s"] >= 0 and state["reacquire_s"] >= 0
    with pytest.raises(BlockingIOError):                 # and held again afterwards
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.close(probe)
    os.close(lock_fd)
    db.close()


def test_gate_updater_during_window_is_a_gate_failure(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    original = snapshots._valid_snapshot_candidate

    def validating(*args, **kwargs):
        updater["state"] = (True, 7)                     # update marker appeared
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified) as caught:
        _publish(db, tmp_path, lock_fd, state, baseline)
    # snapshot-origin reacquire loss is funnelled to the no-write gate;
    # the RunLockLost cause (held: an updater won) is preserved.
    assert isinstance(caught.value.__cause__, writer_lock.RunLockLost) \
        or isinstance(caught.value.__context__, writer_lock.RunLockLost)
    assert {key: state[key] for key in ("allowed", "attempted", "reason")} == {
        "allowed": False, "attempted": True, "reason": "run_lock_held"}
    assert not os.path.exists(_dest())                   # never published
    os.close(lock_fd)
    db.close()


def test_gate_reacquire_timeout_is_a_gate_failure(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    probe = _probe(tmp_path)
    monkeypatch.setattr(writer_lock, "RUN_LOCK_REACQUIRE_S", 0.05)
    original = snapshots._valid_snapshot_candidate

    def validating(*args, **kwargs):
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another writer holds it
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified) as caught:
        _publish(db, tmp_path, lock_fd, state, baseline)
    lost = caught.value.__cause__ or caught.value.__context__
    assert isinstance(lost, writer_lock.RunLockLost) and lost.held is False
    assert state["allowed"] is False and state["reason"] == "run_lock_timeout"
    # the bounded wait itself is what the result reports: at least the 0.05 s bound
    assert state["reacquire_s"] >= 0.05 and state["verify_window_s"] >= 0
    assert not os.path.exists(_dest())
    fcntl.flock(probe, fcntl.LOCK_UN)
    os.close(probe)
    os.close(lock_fd)
    db.close()


def test_gate_reacquire_timeout_with_an_update_reports_updated(tmp_path, monkeypatch):
    """The bounded wait expires while an updater also ran: the fixed
    reason tells this apart from a plain lock-contention timeout."""
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    probe = _probe(tmp_path)
    monkeypatch.setattr(writer_lock, "RUN_LOCK_REACQUIRE_S", 0.05)
    original = snapshots._valid_snapshot_candidate

    def validating(*args, **kwargs):
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the updater holds it
        updater["state"] = (False, 8)                      # and moved the code stamp
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified):
        _publish(db, tmp_path, lock_fd, state, baseline)
    assert state["allowed"] is False and state["reason"] == "run_lock_timeout_updated"
    assert not os.path.exists(_dest())
    fcntl.flock(probe, fcntl.LOCK_UN)
    os.close(probe)
    os.close(lock_fd)
    db.close()


def test_gate_failing_clock_still_reacquires_and_keeps_the_failure(tmp_path, monkeypatch):
    """The window seconds are diagnostics only: a clock that raises inside
    the gate drops them, the reacquire still runs and its loss still
    forbids writes with the fixed reason."""
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    probe = _probe(tmp_path)
    monkeypatch.setattr(writer_lock, "RUN_LOCK_REACQUIRE_S", 0.05)
    original = snapshots._valid_snapshot_candidate

    def validating(*args, **kwargs):
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another writer holds it
        return original(*args, **kwargs)

    def broken_clock():
        raise OSError("synthetic clock failure")

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    monkeypatch.setattr(run_snapshot_gate, "time", SimpleNamespace(monotonic=broken_clock))
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified) as caught:
        _publish(db, tmp_path, lock_fd, state, baseline)
    lost = caught.value.__cause__ or caught.value.__context__
    assert isinstance(lost, writer_lock.RunLockLost) and lost.held is False
    assert state == {"allowed": False, "attempted": True, "reason": "run_lock_timeout"}
    assert not os.path.exists(_dest())
    fcntl.flock(probe, fcntl.LOCK_UN)
    os.close(probe)
    os.close(lock_fd)
    db.close()


def test_gate_db_swap_during_window_fails_no_write(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    original = snapshots._valid_snapshot_candidate
    db_path = str(tmp_path / "ledger.db")

    def validating(*args, **kwargs):
        os.replace(db_path, db_path + ".stale")          # restore-style inode swap
        open(db_path, "wb").close()
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified):
        _publish(db, tmp_path, lock_fd, state, baseline)
    assert state["allowed"] is False and state["reason"] == "identity_mismatch"
    assert not os.path.exists(_dest())
    os.close(lock_fd)
    db.close()


def test_gate_db_swapped_before_entry_fails_while_lock_held(tmp_path, monkeypatch):
    """The baseline is a Ledger-open point: an old connection on a
    swapped-out file must be caught BEFORE the lock is ever released."""
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    db_path = str(tmp_path / "ledger.db")
    os.replace(db_path, db_path + ".stale")              # old connection stays open
    open(db_path, "wb").close()                          # new file at the source path
    probe = _probe(tmp_path)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified):
        _publish(db, tmp_path, lock_fd, state, baseline)
    # the raised gate error forbids writes by itself; 'attempted' only
    # marks a window where the lock was actually released.
    assert state == {"allowed": False, "attempted": False, "reason": "precheck_identity_mismatch"}
    with pytest.raises(BlockingIOError):                 # the run lock was never released
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert not os.path.exists(_dest())
    os.close(probe)
    os.close(lock_fd)
    db.close()


def test_gate_run_lock_path_swap_during_window_fails(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    original = snapshots._valid_snapshot_candidate
    lock_path = str(tmp_path / "run.lock")

    def validating(*args, **kwargs):
        os.replace(lock_path, lock_path + ".stale")      # fd/path binding broken
        open(lock_path, "wb").close()
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified):
        _publish(db, tmp_path, lock_fd, state, baseline)
    assert state["allowed"] is False and state["reason"] == "identity_mismatch"
    assert not os.path.exists(_dest())
    os.close(lock_fd)
    db.close()


def test_gate_validator_error_with_reacquire_keeps_original(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    probe = _probe(tmp_path)

    def validating(*args, **kwargs):
        raise ValueError("synthetic validator crash")

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    with pytest.raises(ValueError):                      # the original error propagates
        _publish(db, tmp_path, lock_fd, state, baseline)
    assert state["allowed"] is True                      # reacquire + identity did pass
    with pytest.raises(BlockingIOError):
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.close(probe)
    os.close(lock_fd)
    db.close()


def test_gate_validator_error_with_failed_reacquire_chains_both(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}

    def validating(*args, **kwargs):
        updater["state"] = (True, 7)
        raise ValueError("synthetic validator crash")

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified) as caught:
        _publish(db, tmp_path, lock_fd, state, baseline)
    error = caught.value
    assert isinstance(error.__cause__, ValueError)       # in-flight exception kept
    assert isinstance(error.__context__, writer_lock.RunLockLost)
    assert state["allowed"] is False and state["reason"] == "run_lock_held"
    os.close(lock_fd)
    db.close()


def test_gate_control_exception_is_not_normalized(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}

    def validating(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    with pytest.raises(KeyboardInterrupt):
        _publish(db, tmp_path, lock_fd, state, baseline)
    os.close(lock_fd)
    db.close()


@pytest.mark.parametrize("control", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("losing", ["updater", "held"])
def test_gate_control_exception_survives_reacquire_failure(
        tmp_path, monkeypatch, control, losing):
    """A validator KI/SystemExit stays the propagated object even when the
    reacquire fails — the RunLockLost rides as its cause, allowed stays
    False, and the same instance (not a normalized gate error) surfaces."""
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    sentinel = control()
    probe = _probe(tmp_path) if losing == "held" else None
    if losing == "held":
        monkeypatch.setattr(writer_lock, "RUN_LOCK_REACQUIRE_S", 0.05)

    def validating(*args, **kwargs):
        if losing == "updater":
            updater["state"] = (True, 7)                 # RunLockLost(held=True)
        else:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held=False path
        raise sentinel

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    with pytest.raises(control) as caught:
        _publish(db, tmp_path, lock_fd, state, baseline)
    assert caught.value is sentinel                     # same object propagates
    lost = caught.value.__cause__
    assert isinstance(lost, writer_lock.RunLockLost)
    assert lost.held is (losing == "updater")
    assert state["allowed"] is False
    assert not os.path.exists(_dest())
    if probe is not None:
        fcntl.flock(probe, fcntl.LOCK_UN)
        os.close(probe)
    os.close(lock_fd)
    db.close()


@pytest.mark.parametrize("control", [KeyboardInterrupt, SystemExit])
def test_gate_control_exception_survives_identity_mismatch(
        tmp_path, monkeypatch, control):
    """Reacquire succeeds but the DB identity check fails while a control
    exception is in flight: the control exception still propagates and the
    gate failure is kept as its cause."""
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    sentinel = control()
    db_path = str(tmp_path / "ledger.db")

    def validating(*args, **kwargs):
        os.replace(db_path, db_path + ".stale")          # inode swap post-copy
        open(db_path, "wb").close()
        raise sentinel

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    with pytest.raises(control) as caught:
        _publish(db, tmp_path, lock_fd, state, baseline)
    assert caught.value is sentinel
    assert isinstance(caught.value.__cause__, run_snapshot_gate._SnapshotGateUnverified)
    assert state["allowed"] is False
    assert not os.path.exists(_dest())
    os.close(lock_fd)
    db.close()


def test_gate_non_finite_deadline_is_rejected_without_unlock(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    gate = run_snapshot_gate._verification_context_factory(
        db, lock_fd, state, baseline)(deadline=float("inf"))
    probe = _probe(tmp_path)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified):
        with gate:
            pass
    assert state == {"allowed": False, "attempted": True, "reason": "deadline_unbounded"}
    with pytest.raises(BlockingIOError):                 # never released
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.close(probe)
    os.close(lock_fd)
    db.close()


def test_gate_broken_publication_fence_fails_no_write(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    original = snapshots._valid_snapshot_candidate
    lock_path = os.path.join(maintenance.SNAPSHOT_DIR, ".snapshot.lock")

    def validating(*args, **kwargs):
        os.chmod(lock_path, 0o640)                       # fence identity broken
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified):
        _publish(db, tmp_path, lock_fd, state, baseline)
    assert state["allowed"] is False and state["reason"] == "fence_unverified"
    assert not os.path.exists(_dest())
    os.close(lock_fd)
    db.close()


def test_gate_validator_false_keeps_the_normal_failure_path(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", lambda *a, **kw: False)
    assert _publish(db, tmp_path, lock_fd, state, baseline) is None
    assert snapshots.last_failure()["reason"] == "validator_false"
    # Reacquire and identity checks passed — ordinary validation failure
    # keeps the existing partial-run processing (writes allowed).
    assert state["allowed"] is True
    os.close(lock_fd)
    db.close()


def test_gate_verify_in_budget_but_publish_after_deadline_stays_unpublished(
        tmp_path, monkeypatch):
    """verified is sampled inside the unlock scope while still in budget;
    the clock only expires after reacquire, at the publication fence —
    the run must stop at publish_deadline with no rename."""
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    clock = [time.monotonic()]
    monkeypatch.setattr(snapshots, "monotonic", lambda: clock[0])
    outer_deadline = clock[0] + 240       # leaves the verify window its budget

    def context_factory(*, deadline):
        gate = run_snapshot_gate._verification_context_factory(
            db, lock_fd, state, baseline)(deadline=deadline)
        confirm = gate.confirm_fence

        def confirm_then_expire(fd, dest_dir):
            # The unlock window, reacquire and identity checks all ran
            # in-budget; only the post-window publication sees expiry.
            clock[0] = outer_deadline + 1
            return confirm(fd, dest_dir)

        gate.confirm_fence = confirm_then_expire
        return gate

    with snapshots._publication_lock(maintenance.SNAPSHOT_DIR) as fence:
        assert snapshots._publish_snapshot_locked(
            str(tmp_path / "ledger.db"), maintenance.SNAPSHOT_DIR, fence,
            deadline=outer_deadline,
            verification_context=context_factory) is None
    assert snapshots.last_failure()["reason"] == "publish_deadline"
    assert state["allowed"] is True                      # gate itself passed
    assert not os.path.exists(_dest())
    os.close(lock_fd)
    db.close()


def test_gate_without_deadline_keeps_the_lock_held(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    state = {"allowed": False, "attempted": False}
    gate = run_snapshot_gate._verification_context_factory(
        db, lock_fd, state, baseline)(deadline=None)
    probe = _probe(tmp_path)
    with gate:
        with pytest.raises(BlockingIOError):             # never released
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert state["allowed"] is True
    os.close(probe)
    os.close(lock_fd)
    db.close()


def test_publish_without_verification_context_keeps_legacy_behaviour(
        tmp_path, monkeypatch):
    """Callers that pass no factory keep the held-lock publish path."""
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    probe = _probe(tmp_path)
    held = {}
    original = snapshots._valid_snapshot_candidate

    def validating(*args, **kwargs):
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held["during"] = True
        else:
            held["during"] = False
            fcntl.flock(probe, fcntl.LOCK_UN)
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    assert _publish(db, tmp_path, lock_fd, {"allowed": False, "attempted": False},
                    context=None) is not None
    assert held["during"] is True                        # run.lock stayed held
    os.close(probe)
    os.close(lock_fd)
    db.close()


def test_verify_window_reserves_the_reacquire_tail(tmp_path, monkeypatch):
    """The publish deadline no longer lets validation consume the whole
    window: verify is capped at deadline - SNAPSHOT_GATE_RESERVE_S and the
    gate's reacquire bound is the publish deadline itself, so the
    reacquire wait and publication always fit. A verify window bound to
    the deadline ended runs as run_lock_timeout — which forbids the
    terminal health write every tick."""
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    seen = {}

    def context_factory(*, deadline):
        seen["gate_deadline"] = deadline
        return run_snapshot_gate._verification_context_factory(
            db, lock_fd, {"allowed": False, "attempted": False},
            baseline)(deadline=deadline)

    original = snapshots._valid_snapshot_candidate

    def validating(path, **kwargs):
        seen["verify_deadline"] = kwargs["deadline"]
        return original(path, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    snapshots._reset_status()
    # Tight enough that the uncapped size budget would reach the deadline;
    # the gate reservation must bind instead — yet still positive so the
    # fast-fail before unlock does not skip the window entirely.
    outer = time.monotonic() + snapshots.SNAPSHOT_GATE_RESERVE_S + 20
    with snapshots._publication_lock(maintenance.SNAPSHOT_DIR) as fence:
        dest = snapshots._publish_snapshot_locked(
            str(tmp_path / "ledger.db"), maintenance.SNAPSHOT_DIR, fence,
            deadline=outer, verification_context=context_factory)
    assert dest is not None
    assert seen["gate_deadline"] == outer
    assert seen["verify_deadline"] == outer - snapshots.SNAPSHOT_GATE_RESERVE_S
    os.close(lock_fd)
    db.close()


def _finish_env(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _env(tmp_path, monkeypatch)
    _patch_run_check(monkeypatch, "DB", str(tmp_path / "ledger.db"))
    # The gate path refuses the copy when less than SNAPSHOT_MIN_WINDOW_GATE_S
    # (currently 450s) remains before the watchdog exit — keep a margin above it.
    monkeypatch.setattr(run_check, "_WATCHDOG_EXIT_AT",
                        time.monotonic() + snapshots.SNAPSHOT_MIN_WINDOW_GATE_S + 150)
    monkeypatch.setattr(notify_cmds, "drain_int_commands", lambda *a, **kw: 0)
    monkeypatch.setattr(notify_spool, "publish_flags", lambda *a, **kw: None)
    monkeypatch.setattr(notify_spool, "publish_restore_holds", lambda *a, **kw: None)
    return db, updater, lock_fd, baseline


def test_finish_run_gate_failure_forbids_the_partial_correction(
        tmp_path, monkeypatch):
    """A transport exit that fails with a non-lock error (e.g. flock
    OSError) must not reach the generic except's finish_run write."""
    db, updater, lock_fd, baseline = _finish_env(tmp_path, monkeypatch)
    monkeypatch.setattr(notify_cards, "snapshot_dirty", lambda *a: False)
    recorded = []
    original_record = db.finish_run

    def record(*args, **kwargs):
        recorded.append(args[1] if len(args) > 1 else kwargs.get("status"))
        return original_record(*args, **kwargs)

    monkeypatch.setattr(db, "finish_run", record)

    class BrokenTransport:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            raise OSError("synthetic flock failure")

    monkeypatch.setattr(writer_lock, "unlocked_transport", lambda *a, **kw: BrokenTransport())
    result = {"notify": {}, "errors": [], "incomplete": []}
    run_id = db.begin_run(None)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified) as caught:
        run_check._finish_run(db, {}, result, run_id, deadline=time.monotonic() + 60,
                              run_lock_fd=lock_fd, db_baseline=baseline)
    assert isinstance(caught.value.__cause__, OSError)
    assert recorded == ["ok"]          # only the pre-publish record; no correction
    assert result["snapshot_gate"]["reason"] == "reacquire_error"
    os.close(lock_fd)
    db.close()


def test_finish_run_gate_failure_keeps_the_dirty_flag(tmp_path, monkeypatch):
    """Reacquire loss leaves the snapshot-dirty generation set so the
    next run republishes — no CAS clear, no published copy."""
    db, updater, lock_fd, baseline = _finish_env(tmp_path, monkeypatch)
    monkeypatch.setattr(notify_cards, "snapshot_dirty", lambda *a: True)
    cleared = []
    monkeypatch.setattr(notify_cards, "clear_snapshot_dirty",
                        lambda *a, **kw: cleared.append(1))
    monkeypatch.setattr(writer_lock, "RUN_LOCK_REACQUIRE_S", 0.05)
    probe = _probe(tmp_path)
    original = snapshots._valid_snapshot_candidate

    def validating(*args, **kwargs):
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # other writer wins
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    result = {"notify": {}, "errors": [], "incomplete": []}
    run_id = db.begin_run(None)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified):
        run_check._finish_run(db, {}, result, run_id, deadline=time.monotonic() + 60,
                              run_lock_fd=lock_fd, db_baseline=baseline)
    assert cleared == []
    assert not os.path.exists(_dest())
    gate = result["snapshot_gate"]
    assert gate["reason"] == "run_lock_timeout" and set(gate) == {
        "reason", "verify_window_s", "reacquire_s"}
    fcntl.flock(probe, fcntl.LOCK_UN)
    os.close(probe)
    os.close(lock_fd)
    db.close()


def test_finish_run_gate_reacquire_with_mid_publish_dirty_mark_keeps_generation(
        tmp_path, monkeypatch):
    """Real interleaving: while the gate window has run.lock released, a
    second connection takes it, marks the snapshot dirty and commits.
    After reacquire the publish succeeds, and the stale-generation CAS
    clear must leave the newer mark — the next run republishes."""
    db, updater, lock_fd, baseline = _finish_env(tmp_path, monkeypatch)
    db_path = str(tmp_path / "ledger.db")
    lock_path = str(tmp_path / "run.lock")
    notify_cards.mark_snapshot_dirty(db.db)
    db.db.commit()
    assert notify_cards.snapshot_dirty(db) == 1
    original = snapshots._valid_snapshot_candidate

    def validating(*args, **kwargs):
        other = os.open(lock_path, os.O_RDONLY)
        # Non-vacuous: this flock only succeeds because the gate released
        # the run lock for the validation window.
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with closing(sqlite3.connect(db_path, timeout=10)) as other_db:
                notify_cards.mark_snapshot_dirty(other_db)
                other_db.commit()                    # generation 1 -> 2
        finally:
            fcntl.flock(other, fcntl.LOCK_UN)
            os.close(other)
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    result = {"notify": {}, "errors": [], "incomplete": []}
    run_id = db.begin_run(None)
    assert run_check._finish_run(db, {}, result, run_id,
                                 deadline=time.monotonic() + 120,
                                 run_lock_fd=lock_fd,
                                 db_baseline=baseline) == "ok"
    assert os.path.exists(_dest())                     # publish went through
    # clear_snapshot_dirty ran for real with the pre-publish generation;
    # the mid-publish mark bumped it, so the CAS clear was a no-op.
    assert notify_cards.snapshot_dirty(db) == 2
    os.close(lock_fd)
    db.close()


def test_finish_run_raises_gate_error_when_writes_left_forbidden(tmp_path, monkeypatch):
    db, updater, lock_fd, baseline = _finish_env(tmp_path, monkeypatch)
    monkeypatch.setattr(notify_cards, "snapshot_dirty", lambda *a: False)
    opened = []

    def stalled(*a, **kw):
        gate = kw["verification_context"](deadline=time.monotonic() + 30)
        gate.__enter__()                      # engaged, never exited
        opened.append(gate)
        return "unchanged"

    monkeypatch.setattr(maintenance, "refresh_snapshot", stalled)
    result = {"notify": {}, "errors": [], "incomplete": []}
    run_id = db.begin_run(None)
    with pytest.raises(run_snapshot_gate._SnapshotGateUnverified):
        run_check._finish_run(db, {}, result, run_id, deadline=time.monotonic() + 60,
                              run_lock_fd=lock_fd, db_baseline=baseline)
    opened[0]._transport.__exit__(None, None, None)      # reacquire for cleanup
    os.close(lock_fd)
    db.close()


@pytest.mark.parametrize(("state", "dirty"), [
    ("unchanged", 0), ("deferred", 0), ("deferred", 3)])
def test_finish_run_unchanged_without_gate_engagement(tmp_path, monkeypatch, state, dirty):
    db, updater, lock_fd, baseline = _finish_env(tmp_path, monkeypatch)
    monkeypatch.setattr(notify_cards, "snapshot_dirty", lambda *a: dirty)
    cleared = []
    monkeypatch.setattr(notify_cards, "clear_snapshot_dirty",
                        lambda *a, **kw: cleared.append(a))
    # 'unchanged'/'deferred' never reach the publisher, so the gate stays
    # unrun and _finish_run must not treat the idle flag as a gate failure;
    # a deferred background mark stays set for the next publish.
    refresh_kw = []
    monkeypatch.setattr(maintenance, "refresh_snapshot",
                        lambda *a, **kw: refresh_kw.append(kw) or state)
    result = {"notify": {}, "errors": [], "incomplete": []}
    run_id = db.begin_run(None)
    assert run_check._finish_run(db, {}, result, run_id,
                                 deadline=time.monotonic() + 60,
                                 run_lock_fd=lock_fd, db_baseline=baseline) == "ok"
    assert result["snapshot_state"] == state and result["snapshot"] is True
    assert not result["errors"]
    assert cleared == [] and refresh_kw[0]["dirty"] is bool(dirty)
    assert "force" not in refresh_kw[0]
    os.close(lock_fd)
    db.close()


def test_released_reserve_holds_a_mid_run_urgent_publish_for_the_next_tick(
        tmp_path, monkeypatch):
    """A run that gave its publish reserve to derive never publishes in its
    finish, even when an urgent key moves meanwhile; the marker and dirty
    flag stay, so the next run keeps the reserve and publishes."""
    db, updater, lock_fd, baseline = _finish_env(tmp_path, monkeypatch)
    path = str(tmp_path / "ledger.db")
    assert maintenance.refresh_snapshot(path) == "published"
    marker = open(maintenance._snapshot_sig_path()).read()
    # above SNAPSHOT_MIN_WINDOW_GATE_S so a doubly-broken reserve release
    # still reaches the publish stub instead of deferring at the window gate
    deadline = time.monotonic() + 600
    result = {"notify": {}, "errors": [], "incomplete": []}
    assert run_derive._optional_work_deadline(db, result, deadline) == pytest.approx(
        deadline - snapshots.SNAPSHOT_WORK_TAIL_S)
    assert result["snapshot_reserve"] == "released"
    with db.db:                                    # a human operation lands mid-run
        db.db.execute("INSERT INTO command_receipts VALUES('c1','h',1,NULL,'applied','{}',?)",
                      (time.time(),))
    monkeypatch.setattr(notify_cards, "snapshot_dirty", lambda *a: 3)
    cleared = []
    monkeypatch.setattr(notify_cards, "clear_snapshot_dirty", lambda *a: cleared.append(a))
    monkeypatch.setattr(maintenance, "publish_snapshot",
                        lambda *a, **kw: pytest.fail("published without a reserve"))
    run_id = db.begin_run(None)
    assert run_check._finish_run(db, {}, result, run_id, deadline=deadline,
                                 run_lock_fd=lock_fd, db_baseline=baseline) == "ok"
    assert result["snapshot_state"] == "deferred" and not result["errors"]
    assert cleared == [] and open(maintenance._snapshot_sig_path()).read() == marker
    following = {"errors": []}
    assert run_derive._optional_work_deadline(db, following, deadline) == pytest.approx(
        run_derive._snapshot_work_deadline(db, deadline))
    assert following["snapshot_reserve"] == "kept"
    os.close(lock_fd)
    db.close()


def test_reserve_too_short_for_a_gated_publish_goes_to_derive(tmp_path, monkeypatch):
    """A kept reserve the finish could never start a gated publish in (the
    finish deadline leaves less than SNAPSHOT_MIN_WINDOW_GATE_S after the
    work deadline) is released to derive; with room for it, it is kept."""
    db, updater, lock_fd, baseline = _finish_env(tmp_path, monkeypatch)
    path = str(tmp_path / "ledger.db")
    assert maintenance.refresh_snapshot(path) == "published"
    with db.db:                                    # an urgent change: the publish is wanted
        db.db.execute("INSERT INTO command_receipts VALUES('c1','h',1,NULL,'applied','{}',?)",
                      (time.time(),))
    deadline = time.monotonic() + 600
    work_deadline = run_derive._snapshot_work_deadline(db, deadline)
    short = {"errors": []}
    assert run_derive._optional_work_deadline(
        db, short, deadline, work_deadline + snapshots.SNAPSHOT_MIN_WINDOW_GATE_S - 1
    ) == pytest.approx(deadline - snapshots.SNAPSHOT_WORK_TAIL_S)
    assert short["snapshot_reserve"] == "released"
    assert short["snapshot_reserve_reason"] == "window_short"
    room = {"errors": []}
    assert run_derive._optional_work_deadline(
        db, room, deadline, work_deadline + snapshots.SNAPSHOT_MIN_WINDOW_GATE_S
    ) == pytest.approx(work_deadline)
    assert room["snapshot_reserve"] == "kept" and "snapshot_reserve_reason" not in room
    os.close(lock_fd)
    db.close()


def test_window_short_release_still_publishes_when_the_run_ends_early(tmp_path, monkeypatch):
    """A reserve released only because it was too short for a gated publish
    gives derive its time, but the finish still runs the real window gate: a
    run that ends early, with the window left, publishes."""
    db, updater, lock_fd, baseline = _finish_env(tmp_path, monkeypatch)
    path = str(tmp_path / "ledger.db")
    assert maintenance.refresh_snapshot(path) == "published"
    with db.db:                                    # an urgent change: the publish is wanted
        db.db.execute("INSERT INTO command_receipts VALUES('c1','h',1,NULL,'applied','{}',?)",
                      (time.time(),))
    monkeypatch.setattr(notify_cards, "snapshot_dirty", lambda *a: 3)
    cleared = []
    monkeypatch.setattr(notify_cards, "clear_snapshot_dirty", lambda *a: cleared.append(a))
    result = {"notify": {}, "errors": [], "incomplete": [],
              "snapshot_reserve": "released", "snapshot_reserve_reason": "window_short"}
    run_id = db.begin_run(None)
    assert run_check._finish_run(db, {}, result, run_id, deadline=time.monotonic() + 600,
                                 run_lock_fd=lock_fd, db_baseline=baseline) == "ok"
    assert result["snapshot_state"] == "published" and not result["errors"]
    assert len(cleared) == 1
    os.close(lock_fd)
    db.close()


def test_main_gate_failure_writes_nothing_terminal(tmp_path, monkeypatch, capsys):
    """Through _main: an updater win during the snapshot window forbids
    every correction — no finish_run rewrite, health, outbox, marker,
    dirty-CAS or snapshot rename."""
    data = _point_run_check_at(tmp_path, monkeypatch)
    monkeypatch.setattr(run_check, "_config", lambda: {})
    monkeypatch.setattr(run_check, "_semantic_enabled", lambda *args: False)
    monkeypatch.setattr(run_check, "_code_changed", lambda *args: False)
    monkeypatch.setattr(run_check, "MCSAdapter",
                        lambda **kwargs: SimpleNamespace(set_deadline=lambda deadline: None))
    later = Mock()
    for name in ("_run_jobs", "stage_derive", "_deliver", "_run_semantic",
                 "_run_metadata_shadow", "_housekeeping"):
        _patch_run_check(monkeypatch, name, later)
    monkeypatch.setattr(session_recovery, "with_relogin", later)
    monkeypatch.setattr(run_check, "_stage_fetch", lambda *a: None)
    monkeypatch.setattr(notify_cmds, "drain_int_commands", lambda *a, **k: None)
    monkeypatch.setattr(notify_spool, "publish_flags", lambda *a, **k: None)
    monkeypatch.setattr(maintenance, "SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    monkeypatch.setattr(local_backup, "backup_overdue", lambda: False)
    cleared = []
    monkeypatch.setattr(notify_cards, "clear_snapshot_dirty",
                        lambda *a, **kw: cleared.append(1))
    updater = {"state": (False, 7)}
    monkeypatch.setattr(writer_lock, "updater_state", lambda: updater["state"])
    recorded = []
    original_record = run_check.Ledger.finish_run

    def record(self, run_id, status, *args, **kwargs):
        recorded.append(status)
        return original_record(self, run_id, status, *args, **kwargs)

    monkeypatch.setattr(run_check.Ledger, "finish_run", record)
    original = snapshots._valid_snapshot_candidate

    def validating(*args, **kwargs):
        updater["state"] = (True, 7)                     # updater wins mid-window
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    # faulthandler has no fileno under capture — set the watchdog
    # deadline directly so _hard_deadline() stays finite.
    monkeypatch.setattr(run_check, "_WATCHDOG_EXIT_AT",
                        time.monotonic() + snapshots.SNAPSHOT_MIN_WINDOW_GATE_S + 150)
    # Pre-seed the snapshot reuse marker: a failed publish must leave its
    # bytes untouched (it is only rewritten after a successful publish).
    sig_path = maintenance._snapshot_sig_path()
    os.makedirs(os.path.dirname(sig_path), exist_ok=True)
    with open(sig_path, "wb") as marker:
        marker.write(b"synthetic-sig-marker")
    monkeypatch.setattr(sys, "argv", ["run_check", "--no-notify"])
    assert run_check._main() == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert "snapshot_gate_unverified" in out["errors"]
    assert out["snapshot_gate"]["reason"] == "run_lock_held"
    assert len(recorded) == 1                            # pre-publish record only
    assert cleared == []                                 # dirty CAS never ran
    assert not (data / "health.json").exists()           # no health write
    assert not (data / run_check.UPDATE_MARKER_NAME).exists()
    with open(sig_path, "rb") as marker:
        assert marker.read() == b"synthetic-sig-marker"  # reuse marker untouched
    assert not os.path.exists(_dest())                   # no rename
    with closing(sqlite3.connect(data / "ledger.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM notify_outbox").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM runs").fetchone()[0] == recorded[0]


@pytest.mark.parametrize('update_during_copy', [False, True])
def test_commands_copy_allows_writer_and_rechecks_before_publication(tmp_path, monkeypatch, update_during_copy):
    db, updater, fd, _ = _finish_env(tmp_path, monkeypatch)
    monkeypatch.setattr(run_command_modes, 'HOME', str(tmp_path))
    monkeypatch.setattr(run_command_modes, 'load_config', lambda *a: {})
    monkeypatch.setattr(run_command_modes, '_spawn_snapshot_publish', lambda: True)
    monkeypatch.setattr(command_drain, 'drain_commands', lambda *a, **kw: None)
    monkeypatch.setattr(notify_spool, 'recover', lambda *a, **kw: None)
    monkeypatch.setattr(notify_card_maintenance, 'gc', lambda *a, **kw: None)
    monkeypatch.setattr(writer_lock, 'wait_run_lock', lambda path, **kw: writer_lock.acquire_run_lock(path))
    assert maintenance.refresh_snapshot(run_check.DB) == 'published'
    with db.db:
        notify_cards.mark_snapshot_dirty(db.db)
    # A minute of the commands worker's fixed budget was spent waiting for run.lock.
    deadline = time.monotonic() + run_stage_budget.RUN_DEADLINE_S - 60
    assert run_command_modes._commands_only(fd, deadline, run_check._CODE_STAMP) == 0
    assert notify_cards.snapshot_dirty(db) == 1  # background dirtiness survived the interval
    with db.db:
        db.db.execute("INSERT INTO command_receipts VALUES('urgent','h',1,NULL,'applied','{}',?)",
                      (time.time(),))
    fd = run_check.acquire_run_lock(run_check.LOCKFILE)
    assert fd is not None
    prepare = snapshots._prepare_in_child
    copied = []

    def interleaved(db_path, tmp, copy_deadline, fence_fd, state):
        assert deadline < copy_deadline <= (
            time.monotonic() + run_command_modes.SNAPSHOT_PUBLISH_WINDOW_S - snapshots.SNAPSHOT_GATE_RESERVE_S)
        competing_fd = writer_lock.acquire_run_lock(run_check.LOCKFILE)
        assert competing_fd is not None
        try:
            notify_cards.mark_snapshot_dirty(db.db)
            db.db.commit()
            if update_during_copy:
                updater['state'] = (True, 8)
            copied.append(True)
        finally:
            os.close(competing_fd)
        return prepare(db_path, tmp, copy_deadline, fence_fd, state)

    monkeypatch.setattr(snapshots, '_prepare_in_child', interleaved)
    try:
        code = run_command_modes._snapshot_only(
            fd, time.monotonic() + run_command_modes.SNAPSHOT_PUBLISH_WINDOW_S)
        assert copied == [True]
        assert code == int(update_during_copy)
        with closing(sqlite3.connect(_dest())) as published:
            assert published.execute("SELECT COUNT(*) FROM command_receipts WHERE command_id='urgent'").fetchone()[0] \
                == int(not update_during_copy)
        assert notify_cards.snapshot_dirty(db) == 2
    finally:
        db.close()


def _commands_env(tmp_path, monkeypatch):
    """Commands worker past the publish interval: a published copy exists and
    SNAPSHOT_MIN_INTERVAL_S no longer holds anything back."""
    db, updater, fd, _ = _finish_env(tmp_path, monkeypatch)
    monkeypatch.setattr(run_command_modes, 'HOME', str(tmp_path))
    monkeypatch.setattr(run_command_modes, 'load_config', lambda *a: {})
    monkeypatch.setattr(run_command_modes, '_spawn_snapshot_publish', lambda: True)
    monkeypatch.setattr(command_drain, 'drain_commands', lambda *a, **kw: None)
    monkeypatch.setattr(notify_spool, 'recover', lambda *a, **kw: None)
    monkeypatch.setattr(notify_card_maintenance, 'gc', lambda *a, **kw: None)
    monkeypatch.setattr(writer_lock, 'wait_run_lock', lambda path, **kw: writer_lock.acquire_run_lock(path))
    assert maintenance.refresh_snapshot(run_check.DB) == 'published'
    monkeypatch.setattr(maintenance, 'SNAPSHOT_MIN_INTERVAL_S', 0)
    copies = []
    prepare = snapshots._prepare_in_child

    def counting(*args, **kwargs):
        copies.append(True)
        return prepare(*args, **kwargs)

    monkeypatch.setattr(snapshots, '_prepare_in_child', counting)
    return db, fd, copies


def _commands_run(fd, capsys, window=None):
    deadline = time.monotonic() + (run_stage_budget.RUN_DEADLINE_S - 60 if window is None else window)
    code = run_command_modes._commands_only(fd, deadline, run_check._CODE_STAMP)
    return code, json.loads(capsys.readouterr().out)


def _snapshot_run(fd, capsys, window=None):
    deadline = time.monotonic() + (run_command_modes.SNAPSHOT_PUBLISH_WINDOW_S if window is None else window)
    code = run_command_modes._snapshot_only(fd, deadline)
    return code, json.loads(capsys.readouterr().out)


def test_spawn_snapshot_publish_uses_current_log_helper(tmp_path, monkeypatch):
    import subprocess
    import sys
    import update_launch
    import run_log_install

    helper = str(tmp_path / "helper.py")
    data_dir = str(tmp_path / "data")
    monkeypatch.setattr(run_command_modes, "HOME", str(tmp_path))
    monkeypatch.setattr(run_log_install, "current_helper", lambda root, installed: helper)
    monkeypatch.setattr(update_launch, "launch_environment", lambda env, detached: {"SYNTHETIC": "1"})
    calls = []

    class FakePopen:
        def __init__(self, argv, **kwargs):
            calls.append((argv, kwargs))

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    assert run_command_modes._spawn_snapshot_publish() is True
    argv, kwargs = calls[0]
    assert argv[:6] == [sys.executable, "-I", helper, "exec", "--data-dir", data_dir]
    assert argv[6] == "--" and argv[-2:] == ["--json", "--snapshot-only"]
    assert kwargs["env"] == {"SYNTHETIC": "1"}
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["close_fds"] is True and kwargs["start_new_session"] is True


def test_interactive_commands_run_while_snapshot_copy_is_unlocked(tmp_path, monkeypatch, capsys):
    """A snapshot worker's copy releases the writer lock, so the next interactive pass is not blocked."""
    db, fd, copies = _commands_env(tmp_path, monkeypatch)
    command_results = []
    prepare = snapshots._prepare_in_child

    def copy_with_interactive_pass(db_path, tmp, copy_deadline, fence_fd, state):
        nested_fd = writer_lock.acquire_run_lock(run_check.LOCKFILE)
        assert nested_fd is not None
        capsys.readouterr()
        command_results.append(run_command_modes._commands_only(
            nested_fd, time.monotonic() + run_stage_budget.RUN_DEADLINE_S, run_check._CODE_STAMP))
        capsys.readouterr()                              # nested pass output is not the snapshot result
        return prepare(db_path, tmp, copy_deadline, fence_fd, state)

    monkeypatch.setattr(snapshots, '_prepare_in_child', copy_with_interactive_pass)
    try:
        with db.db:
            notify_cards.mark_snapshot_dirty(db.db)
            db.db.execute("INSERT INTO command_receipts VALUES('urgent','h',1,NULL,'applied','{}',?)",
                          (time.time(),))
        code, out = _snapshot_run(fd, capsys)
        assert code == 0 and out["snapshot_state"] == "published"
        assert command_results == [0]
        assert copies == [True]
    finally:
        db.close()


def test_commands_worker_spawns_independent_publish_without_copying(tmp_path, monkeypatch, capsys):
    """Interactive intake hands the long copy to the snapshot worker and does no copy itself."""
    db, fd, copies = _commands_env(tmp_path, monkeypatch)
    spawned = []
    monkeypatch.setattr(run_command_modes, '_spawn_snapshot_publish', lambda: spawned.append(True) or True)
    try:
        with db.db:
            notify_cards.mark_snapshot_dirty(db.db)
            db.db.execute("INSERT INTO command_receipts VALUES('urgent','h',1,NULL,'applied','{}',?)",
                          (time.time(),))
        code, out = _commands_run(fd, capsys)
        assert code == 0 and out["snapshot_state"] == "spawned"
        assert spawned == [True] and copies == []
        assert notify_cards.snapshot_dirty(db) == 1        # the snapshot worker owns the clear
    finally:
        db.close()


def test_snapshot_worker_background_dirty_mark_starts_no_gated_copy(tmp_path, monkeypatch, capsys):
    """A background dirty mark (appended rows, card redraw) within
    SNAPSHOT_MIN_INTERVAL_S of the last publish starts no copy: the commands
    worker never releases the run lock for it."""
    db, fd, copies = _commands_env(tmp_path, monkeypatch)
    monkeypatch.setattr(maintenance, 'SNAPSHOT_MIN_INTERVAL_S', 900)
    try:
        db.save_messages([_message(2, body="合成の追記")])
        with db.db:
            notify_cards.mark_snapshot_dirty(db.db)
        # enough window for the gate path: only the interval holds the copy back
        code, out = _snapshot_run(fd, capsys, window=snapshots.SNAPSHOT_MIN_WINDOW_GATE_S + 120)
        assert code == 0 and out["ok"] is True
        assert copies == []                                # no copy, no lock release
        assert out["snapshot_state"] == "deferred"
        assert notify_cards.snapshot_dirty(db) == 1        # kept for a later publish
    finally:
        db.close()


@pytest.mark.parametrize("dirty", [False, True])
def test_snapshot_worker_publishes_any_change_once_the_interval_passed(tmp_path, monkeypatch, capsys, dirty):
    """Once SNAPSHOT_MIN_INTERVAL_S has passed since the last publish, the
    commands worker publishes an appended-only change, with or without the
    dirty flag: a large ledger's tick has no window for its own publish."""
    db, fd, copies = _commands_env(tmp_path, monkeypatch)
    try:
        db.save_messages([_message(2, body="合成の追記")])
        if dirty:
            with db.db:
                notify_cards.mark_snapshot_dirty(db.db)
        code, out = _snapshot_run(fd, capsys)
        assert code == 0 and out["snapshot_state"] == "published"
        assert copies == [True]
        assert notify_cards.snapshot_dirty(db) == 0
    finally:
        db.close()


def test_snapshot_worker_without_a_change_or_flag_copies_nothing(tmp_path, monkeypatch, capsys):
    db, fd, copies = _commands_env(tmp_path, monkeypatch)
    try:
        code, out = _snapshot_run(fd, capsys)
        assert code == 0 and copies == []
        assert out.get("snapshot_state") in (None, "unchanged")
    finally:
        db.close()


def test_snapshot_worker_urgent_change_still_publishes_through_the_gate(tmp_path, monkeypatch, capsys):
    db, fd, copies = _commands_env(tmp_path, monkeypatch)
    try:
        with db.db:
            notify_cards.mark_snapshot_dirty(db.db)
            db.db.execute("INSERT INTO command_receipts VALUES('urgent','h',1,NULL,'applied','{}',?)",
                          (time.time(),))
        code, out = _snapshot_run(fd, capsys)
        assert code == 0 and out["snapshot_state"] == "published"
        assert copies == [True]
        with closing(sqlite3.connect(_dest())) as published:
            assert published.execute(
                "SELECT COUNT(*) FROM command_receipts WHERE command_id='urgent'").fetchone()[0] == 1
        assert notify_cards.snapshot_dirty(db) == 0
    finally:
        db.close()


def test_snapshot_worker_urgent_publish_losing_the_lock_to_a_tick_is_a_deferral(
        tmp_path, monkeypatch, capsys):
    """A tick holding the released lock past the bounded reacquire: no write,
    the dirty mark stays, the result is a deferral and not a failure."""
    db, fd, copies = _commands_env(tmp_path, monkeypatch)
    probe = _probe(tmp_path)
    monkeypatch.setattr(writer_lock, "RUN_LOCK_REACQUIRE_S", 0.05)
    original = snapshots._valid_snapshot_candidate

    def validating(*args, **kwargs):
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the tick holds it
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", validating)
    try:
        with db.db:
            notify_cards.mark_snapshot_dirty(db.db)
            db.db.execute("INSERT INTO command_receipts VALUES('urgent','h',1,NULL,'applied','{}',?)",
                          (time.time(),))
        before = os.stat(_dest()).st_ino
        code, out = _snapshot_run(fd, capsys)
        assert code == 0 and out["ok"] is True and out["errors"] == []
        assert out["snapshot_gate"]["reason"] == "run_lock_timeout"
        assert out["snapshot_deferred"] == "run_lock_contention"
        assert copies == [True]
        assert os.stat(_dest()).st_ino == before           # nothing published
        assert notify_cards.snapshot_dirty(db) == 1
    finally:
        fcntl.flock(probe, fcntl.LOCK_UN)
        os.close(probe)
        db.close()


def _age_published_marker(seconds):
    sig_path = maintenance._snapshot_sig_path()
    with open(sig_path) as marker:
        state = json.load(marker)
    state["published_at"] = time.time() - seconds
    with open(sig_path, "w") as marker:
        json.dump(state, marker)


@pytest.mark.parametrize("copy_state", ["missing", "stale"])
def test_snapshot_worker_publishes_a_background_mark_without_a_fresh_copy(
        tmp_path, monkeypatch, capsys, copy_state):
    """A tick that never reaches finish_snapshot must not leave readers on no
    copy or an hour-old one: the commands worker then publishes even a
    background mark through the gate."""
    db, fd, copies = _commands_env(tmp_path, monkeypatch)
    try:
        if copy_state == "missing":
            os.unlink(_dest())
        else:
            _age_published_marker(maintenance.SNAPSHOT_MAX_AGE_S + 1)
        with db.db:
            notify_cards.mark_snapshot_dirty(db.db)
        code, out = _snapshot_run(fd, capsys)
        assert code == 0 and out["snapshot_state"] == "published"
        assert copies == [True]
        assert os.path.isfile(_dest())
        assert notify_cards.snapshot_dirty(db) == 0
    finally:
        db.close()


def test_snapshot_worker_copy_failure_that_also_loses_the_lock_stays_an_error(
        tmp_path, monkeypatch, capsys):
    """A failed copy followed by a reacquire timeout is not plain contention:
    the run fails, reports the copy failure and writes nothing."""
    db, fd, copies = _commands_env(tmp_path, monkeypatch)
    probe = _probe(tmp_path)
    monkeypatch.setattr(writer_lock, "RUN_LOCK_REACQUIRE_S", 0.05)

    def failing_copy(*args, **kwargs):
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another run holds it
        snapshots._fail("copy_timeout")
        return False

    monkeypatch.setattr(snapshots, "_prepare_in_child", failing_copy)
    try:
        with db.db:
            notify_cards.mark_snapshot_dirty(db.db)
            db.db.execute("INSERT INTO command_receipts VALUES('urgent','h',1,NULL,'applied','{}',?)",
                          (time.time(),))
        before = os.stat(_dest()).st_ino
        code, out = _snapshot_run(fd, capsys)
        assert code == 1 and out["ok"] is False
        assert "snapshot_gate_unverified" in out["errors"]
        assert out["snapshot_gate"]["reason"] == "run_lock_timeout"
        assert out["snapshot_failure"]["reason"] == "copy_timeout"
        assert "snapshot_deferred" not in out
        assert os.stat(_dest()).st_ino == before           # nothing published
        assert notify_cards.snapshot_dirty(db) == 1
    finally:
        fcntl.flock(probe, fcntl.LOCK_UN)
        os.close(probe)
        db.close()


def _urgent_publish_losing_the_lock(tmp_path, monkeypatch, capsys, validating):
    """Run an urgent commands publish whose validation step is ``validating``
    while another run holds the released lock past the bounded reacquire."""
    db, fd, copies = _commands_env(tmp_path, monkeypatch)
    probe = _probe(tmp_path)
    monkeypatch.setattr(writer_lock, "RUN_LOCK_REACQUIRE_S", 0.05)
    original = snapshots._valid_snapshot_candidate

    def holding(*args, **kwargs):
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # another run holds it
        return validating(original, *args, **kwargs)

    monkeypatch.setattr(snapshots, "_valid_snapshot_candidate", holding)
    try:
        with db.db:
            notify_cards.mark_snapshot_dirty(db.db)
            db.db.execute("INSERT INTO command_receipts VALUES('urgent','h',1,NULL,'applied','{}',?)",
                          (time.time(),))
        before = os.stat(_dest()).st_ino
        code, out = _snapshot_run(fd, capsys)
        assert out["snapshot_gate"]["reason"] == "run_lock_timeout"
        assert copies == [True]
        assert os.stat(_dest()).st_ino == before           # nothing published
        assert notify_cards.snapshot_dirty(db) == 1
        return code, out
    finally:
        fcntl.flock(probe, fcntl.LOCK_UN)
        os.close(probe)
        db.close()


def test_snapshot_worker_lock_contention_with_a_pending_cleanup_is_a_deferral(
        tmp_path, monkeypatch, capsys):
    """A clean copy whose temp-file cleanup outlives its 1 s wait leaves only
    cleanup_pending: still lock contention, not a copy failure."""
    cleanup = snapshots._cleanup_candidate

    def slow_cleanup(*args, **kwargs):
        cleanup(*args, **kwargs)
        snapshots._status.failure["cleanup_pending"] = True

    monkeypatch.setattr(snapshots, "_cleanup_candidate", slow_cleanup)
    code, out = _urgent_publish_losing_the_lock(
        tmp_path, monkeypatch, capsys,
        lambda original, *args, **kwargs: original(*args, **kwargs))
    assert code == 0 and out["ok"] is True and out["errors"] == []
    assert out["snapshot_deferred"] == "run_lock_contention"
    assert snapshots.last_failure() == {"cleanup_pending": True}


def test_snapshot_worker_validation_error_that_also_loses_the_lock_stays_an_error(
        tmp_path, monkeypatch, capsys):
    """A validator that raises (re-raised with child_unreaped and no reason)
    and then loses the lock is not plain contention: the error is the cause."""
    def raising(original, *args, **kwargs):
        snapshots._status.failure["child_unreaped"] = True
        raise RuntimeError("synthetic validator error")

    code, out = _urgent_publish_losing_the_lock(tmp_path, monkeypatch, capsys, raising)
    assert code == 1 and out["ok"] is False
    assert "snapshot_gate_unverified" in out["errors"]
    assert out["snapshot_failure"]["child_unreaped"] is True
    assert "reason" not in out["snapshot_failure"]
    assert "snapshot_deferred" not in out


def _spawning_env(tmp_path, monkeypatch):
    """Commands worker with the real SNAPSHOT_MIN_INTERVAL_S, counting the
    publisher processes it would start."""
    db, fd, copies = _commands_env(tmp_path, monkeypatch)
    monkeypatch.setattr(maintenance, 'SNAPSHOT_MIN_INTERVAL_S', 900)
    spawned = []
    monkeypatch.setattr(run_command_modes, '_spawn_snapshot_publish',
                        lambda: spawned.append(True) or True)
    return db, fd, copies, spawned


def _commands_passes(fd, capsys, passes):
    """Run commands passes (the first on the held ``fd``); their snapshot states."""
    states = []
    for index in range(passes):
        if index:
            fd = run_check.acquire_run_lock(run_check.LOCKFILE)
        code, out = _commands_run(fd, capsys)
        assert code == 0
        states.append(out.get("snapshot_state"))
    return states


def test_idle_ledger_past_the_interval_starts_no_publisher_per_pass(tmp_path, monkeypatch, capsys):
    """An unchanged ledger whose last publish is SNAPSHOT_MIN_INTERVAL_S old
    leaves nothing for the publisher ('unchanged' writes no marker), so the
    commands passes start none; the first change then starts exactly one."""
    db, fd, copies, spawned = _spawning_env(tmp_path, monkeypatch)
    try:
        _age_published_marker(1000)
        assert _commands_passes(fd, capsys, 5) == [None] * 5
        assert spawned == []
        db.save_messages([_message(2, body="合成の追記")])
        fd = run_check.acquire_run_lock(run_check.LOCKFILE)
        assert _commands_passes(fd, capsys, 1) == ["spawned"]
        fd = run_check.acquire_run_lock(run_check.LOCKFILE)
        code, out = _snapshot_run(fd, capsys)
        assert code == 0 and out["snapshot_state"] == "published" and copies == [True]
        fd = run_check.acquire_run_lock(run_check.LOCKFILE)
        assert _commands_passes(fd, capsys, 3) == [None] * 3
        assert spawned == [True]
    finally:
        db.close()


def test_background_mark_within_the_interval_starts_no_publisher_until_due(
        tmp_path, monkeypatch, capsys):
    """A background dirty mark the publisher would defer starts no process on
    each pass; once the interval passed it starts one, and an urgent change
    starts one at once."""
    db, fd, copies, spawned = _spawning_env(tmp_path, monkeypatch)
    try:
        _age_published_marker(60)
        db.save_messages([_message(2, body="合成の追記")])
        with db.db:
            notify_cards.mark_snapshot_dirty(db.db)
        assert _commands_passes(fd, capsys, 3) == [None] * 3
        _age_published_marker(maintenance.SNAPSHOT_MIN_INTERVAL_S + 1)
        fd = run_check.acquire_run_lock(run_check.LOCKFILE)
        assert _commands_passes(fd, capsys, 1) == ["spawned"]
        _age_published_marker(60)
        with db.db:
            db.db.execute("INSERT INTO command_receipts VALUES('urgent','h',1,NULL,'applied','{}',?)",
                          (time.time(),))
        fd = run_check.acquire_run_lock(run_check.LOCKFILE)
        assert _commands_passes(fd, capsys, 1) == ["spawned"]
        assert spawned == [True, True] and copies == []
    finally:
        db.close()


def test_running_publisher_fence_starts_no_second_publisher(tmp_path, monkeypatch, capsys):
    """A publisher mid-copy holds the publication fence: even an urgent change
    starts no second process until it lets go."""
    db, fd, copies, spawned = _spawning_env(tmp_path, monkeypatch)
    try:
        with db.db:
            notify_cards.mark_snapshot_dirty(db.db)
            db.db.execute("INSERT INTO command_receipts VALUES('urgent','h',1,NULL,'applied','{}',?)",
                          (time.time(),))
        with snapshots._publication_lock(maintenance.SNAPSHOT_DIR) as fence:
            assert fence is not None
            assert _commands_passes(fd, capsys, 2) == [None, None]
        assert spawned == []
        fd = run_check.acquire_run_lock(run_check.LOCKFILE)
        assert _commands_passes(fd, capsys, 1) == ["spawned"]
    finally:
        db.close()


def test_unreadable_or_late_signature_starts_no_publisher(tmp_path, monkeypatch, capsys):
    """A changed ledger past the interval is due, but not when its signature is
    unreadable (left to the tick) or misses the commands pass's deadline."""
    db, fd, copies, spawned = _spawning_env(tmp_path, monkeypatch)
    try:
        _age_published_marker(1000)
        db.save_messages([_message(2, body="合成の追記")])
        assert maintenance.commands_publish_due(run_check.DB, dirty=False) is True
        assert maintenance.commands_publish_due(run_check.DB, dirty=False,
                                                deadline=time.monotonic() - 1) is False
        monkeypatch.setattr(maintenance, "_content_signature", lambda *a, **kw: None)
        assert maintenance.commands_publish_due(run_check.DB, dirty=False) is False
    finally:
        os.close(fd)
        db.close()


@pytest.mark.parametrize("cause", ["disk_low", "window_insufficient"])
def test_deferred_commands_publish_waits_the_retry_cooldown(tmp_path, monkeypatch, capsys, cause):
    """A due publish deferred for low disk or a too-short window is retried
    after the cooldown, not by a new publisher on every pass; a later urgent
    change is not held."""
    db, fd, copies, spawned = _spawning_env(tmp_path, monkeypatch)
    if cause == "disk_low":
        usage = maintenance.shutil.disk_usage(tmp_path)
        monkeypatch.setattr(maintenance.shutil, "disk_usage",
                            lambda path: usage._replace(free=0))
    window = snapshots.SNAPSHOT_MIN_WINDOW_S / 2 if cause == "window_insufficient" else None
    try:
        _age_published_marker(1000)
        db.save_messages([_message(2, body="合成の追記")])
        assert _commands_passes(fd, capsys, 1) == ["spawned"]
        fd = run_check.acquire_run_lock(run_check.LOCKFILE)
        code, out = _snapshot_run(fd, capsys, window)
        assert code == 0 and out["snapshot_state"] == "deferred" and copies == []
        fd = run_check.acquire_run_lock(run_check.LOCKFILE)
        assert _commands_passes(fd, capsys, 3) == [None] * 3
        fd = run_check.acquire_run_lock(run_check.LOCKFILE)
        code, out = _snapshot_run(fd, capsys)
        assert out["snapshot_state"] == "retry_deferred"
        assert out["snapshot_retry_reason"] == "snapshot_retry_cooldown"
        with db.db:
            db.db.execute("INSERT INTO command_receipts VALUES('urgent','h',1,NULL,'applied','{}',?)",
                          (time.time(),))
        fd = run_check.acquire_run_lock(run_check.LOCKFILE)
        assert _commands_passes(fd, capsys, 1) == ["spawned"]
        assert spawned == [True, True]
    finally:
        db.close()

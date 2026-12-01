"""スナップショット検証の間だけ実行ロックを手放し、取り直した後に書き手の同一性を確かめるゲート。"""
import math
import os
import sqlite3
import time

import writer_lock
from writer_lock import RUN_LOCK

# canonical run-lock path lives in writer_lock; the module alias is the
# path the identity check compares the held lock against
LOCKFILE = RUN_LOCK


class _SnapshotGateUnverified(Exception):
    """A post-unlock reacquire or identity check failed. Terminal run
    writes (health, outbox, run-record corrections) are forbidden —
    the run ends with a fixed reason and a nonzero exit."""


def _lock_identity(lock_fd):
    try:
        info = os.fstat(lock_fd)
        path = os.stat(LOCKFILE, follow_symlinks=False)
        return (info.st_dev, info.st_ino) == (path.st_dev, path.st_ino) \
            and (info.st_dev, info.st_ino)
    except OSError:
        return False


def _db_identity(ledger):
    """(path, dev, ino) of the ledger's main file, read through the
    connection's own recorded path. This observes the PATH binding —
    not the connection's open fd — so it is only meaningful against a
    baseline captured while the writer provably owned the run lock at
    Ledger-open time; it detects the source path being swapped for a
    different file, not fd-level rebinds."""
    main = ledger.db.execute("PRAGMA database_list").fetchone()[2]
    info = os.stat(main, follow_symlinks=False)
    return main, info.st_dev, info.st_ino


class _VerificationGate:
    """Context manager that releases the run lock only while a fenced
    child validates the snapshot's private copy, then reacquires and
    re-verifies writer identity. ``state["allowed"]`` stays False until
    a finite deadline, the reacquire, and every identity check pass."""

    def __init__(self, ledger, lock_fd, state, deadline, db_baseline):
        self._ledger, self._lock_fd = ledger, lock_fd
        self._state, self._deadline = state, deadline
        self._db_baseline = db_baseline
        self.engaged = deadline is not None
        self._transport = None
        self._released = None

    def _unverified(self, reason):
        """Record the fixed failure reason the run result carries, then
        build the no-write error."""
        self._state["reason"] = reason
        return _SnapshotGateUnverified("snapshot_gate_unverified")

    def _record_since(self, key, start):
        """Best-effort window seconds: a failing clock drops the value and
        never skips the reacquire or masks the gate's own failure."""
        try:
            if start is not None:
                self._state[key] = round(time.monotonic() - start, 3)
        except Exception:
            pass

    @staticmethod
    def _now():
        try:
            return time.monotonic()
        except Exception:
            return None

    def _identity_intact(self):
        try:
            return _db_identity(self._ledger) == self._db_baseline \
                and bool(_lock_identity(self._lock_fd))
        except (OSError, sqlite3.Error):
            return False

    def precheck(self):
        """Identity check for the window BEFORE the private copy is
        made: pure comparison while the lock is still held — nothing is
        released, ``attempted`` stays False (a later copy failure keeps
        the ordinary failure path)."""
        try:
            intact = _db_identity(self._ledger) == self._db_baseline \
                and bool(_lock_identity(self._lock_fd))
        except (OSError, sqlite3.Error) as error:
            raise self._unverified("precheck_identity_mismatch") from error
        if not intact:
            raise self._unverified("precheck_identity_mismatch") from None

    def __enter__(self):
        self._state["attempted"] = True
        if not self.engaged:
            self._state["allowed"] = True
            return self
        # A non-finite bound cannot fence the unlock window.
        if not math.isfinite(self._deadline):
            raise self._unverified("deadline_unbounded") from None
        # Pre-unlock check against the Ledger-open baseline.
        self.precheck()
        try:
            self._transport = writer_lock.unlocked_transport(
                self._ledger.db, self._lock_fd, deadline=self._deadline)
            self._transport.__enter__()
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as error:
            raise self._unverified("unlock_failed") from error
        self._released = self._now()
        return self

    @staticmethod
    def _control_exc(exc):
        return isinstance(exc, (KeyboardInterrupt, SystemExit))

    def __exit__(self, exc_type, exc, tb):
        if not self.engaged:
            return False
        validated = self._now()
        self._record_since("verify_window_s", self._released)
        try:
            self._transport.__exit__(exc_type, exc, tb)
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as secondary:
            self._record_since("reacquire_s", validated)
            # RunLockLost carries its fixed code (run_lock_timeout,
            # run_lock_timeout_updated, run_lock_held) as its only arg.
            self._state["reason"] = (secondary.args[0] if isinstance(
                secondary, writer_lock.RunLockLost) else "reacquire_error")
            if self._control_exc(exc):
                # A validator control exception keeps propagating as the
                # same object; the reacquire failure rides as its cause
                # (secondary's own context already points back at exc —
                # cleared to keep the chain acyclic) and writes stay
                # forbidden.
                secondary.__context__ = None
                exc.__cause__ = secondary
                return False
            # A failed reacquire (updater win, bounded timeout or lock
            # failure) keeps the in-flight exception as cause/context
            # and leaves writes forbidden.
            raise _SnapshotGateUnverified("snapshot_gate_unverified") from (
                exc if exc is not None else secondary)
        self._record_since("reacquire_s", validated)
        if not self._identity_intact():
            if self._control_exc(exc):
                exc.__cause__ = self._unverified("identity_mismatch")
                return False
            raise self._unverified("identity_mismatch") from exc
        self._state["allowed"] = True
        return False

    def confirm_fence(self, fd, dest_dir):
        """Post-window publication-fence recheck. A broken fence flips
        the shared flag back to False and fails the gate."""
        import snapshots as _snapshots
        ok = _snapshots._verified_publication_lock(dest_dir, fd)
        if self.engaged and not ok:
            self._state["allowed"] = False
            raise self._unverified("fence_unverified")
        return ok


def _verification_context_factory(ledger, lock_fd, state, db_baseline):
    """The optional ``verification_context(*, deadline)`` factory passed
    through maintenance to the snapshot publisher."""
    def verification_context(*, deadline):
        return _VerificationGate(ledger, lock_fd, state, deadline, db_baseline)
    return verification_context


def _record_gate_failure(result, gate_state):
    """Carry the gate's fixed reason and window seconds in the printed run
    result — the only output a no-write gate failure is allowed."""
    if gate_state is not None:
        result["snapshot_gate"] = {
            "reason": gate_state.get("reason", "unclassified"),
            **{key: gate_state[key] for key in ("verify_window_s", "reacquire_s")
               if key in gate_state}}

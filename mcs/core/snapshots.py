"""Publish verified snapshot files and own their temporary connections and validator process."""

import fcntl
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from time import monotonic, perf_counter
import uuid
from contextlib import contextmanager, suppress

from safe_io import fdopen_owned, fsync_dir
from writer_lock import RUN_LOCK_REACQUIRE_S


SNAPSHOT_VERIFY_TIMEOUT_S = 30.0
# quick_check time grows with the file: the verify budget adds one second
# per SNAPSHOT_VERIFY_RATE_BPS of snapshot, capped, so a ledger that has
# outgrown the floor is not refused on every publish (H4). quick_check on a
# 281 MB ledger took 12.4 s (~23 MB/s) beside the live workers and timed
# out past 34 s under heavier load while the copy took 2 s, so the rate
# leaves several times the measured read speed as headroom.
SNAPSHOT_VERIFY_RATE_BPS = 4 * 1024 * 1024
# Cap recalibrated when snapshots were ~1.2 GB (the ledger has since passed
# 2 GB): quick_check was observed needing ~200 s under writer contention +
# cold cache, so 150 s refused every publish.
SNAPSHOT_VERIFY_EXTRA_MAX_S = 300.0
# Fixed room every caller keeps after the size-based verify budget: the
# copy, the marker write and the caller's own tail all draw from it.
SNAPSHOT_WORK_TAIL_S = 30.0
# Room the verification window must leave untouched so the gate can wait
# out a competing writer during reacquire and still publish inside the
# caller's deadline. Another run (a commands run or a collection tick) can
# take the released lock and hold it for well over SNAPSHOT_WORK_TAIL_S;
# reserving only the tail let reacquire_s hit the bound and convert every
# run into gate-unverified (no terminal writes, health.json frozen).
# RUN_LOCK_REACQUIRE_S is the lock's own designed wait budget, so the
# reserve reuses it. A tick can hold the lock past even that wait, which
# is why the commands worker copies only urgent changes.
SNAPSHOT_GATE_RESERVE_S = RUN_LOCK_REACQUIRE_S + SNAPSHOT_WORK_TAIL_S
# Minimum window a publish attempt needs before its copy may start:
# copy plus verify plus the tail. Sized from observed runs (copy ~60 s
# typical/~170 s under disk contention, verify ~120 s typical); below it
# the copy alone can consume the verify window and the attempt ends in a
# deadline-capped verify plus orphaned tmp residue.
SNAPSHOT_MIN_WINDOW_S = 300.0
# The gate path keeps the reacquire wait and publish tail on top of the
# verify window (SNAPSHOT_GATE_RESERVE_S instead of SNAPSHOT_WORK_TAIL_S),
# so its pre-copy window is the plain minimum plus that difference.
SNAPSHOT_MIN_WINDOW_GATE_S = (SNAPSHOT_MIN_WINDOW_S + SNAPSHOT_GATE_RESERVE_S
                              - SNAPSHOT_WORK_TAIL_S)


def snapshot_verify_timeout_s(path: str) -> float:
    """Verify budget for a snapshot candidate of this size."""
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    return SNAPSHOT_VERIFY_TIMEOUT_S + min(
        SNAPSHOT_VERIFY_EXTRA_MAX_S, size / SNAPSHOT_VERIFY_RATE_BPS)


def snapshot_work_deadline(deadline: float, source_db: str) -> float:
    """Latest monotonic time optional work may run until: ``deadline``
    minus the source-size snapshot verification budget and the fixed tail,
    so a needed publish still fits inside the same absolute deadline."""
    return deadline - snapshot_verify_timeout_s(source_db) - SNAPSHOT_WORK_TAIL_S


class _PublicationStatus(threading.local):
    def __init__(self):
        self.failure = {}
        self.timing = {}
        self.locks = {}


_status = _PublicationStatus()


def last_failure() -> dict:
    """Return this thread's latest bounded failure, never paths or source data."""
    return dict(_status.failure)


def last_timing() -> dict:
    """Return this thread's latest published snapshot timings and marker state, or the
    commands retry deferral (retry_reason, retry_after_s) when no copy started."""
    return dict(_status.timing)


def _reset_status() -> None:
    _status.failure.clear()
    _status.timing.clear()


def _fail(reason: str, **extra) -> None:
    _status.failure.update(reason=reason, **extra)


def _record_timing(**values) -> None:
    _status.timing.update(values)


# Exit 1 is only an explicit validation refusal; a failed bootstrap/import
# exits 3, an exception inside the validator 4 and running out of its own
# deadline 5, so the parent can tell them apart without reading the child's
# output. Success is still exit 0 only.
_SNAPSHOT_VALIDATION_CODE = (
    "import sys\n"
    "try:\n"
    "    sys.path.insert(0, sys.argv[1]); import _mcs_path; from ledger import valid_mcs_db\n"
    "except BaseException:\n"
    "    sys.exit(3)\n"
    "try:\n"
    "    ok = valid_mcs_db(sys.argv[2], deadline=float(sys.argv[3]))\n"
    "except BaseException:\n"
    "    sys.exit(4)\n"
    "import time\n"
    "sys.exit(0 if ok is True else 5 if time.monotonic() >= float(sys.argv[3]) else 1)\n"
)
_EXIT_REASONS = {1: "validator_rejected", 3: "validator_bootstrap_error", 4: "validator_exception",
                 5: "validator_timeout"}


def _valid_snapshot_candidate(path: str, *, deadline: float,
                              fence_fd: int | None = None, state: dict | None = None) -> bool:
    """Isolate candidate validation so disk waits cannot hold the publisher."""
    if monotonic() >= deadline:
        _fail("verify_deadline_at_start")
        return False
    started = monotonic()
    try:
        fd = os.open(os.path.join(os.path.dirname(path), '.validation.lock'),
                     os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with fdopen_owned(fd, 'w') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                _fail("validation_lock_busy")
                return False
            child = subprocess.Popen(
                [sys.executable, '-I', '-c', _SNAPSHOT_VALIDATION_CODE,
                 str(Path(__file__).resolve().parents[1]), path, str(deadline)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, pass_fds=(fd,) if fence_fd is None else (fd, fence_fd))
            try:
                code = child.wait(timeout=max(0, deadline - monotonic()))
                if code != 0:
                    _fail(_EXIT_REASONS.get(code, "validator_exit"),
                          exit_code=code, verify_s=round(monotonic() - started, 3))
                return code == 0
            except subprocess.TimeoutExpired:
                _fail("validator_timeout", verify_s=round(monotonic() - started, 3),
                      budget_s=round(deadline - started, 3))
                with suppress(BaseException):
                    child.kill()
                try:
                    child.wait(timeout=1)
                except BaseException:
                    if state is not None:
                        state["unreaped"] = True
                    _status.failure["child_unreaped"] = True
                    # The inherited lock fences new validators until even an
                    # uninterruptible disk wait exits and the OS closes it.
                    pass
                return False
            except BaseException:
                # Cleanup must not replace the original interruption/wait error.
                # An unreaped child keeps the inherited lock as a validator fence.
                with suppress(BaseException):
                    child.kill()
                try:
                    child.wait(timeout=1)
                except BaseException:
                    if state is not None:
                        state["unreaped"] = True
                    _status.failure["child_unreaped"] = True
                raise
    except OSError as error:
        _fail("validator_oserror", errno=error.errno)
        return False


class _SnapshotDeadline(Exception):
    pass


def _prepare_snapshot(db_path: str, tmp: str, deadline: float | None) -> None:
    def check_deadline(*_):
        if deadline is not None and monotonic() >= deadline:
            raise _SnapshotDeadline

    check_deadline()
    timeout = 5.0 if deadline is None else min(5.0, max(0, deadline - monotonic()))
    src = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro",
                          uri=True, timeout=timeout)
    try:
        dst = sqlite3.connect(tmp, timeout=timeout)
        try:
            src.execute("BEGIN")
            src.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            check_deadline()
            src.backup(dst, pages=4096, progress=check_deadline, sleep=0.0)
            check_deadline()
            with dst:
                dst.execute("INSERT OR REPLACE INTO snapshot_meta("
                            "singleton,generation_id,generated_at) VALUES(1,?,?)",
                            (str(uuid.uuid4()), time.time()))
                if dst.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'").fetchone():
                    dst.execute("DROP TABLE IF EXISTS patient_message_stats")
                    dst.execute("CREATE TABLE patient_message_stats("
                                "project_id INTEGER PRIMARY KEY,message_count INTEGER NOT NULL,latest_at INTEGER)")
                    dst.execute("INSERT INTO patient_message_stats(project_id,message_count,latest_at) "
                                "SELECT project_id,count(*),max(posted_at_ts) FROM messages "
                                "WHERE project_id IS NOT NULL GROUP BY project_id")
            with suppress(BaseException):
                _materialize_read_model(dst, deadline)
            dst.execute("PRAGMA journal_mode=DELETE")
            check_deadline()
        finally:
            dst.close()
    finally:
        src.close()


def _materialize_read_model(dst: sqlite3.Connection, deadline: float | None) -> None:
    """Precompute the immutable snapshot's per-patient read-model rows.

    Every row is the output of the same function a live read would run on this
    exact snapshot; the coverage rows are keyed by the settings fingerprint.
    Missing rows (deadline or per-patient failure) simply fall back to live
    reads. A catastrophic failure drops both tables rather than publishing
    partial state under a false key, but never fails the publish itself."""
    import hashlib
    import json

    try:
        import rollup_builder
        import patient_context_refresh
        import patient_context_view
        from notify_render import patient_heading
        from notify_card_identity import project_identity
        from mcs_util import load_config
    except BaseException:
        return
    dst.row_factory = sqlite3.Row
    try:
        cfg = load_config()
    except BaseException:
        cfg = None
    fingerprint = None
    if isinstance(cfg, dict):
        try:
            fingerprint = hashlib.sha256(
                json.dumps(cfg, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
        except (TypeError, ValueError, RecursionError):
            fingerprint = None
    try:
        with dst:
            dst.execute("DROP TABLE IF EXISTS patient_request_rollup")
            dst.execute("DROP TABLE IF EXISTS patient_inference_coverage")
            dst.execute("CREATE TABLE patient_request_rollup("
                        "project_id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
            dst.execute("CREATE TABLE patient_inference_coverage("
                        "project_id INTEGER NOT NULL,cfg_fingerprint TEXT NOT NULL,payload TEXT NOT NULL,"
                        "PRIMARY KEY(project_id,cfg_fingerprint))")
            dst.execute("CREATE TABLE patient_replies("
                        "project_id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
            dst.execute("CREATE TABLE patient_reply_counts("
                        "project_id INTEGER PRIMARY KEY,requests INTEGER NOT NULL,"
                        "not_found INTEGER NOT NULL,unknown INTEGER NOT NULL)")
            dst.execute("CREATE TABLE patient_list_identity("
                        "project_id INTEGER PRIMARY KEY,heading TEXT NOT NULL,"
                        "is_group INTEGER NOT NULL,group_name TEXT NOT NULL)")
        rows = dst.execute("SELECT project_id FROM patients ORDER BY project_id").fetchall()
        for row in rows:
            if deadline is not None and monotonic() >= deadline:
                break
            pid = row["project_id"]
            try:
                roll = rollup_builder.build_request_rollup(dst, pid, cfg=cfg)
                payload = json.dumps(roll, ensure_ascii=False, sort_keys=True)
            except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError, OverflowError):
                roll = payload = None
            if payload is not None:
                with dst:
                    dst.execute("INSERT OR REPLACE INTO patient_request_rollup(project_id,payload) "
                                "VALUES(?,?)", (pid, payload))
            try:
                # The replies view derives from the same request rollup: reuse the one
                # computation instead of scanning this patient's messages twice.
                replies_obj = (patient_context_view._replies_view(dst, pid, roll) if roll is not None
                               else patient_context_view.replies(dst, pid))
                replies = json.dumps(replies_obj, ensure_ascii=False, sort_keys=True)
            except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError, OverflowError):
                replies = None
            if replies is not None:
                with dst:
                    dst.execute("INSERT OR REPLACE INTO patient_replies(project_id,payload) "
                                "VALUES(?,?)", (pid, replies))
                try:
                    waiting = patient_context_view._open_requests(json.loads(replies))
                    with dst:
                        dst.execute("INSERT OR REPLACE INTO patient_reply_counts("
                                    "project_id,requests,not_found,unknown) VALUES(?,?,?,?)",
                                    (pid, len(json.loads(replies)["items"]),
                                     len(waiting["unanswered"]), len(waiting["reply_unknown"])))
                except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
                    pass
            try:
                identity = project_identity(dst, pid) or {"group": False, "group_name": ""}
                heading = patient_heading(dst, pid)
            except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
                heading = None
            if heading is not None:
                with dst:
                    dst.execute("INSERT OR REPLACE INTO patient_list_identity("
                                "project_id,heading,is_group,group_name) VALUES(?,?,?,?)",
                                (pid, heading, 1 if identity["group"] else 0, identity["group_name"] or ""))
            if fingerprint is not None:
                try:
                    coverage = json.dumps(patient_context_refresh.inference_coverage(dst, pid, cfg),
                                          ensure_ascii=False, sort_keys=True)
                except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError, OverflowError):
                    coverage = None
                if coverage is not None:
                    with dst:
                        dst.execute("INSERT OR REPLACE INTO patient_inference_coverage("
                                    "project_id,cfg_fingerprint,payload) VALUES(?,?,?)",
                                    (pid, fingerprint, coverage))
    except BaseException:
        with suppress(BaseException):
            with dst:
                dst.execute("DROP TABLE IF EXISTS patient_request_rollup")
                dst.execute("DROP TABLE IF EXISTS patient_inference_coverage")
                dst.execute("DROP TABLE IF EXISTS patient_replies")
                dst.execute("DROP TABLE IF EXISTS patient_reply_counts")
                dst.execute("DROP TABLE IF EXISTS patient_list_identity")


_PREPARE_CODE = (
    "import sys\n"
    "try:\n"
    "    sys.path.insert(0, sys.argv[1]); import _mcs_path; import snapshots\n"
    "except BaseException: sys.exit(3)\n"
    "try:\n"
    "    snapshots._prepare_snapshot(sys.argv[2], sys.argv[3], "
    "None if sys.argv[4] == '' else float(sys.argv[4]))\n"
    "except snapshots._SnapshotDeadline: sys.exit(5)\n"
    "except BaseException: sys.exit(4)\n"
)
_CLEANUP_CODE = (
    "import os, sys\n"
    "for suffix in ('', '-journal', '-wal', '-shm'):\n"
    "    try: os.unlink(sys.argv[1] + suffix)\n"
    "    except FileNotFoundError: pass\n"
)


def _prepare_in_child(db_path: str, tmp: str, deadline: float | None, fd: int, state: dict) -> bool:
    try:
        child = subprocess.Popen(
            [sys.executable, '-I', '-c', _PREPARE_CODE,
             str(Path(__file__).resolve().parents[1]), db_path, tmp,
             '' if deadline is None else str(deadline)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, pass_fds=(fd,))
    except OSError as error:
        _fail("copy_oserror", errno=error.errno)
        return False
    try:
        code = child.wait(timeout=None if deadline is None else max(0, deadline - monotonic()))
    except BaseException as error:
        with suppress(BaseException):
            child.kill()
        try:
            child.wait(timeout=1)
        except BaseException:
            state["unreaped"] = True
        if isinstance(error, subprocess.TimeoutExpired):
            _fail("copy_timeout", child_unreaped=state.get("unreaped", False))
            return False
        if isinstance(error, OSError):
            _fail("copy_oserror", errno=error.errno,
                  child_unreaped=state.get("unreaped", False))
            return False
        raise
    if code != 0:
        _fail({3: "copy_bootstrap_error", 4: "copy_exception", 5: "copy_deadline"}.get(
            code, "copy_exit"), exit_code=code)
        return False
    return True


def _cleanup_candidate(tmp: str, fd: int) -> None:
    try:
        child = subprocess.Popen([sys.executable, '-I', '-c', _CLEANUP_CODE, tmp],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, pass_fds=(fd,))
        try:
            if child.wait(timeout=1) != 0:
                _status.failure["cleanup_failed"] = True
        except subprocess.TimeoutExpired:
            # Its inherited fence remains held until the unlink finishes.
            _status.failure["cleanup_pending"] = True
    except OSError:
        _status.failure["cleanup_failed"] = True


def _lock_identity(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ValueError("snapshot_lock_unverified")
    return info.st_dev, info.st_ino


def _verified_publication_lock(dest_dir, fd):
    """Accept only this thread's live, matching, OS-locked publication fence."""
    try:
        if type(fd) is not int or fd < 0:
            raise ValueError("snapshot_lock_unverified")
        identity = _lock_identity(os.fstat(fd))
        if _status.locks.get(fd) != identity:
            raise ValueError("snapshot_lock_unverified")
        path = os.path.join(dest_dir, '.snapshot.lock')
        if _lock_identity(os.stat(path, follow_symlinks=False)) != identity:
            raise ValueError("snapshot_lock_unverified")
        probe = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
        try:
            if _lock_identity(os.fstat(probe)) != identity:
                raise ValueError("snapshot_lock_unverified")
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                # A foreign owner's lock must not masquerade as this fd's fence.
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                raise ValueError("snapshot_lock_unverified")
        finally:
            os.close(probe)
        return True
    except (OSError, ValueError):
        _fail("snapshot_lock_unverified")
        return False


@contextmanager
def _publication_lock(dest_dir: str):
    """Own the existing publication fence across freshness checks and marker updates."""
    try:
        os.makedirs(dest_dir, mode=0o700, exist_ok=True)
        os.chmod(dest_dir, 0o700)
        fd = os.open(os.path.join(dest_dir, '.snapshot.lock'),
                     os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as error:
        _fail("snapshot_setup_oserror", errno=error.errno)
        yield None
        return
    with fdopen_owned(fd, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _fail("snapshot_lock_busy")
            yield None
            return
        except OSError as error:
            _fail("snapshot_lock_error", errno=error.errno)
            yield None
            return
        try:
            identity = _lock_identity(os.fstat(fd))
            if _lock_identity(os.stat(os.path.join(dest_dir, '.snapshot.lock'),
                                      follow_symlinks=False)) != identity:
                raise ValueError("snapshot_lock_unverified")
        except (OSError, ValueError):
            _fail("snapshot_lock_unverified")
            yield None
            return
        _status.locks[fd] = identity
        try:
            yield fd
        finally:
            _status.locks.pop(fd, None)


def publish_snapshot(db_path: str, dest_dir: str, *,
                     deadline: float | None = None, verification_context=None) -> str | None:
    """Publish a verified point-in-time copy for read-only consumers.

    Preparation and validation run in fenced children. The parent checks the
    deadline before atomic publication; native publication I/O can still stall.
    """
    _reset_status()
    if deadline is not None and monotonic() >= deadline:
        _fail("deadline_before_copy")
        return None
    started = monotonic()
    total_started = perf_counter()
    with _publication_lock(dest_dir) as fd:
        if fd is None:
            return None
        return _publish_snapshot_locked(db_path, dest_dir, fd, deadline=deadline, started=started,
                                        total_started=total_started,
                                        verification_context=verification_context)


def _publish_snapshot_locked(db_path: str, dest_dir: str, fd: int, *,
                             deadline: float | None = None, started=None, total_started=None,
                             verification_context=None) -> str | None:
    """Copy and validate while the caller retains the publication fence.

    An optional ``verification_context(*, deadline)`` factory gates the
    copy and child-validation window: the caller's run lock may be released
    while the online backup and fenced validation run, then reacquired and
    re-identified before publication proceeds."""
    if not _verified_publication_lock(dest_dir, fd):
        return None
    started = monotonic() if started is None else started
    total_started = perf_counter() if total_started is None else total_started
    state = {}
    tmp = None
    published = False
    try:
        if deadline is not None and monotonic() >= deadline:
            _fail("deadline_before_copy")
            return None
        try:
            temp_fd, tmp = tempfile.mkstemp(dir=dest_dir, prefix=".snapshot.", suffix=".tmp")
            os.close(temp_fd)
        except OSError as error:
            _fail("snapshot_setup_oserror", errno=error.errno)
            return None
        gate_context = None
        if verification_context is not None:
            # Writer-identity baseline check before the private copy is
            # even attempted — a swapped source path is caught while the
            # lock is still held.
            gate_context = verification_context(deadline=deadline)
            gate_context.precheck()
        from contextlib import ExitStack
        with ExitStack() as stack:
            gate = None
            if gate_context is not None and deadline is not None:
                # The online backup is consistent without excluding writers.
                # A write during the copy only leaves the freshness marker
                # conservative, so the long copy must not hold the run lock.
                gate = stack.enter_context(gate_context)
            # A stalled unlocked copy must leave the same reacquire and
            # publication reserve as the validator that follows it.
            copy_deadline = deadline - SNAPSHOT_GATE_RESERVE_S if gate is not None else deadline
            if not _prepare_in_child(db_path, tmp, copy_deadline, fd, state):
                _status.failure.setdefault("copy_s", round(monotonic() - started, 3))
                return None
            copied = monotonic()
            verify_by = copied + max(snapshot_verify_timeout_s(tmp), min(
                SNAPSHOT_VERIFY_TIMEOUT_S + SNAPSHOT_VERIFY_EXTRA_MAX_S, 1.5 * (copied - started)))
            if deadline is not None:
                # The gate path keeps room for the reacquire wait plus the
                # publish tail; the plain path holds the lock throughout, so
                # it only needs the fixed tail. A verify window that ran to
                # the deadline left the reacquire bounded wait nothing
                # (run_lock_timeout), which forbade every terminal write
                # incl. the health write.
                reserve = (SNAPSHOT_GATE_RESERVE_S if verification_context is not None
                           else SNAPSHOT_WORK_TAIL_S)
                verify_by = min(verify_by, deadline - reserve)
            if verification_context is None:
                if not _valid_snapshot_candidate(tmp, deadline=verify_by, fence_fd=fd, state=state):
                    _status.failure.setdefault("reason", "validator_false")
                    _fail(_status.failure["reason"], copy_s=round(copied - started, 3),
                          capped_by_deadline=deadline is not None
                          and verify_by == deadline - reserve)
                    return None
                verified = monotonic()
            else:
                # Fail fast on an empty verify window instead of paying a
                # pointless reacquire race against queued writers.
                if monotonic() >= verify_by:
                    _fail("verify_deadline_at_start",
                          copy_s=round(copied - started, 3),
                          capped_by_deadline=deadline is not None
                          and verify_by == deadline - reserve)
                    return None
                if gate is None:
                    # Without a publish deadline the copy stays locked as before;
                    # the old bound (verify_by) keeps the validation gate engaged —
                    # deadline=None would disengage it entirely.
                    with verification_context(deadline=verify_by) as gate:
                        inside = _valid_snapshot_candidate(tmp, deadline=verify_by,
                                                           fence_fd=fd, state=state)
                        # Sampled inside the unlock scope: the reacquire cost is
                        # never charged to verify_s.
                        verified = monotonic()
                else:
                    inside = _valid_snapshot_candidate(tmp, deadline=verify_by,
                                                       fence_fd=fd, state=state)
                    verified = monotonic()
        if gate is not None:
            gate.confirm_fence(fd, dest_dir)
        if verification_context is not None and not inside:
            _status.failure.setdefault("reason", "validator_false")
            _fail(_status.failure["reason"], copy_s=round(copied - started, 3),
                  capped_by_deadline=deadline is not None
                  and verify_by == deadline - reserve)
            return None
        if verified >= verify_by:
            _fail("verify_deadline", copy_s=round(copied - started, 3),
                  verify_s=round(verified - copied, 3))
            return None
        publication_started = perf_counter()
        dest = os.path.join(dest_dir, "ledger-snapshot.db")
        try:
            candidate_fd = os.open(tmp, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(candidate_fd)
            finally:
                os.close(candidate_fd)
            if deadline is not None and monotonic() >= deadline:
                _fail("publish_deadline", copy_s=round(copied - started, 3),
                      verify_s=round(verified - copied, 3))
                return None
            os.replace(tmp, dest)
            published = True
            fsync_dir(dest_dir)
        except OSError:
            _fail("publication_uncertain" if published else "publication_failed",
                  copy_s=round(copied - started, 3),
                  verify_s=round(verified - copied, 3))
            return None
        _record_timing(copy_s=round(copied - started, 3),
                       verify_s=round(verified - copied, 3), budget_s=round(verify_by - copied, 3),
                       publication_s=round(perf_counter() - publication_started, 3),
                       total_s=round(perf_counter() - total_started, 3))
        return dest
    finally:
        if tmp is not None and not published and not state.get("unreaped"):
            _cleanup_candidate(tmp, fd)

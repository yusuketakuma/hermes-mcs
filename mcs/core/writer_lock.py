"""Own writer-lock descriptors and reject stale generations after transport or waiting."""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar

from mcs_util import HOME
from safe_io import atomic_write, open_lock_file, read_json_nofollow, read_regular_nofollow
from stats_math import finite_number

RUN_LOCK = os.path.join(HOME, "data", "run.lock")
UPDATE_MARKER_NAME = "update_in_progress.marker"
RESTART_INTENT_NAME = "gateway_restart_intent.json"
_RESTART_INTENT_SCHEMA = "gateway-restart-intent/1"
# ps is a subprocess: one verdict covers a few polls of the same helper.
_RESTART_HELPER_CHECK_S = 3.0
_restart_helper_check = {"key": None, "verdict": False, "at": 0.0}
_MCS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN_LOCK_REACQUIRE_S = 150.0
RUN_LOCK_POLL_S = 0.2
# Write transactions holding the SQLite writer lock past this are reported as *_tx_hold
# events on stderr (writer-lock contention survey only; read/write behavior is unchanged).
TX_HOLD_REPORT_S = 5.0
_writer_refusal = ContextVar("writer_refusal", default=None)
_WRITER_REFUSAL_STAGES = {
    "writer_refusal_unclassified": frozenset({"writer_guard", "writer_fence"}),
    "update_marker_present": frozenset({"update_restore_fence"}),
    "restore_hold_present": frozenset({"update_restore_fence"}),
    "restore_state_unverifiable": frozenset({"update_restore_fence"}),
    "initial_writer_blocked": frozenset({"writer_fence"}),
    "inference_source_changed": frozenset({"writer_fence"}),
    "inference_version_changed": frozenset({"writer_fence"}),
    "inference_source_unavailable": frozenset({"writer_fence"}),
    "source_generation_changed": frozenset({"generation_fence"}),
    "run_lock_not_acquired": frozenset({"write_lock", "ledger_lock"}),
    "resident_sources_changed": frozenset({"startup_source_fence"}),
    "loaded_sources_unverified": frozenset({"startup_source_fence"}),
    "resident_sources_unavailable": frozenset({"startup_source_fence"}),
    "startup_deadline_reached": frozenset({"ledger_startup", "resident_startup"}),
    "restart_intent_active": frozenset({"write_lock"}),
}


@contextmanager
def capture_writer_refusal():
    """Capture fixed refusal codes from the checks actually performed in this scope."""
    diagnostic = {"writer_reason": "writer_refusal_unclassified", "writer_stage": "writer_guard"}
    token = _writer_refusal.set(diagnostic)
    try:
        yield diagnostic
    finally:
        _writer_refusal.reset(token)


def record_writer_refusal(reason: str, stage: str) -> None:
    """Record a fixed code without repeating a filesystem or lock check."""
    diagnostic = _writer_refusal.get()
    if diagnostic is not None:
        if (not isinstance(reason, str) or not isinstance(stage, str)
                or stage not in _WRITER_REFUSAL_STAGES.get(reason, ())):
            reason, stage = "writer_refusal_unclassified", "writer_guard"
        diagnostic.update(writer_reason=reason, writer_stage=stage)


def acquire_run_lock(path: str | None = None) -> int | None:
    """Non-blocking exclusive flock on the run lockfile.

    Returns the open fd — the lock lives as long as the fd stays open
    (hold it in main() scope; process exit releases it). Returns None
    when another writer holds it; any other error from opening or locking
    the file closes the fd and propagates. Every entry point that writes the
    ledger must hold this lock so a manual CLI can never interleave
    writes with a scheduled tick. The documented exceptions are fenced
    bookkeeping writes ordered by SQLite alone: extraction claims, releases
    and lease renewals (the resident drainer takes the lock per result
    write, see ``extract_llm._write_lock``) and patient-context scheduling
    claims."""
    path = path or RUN_LOCK
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = open_lock_file(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def code_stamp() -> int:
    """Newest mtime of the mcs/ sources — changes when an update merges."""
    newest = 0
    for base, _dirs, files in os.walk(_MCS_ROOT):
        for name in files:
            if name.endswith(".py"):
                with suppress(OSError):
                    newest = max(newest, os.stat(
                        os.path.join(base, name)).st_mtime_ns)
    return newest


def code_stamp_checked() -> int:
    """Read the same source stamp, failing if any part is unavailable."""
    def fail(error):
        raise error

    newest = 0
    for base, _dirs, files in os.walk(_MCS_ROOT, onerror=fail):
        for name in files:
            if name.endswith('.py'):
                newest = max(newest, os.stat(os.path.join(base, name)).st_mtime_ns)
    if not newest:
        raise OSError('source_stamp_unavailable')
    return newest


class RunLockLost(BaseException):
    """The run lock could not be safely retaken after unlocked transport.

    ``held`` tells whether the fd holds the lock again (an updater ran in
    the window: old code must not keep writing) or not (bounded wait
    expired: no DB write is allowed at all). BaseException on purpose:
    the generic ``except Exception`` retry paths must not charge an
    attempt for it — the drain catches it explicitly."""

    def __init__(self, held: bool, updated: bool = False):
        super().__init__("run_lock_held" if held
                         else "run_lock_timeout_updated" if updated
                         else "run_lock_timeout")
        self.held = held
        # an updater ran while the bounded wait was expiring: the lock
        # is not held, but this code is stale and must not stay resident
        self.updated = updated


def writer_blocked() -> bool:
    """Block writers for update/restore holds or an unverifiable restore state."""
    data = os.path.join(HOME, "data")
    if os.path.lexists(os.path.join(data, UPDATE_MARKER_NAME)):
        record_writer_refusal("update_marker_present", "update_restore_fence")
        return True
    try:
        from notify_spool import restore_writer_hold
        hold = restore_writer_hold(data)
        blocked = hold is not None
        if blocked:
            reason = ("restore_state_unverifiable" if isinstance(hold, dict) and hold.get("unreadable")
                      else "restore_hold_present")
            record_writer_refusal(reason, "update_restore_fence")
        return blocked
    except Exception:
        record_writer_refusal("restore_state_unverifiable", "update_restore_fence")
        return True


def updater_state() -> tuple:
    return (writer_blocked(), code_stamp())


# The restart helper's busy-retry window (deployment/recovery/mcs_recovery_gateway.py:130);
# its source is frozen into a detached child, so the bound is restated here.
GATEWAY_RESTART_PAUSE_S = 660


def gateway_restart_pause(data_dir: str, now: float | None = None) -> dict | None:
    """Report a recorded, unverified gateway restart request that scheduled jobs yield to.

    Only a readable ``requested`` receipt younger than the helper's window pauses;
    a verified, failed, unknown, missing or unreadable receipt keeps normal work."""
    try:
        row = read_json_nofollow(os.path.join(data_dir, "gateway_restart.json"), 4096)
    except (OSError, ValueError, RecursionError):
        return None
    now = time.time() if now is None else now
    at = row.get("at") if isinstance(row, dict) else None
    if (at is None or row.get("status") != "requested" or not finite_number(at)
            or not 0 <= now - at <= GATEWAY_RESTART_PAUSE_S):
        return None
    return {"reason": "gateway_restart_pending", "requested_at": at,
            "until": at + GATEWAY_RESTART_PAUSE_S}


@contextmanager
def unlocked_transport(db, lock_fd, wait_s: float | None = None,
                       deadline: float | None = None):
    """Release the run lock during transport and reacquire before DB work.

    The reacquire is bounded (``wait_s``, default RUN_LOCK_REACQUIRE_S,
    never past the caller's absolute ``deadline``) and refuses a lock won
    right after an updater — same rule as wait_run_lock: an
    update marker that appeared or a code stamp that moved during the
    window raises RunLockLost(held=True); an expired wait raises
    RunLockLost(held=False), with ``updated`` set when the same check
    fails during the expiry."""
    if lock_fd is None:
        yield
        return
    if db.in_transaction:
        raise RuntimeError("transport_inside_db_transaction")
    before = updater_state()
    fcntl.flock(lock_fd, fcntl.LOCK_UN)
    try:
        yield
    finally:
        until = time.monotonic() + (
            RUN_LOCK_REACQUIRE_S if wait_s is None else wait_s)
        if deadline is not None:
            until = min(until, deadline)
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise RunLockLost(
                        held=False, updated=updater_state() != before) from None
                time.sleep(RUN_LOCK_POLL_S)
        if updater_state() != before:
            raise RunLockLost(held=True)


def _helper_process_started_at(pid: int, *, deadline=None) -> float | None:
    """Indirect the ps probe so tests can pin the helper's liveness."""
    import environment_diagnostics
    return environment_diagnostics.process_started_at(pid, deadline=deadline)


def _restart_helper_alive(pid: int, started_at: int, deadline=None) -> bool:
    """Liveness verdict for one intent's helper, cached briefly per (pid, start)."""
    key = (pid, started_at)
    checked = time.monotonic()
    if (_restart_helper_check.get("key") == key
            and checked - _restart_helper_check["at"] < _RESTART_HELPER_CHECK_S):
        return _restart_helper_check["verdict"]
    try:
        birth = _helper_process_started_at(pid, deadline=deadline)
        # Exact match rejects PID reuse, same as health_recovery's gateway check.
        verdict = type(birth) in (int, float) and birth == started_at
    except Exception:
        verdict = False
    _restart_helper_check.update(key=key, verdict=verdict, at=checked)
    return verdict


def restart_intent_active(data_dir: str | None = None, *, now: float | None = None,
                          deadline=None) -> bool:
    """True while a restart helper's published intent is provably live.

    The file alone never suffices: the schema must match, helper_pid must be
    a live process whose start time equals helper_started_at, and not_after
    must be in the future. Anything unreadable, stale or forged fails closed
    to a normal wait. ``deadline`` (monotonic) bounds the ps probe."""
    path = os.path.join(data_dir if data_dir is not None else os.path.join(HOME, "data"),
                        RESTART_INTENT_NAME)
    try:
        row = json.loads(read_regular_nofollow(
            path, 4096, lambda: ValueError("restart_intent_unreadable")))
    except (OSError, ValueError, TypeError, RecursionError, UnicodeError):
        return False
    if not isinstance(row, dict) or row.get("schema") != _RESTART_INTENT_SCHEMA:
        return False
    now = time.time() if now is None else now
    if (type(now) not in (int, float)
            or type(row.get("helper_pid")) is not int or row["helper_pid"] <= 0
            or type(row.get("helper_started_at")) is not int
            or not 0 < row["helper_started_at"] <= now
            or type(row.get("not_after")) not in (int, float)
            or not now < row["not_after"]
            or type(row.get("request_id")) is not str
            or re.fullmatch(r"[0-9a-f]{32}", row["request_id"]) is None
            or ("expected_pid" in row
                and (type(row["expected_pid"]) is not int or row["expected_pid"] <= 0))):
        return False
    return _restart_helper_alive(row["helper_pid"], row["helper_started_at"],
                                 deadline=deadline)


def poll_run_lock(wait_s: float, *, acquire=None, clock=time, deadline: float | None = None,
                  fence=None, fence_every_s: float = 1.0) -> tuple[int | None, float]:
    """Try the run lock every ``RUN_LOCK_POLL_S`` for up to ``wait_s`` seconds of waiting.

    Returns ``(fd, waited)``: the open lock fd or None, and the seconds slept.
    The wait ends without the lock after ``wait_s``, at ``deadline`` (a
    ``clock.monotonic()`` value) or when ``fence`` answers false. ``fence`` is
    asked before the first sleep and then once per ``fence_every_s`` of waiting
    (0: before every sleep), so a wait that is no longer allowed ends at once and
    a costly check (an admission, a snapshot comparison) keeps its own cadence
    while the lock is tried at the interval every other waiter uses.
    ``acquire`` and ``clock`` let a caller keep its own replaceable lock entry
    and clock."""
    if acquire is None:
        def acquire():
            return acquire_run_lock()
    wait_s = max(0.0, wait_s)
    fence_polls = round(fence_every_s / RUN_LOCK_POLL_S)
    polls = next_fence = 0
    waited = 0.0
    while True:
        fd = acquire()
        now = clock.monotonic() if deadline is not None else None
        if fd is not None or waited >= wait_s or deadline is not None and now >= deadline:
            return fd, waited
        if fence is not None and polls >= next_fence:
            if not fence():
                return None, waited
            next_fence = polls + fence_polls
            if deadline is not None:
                # The fence takes time of its own: the pause is measured from its return, and a
                # deadline that passed meanwhile leaves one last try without a sleep.
                now = clock.monotonic()
                if now >= deadline:
                    continue
        # The last try falls on the end of the wait or on the deadline, not past it.
        remaining = wait_s - waited
        pause = min(RUN_LOCK_POLL_S, remaining)
        if deadline is not None:
            pause = min(pause, deadline - now)
        clock.sleep(pause)
        polls += 1
        # Whole intervals are counted, so that a sum of floats neither stretches nor cuts the wait.
        waited = (wait_s if pause == remaining else
                  polls * RUN_LOCK_POLL_S if pause == RUN_LOCK_POLL_S else waited + pause)


def wait_run_lock(path: str, *, wait_s: float, expected_code_stamp: int,
                  marker_path: str) -> int | None:
    """Poll the run lock until ``wait_s`` elapses — short polls so a
    holder that releases between batches is won, not missed. A lock won
    right after an updater released it is given back: this process
    loaded the OLD code before waiting, and running it (with modules
    imported later from the new tree) would mix generations. A live
    gateway-restart intent ends the wait early: the job has not started
    its work yet, so yielding opens a restart window instead of
    delaying it for the whole budget."""
    until = time.monotonic() + wait_s
    intent_dir = os.path.dirname(marker_path)
    while time.monotonic() < until:
        if restart_intent_active(intent_dir, deadline=until):
            record_writer_refusal("restart_intent_active", "write_lock")
            return None
        # The last poll falls on the deadline, not a whole interval past it.
        time.sleep(min(RUN_LOCK_POLL_S, max(0.0, until - time.monotonic())))
        if os.path.lexists(marker_path):
            # An update started: leave now instead of holding a waiting
            # child that its quiesce must see gone (IA-078).
            record_writer_refusal("update_marker_present", "update_restore_fence")
            return None
        fd = acquire_run_lock(path)
        if fd is not None:
            marked = os.path.exists(marker_path)
            if marked or code_stamp() != expected_code_stamp \
                    or restart_intent_active(intent_dir, deadline=until):
                if marked:
                    reason, stage = "update_marker_present", "update_restore_fence"
                elif code_stamp() != expected_code_stamp:
                    reason, stage = "source_generation_changed", "generation_fence"
                else:
                    reason, stage = "restart_intent_active", "write_lock"
                record_writer_refusal(reason, stage)
                os.close(fd)
                return None
            return fd
    record_writer_refusal("run_lock_not_acquired", "write_lock")
    return None


RUN_LOCK_REFUSALS_NAME = "run_lock_refusals.json"
# a gap longer than this breaks the starvation chain (the fleet either
# recovered or stopped trying — either way it is a new episode)
_REFUSAL_CHAIN_GAP_S = 1800


def record_run_lock_refusal(data_dir: str, *, now: float | None = None) -> None:
    """Record collection lock contention even when the ledger is inaccessible."""
    now = time.time() if now is None else now
    first, consecutive = now, 1
    prior = read_run_lock_refusals(data_dir)
    if prior and 0 <= now - prior["last_at"] <= _REFUSAL_CHAIN_GAP_S:
        first, consecutive = prior["first_at"], prior["consecutive"] + 1
    state = {"first_at": first, "last_at": now, "consecutive": consecutive}
    with suppress(OSError):
        atomic_write(os.path.join(data_dir, RUN_LOCK_REFUSALS_NAME),
                     lambda f: json.dump(state, f), mode=0o600)


def clear_run_lock_refusals(data_dir: str) -> None:
    """A successful collection lock acquisition ends the starvation chain."""
    with suppress(OSError):
        os.unlink(os.path.join(data_dir, RUN_LOCK_REFUSALS_NAME))


def read_run_lock_refusals(data_dir: str) -> dict | None:
    """Read only bounded, valid observations from this private marker."""
    try:
        state = read_json_nofollow(os.path.join(data_dir, RUN_LOCK_REFUSALS_NAME), 2048)
    except (OSError, ValueError, RecursionError):
        return None
    if (isinstance(state, dict)
            and finite_number(state.get("first_at")) and finite_number(state.get("last_at"))
            and 0 <= state["first_at"] <= state["last_at"]
            and type(state.get("consecutive")) is int and state["consecutive"] > 0):
        return state
    return None

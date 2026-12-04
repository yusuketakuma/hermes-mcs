"""クラウド backlog worker の子プロセスを、メモリの余裕と送信の許可に合わせて起動・回収する。"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time

from cloud_backlog_locks import _lock
from run_log_install import current_helper, helper_path


_WORKER_BYTES = 256 * 1024 * 1024
_QUICK_EXIT_S = 60
_RESTART_BACKOFF_MAX_S = 600


def memory_headroom():
    """Return free bytes above the foreground reserve, or None while memory is unobservable."""
    try:
        if sys.platform == "darwin":
            import llm_availability
            if llm_availability.memory_pressure_critical():
                return -1
            env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
            total = int(subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True,
                                       text=True, timeout=2, check=True, env=env).stdout.strip())
            output = subprocess.run(["/usr/bin/memory_pressure", "-Q"], capture_output=True,
                                    text=True, timeout=2, check=True, env=env).stdout
            match = re.search(r"System-wide memory free percentage:\s*(\d+)%", output)
            if match is None or not 0 <= int(match[1]) <= 100:
                return None
            available, reserve = total * int(match[1]) // 100, total // 10
        else:
            values = dict(re.findall(r"^(MemAvailable|MemTotal):\s*(\d+) kB$",
                                     Path("/proc/meminfo").read_text(), re.M))
            total, available = int(values["MemTotal"]) * 1024, int(values["MemAvailable"]) * 1024
            # Small Linux standalone hosts keep at least 1 GiB for foreground work.
            reserve = max(1 << 30, total // 10)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None
    if total <= 0 or not 0 <= available <= total:
        return None
    return available - reserve


def memory_workers(limit):
    """Bound the pool by the shared memory headroom at 256 MiB per worker."""
    headroom = memory_headroom()
    return 0 if headroom is None else max(0, min(limit, headroom // _WORKER_BYTES))


# Context children serialize on the patient selection lock, so more than two only wait on it.
CONTEXT_WORKERS_MAX = 2
# Start at most this many children per decision, so their resident memory reaches the next sample.
SPAWN_PER_DECISION = 2


def _live_children(pool):
    return sum(child.poll() is None for child in pool.children)


def context_workers(limit, backlog_open):
    """Context children ``max_concurrency`` allows: at most two, and one fewer while a
    stored-message window is open, so its workers keep at least one place when the limit is small."""
    return min(CONTEXT_WORKERS_MAX, limit - 1 if backlog_open and limit > 1 else limit)


def _backlog_admission(root, cfg, settings, ledger, route):
    """Return an optional message restriction and the reason work must wait.

    A primary stopped for its account or key already yields to a usable alternate
    in ``resolve_profile``; only a primary held by a cap or other shared wait keeps
    new work waiting, while open QC attempts on another provider resume."""
    import cloud_policy
    import cloud_profile_contract
    selection, errors = cloud_profile_contract.resolve_profile(
        cfg, route=route, purpose="backlog", root=root, ledger=ledger, ordered=True)
    if selection is not None and not errors:
        return None, None
    reason = errors[0] if errors else "cloud_profile_unavailable"
    if (ledger is None or selection is None or cloud_policy.cloud_config(cfg)[0]["provider"] != "auto"
            or not cloud_policy.reextract_planned(settings)
            or not any(name != selection["provider"] and cloud_policy.provider_key(name, root)
                       for name in settings["provider_order"])):
        return None, reason

    try:
        allowed = _resumable_qc_ids(root, cfg, settings, ledger)
    except sqlite3.Error:
        return None, "window_history_unverified"
    return (allowed, None) if allowed else (None, reason)


def _resumable_qc_ids(root, cfg, settings, ledger):
    """New requests wait for a primary held by a cap. An open QC attempt already owns its provider."""
    import cloud_policy
    import cloud_profile_contract
    from extract_llm_qc import _open_attempt_contracts
    from extract_llm_store import _open_cloud_attempts
    allowed = set()
    for row in _open_cloud_attempts(ledger.db):
        if not cloud_policy.in_scope(settings, "reextract", row["project_id"]):
            continue
        pins = _open_attempt_contracts(ledger.db, row)
        if not pins or not pins[0] or any(pin != pins[0] for pin in pins):
            continue
        state = cloud_profile_contract.resolve_contract(cfg, pins[0], route="reextract", purpose="backlog",
                                              root=root, ledger=ledger, wait=False)
        if state.state == "usable" and cloud_policy.in_scope(state.settings, "reextract", row["project_id"]):
            allowed.add(row["message_id"])
    return allowed


def backlog_admits(root, cfg, settings, ledger):
    """Whether a reopened stored-message window, its key and its profile let backlog workers run."""
    import cloud_policy
    if settings["mode"] != "on":
        return False
    extract_open = cloud_policy.reextract_planned(settings)
    semantic_open = ("semantic_backlog" in settings["routes"]
                     and cloud_policy.semantic_backlog_window(settings))
    if not (extract_open or semantic_open) or not cloud_policy.selected_key(root):
        # Existing workers settle paid carry before retiring.
        return False
    _, reason = _backlog_admission(root, cfg, settings, ledger,
                                   "reextract" if extract_open else "semantic_backlog")
    return reason is None


def _backlog_open(root, cfg, settings, ledger):
    """``backlog_admits`` for the context side: an error there is the stored-message pool's to
    report, and never stops or retires a context child, so it reads as closed."""
    try:
        return backlog_admits(root, cfg, settings, ledger)
    except Exception:
        return False


def capacity_reduced(index, limit, reserved=0):
    """Whether an indexed worker is past the pool's memory target less the ``reserved`` places
    another pool keeps; one worker of hysteresis on the memory sample, because its own resident
    memory is in it, and none on the exact reserved places."""
    capacity = memory_workers(limit)
    return index >= min(limit, capacity + bool(capacity)) - reserved


class CloudBacklogPool:
    """Own child processes only while the normal lane-2 resident is alive."""
    def __init__(self, root, *, context_only=False):
        self.root = Path(root)
        self.context_only = context_only
        self.children = []
        self.indices = {}
        self.started = {}
        self.quick_exits = 0
        self.retry_at = 0.0
        self.lock = None
        self.last_sync = 0.0
        self.failed = False
        self.ramping = False
        self.admitted = False
        self.spawned = 0
        self.share = CONTEXT_WORKERS_MAX
        self.reserved = 0
        # The context pool's owner also keeps the stored-message workers of a
        # bounded reopening: they spawn only while that window is open.
        self.backlog = CloudBacklogPool(root) if context_only else None

    def sync(self, cfg, *, ledger=None):
        """Return True only when a pass finished and no pool in the chain is
        in a failure streak; a throttled return decided nothing. The owner
        reads this, not ``last_sync``: a nested pool that raised is throttled
        on the next call, and the outer pass alone must not count as recovery."""
        # Both pools share one memory target and the context children come first:
        # the owner decides first, and the stored-message workers get only what
        # the context pool's share leaves.
        # One per-decision start budget covers both pools.
        decided = self._sync(cfg, ledger, None, SPAWN_PER_DECISION)
        if self.backlog is not None:
            decided = self.backlog._sync(cfg, ledger, self._context_share,
                                         SPAWN_PER_DECISION - self.spawned) or decided
        return decided and not (self.failed or (self.backlog is not None and self.backlog.failed))

    def _context_share(self, memory):
        """Workers of a shared memory target of ``memory`` this context pool keeps: its live
        children, and while it admits at least its full share, so a restart keeps its place."""
        live = _live_children(self)
        return max(live, min(self.share, memory)) if self.admitted else live

    def _sync(self, cfg, ledger, reserve, starts):
        now = time.monotonic()
        if now - self.last_sync < 10:
            # A throttled pool keeps the starts of its last decision in the shared budget.
            return False
        self.last_sync = now
        self.spawned = 0
        try:
            self._decide(cfg, ledger, now, reserve, starts)
        except Exception:
            self.failed = True
            raise
        self.failed = False
        return True

    def _decide(self, cfg, ledger, now, reserve, starts):
        """Start up to ``starts`` children toward the memory target less what ``reserve(memory)``
        keeps for another pool."""
        import cloud_inference
        import cloud_policy
        settings = cloud_inference.resolve_cloud_settings(cfg)
        self._reap(now)
        self.admitted = False
        ramping, self.ramping = self.ramping, False
        if not self._admits(cfg, settings, ledger):
            # Children retire by policy while the gate is closed: those exits
            # are not crashes and never delay a restart once it reopens.
            self.quick_exits, self.retry_at = 0, 0.0
            return
        directory = self.root / "data"
        if self.lock is None:
            self.lock = _lock(directory / ("context_pool.lock" if self.context_only else "cloud_pool.lock"))
            if self.lock is None:
                return
        self.admitted = True
        self._reap(now)
        memory = memory_workers(settings["max_concurrency"])
        reserved = reserve(memory) if reserve is not None else 0
        freed, self.reserved = reserved < self.reserved, reserved
        target = max(0, memory - reserved)
        if self.context_only:
            # A fixed cap whose share the stored-message workers already leave free:
            # no hysteresis, or a pool down to one child of two would never refill.
            backlog_open = _backlog_open(self.root, cfg, settings, ledger)
            self.share = context_workers(settings["max_concurrency"], backlog_open)
            target = min(target, self.share)
            if not backlog_open and self.backlog is not None:
                # Stored-message workers left over from a closed window (settling paid carry,
                # or waiting out a spend hold) keep their places until they retire.
                target = min(target, max(0, memory - _live_children(self.backlog)))
        elif (self.children and target > 0 and abs(target - len(self.children)) <= 1 and not ramping
              and not freed and memory < settings["max_concurrency"]):
            # Keep one worker of hysteresis: its resident memory changes the sample. Only the
            # memory sample is noisy: a target capped by max_concurrency, or raised by a share
            # another pool just freed, is exact. A pool still ramping up was cut short by the
            # per-decision cap.
            target = min(settings["max_concurrency"], len(self.children))
        if target <= len(self.children) or now < self.retry_at:
            return
        helper = current_helper(self.root, installed=helper_path)
        count = target - len(self.children)
        self.ramping = count > starts
        for _ in range(max(0, min(count, starts))):
            index = next(i for i in range(32) if i not in self.indices.values())
            child = subprocess.Popen(
                [sys.executable, "-I", helper, "exec", "--data-dir", str(directory), "--",
                 sys.executable, str(Path(__file__).resolve().with_name("cloud_backlog.py")), "--parent", str(os.getpid()),
                 "--index", str(index), *(["--context-only"] if self.context_only else [])],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, env={**os.environ, cloud_policy.BACKLOG_WORKER_ENV: "0" if self.context_only else "1"})
            self.children.append(child)
            self.indices[child] = index
            self.started[child] = now
            self.spawned += 1

    def _admits(self, cfg, settings, ledger):
        """Return whether mode, routes, key, profile and budget let this pool start children."""
        if settings["mode"] != "on":
            # Workers retire at the idle boundary after paid carry is settled.
            return False
        if self.context_only:
            import patient_context_refresh
            if not patient_context_refresh.options(cfg)["enabled"]:
                return False
            # Cloud availability is decided inside run_due. A missing key or
            # a spend hold must not hide its existing local fallback/recovery.
            return True
        return backlog_admits(self.root, cfg, settings, ledger)

    def _reap(self, now):
        """Forget exited children; a child that exits right after starting backs off its restart."""
        alive = [p for p in self.children if p.poll() is None]
        lifetimes = [now - self.started.pop(child, float("-inf")) for child in self.children if child not in alive]
        if any(lifetime >= _QUICK_EXIT_S for lifetime in lifetimes):
            self.quick_exits, self.retry_at = 0, 0.0
        elif lifetimes:
            # Children that exit together are one failure, not one per child.
            self.quick_exits += 1
            self.retry_at = now + min(_RESTART_BACKOFF_MAX_S, 10 * 2 ** min(self.quick_exits, 6))
        self.children = alive
        self.indices = {p: index for p, index in self.indices.items() if p in alive}

    def close(self):
        if self.backlog is not None:
            self.backlog.close()
        for child in self.children:
            if child.poll() is None:
                child.terminate()
        until = time.monotonic() + 5
        for child in self.children:
            try:
                child.wait(timeout=max(0.1, until - time.monotonic()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=1)
        self.children = []
        self.indices = {}
        self.started = {}
        if self.lock is not None:
            os.close(self.lock)
            self.lock = None

"""Transport-neutral delivery worker — claim -> transport_begin ->
grant -> send -> transport_receipt, journaled at every phase.

Ordering contract (plan §4/§5): a claim marker is not a send grant;
the grant is durable runner-side before HTTP begins; ``started`` is
fsync'd before the request fires; ``result`` is fsync'd before the
receipt is published. Crashes land between those records and are
classified honestly on the next start — pre-HTTP grants settle as
``not_sent`` (journal integrity + the scope lock prove it), post-HTTP
silences stay ``unknown`` for an operator to resolve, and an in-flight
send is never retried by a new worker. (Inside one ``_perform`` call
discord.py would re-POST on 5xx/ECONNRESET, so every Discord create POST
runs under ``discord.delivery.single_post``, which stops a second POST unless the
previous answer was a 429 — verified for discord.py 2.7.1 only, other
versions fail closed as ``retry_policy_unknown``; edits and deletes are
not guarded. Slack strips its retry handlers; a 429 is resent once by
``adapters/slack/wire.py`` itself, only while the send authority still
allows it. See hermes_plugin/README.md.)

The transport's own wire calls live behind ``_perform`` and
``_perform_part``; everything around them — claims, grants, journals,
receipts, retries — is shared here. Spec/result scans and selected
publications use ``asyncio.to_thread``. Journal appends and registry
mutations remain synchronous, preserving their phase/durability order.
Journal growth and reconcile live in ``worker_journal``; dependent
render parts live in ``worker_parts`` (both mixed into DeliveryWorker).
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import time
from typing import Any

from . import envelopes, journal, paths, registry, routes, worker_journal
from . import spec as spec_mod
from .worker_parts import PartsMixin
from contextlib import suppress

POLL_S = 2.0
REPUBLISH_BEGIN_S = 60.0       # re-send the same begin if no result
RETRY_IN_FLIGHT_S = 15.0       # denied_in_flight re-begin backoff
SIGNAL_OFF_RETRY_S = 300.0     # denied_signal_notify_off re-claim backoff
MAX_BEGIN_RETRIES = 20         # shared cap on begin republishes and in_flight
                               # re-begins (each in_flight cycle spends 2)
CLAIM_STALE_S = 60.0           # orphan .claimed marker age before reclaim
EXPIRE_EVERY_S = 300.0         # registry TTL sweep cadence (TTLs are
                               # >= 10 min; modal/confirm/followup reads
                               # check expiry on access anyway)
STARTUP_RETRY_MAX_S = 300.0    # cap on the supervisor start-up retry backoff
STARTUP_STOP_CHECK_S = 8.0     # a backoff sleep re-checks stopping() this often,
                               # so a superseded supervisor frees its scope lock
                               # well inside a successor's handoff window

# HTTP statuses that prove the send was rejected outright — never
# committed server-side. Timeouts/cancellations are unknown instead.
NOT_SENT_STATUS = frozenset({400, 401, 403, 404, 405, 410})


def hook_unload(ctx, key, live: dict, hooked) -> None:
    """Register one host unload per (host, scope) that stops only the newest
    supervisor in ``live``; ``hooked`` is the caller's weak host -> keys map."""
    try:
        keys = hooked.setdefault(ctx, set())
    except TypeError:                # a host that cannot be weakly referenced
        keys = None
    if keys is not None and key in keys:
        return

    def unload():
        current = live.get(key)
        if current is not None and current._ctx is ctx:
            # a task cancelled before it ever ran skips its finally, so the
            # host's unload drops the entry itself
            del live[key]
            current.unload()
    ctx.on_unload(unload)
    if keys is not None:
        keys.add(key)


async def await_settled(coroutine, *, on_cancel=None):
    """Wait for owned I/O to finish even when its outer waiter is cancelled."""
    try:
        task = asyncio.create_task(coroutine)
    except BaseException:
        coroutine.close()
        raise
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
            if on_cancel is not None:
                on_cancel()
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class SendNotAdmitted(RuntimeError):
    """Current authority refused a write before it reached the transport."""

    def __init__(self, last_status=None, code=None):
        # ``code`` keeps a caller's fixed refusal code in str(exc) for logs.
        super().__init__(code or "current send authority unavailable")
        # A preceding 429 is an observed refusal, never an ambiguous send.
        self.status = 429 if last_status == 429 else None


def err_code(exc: BaseException) -> str:
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        return f"http_{status}"
    if isinstance(exc, SendNotAdmitted):
        return "denied_current_authority"
    return type(exc).__name__.lower()


def is_definitive_reject(exc: BaseException) -> bool:
    """A 4xx status is an explicit answer — the send never committed.
    Timeouts, disconnects and cancellations cannot prove that."""
    status = getattr(exc, "status", None)
    return (isinstance(exc, SendNotAdmitted)
            or isinstance(status, int) and status in NOT_SENT_STATUS)


async def _outcome_of(awaitable):
    """Attempt outcome for a past-the-wire call: CancelledError stays
    unknown-by-omission (re-raised), a definitive reject is not_sent,
    every other failure is unknown — journaled fact, never a resend."""
    try:
        return await awaitable
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if is_definitive_reject(exc):
            return {"result": "not_sent", "error_code": err_code(exc)}
        return {"result": "unknown", "error_code": err_code(exc)}


async def retry_startup(step, stopping, log) -> bool:
    """Run a supervisor's start-up ``step`` (reconcile, workspace bind)
    until it returns True, with capped backoff. A transient network or
    disk blip at gateway start must not stop delivery until the next
    gateway restart. False only once ``stopping()`` turns true."""
    wait = POLL_S
    while not stopping():
        try:
            if await step():
                return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log("startup_retry", error=type(exc).__name__)
        slept = 0.0
        while slept < wait and not stopping():
            nap = min(wait - slept, STARTUP_STOP_CHECK_S)
            await asyncio.sleep(nap)
            slept += nap
        wait = min(wait * 2, STARTUP_RETRY_MAX_S)
    return False


class DeliveryWorker(worker_journal.JournalMixin, PartsMixin):
    """The durable claim/grant/send/receipt loop; a transport subclass
    supplies ``_perform`` and any companion-message bookkeeping."""

    transport = "discord"   # runner default; transports override
    # the transport's on-disk layout — every state read (journal view,
    # scope lock) and write must resolve through this one hook
    _notify_dirs = staticmethod(paths.notify_dirs)

    def __init__(self, *, bot: Any, settings: dict,
                 root: str, reg: registry.Registry,
                 worker_id: str, log) -> None:
        self._bot = bot
        self._settings = settings
        self._root = root
        self._dirs = self._notify_dirs(root)
        self._reg = reg
        self._worker_id = worker_id
        self._log = log
        self._lock_fd = None
        self._stopping = False
        self.send_admitted = None
        self._journal_incomplete = False
        self._segment = 0
        # every per-tick journal read (part dedupe, resume, spent/started
        # checks) reads only what was appended since the last one — a
        # full scan per card was O(n^2) over a burst. Only this worker's
        # single task refreshes it, never two threads at once.
        self._jview = journal.ScanCache(self._dirs["state"])
        self._rejected: dict[str, str] = {}   # delivery_id -> logged error
        # delivery_id -> no fresh claim before this time (signals off);
        # in-memory: a restart costs one extra denied begin, bounded
        self._retry_after: dict[str, float] = {}
        self._next_expire = 0.0               # first tick sweeps at once
        self._next_reconcile = time.monotonic() + worker_journal.RECONCILE_EVERY_S

    # -- scope lock --------------------------------------------------

    def scope(self) -> dict:
        d = {"profile": self._settings.get("profile"),
             "application_id": self._settings.get("application_id"),
             "channel_id": self._settings.get("channel_id")}
        if self._settings.get("guild_id"):
            d["guild_id"] = self._settings["guild_id"]
        return d

    def acquire_scope_lock(self) -> bool:
        """fcntl lock keyed on the bound app — one live sender per app,
        process-wide. Multi-route workers share that app across channels;
        the channel is deliberately absent here so a duplicate supervisor
        cannot claim the same route set from a second primary channel."""
        self._ensure_dirs()
        scope = self.scope()
        legacy_path = os.path.join(self._dirs["state"],
                                   f"send-{registry.scope_key(scope)}.lock")
        fd = os.open(legacy_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        app_scope = {key: value for key, value in scope.items()
                     if key != "channel_id"}
        app_path = os.path.join(self._dirs["state"],
                                f"send-app-{registry.scope_key(app_scope)}.lock")
        try:
            app_fd = os.open(app_path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            return False
        try:
            fcntl.flock(app_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(app_fd)
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            return False
        self._lock_fd = fd
        self._app_lock_fd = app_fd
        return True

    def _ensure_dirs(self) -> None:
        paths.ensure_dirs(self._root, self._dirs)

    def release_scope_lock(self) -> None:
        if getattr(self, "_app_lock_fd", None) is not None:
            with suppress(OSError):
                fcntl.flock(self._app_lock_fd, fcntl.LOCK_UN)
            os.close(self._app_lock_fd)
            self._app_lock_fd = None
        if self._lock_fd is not None:
            with suppress(OSError):
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            os.close(self._lock_fd)
            self._lock_fd = None

    async def wait_scope_lock(self, timeout: float, give_up,
                              handoff=lambda: False) -> bool:
        """Poll for the scope lock up to ``timeout`` seconds — a dying
        predecessor releases it within the window, but a live foreign
        owner is never raced. ``give_up()`` aborts early; while
        ``handoff()`` says an in-process predecessor that was told to stop
        still runs, the wait outlasts the window (that owner is leaving)."""
        deadline = time.monotonic() + timeout
        extended = False
        while not self.acquire_scope_lock():
            if give_up():
                self._log("scope_lock_unavailable")
                return False
            if time.monotonic() >= deadline:
                if not handoff():
                    self._log("scope_lock_unavailable")
                    return False
                if not extended:
                    extended = True
                    self._log("scope_lock_handoff_wait")
            await asyncio.sleep(0.25)
        return True

    # -- claim scan ----------------------------------------------------

    def _spec_files(self) -> list:
        try:
            names = sorted(n for n in os.listdir(self._dirs["render"])
                           if n.endswith(".json"))
        except OSError:
            return []
        return [os.path.join(self._dirs["render"], n) for n in names]

    @staticmethod
    def _claim_path(spec_path: str) -> str:
        return spec_path + ".claimed"

    def _ours(self, delivery: dict) -> bool:
        """Only claim specs addressed to one of this worker app's routes."""
        return routes.owns(self._settings, self.transport, delivery)

    async def _claim_spec(self, spec_path: str, spec: dict) -> None:
        """Write the claim marker, journal it, register the claim and
        publish the transport_begin — in that order."""
        attempt_id = registry.new_attempt_id()
        claim = {"attempt_id": attempt_id, "worker_id": self._worker_id,
                 "spec": spec, "payload_hash": envelopes.payload_hash(spec),
                 "spec_path": spec_path,
                 "phase": "begin_sent", "begin_at": time.time(),
                 "begin_retries": 0}
        marker = {"worker_id": self._worker_id,
                  "attempt_id": attempt_id, "at": time.time()}
        raw = envelopes.canonical(marker)
        await asyncio.to_thread(
            self._write_marker, self._claim_path(spec_path), raw)
        self._journal("claimed", attempt_id=attempt_id,
                      delivery_id=spec["delivery_id"],
                      render_rev=spec["render_rev"],
                      op=spec["op"], worker_id=self._worker_id)
        # button token context from the spec itself — works before the
        # next snapshot carries the fresh tokens
        self._reg.put_tokens(spec_mod.token_map(spec))
        self._reg.claim(spec["delivery_id"], claim)
        await self._publish_begin(claim)

    @staticmethod
    def _write_marker(path: str, raw: bytes) -> None:
        paths.atomic_write(path, raw, tmp_prefix=".claim-",
                           dir_fsync=False)

    async def _publish_begin(self, claim: dict) -> None:
        # republish re-sends the SAME envelope/command_id — the runner
        # answers a replayed begin_command_id with the existing attempt
        # (idempotent), while a new command_id for the same attempt_id
        # would be an attempt_id_conflict
        env = claim.get("begin_env") or envelopes.transport_begin(claim)
        claim["begin_env"] = env
        claim["begin_cid"] = env["command_id"]
        claim["begin_at"] = time.time()
        await asyncio.to_thread(
            envelopes.publish_command, self._dirs["cmd_int"], env)
        self._journal("begin", attempt_id=claim["attempt_id"],
                      delivery_id=claim["spec"]["delivery_id"],
                      command_id=env["command_id"],
                      begin_envelope=env,
                      receipt_envelope=envelopes.transport_receipt(
                          claim, "unknown"))
        self._reg.claim(claim["spec"]["delivery_id"], claim)

    # -- result file ----------------------------------------------------

    def _read_begin_result(self, claim: dict) -> dict | None:
        cid = claim.get("begin_cid")
        if not cid:
            return None
        return paths.read_result(self._dirs["cmd_results"], cid)

    def _verify_grant(self, claim: dict, result: dict) -> bool:
        """The grant is only ours if every echoed identity field matches
        the claim — a grant for a different attempt/spec must not send."""
        spec = claim["spec"]
        if result.get("attempt_id") != claim["attempt_id"]:
            return False
        if result.get("worker_id") != self._worker_id:
            return False
        if str(result.get("delivery_id")) != str(spec["delivery_id"]):
            return False
        if result.get("render_rev") != spec["render_rev"]:
            return False
        if result.get("payload_hash") != claim["payload_hash"]:
            return False
        return result.get("route_epoch") == spec["delivery"]["route_epoch"]

    # -- transport edges (subclasses override) --------------------------

    async def _pre_send(self, claim: dict) -> dict | None:
        """A transport-specific pre-HTTP refusal, or None to send."""
        return None

    def _resumable_result(self, row: dict) -> bool:
        """Whether one journaled result is a resumable hold, not a spent send."""
        return False

    def _terminal_dead(self, claim: dict) -> bool:
        """Whether a settled primary claim may never be claimed again."""
        return True

    async def _perform(self, claim: dict) -> dict:
        """One HTTP attempt. Returns {result, message_id?, error_code?}.
        Only a definitive rejection maps to not_sent; anything that can
        have committed is unknown (§4)."""
        raise NotImplementedError

    # -- the per-claim step ----------------------------------------------

    async def _step_begin(self, claim: dict) -> None:
        """begin_sent phase: read the grant decision, retry or settle,
        and on grant fall through so the send happens in the same tick."""
        spec = claim["spec"]
        now = time.time()
        if now < claim.get("retry_at", 0):
            return
        result = await asyncio.to_thread(
            self._read_begin_result, claim)
        if result is None:
            if now - claim.get("begin_at", now) > REPUBLISH_BEGIN_S \
                    and claim.get("begin_retries", 0) \
                    < MAX_BEGIN_RETRIES:
                claim["begin_retries"] += 1
                await self._publish_begin(claim)   # same command_id
            return
        if not result.get("granted"):
            self._journal("denied",
                          attempt_id=claim["attempt_id"],
                          delivery_id=spec["delivery_id"],
                          error=result.get("error"))
            error = str(result.get("error") or "")
            # +1: the re-begin this stages is itself a republish, which
            # the result-None branch only sends below the cap
            if error == "denied_in_flight" \
                    and claim["begin_retries"] + 1 < MAX_BEGIN_RETRIES:
                # another attempt owns the card — a re-begin needs a
                # fresh attempt_id AND a fresh envelope (the stored
                # begin_env still carries the dead attempt_id and
                # re-sending it just replays the same denial)
                claim["begin_retries"] += 1
                claim["attempt_id"] = registry.new_attempt_id()
                claim["begin_env"] = None
                claim["begin_cid"] = None
                claim["begin_at"] = 0
                claim["retry_at"] = now + RETRY_IN_FLIGHT_S
                self._reg.claim(spec["delivery_id"], claim)
                return
            # transient denials — the queued render stays legitimate,
            # so no dead tombstone. interactive_off / restore_pending
            # are also held by the flags check in tick(); signal_notify_off
            # is not in flags, so hold re-claims for SIGNAL_OFF_RETRY_S —
            # every denied begin is a durable runner attempt row.
            if error == "denied_signal_notify_off":
                self._retry_after[spec["delivery_id"]] = \
                    now + SIGNAL_OFF_RETRY_S
            await self._drop_claim(
                claim, dead=error not in (
                    "denied_interactive_off",
                    "denied_restore_pending",
                    "denied_restore_hold",
                    "denied_signal_notify_off"))
            return
        if not self._verify_grant(claim, result):
            self._journal("denied",
                          attempt_id=claim["attempt_id"],
                          delivery_id=spec["delivery_id"],
                          error="grant_mismatch")
            await self._drop_claim(claim)
            return
        self._journal("granted",
                      attempt_id=claim["attempt_id"],
                      delivery_id=spec["delivery_id"],
                      correlation=spec["delivery"]["correlation"])
        claim["phase"] = "granted"
        self._reg.claim(spec["delivery_id"], claim)
        # fall through — the send happens in the same tick

    async def _send_allowed(self, spec: dict | None = None) -> bool:
        flags = await asyncio.to_thread(paths.read_flags, self._root)
        if flags.get("restore_holds_unreadable"):
            return False           # hold list corrupt — cannot prove unheld
        held = flags.get("held_delivery_ids")
        if spec is not None and isinstance(held, list) \
                and spec["delivery_id"] in held:
            return False           # unreleased restore hold — spec kept
        return (not self._stopping and not self._journal_incomplete
                and (self.send_admitted is None or self.send_admitted())
                and paths.route_open(
                    flags, self.transport,
                    None if spec is None else spec["delivery"]["route_epoch"],
                    check_epoch=spec is not None, int_epoch=True,
                    default_transport="discord",
                    scope=(self.scope() if spec is None or not spec["delivery"].get("channel_id")
                           else spec["delivery"])))

    def _retry_gate(self, spec):
        """Recheck live authority; a retry also needs the runner's live spec."""
        async def allowed(*, retry=True):
            if not await self._send_allowed(spec):
                return False
            def current():
                try:
                    with open(os.path.join(self._dirs["render"], spec["delivery_id"] + ".json"),
                              encoding="utf-8") as stream:
                        live = json.load(stream)
                    return live == spec
                except (OSError, ValueError, TypeError, RecursionError):
                    return False
            return await asyncio.to_thread(current)
        return allowed

    async def _step_claim(self, claim: dict, *, allow_parts: bool = True) -> None:
        spec = claim["spec"]
        if claim["phase"] == "begin_sent":
            await self._step_begin(claim)
        if claim["phase"] == "granted":
            if not await self._send_allowed(spec):
                return
            preflight = await self._pre_send(claim)
            if preflight is not None:
                # A refusal decided before the wire needs no started witness:
                # the result/receipt itself is the complete factual record.
                claim["outcome"] = preflight
                claim["phase"] = "result"
            else:
                # fsync'd BEFORE the HTTP request — the single line that
                # separates provable-not-sent from honest-unknown on crash
                self._journal("started",
                              attempt_id=claim["attempt_id"],
                              delivery_id=spec["delivery_id"],
                              correlation=spec["delivery"]["correlation"])
                claim["phase"] = "started"
                outcome = await _outcome_of(self._perform(claim))
                # Move past HTTP before any fallible journal/receipt I/O. A
                # retry settles this outcome; it must never call the transport
                # again.
                claim["outcome"] = outcome
                claim["phase"] = "result"
        if claim["phase"] == "started":
            claim["outcome"] = {"result": "unknown",
                                "error_code": "worker_crash"}
            claim["phase"] = "result"
        if claim["phase"] == "result":
            outcome = claim["outcome"]
            self._journal("result",
                          attempt_id=claim["attempt_id"],
                          delivery_id=spec["delivery_id"],
                          result=outcome["result"],
                          message_id=outcome.get("message_id"),
                          error_code=outcome.get("error_code"))
            env = envelopes.transport_receipt(
                claim, outcome["result"],
                message_id=outcome.get("message_id"),
                error_code=outcome.get("error_code"),
                files=outcome.get("files"))
            await asyncio.to_thread(
                envelopes.publish_command, self._dirs["cmd_int"], env)
            self._journal("receipt",
                          attempt_id=claim["attempt_id"],
                          delivery_id=spec["delivery_id"],
                          result=outcome["result"])
            if spec["op"] == "update" and outcome["result"] == "delivered":
                # the edit replaced the message's buttons — the old
                # tokens' context can never be clicked again. Only on a
                # proven edit: not_sent/unknown leave the old view live.
                self._reg.prune_card_tokens(spec_mod.token_map(spec))
            claim["phase"] = "settled"
        if claim["phase"] == "settled":
            outcome = claim.get("outcome") or {}
            mid = outcome.get("message_id")
            if allow_parts and outcome.get("result") == "delivered" and mid:
                if not await self._send_allowed(spec):
                    return
                await self._deliver_parts(claim, str(mid))
            await self._drop_claim(claim, dead=self._terminal_dead(claim))

    async def _drop_claim(self, claim: dict, dead: bool = True) -> None:
        spec = claim["spec"]
        with suppress(OSError):
            await asyncio.to_thread(
                os.unlink, self._claim_path(claim["spec_path"]))
        if dead:
            self._reg.drop_claim(spec["delivery_id"])
        else:
            # transient drop — release the claim but leave the
            # delivery_id alive so a later tick may re-claim it
            self._reg.release_claim(spec["delivery_id"])

    # -- one poll tick ---------------------------------------------------

    def _scan_specs(self) -> list:
        """Sync part of the tick — directory scan + parse + validate.
        Returns [(path, spec)] for claimable specs; rejected specs are
        logged and skipped (never half-parsed into a send)."""
        out = []
        rejected = {}
        for path in self._spec_files():
            try:
                with open(path, "rb") as handle:
                    spec = json.loads(handle.read().decode("utf-8"))
            except (ValueError, RecursionError):
                # publication is atomic — a readable file that fails to
                # parse is permanently corrupt; quarantine instead of
                # re-reading it every tick (the runner re-publishes a
                # queued render whose spec vanished)
                self._log("spec_corrupt",
                          delivery_id=os.path.basename(path)[:-5])
                with suppress(OSError):
                    os.replace(path, path + ".invalid")
                continue
            except OSError:
                continue                       # transient — next tick
            try:
                self._validate_spec(spec)
            except ValueError as e:
                # held, not sent — logged once per spec rather than every
                # tick (an outdated worker keeps rejecting until restart)
                delivery_id = os.path.basename(path)[:-5]
                rejected[delivery_id] = str(e)
                if self._rejected.get(delivery_id) != str(e):
                    self._log("spec_rejected", delivery_id=delivery_id,
                              error=str(e))
                continue
            if self._ours(spec["delivery"]):
                out.append((path, spec))
        self._rejected = rejected
        return out

    def _validate_spec(self, spec: dict) -> None:
        spec_mod.validate(spec)

    async def _fresh_claim(self, path: str, spec: dict,
                           now: float) -> dict | None:
        """Claim a live spec — an orphan marker (no registry claim) must
        age past CLAIM_STALE_S first, or it could still belong to a
        just-started peer whose lock acquisition we can't see."""
        delivery_id = spec["delivery_id"]
        marker = self._claim_path(path)
        if await asyncio.to_thread(os.path.exists, marker):
            # the scope lock makes us the only live sender, so a marker
            # without a registry claim is an orphan left by a worker
            # that died mid-claim.
            try:
                st = await asyncio.to_thread(os.stat, marker)
            except OSError:
                st = None
            if st is None:
                return None                     # vanished — next tick
            if now - st.st_mtime < CLAIM_STALE_S:
                return None                     # fresh claim in flight
            try:
                await asyncio.to_thread(os.unlink, marker)
            except OSError:
                return None                     # vanished — next tick
            self._log("claim_stale_reclaimed", delivery_id=delivery_id)
        try:
            await self._claim_spec(path, spec)
        except OSError as e:
            self._log("claim_failed", delivery_id=delivery_id,
                      error=type(e).__name__)
            return None
        return self._reg.claimed(delivery_id)

    async def _resume_dead(self, resume: list) -> None:
        """dead specs whose dependent parts never finished get their
        unjournaled remainder driven once per tick — journal phases
        dedupe everything already proven."""
        if not resume:
            return
        records = await asyncio.to_thread(self._jview.refresh)
        card_message_ids, invalid = await asyncio.to_thread(journal.primary_results, records)
        part_owners = None
        if any(spec_mod.post_scoped(spec)
               and any(p.get("prior_remote_id")
                       for p in spec.get("parts", {}).get("manifest", ()))
               for spec in resume):
            part_owners = await asyncio.to_thread(self._part_owners, records, card_message_ids)
        for spec in resume:
            try:
                if spec["delivery_id"] in invalid:
                    raise ValueError("card_result_timestamp_invalid")
                await self._resume_parts(spec, records,
                                         card_message_ids=card_message_ids,
                                         part_owners=part_owners)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._log("parts_resume_error",
                          delivery_id=spec["delivery_id"],
                          error=type(e).__name__)

    async def _settle_orphan_claims(self, live_ids: set) -> None:
        """settle claims whose spec vanished mid-flight — the runner
        may have cancelled the render; a granted attempt must not hang
        as an unsettled row forever."""
        for delivery_id, claim in self._reg.claims().items():
            if delivery_id in live_ids:
                continue
            try:
                await self._settle_orphan_claim(delivery_id, claim)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Keep damaged/uncertain state for recovery; one orphan
                # must not prevent later healthy claims from settling.
                self._log("orphan_claim_error", delivery_id=delivery_id,
                          error=type(exc).__name__)

    async def _settle_orphan_claim(self, delivery_id: str, claim: dict) -> None:
        """Settle one withdrawn spec without lending uncertainty a resend."""
        if claim["phase"] in ("started", "result", "settled"):
            await self._step_claim(claim, allow_parts=False)
            return
        if claim["phase"] == "begin_sent":
            result, code = "not_sent", "spec_withdrawn"
        elif claim["phase"] == "granted":
            started = await asyncio.to_thread(
                self._started, claim)
            result = "unknown" if started else "not_sent"
            code = "spec_withdrawn" if not started \
                else "worker_crash"
        else:
            raise ValueError("orphan_claim_phase_invalid")
        env = envelopes.transport_receipt(
            claim, result, error_code=code)
        try:
            await asyncio.to_thread(
                envelopes.publish_command,
                self._dirs["cmd_int"], env)
            self._journal("receipt",
                          attempt_id=claim["attempt_id"],
                          delivery_id=delivery_id,
                          result=result, error_code=code)
        except OSError:
            return                           # keep claim — retry next
        await self._drop_claim(claim)

    async def tick(self) -> None:
        if self._stopping:
            return
        await self._periodic_reconcile()
        now = time.time()
        scanned = await asyncio.to_thread(self._scan_specs)
        # the runner-published flag is the cheap local kill switch —
        # Skip new claims while stopped. In-flight claims may settle,
        # but every primary/part send rechecks the current flags too.
        claimable = await self._send_allowed()
        live_ids = set()
        # batch registry saves across the whole pass — one flush per
        # tick instead of ~3 full-file rewrites per claim (RC20: the
        # O(n^2) serialization was the delivery bottleneck at 1k cards)
        with self._reg.batch():
            if now >= self._next_expire:
                # an O(registry) walk whose every hit rewrites the whole
                # file — once per EXPIRE_EVERY_S, not every 2s poll
                self._reg.expire(keep={spec["delivery_id"]
                                       for _, spec in scanned})
                self._next_expire = now + EXPIRE_EVERY_S
            resume = []
            spent = None
            for path, spec in scanned:
                delivery_id = spec["delivery_id"]
                live_ids.add(delivery_id)
                if self._reg.is_dead(delivery_id) \
                        and self._reg.claimed(delivery_id) is None:
                    if not self._reg.parts_done(delivery_id):
                        resume.append(spec)
                    continue          # dropped claims never re-claim
                claim = self._reg.claimed(delivery_id)
                if claim is None and (
                        not claimable
                        or now < self._retry_after.get(delivery_id, 0)):
                    continue
                if claim is None:
                    if spent is None:
                        # one journal read per tick, only when a fresh
                        # claim is actually on the table
                        spent = await asyncio.to_thread(
                            self._spent_deliveries)
                    if delivery_id in spent:
                        # a delivery_id never re-begins once its card
                        # send started — seeing its spec claimable again
                        # means the DB was rewound (a restore without
                        # the restore_pending marker, after the dead
                        # tombstone expired). Fence it; the spec stays
                        # for operator reconcile.
                        self._log("restore_suspect",
                                  delivery_id=delivery_id)
                        self._reg.mark_dead(delivery_id)
                        continue
                    if self.send_admitted is not None and not self.send_admitted():
                        continue
                    claim = await self._fresh_claim(path, spec, now)
                if claim is not None:
                    try:
                        await self._step_claim(claim)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        self._log("claim_step_error",
                                  delivery_id=delivery_id,
                                  error=type(e).__name__)
            if resume:
                await self._resume_dead(resume)
            await self._settle_orphan_claims(live_ids)
        self._retry_after = {k: v for k, v in self._retry_after.items()
                             if k in live_ids and v > now}
        await self.maintain_journal()

    def _spent_deliveries(self) -> set:
        """delivery_ids whose card attempt the journal shows started or
        resulted — dependent-part rows excluded. A resumable pre-HTTP hold
        result alone does not spend the delivery."""
        rows = {}
        for row in journal.all_rows(self._jview.refresh()):
            if row.get("phase") in ("started", "result") and not row.get("part_id"):
                rows.setdefault(str(row.get("delivery_id")), []).append(row)
        return {delivery_id for delivery_id, items in rows.items()
                if any(not self._resumable_result(row) for row in items)}

    def _started(self, claim: dict) -> bool:
        """Conservative check — 'granted' phase means journal 'started'
        is either written or imminent; anything else is unknown."""
        rows = self._jview.refresh().get(claim["attempt_id"], [])
        return any(r.get("phase") == "started" for r in rows)

    def stop(self) -> None:
        self._stopping = True


class WorkspaceDeliveryWorker(DeliveryWorker):
    """Slack / LINE WORKS: one workspace (``team_id``) pins the whole
    delivery scope, compared exactly; a grant must echo this transport
    and workspace. Discord keeps the guild-aware defaults above."""

    SCOPE_KEYS = ("transport", "profile", "application_id",
                  "team_id", "channel_id")

    def scope(self) -> dict:
        return {key: self._settings[key] for key in self.SCOPE_KEYS}

    def _ours(self, delivery: dict) -> bool:
        return routes.owns(self._settings, self.transport, delivery)

    def _verify_grant(self, claim: dict, result: dict) -> bool:
        return (super()._verify_grant(claim, result)
                and result.get("transport") == self.transport
                and result.get("team_id") == self._settings["team_id"])

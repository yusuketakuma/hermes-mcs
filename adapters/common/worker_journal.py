"""配信 worker の journal 記録・増加抑制・起動時と定期の照合を担う mixin。

``DeliveryWorker`` が継承し、claim/scan/transport 側の ``_ours``・
``_spec_files``・``_drop_claim`` は worker 本体から ``self`` 経由で使う。
"""
from __future__ import annotations

import asyncio
import os
import time

from . import envelopes, journal, paths

JOURNAL_SEGMENT_BYTES = 8 << 20  # rotate the live journal segment past this
RECONCILE_EVERY_S = 300.0      # retry receipt recovery without restarting the sender
RESTORE_MARGIN_S = 86400.0     # journal rows this much older than the restore
                               # horizon are no longer restore evidence


class JournalMixin:
    """Journal append/rotation/compaction and orphaned-attempt reconcile."""

    # -- journal helpers ----------------------------------------------

    def _journal(self, phase: str, **fields) -> None:
        journal.append(self._dirs["state"], self._worker_id,
                       {"phase": phase, **fields}, segment=self._segment)

    def _journal_path(self) -> str:
        """The live segment this worker appends to."""
        return journal.segment_path(self._dirs["state"], self._worker_id,
                             self._segment)

    # -- journal growth bound ------------------------------------------

    def _restore_horizon(self) -> float | None:
        """mtime of the oldest backup a restore could rewind to, capped at
        backup_names.JOURNAL_HORIZON_MAX_S ago (the cap alone with no backup
        set) — journal rows newer than that are the post-restore reconcile's
        only witness. An unreadable backup set prunes nothing."""
        from . import mcs_api
        mcs_api.bootstrap()
        import backup_names
        return backup_names.journal_horizon(
            os.path.join(self._root, "backups"), time.time())

    def _compact_journal(self, claims: set, done: set) -> int:
        # while a restore is pending, its backup may be about to vanish
        # from backups/ and move the horizon forward — the journal is the
        # post-restore reconcile's evidence, so never prune then
        if paths.restore_marker_present(self._root):
            return 0
        horizon = self._restore_horizon()
        if horizon is None:
            return 0
        cutoff = horizon - RESTORE_MARGIN_S
        live = {os.path.basename(p)[:-5] for p in self._spec_files()}

        def owned(rows):
            envs = [r[k] for r in rows
                    for k in ("begin_envelope", "receipt_envelope")
                    if isinstance(r.get(k), dict)]
            return bool(envs) and all(self._ours(e) for e in envs)

        def prunable(aid, rows):
            delivery_id = str(rows[-1].get("delivery_id"))
            phases = {r["phase"] for r in rows if r.get("phase") in journal.PHASES}
            return (bool(phases & {"receipt", "denied"})
                    and not any(r.get("result") == "unknown" for r in rows)
                    and all(isinstance(r.get("ts"), (int, float))
                            and r["ts"] < cutoff for r in rows)
                    and all(str(r.get("delivery_id")) == delivery_id
                            for r in rows)
                    and delivery_id not in claims
                    and (delivery_id in done or delivery_id not in live))

        return journal.compact(
            self._dirs["state"],
            active=self._journal_path(),
            file_ok=owned, prunable=prunable)

    async def maintain_journal(self, *, rotate: bool = False) -> None:
        """Rotate the live segment once it is large, then compact closed
        files. Settled attempts whose delivery needs no more parts, and
        which predate every restorable backup, are dropped; unknown
        outcomes, unfinished or unreported attempts and anything a claim
        or pending part may still read are kept."""
        try:
            size = os.path.getsize(self._journal_path())
        except OSError:
            size = 0
        if size > JOURNAL_SEGMENT_BYTES:
            self._segment += 1
            rotate = True
        if not rotate:
            return
        claims = set(self._reg.claims())
        done = self._reg.done_parts()
        dropped = await asyncio.to_thread(
            self._compact_journal, claims, done)
        self._jview.invalidate()   # rewritten files re-read from scratch
        if dropped:
            self._log("journal_compacted", rows=dropped)

    # -- startup reconcile --------------------------------------------

    async def reload_reconcile(self) -> dict:
        """Reload the registry, settle orphaned attempts in one batch, and
        log non-zero stats — the startup step shared by Slack and Discord."""
        self._reg.reload()
        with self._reg.batch():
            stats = await self.reconcile()
        if any(stats.values()):
            self._log("reconciled", **stats)
        return stats

    async def reconcile(self, *, periodic: bool = False) -> dict:
        """Settle orphaned attempts before any new claim runs.

        - unreported results  -> republish the recorded receipt
        - pre-HTTP attempts   -> not_sent (journal integrity + held
          scope lock + dead worker prove the send never began)
        - post-HTTP attempts  -> unknown receipt; never resend
        """
        # A full scan rechecks damaged files; cached absence cannot prove
        # a send never started.
        records, clean = await asyncio.to_thread(journal.scan_checked,
                                                 self._dirs["state"])
        if periodic:
            # Startup owns only dead predecessors. Between ticks this
            # worker still owns live grants, including missing witnesses.
            records = {aid: rows for aid, rows in records.items()
                       if not any(r.get("worker_id") == self._worker_id
                                  and r.get("phase") != "receipt" for r in rows)}
        if not clean:
            # An unreadable row may be the sole started witness of a
            # dependent part. No new wire call can infer it was unsent.
            self._journal_incomplete = True
            self._log("journal_incomplete")
        stats = {"receipt_republished": 0, "not_sent": 0, "unknown": 0}
        for aid, info in journal.unreported(records).items():
            row = info["record"]
            claim = self._reg.claimed(row.get("delivery_id"))
            env = self._receipt_env(aid, info["rows"], claim)
            if env is None or not self._ours(env):
                continue
            env["result"] = row.get("result", "unknown")
            if row.get("message_id"):
                env["message_id"] = str(row["message_id"])
            if row.get("error_code"):
                env["error_code"] = row["error_code"]
            await asyncio.to_thread(
                envelopes.publish_command, self._dirs["cmd_int"], env)
            self._journal("receipt", attempt_id=aid,
                          delivery_id=row.get("delivery_id"),
                          result=env["result"], reconcile=True)
            stats["receipt_republished"] += 1
            await self._retire_reconciled(aid, env, claim, info["rows"])
        for aid, info in journal.unfinished(records).items():
            row = info["record"]
            claim = self._reg.claimed(row.get("delivery_id"))
            env = self._receipt_env(aid, info["rows"], claim)
            if env is None or not self._ours(env):
                continue
            if info["phase"] == "pre_http" and clean:
                env["result"] = "not_sent"
                env["error_code"] = "worker_restart"
                stats["not_sent"] += 1
            else:
                env["result"] = "unknown"
                env["error_code"] = "worker_crash" if clean else "journal_incomplete"
                stats["unknown"] += 1
            await asyncio.to_thread(
                envelopes.publish_command, self._dirs["cmd_int"], env)
            self._journal("receipt", attempt_id=aid,
                          delivery_id=row.get("delivery_id"),
                          result=env["result"], reconcile=True)
            await self._retire_reconciled(aid, env, claim, info["rows"])
        # A persisted claim can outlive its whole journal file. Absence
        # of its started witness cannot establish that HTTP never ran.
        for delivery_id, claim in list(self._reg.claims().items()):
            if periodic and claim.get("worker_id") == self._worker_id:
                continue
            aid = claim.get("attempt_id")
            if aid in records:
                continue
            env = self._receipt_env(aid, [], claim)
            if env is None or not self._ours(env):
                continue
            env.update(result="unknown", error_code="journal_incomplete")
            await asyncio.to_thread(
                envelopes.publish_command, self._dirs["cmd_int"], env)
            self._journal("receipt", attempt_id=aid, delivery_id=delivery_id,
                          result="unknown", reconcile=True)
            stats["unknown"] += 1
            await self._retire_reconciled(aid, env, claim, [])
        # A crash after receipt publication but before the registry flush
        # leaves an old granted claim. Its journal still forbids resending.
        for aid, rows in records.items():
            if not any(r.get("phase") == "receipt" for r in rows):
                continue
            claim = self._reg.claimed(rows[-1].get("delivery_id"))
            env = self._receipt_env(aid, rows, claim)
            if env is not None and self._ours(env):
                await self._retire_reconciled(aid, env, claim, rows)
        # predecessors' files are closed now — bound their growth
        await self.maintain_journal(rotate=True)
        self._next_reconcile = time.monotonic() + RECONCILE_EVERY_S
        return stats

    async def _periodic_reconcile(self) -> None:
        if self._lock_fd is None or time.monotonic() < self._next_reconcile:
            return
        # A failed publication retries at the cadence, not every poll.
        self._next_reconcile = time.monotonic() + RECONCILE_EVERY_S
        started = time.monotonic()
        with self._reg.batch():
            stats = await self.reconcile(periodic=True)
        self._log("reconcile_pass", **stats, ts=time.time(),
                  elapsed_s=round(time.monotonic() - started, 3))

    async def _retire_reconciled(self, aid, env, claim, rows) -> None:
        # An attempt that never read a grant never sent, and its not_sent
        # receipt settles it runner-side: the render stays queued (denied
        # begin) or is reissued under a fresh delivery_id (granted begin,
        # after which this spec only gets not_queued). Only one attempt
        # per render is ever granted and a send needs the grant of the
        # claim's own attempt_id, so leaving the delivery claimable
        # cannot double-send — a tombstone would strand a transient
        # denial (signal_notify_off) forever.
        granted = any(r.get("phase") in ("granted", "started", "result")
                      for r in rows)
        unknown = next((r.get("result") for r in reversed(rows)
                        if r.get("phase") == "receipt"), env.get("result")) == "unknown"
        wire_rows = [r for r in rows
                     if r.get("phase") in ("started", "result") and not r.get("part_id")]
        resumable_hold = bool(wire_rows) and all(self._resumable_result(r) for r in wire_rows)
        if claim is not None and claim.get("attempt_id") == aid:
            await self._drop_claim(
                claim, dead=(unknown or granted
                             or claim.get("phase") != "begin_sent")
                and not resumable_hold)
        elif claim is None and (granted or unknown) \
                and not resumable_hold \
                and not self._reg.is_dead(env["delivery_id"]) \
                and os.path.isfile(os.path.join(
                    self._dirs["render"], env["delivery_id"] + ".json")):
            self._reg.mark_dead(env["delivery_id"])

    def _receipt_env(self, attempt_id, rows, claim) -> dict | None:
        """Rebuild a receipt envelope from claim state or the envelope
        the journal recorded at begin — never from memory alone."""
        import uuid
        env = next((r["receipt_envelope"] for r in reversed(rows)
                    if isinstance(r.get("receipt_envelope"), dict)),
                   None)
        if env:
            env = dict(env)
            env["command_id"] = str(uuid.uuid4())
            env["attempt_id"] = attempt_id
            return env
        if claim is not None and claim.get("attempt_id") == attempt_id:
            return envelopes.transport_receipt(claim, "unknown")
        return None

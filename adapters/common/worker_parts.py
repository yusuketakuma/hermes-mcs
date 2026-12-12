"""配信 worker の依存 part（thread・本文・添付）を manifest 順に送る mixin。

``DeliveryWorker`` が継承し、transport は ``_perform_part`` を上書きする。
各 part は card 送信と同じ started→result→receipt の順で journal に残す。
"""
from __future__ import annotations

import asyncio
import os
from contextlib import suppress

from . import envelopes, journal
from . import spec as spec_mod


def _journal_key(row, order):
    """Causal sort key across per-worker journal files: timestamp, then scan order."""
    return journal._phase_key(row, order)


def _has_invalid_timestamp(rows) -> bool:
    """Whether any journal row is unorderable, making part causality unknown."""
    return any(not journal.valid_timestamp(row.get("ts", 0)) for row in rows)


def _latest_result_entry(rows):
    """Latest result entry by journal timestamp; scan order only breaks ties.

    Per-worker journal files sort by worker id, not time, so file order is
    not causal order once a delivery is resumed by another worker.
    """
    results = [(order, row) for order, row in enumerate(rows)
               if row.get("phase") == "result" and journal.valid_timestamp(row.get("ts", 0))]
    if not results:
        return None
    return max(results, key=lambda item: _journal_key(item[1], item[0]))


def _latest_result(rows):
    entry = _latest_result_entry(rows)
    return entry[1] if entry is not None else None


def _has_phase_after(rows, phase, key) -> bool:
    """Whether ``phase`` appears after the given causal journal position."""
    return any(row.get("phase") == phase and _journal_key(row, order) > key
               for order, row in enumerate(rows))


class PartsMixin:
    """Dependent-part delivery and restart-resume over the sealed manifest."""

    # -- durable render parts (T7) -------------------------------------

    async def _deliver_parts(self, claim: dict, message_id: str) -> None:
        """Dependent-part delivery after a settled card send — the
        sealed manifest's thread/body/attachment parts each journal
        their own started/result/receipt. The runner seals a manifest
        into every spec; one without it has no dependent parts."""
        spec = claim["spec"]
        manifest = (spec.get("parts") or {}).get("manifest")
        if not manifest:
            return
        ctx = {"card_message_id": message_id, "thread": None,
               "thread_id": spec["delivery"].get("thread_id"),
               "history": None, "consumed": set(),
               "_fresh_primary_drive": claim.get("worker_id") == self._worker_id}
        records = await asyncio.to_thread(self._jview.refresh)
        await self._drive_parts(claim, manifest, ctx, records)

    async def _resume_parts(self, spec: dict,
                            records: dict | None = None, *,
                            card_message_ids: dict | None = None,
                            part_owners: dict | None = None) -> None:
        """Restart-resume a settled spec's dependent parts — only parts
        the journal proves never began; a started-only attempt stays
        honestly unknown and is never resent."""
        manifest = (spec.get("parts") or {}).get("manifest")
        if not manifest or len(manifest) < 2:
            # no dependent parts — done, so the tick stops rescanning
            self._reg.put_parts_done(spec["delivery_id"])
            return
        if records is None:
            records = await asyncio.to_thread(self._jview.refresh)
        mid = (card_message_ids.get(spec["delivery_id"])
               if card_message_ids is not None
               else journal.card_message_id(records, spec["delivery_id"]))
        if not mid:
            # card unproven. A dead, unclaimed delivery_id never gets
            # another card attempt, so no delivered result can appear
            # later: parts can never attach — stop the per-tick rescan.
            self._reg.put_parts_done(spec["delivery_id"])
            return
        claim = {"attempt_id": "resume", "worker_id": self._worker_id,
                 "spec": spec,
                 "payload_hash": envelopes.payload_hash(spec),
                 "spec_path": None, "phase": "settled"}
        ctx = {"card_message_id": mid, "thread": None,
               "thread_id": spec["delivery"].get("thread_id"),
               "history": None, "consumed": set()}
        ctx["part_owners"] = part_owners
        await self._drive_parts(claim, manifest, ctx, records)

    def _part_owners(self, records, primaries=None) -> dict:
        if primaries is None:
            primaries, _invalid = journal.primary_results(records)
        owners = {}
        for row in journal.all_rows(records):
            if (row.get("phase") == "result" and row.get("result") == "delivered"
                    and row.get("kind") in ("body_part", "attachment_part")
                    and row.get("remote_id")
                    and isinstance(row.get("receipt_envelope"), dict)
                    and self._ours(row["receipt_envelope"])):
                did = row.get("delivery_id")
                if not isinstance(did, str):
                    did = None
                owners.setdefault(str(row["remote_id"]), set()).add((did, primaries.get(did)))
        return owners

    async def _drive_parts(self, claim: dict, manifest: list,
                           ctx: dict, records: dict) -> None:
        """Walk the manifest in declared order; every unjournaled part
        gets exactly one attempt, journaled phases dedupe the rest.
        After a complete pass all parts are final, so the delivery is
        marked done — the registry flag bounds resume scans to one
        journal read per pending spec per tick."""
        spec = claim["spec"]
        if spec_mod.post_scoped(spec):
            # Old workers could bind two cards to the same body post. A
            # recorded prior is not safe when another card also owns it.
            priors = {p["prior_remote_id"] for p in manifest if p.get("prior_remote_id")}
            if priors:
                owners = ctx.get("part_owners")
                if owners is None:
                    owners = await asyncio.to_thread(self._part_owners, records)
                foreign_parts = set()
                for part in manifest:
                    remote_id = part.get("prior_remote_id")
                    if not remote_id:
                        continue
                    entries = owners.get(remote_id, ())
                    blocked = any(did != spec["delivery_id"] and mid != ctx.get("card_message_id")
                                  for did, mid in entries)
                    if "prior_owner_message_id" in part:
                        prior_owner = part["prior_owner_message_id"]
                        mids = {mid for _, mid in entries}
                        blocked = not (part.get("kind") == "attachment_part"
                            and part.get("unavailable") is not True and part.get("edit_only") is not True
                            and spec.get("kind") == "thread" and spec.get("op") in ("create", "update")
                            and spec.get("delivery", {}).get("transport") == "slack"
                            and spec_mod.reply_card_key(spec.get("card_key"))
                            and spec["parts"].get("source_thread") is True
                            and isinstance(prior_owner, str) and bool(prior_owner)
                            and prior_owner == spec["delivery"].get("thread_id")
                            and prior_owner in mids and mids <= {prior_owner, ctx.get("card_message_id")}
                            and None not in mids)
                    if blocked:
                        foreign_parts.add(part["part_id"])
                ctx["foreign_prior_part_ids"] = foreign_parts
        # Discord file groups: member files ride their surface's single
        # HTTP call and the group part is only the journal/settlement
        # anchor — neither gets an independent wire attempt here.
        grouped = set()
        if self.transport == "discord":
            for gp in manifest:
                if gp.get("kind") == "file_group":
                    grouped.add(gp["part_id"])
                    grouped.update(gp.get("members") or ())
        thread_failed = self._thread_failed(spec, manifest, records)
        for part in manifest:
            kind = part.get("kind")
            if part["part_id"] in grouped:
                continue
            if kind == "card" or (part.get("unavailable")
                                  and not part.get("caption")):
                continue              # card mirrors the primary attempt;
                                      # an uncaptioned unavailable file was
                                      # settled at issue; a captioned one
                                      # posts its 📎 … — 取得失敗 line
            aid = envelopes.part_attempt_id(spec["delivery_id"],
                                            part["part_id"])
            rows = records.get(aid, [])
            if _has_invalid_timestamp(rows):
                # A corrupt timestamp makes the send's causal order unknowable;
                # hold it as unknown rather than resending or treating it as final.
                continue
            phases = {r["phase"] for r in rows if r.get("phase") in journal.PHASES}
            latest_entry = _latest_result_entry(rows)
            latest = latest_entry[1] if latest_entry is not None else None
            latest_key = _journal_key(*reversed(latest_entry)) \
                if latest_entry is not None else None
            # A started marker after the latest factual result belongs to a
            # newer attempt. Its outcome is honestly unknown until reconcile;
            # an older resumable hold or delivered result must not erase it.
            later_started = latest_key is not None and _has_phase_after(rows, "started", latest_key)
            resumable = latest is not None and not later_started \
                and self._part_result_resumable(spec, part, latest)
            if resumable and kind != "thread" and thread_failed:
                resumable = False
            if resumable:
                # The refusal was journaled before HTTP, so its started marker is
                # proof of no send rather than an ambiguous in-flight attempt.
                phases = phases - {"started", "result", "receipt"}
            if (not resumable and latest_entry is not None and not later_started
                    and not _has_phase_after(rows, "receipt", latest_key)):
                await self._republish_part_receipt(claim, part, rows)
            if not resumable and phases & {"result", "receipt", "denied"}:
                if kind == "attachment_part":
                    if (latest and latest.get("result") == "delivered"
                            and isinstance(latest.get("remote_id"), str) and latest["remote_id"]):
                        ctx.setdefault("part_remotes", {})[part["part_id"]] = str(latest["remote_id"])
                if kind == "thread":
                    ctx["thread_id"] = str(latest["remote_id"]) \
                        if latest and latest.get("result") == "delivered" \
                        and latest.get("remote_id") else None
                continue
            if "started" in phases:
                continue              # unknown — reconcile reports it
            missing = [p for p in manifest
                       if p.get("kind") == "attachment_part" and not p.get("unavailable")
                       and p["part_id"] not in ctx.get("part_remotes", {})]
            blocked_group = kind == "file_group" and bool(missing)
            if blocked_group and not (self.transport == "slack" and ctx.get("_fresh_primary_drive") is True
                                      and claim.get("worker_id") == self._worker_id):
                # Legacy absence never proves a group was not sent.
                self._settle_blocked_group(spec, manifest, missing, ctx, records)
                return
            if kind != "thread" and not ctx.get("thread_id"):
                if blocked_group:
                    self._settle_blocked_group(spec, manifest, missing, ctx, records)
                    return
                continue              # held — dependents need a thread
            # revocation withdraws the spec file (the worker never reads
            # the DB); the manifest in memory must not outrun it
            if not await asyncio.to_thread(os.path.isfile, os.path.join(
                    self._dirs["render"], spec["delivery_id"] + ".json")):
                return
            if not await self._send_allowed(spec):
                return                # retain unfinished parts for resume
            await self._attempt_part(claim, part, ctx)
            if blocked_group:
                return  # The local stage_receipt_missing result is durable; stages remain unknown.
        if not self._parts_drive_deferred(spec, ctx):
            self._reg.put_parts_done(spec["delivery_id"])

    def _parts_drive_deferred(self, spec: dict, ctx: dict) -> bool:
        """Whether an operator hold must keep this delivery in future resume scans."""
        return False

    def _thread_failed(self, spec: dict, manifest: list, records: dict) -> bool:
        """Whether the thread's latest factual result blocks dependent sends."""
        for part in manifest:
            if part.get("kind") != "thread":
                continue
            rows = records.get(envelopes.part_attempt_id(
                spec["delivery_id"], part["part_id"]), ())
            if _has_invalid_timestamp(rows):
                return True
            latest = _latest_result(rows)
            return latest is not None and latest.get("result") != "delivered" \
                and not self._part_result_deferred(latest)
        return False

    def _settle_blocked_group(self, spec: dict, manifest: list, missing: list,
                              ctx: dict, records: dict) -> None:
        """A file group whose missing attachments can never gain their
        remotes records that blocked end, so resume stops rescanning it
        every tick; the group itself is never attempted. An attachment is
        final once it carries a journal phase (no settled or started part
        is ever resent) — except that any deferred result row keeps it
        non-final while the thread is still retriable — and an
        unattempted one is final too when it waits for a thread whose own
        part is final without a thread id."""
        final = {"started", "result", "receipt", "denied"}

        def result_rows(part):
            return records.get(envelopes.part_attempt_id(
                spec["delivery_id"], part["part_id"]), ())

        thread_failed = self._thread_failed(spec, manifest, records)

        def journaled(part):
            rows = result_rows(part)
            # Only the latest result row defers finality: once a retried hold
            # is delivered, its stale deferred row must not rescan the group
            # every tick forever.
            latest = _latest_result(rows)
            if not thread_failed and latest is not None and self._part_result_deferred(latest):
                return False
            return bool({r.get("phase") for r in rows} & final)

        threadless = thread_failed or (not ctx.get("thread_id") and any(
            p.get("kind") == "thread" and journaled(p) for p in manifest))
        if threadless or all(journaled(p) for p in missing):
            self._reg.put_parts_done(spec["delivery_id"])

    async def _republish_part_receipt(self, claim: dict, part: dict,
                                      rows: list) -> None:
        """A journaled result whose receipt never published gets its
        recorded envelope replayed — the stored truth, never a guess."""
        import uuid
        res = _latest_result(rows)
        env = res.get("receipt_envelope") if res else None
        if not isinstance(env, dict):
            return
        env = dict(env)
        env["command_id"] = str(uuid.uuid4())
        # A failed publication must leave parts_done unset so the next
        # resume retries the receipt. The recorded send is never repeated.
        await asyncio.to_thread(
            envelopes.publish_command, self._dirs["cmd_int"], env)
        self._journal("receipt",
                      attempt_id=envelopes.part_attempt_id(
                          claim["spec"]["delivery_id"], part["part_id"]),
                      delivery_id=claim["spec"]["delivery_id"],
                      part_id=part["part_id"], kind=part["kind"],
                      result=env["result"], republish=True)

    async def _attempt_part(self, claim: dict, part: dict,
                            ctx: dict) -> None:
        """One journaled attempt for one part — the same ordering
        contract as the card send: started before HTTP, result before
        receipt, crash-anywhere classifiable."""
        spec = claim["spec"]
        aid = envelopes.part_attempt_id(spec["delivery_id"],
                                        part["part_id"])
        self._journal("started", attempt_id=aid,
                      delivery_id=spec["delivery_id"],
                      part_id=part["part_id"], kind=part["kind"],
                      receipt_envelope=envelopes.part_receipt(
                          claim, part, "unknown"))
        if part.get("part_id") in ctx.get("foreign_prior_part_ids", ()):
            outcome = {"result": "unknown", "error_code": "part_owner_ambiguous"}
        else:
            from .worker import _outcome_of
            outcome = await _outcome_of(
                self._perform_part(claim, part, ctx))
        # past the wire — journal the true outcome before any fallible
        # publish so a crash replays fact, never a resend
        env = envelopes.part_receipt(
            claim, part, outcome["result"],
            remote_id=outcome.get("remote_id"),
            error_code=outcome.get("error_code"),
            files=outcome.get("files"))
        origin = {}
        if (part["kind"] == "attachment_part" and not part.get("unavailable")
                and outcome["result"] == "delivered"
                and outcome.get("attachment_origin") in ("upload", "remote_match", "edit")):
            # The same fsync as the result binds how this exact sealed file was delivered.
            origin["attachment_origin"] = {
                "method": outcome["attachment_origin"],
                "attachment_id": part["attachment_id"],
                "sha256": part["sha256"], "bytes": part["bytes"],
                "thread_id": ctx.get("thread_id")}
        preflight = ({"preflight_reason": outcome["preflight_reason"]}
                     if isinstance(outcome.get("preflight_reason"), str) else {})
        self._journal("result", attempt_id=aid,
                      delivery_id=spec["delivery_id"],
                      part_id=part["part_id"], kind=part["kind"],
                      result=outcome["result"],
                      remote_id=outcome.get("remote_id"),
                      error_code=outcome.get("error_code"),
                      receipt_envelope=env, **preflight, **origin)
        await asyncio.to_thread(
            envelopes.publish_command, self._dirs["cmd_int"], env)
        self._journal("receipt", attempt_id=aid,
                      delivery_id=spec["delivery_id"],
                      part_id=part["part_id"], kind=part["kind"],
                      result=outcome["result"])
        if part["kind"] == "attachment_part" and outcome["result"] == "delivered"                 and outcome.get("remote_id"):
            ctx.setdefault("part_remotes", {})[part["part_id"]] = str(outcome["remote_id"])
        if part["kind"] == "thread":
            # Discord: the card's thread binding also rides the legacy
            # thread_receipt envelope — best-effort, because the
            # journaled part_receipt already carries the truth (the
            # runner still needs it to mark an unknown thread 'failed').
            # Slack skips it: that v1 envelope has no transport/team_id
            # and the runner can only answer scope_mismatch.
            if self.transport == "discord":
                with suppress(OSError):
                    env2 = envelopes.thread_receipt(
                        spec["delivery_id"], ctx["card_message_id"],
                        thread_id=outcome.get("remote_id")
                        if outcome["result"] == "delivered" else None,
                        error_code=outcome.get("error_code")
                        if outcome["result"] != "delivered" else None)
                    await asyncio.to_thread(
                        envelopes.publish_command,
                        self._dirs["cmd_int"], env2)
            if outcome["result"] == "delivered" \
                    and outcome.get("remote_id"):
                ctx["thread_id"] = str(outcome["remote_id"])
                ctx["thread"] = outcome.get("thread")
            else:
                ctx["thread"] = None
                ctx["thread_id"] = None     # dependents hold, not retry

    def _part_result_resumable(self, spec: dict, part: dict, row: dict) -> bool:
        """Whether a factual pre-send part hold may be attempted again now."""
        return False

    def _part_result_deferred(self, row: dict) -> bool:
        """Whether a part result is an operator hold rather than a final state."""
        return False

    async def _perform_part(self, claim: dict, part: dict,
                            ctx: dict) -> dict:
        """One part's wire call. Returns
        {result, remote_id?, error_code?}; definitive rejects map to
        not_sent exactly like the card attempt."""
        raise NotImplementedError

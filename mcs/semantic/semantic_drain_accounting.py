"""Persist semantic drain outcomes and per-job accounting."""
from __future__ import annotations
import semantic_transport
import json
import math
import time
import semantic_runtime as runtime
from llm_retry import CONGESTION_RETRY_S, congestion_exemption, exemption_count_select, record_exemption
from semantic_policy import (JOB_KIND, KIND_DRAIN_RUN, KIND_LLM_CONGESTION, QC_JOB_KIND)

from semantic_due_selection import (
    _merge_long_defers,
)
from semantic_job_processor import (
    NOT_SENT_BACKOFF_S,
    UNSENT_HOLD_STAGES,
    _jev_error_brief,
)
from semantic_scheduler_state import (
    _sched_update,
)

def _job_metric(job, token, cohort: str, status, job_age: float,
                job_elapsed: float, llm_s: float, jev_s: float, used: int,
                usage: dict, jev_client, *, diagnostics: dict) -> dict:
    """The bounded per-job metrics row of one drain pass."""
    return {
        "job_id": job["job_id"], "project_id": job["project_id"],
        "kind": job["kind"],
        "cohort": "qc" if job["kind"] == QC_JOB_KIND else cohort,
        "generation": token.generation,
        "payload_digest": token.payload_digest, "attempts": token.attempts,
        "status": status if status is not None else "error",
        # phase split — queue wait vs model call vs Jev evaluation
        # vs the residual validate/render phase (T14)
        "queue_wait_s": job_age,
        "llm_s": llm_s,
        "jev_s": jev_s,
        "post_s": max(0.0, job_elapsed - llm_s - jev_s),
        "elapsed_s": job_elapsed, "job_age_s": job_age,
        "jev_requests": used, "usage": usage,
        # last Jev error class/kind of this pass — a job that ends
        # "failed" after a few Jev calls was previously
        # undiagnosable from the run record (2026-09-30)
        "jev_error": _jev_error_brief(
            getattr(jev_client, "last_error", None))
        if status not in (None, "done") else None,
        # last local-model failure code of this pass (never
        # text) — a long call ending "retry" was undiagnosable
        # from the run record (2026-10-09). Module-level and
        # latest-wins: only a pass that actually called the
        # model may report it, or a cached/QC pass would wear
        # the previous job's code.
        "llm_error": semantic_transport.last_llm_failure()
        if status not in (None, "done") and llm_s > 0 else None,
        "retry_reason": diagnostics["code"]
        if status != "done" else None,
        "summary_validation_error": diagnostics["summary_validation_error"],
        "loops_rejected": diagnostics["loops_rejected"],
    }


def _defer_note(out: dict, reason: str) -> None:
    """Count a prepare-phase defer so its reason reaches defer_reasons."""
    out["deferred"] += 1
    counts = out.setdefault("defer_reasons", {})
    counts[reason] = counts.get(reason, 0) + 1


# Holds that consumed nothing and do not wait on an unavailable LLM. A cloud
# refusal of UNSENT_HOLD_STAGES arrives as the job's code: the processor
# holds it per member target and never lets it reach not_sent.
# A refused local path joins them: without it a local lane re-ran the same
# cloud-owned jobs every minute and they kept the whole max_jobs window.
# So does the cloud-only lane's hand-over of an ended request: it kept the
# worker's only slot every minute while no send could follow.
_UNSENT_CODES = (*sorted(UNSENT_HOLD_STAGES), semantic_transport.LOCAL_REFUSED_STAGE,
                 'cloud_superseded_local')
# Empty-summary repair verdicts over the target's own stored marker and
# candidate rows: a retry alone never changes them; a re-seed, a person's
# retry, or a policy, summary-mode or local-model change may. A re-seed that
# rewrites the payload or a person's retry is served at the next pass (a re-seed
# that leaves the payload as it was is the same input and stays held); a setting
# change is seen at the next hourly check; an unchanged hold may wait up to
# INPUT_HOLD_MAX_S.
# Left out: verdicts that also read rows other writers change (the prior
# summary/audit pair, the producer's provenance evidence, the audit state)
# and validation_unavailable, which also covers a failed read.
_EMPTY_REPAIR_HOLD_CODES = (
    'empty_repair_candidate_binding', 'empty_repair_candidate_currentness',
    'empty_repair_candidate_invalid', 'empty_repair_candidate_missing',
    'empty_repair_claim_binding', 'empty_repair_claims_invalid',
    'empty_repair_marker_binding', 'empty_repair_marker_currentness',
    'empty_repair_marker_invalid', 'empty_repair_marker_link',
    'empty_repair_marker_missing')
_INPUT_HOLD_CODES = (*_EMPTY_REPAIR_HOLD_CODES, 'audit_empty_unverified')
_FREE_HOLD_CODES = (*_INPUT_HOLD_CODES, *_UNSENT_CODES)


# The drain's own pause, mode-off and rollout-scope holds wait this long.
_OFF_HOLD_S = 300


def _free_hold(job, lane, status, diagnostics: dict,
               used: int, dispatched: bool, progressed: bool) -> bool:
    """True for a backlog semantic defer that made no call that may have run
    a model or sent a request, no Jev request and saved no stage, held by a
    gate rather than an unavailable LLM; its slot goes back to independent
    due jobs, in the cloud-only lane too."""
    return (lane == 'backlog' and job['kind'] == JOB_KIND
            and status == 'deferred' and diagnostics.get('not_sent') is None
            and diagnostics.get('code') in _FREE_HOLD_CODES
            and used == 0 and not dispatched and not progressed)


def _hold_waits_for_input(job, diagnostics: dict) -> bool:
    """True when no retry of this process can lift a free hold: it waits on
    an input change, or on a send only another process may make.

    A pre-send cloud refusal qualifies only when every one of the pass was
    proven a settled repeat, a parked hand-over or such a send
    (``unsent_settled``): a history read failure or an owner's send wait may
    clear without any input change.

    ``code`` keeps just the first cause, so for a multi-target job a later
    target might wait on a resource without a code. Such a job qualifies
    only when the processor accounted for every target and each held one
    carries a deterministic cause of its own (``held_target_codes``)."""
    settled = diagnostics.get('unsent_settled')
    if settled is False or (settled is None
                            and diagnostics.get('code') in _UNSENT_CODES):
        return False
    targets = runtime.parse_payload(job).get('targets')
    if not isinstance(targets, list) or not targets:
        return False
    if len(targets) == 1:
        return True
    held = diagnostics.get('held_target_codes')
    return (isinstance(held, dict) and bool(held)
            and all(code in _FREE_HOLD_CODES for code in held.values()))


def _input_hold_recordable(diagnostics: dict) -> bool:
    """True when every cause of a free input hold is an empty-summary verdict
    over the targets' own stored rows, so only an input, payload or setting
    change can lift it and the backlog sweep may skip it until one does.

    Any pre-send cloud refusal of the pass (``unsent_settled`` set), a worker
    wait or a parked hand-over keeps the ordinary hourly re-check: the reason
    other lanes select by must stay on the row. ``code`` keeps only the first
    cause, so ``held_target_codes`` is required for a single target too; a
    member's own refusal, merged into it, rules the hold out."""
    held = diagnostics.get('held_target_codes')
    return (diagnostics.get('code') in _INPUT_HOLD_CODES
            and diagnostics.get('unsent_settled') is None
            and diagnostics.get('unsent_worker_wait') is not True
            and diagnostics.get('unsent_parked') is not True
            and isinstance(held, dict) and bool(held)
            and all(code in _INPUT_HOLD_CODES for code in held.values()))


def _congestion_exemptions(ledger, token) -> int:
    """Highest congestion-exemption count recorded for this job's CURRENT
    input generation — a re-seeded input restarts the free series, a quiet
    failure leaves it untouched. The read shares its shape with extract's
    error rows (llm_retry.exemption_count_select)."""
    row = ledger.db.execute(
        exemption_count_select("FROM artifacts ", "meta")
        + "WHERE kind=? AND project_id=? AND message_id=? "
        "AND json_extract(meta,'$.generation')=?",
        (KIND_LLM_CONGESTION, token.project_id, token.message_id,
         token.generation)).fetchone()
    return int(row[0]) if row else 0


def _record_congestion_exemption(ledger, token, count: int):
    """The one shared fold-then-write of a spent free retry — never model
    text, never a semantic output; the row is not a fingerprint input."""
    record_exemption(ledger, kind=KIND_LLM_CONGESTION,
                     project_id=token.project_id, message_id=token.message_id,
                     generation=token.generation, job_id=token.job_id, count=count)


def _apply_job_status(ledger, token, limit: int, status: str,
                      budget_short: bool, out: dict,
                      free_hold: bool = False, worker_wait: bool = False, *,
                      parked: bool = False, arrival: bool = False,
                      runtime_off: bool = False, reason_code: str | None = None,
                      congestion: bool = False) -> bool:
    """Map one finished job's status onto its queue transition and the
    pass counters; True when the pass must stop (no further call fits).

    ``free_hold`` marks a hold that spent nothing and that no retry alone
    can change (a re-seed or a person's retry resets next_try; a config or
    local-model change is seen at the next check), so it waits
    NOT_SENT_BACKOFF_S instead of being re-selected every minute. The
    backlog sweep may re-defer an unchanged input hold up to
    INPUT_HOLD_MAX_S (``_input_hold_recordable``).
    ``worker_wait`` names the free hold whose unit only the backlog worker
    may send: the wait keeps this process away while the recorded reason
    lets the worker select the job at once. ``parked`` names one whose
    member's cloud request ended while its local path stays refused; a new
    arrival (``arrival``) is never parked: the realtime lane, which no
    member hold binds, keeps retrying it every minute.
    ``runtime_off`` marks a ``stale`` outcome of a pause, off, scope,
    permission or unverifiable Jev-skip refusal: the row is unchanged, so it
    waits like the drain's own checks for those causes.
    ``reason_code`` (a ``failure_reason_code`` label) is written by a
    charged retry or a failure, so a job that ends failed names its cause."""
    if status == "done":
        out["done"] += 1
    elif status in ("deferred", "deferred_short"):
        out["deferred"] += 1
        if parked and arrival and not worker_wait:
            free_hold = parked = False
        runtime.transition(ledger, token, "defer",
                           retry_in=NOT_SENT_BACKOFF_S if free_hold else 60,
                           reason_code=(semantic_transport.WORKER_WAIT_REASON if worker_wait
                                        else semantic_transport.HANDOVER_REFUSED_REASON if parked
                                        else None) if free_hold else None)
        if status == "deferred_short":
            # less than one call reserve is left: the next job's
            # first call is exempt from the reserve gate and would
            # be dispatched only to time out at the deadline
            return True
    elif status == "deferred_backoff":
        out["deferred"] += 1
        runtime.transition(ledger, token, "defer",
                           retry_in=NOT_SENT_BACKOFF_S)
    elif status == "retry":
        exempt = False
        if congestion:
            # the same shared decision extract uses (llm_retry): a transport
            # timeout with /slots-observed contention retries free of the
            # attempt ceiling up to the per-input cap, then charges like any
            # other failure — a permanently congested server still walks the
            # job to its permanent stop
            free, count = congestion_exemption(_congestion_exemptions(ledger, token))
            if free:
                with ledger.db:
                    # one transaction: a crash midway must neither lose the
                    # count (a retry spent free twice) nor write it without
                    # the defer it pays for
                    _record_congestion_exemption(ledger, token, count)
                    runtime.transition_tx(ledger, token, "defer", retry_in=CONGESTION_RETRY_S)
                exempt = True
        if not exempt:
            runtime.transition(ledger, token, "retry", retry_in=300,
                               max_attempts=limit, reason_code=reason_code)
        out["deferred"] += 1
        if budget_short:
            return True  # same reason as deferred_short: no call fits
    elif status == "failed":
        runtime.transition(ledger, token, "retry", max_attempts=1,
                           reason_code=reason_code)
        out["failed"] += 1
    elif status == "stale":
        # A changed row belongs to its replacement generation: never
        # defer/retry/done it by ID alone. An off refusal holds the same
        # row through the generation-fenced defer, which writes nothing
        # when the row did change.
        if runtime_off:
            runtime.transition(ledger, token, "defer", retry_in=_OFF_HOLD_S)
        out["deferred"] += 1
    else:
        out["failed"] += 1
    return False


def _observation(started_at: float, finished_at: float, generation,
                 lane, metrics: list) -> dict:
    """The wall-clock window of one drain pass; ``complete`` only when
    every processed job fits the bounded artifact and the clock ran
    forward across the pass and each completion."""
    stamps = [started_at, *(m["completed_at"] for m in metrics
                            if "completed_at" in m), finished_at]
    complete = (len(metrics) <= 64
                and all(math.isfinite(t) for t in stamps)
                and all(a <= b for a, b in zip(stamps, stamps[1:])))
    return {"version": 1, "started_at": started_at, "finished_at": finished_at,
            "config_generation": generation, "complete": complete, "lane": lane}


def _persist_drain_accounting(ledger, scfg, out: dict, result: dict,
                              selected: dict, qc_active: bool,
                              sched_mut: dict, long_seen: dict | None = None,
                              long_defers: dict | None = None) -> None:
    """Persist the fairness counters and the bounded drain-run metrics
    artifact; either failure is recorded in ``result`` and never breaks
    the drain. This pass's long-output defers (``long_seen``) are folded
    into the persisted map alongside the fairness counters."""
    # persisted fairness accounting — survives restarts, feeds
    # semantic_observe's scheduler section (T14)
    try:
        with _sched_update(ledger) as sched:
            for cohort in ("arrival", "backfill"):
                sched[cohort + "_selected"] = \
                    sched.get(cohort + "_selected", 0) + selected[cohort]
            if qc_active:
                sched["qc_selected"] = \
                    sched.get("qc_selected", 0) + selected["qc"]
            if selected["backfill"]:
                sched["backfill_last_served_at"] = time.time()
            if selected["qc"]:
                sched["qc_last_served_at"] = time.time()
            if sched_mut.get("turn") and sched_mut.get("turn_consumed"):
                sched[sched_mut.get("turn_key", "turn")] = sched_mut["turn"]
            sched.update(sched_mut.get("consumed_turns", {}))
            if sched_mut.get('hold_cursor_changed'):
                cursors = dict(sched.get('payload_hold_cursors', {}))
                key = sched_mut['hold_cursor_lane']
                cursor = sched_mut.get('hold_cursor')
                if cursors.get(key) == sched_mut.get('hold_cursor_expected'):
                    if cursor is None:
                        cursors.pop(key, None)
                    else:
                        cursors[key] = cursor
                    if cursors:
                        sched['payload_hold_cursors'] = cursors
                    else:
                        sched.pop('payload_hold_cursors', None)
            if long_seen or long_defers:
                _merge_long_defers(ledger, sched, long_seen or {})
    except Exception:
        # accounting must never break the drain itself
        result["errors"].append("semantic: sched_persist_failed")
    # Bounded per-run metrics artifact — observe() aggregates the
    # recent ones; a drain that attempted work leaves durable
    # evidence instead of an in-memory-only result (T14).
    try:
        ledger.artifact_add(
            KIND_DRAIN_RUN,
            json.dumps({
                "v": 1, "mode": scfg["mode"],
                "done": out["done"], "deferred": out["deferred"],
                "failed": out["failed"],
                "budget_exhausted": out["budget_exhausted"],
                "left": out["left"], "elapsed_s": out["elapsed_s"],
                "oldest_pending_age_s":
                    out["oldest_pending_job_age_s"],
                "lanes": out["lanes"],
                "job_metrics": out["job_metrics"][:64],
                "observation": out.get("observation")},
                ensure_ascii=False),
            model="semantic_drain")
    except Exception:
        result["errors"].append("semantic: metrics_persist_failed")

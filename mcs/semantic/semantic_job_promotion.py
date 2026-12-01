"""意味解析ジョブの確定段: 完了した対象の部分確定、ループ評価、公開・通知計画・完了記録を1つのトランザクションで行う。"""
from __future__ import annotations
import json
import sqlite3
import mcs_util
from inference_version import CURRENT_VERSION, VERSION_KEY
import semantic_jev as jev
import semantic_notice
import semantic_publication as v4
import semantic_runtime as runtime
import semantic_store
from semantic_loops import update_loops
from semantic_policy import SCHEMA_VERSION
from semantic_store import KIND_LOOP_COMPLETION, current_artifact
from semantic_summary_stages import _jev_fail_flag, _reused_pass_current, _why, _write_result


def _promote_loops(ledger, scfg, pl, pid, bundle, facts_by_target,
                   jev_client, deadline, *, diagnostics: dict):
    """Loop candidates/relation events for the live generation.

    Returns (loops_done, loops_short, resource, retryable, hard): the last
    three are failure flags the caller ORs into its own."""
    loops_short = False
    resource = retryable = hard = False
    rejections = []
    scope = pl.get("retry_command_id")
    try:
        _, loops_done = update_loops(
            ledger, pid, bundle, facts_by_target, jev_client,
            scfg, deadline,
            retry_scope=scope if isinstance(scope, str) else "",
            rejections=rejections)
    except runtime.RuntimeBudgetShort:
        # the Jev cutoff stopped the relation pass: the results below
        # still commit and the job resumes the remaining pairs next
        # tick (last_error is not this stop's cause — no flag)
        loops_done = False
        loops_short = True
    else:
        flag = _jev_fail_flag(getattr(jev_client, "last_error", None)) \
            if not loops_done and jev_client is not None else None
        if rejections:
            if diagnostics.get("loops_rejected") is None:
                diagnostics["loops_rejected"] = rejections[0]["code"]
            if flag is None:
                # Only cached rejections, or a later pair's success
                # reset last_error: the known rejection is the cause —
                # a bounded retry, never a free defer that would loop
                # forever. A later hard/resource failure keeps its own
                # handling below.
                _why(diagnostics, "loops_jev_rejected")
                retryable = True
        if not loops_done and jev_client is not None:
            _why(diagnostics, f"loops_jev_{flag}")
            resource |= flag == "resource"
            retryable |= flag == "retryable"
            hard |= flag == "hard"
    return loops_done, loops_short, resource, retryable, hard



def _record_notice_plan(run, mid, r, status):
    import semantic_intake_hold
    pl, scfg = run.pl, run.scfg
    semantic_notice.record_notice_plan_tx(
        run.ledger, run.pid, run.root, mid, run.fp, run.policy, r["summary"], status,
        run.members[mid], run.all_targets, mode=scfg["mode"],
        summary_mode=scfg["summary_mode"],
        notification_free=(pl.get("notification_free") or not
            semantic_intake_hold.notification_allowed(run.ledger, pl, run.pid, mid)),
        origin=pl.get("origin"), content_quality=run.bundle["content_quality"])


def commit_partial(run):
    """Commit every finished target of an incomplete pass; returns the job outcome."""
    ledger, scfg, diagnostics = run.ledger, run.scfg, run.diagnostics
    pid, fp, policy, members = run.pid, run.fp, run.policy, run.members
    results, held_empty_targets = run.results, run.held_empty_targets
    target_codes = diagnostics.get("target_codes") or {}
    held_targets = held_empty_targets | run.held_member_targets.keys()
    if (held_targets and set(results) | held_targets == set(run.all_targets)
            and all(r["status"] in ("PASS", "NEEDS_REVIEW", "SKIPPED") for r in results.values())
            and all(mid in target_codes for mid in held_empty_targets)
            and not run.hard_fail and not run.retryable_failure and run.not_sent is None):
        # Every target either finished or was held with its own cause
        # (an empty-summary repair or a member's own paid unit): the
        # drain can judge a multi-target hold from these codes.
        diagnostics["held_target_codes"] = {
            **{mid: target_codes[mid] for mid in held_empty_targets}, **run.held_member_targets}
    if results:
        try:
            run.guard("partial_promote")
        except runtime.RuntimeStale:
            # generation moved — budget/off re-raise so _process_job
            # maps them like every other boundary (bounded retry /
            # pause), never as a silent uncounted stale
            return "stale"
        # commit each completed target's outcome NOW — dropping it
        # would re-spend Jev calls on an identical input next run
        # AND silently reset the one-shot repair budget, whose
        # counter lives on these artifacts (INV-10, §18.2)
        with ledger.db:
            if not ledger.db.in_transaction:
                ledger.db.execute('BEGIN IMMEDIATE')
            run.guard('partial_publish_tx')
            only_empty_held = (bool(held_empty_targets)
                               and set(results) | held_empty_targets == set(run.facts_by_target)
                               and all(r["status"] in ("PASS", "SKIPPED") for r in results.values())
                               and not run.hard_fail and not run.retryable_failure and run.not_sent is None)
            for mid, r in results.items():
                if r["fresh"]:
                    _write_result(ledger, pid, mid, r, fp, members,
                                  r["status"], policy, scfg["summary_mode"], model=jev.model_in_use(scfg))
                v4.publish_target_tx(ledger, pid, mid, fp, policy, members,
                            run.v2_docs_by_target, r["status"],
                            r.get("findings") or [],
                            run.fact_source)
                reusable = (not r["fresh"] and r["status"] == "PASS"
                            and _reused_pass_current(ledger.db, pid, mid, fp, policy,
                                                     members[mid]["revision"], scfg["summary_mode"],
                                                     r, run.facts_by_target[mid]))
                if (only_empty_held and run.fact_source != "canonical" and (r["fresh"] or reusable)):
                    _record_notice_plan(run, mid, r, r["status"])
    if run.hard_fail:
        return "failed"
    if run.retryable_failure:
        return "retry"
    if run.not_sent is not None:
        raise run.not_sent    # _process_job maps it (Jev-spend backoff)
    return "deferred"


def promote(run):
    """Promote a complete pass: loops, then publication, notices and the done transition; returns the outcome."""
    # generation guard: the bundle, config, and complete job identity must
    # still be current before promotion.  The same guard also runs before
    # every Jev/local-model call through the transport wrappers.
    stale = False
    try:
        run.guard("promote")
    except runtime.RuntimeStale:
        # only a generation change labels the results STALE; an
        # exhausted budget or a pause/OFF propagates to _process_job
        # (retry/deferred/stale) and writes nothing after the boundary
        stale = True
    pending = not stale and any(r["status"] == "PENDING"
                                for r in run.results.values())
    loops_done = True
    loops_short = False
    if not stale and run.scfg["loop_mode"] != "off" and run.jev_skip is not None:
        _record_loop_skip(run)
    if not stale and run.scfg["loop_mode"] != "off" and run.jev_skip is None:
        # loop candidates/relation events for the LIVE generation —
        # kept OUT of the commit tx because matching makes Jev calls
        # (no network inside a DB transaction, §6.2); replay-safe via
        # candidate_fp and pair dedup.
        loops_done, loops_short, resource, retryable, hard = _promote_loops(
            run.ledger, run.scfg, run.pl, run.pid, run.bundle, run.facts_by_target, run.jev_client,
            run.deadline, diagnostics=run.diagnostics)
        run.resource_wait |= resource
        run.retryable_failure |= retryable
        run.hard_fail |= hard
    _publish_tx(run, stale, pending, loops_done)
    if stale:
        return "stale"
    if run.hard_fail:
        return "failed"
    if loops_short:
        # same mapping as a cutoff raised anywhere else in the pass
        _why(run.diagnostics, "budget_short")
        return "deferred_short"
    if pending:
        # evaluation incomplete (e.g. Jev outage mid-audit) — the job
        # must not sit 'done' on an unfinished audit; consume a bounded
        # retry attempt so a persistent outage eventually fails rather
        # than busy-loops (AT-058)
        _why(run.diagnostics, "audit_pending")
        return "deferred" if run.resource_wait and not run.retryable_failure \
            else "retry"
    if not loops_done:
        # relation pass truncated by the pair budget/deadline — the
        # results committed above stand; the job re-runs to evaluate
        # the remaining (candidate, target) pairs (§17.2 持ち越し)
        _why(run.diagnostics, "loops_incomplete")
        return "retry" if run.retryable_failure else "deferred"
    return "done"


def _record_loop_skip(run):
    run.guard("loop_skip")
    prior = current_artifact(run.ledger.db, "semantic_loop_skipped", run.root, run.fp, run.policy)
    if prior is None or prior["content"].get("reason") != run.jev_skip:
        run.ledger.artifact_add(
            "semantic_loop_skipped", json.dumps({"status": "SKIPPED", "reason": run.jev_skip}),
            project_id=run.pid, message_id=run.root,
            meta={VERSION_KEY: CURRENT_VERSION, "fingerprint": run.fp, "policy_fingerprint": run.policy,
                  "schema": SCHEMA_VERSION})


def _publish_tx(run, stale, pending, loops_done):
    """Write every result, its publication and notice plan, and the done transition in one transaction."""
    ledger, scfg = run.ledger, run.scfg
    # notification eligibility is derived from the stored origin event,
    # not from this job's seed provenance (INV-20, §20.3) — evaluated
    # per target below: a covering new_messages intent must exist for
    # the message a notice reports on.
    with ledger.db:
        if not ledger.db.in_transaction:
            ledger.db.execute('BEGIN IMMEDIATE')
        if not stale:
            run.guard('publish_tx')
        for mid, r in run.results.items():
            final_status = "STALE" if stale else r["status"]
            if r["fresh"]:
                _write_result(ledger, run.pid, mid, r, run.fp, run.members,
                              final_status, run.policy, scfg["summary_mode"], model=jev.model_in_use(scfg))
            # T18 S8: v4 publication/diagnostic commits in the SAME
            # transaction as the status receipt — a crash cannot leave
            # a PASS result without its read-model row, nor a non-PASS
            # without its diagnostic. STALE is a status too: the
            # generation receipt persists even when the source moved
            v4.publish_target_tx(ledger, run.pid, mid, run.fp, run.policy, run.members,
                        run.v2_docs_by_target, final_status,
                        r.get("findings") or [], run.fact_source)
            if stale:
                continue
            _record_notice_plan(run, mid, r, final_status)
        if not stale and not pending and loops_done:
            _record_loop_completion_tx(run)
            if not runtime.transition_tx(ledger, run.token, "done"):
                raise runtime.RuntimeStale("promote")


def _record_loop_completion_tx(run):
    """Record a loop-only completion receipt for every target when its manifest is proven."""
    ledger, scfg, pid, root, fp, policy = run.ledger, run.scfg, run.pid, run.root, run.fp, run.policy
    targets, jev_skip, facts_by_target = run.targets, run.jev_skip, run.facts_by_target
    if not (scfg['summary_mode'] == 'off' and scfg['loop_mode'] != 'off'
            and not run.hard_fail and not run.retryable_failure and not run.resource_wait
            and isinstance(targets, list) and targets and len(targets) == len(set(targets))
            and set(targets) == set(facts_by_target) and not any(run.detail_findings.values())
            and (jev_skip is not None or run.jev_client is not None)):
        return
    try:
        manifest = semantic_store._loop_completion_manifest(ledger.db, pid, run.bundle, targets, scfg,
            facts_by_target=facts_by_target, skipped=jev_skip is not None, deadline=run.deadline)
    except sqlite3.Error as error:
        raise runtime.RuntimeBudgetShort('loop_completion_read') from error
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        manifest = None
    skip_ref = (semantic_store._loop_skip_ref(ledger.db, pid, root, fp, policy, jev_skip)
                if jev_skip is not None else None)
    if jev_skip is not None and skip_ref is None:
        manifest = None
    run.guard('loop_completion')
    if manifest is not None:
        status = 'SKIPPED' if jev_skip is not None else 'DONE'
        content = {'status': status, 'target_ids': sorted(targets),
                   'loop_mode': scfg['loop_mode'], 'semantic_mode': scfg['mode'], 'manifest': manifest,
                   'skip_reason': jev_skip if status == 'SKIPPED' else None, 'skip_ref': skip_ref}
        for mid in targets:
            ledger.artifact_add_tx(KIND_LOOP_COMPLETION, json.dumps(content, ensure_ascii=False),
                project_id=pid, message_id=mid, model=jev.model_in_use(scfg),
                meta={VERSION_KEY: CURRENT_VERSION, 'fingerprint': fp,
                      'policy_fingerprint': policy, 'schema': SCHEMA_VERSION,
                      'target_revision': run.members[mid]['revision'],
                      # Jev-backed receipt: a local model change keeps it current
                      'execution_generation': runtime.interpretation_generation(scfg),
                      'loop_status': status, 'skip_reason': content['skip_reason'],
                      'content_hash': mcs_util.payload_hash(content)})

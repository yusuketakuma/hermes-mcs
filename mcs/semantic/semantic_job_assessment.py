"""意味解析ジョブの主評価・事実抽出・薬剤詳細・事実網羅の段を対象ごとに順に進める。"""
from __future__ import annotations
import json
import sqlite3
import time
from inference_version import CURRENT_VERSION, VERSION_KEY
import semantic_audit_rules
import semantic_facts
import semantic_jev as jev
import semantic_publication as v4
import semantic_runtime as runtime
import semantic_policy
import semantic_store
import semantic_transport
from semantic_loops import update_loops
from semantic_policy import (KIND_ASSESS, KIND_COVERAGE, SCHEMA_VERSION,
                             primary_verdicts_consumed, waits_for_jev_quota)
from semantic_store import current_artifact, jev_state
from semantic_fact_stages import _fact_stage
from semantic_summary_stages import _jev_fail_flag, _why
from semantic_job_run import NEXT, STOP, _fact_kind, _fixed_stop_reason


def _fact_stop_reason(stage):
    return _fixed_stop_reason(stage.get('diagnostic_reason'), f"fact_stage_{stage['outcome']}")



def _assessment_meta(scfg, bundle, mid, fp, policy) -> dict:
    """Binding shared by every primary assessment row written for one target."""
    return {VERSION_KEY: CURRENT_VERSION, "fingerprint": fp, "policy_fingerprint": policy,
            "model": jev.model_in_use(scfg), "registry": jev.REGISTRY_VERSION, "schema": SCHEMA_VERSION,
            "jev_input": semantic_store.assessment_input(bundle, mid, scfg),
            **semantic_policy.judge_meta(scfg)}


def _carry_assessment(ledger, scfg, bundle, pid, mid, fp, policy, rows, guard):
    """Re-bind the stored answer of an identical Jev request to this source fingerprint.

    A thread's fingerprint moves with fields Jev never receives; when the
    request itself is unchanged its answer is already known, so no request
    is spent. Returns the verdicts, or None when the target must be asked."""
    meta = _assessment_meta(scfg, bundle, mid, fp, policy)
    carried = semantic_store._carried_primary_assessment(rows, mid, policy, scfg, meta["jev_input"])
    if carried is None:
        return None
    guard("assessment_carry")
    target_verdicts = carried["content"]["verdicts"]
    ledger.artifact_add(
        KIND_ASSESS,
        json.dumps({"target_message_id": mid, "verdicts": target_verdicts, "detail": {}},
                   ensure_ascii=False),
        project_id=pid, message_id=mid, model=jev.model_in_use(scfg),
        meta={**meta, "technical_status": "complete", "jev_requests": 0,
              "carried_fingerprint": carried["meta"]["fingerprint"]})
    return target_verdicts


def _assess_target(ledger, scfg, bundle, jev_client, pid, mid, fp, policy,
                   prev, deadline, *, diagnostics: dict):
    """Primary Jev proposition assessment of one target, durably recorded.

    Returns (verdicts, flag): verdicts is None when no answer arrived (the
    wait/error row is recorded once per status change); flag is the
    _jev_fail_flag of a raised JevError, else None."""
    flag = None
    state = jev_state(bundle, mid)
    meta_base = _assessment_meta(scfg, bundle, mid, fp, policy)
    answers = None
    try:
        old = prev["content"].get("verdicts", {}) if prev else {}
        if semantic_store._partial_assessment(old, scfg) != old:
            raise ValueError("semantic_partial_assessment_invalid")
    except (ValueError, TypeError, KeyError):
        _why(diagnostics, "assess_partial_invalid")
        return None, "hard"
    partial = dict(old)
    req0 = jev_client.requests_made if jev_client else 0
    if jev_client is not None and state is not None and semantic_store._verified_prefilter(ledger, pid, mid):
        if prev and prev["content"].get("verdicts") != {}:
            _why(diagnostics, "assess_partial_invalid")
            return None, "hard"
        # the local prefilter already settled this body as carrying no clinical
        # signal (a lone greeting): asking twelve clinical propositions about it
        # spends a request for a known answer
        ledger.artifact_add(
            KIND_ASSESS,
            json.dumps({"target_message_id": mid, "verdicts": {}, "detail": {}}, ensure_ascii=False),
            project_id=pid, message_id=mid, model=jev.model_in_use(scfg),
            meta={**meta_base, "technical_status": "complete", "jev_requests": 0,
                  "skipped": "prefilter_no_signal"})
        return {}, flag
    if jev_client is not None and state is not None:
        qs = {k: question for k, question in semantic_store.primary_questions(scfg).items()
              if k not in old}
        if not qs:
            _why(diagnostics, "assess_partial_invalid")
            return None, "hard"
        try:
            out = jev.evaluate_chunked(
                jev_client, state, qs, deadline,
                scfg["max_questions_per_request"])
            answers = out["answers"]
        except jev.JevError as e:
            meta_base["technical_status"] = (
                "retry_wait" if e.retryable else "error")
            meta_base["error_kind"] = e.kind
            flag = _jev_fail_flag(e)
            try:
                if hasattr(e, "partial_answers"):
                    new = semantic_store._partial_assessment(e.partial_answers, scfg)
                    if set(new) - set(qs) or set(new) & set(old):
                        raise ValueError("semantic_partial_assessment_conflict")
                    partial = {**old, **new}
                    e.partial_verdicts = partial
            except (ValueError, TypeError):
                e.partial_invalid = True
                _why(diagnostics, "assess_partial_invalid")
                return None, "hard"
            _why(diagnostics, f"assess_jev_{flag}")
    meta_base["jev_requests"] = (
        jev_client.requests_made - req0) if jev_client else 0
    if answers is None:
        meta_base.setdefault("technical_status", "pending")
        meta_base.setdefault("error_kind", "jev_unavailable")
        # an identical wait/error record adds no information —
        # only a status CHANGE earns a new row, so a durable
        # resource wait (Jev down, no key, budget hold) does not
        # append one artifact per drain forever
        if prev is None or (
                prev["meta"].get("technical_status"),
                prev["meta"].get("error_kind"), prev["content"].get("verdicts")) != (
                meta_base["technical_status"],
                meta_base.get("error_kind"), partial):
            ledger.artifact_add(
                KIND_ASSESS,
                json.dumps({"target_message_id": mid,
                            "verdicts": partial},
                           ensure_ascii=False),
                project_id=pid, message_id=mid,
                model=jev.model_in_use(scfg), meta=meta_base)
        return None, flag
    target_verdicts = {k: {"noul": a["noul"],
                           "verdict": jev.verdict_for(
                               a["noul"], scfg["match_threshold"],
                               scfg["nomatch_threshold"])}
                       for k, a in answers.items()}
    try:
        if (set(target_verdicts) != set(qs) or set(target_verdicts) & set(old)
                or semantic_store._partial_assessment(target_verdicts, scfg) != target_verdicts):
            raise ValueError("semantic_partial_assessment_conflict")
        target_verdicts = {**old, **target_verdicts}
        if set(target_verdicts) != set(jev.active_propositions(scfg)):
            raise ValueError("semantic_partial_assessment_incomplete")
    except (ValueError, TypeError):
        _why(diagnostics, "assess_partial_invalid")
        return None, "hard"
    ledger.artifact_add(
        KIND_ASSESS,
        # "detail" stays in the stored shape (medication detail
        # lives in semantic_assessment rows)
        json.dumps({"target_message_id": mid,
                    "verdicts": target_verdicts,
                    "detail": {}}, ensure_ascii=False),
        project_id=pid, message_id=mid, model=jev.model_in_use(scfg),
        meta={**meta_base, "technical_status": "complete"})
    return target_verdicts, flag



def _record_skipped_assessment(run, mid, previous, reason, partial=None):
    partial = partial or {}
    run.guard("assessment_skip")
    meta = _assessment_meta(run.scfg, run.bundle, mid, run.fp, run.policy)
    # A skip row names its request too, so a carry never reaches past it.
    if previous is None or (previous["meta"].get("technical_status") != "skipped"
                            or previous["meta"].get("jev_skip_reason") != reason
                            or previous["meta"].get("jev_input") != meta["jev_input"]
                            or previous["content"].get("verdicts") != partial):
        run.ledger.artifact_add(
            KIND_ASSESS, json.dumps({"target_message_id": mid, "verdicts": partial}, ensure_ascii=False),
            project_id=run.pid, message_id=mid, model=jev.model_in_use(run.scfg),
            meta={**meta, "technical_status": "skipped", "jev_skip_reason": reason})


def assess_targets(run):
    """Run every target's primary assessment, facts, medication details and coverage in order."""
    history_rows = semantic_store._assessment_history_rows(run.ledger.db, run.pid, run.all_targets)
    for mid in run.all_targets:
        semantic_transport.set_inference_target(mid)
        member = run.members[mid]
        control = _primary_assessment(run, mid, history_rows.get(mid, ()))
        if control == STOP:
            break
        if control == NEXT:
            continue
        if not primary_verdicts_consumed(run.scfg):
            continue
        control, facts = _target_facts(run, member, mid)
        if control == STOP:
            break
        if control == NEXT:
            continue
        if _medication_details(run, mid, facts) == STOP:
            break
        if run.scfg["loop_mode"] != "off":
            run.guard("loop_candidates")
            update_loops(run.ledger, run.pid, run.bundle, {mid: facts}, None, run.scfg, run.deadline)
        if run.scfg["summary_mode"] != "off" and _source_fact_coverage(run, member, mid, facts) == STOP:
            break


def _primary_assessment(run, mid, rows):
    """Reuse, carry, skip or ask this target's primary assessment; records its verdicts."""
    ledger, scfg, pid, fp, policy = run.ledger, run.scfg, run.pid, run.fp, run.policy
    # restart-safe: a complete assessment for THIS fingerprint is
    # reused; retry_wait/error/pending ones are re-attempted
    try:
        prev, previous = semantic_store._primary_assessment_history(
            ledger.db, pid, mid, fp, policy, rows=rows)
        valid = (prev is None or (semantic_store._valid_primary_assessment(
            prev["content"], prev["meta"], prev["model"], mid, fp, policy, scfg,
            prefiltered=(prev["meta"].get("skipped") == "prefilter_no_signal"
                         and semantic_store._verified_prefilter(ledger, pid, mid)))
            and semantic_store._valid_primary_history(prev["content"], prev["meta"], previous, mid, fp, policy, scfg)))
        if not valid and prev is not None:
            # Rows written while JEV_MODEL pinned a different model kept the
            # env name as their model label; they fail the in-use check but
            # are not corrupt. Re-evaluate under the model in use instead of
            # failing the job. A mismatched label never stands for itself.
            in_use = jev.model_in_use(scfg)
            if in_use != jev.JEV_MODEL and prev["model"] == jev.JEV_MODEL and semantic_store._valid_primary_assessment(
                    prev["content"], dict(prev["meta"], model=in_use), in_use,
                    mid, fp, policy, scfg,
                    prefiltered=(prev["meta"].get("skipped") == "prefilter_no_signal"
                                 and semantic_store._verified_prefilter(ledger, pid, mid))):
                prev, valid = None, True
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        valid = False
    if not valid:
        _why(run.diagnostics, "assess_scope_invalid")
        run.hard_fail = run.incomplete = True
        return STOP
    if prev and prev["meta"].get("technical_status") == "complete":
        run.verdicts[mid] = prev["content"].get("verdicts", {})
    elif prev is None and (carried := _carry_assessment(
            ledger, scfg, run.bundle, pid, mid, fp, policy, rows, run.guard)) is not None:
        run.verdicts[mid] = carried
    elif run.jev_skip is not None:
        partial = prev["content"].get("verdicts", {}) if prev else {}
        try:
            if semantic_store._partial_assessment(partial, scfg) != partial:
                raise ValueError("semantic_partial_assessment_invalid")
        except (ValueError, TypeError):
            run.hard_fail = run.incomplete = True
            return STOP
        _record_skipped_assessment(run, mid, prev, run.jev_skip, partial)
        run.verdicts[mid] = partial
    else:
        if time.monotonic() > run.deadline - 5:
            run.incomplete = True
            return STOP
        target_verdicts, flag = _assess_target(
            ledger, scfg, run.bundle, run.jev_client, pid, mid, fp, policy,
            prev, run.deadline, diagnostics=run.diagnostics)
        if target_verdicts is None:
            error = getattr(run.jev_client, "last_error", None)
            reason = semantic_audit_rules.jev_skip_reason(error)
            if reason == "daily_budget" and waits_for_jev_quota(scfg, run.lane, run.job["kind"]):
                # _assess_target kept the answers obtained so far on its
                # wait row; the next quota window asks only the rest.
                run.diagnostics["jev_wait"] = reason
                run.incomplete = run.resource_wait = True
                return STOP
            if not hasattr(error, "partial_verdicts") or getattr(error, "partial_invalid", False):
                reason = None
            if reason is None:
                run.resource_wait |= flag == "resource"
                run.retryable_failure |= flag == "retryable"
                run.hard_fail |= flag == "hard"
                run.incomplete = True
                return NEXT
            run.jev_skip = reason
            run.diagnostics["jev_skip_reason"] = reason
            partial = error.partial_verdicts
            run.jev_client = None
            _record_skipped_assessment(run, mid, prev, run.jev_skip, partial)
            run.verdicts[mid] = partial
        else:
            run.verdicts[mid] = target_verdicts
    return None


def _target_facts(run, member, mid):
    """Run the fact stage of one target; returns (control, facts)."""
    skip_state = {"reason": run.jev_skip}
    try:
        stage = _fact_stage(run.ledger, run.scfg, member, run.pid, mid, run.fp, run.policy,
                            run.jev_client, run.llm_fn, run.deadline, shadow_stats=run.shadow_stats,
                            jev_skip=run.jev_skip,
                            activate_skip=run.activate_skip, skip_state=skip_state)
    except runtime.LLMNotSent as error:
        if error.stage not in semantic_transport.MEMBER_HOLD_STAGES:
            raise
        # The member's own paid unit or provenance held — never a local
        # result and never a job-level stop: other targets still run.
        _why(run.diagnostics, error.stage)
        run.held_member_targets[mid] = error.stage
        run.incomplete = run.resource_wait = True
        return NEXT, None
    if stage["outcome"] is not None:
        if run.fact_source == "canonical":
            # T18: a fact-stage failure still leaves a durable
            # diagnostic receipt — never an invisible stop
            doc = stage["v2_doc"]
            v4.diagnostic(
                run.ledger, run.pid, mid, run.fp, run.policy,
                "NEEDS_REVIEW" if stage["outcome"] == "hard_fail"
                else "PENDING",
                [{"code": f"fact_stage_{stage['outcome']}"}]
                + list(stage.get("findings") or []),
                doc_hash=(semantic_facts.doc_hash(doc) if doc else None))
        _why(run.diagnostics, _fact_stop_reason(stage))
        if stage["outcome"] == "retryable":
            if stage.get("diagnostic_reason") == "fact_empty_retry_pending":
                run.incomplete = True
                return NEXT, None
            run.retryable_failure = True
        elif stage["outcome"] == "hard_fail":
            run.hard_fail = True
        run.incomplete = True
        return STOP, None
    facts = stage["facts"]
    if stage["v2_doc"] is not None:
        run.v2_docs_by_target[mid] = stage["v2_doc"]
    run.facts_by_target[mid] = facts
    return None, facts


def _medication_details(run, mid, facts):
    """Evaluate the medication events of one target's facts; STOP when the pass must stop."""
    from semantic_assessment import evaluate_medication_events
    event_details = evaluate_medication_events(
        run.ledger, run.bundle, mid, facts, run.jev_client, run.scfg, run.deadline - 5,
        skip_unavailable=run.jev_skip is not None)
    if not event_details["complete"] and event_details["failure_reason"] == "technical" and run.jev_skip is None:
        reason = semantic_audit_rules.jev_skip_reason(getattr(run.jev_client, "last_error", None))
        if reason is not None:
            run.skip_jev(reason, "medication_detail_skip")
            event_details = evaluate_medication_events(
                run.ledger, run.bundle, mid, facts, None, run.scfg, run.deadline - 5, skip_unavailable=True)
    run.guard("medication_detail_result")
    run.detail_findings[mid] = [finding for finding in event_details["findings"]
                                if finding.get("code") != "medication_detail_unevaluated"]
    if (not event_details["complete"] and event_details["failure_reason"] != "invalid"
            and not (run.jev_skip is not None and event_details["failure_reason"] == "skipped")):
        run.incomplete = _why(
            run.diagnostics, f"medication_detail_{event_details['failure_reason']}")
        error = getattr(run.jev_client, "last_error", None)
        if error is not None and jev.failure_class(error) == "failed":
            run.hard_fail = True
        elif event_details["failure_reason"] != "deadline" and (
                error is None or jev.failure_class(error) != "resource"):
            run.retryable_failure = True
        return STOP
    return None


def _source_fact_coverage(run, member, mid, facts):
    """Evaluate (or reuse) whether the facts cover the source; STOP when the pass must stop."""
    ledger, scfg, pid, fp, policy = run.ledger, run.scfg, run.pid, run.fp, run.policy
    previous = current_artifact(ledger.db, KIND_COVERAGE, mid, fp, policy)
    # evaluated over the facts current now (a local model change can
    # rewrite them at the same fingerprint), never over earlier ones
    fact_binding = semantic_store.fact_input_binding(pid, mid, fp, policy, member["revision"], facts)
    coverage = previous["content"] if previous and semantic_store.built_over_current_facts(
        ledger.db, KIND_COVERAGE, mid, fp, policy, previous["meta"].get("fact_input_binding"),
        fact_binding, _fact_kind(scfg)) else None
    if not coverage or not coverage.get("evaluated"):
        from semantic_audit import evaluate_source_fact_coverage
        if run.jev_skip is not None:
            coverage = {"status": "SKIPPED", "evaluated": False, "choice": None,
                        "confidence": None, "failure_reason": run.jev_skip,
                        "findings": [{"code": "source_fact_coverage_unevaluated"}]}
        else:
            coverage = evaluate_source_fact_coverage(
                run.jev_client, member["body_original"], facts, run.deadline,
                target_id=f"m{mid}", match_threshold=scfg["match_threshold"])
            reason = semantic_audit_rules.jev_skip_reason(getattr(run.jev_client, "last_error", None))
            if not coverage["evaluated"] and reason is not None:
                run.skip_jev(reason, "coverage_skip")
                coverage = {"status": "SKIPPED", "evaluated": False, "choice": None,
                            "confidence": None, "failure_reason": reason,
                            "findings": [{"code": "source_fact_coverage_unevaluated"}]}
        run.guard("coverage_result")
        # an identical unevaluated re-run is a durable wait, not new
        # information — record the outcome once (FIX-SD1)
        if (previous is None or previous["content"] != coverage
                or previous["meta"].get("fact_input_binding") != fact_binding):
            ledger.artifact_add(
                KIND_COVERAGE, json.dumps(coverage, ensure_ascii=False),
                project_id=pid, message_id=mid, model=jev.model_in_use(scfg),
                meta={VERSION_KEY: CURRENT_VERSION, "inference_requests": semantic_transport.inference_requests(), "fingerprint": fp, "policy_fingerprint": policy,
                      "fact_input_binding": fact_binding,
                      "technical_status": "complete" if coverage["evaluated"] else "pending"})
    run.coverage_by_target[mid] = ([] if coverage.get("status") == "SKIPPED"
                                   else coverage["findings"])
    if not coverage["evaluated"] and coverage.get("status") != "SKIPPED":
        run.incomplete = _why(run.diagnostics, f"coverage_{coverage.get('failure_reason')}")
        error = getattr(run.jev_client, "last_error", None)
        if error is not None and jev.failure_class(error) == "failed":
            run.hard_fail = True
        elif (error is not None and jev.failure_class(error) == "retry"
              or coverage.get("failure_reason") in ("model", "retry")):
            run.retryable_failure = True
        return STOP
    return None

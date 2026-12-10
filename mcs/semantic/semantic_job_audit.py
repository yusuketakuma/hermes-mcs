"""意味解析ジョブの要約監査段: 主張監査と1回だけの修復を行い、対象ごとの結果を確定する。"""
from __future__ import annotations
import json
from contextlib import nullcontext
import mcs_util
from mcs_util import strict_json
from inference_version import CURRENT_VERSION, VERSION_KEY, current_meta_pred, valid_meta_pred
import provider_registry
import semantic_audit
import semantic_jev as jev
import semantic_publication as v4
import semantic_render
import semantic_runtime as runtime
import semantic_transport
from semantic_audit_rules import audit_code, audit_status_for
import semantic_audit_rules
from semantic_policy import (KIND_ASSESS, KIND_AUDIT, KIND_FACTS, KIND_FACTS_V2,
                             KIND_REPAIR, KIND_SUMMARY)
from semantic_summary_stages import (
    _claim_input_binding,
    _empty_repair_prior,
    _jev_fail_flag,
    _prior_pending_findings,
    _store_empty_repair,
    _summarize_observed,
    _summary_repair_evidence,
    _why,
    _write_result,
)
from semantic_job_run import NEXT, STOP


class TargetAudit:
    """The audit state of one target's summary across its initial audit and one repair."""

    def __init__(self, run, mid, facts, revision, summary, producer, repaired, *,
                 prev_audit, pass_unverified, recovered):
        self.mid = mid
        self.facts = facts
        self.revision = revision
        self.summary = summary
        self.producer = producer
        self.repaired = repaired
        self.prev_audit = prev_audit
        self.pass_unverified = pass_unverified
        self.recovered = recovered
        self.audit_client = run.jev_client
        self.req0 = self.audit_client.requests_made if self.audit_client else 0
        self.findings = []
        self.status = "PENDING"
        self.claim_input_binding = None
        self.jev_outcome = "unknown"
        self.empty_unverified = False
        self.held_error = None
        self.empty_repair = recovered is not None
        self.empty_prior = recovered['meta']['prior'] if recovered else None
        self.empty_repair_id = recovered['meta']['repair_artifact_id'] if recovered else None
        self.code_f = None
        self.jev_f = None

    def hold_empty(self, run):
        """Hold this target's empty-claim candidate unverified."""
        run.held_empty_targets.add(self.mid)
        self.empty_unverified = run.incomplete = run.resource_wait = True


def audit_target(run, t):
    """Audit one target's summary (initial + at most one repair) and record its result.

    Returns STOP when the pass must stop, NEXT when the target waits, else None."""
    for attempt in range(2):      # initial + at most one repair
        if t.summary.get("_input_oversize") is True or t.summary.get("_output_overlong") is True:
            t.findings = audit_code(run.bundle, t.facts, t.summary)
            t.status = "NEEDS_REVIEW"
            break
        if t.summary.get("claims") == []:
            if _empty_claims(run, t):
                break
        elif _claim_audit(run, t, attempt):
            break
        if t.status == "REPAIR_REQUIRED" and not t.repaired and _repair(run, t):
            continue
        break
    if run.not_sent is not None:
        return STOP
    if t.held_error is not None:
        # member-bound hold in the reserved repair path: this target
        # waits without consuming audit state — later targets still run
        _why(run.diagnostics, t.held_error.stage)
        run.held_member_targets[t.mid] = t.held_error.stage
        run.incomplete = run.resource_wait = True
        return NEXT
    if t.empty_repair and t.status == "PENDING":
        t.hold_empty(run)
    if t.empty_unverified:
        return NEXT
    _finish_target(run, t)
    return None


def _empty_claims(run, t):
    """Mark an empty claim list for the one repair, or commit it once that repair is spent; True stops the attempts."""
    ledger, pid, mid = run.ledger, run.pid, t.mid
    if not _prior_audit_bound(run, t):
        # A malformed or otherwise unbound prior audit of this input is
        # unknown; do not let a fresh empty result replace that evidence.
        _why(run.diagnostics, "audit_empty_unverified")
        t.hold_empty(run)
        return True
    if t.repaired or t.summary.get("_input_oversize"):
        _settle_empty(run, t)
        return True
    _why(run.diagnostics, "audit_empty_unverified")
    t.empty_repair = True
    t.empty_prior = _empty_repair_prior(ledger.db, pid, mid)
    t.code_f = [{"code": "summary_empty_unverified"}]
    t.jev_f = []
    t.findings = t.code_f
    t.status = "REPAIR_REQUIRED"
    t.claim_input_binding = _claim_input_binding(
        pid, mid, run.fp, run.policy, t.revision, t.summary, t.facts)
    return False


# Audit rows a new result for this input would follow: rows of another
# fingerprint, another (valid) inference version, or a policy proven different
# judged another input; a row whose meta cannot be read might be of this input
# and counts. A policy left unreadable still counts: it proves no exclusion.
_PRIOR_AUDIT_SCOPE = (
    "CASE WHEN json_valid(meta) AND json_type(meta)='object' "
    "AND json_type(meta,'$.fingerprint')='text' "
    "AND (" + valid_meta_pred('meta') + ")=1 "
    "THEN CASE WHEN json_extract(meta,'$.fingerprint')=? "
    "AND (" + current_meta_pred('meta') + ")=1 "
    "AND (CASE WHEN json_type(meta,'$.policy_fingerprint')='text' "
    "THEN json_extract(meta,'$.policy_fingerprint')=? ELSE 1 END)=1 "
    "AND (CASE WHEN json_type(meta,'$.invalidated') IN ('integer','true') "
    "AND json_extract(meta,'$.invalidated')=1 THEN 0 ELSE 1 END)=1 "
    "THEN 1 ELSE 0 END ELSE 1 END")


def _prior_audit_bound(run, t):
    """Whether the latest audit of this input is the one this pass read as its prior audit (or none exists)."""
    prior_row = run.ledger.db.execute(
        "SELECT content,meta FROM artifacts WHERE kind=? AND project_id=? AND message_id=? "
        f"AND {_PRIOR_AUDIT_SCOPE} ORDER BY artifact_id DESC LIMIT 1",
        (KIND_AUDIT, run.pid, t.mid, run.fp, run.policy)).fetchone()
    if prior_row is None:
        return True
    try:
        return (t.prev_audit is not None
                and strict_json(prior_row['content']) == t.prev_audit['content']
                and strict_json(prior_row['meta']) == t.prev_audit['meta'])
    except (ValueError, TypeError, RecursionError):
        return False


def _settle_empty(run, t):
    """Commit an empty claim list whose one repair is spent as NEEDS_REVIEW, disclosing why it is unconfirmed."""
    limitations = t.summary.get("code_limitations")
    limitations = list(limitations) if isinstance(limitations, list) else []
    if semantic_render.EMPTY_SUMMARY_LIMITATION not in limitations:
        limitations.append(semantic_render.EMPTY_SUMMARY_LIMITATION)
    t.summary["code_limitations"] = limitations
    t.status = "NEEDS_REVIEW"
    t.findings = [{"code": "summary_empty_unverified"}, {"code": "repair_unavailable"}]
    t.claim_input_binding = _claim_input_binding(
        run.pid, t.mid, run.fp, run.policy, t.revision, t.summary, t.facts)


def _claim_audit(run, t, attempt):
    """Audit (or resume auditing) the summary's claims and set its status; True stops the attempts."""
    ledger, scfg, pid, mid, fp, policy = run.ledger, run.scfg, run.pid, t.mid, run.fp, run.policy
    summary, facts = t.summary, t.facts
    if not isinstance(summary.get("claims"), list):
        _why(run.diagnostics, "audit_claims_invalid")
        if t.empty_repair:
            t.hold_empty(run)
        else:
            run.hard_fail = run.incomplete = True
        return True
    code_f = t.code_f = (audit_code(run.bundle, facts, summary) + run.coverage_by_target.get(mid, [])
                         + run.detail_findings.get(mid, []))
    t.claim_input_binding = _claim_input_binding(pid, mid, fp, policy, t.revision, summary, facts)
    before_audit = getattr(run.jev_client, "requests_made", None)
    # A recovered candidate with negative answers recorded before
    # a stop resumes that audit: only the claims not yet answered
    # are asked, the recorded answers stay as observed, and the
    # result is committed (NEEDS_REVIEW) instead of a new audit
    # outvoting them. The record is not rewritten until it grows.
    recorded = (t.recovered.get('recorded_audit') if t.recovered is not None and attempt == 0
                else None)
    if t.empty_repair and run.jev_client is not None and recorded is None:
        _store_empty_repair(ledger, pid, mid, fp, policy, t.revision,
            scfg['summary_mode'], facts, summary, t.producer, t.empty_repair_id, t.empty_prior,
            run.guard, audit_state='inflight')

    def record_empty_repair_audit(findings, verdict=False):
        # What the audit observed is recorded before anything can
        # stop the pass, and survives any stop while this worker
        # owns the job and the source is unchanged: a negative
        # answer or finding holds the candidate, so a later audit
        # cannot outvote it. Answers with no finding hold
        # nothing ('ready': the next pass audits afresh).
        adverse = [item for item in findings if not isinstance(item, dict)
                   or item.get('code') != 'support_unevaluated']
        if recorded is not None:
            if summary.get('_claim_audit') == recorded['answers']:
                return      # nothing new: the record stands as it is
            adverse.extend(item for item in recorded['findings'] if item not in adverse)
        partial = ({'answers': summary.get('_claim_audit') or {}, 'findings': adverse,
                    **({'evaluated': True} if verdict else {})} if adverse else {})
        _store_empty_repair(ledger, pid, mid, fp, policy, t.revision,
            scfg['summary_mode'], facts, summary, t.producer, t.empty_repair_id, t.empty_prior,
            run.owner_guard, partial_answers=partial, audit_state='held' if partial else 'ready')

    try:
        if recorded is not None:
            jev_f, evaluated = semantic_audit.resume_claim_audit(
                run.jev_client, run.bundle, summary, recorded, run.deadline,
                scfg["match_threshold"], scfg["max_questions_per_request"])
        else:
            jev_f, evaluated = semantic_audit.audit_claims(
                run.jev_client, run.bundle, summary, run.deadline,
                scfg["match_threshold"], scfg["max_questions_per_request"])
    except runtime.RuntimeGuardError as error:
        if t.empty_repair and run.jev_client is not None:
            record_empty_repair_audit(semantic_audit.claim_answers_findings(
                summary.get('_claim_audit') or {}, scfg["match_threshold"]))
        if not isinstance(error, (runtime.LLMNotSent, runtime.RuntimeBudget)):
            raise
        # Jev cutoff/budget: earlier targets commit below. A repair
        # already applied this pass is kept as a PENDING result, so
        # the next pass re-audits the repaired text (INV-10: the
        # one repair is spent, never refunded).
        run.not_sent = error
        run.incomplete = True
        if attempt and not t.empty_repair:
            summary["audit_status"] = "PENDING"
            if run.fact_source == 'canonical' and t.producer.get('repair_evidence'):
                t.producer = {**t.producer, 'repair_render_phase': 'pending'}
            run.results[mid] = {
                "summary": summary, "status": "PENDING",
                "findings": code_f + [{"code": "support_unevaluated"}],
                "repaired": True, "fresh": True,
                "producer": t.producer, "jev_outcome": "unknown",
                "claim_input_binding": t.claim_input_binding,
                "jev_requests": (run.jev_client.requests_made - t.req0)
                if run.jev_client else 0}
        return True
    t.jev_f = jev_f
    if t.empty_repair and run.jev_client is not None:
        # An evaluated verdict with findings is recorded too, until
        # its result is committed (empty_repair_consumed): a stop
        # before the commit replays it next pass. A clean one
        # records nothing to hold.
        record_empty_repair_audit(jev_f, verdict=evaluated)
    if not evaluated and run.jev_skip is None:
        skip = semantic_audit_rules.jev_skip_reason(getattr(run.jev_client, "last_error", None))
        if skip is not None:
            run.skip_jev(skip, "claim_audit_skip")
    after_audit = getattr(t.audit_client, "requests_made", None)
    sent = (type(before_audit) is int and type(after_audit) is int
            and after_audit > before_audit)
    observed = summary.get("_claim_audit", {})
    claim_ids = [claim.get("claim_id") for claim in summary["claims"] if isinstance(claim, dict)]
    valid_ids = (len(claim_ids) == len(summary["claims"])
                 and all(isinstance(claim_id, str) for claim_id in claim_ids))
    if ((sent or recorded is not None) and evaluated and valid_ids and claim_ids
            and isinstance(observed, dict)
            and set(observed) == set(claim_ids)):
        t.jev_outcome = "done"
    elif sent and isinstance(observed, dict) and observed:
        t.jev_outcome = "partial"
    elif run.jev_skip is not None and t.prev_audit is None and not sent and not observed:
        t.jev_outcome = "skipped"
    else:
        t.jev_outcome = "unknown"
    if not evaluated and run.jev_skip is None:
        reason = summary.pop("_claim_audit_reason", None)
        if reason in ("claims_empty", "claims_invalid", "client_unavailable", "options_invalid", "response_invalid"):
            _why(run.diagnostics, f"audit_{reason}")
            # A saved empty/invalid claim list is reused unchanged on each retry.
            run.hard_fail |= reason in ("claims_empty", "claims_invalid")
            run.resource_wait |= reason == "client_unavailable"
            run.retryable_failure |= reason == "response_invalid"
        else:
            flag = _jev_fail_flag(getattr(run.jev_client, "last_error", None))
            _why(run.diagnostics, f"audit_jev_{flag}" if flag else "audit_unevaluated")
            run.resource_wait |= flag == "resource"
            run.retryable_failure |= flag == "retryable"
            run.hard_fail |= flag == "hard"
    prior_blocked = False
    if not evaluated and run.jev_skip is not None:
        known, unbound = _prior_pending_findings(ledger.db, pid, mid, fp, policy,
                                                 t.revision, scfg["summary_mode"], t.repaired, t.prev_audit,
                                                 summary, t.claim_input_binding)
        unbound = unbound or t.pass_unverified
        prior_blocked = bool(known) or unbound or attempt > 0
        if known:
            jev_f.extend(f for f in known if f not in jev_f)
        if unbound or attempt > 0:
            jev_f.append({"code": "prior_audit_unverified"})
        if any(f.get("code") != "support_unevaluated" for f in jev_f):
            prior_blocked = True
    t.findings = code_f + jev_f
    t.status = (semantic_audit_rules.optional_audit_status(code_f, jev_f, run.jev_skip, t.repaired)
                if not evaluated and run.jev_skip is not None
                else audit_status_for(code_f, jev_f, evaluated, t.repaired))
    if recorded is not None and t.status not in ("NEEDS_REVIEW", "PENDING"):
        # A resumed audit with a recorded negative is never released (fail closed).
        t.status = "PENDING"
    if prior_blocked:
        # A skipped re-audit cannot clear an earlier negative result
        # or certify a repair that has not itself been re-evaluated.
        t.status = "PENDING"
        run.resource_wait = True
    return False


def _repair(run, t):
    """Reserve and run the one repair of a rejected summary; True audits the repaired text."""
    ledger, scfg, pid, mid, fp, policy = run.ledger, run.scfg, run.pid, t.mid, run.fp, run.policy
    members, llm_fn = run.members, run.llm_fn
    run.guard("repair_reservation")
    # Preserve the rejected original and its exact audit before
    # dispatch: a crash or empty repair must not erase a finding.
    repair_pending = {"summary": {**t.summary, "audit_status": "PENDING"},
                      "status": "PENDING", "findings": t.findings, "repaired": True,
                      "producer": t.producer, "jev_outcome": t.jev_outcome,
                      "claim_input_binding": t.claim_input_binding,
                      "jev_requests": (t.audit_client.requests_made - t.req0) if t.audit_client else 0}
    empty_repair = t.empty_repair
    with ledger.db:
        if not ledger.db.in_transaction:
            ledger.db.execute('BEGIN IMMEDIATE')
        run.guard("repair_reservation_tx")
        if not empty_repair:
            _write_result(ledger, pid, mid, repair_pending, fp, members,
                          "PENDING", policy, scfg["summary_mode"], model=jev.model_in_use(scfg))
        repair_id = ledger.artifact_add_tx(
            KIND_REPAIR, json.dumps({"target_message_id": mid}),
            project_id=pid, message_id=mid, model=semantic_transport.llm_model(),
            meta={VERSION_KEY: CURRENT_VERSION, "inference_requests": semantic_transport.inference_requests(), "fingerprint": fp, "policy_fingerprint": policy, "repair_count": 1,
                  **({'empty_repair': True} if empty_repair else {})})
    t.repaired = True
    if empty_repair:
        t.empty_repair_id = repair_id
    repair_answers = []

    def summary_repair_llm(prompt):
        previous_requests = set(semantic_transport.inference_requests())
        value = llm_fn(prompt)
        record = (None if empty_repair else
                  semantic_transport.repair_answer_record(prompt, value, previous_requests))
        if record is not None:
            repair_answers.append(record)
        return value

    try:
        with (semantic_transport.quality_repair() if not empty_repair else nullcontext()):
            summary2, repair_producer = _summarize_observed(
                summary_repair_llm, run.bundle, mid, t.facts, run.verdicts.get(mid, {}),
                feedback=[f.get("code", "") + " " +
                          f.get("statement", f.get("claim", ""))
                          for f in t.code_f + t.jev_f])
    except runtime.RuntimeGuardError as error:
        if not runtime.llm_request_was_dispatched(error):
            # A proven pre-dispatch stop did not spend the one
            # repair. A crash or post-dispatch stop still does.
            with ledger.db:
                ledger.db.execute(
                    "DELETE FROM artifacts WHERE artifact_id=?",
                    (repair_id,))
                if not empty_repair:
                    repair_pending["repaired"] = False
                    _write_result(ledger, pid, mid, repair_pending, fp, members,
                                  "PENDING", policy, scfg["summary_mode"], model=jev.model_in_use(scfg))
        if isinstance(error, (runtime.LLMNotSent,
                              runtime.RuntimeBudget)):
            if getattr(error, "stage", None) in semantic_transport.MEMBER_HOLD_STAGES:
                t.held_error = error
            else:
                run.not_sent = error
            run.incomplete = True
            return False
        raise
    if summary2 is not None and summary2.get("_input_oversize") is not True:
        if not empty_repair and repair_producer.get('providers') in [[name] for name in provider_registry.CLOUD_PROVIDERS]:
            repair_producer = _cloud_repair_producer(run, t, summary2, repair_producer, repair_id, repair_answers)
        t.summary = summary2
        t.producer = repair_producer
        if empty_repair and isinstance(t.summary.get('claims'), list) and t.summary['claims']:
            _store_empty_repair(ledger, pid, mid, fp, policy, members[mid]['revision'],
                scfg['summary_mode'], t.facts, t.summary, t.producer, repair_id, t.empty_prior, run.guard)
        t.summary["_facts"] = t.facts
        return True
    if empty_repair:
        if summary2 is None:
            _settle_empty(run, t)
        else:
            # An oversize result keeps the prior pair; with no candidate left,
            # the next pass releases the marker (empty_repair_result_missing).
            t.hold_empty(run)
        return False
    t.status = "NEEDS_REVIEW"
    t.findings.append({"code": "repair_unavailable"})
    return False


def _cloud_repair_producer(run, t, summary2, repair_producer, repair_id, repair_answers):
    """Bind a cloud repair to its proof of evidence, or drop its provenance when unproven."""
    ledger, pid, mid, fp, policy = run.ledger, run.pid, t.mid, run.fp, run.policy
    fact_kind = KIND_FACTS_V2 if run.fact_source == 'canonical' else KIND_FACTS
    refs = {}
    for key, kind in (('facts_id', fact_kind), ('assessment_id', KIND_ASSESS),
                      ('original_summary_id', KIND_SUMMARY), ('audit_id', KIND_AUDIT)):
        row = ledger.db.execute("SELECT artifact_id FROM artifacts WHERE kind=? AND project_id=? "
            "AND message_id=? AND artifact_id<? AND CASE WHEN json_valid(meta) THEN "
            "json_extract(meta,'$.fingerprint')=? AND json_extract(meta,'$.policy_fingerprint')=? "
            "AND (?!=? OR json_extract(meta,'$.fact_id') IS NULL) ELSE 0 END "
            "ORDER BY artifact_id DESC LIMIT 1",
            (kind, pid, mid, repair_id, fp, policy, kind, KIND_ASSESS)).fetchone()
        if row is not None:
            refs[key] = row['artifact_id']
    if len(repair_answers) == 1 and len(refs) == 4:
        repair_evidence = {'version': 1, 'project_id': pid, 'message_id': mid,
            'fact_kind': fact_kind, **refs, 'repair_id': repair_id, 'answer': repair_answers[0]}
        if _summary_repair_evidence(ledger.db, run.bundle, summary2, repair_evidence,
                                    fp, policy, run.members[mid]['revision'], render_phase='pre_render'):
            run.guard('summary_repair_evidence')
            proof_id = ledger.artifact_add(
                KIND_REPAIR, json.dumps({'target_message_id': mid,
                    '__mcs_internal_proof_v1': repair_evidence}, ensure_ascii=False),
                project_id=pid, message_id=mid, model=semantic_transport.llm_model(),
                meta={VERSION_KEY: CURRENT_VERSION, 'fingerprint': fp,
                      'policy_fingerprint': policy, 'repair_count': 1})
            repair_producer['repair_evidence'] = {
                'artifact_id': proof_id, 'hash': mcs_util.payload_hash(repair_evidence)}
        else:
            repair_producer = {'providers': [], 'complete': False}
    else:
        repair_producer = {'providers': [], 'complete': False}
    return repair_producer


def _finish_target(run, t):
    """Apply the mandatory render and keep this target's result for the commit."""
    mid, summary = t.mid, t.summary
    v2_doc = run.v2_docs_by_target.get(mid)
    if run.fact_source == "canonical" and v2_doc is not None:
        # T11: the adjudicated contract drives a mandatory render
        # layer — verified facts stay visible and non-terminal
        # obligations are disclosed as limitations even if the
        # model summary dropped them. Per-target doc: the LAST
        # member's doc must never leak into another target's
        # summary (C02).
        t.status = semantic_render.apply_mandatory_render(summary, t.findings, t.status,
                                                          v2_doc)
        if t.producer.get('repair_evidence'):
            t.producer = {**t.producer, 'repair_render_phase': 'rendered'}
    summary["audit_status"] = t.status
    if run.fact_source == "canonical":
        v4.record_stage(run.ledger, run.pid, mid, run.fp, run.policy,
                        "s7_summary_audit", t.status)
    run.results[mid] = {"summary": summary, "status": t.status,
                        "findings": t.findings, "repaired": t.repaired,
                        "fresh": True,
                        "producer": t.producer, "jev_outcome": t.jev_outcome,
                        "claim_input_binding": t.claim_input_binding,
                        "jev_skip_reason": run.jev_skip if t.status == "SKIPPED" else None,
                        "jev_requests": (t.audit_client.requests_made - t.req0)
                        if t.audit_client else 0}

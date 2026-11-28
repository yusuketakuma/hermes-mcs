"""Durable medication-event detail assessment.

The primary propositions describe a message as a whole.  Medication detail
is different: one message can report several medications with different
statuses or polarities.  This module asks the detail questions once per
extracted medication fact and stores each successful answer as an existing
``semantic_assess`` artifact, so a later attempt resumes at the first missing
fact/dimension.
"""
from __future__ import annotations
import semantic_policy

import json
import time

from mcs_util import loads_dict
from mcs_queries import iter_artifacts
from semantic_policy import KIND_ASSESS

# per-fact detail rows; distinct from semantic_policy.SCHEMA_VERSION
ASSESSMENT_SCHEMA_VERSION = "semantic-assessment/v2"


def _result(details: dict, findings: list, complete: bool,
            failure_reason: str | None = None) -> dict:
    return {"details": details, "complete": complete,
            "findings": findings, "failure_reason": failure_reason}


def _finite_confidence(value) -> float | None:
    if type(value) is bool or not isinstance(value, int | float):
        return None
    return float(value) if 0.0 <= value <= 1.0 else None


def _policy_fingerprint(scfg: dict) -> str | None:
    supplied = scfg.get("policy_fingerprint")
    if isinstance(supplied, str) and supplied:
        return supplied
    return semantic_policy.policy_fingerprint(scfg)


def _cached_details(db, project_id, target_id, source_fp, policy_fp,
                    wanted: dict) -> dict:
    """Newest valid complete detail per wanted (fact_id, dimension) -> options, in one history pass."""
    found = {}
    if db is None or not wanted:
        return found
    rows = iter_artifacts(db, KIND_ASSESS, project_id=project_id,
                          message_id=target_id, descending=True)
    for row in rows:
        meta = loads_dict(row["meta"])
        if meta is None:
            continue
        fact_id, dimension = meta.get("fact_id"), meta.get("dimension")
        if not isinstance(fact_id, str) or not isinstance(dimension, str):
            continue
        key = (fact_id, dimension)
        if key in found or key not in wanted:
            continue
        row_source = meta.get("source_fingerprint", meta.get("fingerprint"))
        if (meta.get("schema") != ASSESSMENT_SCHEMA_VERSION
                or row_source != source_fp
                or meta.get("policy_fingerprint") != policy_fp
                or meta.get("technical_status") != "complete"):
            continue
        content = loads_dict(row["content"])
        if content is None:
            continue
        choice = content.get("choice")
        confidence = _finite_confidence(content.get("confidence"))
        if not isinstance(choice, str) or choice not in wanted[key] \
                or confidence is None:
            continue    # an invalid newer row falls back to the next older one
        found[key] = {"choice": choice, "confidence": confidence}
        if len(found) == len(wanted):
            break
    return found


def _persist_detail(ledger, project_id, target_id, source_fp, policy_fp,
                    fact_id, dimension, choice, confidence, *, model=None) -> None:
    if ledger is None:
        return
    content = {
        "schema": ASSESSMENT_SCHEMA_VERSION,
        "target_message_id": target_id,
        "fact_id": fact_id,
        "dimension": dimension,
        "choice": choice,
        "confidence": confidence,
    }
    meta = {
        "schema": ASSESSMENT_SCHEMA_VERSION,
        "technical_status": "complete",
        "fingerprint": source_fp,
        "source_fingerprint": source_fp,
        "policy_fingerprint": policy_fp,
        "fact_id": fact_id,
        "dimension": dimension,
    }
    import semantic_jev as jev
    ledger.artifact_add(
        KIND_ASSESS, json.dumps(content, ensure_ascii=False),
        project_id=project_id, message_id=target_id, model=model or jev.JEV_MODEL,
        meta=meta)


def _member_context(bundle: dict) -> tuple[list, dict[int, dict]]:
    members = bundle.get("members")
    if not isinstance(members, list):
        raise ValueError("bundle_members_invalid")
    context = []
    by_id = {}
    for member in members:
        if not isinstance(member, dict):
            raise ValueError("bundle_member_invalid")
        message_id = member.get("message_id")
        body = member.get("body_original")
        if message_id is None or not isinstance(body, str):
            raise ValueError("bundle_member_source_invalid")
        if message_id in by_id:
            raise ValueError("bundle_member_duplicate")
        by_id[message_id] = member
        context.append({
            "id": f"m{message_id}",
            "role": "context",
            "message_id": message_id,
            "posted_at": member.get("posted_at", ""),
            "sender": member.get("sender", {}),
            "text": body,
        })
    return context, by_id


def _event_state(fact: dict, context: list,
                 members: dict[int, dict]) -> tuple[dict, str | None]:
    fact_id = fact.get("fact_id")
    statement = fact.get("statement")
    evidence = fact.get("_evidence")
    if not isinstance(fact_id, str) or not fact_id:
        return {}, "medication_detail_fact_invalid"
    if not isinstance(statement, str) or not statement.strip():
        return {}, "medication_detail_fact_invalid"
    if not isinstance(evidence, dict):
        return {}, "medication_detail_evidence_missing"
    evidence_id = evidence.get("evidence_id")
    message_id = evidence.get("message_id")
    quote = evidence.get("quote")
    start = evidence.get("start_codepoint")
    end = evidence.get("end_codepoint")
    source = members.get(message_id)
    revision = evidence.get("revision_id", "")
    if (not isinstance(evidence_id, str) or not evidence_id
            or source is None or not isinstance(quote, str)
            or revision != source.get("revision", "")
            or type(start) is not int or type(end) is not int
            or not 0 <= start < end <= len(source["body_original"])
            or source["body_original"][start:end] != quote):
        return {}, "medication_detail_evidence_invalid"

    evidence_entry = {
        "id": evidence_id,
        "role": "evidence_quote",
        "message_id": message_id,
        "revision_id": revision,
        "start_codepoint": start,
        "end_codepoint": end,
        "text": quote,
    }
    state_context = [*context, evidence_entry]
    drug = next((fact.get(name) for name in
                 ("drug_ref", "drug", "drug_name", "medication")
                 if isinstance(fact.get(name), str) and fact.get(name)), None)
    target = {
        "id": f"fact:{fact_id}",
        "role": "target",
        "text": statement.strip(),
        "fact_id": fact_id,
        "drug": drug,
        "drug_ref": fact.get("drug_ref"),
        "time_text": fact.get("time_text"),
        "status": fact.get("status"),
        "polarity": fact.get("polarity"),
        "evidence": {
            "id": evidence_id,
            "message_id": message_id,
            "start_codepoint": start,
            "end_codepoint": end,
            "text": quote,
        },
    }
    return {"target": target, "context": state_context}, None


def _append_finding(findings: list, code: str, fact_id=None,
                    dimension=None, **extra) -> None:
    item = {"code": code}
    if fact_id is not None:
        item["fact_id"] = fact_id
    if dimension is not None:
        item["dimension"] = dimension
    item.update(extra)
    findings.append(item)


def evaluate_medication_events(ledger, bundle: dict, target_id, facts: list,
                               jev_client, scfg: dict,
                               deadline: float | None, *, skip_unavailable=False, guard=None) -> dict:
    """Evaluate every extracted medication event independently.

    A complete detail result is durable at ``(source fingerprint, policy
    fingerprint, fact_id, dimension)``.  The primary message-level
    proposition is intentionally not consulted: an extracted medication fact
    remains eligible even when a broad primary result was ``NO_MATCH``.
    Runtime guard errors are control-flow signals and are re-raised for the
    worker; Jev/model failures return an incomplete result. With ``guard``
    (the received-result check), the valid answers of a request whose re-ask
    only the deadline stops are stored before that stop goes on.
    """
    import semantic_jev as jev
    from semantic_runtime import RuntimeBudget, RuntimeGuardError

    details = {}
    findings = []
    if not isinstance(bundle, dict) or not isinstance(facts, list):
        return _result(details, [{"code": "medication_detail_input_invalid"}],
                       False, "invalid")
    if not isinstance(scfg, dict):
        return _result(details, [{"code": "medication_detail_input_invalid"}],
                       False, "invalid")
    source_fp = bundle.get("source_fingerprint")
    project_id = bundle.get("project_id")
    policy_fp = _policy_fingerprint(scfg)
    if not isinstance(source_fp, str) or not source_fp or not policy_fp:
        return _result(details, [{"code": "medication_detail_fingerprint_invalid"}],
                       False, "invalid")
    threshold = scfg.get("match_threshold", jev.MATCH_THRESHOLD)
    if (_finite_confidence(threshold) is None):
        return _result(details, [{"code": "medication_detail_threshold_invalid"}],
                       False, "invalid")
    threshold = float(threshold)

    try:
        context, members = _member_context(bundle)
    except ValueError as error:
        return _result(details, [{"code": str(error)}], False, "invalid")
    if target_id not in members:
        return _result(details, [{"code": "medication_detail_target_invalid"}],
                       False, "invalid")

    events = []
    seen_ids = set()
    for fact in facts:
        if not isinstance(fact, dict) or fact.get("kind") != "medication_event":
            continue
        fact_id = fact.get("fact_id")
        if not isinstance(fact_id, str) or not fact_id or fact_id in seen_ids:
            _append_finding(findings, "medication_detail_fact_invalid", fact_id)
            continue
        seen_ids.add(fact_id)
        events.append(fact)

    if findings:
        return _result(details, findings, False, "invalid")
    if not events:
        return _result(details, findings, True)
    if jev_client is None and not skip_unavailable:
        _append_finding(findings, "medication_detail_technical_error")
        return _result(details, findings, False, "technical")

    cache = _cached_details(
        ledger.db if ledger is not None else None,
        project_id, target_id, source_fp, policy_fp,
        {(fact["fact_id"], dimension): options for fact in events
         for dimension, (_, options) in jev.MED_DETAIL_QUESTIONS.items()})
    skipped = False
    for fact in events:
        fact_id = fact["fact_id"]
        state, state_error = _event_state(fact, context, members)
        if state_error:
            _append_finding(findings, state_error, fact_id)
            return _result(details, findings, False, "invalid")
        details.setdefault(fact_id, {})
        # Keep the event's state and question order, respecting the same
        # configured request bound as proposition and fact audits. Persist
        # each successful chunk before asking the next one.
        missing = {dimension: jev.choice_question(
                       instructions + " Determine this from the original evidence "
                       "quote and same-thread context. The target statement and "
                       "its status/polarity are unverified extraction candidates, "
                       "not authoritative source facts.", options)
                   for dimension, (instructions, options) in jev.MED_DETAIL_QUESTIONS.items()
                   if cache.get((fact_id, dimension)) is None}
        limit = scfg.get("max_questions_per_request", 12)
        if type(limit) is not int or not 1 <= limit <= 48:
            _append_finding(findings, "medication_detail_input_invalid", fact_id)
            return _result(details, findings, False, "invalid")
        answers = {}
        details[fact_id].update({dimension: cache[(fact_id, dimension)]["choice"]
                                for dimension in jev.MED_DETAIL_QUESTIONS
                                if (fact_id, dimension) in cache})
        keys = list(missing)
        if keys and jev_client is None:
            skipped = True
        def keep_detail(dimension, answer):
            options = jev.MED_DETAIL_QUESTIONS[dimension][1]
            choice = answer.get("choice") if isinstance(answer, dict) else None
            confidence = _finite_confidence(answer.get("confidence")) if isinstance(answer, dict) else None
            if not isinstance(choice, str) or choice not in options or confidence is None:
                return False
            _persist_detail(ledger, project_id, target_id, source_fp, policy_fp,
                            fact_id, dimension, choice, confidence, model=jev.model_in_use(scfg))
            answers[dimension] = {"choice": choice, "confidence": confidence}
            details[fact_id][dimension] = choice
            return True

        for start in range(0, len(keys) if jev_client is not None else 0, limit):
            part = {dimension: missing[dimension] for dimension in keys[start:start + limit]}
            if deadline is not None and time.monotonic() > deadline:
                _append_finding(findings, "medication_detail_deadline", fact_id, next(iter(part)))
                return _result(details, findings, False, "deadline")
            # A request's valid answers arrive before its malformed rest is
            # asked again; only the deadline stopping that re-ask lets them be
            # stored here, once the received-result guard still holds.
            checkpoint = {}

            def keep(valid, part=part, checkpoint=checkpoint):
                checkpoint.update((d, a) for d, a in valid.items() if d in part)

            try:
                response = jev.evaluate_once_more(jev_client, state, part, deadline,
                                                  on_valid_answers=keep)
            except RuntimeBudget:
                if guard is not None and checkpoint:
                    guard("medication_detail_result")
                    for dimension in part:
                        if dimension in checkpoint:
                            keep_detail(dimension, checkpoint[dimension])
                raise
            except RuntimeGuardError:
                raise
            except Exception as error:
                finding = {"code": "medication_detail_technical_error",
                           "fact_id": fact_id, "dimension": next(iter(part))}
                if isinstance(error, jev.JevError):
                    finding["kind"] = error.kind
                findings.append(finding)
                return _result(details, findings, False, "technical")
            # The deadline stops the next send above, never an answer already
            # received: the client's result guard has checked everything else.
            received = response.get("answers") if isinstance(response, dict) else None
            received = received if isinstance(received, dict) else {}
            for dimension in part:
                if not keep_detail(dimension, received.get(dimension)):
                    _append_finding(findings, "medication_detail_technical_error", fact_id, dimension,
                                    kind="protocol_error")
                    return _result(details, findings, False, "technical")
        for dimension in jev.MED_DETAIL_QUESTIONS:
            answer = cache.get((fact_id, dimension)) or answers.get(dimension)
            if answer is None:
                continue
            choice, confidence = answer["choice"], answer["confidence"]
            details[fact_id][dimension] = choice
            if (confidence >= threshold and dimension in ("status", "polarity")
                    and fact.get(dimension) != choice):
                _append_finding(findings, "medication_detail_mismatch",
                                fact_id, dimension, extracted=fact.get(dimension),
                                assessed=choice)
            if confidence < threshold:
                _append_finding(findings, "medication_detail_low_confidence",
                                fact_id, dimension, confidence=confidence)

    if skipped:
        _append_finding(findings, "medication_detail_unevaluated")
        return _result(details, findings, False, "skipped")
    return _result(details, findings, True)

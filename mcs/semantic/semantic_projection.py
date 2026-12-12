"""Canonical ``semantic-facts/v2`` -> legacy read-model projection.

The canonical document is the source of truth; downstream consumers
still speak the legacy fact shape during migration.  The projection is
one-way and explicitly lossy: fields that have no v2 analogue stay
None rather than being invented. Categories with no legacy slot
(allergy, adverse events, vitals, preferences, observations) remain
in ``canonical_facts`` with their evidence and validation state.
Only VERIFIED facts enter the persisted legacy projection. Assessment
and Loop inputs retain unverified candidates without upgrading their status.
"""
from __future__ import annotations

# Bump whenever project_v2_doc_legacy's output changes for the same
# canonical document: writers store it in the row meta and reuse an
# existing projection only when the version matches, so a reprocessed
# message never keeps serving an older projection's clinical semantics.
PROJECTION_VERSION = 7


def projection_current(meta: dict, doc_hash: str) -> bool:
    """A projection row is reusable only for the same document and version."""
    from inference_version import is_current
    return (is_current(meta) and meta.get("doc_hash") == doc_hash
            and meta.get("projection_version") == PROJECTION_VERSION)

# ---------------------------------------------------------------------

_V2_TO_V1_KIND = {
    "medication_event": "medication_event",
    "medication_exposure": "medication_event",
    "allergy_intolerance": "observation",
    "adverse_drug_event": "observation",
    # Adherence/administration reports are observations about taking a
    # drug, not a current prescription — never a legacy medication.
    "adherence_administration": "observation",
    "symptom_state": "symptom",
    "vital_lab": "observation",
    "care_event": "schedule",
    "request_pending": "explicit_request",
    "preference": "preference",
    "other_observation": "observation",
}
_V2_TO_V1_STATUS = {
    "considering": "considered", "planned": "planned",
    "ordered": "order_reported", "reported": "execution_reported",
    "in_progress": "execution_reported", "performed": "execution_reported",
    "done": "execution_reported", "cancelled": "cancelled",
}


def _v2_drug_ref(statement: str) -> str | None:
    """Best-effort entity token for the legacy ``drug_ref`` slot —
    longest katakana/alphanumeric run, deterministic tie-break."""
    from semantic_facts import entity_tokens
    tokens = entity_tokens(statement)
    if not tokens:
        return None
    return sorted(tokens, key=lambda t: (-len(t), t))[0]


def project_v2_facts(doc: dict, *, request_details: bool = False) -> list:
    """Project a validated ``semantic-facts/v2`` document into the
    legacy fact shape consumed by assessment/loops/render.

    Facts without verified evidence keep ``evidence_refs`` empty and
    ``validation_status`` ``unverified`` — projection never upgrades.
    ``request_details=True`` is staging-only: feeding its assignee/time
    values into persisted Loop identities requires an owner decision.
    """
    from clinical_dates import absolute_date

    def _mid(v):
        # v2 doc JSON carries message ids as strings; bundle members key
        # on ints — a string id makes audit lookup fail on good evidence
        # (C01). Normalize at the projection boundary.
        try:
            return int(v)
        except (TypeError, ValueError):
            return v
    evidence_by_id = {e["evidence_id"]: e
                      for e in doc.get("evidence", [])
                      if isinstance(e, dict) and e.get("evidence_id")}
    message_id = _mid(doc.get("source", {}).get("message_id", ""))
    revision = doc.get("source", {}).get("revision", "")
    out = []
    for fact in doc.get("facts", []):
        if not isinstance(fact, dict):
            continue
        ev_ids = [ref for ref in fact.get("evidence_ids", [])
                  if ref in evidence_by_id]
        ev = evidence_by_id[ev_ids[0]] if ev_ids else None
        event_time = fact.get("event_time", "unknown")
        occurred = absolute_date(event_time)
        kind = _V2_TO_V1_KIND.get(fact.get("kind"), "other")
        if fact.get("kind") == "care_event" and fact.get("workflow_status") not in (
                "planned", "ordered", "pending", "considering", "on_hold", "in_progress"):
            kind = "observation"
        legacy_ev = {
            "evidence_id": ev["evidence_id"],
            "message_id": _mid(ev.get("message_id", message_id)),
            "revision_id": ev.get("revision", revision),
            "start_codepoint": ev["start"],
            "end_codepoint": ev["end"],
            "quote": ev["quote"],
            "atom_id": ev.get("atom_id"),
        } if ev else None
        out.append({
            "fact_id": fact["fact_id"],
            "kind": kind,
            "statement": fact["statement"],
            "subject_ref": fact.get("subject", "unknown"),
            "drug_ref": _v2_drug_ref(fact["statement"])
                        if _V2_TO_V1_KIND.get(fact.get("kind"))
                        == "medication_event" else None,
            "status": _V2_TO_V1_STATUS.get(fact.get("workflow_status"),
                                           "not_stated"),
            "polarity": fact.get("polarity")
                        if fact.get("polarity") in
                        ("affirmed", "negated", "uncertain")
                        else "uncertain",
            "occurred_at": occurred,
            "time_text": None if event_time in (None, "unknown")
                         else event_time,
            "quantity": fact.get("quantity")
                        if isinstance(fact.get("quantity"), str)
                        and fact.get("quantity") != "unknown" else None,
            "evidence_refs": ev_ids,
            "validation_status": fact.get("validation_status",
                                          "unverified"),
            "_evidence": legacy_ev,
            "_v2_kind": fact.get("kind"),
            "_v2_provenance": fact.get("provenance"),
            "_v2_importance": fact.get("importance"),
        })
    if request_details:
        from semantic_facts import request_details as bound_details
        for fact, projected in zip(doc.get("facts", []), out, strict=True):
            details = bound_details(fact, [
                evidence_by_id[ref]["quote"] for ref in fact.get("evidence_ids", [])
                if ref in evidence_by_id])
            if details:
                projected["request_details"] = details
                projected["request_details_unverified"] = True
                projected["assignee_text"] = details.get("request_to") \
                    if details.get("request_to") not in (None, "unknown") else None
                if "due_text" in details:
                    projected["time_text"] = details["due_text"] \
                        if details["due_text"] != "unknown" else None
    return out


# ---------------------------------------------------------------------
# v2 -> extract_llm content-shape projection (T12 consumer migration)
# ---------------------------------------------------------------------

_V2_TO_LLM_ACTION = {
    "start": "start", "restart": "start", "stop": "stop",
    "cancelled": "stop", "increase": "increase",
    "decrease": "decrease", "change": "change",
}


def _v2_llm_subject(subject: str) -> str:
    """Canonical subject identity -> legacy med ``subject`` slot.
    Only ``patient:*`` maps to ``patient`` and ``role:family`` to
    ``family``; named persons (``person:*``), senders, staff, and
    unknown references all map to ``other`` — the legacy slot cannot
    represent them and projection stays honest."""
    if isinstance(subject, str) and subject.startswith("patient:"):
        return "patient"
    if isinstance(subject, str) and subject == "role:family":
        return "family"
    return "other"
_CARE_EVENT_KEYWORDS = [
    ("discharge", ("退院", "退院予定")), ("transfer", ("転院", "転棟")),
    ("admission", ("入院",)), ("fall", ("転倒", "転落")),
    ("eol", ("看取り", "終末期")), ("exam", ("検査", "採血", "画像")),
    ("family_contact", ("家族連絡", "ご家族へ連絡", "家族へ連絡")),
    ("visit", ("訪問", "往診")),
]


def _v2_med_status(fact: dict, quote=None) -> str | None:
    import re
    from clinical_scope import source_axes, source_polarity, CURRENT_MARK
    action = fact.get("action")
    workflow = fact.get("workflow_status")
    if isinstance(quote, str) and (re.search(r'[。！？!?;；\n]\s*\S', quote)
            or re.search(r'(?:開始|中止|中断|服用|内服|使用|投与)(?:は|を|が|も)?'
                         r'(?:して(?:いない|いません|いなかった|いませんでした)|'
                         r'しない|しません|しなかった|しませんでした|せず)', quote)):
        return None
    if workflow == "cancelled" \
            or (action in ("stop", "cancelled")
                and workflow in ("performed", "done", "reported")):
        name = _v2_drug_ref(fact.get('statement') or '')
        if (action not in ('stop', 'cancelled') or not isinstance(quote, str)
                or not name or quote.count(name) != 1
                or re.search(r'[。！？!?;；\n]\s*\S', quote)):
            return None
        stop = re.search(re.escape(name) + r'(?:\s*[0-9０-９.]+(?:mg|μg|mcg|g|錠|包))?'
                         r'(?:の(?:内服|服用|使用))?(?:を|は|も)?\s*'
                         r'(?P<action>中止|中断)(?:しました|した|済み)(?=$|[。！？!?、,\s])', quote, re.I)
        if stop is None:
            return None
        a, b = stop.span('action')
        subject = _v2_llm_subject(fact.get('subject'))
        owners = (source_axes(quote, stop.start(), stop.start() + len(name), default='unknown'),
                  source_axes(quote, a, b, default='unknown'))
        if (fact.get('polarity') != 'affirmed'
                or any(owner != subject or phase not in ('current', 'past') for owner, phase in owners)
                or re.search(r'[?？]|(?:でしょうか|ましたか|したか)|誤り|誤記|訂正|撤回|取消|取り消', quote)
                or source_polarity(quote, a, len(quote), target_end=b) is not False):
            return None
        return 'past'
    if not isinstance(quote, str) or not quote:
        return None
    name = _v2_drug_ref(fact.get('statement') or '')
    if not name or quote.count(name) != 1:
        return None
    start = quote.index(name)
    subject, status = source_axes(quote, start, start + len(name), default='unknown')
    if subject != _v2_llm_subject(fact.get('subject')):
        return None
    if workflow in ("considering", "planned", "ordered", "pending", "on_hold"):
        return "planned" if status == "planned" else None
    left = max(quote.rfind(mark, 0, start) for mark in '。！？!?;；\n') + 1
    ends = [quote.find(mark, start) for mark in '。！？!?;；\n']
    right = min((end for end in ends if end >= 0), default=len(quote))
    assertion = quote[left:right]
    direct = re.escape(name) + r'(?:\s*[0-9０-９.]+(?:mg|μg|mcg|g|錠|包))?(?:を|は|が|も)?\s*'
    for use in re.finditer(direct + r'(?:服用|内服|使用|投与|継続)(?:中|しています|している)', assertion, re.I):
        use_start = left + use.start() + len(name)
        owner, period = source_axes(quote, use_start, left + use.end(), default='unknown')
        if owner == _v2_llm_subject(fact.get('subject')) and period == 'current':
            return 'current'
    # One named prior start can own an explicit present continuation in the same sentence.
    continued = re.search(direct + r'(?:開始|再開)(?:しました|した)が[、,]?'
                          + r'(?:' + CURRENT_MARK.pattern + r')(?:も|は)?'
                          r'(?P<use>服用|内服|使用|投与|継続)(?:しています|している|中(?:です)?)(?=$|[。．])',
                          assertion, re.I)
    if (continued is not None and fact.get('polarity') == 'affirmed'
            and not re.search(r'訂正|誤り|誤記|撤回|取消|取り消', assertion)):
        owner, period = source_axes(quote, left + continued.start('use'), left + continued.end(), default='unknown')
        if owner == subject and period == 'current':
            return 'current'
    if status in ('past', 'planned'):
        return status
    if status != 'current':
        return None
    if CURRENT_MARK.search(assertion) and re.search(direct + r'(?:開始|再開)(?:しました|した|済み)', assertion, re.I):
        return 'current'
    return None


_CONTEXT_CATEGORY = {
    "medication_event": "medication_management", "medication_exposure": "medication_management",
    "adherence_administration": "medication_management", "allergy_intolerance": "allergies",
    "adverse_drug_event": "adverse_events", "vital_lab": "observations",
    "symptom_state": "course", "care_event": "course", "request_pending": "followup",
    "preference": "preferences", "other_observation": "observations",
}


def _project_patient_context(fact, quotes):
    """Keep verified raw reports, including legacy facts without optional attributes."""
    from patient_context import context_items, extract_context
    from semantic_facts import ContractError, context_subject, validate_patient_context

    if "patient_context" in fact:
        try:
            return [validate_patient_context(fact, quotes)]
        except ContractError:
            return []  # An invalid new attribute cannot revive as a legacy inferred category.
    result = []
    for quote in quotes:
        subject = context_subject(fact.get("subject"))
        items = extract_context(quote)
        if not items and fact.get("kind") in _CONTEXT_CATEGORY:
            items = [{"category": _CONTEXT_CATEGORY[fact["kind"]], "text": quote,
                      "evidence": quote, "subject": subject}]
        for item in items:
            item["subject"] = subject
        result.extend(context_items({"patient_context": items}, quote))
    return result


def project_v2_doc_legacy(doc: dict, *, request_details: bool = False) -> dict:
    """Project an audited semantic-facts/v2 document into the
    extract_llm content shape consumed by the read side.  Only
    ``verified`` facts project; quotes come from the document's own
    evidence records. ``request_details=True`` keeps candidate fields
    explicitly unverified; the released projection remains the default."""
    evidence_by_id = {e["evidence_id"]: e
                      for e in doc.get("evidence", [])
                      if isinstance(e, dict) and e.get("evidence_id")}
    # Endpoints of an open conflict are retained, never asserted: a
    # CONTRADICTION/UNRESOLVED pair has no settled current state.
    disputed = {rel.get(key) for rel in doc.get("relations", [])
                if isinstance(rel, dict)
                and rel.get("type") in ("CONTRADICTION", "UNRESOLVED")
                for key in ("left_fact_id", "right_fact_id")}

    def quote_of(fact):
        for ref in fact.get("evidence_ids", []):
            ev = evidence_by_id.get(ref)
            if ev is not None:
                return ev["quote"]
        return None

    out: dict = {}
    for fact in doc.get("facts", []):
        if not isinstance(fact, dict) \
                or fact.get("validation_status") != "verified":
            continue
        kind = fact.get("kind")
        quote = quote_of(fact)
        for context in _project_patient_context(fact, [
                evidence_by_id[ref]["quote"] for ref in fact.get("evidence_ids", [])
                if ref in evidence_by_id]):
            if context not in out.setdefault("patient_context", []):
                out["patient_context"].append(context)
        negated = fact.get("polarity") == "negated"
        uncertain = (fact.get("polarity") not in ("affirmed", "negated")
                     or fact.get("epistemic") not in ("asserted", "reported")
                     or fact.get("workflow_status") in (None, "unknown")
                     or fact.get("fact_id") in disputed
                     or not quote)
        if kind in ("medication_event", "medication_exposure"):
            if kind == "medication_event" and fact.get("action") in (
                    None, "unknown", "hold", "consider"):
                # no stated (or only a held/considered) action is not a
                # confirmed current medication
                uncertain = True
            name = _v2_drug_ref(fact.get("statement") or "")
            if not name:
                name = "処方薬"
            quantity = fact.get("quantity")
            item = {"name": name,
                    "dose": quantity
                    if isinstance(quantity, str)
                    and quantity != "unknown" else None,
                    "action": _V2_TO_LLM_ACTION.get(fact.get("action"),
                                                   "none"),
                    "status": _v2_med_status(fact, quote),
                    "subject": _v2_llm_subject(fact.get("subject")),
                    "negated": negated}
            valid_time = fact.get('valid_time')
            if valid_time in ('current', 'past', 'planned', 'conditional') and valid_time != item['status']:
                item['status'] = None
                uncertain = True
            if uncertain or item['status'] is None:
                item["unverified"] = True
            if quote:
                item["evidence"] = quote
            out.setdefault("meds", []).append(item)
        elif kind == "symptom_state":
            workflow = fact.get("workflow_status")
            status = "resolved" if workflow in ("done", "cancelled") \
                else "new" if workflow == "reported" else "ongoing"
            item = {"text": fact.get("statement") or "",
                    "negated": negated, "status": status,
                    "subject": _v2_llm_subject(fact.get("subject"))}
            if uncertain:
                item["unverified"] = True
            if quote:
                item["evidence"] = quote
            out.setdefault("symptoms", []).append(item)
        elif kind == "care_event":
            from clinical_events import canonical_record
            references = [evidence_by_id[ref] for ref in fact.get('evidence_ids', []) if ref in evidence_by_id]
            for evidence in references or [None]:
                record = canonical_record(fact, evidence, disputed=fact.get('fact_id') in disputed)
                if record not in out.setdefault('event_records', []):
                    out['event_records'].append(record)
                if (record['subject'] == 'patient' and record['status'] == 'current'
                        and record['negated'] is False and not record.get('unverified')
                        and fact.get('workflow_status') in ('performed', 'done')):
                    if record['kind'] not in out.setdefault('events', []):
                        out['events'].append(record['kind'])
        elif kind == "request_pending":
            from clinical_dates import absolute_date
            event_time = fact.get("event_time")
            due = absolute_date(event_time)
            item = {"to": "不明", "from": None,
                    "action": fact.get("statement") or "",
                    "due": due, "unverified": uncertain or negated}
            if due is None and isinstance(event_time, str) and event_time not in ("", "unknown"):
                item["due_text"] = event_time
            if request_details:
                from semantic_facts import request_details as bound_details
                details = bound_details(fact, [
                    evidence_by_id[ref]["quote"] for ref in fact.get("evidence_ids", [])
                    if ref in evidence_by_id])
                if details:
                    item["unverified"] = True  # existing fact audit does not audit new fields
                    for source, target in (("request_to", "to"), ("request_from", "from"),
                                           ("due_text", "due_text"), ("condition", "condition"),
                                           ("request_kind", "kind")):
                        if source not in details:
                            continue
                        value = details[source]
                        if value != "unknown":
                            item[target] = value
                        elif target == "to":
                            item[target] = "不明"
                        elif target != "kind":
                            item[target] = None
            out.setdefault("requests", []).append(item)
    _carry_canonical(doc, out, evidence_by_id)
    return out


# Canonical carriers — the legacy slots above cannot represent every
# verified fact (allergy, adverse events, vitals, preferences,
# observations have no slot).  ``canonical_facts`` carries every
# verified fact verbatim with its ids/evidence so no reader ever loses
# a canonical fact to a missing slot; ``canonical_relations`` keeps the
# doc's fact graph restricted to carried endpoints; ``canonical_quality``
# keeps the coverage state visible next to the facts.


def _carry_canonical(doc: dict, out: dict, evidence_by_id: dict) -> None:
    carried: list = []
    seen: set = set()
    for fact in doc.get("facts", []):
        if not isinstance(fact, dict) \
                or fact.get("validation_status") != "verified" \
                or not fact.get("fact_id"):
            continue
        quote = None
        bound = []
        for ref in fact.get("evidence_ids", []):
            ev = evidence_by_id.get(ref)
            if ev is not None:
                bound.append(ref)
                if quote is None:
                    quote = ev.get("quote")
        carried.append({
            "fact_id": fact["fact_id"],
            "validation_status": fact["validation_status"],
            "kind": fact.get("kind"),
            "statement": fact.get("statement") or "",
            "subject": fact.get("subject"),
            "polarity": fact.get("polarity"),
            "epistemic": fact.get("epistemic"),
            "workflow_status": fact.get("workflow_status"),
            "event_time": fact.get("event_time"),
            "valid_time": fact.get("valid_time"),
            "importance": fact.get("importance"),
            "evidence_ids": bound,
            "evidence_quote": quote})
        seen.add(fact["fact_id"])
    out["canonical_facts"] = carried
    out["canonical_relations"] = [
        rel for rel in doc.get("relations", [])
        if isinstance(rel, dict)
        and rel.get("left_fact_id") in seen
        and rel.get("right_fact_id") in seen]
    coverage = doc.get("coverage", {})
    coverage = coverage if isinstance(coverage, dict) else {}
    out["canonical_quality"] = {
        "coverage_status": coverage.get("status"),
        "open_obligation_ids": coverage.get("open_obligation_ids") or [],
        "limitations": coverage.get("limitations") or [],
        "source_fingerprint":
            (doc.get("source") or {}).get("source_fingerprint")}


def projection_transition(meta, *, off: bool, enabled: bool, policy: str,
                          source_fingerprint: str | None, revivable: bool,
                          input_matches: bool = False) -> tuple[str, str | None]:
    """Plan expiry/revival after source and audited-document observations, without I/O."""
    from inference_version import is_current
    if meta is None or not is_current(meta):
        return "expire", "off" if off else "metadata"
    # OFF is permanent revocation; only fact_source-marked rows enter a
    # prospective revival scan, and the I/O owner proves current PASS lineage.
    reason = "off" if off else "fact_source" if not enabled else "policy"
    if enabled and meta.get("policy_fingerprint") == policy:
        reason = "source"
        if source_fingerprint is not None and (meta.get("fingerprint") == source_fingerprint or input_matches):
            if not meta.get("invalidated"):
                return "keep", None
            if revivable:
                return "revive", None
    return "expire", reason

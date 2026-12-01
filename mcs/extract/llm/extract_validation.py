"""Validate source-grounded extraction fields and merge document chunks without I/O."""
import clinical_events
import clinical_allergies
import json
import math

import clinical_values
from extract_field_validator import Validator

# Deterministic vital-sign thresholds, active only when the config
# policy enables them (vital_threshold_policy). Vitals carry no
# subject or tense context, so a crossing is gated by a context scan
# of the body window around the reading — family readings, past
# reports, conditional instructions ("90を切ったら連絡") and
# unmeasurable markers must not fire.
_VITAL_THRESHOLDS_DEFAULT = {"spo2_lte": 90.0, "sbp_lte": 90.0,
                             "sbp_gte": 180.0, "bs_lte": 70.0}

def vital_threshold_policy(cfg) -> dict | None:
    """cfg['vital_urgency'] -> {"mode", "thresholds"} or None.

    Default off. mode "flag" records vital_flags on the artifact for
    review; mode "high" additionally raises urgency to "high" with the
    flagged spans as urgency_evidence — a clinical-policy decision that
    must be enabled explicitly, never by accident."""
    raw = (cfg or {}).get("vital_urgency") if isinstance(cfg, dict) \
        else None
    if not isinstance(raw, dict) or raw.get("mode") not in ("flag", "high"):
        return None
    merged = dict(_VITAL_THRESHOLDS_DEFAULT)
    th = raw.get("thresholds")
    if isinstance(th, dict):
        for k in _VITAL_THRESHOLDS_DEFAULT:
            v = th.get(k)
            if type(v) in (int, float) and math.isfinite(v):
                merged[k] = float(v)
    return {"mode": raw["mode"], "thresholds": merged}


def apply_vital_policy(out: dict, body: str | None,
                        vital_policy: dict) -> None:
    """Deterministic vital thresholds on a finished extraction —
    applied post-merge/post-validate so single, chunked and batch
    paths agree. "flag" annotates only; "high" (explicit clinical
    policy) raises urgency with the flagged spans as its evidence."""
    flags = clinical_values.vital_threshold_flags(out.get("vitals") or {}, body,
                                   vital_policy["thresholds"])
    if not flags:
        return
    out["vital_flags"] = flags
    if vital_policy["mode"] == "high" and out.get("urgency") != "high":
        out["urgency"] = "high"
        out["urgency_evidence"] = [f["evidence"] for f in flags][:2]


def validate(d: dict, body: str | None = None,
              drops: dict | None = None, ctx: bool = False, *, references=None) -> dict | None:
    """Schema check — malformed LLM output must not become a success
    artifact (it poisons downstream rollups, Oracle B20). Returns the
    cleaned dict or None when nothing salvageable remains.

    Per-item strictness, per-key tolerance: a bad item inside a list is
    dropped without losing its valid siblings (a deterministic model
    emitting the same malformed item would otherwise burn all retries
    into a permanent error and lose the whole extraction). A present-
    but-invalid enum value drops the ITEM — silently normalizing
    "廃止" to "current" would mislabel a past med as active.

    `body` (the target message's full body_text) enables evidence
    verification: a quote is stored only when it locates to a UNIQUE
    verbatim span of the target body — never a context-only or ambiguous
    match — and the stored value is the body's own span, not the
    model's rendering of it. Dropped evidence/items are counted under
    "_evidence_dropped"/"_items_dropped" so the loss stays observable.

    A confirmed medication quote must contain its name and agree with
    its explicit person. Unresolved drug references and missing/unlocated
    evidence remain unverified candidates under the compatibility contract.

    `drops`, when given, collects bounded failure detail for the repair
    pass: {"ev": [rejected quotes], "items": [fields with dropped
    items]} — capped so a pathological output can't blow memory.

    `ctx` (the prompt carried thread/summary context) enables the lift
    guard: a med dose/freq or symptom onset/duration absent from the
    body is dropped at the key — it was lifted from the context."""
    out: dict = {}
    v = Validator(body, drops, ctx, references)
    try:
        v.meds(d, out)
        v.symptoms(d, out)
        v.labs(d, out)
        v.allergies(d, out)
        v.events(d, out)
        v.requests(d, out)
        v.patient_context(d, out)
        v.reply(d, out)
        v.vital_readings(d, out)
        v.vitals(d, out)
        v.scalars(d, out)
        if v.ev_dropped:
            out["_evidence_dropped"] = v.ev_dropped
        if v.items_dropped:
            out["_items_dropped"] = v.items_dropped
        # when every recognized key was corrupt (or emptied by drops)
        # the output is a failure, not an empty extraction
        if v.items_dropped and not any(
                (isinstance(x, list) and x)
                or (isinstance(x, dict) and x)
                or (isinstance(x, str) and x.strip())
                for k, x in out.items() if not k.startswith("_")):
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    return out


def _add_urgency_evidence(out: dict, d: dict) -> None:
    """Add up to two distinct quotes; no key is created when d has none."""
    for q in d.get("urgency_evidence") or []:
        if len(out.setdefault("urgency_evidence", [])) < 2 and q not in out["urgency_evidence"]:
            out["urgency_evidence"].append(q)


def merge(outs: list[dict]) -> dict:
    """Deterministic merge of per-chunk validated outputs, in document
    order.

    Exact duplicate medication/symptom records coalesce; distinct evidence,
    attributes and times survive in source order. Current-state reducers
    decide their relationship without erasing the reported history.
    Vitals keep the latest reading per key,
    with blood-pressure sides kept together from one chunk;
    labs retain distinct explicit sampling dates and confirmation groups;
    requests dedupe on (to, from, action, due, condition, due_text).
    urgency is high if any chunk said high (grounded by then — _validate
    already degraded an unquoted high to unclear); else unclear beats
    routine, since residual uncertainty must not masquerade as a
    confident routine. `summary` is dropped — a first-chunk summary is a
    PARTIAL viewpoint and must not be displayed as the whole message's
    gist (points survive: they are additive facts, each still true).
    Drop counters are summed."""
    out: dict = {}
    seen_requests: set = set()
    seen_context: dict = {}
    seen_meds: set = set()
    seen_symptoms: set = set()
    seen_labs: set = set()
    seen_events: set = set()
    for d in outs:
        if isinstance(d.get('symptoms'), list):
            out.setdefault('symptoms', [])
        for m in d.get("meds") or []:
            key = json.dumps(m, sort_keys=True, ensure_ascii=False)
            if key not in seen_meds:
                seen_meds.add(key)
                out.setdefault("meds", []).append(m)
        for s in d.get("symptoms") or []:
            key = json.dumps(s, sort_keys=True, ensure_ascii=False)
            if key not in seen_symptoms:
                seen_symptoms.add(key)
                out.setdefault("symptoms", []).append(s)
        for lab in d.get("labs") or []:
            # Different readings or quotations are not a last-wins update.
            key = json.dumps(lab, sort_keys=True, ensure_ascii=False)
            if key not in seen_labs:
                seen_labs.add(key)
                out.setdefault("labs", []).append(lab)
        if isinstance(d.get("allergies"), list):
            allergies = out.setdefault("allergies", [])
            for item in d["allergies"]:
                for index, prior in enumerate(allergies):
                    if clinical_allergies.same_assertion(prior, item):
                        if not prior.get("reaction") and item.get("reaction"):
                            allergies[index] = item
                        break
                else:
                    allergies.append(item)
        for rq in d.get("requests") or []:
            # condition/due_text change what is asked: two chunks'
            # requests differing only there are distinct, never merged
            # (kind stays out — an overlap sentence may be labelled
            # request in one chunk and question in the next)
            k = (rq.get("to"), rq.get("from"), rq.get("action"),
                 rq.get("due"), rq.get("condition"), rq.get("due_text"))
            if k not in seen_requests:
                seen_requests.add(k)
                out.setdefault("requests", []).append(rq)
        for item in d.get("patient_context") or []:
            key = tuple(item[key] for key in ("category", "text", "evidence", "subject"))
            if key not in seen_context:
                clean = dict(item)
                if "details" in item:
                    clean["details"] = list(item["details"])
                seen_context[key] = clean
                out.setdefault("patient_context", []).append(clean)
            elif item.get("details"):
                prior = seen_context[key]
                for detail in item["details"]:
                    if detail not in prior.setdefault("details", []):
                        prior["details"].append(detail)
        for e in d.get("events") or []:
            if e not in out.setdefault("events", []):
                out["events"].append(e)
        for record in d.get('event_records') or []:
            key = json.dumps(record, sort_keys=True, ensure_ascii=False)
            if key not in seen_events:
                seen_events.add(key)
                out.setdefault('event_records', []).append(record)
        for p in d.get("points") or []:
            if p not in out.setdefault("points", []):
                out["points"].append(p)
        vitals = d.get("vitals") or {}
        if "sbp" in vitals or "dbp" in vitals:
            # A later single-side reading never borrows the earlier side.
            prior = out.setdefault("vitals", {})
            prior.pop("sbp", None)
            prior.pop("dbp", None)
        for k, v in vitals.items():
            out.setdefault("vitals", {})[k] = v   # latest reading wins
        if d.get("urgency") == "high":
            out["urgency"] = "high"
            _add_urgency_evidence(out, d)
        if "reply" not in out and d.get("reply"):
            out["reply"] = d["reply"]
        for k in ("_items_dropped", "_evidence_dropped"):
            if d.get(k):
                out[k] = out.get(k, 0) + d[k]
    # Unclear beats routine in the merge: a chunk that could not ground
    # an urgency call leaves residual uncertainty — folding it to
    # routine would silence the v1 lexical net downstream for no gain.
    if "urgency" not in out:
        if any(d.get("urgency") == "unclear" for d in outs):
            out["urgency"] = "unclear"
            for d in outs:
                _add_urgency_evidence(out, d)
        elif outs and all(d.get("urgency") == "routine" for d in outs):
            out["urgency"] = "routine"
    return out

def validate_piece(document, piece, body, drops=None, ctx=False, references=None, *, source_offset=None):
    """Evidence must first belong to the core, and remain unique in the whole source."""
    scoped = validate(document, piece, drops, ctx, references=references)
    if scoped is None or piece == body:
        return scoped
    if scoped.get('event_records'):
        scoped['event_records'] = clinical_events.project_piece_records(
            document, scoped['event_records'], piece, body, source_offset)
    repeated = drops is not None and bool(piece) and body.count(piece) > 1
    global_drops = {} if repeated else drops
    validated = validate(scoped, body, global_drops, ctx, references=references)
    if repeated:
        for reason, values in global_drops.items():
            # No substring of an exactly repeated core can become globally unique.
            # Keep the rejection/counters, but do not ask for an impossible quote.
            if reason == "ev":
                continue
            if reason == "items":
                values = [field for field in values if field not in ("patient_context", "reply")]
            if values:
                target = drops.setdefault(reason, [])
                if reason == "items":
                    values = [field for field in values if field not in target]
                limit = 6 if reason == "vitals" else 5
                target.extend(values[:max(0, limit - len(target))])
    if validated is not None:
        for counter in ("_items_dropped", "_evidence_dropped"):
            validated[counter] = validated.get(counter, 0) + scoped.get(counter, 0)
    return validated

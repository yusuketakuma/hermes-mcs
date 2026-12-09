"""Source-bound completeness, repair acceptance and protected-assertion decisions."""
import clinical_scope
import clinical_events
import json
import re

import clinical_values
import rules_message
import extract_schema
import extract_validation
import extract_med_grounding
import extract_validation_vocab
import inference_version as inference
from extract_request_cues import _REQUEST_STEMS, _request_covers, _request_cues
from extract_rx_actions import (
    _RX_CONFLICT,
    _rx_action_gaps,
    _rx_action_names,
    _rx_bindings,
    _rx_bounded,
    _rx_covering,
    _rx_grounded,
    _rx_grounds,
    _rx_names,
    _rx_right,
)
from mcs_queries import med_is_patient_current
from mcs_util import locate_quote_span

# a clause containing any of these is not a current, still-open statement
_NEGATED_CLAUSE = r"ない|なし|なく|ません|不要|未使用|未測定|中止|済み|ありがとう"


def drop_total(v: dict | None) -> float:
    """Validation-loss score for comparing an output with its repair —
    None (total failure) outranks any drop count so a salvageable
    repair always wins."""
    if v is None:
        return float("inf")
    return (v.get("_evidence_dropped", 0) + v.get("_items_dropped", 0)
            + sum(bool(lab.get("unverified")) for lab in v.get("labs") or []))


_FACT_LIST_FIELDS = ("meds", "symptoms", "labs", "allergies", "events", "event_records",
                     "requests", "patient_context")


def _fact_entries(v: dict | None, split_conditions: bool = False):
    """Yield the same normalized fact tuples ``facts`` collects, one at a time."""
    for key in _FACT_LIST_FIELDS:
        if key == "events" and (v or {}).get("event_records"):
            continue  # The enum is the compatibility projection of these records.
        for item in (v or {}).get(key) or []:
            if isinstance(item, dict):
                item = {k: x for k, x in item.items()
                        if not k.startswith("_")
                        and k not in ("unverified", "evidence", "normalized")}
                if key == "patient_context":
                    details = item.pop("details", [])
                    for detail in details:
                        yield ("patient_context_detail", json.dumps(
                            {"parent": item, "key": detail["key"], "value": detail["value"]},
                            sort_keys=True, ensure_ascii=False))
                if key == "labs":
                    details = {k: item.pop(k) for k in ("subject", "status", "measured_on", "condition")
                               if k in item}
                    for field, value in details.items():
                        yield ("lab_detail", json.dumps(
                            {"parent": item, "key": field, "value": value},
                            sort_keys=True, ensure_ascii=False))
                if split_conditions and key == "requests" \
                        and "condition" in item:
                    yield ("request_condition", json.dumps(
                        item, sort_keys=True, ensure_ascii=False))
                    item.pop("condition")
            yield (key, json.dumps(item, sort_keys=True,
                                   ensure_ascii=False))
    for key, value in ((v or {}).get("vitals") or {}).items():
        yield ("vitals", key, value)
    reply = (v or {}).get("reply")
    if isinstance(reply, dict) and reply.get("kind"):
        yield ("reply", reply["kind"])


def facts(v: dict | None, split_conditions: bool = False) -> set:
    """Clinical assertions retained independently of prose fields.

    With split_conditions a request's located condition is its own
    fact, so a repair that grounds an unverified request's condition
    still covers the prior request, and losing a located one regresses.
    """
    return set(_fact_entries(v, split_conditions=split_conditions))


def _retains_clinical_items(prior, candidate):
    """Retain distinct clinical items with iterative matching."""
    if not isinstance(prior, list):
        return False
    if not prior:
        return True
    if not isinstance(candidate, list):
        return False
    def distinct(items):
        unique = {}
        for item in items:
            identity = {key: value for key, value in item.items()
                        if key not in ('unverified', 'normalized') and not key.startswith('_')} if isinstance(item, dict) else item
            unique.setdefault(json.dumps(identity, sort_keys=True, ensure_ascii=False), item)
        return list(unique.values())
    prior, candidate = distinct(prior), distinct(candidate)
    if len(prior) > len(candidate):
        return False
    assigned, owners = {}, {}
    for start in range(len(prior)):
        queue, seen, via = [start], {start}, {}
        found = False
        for old_index in queue:
            for new_index, item in enumerate(candidate):
                if new_index in via or not retains_assertion(prior[old_index], item):
                    continue
                via[new_index] = old_index
                owner = owners.get(new_index)
                if owner is None:
                    # Move the previous assignments along the augmenting path.
                    while new_index is not None:
                        old_index = via[new_index]
                        previous = assigned.get(old_index)
                        assigned[old_index] = new_index
                        owners[new_index] = old_index
                        new_index = previous
                    found = True
                    break
                if owner not in seen:
                    seen.add(owner)
                    queue.append(owner)
            if found:
                break
        if not found:
            return False
    return True


def improves(candidate: dict | None, prior: dict | None) -> bool:
    """Accept repairs only when retained assertions do not regress."""
    if candidate is None:
        return False
    if prior is None:
        return True
    prior_facts = facts(prior, split_conditions=True)
    candidate_facts = facts(candidate, split_conditions=True)
    # A repair may fill an unknown attribute without changing any known assertion.
    if not retains_assertion({key: value for key, value in prior.items()
                              if key in ("vitals", "reply")}, candidate):
        return False
    for key in _FACT_LIST_FIELDS:
        if prior.get(key) is not None and not _retains_clinical_items(prior[key], candidate.get(key)):
            return False
    if prior.get("urgency") == "high" and candidate.get("urgency") != "high":
        return False
    return (drop_total(candidate), -len(candidate_facts)) < (
        drop_total(prior), -len(prior_facts)) or (
            drop_total(candidate) == drop_total(prior) and candidate_facts != prior_facts)


# One bounded completeness pass for sparse clinical assertions. Prose
# fields never count as recovered facts; multiple items in one field do.
_THIN_BODY_MIN = 300

_THIN_FACTS_MIN = 2


def _thin_fact_view(v):
    # Repeated spans of the same event do not make a sparse result richer.
    if isinstance(v, dict) and v.get("event_records"):
        v = {**v, "event_records": [{k: value for k, value in item.items() if k != "span"}
                                   if isinstance(item, dict) else item for item in v["event_records"]]}
    return v


def thin_fact_count(v: dict) -> int:
    """Count the same clinical facts used by the thinness decision."""
    for field in _FACT_LIST_FIELDS:
        items = v.get(field)
        if items is not None and (not isinstance(items, list) or any(
                not isinstance(item, str if field == "events" else dict) for item in items)):
            return 0
    return len(facts(_thin_fact_view(v)))


def thin_fact_count_capped(v: dict, limit: int) -> int:
    """``min(thin_fact_count(v), limit)`` — stops normalizing once the cap is reached.

    The exact count only matters below the thinness threshold; a row that
    already holds ``limit`` distinct facts can never be thin, so the rest of
    the document is not canonicalized. The result is exact for counts below
    ``limit``."""
    for field in _FACT_LIST_FIELDS:
        items = v.get(field)
        if items is not None and (not isinstance(items, list) or any(
                not isinstance(item, str if field == "events" else dict) for item in items)):
            return 0
    seen = set()
    for entry in _fact_entries(_thin_fact_view(v)):
        seen.add(entry)
        if len(seen) >= limit:
            return limit
    return len(seen)


def is_thin(v: dict | None, body: str | None) -> bool:
    return (v is not None and body is not None
            and len(body) >= _THIN_BODY_MIN
            and thin_fact_count(v) < _THIN_FACTS_MIN)


# closed set of repair-trigger codes for the meta histogram: the drops
# buckets (incl. the legacy vitals key) plus the three non-drop triggers
_ISSUE_KEYS = ("ev", "items", "reasons", "labs", "events", "vitals",
               "structure", "completeness", "thin")


def repair_issues(drops: dict, v: dict | None) -> list[str]:
    """Concrete failure list for the repair prompt — evidence quotes
    that failed to locate plus fields whose items violated the schema.
    Empty means nothing actionable to fix (e.g. transport failure)."""
    issues = [f"evidence「{q}」は対象本文に一致しません(完全一致引用に修正)"
              for q in drops.get("ev") or []]
    issues += [f"{s} (vitalsのキーは本文の測定名に合わせてください)"
               for s in drops.get("vitals") or []]
    issues += list(drops.get("labs") or [])
    issues += list(drops.get("reasons") or [])
    issues += [f"event「{e}」の根拠表現を確認できませんでした"
               "（対象本文の言い換え・活用も再確認し、根拠がなければ省いてください）"
               for e in drops.get("events") or []]
    issues += [f"「{f}」の項目がスキーマ違反でした"
               for f in drops.get("items") or []]
    if v is None and not issues:
        issues.append("出力が構造を満たしませんでした")
    return issues


_QUALITY_CHECKPOINT = "completeness-v1"


def _completeness_entries(meta: dict):
    """The per-leaf completeness entries in their required shape, or None (current inference
    needs one entry per chunk; only legacy may omit them)."""
    version = inference.read_version(meta)
    if version not in (inference.LEGACY_VERSION, inference.CURRENT_VERSION):
        return None
    integrity = meta.get("integrity", {})
    quality = integrity.get("completeness", {}) if isinstance(integrity, dict) else None
    if version == inference.CURRENT_VERSION:
        chunks = integrity.get("completeness_chunks") if isinstance(integrity, dict) else None
        if (type(chunks) is not int or chunks < 1 or not isinstance(quality, dict)
                or len(quality) != chunks):
            return None
    if not isinstance(quality, dict) or not all(
            # bool/float counts cannot establish a count.
            isinstance(entry, dict) and isinstance(entry.get("state"), str)
            and type(entry.get("remaining_hint_candidates")) is int
            and entry["remaining_hint_candidates"] >= 0 for entry in quality.values()):
        return None
    return list(quality.values())


def completeness_shaped(meta: dict) -> bool:
    """The per-leaf completeness evidence is present and well-formed, resolved or not."""
    return _completeness_entries(meta) is not None


def completeness_resolved(meta: dict) -> bool:
    """Require explicit per-leaf checks for current inference; only legacy may omit them."""
    entries = _completeness_entries(meta)
    return entries is not None and all(
        entry["state"] == "hint_gaps_resolved" and entry["remaining_hint_candidates"] == 0
        for entry in entries)


def completeness_repair_exhausted(meta: dict):
    """Counts for an unresolved completeness proof whose one repair pass already finished.

    ``pending``, ``started``/budget-skip and unknown repair dispatch states are not proof
    that the retry was used.  Only leaf entries left in ``unresolved`` after the repair
    decision qualify; a fully resolved proof has no partial row to report.  Returns None
    when the evidence is malformed, resolved, or not retry-exhausted.
    """
    entries = _completeness_entries(meta)
    if entries is None:
        return None
    unresolved = [entry for entry in entries
                  if entry["state"] != "hint_gaps_resolved" or entry["remaining_hint_candidates"] != 0]
    if not unresolved or any(entry["state"] != "unresolved" for entry in unresolved):
        return None
    return {"chunks": len(unresolved),
            "remaining_hint_candidates": sum(entry["remaining_hint_candidates"] for entry in unresolved)}


def _current_cue(body, surface):
    """A literal patient-current occurrence can invite review without confirming a fact."""
    if not isinstance(surface, str) or not surface:
        return False
    for match in re.finditer(re.escape(surface), body):
        if clinical_scope.patient_source_scope(body, *match.span()) != "patient":
            continue
        left = re.split(r"[。！？!?;；\r\n]", body[:match.start()])[-1]
        right = re.split(r"[。！？!?;；\r\n]", body[match.end():])[0]
        if not re.search(_NEGATED_CLAUSE, left + surface + right):
            return True
    return False


def completeness_issues(v, hints, body):
    """Source-bound missing hints request a reread, never establish clinical facts."""
    if not isinstance(v, dict):
        return []
    issues = _pharmacy_gaps(v, body)
    if not isinstance(hints, dict):
        return issues

    for key, value in clinical_values.patient_current_vitals(hints.get("vitals") or {}, body).items():
        if key not in (v.get("vitals") or {}) and any(
                float(match[0].replace("．", ".")) == value and _current_cue(body, match[0])
                for match in re.finditer(clinical_values.VITAL_NUMBER_TOKEN, body)):
            issues.append(f"本文の測定候補 {key}={value} が未収載です。原文で再確認してください")
    names = {med.get("name") for med in v.get("meds") or []
             if med_is_patient_current(med) and clinical_values.patient_item_scope(
                 med, body, surface=med.get("name")) == "patient"
             and _current_cue(body, med.get("evidence"))}
    for med in hints.get("medications") or []:
        name = med.get("name") if isinstance(med, dict) else None
        if (isinstance(name, str) and not extract_med_grounding.nonspecific_med_name(name)
                and name not in names and _current_cue(body, name)):
            issues.append(f"本文の薬剤候補「{name}」が未収載です。原文で再確認してください")
    issues += _rx_action_gaps(v, hints, body)
    # The rule hints' confirm/contact patterns also fire on reports (確認を終えた);
    # the per-sentence cues apply the same request-ending test to every kind.
    for request in _request_cues(body):
        if (isinstance(request, dict) and request.get("kind") in _REQUEST_STEMS
                and isinstance(request.get("ctx"), str)
                and _request_current(body, request["ctx"], request["clause"])
                and not any(_request_covers(item, request) for item in v.get("requests") or [])):
            issues.append("本文の確認・連絡・質問候補が未収載です。原文で再確認してください")
            break
    return issues


_PHARMACY_DETAIL_CUES = {
    "support_method": re.compile(r"一包化|分包"),
    "storage_status": re.compile(r"(?:冷蔵|室温|冷凍)(?:で)?保管|薬(?:剤)?の保管状況"),
    "storage_place": re.compile(r"冷蔵庫|(?:服薬|薬)カレンダー|配薬ボックス|お薬箱|薬(?:剤)?の(?:保管場所|置き場)"),
    "medication_manager": re.compile(r"(?:薬(?:剤)?の管理|服薬管理)[^。！？!?;；\n]{0,60}(?:が|担当|行)"),
    "inquiry_result": extract_validation_vocab.EVENT_CUES["prescription_inquiry"],
    "interaction_check": re.compile(r"相互作用|重複(?:投薬|処方)"),
}


def _pharmacy_gaps(v, body):
    """Ask once about missing source-local pharmacy details, without creating any facts."""
    issues = []
    for sentence in re.finditer(r"[^。！？!?;；\n]+", body):
        text = sentence[0]
        if not re.search(r"薬(?!剤師|局)|処方|内服|服薬|インスリン|一包化|分包", text):
            continue
        if (re.search(r"(?:薬局|病院|事業所)の(?:冷蔵庫|棚|保管庫)", text)
                and not re.search(r"本人|患者|利用者", text)):
            continue
        for key, pattern in _PHARMACY_DETAIL_CUES.items():
            for cue in pattern.finditer(text):
                if clinical_scope.patient_source_scope(body, sentence.start() + cue.start(),
                                                sentence.start() + cue.end()) in ("family", "other", "unknown"):
                    continue
                if key == "storage_place" and not re.search(r"保管|置き|置い", text):
                    continue
                if key == "support_method" and re.match(
                        r"(?:を|は|が|も)?\s*(?:検討|希望|予定|不要|なし|され?ていません|していません)",
                        text[cue.end():]):
                    continue
                if key == "interaction_check" and not re.search(r"確認|チェック|照合|点検|調べ", text):
                    continue
                if key == "inquiry_result":
                    if "prescription_inquiry" not in (v.get("events") or []) and not any(
                            (span := clinical_events.candidate_span(record, body)) is not None
                            and record.get('kind') == 'prescription_inquiry'
                            and span[0] <= sentence.start() + cue.start()
                            and sentence.start() + cue.end() <= span[1]
                            for record in v.get('event_records') or []):
                        issues.append("本文の薬剤の疑義照会・処方提案がeventsに未収載です。原文で再確認してください")
                    if not re.search(r"回答|返答|了承|了解|承認|見送|変更なし|結果|未確認", text):
                        continue
                covered = False
                for item in v.get("patient_context") or []:
                    if (not isinstance(item, dict) or item.get("category") != "medication_management"
                            or item.get("subject") != "patient"):
                        continue
                    for detail in item.get("details") or []:
                        if not isinstance(detail, dict) or detail.get("key") != key:
                            continue
                        span = locate_quote_span(body, detail.get("evidence"))
                        if span is None or not (span[0] < sentence.end() and sentence.start() < span[1]):
                            continue
                        # A calendar is another support method; it does not cover omitted packaging.
                        if key == "support_method" and cue[0] not in str(detail.get("value", "")):
                            continue
                        covered = True
                        break
                    if covered:
                        break
                if not covered:
                    issues.append(f"本文の服薬管理候補「{cue[0]}」の詳細 {key} が未収載です。原文で再確認してください")
                break
    return issues


def _rx_superseded(prior, candidate, hints, body):
    """Prior medication facts a repair may replace: the source states exactly one
    change for the drug (denied, past and other-person ones counted too), that change
    is patient-current, the prior item quotes its clause and states no action or one
    that change excludes, and the candidate carries the same item with an allowed
    action instead. Every other field (dose, freq, route, subject, negation) must stay equal."""
    if (not isinstance(hints, dict) or not isinstance(prior, dict) or not isinstance(candidate, dict)
            # v1 keeps 10 rx_actions: a full list cannot prove a drug has only one change
            or len(hints.get("rx_actions") or []) >= rules_message.RX_ACTIONS_CAP):
        return set()
    names = _rx_names(candidate, hints) | _rx_names(prior, hints)
    action_names = _rx_action_names(names, hints, body)
    stated = {}
    for target, _, _ in _rx_bindings(hints, names, body, every=True):
        stated[target] = stated.get(target, 0) + 1
    current = {}
    for target, allowed, (lead, close, planned, *_) in _rx_bindings(hints, names, body):
        current.setdefault(target, []).append((allowed, (lead, close), planned))

    def rest(med):
        return {k: x for k, x in med.items() if not k.startswith("_")
                and k not in ("action", "status", "evidence", "unverified", "normalized")}

    kept = facts({"meds": candidate.get("meds") or []}, split_conditions=True)
    gone = set()
    for med in prior.get("meds") or []:
        name = med.get("name") if isinstance(med, dict) else None
        if name not in action_names or stated.get(name) != 1 or len(current.get(name, [])) != 1:
            continue                    # several changes or none for this drug: no replacement
        (allowed, (lead, close), planned), = current[name]
        if planned == "consult":
            continue                    # a consultation instructs nothing to repair toward
        quote = med.get("evidence")
        fact = next(iter(facts({"meds": [med]}, split_conditions=True)))
        # a neutral mention (none) may gain the source's action the same way
        if (fact not in kept and (med.get("action") in (_RX_CONFLICT - allowed) | {None, "none"}
                                  or not _rx_right(med, allowed, planned))
                and isinstance(quote, str) and quote
                and any(m.start() < close and m.end() > lead for m in re.finditer(re.escape(quote), body))
                # a planned change stays planned: never turned into a done one
                and (med.get("status") == "planned") == bool(planned)
                and any(_rx_right(other, allowed, planned) and rest(other) == rest(med)
                        for other in _rx_covering(candidate, bool(planned)) if other.get("name") == name)):
            gone.add(fact)
    return gone


def _request_current(body, ctx, clause):
    """The request sentence is patient-scoped and its own clause is not negated."""
    for match in re.finditer(re.escape(ctx), body):
        if (clinical_scope.patient_source_scope(body, *match.span()) == "patient"
                and not re.search(_NEGATED_CLAUSE, clause)):
            return True
    return False


def _neutral_med_grounded(med, body):
    """A new current neutral medication needs its own name, dose and patient quote."""
    quote = med.get("evidence")
    if (not isinstance(quote, str) or locate_quote_span(body, quote) is None
            or clinical_values.patient_item_scope(med, body, surface=med.get("name")) != "patient"
            or not _current_cue(body, quote)
            or not _rx_bounded(extract_med_grounding.flat_text(med["name"]), extract_med_grounding.flat_text(quote))):
        return False
    if med.get("dose") is not None and (
            not isinstance(med["dose"], str) or not any(
                match[1] == med["name"] and match[2] + match[3] == med["dose"].replace(" ", "")
                and not re.match(r"[A-Za-z0-9Ａ-Ｚａ-ｚ０-９/／]", quote[match.end():])
                for match in extract_schema.MEDICATION_TOKEN.finditer(quote))):
        return False
    return not (isinstance(med.get("freq"), str) and med["freq"] and not re.search(
        r"(?<![0-9])" + re.escape(med["freq"]) + r"(?![0-9])", quote))


def quality_improves(candidate, prior, body, hints=None):
    """Optional gains must retain prior assertions and have their own source evidence.

    The one exception: a medication action the source contradicts (_rx_superseded)
    may be replaced by the same item with the source's action."""
    if (prior is not None and prior.get("allergies") is not None
            and (candidate is None or not _retains_clinical_items(
                prior["allergies"], candidate.get("allergies")))):
        return False
    # Allergy candidates must stay, but cannot prove or veto a gain in another field.
    candidate = {key: value for key, value in candidate.items() if key != "allergies"} if candidate is not None else None
    prior = {key: value for key, value in prior.items() if key != "allergies"} if prior is not None else None
    gone = _rx_superseded(prior, candidate, hints, body)
    if gone:
        prior = {**prior, "meds": [med for med in prior.get("meds") or [] if not (
            isinstance(med, dict) and next(iter(facts({"meds": [med]}, split_conditions=True))) in gone)]}
    # dropping a contradicted item (a neutral duplicate beside the stop) is itself the gain
    dropped = bool(gone) and candidate is not None and (
        facts(prior, split_conditions=True) <= facts(candidate, split_conditions=True)
        and drop_total(candidate) <= drop_total(prior)
        and (prior.get("urgency") != "high" or candidate.get("urgency") == "high"))
    if not dropped and not improves(candidate, prior):
        # Evidence is excluded from _facts. A neutral medication mention
        # may acquire its missing patient-owned quote without adding a
        # predicate, provided every assertion and existing owned quote stays.
        if (candidate is None or prior is None
                or facts(candidate, split_conditions=True) != facts(prior, split_conditions=True)
                or drop_total(candidate) > drop_total(prior)
                or candidate.get("urgency") != prior.get("urgency")):
            return False

        def owned_med_quotes(document):
            quotes = set()
            for med in document.get("meds") or []:
                if not med_is_patient_current(med) or med.get("action") not in (None, "none", "no_change"):
                    continue
                quote = med.get("evidence")
                if not _neutral_med_grounded(med, body):
                    continue
                quotes.add((next(iter(facts({"meds": [med]}, split_conditions=True))), quote))
            return quotes

        return owned_med_quotes(prior) < owned_med_quotes(candidate)
    protected = facts(prior, split_conditions=True)
    def verified(document):
        document = document or {}
        return {**document, **{field: [item for item in document.get(field) or []
                                      if not isinstance(item, dict) or not item.get('unverified')]
                               for field in _FACT_LIST_FIELDS}}
    verified_candidate, verified_prior = verified(candidate), verified(prior)
    verified_gain = (improves(verified_candidate, verified_prior)
                     and facts(verified_candidate, split_conditions=True) != facts(verified_prior, split_conditions=True))
    action_names = _rx_action_names(_rx_names(candidate, hints if isinstance(hints, dict) else {}), hints, body)
    # with the rule hints, an added action must rest on a change the source states,
    # as the completeness check requires (only where the source has change words)
    grounds = None
    if isinstance(hints, dict):
        names = _rx_names(candidate, hints)
        if list(_rx_bindings(hints, names, body, every=True)):
            grounds = _rx_grounds(hints, names, body)
    for key in _FACT_LIST_FIELDS:
        for item in candidate.get(key) or []:
            if isinstance(item, dict) and not facts({key: [item]}, split_conditions=True) <= protected:
                if item.get("unverified") and not (key == 'event_records' and verified_gain
                        and clinical_events.candidate_span(item, body) is not None):
                    return False
                if locate_quote_span(body, item.get("evidence")) is None:
                    return False
                if (key == "meds" and med_is_patient_current(item)
                        and item.get("action") in (None, "none", "no_change")
                        and not _neutral_med_grounded(item, body)):
                    return False
                if key == "meds" and item.get("action") in _RX_CONFLICT and (
                        item.get("name") not in action_names
                        # 中止を撤回しました: a withdrawn or denied change grounds no added action
                        or (grounds is not None and not _rx_grounded(item, grounds, body))):
                    return False
    return True

def retains_assertion(prior, candidate):
    if isinstance(prior, dict):
        return isinstance(candidate, dict) and all(
            key in ("evidence", "normalized", "unverified") or (isinstance(key, str) and key.startswith("_"))
            or value is None or retains_assertion(value, candidate.get(key))
            for key, value in prior.items())
    if isinstance(prior, list):
        return isinstance(candidate, list) and all(
            any(retains_assertion(item, other) for other in candidate) for item in prior)
    return type(prior) is type(candidate) and prior == candidate


def protected_assertions(prior, body):
    """List stored protected assertions whose original quotes uniquely belong to this source."""
    old = prior if isinstance(prior, dict) else {}
    if not isinstance(body, str):
        return {}
    protected = {}
    for field in _FACT_LIST_FIELDS:
        items = old.get(field)
        if not isinstance(items, list):
            continue
        for item in items:
            if (not isinstance(item, dict)
                    or not (item.get("negated") is True or item.get("subject") in ("family", "other"))
                    or not isinstance(item.get("evidence"), str)
                    or locate_quote_span(body, item.get("evidence")) is None):
                continue
            protected.setdefault(field, []).append(item)
    return protected


def protected_lost(prior, candidate, body):
    """Count grounded negation/nonpatient assertions lost by an automatic replacement."""
    # The stored assertion is the protection baseline, not a new candidate:
    # stricter validation must not erase an old protected assertion before
    # comparison. The caller binds that artifact to this exact source.
    lost = {}
    if not isinstance(body, str):
        return lost
    new = extract_validation.validate(candidate if isinstance(candidate, dict) else {}, body) or {}
    for field, items in protected_assertions(prior, body).items():
        for item in items:
            if not any(retains_assertion(item, other) for other in new.get(field) or []):
                lost[field] = lost.get(field, 0) + 1
    return lost


# The identifying label of one item per field; other attributes must agree.
_LOSS_LABEL = {"meds": "name", "symptoms": "text", "labs": "name", "event_records": "kind",
                "requests": "action", "patient_context": "text"}
_LOSS_IGNORED = ("evidence", "span", "normalized", "unverified")


def _agrees(item, other, label):
    """Every attribute both items state, besides the label, has the same value."""
    return all(other[key] == item[key] for key in other
               if key != label and key in item and key not in _LOSS_IGNORED
               and not key.startswith("_") and other[key] is not None and item[key] is not None)


def _lost_assertion_class(field, item, current, body):
    """Return one fixed diagnostic code for an assertion already held for review."""
    checked = extract_validation.validate({field: [item]}, body)
    checked = checked.get(field) if isinstance(checked, dict) else None
    if not isinstance(checked, list) or len(checked) != 1 or not retains_assertion(item, checked[0]):
        return "prior_unverifiable"
    kept_item, label = checked[0], _LOSS_LABEL.get(field)
    span = locate_quote_span(body, kept_item.get("evidence"))
    for other in current:
        if not isinstance(other, dict):
            continue
        quote = other.get("evidence")
        other_span = locate_quote_span(body, quote) if isinstance(quote, str) else None
        overlap = span is not None and other_span is not None and other_span[0] < span[1] and span[0] < other_span[1]
        if (retains_assertion({key: value for key, value in other.items() if key != "span"}, kept_item)
                and (overlap or other_span is None)):
            continue                    # the same assertion in a shorter form or narrower span
        same = label is not None and other.get(label) == kept_item.get(label)
        if not same and not overlap:
            continue
        if not same and _agrees(kept_item, other, label):
            continue
        return "conflict"
    return "absent"


def protected_loss_classes(prior, candidate, body, pieces=None):
    """Classify each protected assertion protected_lost counts with fixed codes only.

    "unlocated": the quote lies in no single piece; otherwise the
    classification for that assertion alone: "absent" (no candidate
    item disagrees), "conflict" or "prior_unverifiable"."""
    classes = {}
    if not isinstance(body, str):
        return classes
    new = extract_validation.validate(candidate if isinstance(candidate, dict) else {}, body) or {}
    for field, item in ((field, item) for field, items in protected_assertions(prior, body).items()
                        for item in items):
        current = new.get(field) if isinstance(new.get(field), list) else []
        if any(retains_assertion(item, other) for other in current):
            continue
        if pieces is not None and not any(locate_quote_span(piece, item["evidence"]) is not None
                                          for piece in pieces):
            code = "unlocated"
        else:
            code = _lost_assertion_class(field, item, current, body)
        target = classes.setdefault(field, {})
        target[code] = target.get(code, 0) + 1
    return classes

"""Project source-bound measurements without treating posting order as measurement time."""
from datetime import date, datetime, timedelta, timezone
import math
import re
import unicodedata

from clinical_scope import FAMILY_PERSON, OTHER_PERSON, source_assertion_span, source_axes
from clinical_values import _VITAL_CLASS, _nearest_vital_label, _vital_numbers, _bp_number, fold_width, grounded_vitals, patient_item_scope
from clinical_medication_text import fold_surface
from clinical_labs import lab_analyte, lab_candidate
from clinical_dates import written_day
from patient_context_projection import paired_date_conflict


_OTHER_PERSON_CUE = re.compile(rf"(?:{FAMILY_PERSON}|{OTHER_PERSON})(?:さん|様)?(?:の|に|は|が|も|を)")
_OTHER_TOPIC = re.compile(rf"(?:{FAMILY_PERSON}|{OTHER_PERSON})(?:本人|自身)?"
                          r"(?:の(?:話|件|こと|記録|情報|状態)|について)")

_PLAN_PREDICATE_LEAD = re.compile(
    r"^\s*(?:(?:だった|でした|であった)\s*(?:が|けれど(?:も)?)\s*)?[、,]?\s*"
    r"(?:では|じゃ|は|が|を|も)?\s*(?:(?:すでに|既に|本日|今日|今回)\s*)?")
_PLAN_ABSENCE = re.compile(r"ない|なし|無い|なくな|なかった|ありません|ございません")
_PLAN_CANCEL_ACTION = re.compile(r"中止|キャンセル|取消|撤回|取り消|見送|取りやめ")
_PLAN_CANCEL_NEGATION = re.compile(
    r"(?:し(?:ない|なかった|ません(?:でした)?)|せず|され(?:ない|なかった|ません(?:でした)?)|"
    r"[さら](?:ない|なかった|ず)|ない|なかった|ず|では(?:ない|ありません(?:でした)?))"
    r"(?:\s*(?:方針(?:です|だ|とした|としました)?|"
    r"ことに(?:した|しました|なった|なりました|決まった|決まりました)))?"
    r"\s*(?:$|(?:[、,]\s*|に)(?:(?:実施|続行|継続)(?:する|します|した|しました)?|行う)\s*$)")
_PLAN_CANCEL_NAMED_TARGET = re.compile(
    r"(?:する|した|している|された)の(?:は|が)\s*(?P<label>[^、,]+?)\s*"
    r"(?:(?:のみ|だけ)?(?:です|でした|だ)?\s*$|(?:のみ|だけ)で\s*[、,]\s*(?P<followup>.*))")
_PLAN_EXECUTION_CLAUSE = re.compile(
    r"(?P<label>.+?)\s*(?:は|が|を)\s*(?:予定(?:どおり|通り)\s*)?"
    r"(?:(?:実施|続行|継続)(?:する|します)|行う|行います)\s*")
_PLAN_MEASUREMENT_SUFFIX = re.compile(r"(?:の)?(?:検査|採血|測定)$")
_SEPARATE_PROCEDURES = frozenset(("点滴", "輸液"))


def _plan_is_withdrawn_or_uncertain(tail, name, *, separate_target_required=False):
    predicate = tail[_PLAN_PREDICATE_LEAD.match(tail).end():]
    if _PLAN_ABSENCE.match(predicate):
        return True
    action = _PLAN_CANCEL_ACTION.match(predicate)
    if action is None:
        return separate_target_required
    ending = predicate[action.end():]
    if _PLAN_CANCEL_NEGATION.match(ending):
        return separate_target_required
    named_target = _PLAN_CANCEL_NAMED_TARGET.match(ending)
    if named_target is None:
        return True

    target = named_target["label"].strip()
    target_label = _PLAN_MEASUREMENT_SUFFIX.sub("", target)
    if fold_surface(target_label) == fold_surface(name):
        return True
    planned_analyte, cancelled_analyte = lab_analyte(name), lab_analyte(target_label)
    different_analyte = planned_analyte and cancelled_analyte and planned_analyte != cancelled_analyte
    if not different_analyte and target not in _SEPARATE_PROCEDURES:
        return True

    followup = named_target["followup"]
    if followup is None:
        return False
    execution = _PLAN_EXECUTION_CLAUSE.fullmatch(followup)
    if execution is None:
        return True
    label = execution["label"].strip()
    if label in ("この検査", "その検査", "当該検査"):
        return False
    label = _PLAN_MEASUREMENT_SUFFIX.sub("", label)
    return not (fold_surface(label) == fold_surface(name)
                or (planned_analyte and lab_analyte(label) == planned_analyte))


def ambiguous_patient_context(body, target):
    """Hold a bare patient reference when an earlier topic names another person."""
    return (isinstance(body, str) and type(target) is int and 0 <= target < len(body)
            and _OTHER_TOPIC.search(body[:target]) is not None)


def _posted_day(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (parsed.astimezone(timezone(timedelta(hours=9))).date()
                if parsed.tzinfo is not None and parsed.utcoffset() is not None else None)
    except (ValueError, OverflowError):
        return None


def _posted_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None and parsed.utcoffset() is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _condition_binds_measurement(body, assertion, evidence, condition, anchor, kind):
    """Require the written condition to modify the measurement, not another action."""
    if (not isinstance(condition, str) or not condition.strip() or len(condition) > 60
            or assertion is None or evidence.count(condition) != 1):
        return False
    clause = body[slice(*assertion)]
    if clause.count(condition) != 1 or clause.count(anchor) != 1:
        return False
    condition_start, anchor_start = clause.index(condition), clause.index(anchor)
    if condition_start >= anchor_start:
        return False
    between = clause[condition_start + len(condition):anchor_start]
    # An intervening verb or another condition makes the relation ambiguous.
    label = r"(?:体温|BT|脈拍|脈|心拍|HR|呼吸|RR|血圧|BP|収縮期|拡張期|SpO2|酸素飽和度|血糖|BS)?" \
        if kind == "vital" else ""
    return re.fullmatch(r"\s*(?:(?:に|の)\s*)?(?:採血|検査|測定|計測)"
                        r"(?:の|で|結果|値)?\s*" + label + r"\s*[:：=]?\s*", between,
                        re.IGNORECASE) is not None


def _vital_token_matches(quote, base, day, key, value, unit):
    """Number tokens in `quote` written as `value`, located in the source body.

    `base` is the body offset of `quote`; each returned token keeps its original
    surface spelling and body-coordinate span, so a float's Python spelling
    ("37.0") is never matched against the text literally.
    """
    vital_class = _VITAL_CLASS[key]
    matches = []
    # Labels are read on the width-folded quote, as validation reads them; the surface is the original's.
    folded = fold_width(quote)
    for piece in re.finditer(r"[^。！？!?;；\n]+", folded):
        clause = piece.group()
        if written_day(quote[piece.start():piece.end()]) != ("ymd", day):
            continue
        for match in _vital_numbers(clause):
            tail = clause[match.end():].lstrip()
            unit_ok = (unit is None or unicodedata.normalize("NFKC", tail).casefold().startswith(
                unicodedata.normalize("NFKC", unit).casefold()))
            if (_bp_number(match[0]) == value and _nearest_vital_label(clause, *match.span()) == vital_class
                    and unit_ok and grounded_vitals(clause, {key: value}) == {key: value}):
                start, end = piece.start() + match.start(), piece.start() + match.end()
                matches.append((quote[start:end], (base + start, base + end)))
    return matches


def _candidate(record):
    """Check source binding; clinical value and subject validation belongs to the caller."""
    span, body, evidence = record.get("evidence_span"), record.get("source_body"), record.get("evidence")
    valid_span = (isinstance(body, str) and isinstance(evidence, str) and isinstance(span, (list, tuple))
                  and len(span) == 2 and all(type(n) is int for n in span)
                  and 0 <= span[0] < span[1] <= len(body) and body[span[0]:span[1]] == evidence)
    measured = record.get("measured_on")
    try:
        day = date.fromisoformat(measured) if isinstance(measured, str) else None
    except ValueError:
        day = None
    quote_day = written_day(evidence) if valid_span else None
    posted_day = _posted_day(record.get("posted_at"))
    value, unit = record.get("value"), record.get("unit")
    value_ok = (isinstance(value, str) and 0 < len(value.strip()) <= 30 or type(value) is int and abs(value) <= 10**308
                or type(value) is float and math.isfinite(value)) and (unit is None or
                isinstance(unit, str) and 0 < len(unit.strip()) <= 15)
    if isinstance(value, str) and unicodedata.normalize("NFKC", value).strip().casefold() in (
            "nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        value_ok = False
    source_ref = record.get("source_ref")
    source_ok = (isinstance(source_ref, dict) and type(source_ref.get("artifact_id")) is int
                 and source_ref["artifact_id"] > 0
                 and ((record.get("kind") == "lab" and source_ref.get("field") == "labs"
                       and type(source_ref.get("index")) is int and source_ref["index"] >= 0)
                      or (record.get("kind") == "vital" and source_ref.get("field") == "vitals"
                          and "index" not in source_ref)
                      or (source_ref.get("field") == "facts" and type(source_ref.get("index")) is int
                          and source_ref["index"] >= 0 and isinstance(source_ref.get("evidence_id"), str)
                          and re.fullmatch(r"ev_[0-9a-f]{16}", source_ref["evidence_id"]) is not None)))
    verified_source = (record.get("verification") == "quote_supported" and record.get("subject") == "patient"
                       and record.get("negated") is False and record.get("status") in ("current", "past", "planned", "conditional")
                       and valid_span and value_ok and source_ok
                       and not paired_date_conflict(evidence, _posted_timestamp(record.get("posted_at"))))
    name, condition = record.get("name"), record.get("condition")
    if record.get("kind") == "lab" and (not isinstance(name, str) or not 0 < len(name.strip()) <= 40):
        verified_source = False
    vital_token = None
    if verified_source:
        if record.get("kind") == "vital" and record.get("key") in _VITAL_CLASS and type(value) in (int, float):
            found = _vital_token_matches(evidence, span[0], day, record["key"], value, unit)
            vital_token = found[0] if len(found) == 1 else None
        surface = name if record.get("kind") == "lab" else (vital_token[0] if vital_token else str(value))
        target = (vital_token[1][0] if vital_token
                  else body.find(surface, span[0], span[1]) if isinstance(surface, str) else -1)
        left = max((body.rfind(mark, 0, target) for mark in "。！？!?;；\n"), default=-1) + 1
        if (target < 0 or _OTHER_PERSON_CUE.search(body[left:target])
                or ambiguous_patient_context(body, target)):
            # An unrecognized owner or recipient must not default to the patient.
            verified_source = False
    if condition is not None:
        if record.get("kind") == "lab":
            anchor, token_span = name, None
        elif vital_token is not None:
            anchor, token_span = vital_token
        else:
            anchor, token_span = str(value), None
        assertion = (source_assertion_span(body, anchor, anchor=token_span)
                     if valid_span and isinstance(anchor, str) else None)
        if (not valid_span or not _condition_binds_measurement(
                body, assertion, evidence, condition, anchor, record.get("kind"))):
            verified_source = False
    comparison = (str(value), unit) if value_ok else (None, None)
    plan = record.get("status") in ("planned", "conditional")
    validation_quote = evidence
    validation_source = body
    if verified_source and plan:
        if not isinstance(name, str) or evidence.count(name) != 1:
            verified_source = False
        else:
            anchor = span[0] + evidence.index(name)
            subject, period = source_axes(body, anchor, anchor + len(name))
            marker = re.search(r"(?:の(?:検査|採血|測定))?(?:予定|計画|検討中|見込み)|なら|場合|たら|とき|れば",
                               evidence[evidence.index(name):])
            verified_source = subject == "patient" and period == record["status"] and marker is not None
            if marker is not None:
                # Keep question marks so a question cannot match an affirmative predicate.
                tail = re.match(r"[^。！？!?;；\n]*[？?]?", body[anchor + marker.end():])[0]
                conditional = (re.match(r"なら(?:ば)?\s*[、,]\s*", tail)
                               if record["kind"] == "lab" and period == "conditional"
                               and marker[0].endswith(("予定", "計画")) else None)
                if conditional:
                    tail = tail[conditional.end():]
                    # The entire predicate must name a different cancellation target.
                    # Bind the label/value only to the clause ending in the explicit plan.
                    validation_source = body[:anchor + marker.end()]
                if _plan_is_withdrawn_or_uncertain(tail, name, separate_target_required=bool(conditional)):
                    verified_source = False
                # This is a contiguous original prefix, used only to prove the label/value relation.
                validation_quote = evidence[:evidence.index(name) + marker.start()]
    if verified_source:
        allowed_scope = ("patient", "past") if record["status"] == "past" else ("patient", record["status"]) if plan else ("patient",)
        if (record.get("kind") == "lab" and isinstance(name, str)
                and (lab_analyte(name) or fold_surface(name)) == record.get("key")):
            lab = lab_candidate(name, value, unit, validation_quote, measured_on=measured, condition=condition,
                                patient_name=record.get("patient_name"), source_body=validation_source)
            comparison = (lab["value"], lab["unit"])
            verified_source = (lab["confirmation"] == "quote_supported" and lab["measured_on"] == measured
                               and patient_item_scope(record, body, patient_name=record.get("patient_name"),
                                                      surface=name) in allowed_scope)
        elif record.get("kind") == "vital" and record.get("key") in _VITAL_CLASS and type(value) in (int, float):
            matching = _vital_token_matches(validation_quote, span[0], day, record["key"], value, unit)
            verified_source = (len(matching) == 1
                               and patient_item_scope(record, body, patient_name=record.get("patient_name"),
                                                      surface=matching[0][0]) in allowed_scope)
            comparison = (float(value), unicodedata.normalize("NFKC", unit).casefold() if unit else None)
        else:
            verified_source = False
    verified = (verified_source and day is not None and day.isoformat() == measured and quote_day == ("ymd", day)
                and posted_day is not None and day <= posted_day)
    keys = ("project_id", "message_id", "content_hash", "kind", "key", "value", "unit", "condition", "measured_on",
            "posted_at", "subject", "verification", "evidence_span", "source_ref")
    item = {key: record.get(key) for key in keys}
    item["source_ref"] = ({"artifact_id": source_ref["artifact_id"], "field": source_ref["field"],
                           **({"index": source_ref["index"]} if source_ref["field"] in ("labs", "facts") else {}),
                           **({"evidence_id": source_ref["evidence_id"]} if source_ref["field"] == "facts" else {})}
                          if source_ok else None)
    item["evidence_span"] = list(span) if valid_span else None
    item["subject"] = "patient" if verified_source else "unknown"
    item["verification"] = "quote_supported" if verified_source else "unverified"
    item["posted_at"] = record.get("posted_at") if posted_day is not None else None
    date_grounded = (verified_source and day is not None and day.isoformat() == measured
                     and quote_day == ("ymd", day) and posted_day is not None)
    item["measured_on"] = measured if date_grounded and (plan or day <= posted_day) else None
    item["condition"] = condition if verified_source else None
    item["_comparison"] = comparison
    item["_condition"] = fold_surface(condition) if verified_source and condition else None
    item["state"] = ("plan" if verified_source and record.get("status") in ("planned", "conditional")
                     else "history" if verified and record.get("status") == "past"
                     else "candidate" if verified else "unknown")
    if item["state"] == "unknown":
        item["value"] = item["unit"] = item["condition"] = None
        if record.get("kind") == "lab" and (not valid_span or not isinstance(name, str) or name not in evidence
                or (lab_analyte(name) or fold_surface(name)) != record.get("key")):
            item["key"] = None
    return item


def project_measurements(records, *, source_complete):
    """Return measurements with explicit date buckets; caller validates the clinical values.

    `source_complete` describes whether every source was examined, independent of display limits.
    Each input carries source_body and a matching evidence span; neither body nor quote is returned.
    """
    items, groups = [], {}
    excluded = invalid = 0
    for record in records:
        if not isinstance(record, dict):
            invalid += 1
            continue
        if record.get("subject") in ("family", "other"):
            excluded += 1
            continue
        if (type(record.get("project_id")) is not int or record["project_id"] <= 0
                or type(record.get("message_id")) is not int or record["message_id"] <= 0
                or record.get("kind") not in ("vital", "lab")
                or not isinstance(record.get("key"), str) or not 0 < len(record["key"]) <= 40
                or not isinstance(record.get("content_hash"), str)
                or re.fullmatch(r"[0-9a-f]{64}", record["content_hash"]) is None
                or record["kind"] == "vital" and record["key"] not in _VITAL_CLASS
                or record["kind"] == "lab" and (
                    not isinstance(record.get("name"), str) or not 0 < len(record["name"].strip()) <= 40)):
            invalid += 1
            continue
        item = _candidate(record)
        items.append(item)
        groups.setdefault((item["project_id"], item["kind"], record["key"]), []).append(item)
    incomplete = source_complete is not True or invalid > 0
    for group in groups.values():
        candidates = [item for item in group if item["state"] == "candidate"]
        if not candidates:
            continue
        measured = [item for item in group if item["state"] in ("candidate", "history")]
        signatures = {(item["_condition"], item["_comparison"][1]) for item in measured}
        comparable = (len(signatures) == 1 and all(condition and unit for condition, unit in signatures))
        if incomplete or not comparable or any(item["state"] == "unknown" for item in group):
            for item in candidates:
                # The source-bound value remains a written observation, not a current value.
                item["state"] = "observed"
            continue
        newest = max(item["measured_on"] for item in measured)
        latest = [item for item in measured if item["measured_on"] == newest]
        values = {item["_comparison"] for item in latest}
        for item in candidates:
            item["state"] = ("history" if item["measured_on"] < newest else
                             "different_records" if len(values) > 1 else "current")
    items.sort(key=lambda item: (item["project_id"], item["kind"], item["key"] or "",
                                 item["measured_on"] if isinstance(item["measured_on"], str) else "9999-99-99",
                                 item["message_id"]))
    for item in items:
        del item["_comparison"]
        del item["_condition"]
        if item["state"] == "unknown":
            item["value"] = item["unit"] = None
    unknown = sum(item["state"] == "unknown" for item in items)
    return {"items": items, "coverage": {"source_complete": source_complete is True,
            "input_count": len(records), "patient_count": len(items), "excluded_other": excluded,
            "invalid_count": invalid, "unknown_count": unknown,
            "observed_count": sum(item["state"] in ("observed", "different_records") for item in items)}}

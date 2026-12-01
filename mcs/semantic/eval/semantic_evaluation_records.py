"""評価入力（マニフェスト・合格基準・ラベル付き記録）が安全に採点できる形かを検証する。"""
from __future__ import annotations

import math
from pathlib import Path, PureWindowsPath

from semantic_acceptance import METRICS, ADDITIONAL_METRICS
from semantic_facts import RELATION_TYPES

SPLITS = ("dev", "calibration", "test")
LIFECYCLE_STAGES = ("verified", "rendered", "delivered")


class EvaluationError(ValueError):
    """Input or acceptance criteria are not safe to evaluate."""


def evaluation_id(value, field: str) -> str:
    if value is None:
        raise EvaluationError(f"{field}_missing")
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise EvaluationError(f"{field}_invalid")
    value = str(value).strip()
    if not value:
        raise EvaluationError(f"{field}_missing")
    return value


def evaluation_object(value, field: str) -> dict:
    if not isinstance(value, dict):
        raise EvaluationError(f"{field}_object_required")
    return value


def evaluation_list(value, field: str) -> list:
    if not isinstance(value, list):
        raise EvaluationError(f"{field}_list_required")
    return value


def nonnegative_number(value, field: str, integer: bool = False) -> float | int:
    if type(value) not in (int, float) or (integer and type(value) is not int):
        raise EvaluationError(f"{field}_invalid")
    try:
        number = float(value)
    except OverflowError:
        raise EvaluationError(f"{field}_invalid") from None
    if not math.isfinite(number) or value < 0:
        raise EvaluationError(f"{field}_invalid")
    return value if integer else number


def eval_member(case: dict, msg: dict, cid: str) -> dict:
    """Synthetic ledger-member input for an eval message — one shape
    shared by every benchmark harness."""
    return {"project_id": case.get("project_id", "eval"),
            "message_id": msg.get("message_id", cid),
            "revision": str(msg.get("revision", "r1")),
            "body_original": msg.get("body", ""),
            "body_state": "full",
            "posted_at": msg.get("posted_at", ""),
            "sender": {"id": "eval", "type": "staff", "profession": ""}}


def case_messages(case: dict, cid: str) -> list:
    """A case's messages; a single-body case becomes one message."""
    return case.get("messages") or [
        {"message_id": cid, "revision": "r1", "body": case.get("body", "")}]


def item_id(item: dict, field: str) -> str:
    return evaluation_id(item.get(field), field)


def evaluation_items(value, field: str) -> list[dict]:
    rows = evaluation_list(value, field)
    if any(not isinstance(row, dict) for row in rows):
        raise EvaluationError(f"{field}_item_object_required")
    return rows


def _validate_relative_path(value, field: str) -> str:
    path = evaluation_id(value, field)
    if ("\x00" in path or path.startswith("/") or path.startswith("\\")
            or path.startswith("~") or PureWindowsPath(path).is_absolute()
            or PureWindowsPath(path).drive):
        raise EvaluationError(f"{field}_must_be_relative")
    parts = Path(path).parts + PureWindowsPath(path).parts
    if ".." in parts:
        raise EvaluationError(f"{field}_must_be_relative")
    return path


def validate_manifest(manifest: dict) -> dict:
    """Validate the fixed version manifest without echoing arbitrary fields."""
    manifest = evaluation_object(manifest, "manifest")
    for field in ("version", "bundle_version", "candidate_version"):
        evaluation_id(manifest.get(field), f"manifest_{field}")
    if manifest.get('data_origin', 'synthetic') not in ('synthetic', 'real_authorized'):
        raise EvaluationError('manifest_data_origin_invalid')
    if manifest.get('source') == 'fully_synthetic' and manifest.get('data_origin', 'synthetic') != 'synthetic':
        raise EvaluationError('manifest_data_origin_mismatch')
    if "label_version" in manifest:
        evaluation_id(manifest["label_version"], "manifest_label_version")
    if "splits" in manifest:
        splits = evaluation_list(manifest["splits"], "manifest_splits")
        if any(split not in SPLITS for split in splits):
            raise EvaluationError("manifest_splits_invalid")
    return manifest


def validate_criteria(criteria: dict) -> dict:
    criteria = evaluation_object(criteria, "criteria")
    evaluation_id(criteria.get("version"), "criteria_version")
    required = criteria.get("required_metrics", list(METRICS))
    required = evaluation_list(required, "criteria_required_metrics")
    if not required or any(not isinstance(x, str) for x in required):
        raise EvaluationError("criteria_required_metrics_invalid")
    if any(name not in METRICS + ADDITIONAL_METRICS for name in required):
        raise EvaluationError("criteria_required_metrics_invalid")
    minimums = evaluation_object(criteria.get("minimums") or {}, "criteria_minimums")
    maximums = evaluation_object(criteria.get("maximums") or {}, "criteria_maximums")
    if any(name not in METRICS + ADDITIONAL_METRICS for name in minimums) \
            or any(name not in METRICS + ADDITIONAL_METRICS for name in maximums):
        raise EvaluationError("criteria_metric_invalid")
    for value in (*minimums.values(), *maximums.values()):
        if isinstance(value, bool) or not isinstance(value, int | float) \
                or not 0 <= value <= 1:
            raise EvaluationError("criteria_threshold_invalid")
    splits = criteria.get("required_splits", ["test"])
    splits = evaluation_list(splits, "criteria_required_splits")
    if any(split not in SPLITS for split in splits):
        raise EvaluationError("criteria_required_splits_invalid")
    if "test" not in splits:
        raise EvaluationError("criteria_test_split_required")
    human_min = criteria.get("min_human_labels", 1)
    if type(human_min) is not int or human_min < 1:
        raise EvaluationError("criteria_min_human_labels_invalid")
    extras = {}
    for field in ('denominator_minimums', 'strata_minimums'):
        if field in criteria:
            values = evaluation_object(criteria[field], field)
            if any(type(v) is not int or v < 1 for v in values.values()):
                raise EvaluationError(field + '_invalid')
            extras[field] = values
    for field in ('min_patients', 'min_threads'):
        if field in criteria:
            if type(criteria[field]) is not int or criteria[field] < 1:
                raise EvaluationError(field + '_invalid')
            extras[field] = criteria[field]
    if 'sealed_holdout' in criteria:
        if criteria['sealed_holdout'] is not True:
            raise EvaluationError('sealed_holdout_invalid')
        extras['sealed_holdout'] = True
    if 'wilson_metrics' in criteria:
        values = evaluation_list(criteria['wilson_metrics'], 'wilson_metrics')
        if any(v not in required for v in values):
            raise EvaluationError('wilson_metrics_invalid')
        extras['wilson_metrics'] = values
    return {
        **extras,
        "version": evaluation_id(criteria["version"], "criteria_version"),
        "required_metrics": required,
        "minimums": {k: float(v) for k, v in minimums.items()},
        "maximums": {k: float(v) for k, v in maximums.items()},
        "required_splits": splits,
        "min_human_labels": human_min,
    }


def _validate_bundle(bundle: dict, record: dict, manifest: dict) -> set:
    evaluation_object(bundle, "bundle")
    if evaluation_id(bundle.get("version"), "bundle_version") != manifest["bundle_version"]:
        raise EvaluationError("bundle_version_mismatch")
    for field in ("account_id", "project_id", "thread_id"):
        if field in bundle and evaluation_id(bundle[field], field) != \
                item_id(record, field):
            raise EvaluationError(f"bundle_{field}_mismatch")
    messages = bundle.get("messages", [])
    if not isinstance(messages, list):
        raise EvaluationError("bundle_messages_list_required")
    if any(not isinstance(message, dict) for message in messages):
        raise EvaluationError("bundle_message_object_required")
    message_ids = [evaluation_id(m.get("message_id"), "message_id")
                   for m in messages if isinstance(m, dict)]
    if len(message_ids) != len(set(message_ids)):
        raise EvaluationError("message_id_duplicate")
    message_set = set(message_ids)
    message_order = {message_id: index
                     for index, message_id in enumerate(message_ids)}
    attachments = bundle.get("attachments", [])
    attachments = evaluation_items(attachments, "bundle_attachments")
    attachment_ids = set()
    for attachment in attachments:
        aid = item_id(attachment, "attachment_id")
        if aid in attachment_ids:
            raise EvaluationError("attachment_id_duplicate")
        attachment_ids.add(aid)
        _validate_relative_path(attachment.get("path"), "attachment_path")
        mid = evaluation_id(attachment.get("message_id"), "attachment_message_id")
        if message_set and mid not in message_set:
            raise EvaluationError("attachment_message_missing")
        before = attachment.get("context_before", [])
        if not isinstance(before, list):
            raise EvaluationError("attachment_context_before_list_required")
        before_ids = [evaluation_id(value, "attachment_context_message_id")
                      for value in before]
        if (message_set and any(value not in message_set for value in before_ids)):
            raise EvaluationError("attachment_context_message_missing")
        if (mid in message_order
                and any(message_order[value] >= message_order[mid]
                        for value in before_ids)):
            raise EvaluationError("attachment_context_not_before")
    return attachment_ids


def _validate_candidate(candidate: dict, manifest: dict, attachment_ids: set) -> None:
    evaluation_object(candidate, "candidate")
    if 'ai_priority' in candidate and type(candidate['ai_priority']) is not bool:
        raise EvaluationError('candidate_ai_priority_invalid')
    if 'urgency' in candidate and candidate['urgency'] not in ('high', 'routine', 'unclear'):
        raise EvaluationError('candidate_urgency_invalid')
    if evaluation_id(candidate.get("version"), "candidate_version") != \
            manifest["candidate_version"]:
        raise EvaluationError("candidate_version_mismatch")
    facts = evaluation_items(candidate.get("facts", []), "candidate_facts")
    claims = evaluation_items(candidate.get("claims", []), "candidate_claims")
    loops = evaluation_items(candidate.get("loops", []), "candidate_loops")
    usage = candidate.get("usage")
    if usage is not None:
        usage = evaluation_object(usage, "candidate_usage")
        for key in ("requests", "input_tokens",
                    "output_tokens", "total_tokens"):
            if key in usage:
                nonnegative_number(usage[key], f"candidate_usage_{key}", integer=True)
    latency = candidate.get("latency_ms")
    if latency is not None:
        nonnegative_number(latency, "candidate_latency_ms")
    status = candidate.get("status")
    if not isinstance(status, str) or not status.strip():
        raise EvaluationError("candidate_status_missing")
    claim_ids = [item_id(row, "claim_id") for row in claims]
    if len(claim_ids) != len(set(claim_ids)):
        raise EvaluationError("claim_id_duplicate")
    for row in facts + claims:
        for ref in evaluation_list(row.get("evidence_ids", []), "candidate_evidence_ids"):
            evaluation_id(ref, "candidate_evidence_id")
        if "fact_refs" in row and not isinstance(row["fact_refs"], list):
            raise EvaluationError("candidate_fact_refs_list_required")
        refs = row.get("attachment_refs", [])
        if not isinstance(refs, list):
            raise EvaluationError("candidate_attachment_refs_list_required")
        for ref in row.get("fact_refs", []):
            evaluation_id(ref, "fact_ref")
        if any(evaluation_id(ref, "attachment_ref") not in attachment_ids
               for ref in refs):
            raise EvaluationError("candidate_attachment_ref_unknown")
    for row in loops:
        item_id(row, "loop_id")
        if type(row.get("resolved")) is not bool:
            raise EvaluationError("candidate_loop_resolved_required")
    # verified -> rendered -> delivered chain (T6): every stage's id
    # set follows one contract — same shape, same dedupe. An absent list
    # is a missing observation, scored as nothing reached that stage
    # rather than skipped.
    for stage in LIFECYCLE_STAGES:
        ids = candidate.get(f"{stage}_fact_ids", [])
        if not isinstance(ids, list):
            raise EvaluationError(f"candidate_{stage}_fact_ids_list_required")
        if any(not isinstance(ref, str) or not ref.strip() for ref in ids):
            raise EvaluationError(f"candidate_{stage}_fact_id_invalid")
        if len(ids) != len(set(ids)):
            raise EvaluationError(f"candidate_{stage}_fact_id_duplicate")
    for row in evaluation_items(candidate.get("relations", []), "candidate_relations"):
        left = evaluation_id(row.get("left_fact_id"), "candidate_relation_left")
        right = evaluation_id(row.get("right_fact_id"), "candidate_relation_right")
        if left == right:
            raise EvaluationError("candidate_relation_self_loop")
        if row.get("type") not in RELATION_TYPES:
            raise EvaluationError("candidate_relation_type_invalid")
    for row in evaluation_items(candidate.get("unresolved", []),
                      "candidate_unresolved"):
        evaluation_id(row.get("fact_ref"), "candidate_unresolved_fact_ref")


def _validate_label(label, manifest: dict, candidate: dict) -> str:
    if label is None:
        return "missing"
    label = evaluation_object(label, "label")
    if 'ai_priority' in label and type(label['ai_priority']) is not bool:
        raise EvaluationError('label_ai_priority_invalid')
    if 'urgency' in label and label['urgency'] not in ('high', 'routine', 'unclear'):
        raise EvaluationError('label_urgency_invalid')
    source = label.get("source")
    if source not in ("human", "synthetic"):
        raise EvaluationError("label_source_invalid")
    if source == "human":
        # A bare 'human' string cannot mint provenance: the label must
        # bind a durable labelling receipt. The schema checks receipt
        # presence/shape — it cannot prove authenticity; that remains
        # the human review process described in annotation-guide.md.
        receipt = label.get("receipt")
        if not isinstance(receipt, dict):
            raise EvaluationError("label_human_receipt_required")
        for field in ("receipt_id", "labelled_at", "reviewer"):
            if not isinstance(receipt.get(field), str) \
                    or not receipt[field].strip():
                raise EvaluationError(f"label_human_receipt_{field}")
    if "label_version" in manifest and label.get("version") \
            != manifest["label_version"]:
        raise EvaluationError("label_version_mismatch")
    facts = evaluation_items(label.get("facts", []), "label_facts")
    if any(type(row.get("important")) is not bool for row in facts):
        raise EvaluationError("label_fact_importance_required")
    if any("mandatory" in row and type(row.get("mandatory")) is not bool
           for row in facts):
        raise EvaluationError("label_fact_mandatory_invalid")
    fact_ids = [item_id(row, "fact_id") for row in facts]
    if len(fact_ids) != len(set(fact_ids)):
        raise EvaluationError("fact_id_duplicate")
    fact_id_set = set(fact_ids)
    for row in evaluation_items(label.get("relations", []), "label_relations"):
        left = evaluation_id(row.get("left_fact_id"), "label_relation_left")
        right = evaluation_id(row.get("right_fact_id"), "label_relation_right")
        if left not in fact_id_set or right not in fact_id_set:
            raise EvaluationError("label_relation_fact_unknown")
        if left == right:
            raise EvaluationError("label_relation_self_loop")
        if row.get("type") not in RELATION_TYPES:
            raise EvaluationError("label_relation_type_invalid")
    claims = evaluation_items(label.get("claims", []), "label_claims")
    candidate_claims = evaluation_items(candidate.get("claims", []),
                              "candidate_claims")
    candidate_claim_ids = {item_id(row, "claim_id") for row in candidate_claims}
    label_claim_ids = [item_id(row, "claim_id") for row in claims]
    if len(label_claim_ids) != len(set(label_claim_ids)):
        raise EvaluationError("label_claim_id_duplicate")
    if set(label_claim_ids) != candidate_claim_ids:
        raise EvaluationError("label_claims_mismatch")
    for row in claims:
        if type(row.get("critical")) is not bool:
            raise EvaluationError("label_claim_critical_required")
        if type(row.get("supported")) is not bool:
            raise EvaluationError("label_claim_supported_required")
        if type(row.get("final")) is not bool:
            raise EvaluationError("label_claim_final_required")
        covered = row.get("covered_gold_fact_ids")
        if not isinstance(covered, list):
            raise EvaluationError("label_claim_covered_facts_list_required")
        covered_ids = [evaluation_id(value, "covered_gold_fact_id") for value in covered]
        if len(covered_ids) != len(set(covered_ids)):
            raise EvaluationError("label_claim_covered_facts_duplicate")
        if any(value not in fact_id_set for value in covered_ids):
            raise EvaluationError("label_claim_covered_fact_unknown")
        if not row["supported"] and covered_ids:
            raise EvaluationError("label_claim_unsupported_coverage")
        if row["supported"] and not covered_ids:
            raise EvaluationError("label_claim_supported_coverage_required")
    for row in evaluation_items(label.get("loops", []), "label_loops"):
        item_id(row, "loop_id")
        if type(row.get("resolved")) is not bool:
            raise EvaluationError("label_loop_resolved_required")
    return source


def validate_records(records: list[dict], manifest: dict) -> dict:
    """Validate records and reject split identity leakage before scoring."""
    seen_cases = set()
    seen = {field: {} for field in ("account_id", "project_id", "thread_id")}
    provenance = {"human": 0, "synthetic": 0, "missing": 0}
    normalized = []
    receipts = set()
    for index, record in enumerate(records, 1):
        if not isinstance(record, dict):
            raise EvaluationError(f"record_{index}_object_required")
        case_id = evaluation_id(record.get("case_id"), "case_id")
        if case_id in seen_cases:
            raise EvaluationError("case_id_duplicate")
        seen_cases.add(case_id)
        split = record.get("split")
        if split not in SPLITS:
            raise EvaluationError("split_invalid")
        identities = {field: item_id(record, field)
                      for field in seen}
        for field, value in identities.items():
            previous = seen[field].get(value)
            if previous is not None and previous != split:
                raise EvaluationError(f"{field}_cross_split")
            seen[field][value] = split
        bundle = evaluation_object(record.get("bundle"), "bundle")
        attachment_ids = _validate_bundle(bundle, record, manifest)
        candidate = evaluation_object(record.get("candidate"), "candidate")
        _validate_candidate(candidate, manifest, attachment_ids)
        source = _validate_label(record.get("label"), manifest, candidate)
        origin = record.get('data_origin', manifest.get('data_origin', 'synthetic'))
        if origin not in ('synthetic', 'real_authorized'):
            raise EvaluationError('data_origin_invalid')
        if manifest.get('data_origin', 'synthetic') != origin:
            raise EvaluationError('data_origin_mismatch')
        if source == 'human':
            receipt_id = record['label']['receipt']['receipt_id']
            if receipt_id in receipts:
                raise EvaluationError('label_receipt_duplicate')
            receipts.add(receipt_id)
        provenance[source] += 1
        normalized.append({**record, "case_id": case_id, "split": split,
                           "_label_source": source, "data_origin": origin})
    return {"records": normalized, "provenance": provenance}

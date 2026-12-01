#!/usr/bin/env python3
"""Offline evaluation for fixed semantic bundles and reviewed labels.

The scoring CLI consumes supplied JSONL records without opening bundle
attachment paths, calling a model, or emitting source text. Explicit injected
pipeline drivers separately exercise synthetic extraction and audit callbacks.
A record is the unit of split isolation:
``case_id``, ``account_id``, ``project_id`` and ``thread_id`` must not cross
dev, calibration, and test.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# flat-import bootstrap: put mcs/ root on sys.path, then _mcs_path
# registers every subdir holding .py files (any depth) as an import root
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
import _mcs_path  # noqa: F401

from semantic_acceptance import evaluate_gate as _gate
from safe_io import atomic_write
from mcs_util import payload_hash
import stats_math
from semantic_evaluation_records import (
    LIFECYCLE_STAGES, SPLITS, EvaluationError, item_id, evaluation_items, evaluation_list, case_messages, eval_member, evaluation_id,
    evaluation_object, nonnegative_number, validate_criteria, validate_manifest, validate_records)

SCHEMA_VERSION = "semantic-evaluation/v3"
ATTRIBUTE_FIELDS = ("medication", "negation", "time", "speaker_relation")
_MISSING = object()


# The repository's fully synthetic case assets an explicit tool may send to Jev.
BUNDLED_CASE_ASSETS = ("extract_cases.json", "extract_cases_labs.json",
                       "semantic_completeness_cases.json")


def bundled_synthetic_cases(cases) -> bool:
    """True when every case is, exactly and once, a case of the checked-in synthetic assets.

    A provenance label inside an input file is only a declaration; a tool
    that sends cases outside this Mac compares them with the assets instead.
    An asset that cannot be read refuses every input."""
    try:
        allowed = {}
        folder = Path(__file__).resolve().parents[3] / "evaluation"
        for name in BUNDLED_CASE_ASSETS:
            allowed.update((case["id"], case) for case in
                           json.loads((folder / name).read_text(encoding="utf-8"))["cases"])
        return (isinstance(cases, list) and bool(cases)
                and all(isinstance(case, dict) and isinstance(case.get("id"), str)
                        and case == allowed.get(case["id"]) for case in cases)
                and len({case["id"] for case in cases}) == len(cases))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return False


def success_metric(correct: int, denominator: int) -> dict:
    errors = max(0, denominator - correct)
    return {
        "correct": correct,
        "errors": errors,
        "denominator": denominator,
        "rate": correct / denominator if denominator else None,
        "wilson95": stats_math.wilson_interval(correct, denominator),
    }


def _error_metric(errors: int, denominator: int) -> dict:
    errors = max(0, errors)
    correct = max(0, denominator - errors)
    return {
        "correct": correct,
        "errors": errors,
        "denominator": denominator,
        "rate": errors / denominator if denominator else None,
        "wilson95": stats_math.wilson_interval(errors, denominator),
    }


def validated_percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    for value in values:
        nonnegative_number(value, "percentile_value")
    return stats_math.percentile(values, p)


def _id_map(rows: list[dict], field: str) -> dict[str, dict]:
    out = {}
    for row in rows:
        key = item_id(row, field)
        if key in out:
            raise EvaluationError(f"{field}_duplicate")
        out[key] = row
    return out


def _normalized(value, field: str):
    if field == "negation":
        if isinstance(value, bool):
            return "negated" if value else "affirmed"
        if isinstance(value, str):
            value = value.strip().casefold()
            if value in {"negated", "negative", "否定", "true", "yes"}:
                return "negated"
            if value in {"affirmed", "positive", "肯定", "false", "no"}:
                return "affirmed"
            return value
    if isinstance(value, str):
        return value.strip().casefold()
    if isinstance(value, list | dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
    return value


def _resolved(row: dict) -> bool | None:
    value = row.get("resolved")
    return value if type(value) is bool else None


def _case_counts(record: dict) -> dict:
    label = record.get("label") or {}
    candidate = record["candidate"]
    gold = _id_map(evaluation_items(label.get("facts", []), "label_facts"), "fact_id")
    predicted = _id_map(evaluation_items(candidate.get("facts", []), "candidate_facts"), "fact_id")
    important = {key for key, row in gold.items()
                 if row.get("important") is True}
    found = important & predicted.keys()
    label_claims = evaluation_items(label.get("claims", []), "label_claims")
    final = {fact_id for claim in label_claims
             if claim["final"] and claim["supported"]
             for fact_id in claim["covered_gold_fact_ids"]}
    critical_claims = [claim for claim in label_claims
                       if claim["critical"]]
    critical_errors = sum(not claim["supported"] for claim in critical_claims)

    attrs = {name: [0, 0] for name in ATTRIBUTE_FIELDS}
    for key in gold:
        row = gold[key]
        pred = predicted.get(key)
        for name in ATTRIBUTE_FIELDS:
            expected = row.get(name, _MISSING)
            if expected is _MISSING:
                continue
            attrs[name][1] += 1
            if pred is not None and _normalized(pred.get(name, _MISSING), name) \
                    == _normalized(expected, name):
                attrs[name][0] += 1

    gold_loops = _id_map(evaluation_items(label.get("loops", []), "label_loops"), "loop_id")
    pred_loops = _id_map(evaluation_items(candidate.get("loops", []), "candidate_loops"), "loop_id")
    loop_correct = 0
    false_resolution = 0
    unresolved = 0
    unresolved_missed = 0
    for key, row in gold_loops.items():
        expected = _resolved(row)
        actual = _resolved(pred_loops[key]) if key in pred_loops else None
        if expected is not None:
            if expected is False:
                unresolved += 1
                unresolved_missed += int(actual is not False)
                if actual is True:
                    false_resolution += 1
            if actual is expected:
                loop_correct += 1

    mandatory = {key for key, row in gold.items()
                 if row.get("mandatory") is True}
    mandatory_found = mandatory & predicted.keys()
    # stage ids and refs trimmed like the predicted fact ids (_id_map)
    stage_ids = {stage: {ref.strip() for ref in
                         candidate.get(f"{stage}_fact_ids") or []}
                 for stage in LIFECYCLE_STAGES}
    rendered_ids = stage_ids["rendered"]
    mandatory_rendered = mandatory & rendered_ids
    delivered_ids = stage_ids["delivered"]
    mandatory_delivered = mandatory & delivered_ids
    unresolved_refs = {evaluation_id(row.get("fact_ref"),
                           "candidate_unresolved_fact_ref")
                       for row in evaluation_items(candidate.get("unresolved", []),
                                         "candidate_unresolved")}
    silently_dropped = mandatory - predicted.keys() - unresolved_refs
    # Full lifecycle over EVERY predicted fact, not only mandatory gold
    # ones: a late non-mandatory fact lost between verify, render and
    # delivery is still a completeness failure. An absent stage list is
    # a missing observation and never imputed from another stage.
    observed = all(f"{stage}_fact_ids" in candidate
                   for stage in LIFECYCLE_STAGES)
    lifecycle = {"complete": int(observed), "missing": 0, "extra": 0,
                 "missing_observations": int(not observed)}
    for stage in LIFECYCLE_STAGES:
        ids = stage_ids[stage]
        lost = len(predicted.keys() - ids)
        added = len(ids - predicted.keys())
        lifecycle["missing"] += lost
        lifecycle["extra"] += added
        if lost or added:
            lifecycle["complete"] = 0

    gold_relations = evaluation_items(label.get("relations", []), "label_relations")
    pred_relations = evaluation_items(candidate.get("relations", []),
                            "candidate_relations")
    def _triple(row):
        return (evaluation_id(row.get("left_fact_id"), "relation_left"),
                evaluation_id(row.get("right_fact_id"), "relation_right"),
                row.get("type"))
    pred_rel_triples = {_triple(row) for row in pred_relations}
    relation_hits = sum(_triple(row) in pred_rel_triples
                        for row in gold_relations)
    evidenced = sum(bool(row.get("evidence_ids"))
                    for row in predicted.values())

    status = str(candidate.get("status", "")) \
        .casefold()
    deferred = status in {"pending", "deferred", "retry_wait", "needs_review"}
    latency = candidate.get("latency_ms")
    usage = candidate.get("usage") or {}
    usage_values = {}
    for key in ("requests", "input_tokens",
                "output_tokens", "total_tokens"):
        if key in usage:
            usage_values[key] = int(usage[key])
    return {
        "important": [len(found), len(important)],
        "final": [len(important & final), len(important)],
        "mandatory": [len(mandatory_found), len(mandatory)],
        "rendered": [len(mandatory_rendered), len(mandatory)],
        "delivered": [len(mandatory_delivered), len(mandatory)],
        "relations": [relation_hits, len(gold_relations)],
        "evidenced": [evidenced, len(predicted)],
        "silent_drop": [len(silently_dropped), len(mandatory)],
        "critical": [critical_errors, len(critical_claims)],
        "attributes": attrs,
        "loops": [loop_correct, len(gold_loops.keys() | pred_loops.keys())],
        "false_resolution": [false_resolution, unresolved],
        "loop_precision": [loop_correct, len(pred_loops)],
        "unresolved_missed": [unresolved_missed, unresolved],
        "deferred": [int(deferred), 1],
        "latency": float(latency) if latency is not None else None,
        "usage": usage_values,
        "lifecycle": lifecycle,
    }


def _scope_report(records: list[dict]) -> dict:
    counts = {
        "important": [0, 0], "final": [0, 0], "critical": [0, 0],
        "loops": [0, 0], "false_resolution": [0, 0], "deferred": [0, 0],
        "loop_precision": [0, 0], "unresolved_missed": [0, 0],
        "mandatory": [0, 0], "rendered": [0, 0], "delivered": [0, 0],
        "relations": [0, 0],
        "evidenced": [0, 0], "silent_drop": [0, 0],
    }
    attrs = {name: [0, 0] for name in ATTRIBUTE_FIELDS}
    latencies = []
    usage = {key: [] for key in
             ("requests", "input_tokens",
              "output_tokens", "total_tokens")}
    usage_cases = 0
    lifecycle = {"complete": 0, "missing": 0, "extra": 0,
                 "missing_observations": 0}
    for record in records:
        values = _case_counts(record)
        for key in lifecycle:
            lifecycle[key] += values["lifecycle"][key]
        for key in counts:
            counts[key][0] += values[key][0]
            counts[key][1] += values[key][1]
        for key in attrs:
            attrs[key][0] += values["attributes"][key][0]
            attrs[key][1] += values["attributes"][key][1]
        if values["latency"] is not None:
            latencies.append(values["latency"])
        if values["usage"]:
            usage_cases += 1
            for key, value in values["usage"].items():
                usage[key].append(value)
    metrics = {
        "important_fact_recall": success_metric(*counts["important"]),
        "final_recall": success_metric(*counts["final"]),
        "critical_overclaim": _error_metric(*counts["critical"]),
        "loop_conformity": success_metric(*counts["loops"]),
        "loop_precision": success_metric(*counts["loop_precision"]),
        "loop_unresolved_miss_rate": _error_metric(*counts["unresolved_missed"]),
        "loop_false_resolution": _error_metric(*counts["false_resolution"]),
        "defer_rate": _error_metric(*counts["deferred"]),
        "mandatory_fact_recall": success_metric(*counts["mandatory"]),
        "rendered_fact_recall": success_metric(*counts["rendered"]),
        "delivered_fact_recall": success_metric(*counts["delivered"]),
        "relation_accuracy": success_metric(*counts["relations"]),
        "evidence_closure": success_metric(*counts["evidenced"]),
        "silent_drop": _error_metric(*counts["silent_drop"]),
    }
    for field, name in (('urgency', 'urgency_recall'), ('ai_priority', 'ai_priority_accuracy')):
        eligible = [r for r in records if field in (r.get('label') or {})]
        if field == 'urgency':
            eligible = [r for r in eligible if r['label'][field] == 'high']
        metrics[name] = success_metric(sum(r['candidate'].get(field) == r['label'][field]
                                             for r in eligible), len(eligible))
    paired = []
    for record in records:
        ab = record.get('patient_state_ab') or {}
        scores = (record.get('label') or {}).get('patient_state_ab') or {}
        arms = ab.get('arms', {})
        if (ab.get('same_case_sha256') == payload_hash(record['bundle'])
                and ab.get('off_fingerprint') != ab.get('on_fingerprint')
                and all(isinstance(arms.get(arm), dict)
                        and scores.get(arm + '_sha256') == payload_hash(arms[arm])
                        and type(scores.get(arm + '_score')) in (int, float)
                        and 0 <= scores[arm + '_score'] <= 1 for arm in ('off', 'on'))):
            paired.append(scores)
    metrics['patient_state_ab_noninferiority'] = success_metric(sum(
        row['on_score'] >= row['off_score'] for row in paired), len(records))
    for name, values in attrs.items():
        metrics[f"{name}_recall"] = success_metric(*values)
    latency = {
        "denominator": len(latencies),
        "missing": len(records) - len(latencies),
        "p50_ms": validated_percentile(latencies, 0.50),
        "p95_ms": validated_percentile(latencies, 0.95),
    }
    usage_report = {"denominator": usage_cases,
                    "missing": len(records) - usage_cases}
    for key, values in usage.items():
        total = nonnegative_number(sum(values), "usage_total_" + key, integer=True)
        usage_report[key] = {
            "denominator": len(values),
            "total": total,
            "mean": total / len(values) if values else None,
            "p50": validated_percentile([float(v) for v in values], 0.50),
            "p95": validated_percentile([float(v) for v in values], 0.95),
        }
    return {"cases": len(records), "metrics": metrics,
            "latency": latency, "usage": usage_report,
            "fact_lifecycle": lifecycle}




def criteria_sha256(criteria: dict) -> str:
    """SHA-256 of the canonical JSON of validated criteria."""
    return payload_hash(criteria)


def evaluate_records(records: list[dict], manifest: dict,
                     criteria: dict) -> dict:
    manifest = validate_manifest(manifest)
    criteria = validate_criteria(criteria)
    checked = validate_records(records, manifest)
    records = checked["records"]
    scopes = {split: [r for r in records if r["split"] == split]
              for split in SPLITS}
    overall = _scope_report(records)
    manifest_report = {key: manifest[key] for key in
                       ("version", "bundle_version", "candidate_version")}
    if "label_version" in manifest:
        manifest_report["label_version"] = manifest["label_version"]
    if criteria.get('sealed_holdout'):
        manifest_report = {key + '_sha256': payload_hash(value) for key, value in manifest_report.items()}
    report = {
        "schema_version": SCHEMA_VERSION,
        "manifest": manifest_report,
        "criteria_version": criteria["version"],
        "criteria": criteria,
        "criteria_sha256": criteria_sha256(criteria),
        "label_provenance": checked["provenance"],
        "records": len(records),
        "splits": {split: _scope_report(rows)
                   for split, rows in scopes.items()},
    }
    report["metrics"] = overall["metrics"]
    report["latency"] = overall["latency"]
    report["usage"] = overall["usage"]
    report["fact_lifecycle"] = overall["fact_lifecycle"]
    report['data_origin'] = {origin: sum(r['split'] == 'test' and r['data_origin'] == origin
                                               and r['_label_source'] == 'human' for r in records)
                             for origin in ('real_authorized', 'synthetic')}
    if criteria.get('sealed_holdout'):
        from semantic_holdout import evidence_summary
        report['evidence'] = evidence_summary(records, manifest, criteria)
    report["gate"] = _gate(report, criteria, checked["provenance"])
    return report


def _token_report(groups: list[dict]) -> dict:
    complete = [g for g in groups if not g["unreported_requests"] and not g["missing_jobs"]]
    return {
        "observations": len(groups), "complete_observations": len(complete),
        "incomplete_observations": len(groups) - len(complete),
        "reported_requests": sum(g["reported_requests"] for g in groups),
        "unreported_requests": sum(g["unreported_requests"] for g in groups),
        "missing_jobs": sum(g["missing_jobs"] for g in groups),
        "tokens": {key: {
            "observed_total": nonnegative_number(
                sum(g[key] for g in groups), "token_total_" + key, integer=True),
            "complete_denominator": len(complete),
            "complete_p50": validated_percentile([g[key] for g in complete], .50),
            "complete_p95": validated_percentile([g[key] for g in complete], .95),
        } for key in ("input_tokens", "output_tokens")},
    }


def evaluate_runs(records: list[dict]) -> dict:
    """Aggregate observed run wall time and serial patient semantic work.

    Account IDs are supplied by the exporter; run IDs are only DB-local.
    Missing observations stay missing, never zero-duration successes.
    """
    values = {key: [] for key in (
        "run_elapsed_s", "semantic_elapsed_s", "patient_semantic_work_s",
        "patient_jev_requests", "run_jev_requests", "oldest_pending_job_age_s")}
    missing = {key: 0 for key in values}
    seen = set()
    patient_usage, run_usage = [], []
    for row in records:
        row = evaluation_object(row, "run_record")
        account = evaluation_id(row.get("account_id"), "run_account_id")
        run = evaluation_object(row.get("result"), "run_result")
        identity = (account, evaluation_id(run.get("run_id"), "run_id"))
        if identity in seen:
            raise EvaluationError("duplicate_run")
        seen.add(identity)
        elapsed = run.get("elapsed_s")
        if elapsed is None:
            missing["run_elapsed_s"] += 1
        else:
            values["run_elapsed_s"].append(nonnegative_number(elapsed, "run_elapsed_s"))
        semantic = run.get("semantic")
        if semantic is None or evaluation_object(semantic, "run_semantic").get("mode") == "off":
            missing["semantic_elapsed_s"] += 1
            missing["run_jev_requests"] += 1
            missing["oldest_pending_job_age_s"] += 1
            continue
        for field, metric in (("elapsed_s", "semantic_elapsed_s"),
                              ("oldest_pending_job_age_s", "oldest_pending_job_age_s")):
            value = semantic.get(field)
            if value is None:
                missing[metric] += 1
            else:
                values[metric].append(nonnegative_number(value, metric))
        if "job_metrics" not in semantic:
            missing["run_jev_requests"] += 1
            continue
        patients = {}
        usage_by_patient = {}
        jobs = set()
        for job in evaluation_list(semantic.get("job_metrics", []), "job_metrics"):
            job = evaluation_object(job, "job_metric")
            job_id = evaluation_id(job.get("job_id"), "job_id")
            if job_id in jobs:
                raise EvaluationError("duplicate_run_job")
            jobs.add(job_id)
            patient = evaluation_id(job.get("project_id"), "job_project_id")
            totals = patients.setdefault(patient, [0.0, 0])
            totals[0] += nonnegative_number(job.get("elapsed_s"), "job_elapsed_s")
            requests = nonnegative_number(job.get("jev_requests"), "job_requests", integer=True)
            totals[1] += requests
            usage = usage_by_patient.setdefault(patient, dict.fromkeys(
                ("input_tokens", "output_tokens", "reported_requests", "unreported_requests", "missing_jobs"), 0))
            raw = job.get("usage")
            if raw is None:
                usage["missing_jobs"] += 1
                usage["unreported_requests"] += requests
            else:
                raw = evaluation_object(raw, "job_usage")
                checked = {key: nonnegative_number(raw.get(key), "job_usage_" + key, integer=True)
                           for key in ("input_tokens", "output_tokens", "reported_requests", "unreported_requests")}
                if checked["reported_requests"] + checked["unreported_requests"] != requests:
                    raise EvaluationError("job_usage_request_mismatch")
                if not checked["reported_requests"] and (checked["input_tokens"] or checked["output_tokens"]):
                    raise EvaluationError("job_usage_tokens_without_response")
                for key, value in checked.items():
                    usage[key] += value
        patient_usage.extend(usage_by_patient.values())
        run_usage.append({key: sum(g[key] for g in usage_by_patient.values())
                          for key in ("input_tokens", "output_tokens", "reported_requests", "unreported_requests", "missing_jobs")})
        values["run_jev_requests"].append(sum(v[1] for v in patients.values()))
        for elapsed, requests in patients.values():
            values["patient_semantic_work_s"].append(elapsed)
            values["patient_jev_requests"].append(requests)
    metrics = {}
    for key, observations in values.items():
        total = sum(observations)
        metrics[key] = {"denominator": len(observations),
                        "missing": None if key.startswith("patient_") else missing[key],
                        "total": nonnegative_number(total, key, integer=type(total) is int)
                        if observations else None,
                        "p50": validated_percentile(observations, .50),
                        "p95": validated_percentile(observations, .95)}
    return {"runs": len(records), "metrics": metrics,
            "jev_usage": {"patient": _token_report(patient_usage),
                          "run": _token_report(run_usage),
                          "unobserved_runs": len(records) - len(run_usage)},
            "patient_unit": "account/run/project with started semantic jobs",
            "patient_latency_scope": "serial semantic processing time; excludes queue and collection",
            "missing_patient_observations": "unknown when job_metrics are absent",
            "gate_evidence": False}


def load_jsonl(path: str | Path) -> list[dict]:
    rows = []
    with Path(path).open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError) as error:
                raise EvaluationError(f"jsonl_line_invalid:{line_number}") from error
            rows.append(row)
    return rows


def load_json(path: str | Path) -> dict:
    try:
        with Path(path).open(encoding="utf-8") as handle:
            return json.load(handle)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise EvaluationError("json_invalid") from error


def write_report(path: str | Path, report: dict) -> None:
    text = json.dumps(report, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, indent=2) + "\n"
    atomic_write(str(path), lambda handle: handle.write(text), mode=0o600)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="offline semantic evaluation")
    parser.add_argument("--input", required=True, help="case JSONL")
    parser.add_argument("--manifest", required=True, help="fixed version manifest")
    parser.add_argument("--criteria", required=True, help="acceptance criteria")
    parser.add_argument("--output", required=True, help="report JSON path")
    parser.add_argument("--runs", help="optional account-scoped run result JSONL")
    args = parser.parse_args(argv)
    try:
        report = evaluate_records(load_jsonl(args.input),
                                  load_json(args.manifest),
                                  load_json(args.criteria))
        if args.runs:
            report["runtime"] = evaluate_runs(load_jsonl(args.runs))
        write_report(args.output, report)
    except (EvaluationError, OSError, TypeError, ValueError) as error:
        # Validation errors contain only a code/line/field, never input text.
        print(f"semantic evaluation failed: {error}", file=sys.stderr)
        return 2
    return 0


# ---------------------------------------------------------------------
# Jev incremental-value evaluation (T14)
#
# Measures what the Jev verifier adds on top of the deterministic audit
# gates: findings the deterministic pass could never produce (per-fact
# support verdicts, coverage-miss detection).  The report doubles as
# activation evidence — `gate.pass` is true only when every case was
# actually evaluated and produced a contract-valid doc.
# ---------------------------------------------------------------------

# Findings produced only by Jev verdicts — they measure the audit's
# incremental detection.  The coverage codes are all Jev outputs (the
# shared coverage Choice is a Jev call), so ambiguous/low_confidence
# belong here too; only the *_unevaluated/input_invalid transport-level
# codes stay deterministic-side.
JEV_FINDING_CODES = {
    "fact_contradicts", "fact_not_supported", "fact_ambiguous",
    "fact_low_confidence", "source_fact_coverage_missing",
    "source_fact_coverage_ambiguous", "source_fact_coverage_low_confidence",
}


def _expected_matched(doc: dict, expected: list) -> int:
    """Expected facts whose evidence quote is covered by a doc evidence
    record or whose statement matches a doc fact verbatim — the honest
    recall numerator."""
    facts = [f for f in doc.get("facts", []) if isinstance(f, dict)]
    evidence_ids = {eid for fact in facts for eid in fact.get("evidence_ids", [])}
    quotes = {e.get("quote") for e in doc.get("evidence", [])
              if isinstance(e, dict) and e.get("evidence_id") in evidence_ids}
    statements = {f.get("statement") for f in facts}
    matched = 0
    for item in expected:
        quote = item.get("evidence_quote")
        statement = item.get("statement")
        if (isinstance(quote, str) and quote in quotes) or (
                isinstance(statement, str) and statement in statements):
            matched += 1
    return matched


def evaluate_jev_incremental(cases: list, llm_fn, jev_client,
                             *, deadline_s: float = 120) -> dict:
    """Run the canonical extract + audit pipeline over labelled bench
    cases and report Jev's incremental detection share.

    ``cases`` entries: {"id", "body", "expect": {"facts": [...]}}
    (multi-message cases are flattened to per-message runs).  Any case
    whose audit cannot be evaluated marks the report evaluated=False —
    the gate refuses partial evidence.
    """
    import time
    import semantic_audit
    import semantic_extraction

    deadline = time.monotonic() + deadline_s
    per_case = []
    det_total = jev_total = 0
    mandatory_total = mandatory_matched = 0
    evaluated = True
    for case in cases:
        cid = str(case.get("id", "case"))
        expected = [f for f in (case.get("expect", {}) or {})
                    .get("facts", [])
                    if isinstance(f, dict) and f.get("mandatory")]
        messages = case_messages(case, cid)
        for msg in messages:
            member = eval_member(case, msg, cid)
            mid = f"{cid}:{member['message_id']}"
            expected_here = [f for f in expected
                             if f.get("message_id")
                             in (None, member["message_id"])]
            mandatory_total += len(expected_here)
            try:
                result = semantic_extraction.extract_facts_v2(
                    llm_fn, member, deadline)
            except Exception as error:
                per_case.append({"id": mid, "error": type(error).__name__})
                evaluated = False
                continue
            doc = result["doc"]
            mandatory_matched += _expected_matched(doc, expected_here)
            audit = semantic_audit.audit_facts_v2(
                jev_client, doc, member["body_original"], deadline)
            if not audit["evaluated"]:
                evaluated = False
            det_codes = [f["code"] for f in audit["findings"]
                         if f.get("code") not in JEV_FINDING_CODES]
            jev_codes = [f["code"] for f in audit["findings"]
                         if f.get("code") in JEV_FINDING_CODES]
            det_total += len(det_codes)
            jev_total += len(jev_codes)
            per_case.append({
                "id": mid, "evaluated": audit["evaluated"],
                "status": audit["status"],
                "facts": len(doc.get("facts", [])),
                "deterministic_findings": len(det_codes),
                "jev_incremental_findings": len(jev_codes)})

    total_findings = det_total + jev_total
    return {
        "schema_version": "jev-value-v1",
        "cases": len(per_case),
        "evaluated": evaluated,
        "extraction": {
            "mandatory_expected": mandatory_total,
            "mandatory_matched": mandatory_matched,
            "mandatory_recall": (mandatory_matched / mandatory_total)
            if mandatory_total else None},
        "audit": {
            "deterministic_findings": det_total,
            "jev_incremental_findings": jev_total,
            "incremental_share": (jev_total / total_findings)
            if total_findings else None},
        "per_case": per_case,
        "gate": {"pass": evaluated and bool(per_case)},
    }


if __name__ == "__main__":
    raise SystemExit(main())

"""Score fully synthetic resident-matching cases without contacting a model or service."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def load_cases(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != "hermes-mcs.resident-matching-cases.v1" or data.get("synthetic") is not True:
        raise ValueError("not the fully synthetic resident matching asset")
    return data


def rule_match(body: str, directory: list[dict]) -> set[str]:
    family_counts = {}
    for resident in directory:
        family = resident["aliases"]["family"]
        family_counts[family] = family_counts.get(family, 0) + 1
    found = set()
    for resident in directory:
        aliases = dict(resident["aliases"])
        if family_counts.get(aliases["family"], 0) != 1:
            aliases.pop("family", None)
            aliases.pop("hiragana_family", None)
        # Given-name-only matching is deliberately not used: it is too weak as an identity key.
        aliases.pop("given", None)
        for alias in aliases.values():
            if alias and alias in body:
                found.add(resident["resident_id"])
                break
    return found


def candidate_refs(candidate_file: Path) -> dict[str, set[str]]:
    data = json.loads(candidate_file.read_text(encoding="utf-8"))
    rows = data.get("cases", data)
    return {row["case_id"]: set(row.get("resident_refs", [])) for row in rows}


def evaluate(data: dict, resolver) -> dict:
    residents = [row["resident_id"] for row in data["resident_directory"]]
    totals = {
        "posts": 0,
        "exact": 0,
        "resident_expected_posts": 0,
        "unknown_on_resident_expected": 0,
        "wrong_resident_assignment_count": 0,
    }
    counts = {resident_id: {"tp": 0, "fp": 0, "fn": 0} for resident_id in residents}
    rows = []
    for case in data["cases"]:
        expected = set(case["expected_resident_refs"])
        predicted = set(resolver(case))
        totals["posts"] += 1
        exact = predicted == expected
        totals["exact"] += exact
        if expected:
            totals["resident_expected_posts"] += 1
            totals["unknown_on_resident_expected"] += not predicted
        wrong = predicted - expected
        totals["wrong_resident_assignment_count"] += len(wrong)
        for resident_id in residents:
            counts[resident_id]["tp"] += resident_id in predicted and resident_id in expected
            counts[resident_id]["fp"] += resident_id in predicted and resident_id not in expected
            counts[resident_id]["fn"] += resident_id not in predicted and resident_id in expected
        rows.append({"case_id": case["case_id"], "expected": sorted(expected), "predicted": sorted(predicted), "exact": exact})
    per_resident = {}
    for resident_id, row in counts.items():
        precision_den = row["tp"] + row["fp"]
        recall_den = row["tp"] + row["fn"]
        per_resident[resident_id] = {
            **row,
            "precision": row["tp"] / precision_den if precision_den else None,
            "recall": row["tp"] / recall_den if recall_den else None,
        }
    return {
        "schema": "hermes-mcs.resident-matching-metrics.v1",
        "synthetic": True,
        "posts": totals["posts"],
        "post_exact_match_rate": totals["exact"] / totals["posts"] if totals["posts"] else None,
        "unknown_rate_on_resident_expected": (
            totals["unknown_on_resident_expected"] / totals["resident_expected_posts"]
            if totals["resident_expected_posts"] else None
        ),
        "wrong_resident_assignment_count": totals["wrong_resident_assignment_count"],
        "per_resident": per_resident,
        "rows": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("cases", type=Path)
    parser.add_argument("--candidates", type=Path, help="JSON case_id -> resident_refs; unioned with the rules as the rules+model input")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    data = load_cases(args.cases)
    directory = data["resident_directory"]
    candidates = candidate_refs(args.candidates) if args.candidates else {}

    def resolver(case):
        rule_refs = rule_match(case["body"], directory)
        return rule_refs | candidates.get(case["case_id"], set())

    metrics = evaluate(data, resolver)
    metrics["mode"] = "rules_plus_candidate_file" if args.candidates else "rules_only"
    text = json.dumps(metrics, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if args.output:
        # codeql[py/clear-text-storage-sensitive-data] -- fully synthetic resident-matching metrics only
        args.output.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

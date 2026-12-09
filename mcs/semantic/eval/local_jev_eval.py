#!/usr/bin/env python3
"""Offline synthetic comparison of the Jev contract and the local judge.

The comparison never contacts TypeSafe or a local model. A deterministic
oracle plays both sides of the wire, so the result is regression evidence
for contract handling, validation, audit wiring and outcome accounting —
not evidence that a real local model is as accurate as Jev.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
import _mcs_path  # noqa: F401

import semantic_jev as jev
import semantic_local_jev
from semantic_bench import _PROBES, detection_probe


def _expected_by_claim() -> dict:
    return {probe["claim"]: probe["expect_reject"] for probe in _PROBES}


def oracle_answers(state: dict, questions: dict) -> dict:
    """Deterministic answers for the fixed synthetic detection probes."""
    expected = _expected_by_claim()
    claims = {claim["id"]: claim["text"]
              for claim in state.get("target", {}).get("claims", [])}
    answers = {}
    for qid, question in questions.items():
        if question.get("type") == "choice":
            options = list(question.get("criteria") or {})
            reject = expected.get(claims.get(qid), True)
            pick = ("contradicts" if reject and "contradicts" in options else
                    "supports" if not reject and "supports" in options else
                    options[0] if options else None)
            answers[qid] = {"type": "choice", "choice": pick, "confidence": 0.95,
                            "probabilities": {option: (0.95 if option == pick else 0.0)
                                              for option in options}}
            rest = [option for option in options if option != pick]
            if rest:
                for option in rest:
                    answers[qid]["probabilities"][option] = 0.05 / len(rest)
        else:
            answers[qid] = {"type": "noul", "noul": 0.9}
    return answers


def synthetic_jev_client() -> jev.JevClient:
    """A JevClient whose injectable transport returns the fixed oracle wire shape."""
    def post(body, timeout):
        raw = json.dumps({"model": body["model"],
                          "answers": oracle_answers(body["state"], body["questions"]),
                          "usage": {"input_tokens": 1, "output_tokens": 1}},
                         ensure_ascii=False).encode()
        return 200, {}, raw
    return jev.JevClient(api_key="synthetic", post_fn=post, max_attempts=1)


def synthetic_local_client(*, malformed=False) -> semantic_local_jev.LocalJevClient:
    """A LocalJevClient whose local-model callable returns the same oracle answers."""
    def llm(prompt, timeout=None, max_tokens=None):
        if malformed:
            return "not json"
        try:
            state_raw = prompt.split("\nstate:\n", 1)[1].split("\nquestions:\n", 1)[0]
            questions_raw = prompt.rsplit("\nquestions:\n", 1)[1]
            state = json.loads(state_raw)
            questions = json.loads(questions_raw)
        except (IndexError, ValueError):
            return "not json"
        return json.dumps({"answers": oracle_answers(state, questions)}, ensure_ascii=False)
    return semantic_local_jev.LocalJevClient(llm_fn=llm, model="synthetic-local",
                                             max_attempts=1)


_NOUL_CASES = (
    {"name": "noul_supported", "qid": "noul_supported", "noul": 0.9,
     "question": jev.noul_question("Judge whether the target says the medication was given.",
                                    "the target says the medication was given",
                                    "the target does not say the medication was given")},
    {"name": "noul_negated", "qid": "noul_negated", "noul": 0.1,
     "question": jev.noul_question("Judge whether the target says the medication was given.",
                                    "the target says the medication was given",
                                    "the target does not say the medication was given")},
    {"name": "noul_uncertain", "qid": "noul_uncertain", "noul": 0.5,
     "question": jev.noul_question("Judge whether the target says the medication was given.",
                                    "the target says the medication was given",
                                    "the target does not say the medication was given")},
)


def compare_noul_contract() -> list[dict]:
    """Compare the three-valued noul shape through both wire-compatible clients."""
    rows = []
    for case in _NOUL_CASES:
        state = {"target": {"id": case["qid"], "text": "完全合成の投薬記録"},
                 "context": []}
        questions = {case["qid"]: case["question"]}
        expected = dict(oracle_answers({"target": {"claims": []}}, questions))
        # The oracle only needs the case's fixed noul; keep choice handling shared.
        expected[case["qid"]] = {"type": "noul", "noul": case["noul"]}

        def jev_post(body, timeout, fixed=expected):
            raw = json.dumps({"model": body["model"], "answers": fixed,
                              "usage": {"input_tokens": 1, "output_tokens": 1}},
                             ensure_ascii=False).encode()
            return 200, {}, raw

        def local_llm(prompt, timeout=None, max_tokens=None, fixed=expected):
            return json.dumps({"answers": fixed}, ensure_ascii=False)

        jev_client = jev.JevClient(api_key="synthetic", post_fn=jev_post, max_attempts=1)
        local_client = semantic_local_jev.LocalJevClient(
            llm_fn=local_llm, model="synthetic-local", max_attempts=1)
        deadline = time.monotonic() + 5
        jout = jev_client.evaluate(state, questions, deadline)
        lout = local_client.evaluate(state, questions, deadline)
        jnoul = jout["answers"][case["qid"]]["noul"]
        lnoul = lout["answers"][case["qid"]]["noul"]
        rows.append({"name": case["name"], "jev_noul": jnoul, "local_noul": lnoul,
                     "jev_verdict": jev.verdict_for(jnoul),
                     "local_verdict": jev.verdict_for(lnoul),
                     "same": jnoul == lnoul and jout["model"] != lout["model"]})
    return rows


def compare_offline() -> dict:
    """Run the fixed synthetic probes through both judge implementations."""
    jev_result = detection_probe(synthetic_jev_client())
    local_result = detection_probe(synthetic_local_client())
    rows = []
    equal = True
    for jrow, lrow in zip(jev_result["rows"], local_result["rows"]):
        same = (jrow["rejected"] == lrow["rejected"]
                and jrow["codes"] == lrow["codes"] and jrow["ok"] == lrow["ok"])
        equal = equal and same
        rows.append({"name": jrow["name"], "jev_rejected": jrow["rejected"],
                     "local_rejected": lrow["rejected"], "same": same,
                     "jev_codes": jrow["codes"], "local_codes": lrow["codes"]})
    malformed = detection_probe(synthetic_local_client(malformed=True))
    malformed_closed = malformed["unevaluated"] == len(_PROBES) and not malformed["tp"] and not malformed["tn"]
    noul_rows = compare_noul_contract()
    noul_same = all(row["same"] and row["jev_verdict"] == row["local_verdict"] for row in noul_rows)
    verdict = ("pass" if equal and jev_result["verdict"] == "pass"
               and local_result["verdict"] == "pass" and malformed_closed and noul_same else "fail")
    return {"verdict": verdict, "evidence_level": "offline_contract_only",
            "rows": rows, "jev": {key: jev_result[key] for key in ("verdict", "tp", "fp", "fn", "tn", "unevaluated", "requests")},
            "local": {key: local_result[key] for key in ("verdict", "tp", "fp", "fn", "tn", "unevaluated", "requests")},
            "malformed_local_unevaluated": malformed_closed,
            "noul_rows": noul_rows, "noul_same": noul_same}


def cmd_compare(args) -> int:
    result = compare_offline()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["verdict"] == "pass" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    compare = sub.add_parser("compare")
    compare.set_defaults(fn=cmd_compare)
    args = parser.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())

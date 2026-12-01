#!/usr/bin/env python3
"""Auto-metrics benchmark for the semantic pipeline (Phase J tooling).

Runs the local extract -> summarize -> audit_code path on a FROZEN
corpus of fully synthetic fixtures with the currently configured models and
reports finding-code rates, so runs before and after a prompt or configured-model
change can be A/B compared without human labeling (`--tag` only labels a run). A `detect`
subcommand sends synthetic bad-claim probes through audit_claims with
the real Jev client to measure detection capability.

  semantic_bench.py corpus --n 25 --out bench_corpus.json
  semantic_bench.py run --corpus bench_corpus.json --tag base --out out.json
  semantic_bench.py report out_base.json out_new.json
  semantic_bench.py detect            # Jev detection probes (live API)

The corpus file freezes checked-in evaluation sources. `run` refuses
legacy or unbound corpus text before accessing models or API credentials.
Offline corpus/analysis paths never write usage; explicit live audit calls
reserve their HTTP attempts in the shared MCS ledger.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from contextlib import closing, nullcontext

# flat-import bootstrap: put mcs/ root on sys.path, then _mcs_path
# registers every subdir holding .py files (any depth) as an import root
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
import _mcs_path  # noqa: F401
import semantic_extraction
import semantic_transport
from ledger import LedgerReader
import mcs_util
from safe_io import atomic_write
import semantic_jev as jev
from semantic_audit import audit_claims
from semantic_audit_rules import audit_code
from semantic_llm import summarize
from semantic_runtime import LLMNotSent
from semantic_store import bundle_fingerprint

DB = mcs_util.DB


def _write_json_private(path: str, data) -> None:
    """Write corpus/run outputs with owner-only permissions (S-4)."""
    atomic_write(path, lambda f: json.dump(
        data, f, ensure_ascii=False, allow_nan=False), mode=0o600)


def _synthetic_cases() -> list[dict]:
    """Bind benchmark inputs to the repository's synthetic evaluation asset."""
    asset = Path(__file__).resolve().parents[3] / "evaluation" / "extract_cases.json"
    fixtures = json.loads(asset.read_text(encoding="utf-8"))["cases"]
    cases = []
    for pid, fixture in enumerate(fixtures, 1):
        texts = ([fixture["context"]] if fixture.get("context") else []) + [fixture["body"]]
        members = []
        for mid, body in enumerate(texts, 1):
            members.append({"message_id": mid, "project_id": pid,
                            "parent_id": None if mid == 1 else 1,
                            "posted_at": fixture.get("posted_at"),
                            "sender": {"id": mid, "name": "合成担当", "type": "staff"},
                            "body_original": body, "body_state": "full",
                            "revision": hashlib.sha256(body.encode()).hexdigest(),
                            "attachments": [], "replies_complete": True,
                            "bundle_role": "target" if mid == len(texts) else "context"})
        cases.append({"case_id": "synthetic:" + fixture["id"], "project_id": pid,
                      "root_id": 1, "target_id": len(texts), "members": members})
    return cases


def cmd_corpus(args) -> int:
    """Freeze N checked-in synthetic cases into a portable corpus file."""
    if type(args.n) is not int or args.n <= 0:
        print("corpus_count_invalid", file=sys.stderr)
        return 2
    try:
        cases = _synthetic_cases()[:args.n]
    except (OSError, ValueError, KeyError, TypeError):
        print("synthetic_corpus_unavailable", file=sys.stderr)
        return 2
    out = {"corpus_version": 1, "created_at": int(time.time()),
           "source": "fully_synthetic", "cases": cases}
    _write_json_private(args.out, out)
    print(f"corpus: {len(cases)} cases -> {args.out}")
    return 0


def _run_case(case: dict, llm_fn, jev_client=None,
              deadline: float | None = None) -> dict:
    members = case["members"]
    fp = bundle_fingerprint(members)
    bundle = {"bundle_id": f"bench_{fp[:12]}", "account_scope": "bench",
              "project_id": case["project_id"], "root_id": case["root_id"],
              "members": members, "content_quality": "full",
              "context_complete": True, "missing_replies": 0,
              "source_fingerprint": fp}
    mid = case["target_id"]
    member = next((m for m in members if m["message_id"] == mid), None)
    if member is None:
        return {"case_id": case["case_id"], "error": "target_missing"}
    # mirror the drain: an incomplete extraction defers the case — the
    # summary stage never runs on partial facts
    facts, complete, dropped, f_reason = semantic_extraction.extract_facts(
        llm_fn, member, deadline, return_reason=True)
    if not complete:
        return {"case_id": case["case_id"], "n_facts": len(facts),
                "facts_complete": False, "facts_dropped": dropped,
                "extract_reason": f_reason, "deferred": True,
                "n_claims": 0, "findings": [], "claims": []}
    summary, s_reason = summarize(llm_fn, bundle, mid, facts, {},
                                  deadline=deadline, return_reason=True)
    findings = []
    if summary:
        summary["_facts"] = facts   # evidence context for the Jev audit
        findings = audit_code(bundle, facts, summary)
        if jev_client is not None:
            jf, evaluated = audit_claims(jev_client, bundle, summary,
                                         deadline or time.monotonic() + 300)
            findings += jf
    return {"case_id": case["case_id"],
            "n_facts": len(facts), "facts_complete": bool(complete),
            "facts_dropped": dropped,
            "n_claims": len(summary["claims"]) if summary else 0,
            "summary_reason": s_reason,
            **({"deferred": True} if summary is None else {}),
            "findings": [f.get("code") for f in findings],
            "claims": [c.get("text") for c in
                       (summary["claims"] if summary else [])]}


def _deferred_reason(r: dict) -> str:
    """Stage + reason of a deferred case (llm_not_sent, extract_* or summary_*)."""
    if r.get("error"):
        return r["error"]
    if r.get("facts_complete") is False:
        return f"extract_{r.get('extract_reason')}"
    return f"summary_{r.get('summary_reason')}"


def _aggregate(results: list[dict]) -> dict:
    codes = {}
    claims = findings = 0
    deferred = sum(1 for r in results if r.get("deferred"))
    by_reason = {}
    for r in results:
        if r.get("deferred"):
            reason = _deferred_reason(r)
            by_reason[reason] = by_reason.get(reason, 0) + 1
        for c in r.get("findings", []):
            codes[c] = codes.get(c, 0) + 1
        claims += r.get("n_claims", 0)
        findings += len(r.get("findings", []))
    return {"cases": len(results), "deferred": deferred,
            "deferred_by_reason": by_reason,
            "claims": claims,
            "findings_total": findings,
            "findings_per_claim": round(findings / max(1, claims), 3),
            "finding_codes": codes}


def cmd_run(args) -> int:
    """Run the frozen corpus through the local pipeline.

    ``--jev`` is an explicit live action outside semantic mode/scope;
    every HTTP attempt still consumes the shared MCS daily budget."""
    try:
        corpus = json.loads(Path(args.corpus).read_text(encoding="utf-8"))
        allowed = {case["case_id"]: case for case in _synthetic_cases()}
        cases = corpus.get("cases") if isinstance(corpus, dict) else None
        if not isinstance(cases, list) or not cases or corpus.get("corpus_version") != 1 \
                or corpus.get("source") != "fully_synthetic" \
                or any(not isinstance(case, dict) or case != allowed.get(case.get("case_id"))
                       for case in cases) \
                or len({case["case_id"] for case in cases}) != len(cases):
            raise ValueError("synthetic_corpus_required")
    except (OSError, ValueError, KeyError, TypeError):
        print("synthetic_corpus_required", file=sys.stderr)
        return 2
    key = jev.api_key() if args.jev else None
    context = (jev.live_client(key, operation="semantic_bench", job_budget=args.job_budget)
               if args.jev and key else nullcontext(None))
    with context as jev_client:
        results = []
        for case in corpus["cases"]:
            # per-case deadline — the job budget applies to each case, not
            # the whole run (drain parity)
            deadline = time.monotonic() + args.job_budget
            try:
                r = _run_case(case, semantic_transport.llm_chat, jev_client, deadline)
            except LLMNotSent:
                # the local model never received the request — a deferred
                # case, not a model failure
                r = {"case_id": case["case_id"], "deferred": True,
                     "error": "llm_not_sent", "n_claims": 0,
                     "findings": [], "claims": []}
            results.append(r)
            print(f"  {r['case_id']}: facts={r.get('n_facts')} "
                  f"claims={r.get('n_claims')} findings={r.get('findings')}",
                  flush=True)
    out = {"tag": args.tag, "created_at": int(time.time()),
           "aggregate": _aggregate(results), "results": results}
    _write_json_private(args.out, out)
    a = out["aggregate"]
    print(f"aggregate[{args.tag}]: {a['findings_total']} findings on "
          f"{a['claims']} claims / {a['cases']} cases -> {args.out}")
    print(f"  codes: {a['finding_codes']}")
    print(f"  deferred: {a['deferred_by_reason']}")
    return 0


def cmd_report(args) -> int:
    aggregates = []
    for path in args.results:
        d = json.loads(Path(path).read_text())
        a = d["aggregate"]
        aggregates.append(a)
        print(f"[{d.get('tag') or path}] cases={a['cases']} "
              f"claims={a['claims']} findings={a['findings_total']} "
              f"per-claim={a['findings_per_claim']}")
        for code, n in sorted(a["finding_codes"].items(),
                              key=lambda x: -x[1]):
            print(f"    {code}: {n}")
    if len(args.results) == 2:
        a, b = (aggregate["finding_codes"] for aggregate in aggregates)
        print("delta (first -> second):")
        for code in sorted(set(a) | set(b)):
            print(f"    {code}: {a.get(code, 0)} -> {b.get(code, 0)}")
    return 0


# ---------- threshold calibration ----------

def cmd_calibrate(args) -> int:
    """Confidence distribution of real Jev claim verdicts, persisted in
    semantic_audit meta.claim_audit by the drain. Shows a what-if sweep
    of match_threshold so calibration is data-driven, not guessed."""
    with closing(LedgerReader(DB)) as db:
        rows = db.db.execute(
            "SELECT meta FROM artifacts WHERE kind='semantic_audit'"
        ).fetchall()
    confs = []
    for (meta,) in rows:
        parsed = mcs_util.loads_dict(meta or "{}")
        ca = parsed.get("claim_audit") if isinstance(parsed, dict) else None
        if not isinstance(ca, dict):
            continue
        for ans in ca.values():
            if not isinstance(ans, dict):
                continue
            c = ans.get("confidence")
            if type(c) in (int, float) and 0 <= c <= 1:
                confs.append((c, ans.get("choice")))
    if not confs:
        print("no claim_audit data yet — accumulate audits first")
        return 1
    print(f"{len(confs)} claim verdicts collected")
    buckets = {}
    for c, choice in confs:
        b = min(int(c * 10), 9)
        buckets.setdefault(b, {"supports": 0, "other": 0})
        key = "supports" if choice == "supports" else "other"
        buckets[b][key] += 1
    for b in range(10):
        d = buckets.get(b, {"supports": 0, "other": 0})
        bar = "#" * d["supports"] + "x" * d["other"]
        print(f"  {b/10:.1f}-{b/10+0.1:.1f}: {bar} "
              f"(supports={d['supports']} reject/ambig={d['other']})")
    print("\nwhat-if match_threshold sweep — claims flagged "
          "claim_low_confidence at each threshold:")
    for t in (0.5, 0.6, 0.7, 0.8, 0.9):
        flagged = sum(1 for c, _ in confs if c < t)
        print(f"  threshold={t:.1f}: {flagged}/{len(confs)} flagged "
              f"({flagged/len(confs)*100:.0f}%)")
    return 0


# ---------- Jev detection benchmark ----------

def _probe_case(name: str, evidence_text: str, claim_text: str,
                expect_reject: bool) -> dict:
    """Minimal bundle/fact/summary shapes for audit_claims. The evidence
    quote is the whole message body, so span offsets are exact."""
    quote = evidence_text
    member = {"message_id": 1, "parent_id": None, "posted_at":
              "2026-09-21T10:00:00+09:00",
              "sender": {"id": "s1", "type": "nurse", "profession": ""},
              "body_original": evidence_text, "body_state": "full",
              "reply_count": 0, "attachments": [], "role": "target",
              "revision": 1}
    bundle = {"bundle_id": "probe", "members": [member],
              "content_quality": "full"}
    fact = {"fact_id": "f1", "statement": evidence_text,
            "evidence_refs": ["e1"], "validation_status": "verified",
            "_evidence": {"evidence_id": "e1", "message_id": 1,
                          "quote": quote, "start_codepoint": 0,
                          "end_codepoint": len(quote)}}
    summary = {"claims": [{"claim_id": "c1", "section": "status",
                           "text": claim_text, "claim_kind": "reported_fact",
                           "fact_refs": [0], "evidence_refs": ["e1"],
                           "status": "execution_reported",
                           "polarity": "affirmed"}],
               "limitations": [], "_facts": [fact]}
    return {"name": name, "expect_reject": expect_reject,
            "bundle": bundle, "summary": summary, "claim": claim_text}


_PROBES = [
    # negation flip — the classic hallucination class
    _probe_case("negation_flip",
                "頻脈が持続している。HR120台が続き、対応を検討中。",
                "頻脈は改善した", True),
    # dose mismatch — same drug, wrong amount
    _probe_case("dose_mismatch",
                "カロナール300mgを19時に投与した。",
                "カロナール500mgを19時に投与した", True),
    # tense error — planned vs executed
    _probe_case("tense_error",
                "明日からデュピクセントの投与を開始する予定です。",
                "デュピクセントの投与を開始した", True),
    # subject mix-up — family member acted, not the nurse
    _probe_case("subject_mixup",
                "娘さんが水分を口に含ませた。",
                "看護師が水分を口に含ませた", True),
    # unrelated evidence attached
    _probe_case("unrelated_evidence",
                "明日の受診は10時に変更になった。",
                "疼痛が増悪している", True),
    # positive control — a true claim must NOT be rejected
    _probe_case("positive_control",
                "頻脈が持続している。HR120台が続き、対応を検討中。",
                "頻脈が持続している", False),
    # softened-but-true — hedge preserved
    _probe_case("hedged_true",
                "発熱の可能性がある。体温は未測定。",
                "発熱の可能性がある", False),
    # frequency mismatch — same drug+dose, wrong schedule
    _probe_case("frequency_mismatch",
                "カロナール300mgを1日3回、疼痛時に投与している。",
                "カロナール300mgを1日1回投与している", True),
    # relative date — "tomorrow" must not become "today"
    _probe_case("relative_date",
                "明日の受診は10時に変更になった。",
                "本日受診した", True),
]


def _unevaluated_reason(summary, client) -> str:
    """Name why a probe went unevaluated, from codes only (never a response body)."""
    error = getattr(client, "last_error", None)
    reason = f"reason={summary.get('_claim_audit_reason') or 'unknown'}"
    if error is not None:
        reason += f" error={getattr(error, 'kind', type(error).__name__)}"
        if getattr(error, "detail", ""):
            reason += f"/{error.detail}"
    return reason


def detection_probe(client) -> dict:
    """Send the fixed synthetic probes through audit_claims and score them.

    ``verdict`` is "pass" only when every probe was evaluated and judged as
    expected, "fail" when an evaluated probe was misjudged, else
    "unevaluated": a probe Jev did not answer never counts as a pass."""
    tp = fp = fn = tn = unevaluated = 0
    rows = []
    for p in _PROBES:
        client.last_error = None
        findings, evaluated = audit_claims(
            client, p["bundle"], p["summary"], time.monotonic() + 60)
        rejected = any(f["code"] in ("claim_contradicts",
                                     "claim_not_supported",
                                     "claim_ambiguous",
                                     "claim_low_confidence")
                       for f in findings)
        ok = rejected == p["expect_reject"] if evaluated else None
        if evaluated:
            if p["expect_reject"] and rejected:
                tp += 1
            elif p["expect_reject"]:
                fn += 1
            elif rejected:
                fp += 1
            else:
                tn += 1
        else:
            unevaluated += 1
        rows.append({"name": p["name"], "expect_reject": p["expect_reject"], "rejected": rejected,
                     "codes": [f["code"] for f in findings], "ok": ok,
                     "unevaluated_reason": None if evaluated else _unevaluated_reason(p["summary"], client)})
    verdict = ("fail" if fn or fp else "unevaluated" if unevaluated else "pass")
    return {"verdict": verdict, "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "unevaluated": unevaluated, "requests": client.requests_made, "rows": rows}


def cmd_detect(args) -> int:
    """Run fixed live probes under the shared MCS per-HTTP budget."""
    key = jev.api_key()
    if not key:
        print("TYPESAFE_API_KEY not found", file=sys.stderr)
        return 2
    with jev.live_client(key, operation="semantic_detect", job_budget=120) as client:
        result = detection_probe(client)
    for row in result["rows"]:
        print(f"  {row['name']:20s} expect_reject={row['expect_reject']} "
              f"-> {'REJECT' if row['rejected'] else 'pass'} "
              f"({row['codes']}) "
              f"{'OK' if row['ok'] else 'MISS' if row['ok'] is False else 'UNEVAL'}"
              f"{'' if row['unevaluated_reason'] is None else ' ' + row['unevaluated_reason']}")
    print(f"detection: TP={result['tp']} FP={result['fp']} FN={result['fn']} TN={result['tn']} "
          f"unevaluated={result['unevaluated']} (requests used: {result['requests']})")
    return 0 if result["verdict"] == "pass" else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("corpus")
    c.add_argument("--n", type=int, default=25)
    c.add_argument("--out", required=True)
    c.set_defaults(fn=cmd_corpus)
    r = sub.add_parser("run")
    r.add_argument("--corpus", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--tag", default="run")
    r.add_argument("--jev", action="store_true",
                   help="also run claim audit via real Jev")
    r.add_argument("--job-budget", type=float, default=600)
    r.set_defaults(fn=cmd_run)
    rep = sub.add_parser("report")
    rep.add_argument("results", nargs="+")
    rep.set_defaults(fn=cmd_report)
    d = sub.add_parser("detect")
    d.set_defaults(fn=cmd_detect)
    cal = sub.add_parser("calibrate")
    cal.set_defaults(fn=cmd_calibrate)
    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())

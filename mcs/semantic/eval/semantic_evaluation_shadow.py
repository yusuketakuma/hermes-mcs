"""合成ケースだけを正規の経路（抽出・関係・監査・修復・描画）に通す影実行を行う。"""
from __future__ import annotations

from semantic_evaluation_records import case_messages, eval_member


# ---------------------------------------------------------------------
# Synthetic shadow end-to-end driver (T16)
#
# Runs the whole canonical path per case — extraction, relation
# reconciliation, bidirectional audit, one targeted repair, mandatory
# rendering — with the same entry points the drain uses, so a bench
# run exercises real control flow.  Each stage is reported
# independently; unevaluated or failed stages stay visible.
# ---------------------------------------------------------------------


def run_shadow_e2e(cases: list, llm_fn, jev_client,
                   *, source: str, deadline_s: float = 300,
                   chunk_size: int = 3000) -> dict:
    """Per-case shadow run of the canonical pipeline.

    ``cases`` entries use the bench corpus shape (``messages`` or a
    single ``body``).  Returns a stage-indexed report; ``complete``
    counts cases whose audit reached PASS (after at most one repair).
    ``source`` is the caller's explicit provenance of the cases: only
    "synthetic" input reaches the model; anything else is reported as
    not evaluated, never passed."""
    import time
    import semantic_audit
    import semantic_extraction
    import semantic_relations
    import semantic_render

    if source != "synthetic":
        # Unconfirmed provenance never reaches the model or counts as passed.
        return {"schema_version": "shadow-e2e-v1", "source": "unconfirmed",
                "cases": len(cases), "complete": 0,
                "per_case": [{"id": str(case.get("id", "case")) if isinstance(case, dict) else "case",
                              "facts": 0, "passed": False, "reason": "source_unconfirmed",
                              "stages": dict.fromkeys(("extract", "relations", "audit", "repair", "render"),
                                                      "not_evaluated")} for case in cases]}
    deadline = time.monotonic() + deadline_s
    per_case = []
    complete = 0
    for case in cases:
        cid = str(case.get("id", "case"))
        messages = case_messages(case, cid)
        active_facts = []
        stages = {"extract": "ok", "relations": "ok", "audit": None,
                  "repair": "skipped", "render": "ok"}
        case_doc_facts = 0
        all_audits_passed = True
        all_renders_complete = True
        for msg in messages:
            member = eval_member(case, msg, cid)
            try:
                result = semantic_extraction.extract_facts_v2(
                    llm_fn, member, deadline, jev_client=jev_client,
                    chunk_size=chunk_size)
            except Exception as error:
                stages["extract"] = f"error:{type(error).__name__}"
                break
            doc = result["doc"]
            if not result["extraction_complete"]:
                stages["extract"] = "incomplete"
            try:
                rels = semantic_relations.reconcile_facts(
                    active_facts, doc["facts"], deadline=deadline)
                doc["relations"] = rels["relations"]
                if rels.get("pairs_skipped"):
                    stages["relations"] = "incomplete"
            except Exception as error:
                stages["relations"] = f"error:{type(error).__name__}"
            audit = _terminal_audit(semantic_audit.audit_facts_v2(
                jev_client, doc, member["body_original"], deadline))
            audit_status = audit["status"]
            if audit["evaluated"] and audit["status"] != "PASS":
                rejected = {f["fact"]: f["code"]
                            for f in audit["findings"] if f.get("fact")}
                if rejected:
                    try:
                        repair = semantic_extraction.repair_facts_v2(
                            llm_fn, member, doc, rejected, deadline,
                            chunk_size=chunk_size)
                    except Exception as error:
                        stages["repair"] = f"error:{type(error).__name__}"
                        repair = {"repaired": False}
                    else:
                        stages["repair"] = ("repaired"
                                            if repair["repaired"]
                                            else "failed")
                    if repair["repaired"]:
                        doc = repair["doc"]
                        try:
                            rels = semantic_relations.reconcile_facts(
                                active_facts, doc["facts"], deadline=deadline)
                            doc["relations"] = rels["relations"]
                            if rels.get("pairs_skipped"):
                                stages["relations"] = "incomplete"
                        except Exception as error:
                            stages["relations"] = f"error:{type(error).__name__}"
                        audit = _terminal_audit(semantic_audit.audit_facts_v2(
                            jev_client, doc, member["body_original"],
                            deadline))
                        audit_status = f"{audit['status']} (post-repair)"
            all_audits_passed &= audit["evaluated"] and audit["status"] == "PASS"
            # Preserve the first failing message's audit in a thread report.
            if stages["audit"] is None or stages["audit"].startswith("PASS"):
                stages["audit"] = audit_status
            active_facts.extend(doc["facts"])
            case_doc_facts += len(doc["facts"])
            mandatory = semantic_render.mandatory_render(doc)
            all_renders_complete &= mandatory["complete"]
            stages["render"] = (f"{len(mandatory['facts'])}facts/"
                                f"{len(mandatory['limitations'])}lims"
                                if all_renders_complete else "incomplete")
        passed = stages["extract"] == "ok" \
            and stages["relations"] == "ok" and all_audits_passed \
            and all_renders_complete \
            and isinstance(stages["audit"], str) \
            and stages["audit"].startswith("PASS")
        if passed:
            complete += 1
        per_case.append({"id": cid, "facts": case_doc_facts,
                         "passed": passed, "stages": stages,
                         "reason": None if passed else _shadow_reason(
                             stages, all_audits_passed, all_renders_complete)})
    return {"schema_version": "shadow-e2e-v1", "source": "synthetic",
            "cases": len(per_case), "complete": complete,
            "per_case": per_case}


_AUDIT_STATUSES = frozenset({"PASS", "NEEDS_REVIEW", "INCOMPLETE"})  # audit_facts_v2 terminals


def _terminal_audit(audit) -> dict:
    """An audit without a known terminal status is reported, never a PASS."""
    if (not isinstance(audit, dict) or not isinstance(audit.get("status"), str)
            or audit["status"] not in _AUDIT_STATUSES
            or type(audit.get("evaluated")) is not bool):
        return {"status": "STATUS_MISSING", "evaluated": False, "findings": []}
    return audit


def _shadow_reason(stages: dict, audits_passed: bool, renders_complete: bool) -> str:
    """The first stage that kept a shadow case from passing, as a code."""
    if stages["extract"] != "ok":
        return "extract_" + stages["extract"].split(":")[0]
    if stages["relations"] != "ok":
        return "relations_" + stages["relations"].split(":")[0]
    if not isinstance(stages["audit"], str) or stages["audit"].startswith("STATUS_MISSING"):
        return "audit_status_missing"
    if not audits_passed or not stages["audit"].startswith("PASS"):
        return "audit_not_pass"
    return "render_incomplete" if not renders_complete else "unknown"

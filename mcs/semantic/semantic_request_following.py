"""修復済みの事実文書から依頼追従の候補を作り、v4 の段受領として記録する。"""
from __future__ import annotations

import hashlib

import semantic_facts
import semantic_store
from semantic_publication import record_stage


def stage_request_following(ledger, bundle, doc, *, policy):
    """Persist a current-source candidate; never publish, change Loop IDs or mint grants."""
    import semantic_facts as sf
    from semantic_projection import project_v2_doc_legacy, project_v2_facts

    clean = sf.validate_facts_doc(doc)
    current = semantic_store.thread_bundle(ledger.db, bundle["project_id"], bundle["root_id"])
    if current is None or current["source_fingerprint"] != bundle["source_fingerprint"]:
        raise sf.ContractError("request_following_source_stale")
    source = clean["source"]
    member = next((m for m in current["members"]
                   if str(m["message_id"]) == source["message_id"]), None)
    if member is None or member["body_state"] == "deleted" \
            or source["revision"] != member["revision"] \
            or source["source_fingerprint"] != current["source_fingerprint"] \
            or source["content_quality"] != (
                "full" if member["body_state"] == "full" else "partial") \
            or source["body_codepoints"] != len(member["body_original"]) \
            or source["content_hash"] != hashlib.sha256(
                member["body_original"].encode("utf-8")).hexdigest():
        raise sf.ContractError("request_following_source_mismatch")
    if any(member["body_original"][e["start"]:e["end"]] != e["quote"]
           for e in clean["evidence"]):
        raise sf.ContractError("request_following_evidence_mismatch")
    if not isinstance(policy, str) or not policy.strip():
        raise sf.ContractError("request_following_policy_required")
    candidate = {
        "source": clean["source"], "source_doc_hash": semantic_facts.doc_hash(doc),
        "doc_hash": semantic_facts.doc_hash(clean),
        "projection": project_v2_doc_legacy(clean, request_details=True),
        "loop_facts": project_v2_facts(clean, request_details=True),
        "evidence": clean["evidence"],
        "promotion_ready": False,
        "required_promotion_gates": [
            "request_detail_audit", "loop_identity_owner_decision",
            "extraction_generation_owner_decision", "human_200_g6", "calibration"],
    }
    record_stage(ledger, current["project_id"], member["message_id"], current["source_fingerprint"],
                 policy, "request_following_candidate", "PENDING", candidate=candidate)
    return candidate


def extract_request_following(llm_fn, ledger, bundle, message_id, *, policy,
                              deadline=None, chunk_size=3000, retry_coverage=False):
    """Extract into a separate candidate generation and source-bound PENDING staging."""
    import semantic_facts as sf
    from semantic_extraction import extract_facts_v2

    if not isinstance(policy, str) or not policy.strip():
        raise sf.ContractError("request_following_policy_required")
    current = semantic_store.thread_bundle(ledger.db, bundle["project_id"], bundle["root_id"])
    if current is None or current["source_fingerprint"] != bundle["source_fingerprint"]:
        raise sf.ContractError("request_following_source_stale")
    member = next((m for m in current["members"] if m["message_id"] == message_id), None)
    if member is None or member["body_state"] == "deleted":
        raise sf.ContractError("request_following_source_mismatch")
    result = extract_facts_v2(
        llm_fn, member, deadline, ledger=ledger, project_id=current["project_id"],
        source_fingerprint=current["source_fingerprint"], chunk_size=chunk_size,
        retry_coverage=retry_coverage, request_following=True)
    candidate = (stage_request_following(ledger, current, result["doc"], policy=policy)
                 if result["extraction_complete"] else None)
    record_stage(
        ledger, current["project_id"], member["message_id"], current["source_fingerprint"],
        policy, "request_following_extraction", "PENDING",
        generation=result["generation"], extraction_complete=result["extraction_complete"],
        doc_hash=semantic_facts.doc_hash(result["doc"]))
    return {"extraction": result, "candidate": candidate}

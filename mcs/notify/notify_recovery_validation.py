"""Human command validation for notification part recovery."""
from __future__ import annotations

import notify_transport_settle
from mcs_util import canonical, valid_uuid
from notify_card_resolve import _RESOLVE_RESULTS
from notify_recovery_guidance import _DEPENDENCY_PROOF, PREFLIGHT_PROOF
from notify_scope import SUPPORTED_TRANSPORTS, scope_fields


def validate_card_part_resolve(req) -> str | None:
    """Validate human approval of one sealed part recovery."""
    from mcs_util import valid_text
    from mcs_util import valid_hash
    if not isinstance(req, dict):
        return "bad_command"
    transport = req.get("transport")
    if transport not in SUPPORTED_TRANSPORTS:
        return "bad_transport"
    allowed = {"version", "cmd", "command_id", "actor", "human_confirmed", "reason",
               "delivery_id", "attempt_id", "part_id", "manifest_sha256", "payload_sha256",
               "expected_state", "result", "remote_id", "evidence", "transport", "related_plans",
               "prior_remote_id"} | set(scope_fields(transport))
    if req.keys() - allowed:
        return "unknown_field"
    if type(req.get("version")) is not int or req["version"] != 1 or req.get("cmd") != "ops.card_part_resolve":
        return "bad_version"
    if not valid_uuid(req.get("command_id")) or not valid_uuid(req.get("delivery_id")):
        return "bad_command_identity"
    if req.get("human_confirmed") is not True:
        return "human_confirmation_required"
    for key, limit in (("actor", 120), ("reason", 2000), ("attempt_id", 120), ("part_id", 64)):
        if not valid_text(req.get(key), limit):
            return "bad_" + key
    for key in scope_fields(transport):
        if not valid_text(req.get(key), 200):
            return "bad_" + key
    if not valid_hash(req.get("manifest_sha256")) or (
            req.get("payload_sha256") is not None
            and not valid_hash(req["payload_sha256"])):
        return "bad_hash"
    if req.get("expected_state") not in ("unknown", "not_sent", "pending") or req.get("result") not in _RESOLVE_RESULTS:
        return "bad_resolution"
    evidence = req.get("evidence")
    if not isinstance(evidence, dict) or evidence.keys() - {"method", "ref", "worker_stopped", "proof", "duplicate_risk_accepted", "files"}:
        return "bad_evidence"
    if not valid_text(evidence.get("method"), 200) or not valid_text(evidence.get("ref"), 500):
        return "bad_evidence"
    if evidence.get("worker_stopped") is not True:
        return "worker_not_proven_stopped"
    if "files" in evidence and (transport != "discord" or req.get("result") != "mark_delivered"
            or notify_transport_settle.files_echo_error({"transport": transport, "files": evidence["files"]})):
        return "bad_evidence"

    if req["expected_state"] == "not_sent":
        if (transport != "slack" or req["part_id"] != "file_group" or req["result"] != "mark_not_sent"
                or evidence.get("proof") != _DEPENDENCY_PROOF or "remote_id" in req or "related_plans" in req):
            return "bad_dependency_resolution"
        return None
    if req["expected_state"] == "pending":
        if transport != "slack" or req["part_id"] != "file_group" or "related_plans" in req:
            return "bad_pending_resolution"
        if req["result"] == "mark_delivered":
            if "proof" in evidence:
                return "bad_pending_resolution"
            # observed posted: the exact card id and file set are re-checked at apply
            return None if valid_text(req.get("remote_id"), 64) else "remote_id_required"
        if evidence.get("proof") not in ("no_journal_started", "remote_absent") or "remote_id" in req:
            return "bad_pending_resolution"
        return None
    if "related_plans" in req:
        if (transport != "slack" or req["result"] != "mark_not_sent"
                or evidence.get("proof") != PREFLIGHT_PROOF):
            return "bad_related_resolution"
        from mcs_requests import MAX_COMMAND_BYTES
        from notify_parts import MAX_PARTS
        related = req["related_plans"]
        if not isinstance(related, list) or not 0 < len(related) < MAX_PARTS:
            return "bad_related_plans"
        if len(canonical(req)) > MAX_COMMAND_BYTES:
            return "command_too_large"
        keys = {"version", "cmd", "transport", "delivery_id", "part_id", "attempt_id",
                "manifest_sha256", "payload_sha256", "expected_state",
                "prior_remote_id"} | set(scope_fields(transport))
        seen = {req["part_id"]}
        base = {key: value for key, value in req.items() if key != "related_plans"}
        for plan in related:
            if not isinstance(plan, dict) or plan.keys() != keys:
                return "bad_related_plan"
            if any(plan[key] != req[key] for key in keys - {"part_id", "attempt_id", "payload_sha256", "prior_remote_id"}):
                return "related_plan_scope_mismatch"
            error = validate_card_part_resolve({**base, **plan})
            if error:
                return error
            if plan["part_id"] in seen:
                return "duplicate_related_part"
            seen.add(plan["part_id"])
    if evidence.get("proof") == PREFLIGHT_PROOF:
        if transport != "slack" or req["result"] != "mark_not_sent" or "remote_id" in req:
            return "bad_preflight_resolution"
        return None
    if req["result"] == "mark_delivered":
        if not valid_text(req.get("remote_id"), 64):
            return "remote_id_required"
    elif evidence.get("proof") not in ("no_journal_started", "api_rejected", "remote_absent"):
        return "bad_proof"
    elif transport == "lineworks" and evidence.get("proof") == "remote_absent" and evidence.get("duplicate_risk_accepted") is not True:
        return "duplicate_risk_acknowledgement_required"
    if (evidence.get("proof") == "remote_absent"
            and isinstance(req.get("prior_remote_id"), str) and req["prior_remote_id"]):
        # the sealed spec still references an earlier remote post/file —
        # absence of this attempt's target says nothing about that prior,
        # so remote_absent can never settle the part on its own
        return "remote_absent_prior_present"
    return None

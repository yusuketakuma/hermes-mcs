"""保留された通知パートの理由コードと復旧手順の案内を求める。"""
from __future__ import annotations

import notify_cards as cards
from notify_scope import SUPPORTED_TRANSPORTS, RESTORE_BEYOND_JOURNAL_HORIZON as BEYOND_HORIZON, RESTORE_UNRESOLVABLE_PART_REASONS


PREFLIGHT_PROOF = "local_preflight_rejected"


PREFLIGHT_ERRORS = ("edit_target_unverified", "edit_history_unverified")


_DEPENDENCY_PROOF = "dependency_rejected"


_DEPENDENCY_ERROR = "stage_receipt_missing"


# every fixed reason a producer stores on a held or unknown part; others count as 'unknown'
# the hold reconcile gives a granted/unknown attempt row the journal never saw
# in a restore past the journal horizon: its journal rows may be compacted away
UNKNOWN_ATTEMPT_BEYOND_HORIZON = "unknown_attempt:beyond_horizon"


PART_HOLD_REASONS = ("part_budget_exceeded", "thread_cleanup_budget_exceeded",
                     "blank_part_unrepresentable", "attachment_upload_identity_unverified", "card_revoked",
                     *PREFLIGHT_ERRORS, _DEPENDENCY_ERROR,
                     "timeouterror", "connectionerror", "worker_crash", "journal_incomplete",
                     "edit_reference_missing", "edit_file_size_mismatch", "edit_file_unverified",
                     "file_target_unverified", "part_owner_ambiguous", "msg_too_long",
                     "body_part_wire_too_long", "attachment_unavailable", "attachment_mismatch",
                     "file_group_unverified", "file_group_missing", "file_group_duplicate",
                     "message_mismatch", "missing_remote_id",
                     "edit_response_unverified", "edit_result_unknown", "edit_thread_unverified",
                     "card_target_missing", "body_part_missing",
                     "thread_root_missing", "thread_scope_mismatch", "thread_capability_blocked",
                     "workspace_unverified", "sdk_capability_missing", "retry_policy_unknown",
                     "prefetch_failed", "unsupported_part", "slack_attachment_incomplete",
                     "scope_mismatch", "no_target", "bad_render", "bad_slack_response",
                     "channel_external_shared",
                     "operator_part_resolve", BEYOND_HORIZON,
                     *RESTORE_UNRESOLVABLE_PART_REASONS)


# non-card part kinds an operator recovery command can name
RECOVERY_PART_KINDS = ("thread", "body_part", "attachment_part", "file_group")


def fixed_error_code(error_code) -> str:
    """Map a stored part error code onto the fixed reporting vocabulary."""
    if error_code is None:
        return "not_recorded"
    return error_code if error_code in PART_HOLD_REASONS else "unknown"


def preflight_proof_applies(transport, kind, error_code) -> bool:
    """True when a Slack attachment edit pre-check refusal may name local_preflight_rejected."""
    return transport == "slack" and kind == "attachment_part" and error_code in PREFLIGHT_ERRORS


def recovery_guidance(kind, transport, error_code, attempt_id) -> dict:
    """Describe existing recovery requirements without creating an approval payload."""
    code = fixed_error_code(error_code)
    card = kind == "card"
    available = (transport in SUPPORTED_TRANSPORTS and kind in ("card", *RECOVERY_PART_KINDS)
                 and (kind != "file_group" or transport in ("slack", "discord"))
                 and isinstance(attempt_id, str) and bool(attempt_id.strip()))
    not_sent = {"worker_stopped": True,
                "proof_any_of": ["no_journal_started", "api_rejected", "remote_absent"],
                "journal_must_not_contradict": True}
    if transport == "lineworks":
        not_sent["remote_absent_requires_duplicate_risk_accepted"] = not card
        not_sent["remote_absence_is_not_delivery_proof"] = True
    if not card and transport == "slack" and code in PREFLIGHT_ERRORS:
        not_sent["conditional_proof"] = PREFLIGHT_PROOF
        not_sent["conditional_proof_requires_current_sealed_preflight"] = True
    if kind == "file_group" and transport == "slack" and code == _DEPENDENCY_ERROR:
        not_sent["proof_any_of"] = [_DEPENDENCY_PROOF]
    if not card and code == BEYOND_HORIZON:
        not_sent["proof_any_of"] = ["api_rejected", "remote_absent"]
    out = {"error_code": code, "available": available,
           "reason": None if available else "attempt_or_transport_unverified",
           "command": "ops.card_resolve" if card else "ops.card_part_resolve",
           "preview": None if card else "card_part_plan",
           "next_action": "inspect_remote_and_journal" if available else "inspect_worker_journal",
           "requirements": {"human_confirmation": True, "actor": True, "reason": True,
                            "evidence_fields": ["method", "ref"],
                            "worker_stopped_for_all_results": not card,
                            "mark_delivered": {"remote_identity": "message_id" if card else
                                               "card_message_id_and_exact_file_set" if kind == "file_group" else "remote_id"},
                            "mark_not_sent": not_sent},
           "final_scope_and_journal_validation_required": True,
           "automatic_resend": False}
    if code == "channel_external_shared":
        out["next_action"] = "remove_external_share_and_restart_gateway"
        out["resume"] = "Slack Connect / 外部共有を解除し、gateway を再起動してください。チャンネル種別は bind 時にだけ再判定されるため、再起動なしでは送信は再開しません。standalone の文字通知では共有解除後の再試行で再判定しますが、拒否が約1日続くと再試行を止めて保留になり、個別の配送確認と復旧方針の判断が必要です。"
    return out


def part_hold_report(ledger) -> dict:
    """Dry-run counts of held/unknown parts by fixed reason and of specs GC keeps; reads only.

    Every fixed reason is present (0 is observed, not missing); a NULL code
    is 'not_recorded' and any other code 'unknown'. ``resolvable`` counts
    unknown parts carrying an attempt id — a planning hint, not a
    guarantee: card_part_resolve_plan stays authoritative (it can still
    reject, e.g. an unverified Discord group identity), and the
    dependency-rejected ``not_sent`` file_groups it also plans are not
    counted here. The caller bounds time."""
    db = cards.connection(ledger)
    marks = ",".join("?" * len(PART_HOLD_REASONS))
    by_state = {state: dict.fromkeys((*PART_HOLD_REASONS, "not_recorded", "unknown"), 0)
                for state in ("held", "unknown", "pending")}
    resolvable = 0
    for row in db.execute(
            f"SELECT state, CASE WHEN error_code IN ({marks}) THEN error_code "
            "WHEN error_code IS NULL THEN 'not_recorded' ELSE 'unknown' END, COUNT(*), "
            "SUM(state='unknown' AND attempt_id IS NOT NULL AND attempt_id!='') "
            "FROM notification_render_parts WHERE kind!='card' AND state IN ('held','unknown') "
            "GROUP BY 1,2", PART_HOLD_REASONS):
        by_state[row[0]][row[1]] += row[2]
        resolvable += row[3]
    # a pending Slack file_group a restore beyond the journal horizon flagged
    by_state["pending"][BEYOND_HORIZON] = db.execute(
        "SELECT COUNT(*) FROM notification_render_parts WHERE kind='file_group' "
        "AND state='pending' AND attempt_id IS NULL AND error_code=?", (BEYOND_HORIZON,)).fetchone()[0]
    stored_json = db.execute(
        "SELECT COUNT(*) FROM notification_renders WHERE spec_json IS NOT NULL").fetchone()[0]
    published_files = db.execute(
        "SELECT COUNT(*) FROM notification_renders WHERE spec_published=1").fetchone()[0]
    kept_for_edit_check = db.execute(
        "SELECT COUNT(*) FROM notification_renders r WHERE r.spec_published=1 "
        "AND EXISTS(SELECT 1 FROM notification_render_parts p WHERE p.delivery_id=r.delivery_id "
        "AND r.transport='slack' AND p.kind='attachment_part' AND p.state='unknown' "
        f"AND p.error_code IN ({','.join('?' * len(PREFLIGHT_ERRORS))}))", PREFLIGHT_ERRORS).fetchone()[0]
    return {"parts": by_state, "resolvable": resolvable,
            "specs": {"stored_json": stored_json, "published_files": published_files,
                      "kept_for_edit_check": kept_for_edit_check}}

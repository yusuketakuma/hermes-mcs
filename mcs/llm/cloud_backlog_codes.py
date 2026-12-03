"""クラウド backlog worker が報告してよい固定の理由コードと観測値、再試行の間隔を定める。"""
from __future__ import annotations

import math
import re
import sqlite3
import sys

import cloud_send_admission


_RUNTIME_ERROR_CODES = frozenset({
    "transport_inside_db_transaction", "extract_insert_unverified",
    "extract_revive_unverified", "extract_source_changed_during_write",
    "extract_hold_unverified", "extract_proof_readback_failed",
    "extract_stale_gc_unverified", "extract_gc_cursor_unverified",
    "cloud_disposition_owner_transaction_active", "cloud_circuit_transaction_active",
    "cloud_circuit_transaction_required", "cloud_history_transaction_required",
    "cloud_reservation_hook_invalid", "cloud_result_owner_transaction_active",
    "cloud_disposition_transaction_required", "cloud_dryrun_transaction_required",
    "patient_source_transaction_required", "patient_summary_transaction_required",
    "patient_summary_transaction_active", "patient_context_source_transaction_required",
    "patient_context_read_changed", "patient_summary_snapshot_required",
})
# CloudFallback carries one of these fixed codes (never provider text).
_CLOUD_FALLBACK_CODES = frozenset({
    "cloud_profile_invalid", "cloud_unit_changed", "cloud_repair_invalid", "cloud_send_blocked",
    "cloud_unit_failed", "cloud_incomplete_response", "cloud_invalid_response",
    "cloud_owner_stopped", "cloud_validation_failed", "cloud_local_context_unavailable",
    "cloud_superseded_local",
})
_SQLITE_ERROR_PRIMARY = frozenset({
    "SQLITE_ERROR", "SQLITE_INTERNAL", "SQLITE_PERM", "SQLITE_ABORT", "SQLITE_BUSY",
    "SQLITE_LOCKED", "SQLITE_NOMEM", "SQLITE_READONLY", "SQLITE_INTERRUPT", "SQLITE_IOERR",
    "SQLITE_CORRUPT", "SQLITE_NOTFOUND", "SQLITE_FULL", "SQLITE_CANTOPEN", "SQLITE_PROTOCOL",
    "SQLITE_EMPTY", "SQLITE_SCHEMA", "SQLITE_TOOBIG", "SQLITE_CONSTRAINT", "SQLITE_MISMATCH",
    "SQLITE_MISUSE", "SQLITE_NOLFS", "SQLITE_AUTH", "SQLITE_FORMAT", "SQLITE_RANGE",
    "SQLITE_NOTADB", "SQLITE_NOTICE", "SQLITE_WARNING",
})
_SQLITE_ERROR_CODES = {name: code for name, code in vars(sqlite3).items()
                       if type(code) is int and (name in _SQLITE_ERROR_PRIMARY or any(
                           name.startswith(primary + "_") for primary in _SQLITE_ERROR_PRIMARY))}


def _exception_observation(error):
    """Expose only a fixed runtime reason or a matching standard SQLite error identity."""
    record = {"class": type(error).__name__}
    if (type(error) is RuntimeError and len(error.args) == 1
            and type(error.args[0]) is str and error.args[0] in _RUNTIME_ERROR_CODES):
        record["error_code"] = error.args[0]
    elif (type(error).__name__ == "CloudFallback" and len(error.args) == 1
            and type(error.args[0]) is str and error.args[0] in _CLOUD_FALLBACK_CODES):
        record["error_code"] = error.args[0]
    elif isinstance(error, sqlite3.Error):
        try:
            code = getattr(error, "sqlite_errorcode", None)
            name = getattr(error, "sqlite_errorname", None)
            if (type(code) is int and type(name) is str
                    and _SQLITE_ERROR_CODES.get(name) == code):
                record.update(sqlite_errorcode=code, sqlite_errorname=name)
        except Exception:
            pass  # Diagnostic metadata must never replace the original failure handling.
    return record


_TRANSPORT_SECONDS = ("llm_transport_s", "llm_reacquire_s", "jev_transport_s", "jev_reacquire_s",
                      "select_transport_s", "select_reacquire_s")
_LOCK_HOLD_KEYS = ("hold_max_s", "hold_sum_s", "hold_count")


def _pass_timing_observation(result):
    """Forward only measured transport/reacquire seconds and fixed lock-loss detail."""
    def seconds(value):
        return (value if type(value) in (int, float)
                and 0 <= value <= sys.float_info.max and math.isfinite(value) else None)
    transport = result.get("transport")
    transport = transport if isinstance(transport, dict) else {}
    record = {"transport": {key: seconds(transport.get(key)) for key in _TRANSPORT_SECONDS},
              "transport_basis": "unlocked_call_wall_not_gpu_or_http_only",
              "request_slot_wait_s": None, "worker_rss_bytes": None,
              "run_lock_lost_detail": None}
    detail = result.get("run_lock_lost_detail")
    if isinstance(detail, dict) and detail.get("kind") in ("llm", "jev", "select"):
        record["run_lock_lost_detail"] = {
            "kind": detail["kind"], **{key: seconds(detail.get(key))
                for key in ("transport_s", "reacquire_s", "window_s")}}
    hold = result.get("lock_hold")
    if isinstance(hold, dict):
        record["lock_hold"] = {key: seconds(hold.get(key)) for key in _LOCK_HOLD_KEYS}
    return record


# Fixed waiting-reason codes: a worker may only report one of these — never a
# raw block reason, config value, id or any provider detail.
_WAIT_CODES = {"paused", "circuit_open", "pricing_unverified", "profile_invalid",
               "daily_cap", "daily_cost_cap", "monthly_cap", "provider_budget_missing",
               "provider_daily_cap", "provider_monthly_cap", "window_history_unverified",
               "window_cap", "expired", "not_started",
               # fixed circuit failure classes (semantic_runtime): global_block_reason returns one while open
               "auth_error", "payment_required", "pricing_unverified", "contract_error", "transport",
               "timeout", "rate_limited", "http_402", "http_429", "http_529", "http_5xx",
               # a provider's timed stop for a suspected account-wide refusal (semantic_circuit)
               "account_suspected"}

# Fixed defer-reason vocabulary reported by extract_llm.run_pending — a raw
# error class, config value or id is never a valid reason in the pass record.
_DEFER_REASONS = {"deadline", "probe_unobserved", "admission", "endpoint_down",
                  "not_sent", "busy", "cloud_fallback", "circuit_open",
                  "prepare_blocked", "currentness_unverified", "cloud_guard",
                  "commit_rejected", "prior_unavailable", "worker_error", "write_unavailable",
                  "update_fence", "lease_renewal_failed", "checkpoint_unverified", "quality_checkpoint_unverified",
                  "repair_unavailable", "unclassified",
                  "cloud_unit_unresolved", "cloud_owner_transaction", "cloud_deadline",
                  "cloud_budget_blocked", "cloud_pricing_unverified",
                  "cloud_not_sent", "cloud_scope_or_budget", "llm_turn_busy", "budget_short",
                  "cloud_superseded_local",
                  "paused", "mode_off", "out_of_scope", "jev_skip_unverified",
                  "prepare_deadline", "prepare_source_changed", "prepare_source_unbindable",
                  "prepare_cloud_disabled",
                  "prepare_profile_unavailable", "prepare_medication_changed",
                  "prepare_context_invalid", "prepare_database_unavailable", "other",
                  "prepare_context_load_superseded",
                  "cloud_capacity", "cloud_profile_unavailable", "cloud_source_unverified",
                  "cloud_target_unverified", "audit_pending", "loops_incomplete",
                  "local_rebuild_proof_changed", "local_rebuild_unverified"}
# Semantic gates emit only these branch labels; no provider text or source id.
_SEMANTIC_STOP_REASONS = frozenset({
    "fact_stage_incomplete", "fact_stage_retryable", "fact_stage_hard_fail",
    "fact_repaired_producer_unverified", "fact_repaired_contract_changed",
    "fact_cached_rebuild_unverified",
    "fact_extract_deadline", "fact_extract_model", "fact_extract_incomplete",
    "fact_coverage_incomplete", "fact_audit_incomplete", "fact_audit_deadline",
    "fact_audit_wait", "fact_repair_deadline", "empty_repair_unverified",
    "empty_repair_marker_missing", "empty_repair_marker_invalid",
    "empty_repair_marker_binding", "empty_repair_marker_currentness",
    "empty_repair_candidate_missing", "empty_repair_candidate_invalid",
    "empty_repair_candidate_currentness", "empty_repair_candidate_binding",
    "empty_repair_marker_link", "empty_repair_claims_invalid",
    "empty_repair_claim_binding", "empty_repair_prior_unverified",
    "empty_repair_provenance_unverified", "empty_repair_audit_not_ready",
    "empty_repair_validation_unavailable",
})
_DEFER_REASONS.update(_SEMANTIC_STOP_REASONS)
_PREPARE_CONTEXT_REJECTION_CODES = frozenset({
    "prepare_context_invalid", "prepare_context_other", "prepare_context_load_unverifiable",
    "prepare_context_load_superseded", "prepare_context_load_reference_changed",
    "prepare_context_medication_input_invalid",
    "prepare_context_medication_snapshot_invalid", "prepare_context_prepare_transaction_owned",
    "prepare_context_prepare_options_invalid", "prepare_context_prepare_budget_exceeded",
    "prepare_context_prepare_medication_invalid", "prepare_context_prepare_source_changed",
    "prepare_context_prepare_snapshot_invalid", "prepare_context_prepare_snapshot_unreadable",
})
_DEFER_REASONS.update(_PREPARE_CONTEXT_REJECTION_CODES)
_COMMIT_REJECTION_REASONS = frozenset({
    "transaction", "source_or_owner", "checkpoint", "prior_changed", "quality_proof",
    "completeness", "context", "reference", "medication", "retained_proof", "result_seal",
    "insert_fence", "cloud_guard", "superseded_guard",
})
_COMPLETENESS_REJECTION_REASONS = frozenset("completeness_" + reason for reason in (
    "shape", "layout", "pending", "adopted", "terminal", "coverage", "validation"))
_COMMIT_REJECTION_REASONS |= _COMPLETENESS_REJECTION_REASONS
_COMMIT_REJECTION_CODES = frozenset("commit_" + reason for reason in _COMMIT_REJECTION_REASONS)
_DEFER_REASONS.update(_COMMIT_REJECTION_CODES)
# CloudFallback's fixed codes, observed per pass apart from the defer reasons ("other" otherwise).
_FALLBACK_CODES = frozenset({
    "cloud_incomplete_response", "cloud_invalid_response", "cloud_owner_stopped", "cloud_validation_failed",
    "cloud_local_context_unavailable", "cloud_profile_invalid", "cloud_unit_changed", "cloud_repair_invalid",
    "cloud_send_blocked", "cloud_unit_failed", "cloud_superseded_local", "other"})

# Defer reasons that keep a bounded claim instead of re-heading the queue:
# the unit's evidence cannot be proven this pass — an unverifiable head
# must not starve the tail under a limited claim window.
_HOLD_DEFER_REASONS = frozenset(
    {"cloud_unit_unresolved", "cloud_source_unverified", "currentness_unverified",
     "prepare_profile_unavailable", "local_rebuild_proof_changed", "local_rebuild_unverified"})
# Rejections whose outcome cannot change while the row's input stays the same:
# re-selecting the head without a wait only starves the rows behind it. The
# bounded commit hold records the row's source binding, so an input that did
# change (body, sender, revision or another source field) is re-selected
# without waiting. The hold binds nothing else, so a reason belongs here only
# when its verdict is the same under every attempt (model, contract, retry)
# of the same source binding:
#   prepare_context_medication_input_invalid     the body's type (extraction_medications.build);
#                                                the only skip of that build resumes a frame of
#                                                the same binding, and the sole frame writer
#                                                runs the same build on the same body first
# No stored row reaches that refusal through run_pending: a selected body is
# text (TEXT affinity, NULL and '' are not eligible) or a BLOB, which has no
# source binding and is set aside before the build (_SET_ASIDE_DEFER_REASONS).
# Prepare refusals that also depend on the attempt or other state keep the
# short prepare hold:
#   prepare_context_prepare_snapshot_invalid     a stored frame compared with this attempt's
#                                                model, contract and settings: another model or
#                                                attempt prepares a fresh frame
#   prepare_context_prepare_snapshot_unreadable  a stored record that is no frame at all; it is
#                                                read only when no newer frame of this attempt
#                                                matched first (extraction_context.prepare), so
#                                                another model can reuse its own healthy frame
#   prepare_context_medication_snapshot_invalid  the active drug dictionary and cfg['drug_map']
#   prepare_context_prepare_medication_invalid   hints just built from that dictionary
#   prepare_context_prepare_options_invalid      the configured model and caller options
#
# No CloudFallback code is input-stable by itself; each can clear while the
# input stays the same, so a cloud_fallback defer holds long only when the
# local re-prepare recorded an input-stable reason above:
#   cloud_send_blocked            budget windows reset, the circuit closes, admission frees
#   cloud_unit_failed             transport/client failure of one attempt; endpoint health recovers
#   cloud_owner_stopped           the owner stop/start is operator-controlled state
#   cloud_unit_changed            the pinned unit state changed underneath; re-resolution reads the ledger
#   cloud_profile_invalid         profile resolution is configuration the operator can fix
#   cloud_incomplete_response     response content differs per attempt
#   cloud_invalid_response        same
#   cloud_repair_invalid          same
#   cloud_validation_failed       same: the validated object is each attempt's response
#   cloud_local_context_unavailable  the local re-prepare returned nothing without a recorded
#                                 refusal (e.g. its QC audit was cleaned): cause unknown
_INPUT_STABLE_DEFER_REASONS = frozenset({
    "prepare_context_medication_input_invalid",
})
# Prepare refusals that set only their own row aside for the rest of the pass.
# No claim is written or released: a row whose stored values yield no source
# binding has nothing a wait could be bound to. The local refill then selects
# the rows behind it in the same pass, and a later pass selects it again.
_SET_ASIDE_DEFER_REASONS = frozenset({"prepare_source_unbindable"})


_CONTEXT_PASS_REASONS = frozenset({
    "transaction_active", "patient_context_waiting", "patient_context_scan_incomplete", "patient_context_nothing_due",
    "patient_context_patient_invalid",
    "patient_context_readiness_unverified", "patient_context_generation_changed", "run_lock",
    "patient_context_selection_busy", "patient_context_selection_unavailable",
    "patient_context_completed_expired", "patient_context_capacity_or_deadline", "patient_context_admission_deferred",
    "patient_context_turn_busy", "patient_context_endpoint_unsent", "patient_context_endpoint_unavailable",
    "patient_context_local_capacity", "patient_context_source_changed", "patient_context_cloud_budget",
    "patient_context_generation_active", "patient_context_generation_clock_changed",
    "patient_context_generation_unverified",
    "patient_context_generation_daily_limit", "patient_context_generation_interval",
    "patient_context_cloud_not_sent", "patient_context_cloud_pending", "patient_context_cloud_source_changed",
    "patient_context_cloud_deferred", "patient_context_role_changed", "patient_context_other_role",
    "patient_context_length_stop", "patient_context_unsupported_items", "patient_context_unsupported_summary",
    "summary_quality_promotion", "summary_quality_unavailable", "source_quality_unavailable",
    "patient_summary_quality_lock", "patient_summary_quality_budget_changed",
    "patient_summary_quality_source_changed",
    "patient_context_source_repair_changed", "patient_context_source_repair_lock",
    "nightly_completed_expired", "nightly_capacity_or_deadline", "nightly_admission_deferred",
    "nightly_turn_busy", "nightly_local_capacity", "nightly_source_changed", "nightly_cloud_budget",
    "nightly_cloud_not_sent", "nightly_cloud_pending", "nightly_cloud_source_changed",
    "nightly_length_stop", "nightly_unsupported_items", "nightly_unsupported_summary",
    "nightly_source_repair_changed", "nightly_source_repair_lock",
}) | frozenset(prefix + state for prefix in ("source_quality_", "summary_quality_")
              for state in ("pending", "deferred", "held", "failed", "budget", "disabled", "unknown"))


_SCAN_REFUSALS = frozenset({
    "deadline", "admission", "writer_generation", "bookmark_cas",
    "scan_interrupted", "read_sqlite", "read_io",
    "invalid_bookmark", "invalid_source",
})
_SCAN_SQLITE_ERROR = re.compile(r"SQLITE_[A-Z_]{1,40}|unclassified")


_REFILL_STOP_CODES = frozenset({"sqlite_error", "os_error", "value_error", "type_error", "key_error",
                                "runtime_error", "other"})


def _bounded_pass_code(value):
    """Identifier-shaped failure identity only; free text never qualifies."""
    return (type(value) is str and value.isascii() and value.isidentifier()
            and len(value) <= 80)


_PASS_MS_LIMIT = 900000


def _context_pass_observation(result):
    """Report bounded context progress and fixed reasons without source or exception values."""
    status = result.get("status")
    record = {"status": status if type(status) is str and status in {
        "off", "complete", "progressed", "deferred", "source_changed", "failed", "error"} else "unclassified"}
    reason = result.get("reason")
    if reason is None and record["status"] == "error":
        reason = result.get("error")
    if reason is not None or record["status"] in ("deferred", "failed", "error"):
        # Suffixed detail (e.g. source_quality_unavailable:RuntimeStale) classifies
        # by its fixed base; exception-derived suffixes never enter the record.
        # failed/error carry safe_error_code output or a type name — both are
        # bounded identifiers, so they pass through verbatim.
        base = reason.partition(":")[0] if type(reason) is str else None
        record["reason"] = base if base in _CONTEXT_PASS_REASONS or (
                record["status"] in ("failed", "error") and _bounded_pass_code(base)) \
            else "unclassified"
    # Where a pass spent its time: the selection scan, the work from the selection to the save
    # stage (preparation, inference, validation, quality step) and the save under the run lock.
    # ``continued``: the unit's patient is the one this worker stayed with, not the fair turn's.
    for key, limit in (("done", 1), ("scanned", 8), ("continued", 1), ("scan_ms", _PASS_MS_LIMIT),
                       ("work_ms", _PASS_MS_LIMIT), ("save_ms", _PASS_MS_LIMIT)):
        value = result.get(key)
        if type(value) is int and 0 <= value <= limit:
            record[key] = value
    lane = result.get("lane")
    if type(lane) is str and lane in ("A", "B", "C"):
        record["lane"] = lane
    # Save-stage detail: seconds spent waiting for the run lock (the wait
    # stops at 60) and the fixed code of a guard refusal.
    wait = result.get("lock_wait_s")
    if type(wait) is int and 0 < wait <= 60:
        record["lock_wait_s"] = wait
    guard = result.get("guard_error")
    if guard is not None:
        record["guard_error"] = guard if _bounded_pass_code(guard) else "unclassified"
    # The classified reason the cloud did not serve the unit; only declared codes pass.
    stop = result.get("cloud_refusal")
    if stop is not None:
        record["cloud_refusal"] = (stop if type(stop) is str and stop in cloud_send_admission.REFUSAL_CODES
                                   else "unclassified")
    # When the paid-history check refused: the stop before it and how the request compared.
    history_stop = result.get("history_stop")
    if history_stop is not None:
        import cloud_inference
        record["history_stop"] = (history_stop if type(history_stop) is str and (
            history_stop in cloud_send_admission.REFUSAL_CODES or history_stop == "no_stop") else "unclassified")
        for key, allowed in cloud_inference._HISTORY_OBSERVATIONS.items():
            value = result.get("history_" + key)
            if value is not None:
                record["history_" + key] = value if type(value) is str and value in allowed else "unknown"
    refusal = result.get("scan_refusal")
    if refusal is not None:
        record["scan_refusal"] = refusal if type(refusal) is str and refusal in _SCAN_REFUSALS else "unclassified"
    # A read_sqlite refusal's standard SQLite error name only, never its message.
    sqlite_error = result.get("scan_sqlite_error")
    if sqlite_error is not None:
        record["scan_sqlite_error"] = (sqlite_error if type(sqlite_error) is str
                                       and _SCAN_SQLITE_ERROR.fullmatch(sqlite_error) else "unclassified")
    # The first skipped patient's registered code or exception type name only.
    skipped = result.get("skip_patient_code")
    if skipped is not None:
        record["skip_patient_code"] = skipped if _bounded_pass_code(skipped) else "unclassified"
    # The generation quota's own denial reason (fixed identifiers only).
    generation = result.get("generation_reason")
    if generation is not None:
        record["generation_reason"] = (generation if type(generation) is str
                                       and generation in _CONTEXT_PASS_REASONS else "unclassified")
    # The fixed gate that stopped a quality check; the patient-context module owns the codes.
    detail = result.get("quality_detail")
    if detail is not None:
        import patient_context_refresh_state
        record["quality_detail"] = patient_context_refresh_state.bounded_quality_detail(detail)
    covered = result.get("covered")
    if type(covered) is bool:
        record["covered"] = covered
    # Real per-pass bounds: one try-wide interrupt, 8 candidates x at most 2
    # waiting additions (quota-fail double count or two single-count scopes),
    # and at most 2 pending reads per candidate; at most one skip per candidate.
    # A patient busy with another worker counts once per candidate; patients
    # of the other worker role have their own budget of 64 per pass. A local
    # lane's takeover also passes over patients that wait for a child: up to 64
    # of them per pass, each counted in ``waiting`` too.
    for key, limit in (("waiting", 80), ("wait_cloud_worker", 64), ("scan_reads", 16), ("scan_interrupts", 1),
                       ("skip_patient_invalid", 8), ("unverified_records", 1 << 20),
                       ("wait_no_eligible_sources", 8), ("wait_no_due_lane", 16),
                       ("wait_generation_quota", 8), ("wait_readiness_unverified", 16),
                       ("wait_dependency_incomplete", 16), ("wait_patient_busy", 8),
                       ("wait_other_role", 64), ("wait_paid_history", 64)):
        value = result.get(key)
        if type(value) is int and 0 <= value <= limit:
            record[key] = value
    return record


def deferral_delay(reason):
    """Seconds before a unit the cloud deferred is tried again: a full send slot clears within
    seconds, every other deferral (cap, circuit, pending result, waiting child) does not."""
    return 5 if reason == "patient_context_cloud_deferred:cloud_capacity" else 60


def _context_retry_delay(result):
    """Backoff for one context pass. selection_busy means another worker
    holds the selection lock (usually scanning, not necessarily doing work);
    a scan that found nothing startable rarely finds work seconds later. A full cloud slot is retried sooner than a daily cap."""
    if result.get("done"):
        return 1
    reason = result.get("reason")
    if reason == "patient_context_selection_busy":
        return 20
    base, _, code = reason.partition(":") if type(reason) is str else ("", "", "")
    if base == "patient_context_cloud_deferred":
        return deferral_delay(reason)
    if (reason in ("patient_context_scan_incomplete", "patient_context_waiting")
            and result.get("covered") is False and not result.get("scan_interrupts")):
        return 5  # The next page may still contain a due patient.
    if reason in ("patient_context_waiting", "patient_context_scan_incomplete", "patient_context_cloud_budget",
                  "patient_context_other_role", "patient_context_nothing_due"):
        # Nothing startable now: an interrupted scan, a covered scan whose patients all wait, a spent
        # cloud budget, every reached patient served by the other worker role, or nothing due.
        return 60
    return 5

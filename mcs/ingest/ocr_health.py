"""添付OCRの状態ファイル・受付記録・保持中の原本から、OCRの健康状態を固定コードと件数で観測する。"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager

from health_policy import freshness_deadline, ocr_retained_warn_days
from health_observation import _observation_failure
from stats_math import finite_number
from mcs_util import strict_json, valid_hash
import safe_io
import attachment_refetch
import maintenance
import sql_deadline


def _ocr_markers(data):
    from pathlib import Path
    return (Path(data) / 'update_in_progress.marker', Path(data) / 'restore_pending.json')


@contextmanager
def _ocr_ledger_snapshot(data, until):
    """Open the ledger read-only in one snapshot whose statements stop at the deadline."""
    from pathlib import Path
    with closing(sqlite3.connect((Path(data) / 'ledger.db').resolve().as_uri() + '?mode=ro',
                                 uri=True, timeout=0.2)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        sql_deadline.stop_at(db, until, steps=1000, clock=time.monotonic)
        db.execute('BEGIN')
        yield db


def _until(deadline):
    """Each OCR read gets at most 2 s, ending no later than the caller's deadline."""
    until = time.monotonic() + 2.0
    return until if deadline is None else min(until, deadline)


def _ocr_ack_current(data, value, cfg=None, until=None):
    """Recheck receipt/source proof with a bounded read before suppressing one historical cause.

    Returns None when the recorded acknowledgements still match the live sources;
    otherwise the fixed reason the check could not prove them:
    - attachment_ocr_ack_reconfirm_required: the read completed and the live counts
      no longer match the recorded state, so the acknowledgements must be redone
    - attachment_ocr_ack_recheck_incomplete: the read itself did not finish
      (deadline, lock or a partial pass) and the next pass will retry it
    - attachment_ocr_ack_unverified: settings, policy or update markers mean the
      comparison itself is not currently meaningful"""
    import attachment_ocr_ack
    import attachment_ocr
    until = _until(None) if until is None else until
    if time.monotonic() >= until:
        return "attachment_ocr_ack_recheck_incomplete"
    markers = _ocr_markers(data)
    try:
        policy = value.get("policy_binding")
        if policy and (policy != attachment_ocr.rejection_policy(cfg)
                       or not attachment_ocr._settings_current(cfg["attachment_ocr"])):
            return "attachment_ocr_ack_unverified"
        if any(os.path.lexists(path) for path in markers):
            return "attachment_ocr_ack_unverified"
        with _ocr_ledger_snapshot(data, until) as db:
            identity = attachment_ocr_ack.database_identity(db)
            current = attachment_ocr_ack.failure_counts(db, cfg=cfg if policy else None, deadline=until)
            if time.monotonic() >= until:
                return "attachment_ocr_ack_recheck_incomplete"
            if (current['queue_status'] != 'known'
                    or identity != attachment_ocr_ack.database_identity(db)
                    or any(os.path.lexists(path) for path in markers)):
                return "attachment_ocr_ack_recheck_incomplete"
            if not all(current[key] == value.get(key)
                       or (key == 'superseded_acknowledgements' and key not in value and current[key] == 0)
                       for key in current):
                return "attachment_ocr_ack_reconfirm_required"
            if policy and not attachment_ocr._settings_current(cfg["attachment_ocr"]):
                return "attachment_ocr_ack_unverified"
            return None
    except sqlite3.OperationalError as error:
        if (_observation_failure(error) == "observation_limit"
                or "locked" in str(error).lower() or "busy" in str(error).lower()):
            return "attachment_ocr_ack_recheck_incomplete"
        return "attachment_ocr_ack_unverified"
    except sqlite3.Error:
        return "attachment_ocr_ack_recheck_incomplete"
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return "attachment_ocr_ack_unverified"


def _diagnostic_block(value) -> bool:
    """A producer diagnostic of fixed codes and numbers only — never a path or text."""
    code = re.compile(r"[a-z0-9_]{1,64}")
    return isinstance(value, dict) and len(value) <= 16 and all(
        isinstance(key, str) and code.fullmatch(key)
        and (item is None or type(item) in (bool, int) or finite_number(item)
             or isinstance(item, str) and code.fullmatch(item))
        for key, item in value.items())


OCR_RETAINED_LIMIT = 256


OCR_RETAINED_UNVERIFIED = {"unverified": True}


def _ocr_originals(data, cfg, now, until=None):
    """Count originals kept for OCR past the warning age (``retained_originals``) and
    pruned originals whose refetch failed (``refetch_failing``: all of them, those past
    the warning count, and the daily refetches failing in a row); None when neither was
    observed.

    A budget spent before the read, a walk the deadline cut short, or a read that failed
    once the ledger was open returns OCR_RETAINED_UNVERIFIED, never a count or None."""
    warn_days = ocr_retained_warn_days(cfg)
    until = _until(None) if until is None else until
    if time.monotonic() >= until:
        return OCR_RETAINED_UNVERIFIED  # the ledger stays unopened, and unobserved is not fine
    if not finite_number(now) or any(os.path.lexists(path) for path in _ocr_markers(data)):
        return None
    ages, more, opened = [], False, False
    try:
        with _ocr_ledger_snapshot(data, until) as db:
            opened = True
            failing, persistent = attachment_refetch.failing_counts(db)
            # The rows prune_attachments selects (a stored original only), oldest first.
            cursor = db.execute("SELECT attachment_id, state, downloaded_at FROM attachments "
                                "WHERE state='downloaded' AND local_path IS NOT NULL AND downloaded_at < ? "
                                "ORDER BY downloaded_at, attachment_id", (now - warn_days * 86400,))
            # Narrow each batch with the predicate retention uses and walk on, so rows it
            # would not keep never hide a kept one; the deadline bounds the walk.
            while not more and (rows := cursor.fetchmany(OCR_RETAINED_LIMIT)):
                kept = maintenance.ocr_retained_payloads(db, rows, cfg, "read", deadline=until)
                for row in rows:
                    if row["attachment_id"] in kept:
                        if len(ages) == OCR_RETAINED_LIMIT:
                            more = True
                            break
                        ages.append(now - row["downloaded_at"])
            if time.monotonic() >= until:
                return OCR_RETAINED_UNVERIFIED
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, RecursionError):
        # A ledger that cannot be opened is not observed; a failed read of an open ledger,
        # or a walk the deadline stopped, leaves retention unconfirmed.
        return OCR_RETAINED_UNVERIFIED if opened or time.monotonic() >= until else None
    # Counts and the oldest age only: never an attachment, message or patient identifier.
    observed = {"refetch_failing": {
        "count": failing, "persistent": persistent,
        "failed_in_row": attachment_refetch.failed_in_row(data),
        "warn_retries": attachment_refetch.WARN_RETRIES}} if failing else {}
    if ages:
        observed["retained_originals"] = {"count": len(ages), "lower_bound": more,
                                          "oldest_days": int(max(ages) // 86400),
                                          "warn_days": warn_days}
    return observed or None


def attachment_ocr_health(data: str, cfg: dict | None, now: float, *, deadline=None) -> dict:
    """Read bounded private OCR evidence and warn on originals kept for OCR past the warning age.

    Both ledger reads share one budget of at most 2 s that ends by ``deadline``
    (a monotonic time), so they cannot outlast the caller's observation."""
    until = _until(deadline)
    detail = _attachment_ocr_status(data, cfg, now, until)
    if detail["state"] == "disabled" or detail.get("reason") in (
            "attachment_ocr_config_unavailable", "attachment_ocr_config_invalid"):
        return detail
    observed = _ocr_originals(data, cfg, now, until)
    if observed is None:
        return detail
    # One reason per observation: a warning, or an unconfirmed walk, replaces only
    # 'ok'; under any other reason the result rides along in the detail and its text.
    if observed == OCR_RETAINED_UNVERIFIED:
        detail = {**detail, "retained_originals": dict(OCR_RETAINED_UNVERIFIED)}
        state, reason = "unknown", "attachment_ocr_original_retained_unverified"
    else:
        detail = {**detail, **observed}
        if "retained_originals" in observed:
            state, reason = "deferred", "attachment_ocr_original_retained"
        elif (observed["refetch_failing"]["persistent"] or observed["refetch_failing"]["failed_in_row"]
              >= attachment_refetch.WARN_RETRIES):
            state, reason = "deferred", "attachment_ocr_original_refetch_failing"
        else:
            # Fewer than WARN_RETRIES failures, on one original or in a row since no
            # failing original stayed due, ride along as a count only: one transient
            # failure must not alert for days.
            return detail
    if detail["state"] == "ok":
        detail.update(state=state, reason=reason)
    return detail


def _attachment_ocr_status(data: str, cfg: dict | None, now: float, until=None) -> dict:
    """Read bounded private OCR evidence without exposing source IDs, paths or text."""
    import attachment_inference_deferral
    import attachment_ocr
    import writer_lock
    if not isinstance(cfg, dict):
        return {"state": "unknown", "reason": "attachment_ocr_config_unavailable"}
    settings = cfg.get("attachment_ocr", {})
    if isinstance(settings, dict) and settings.get("enabled", False) is False:
        return {"state": "disabled"}
    if attachment_ocr.config_error(cfg):
        return {"state": "unknown", "reason": "attachment_ocr_config_invalid"}
    path = os.path.join(data, "attachment_ocr_status.json")
    counts = ("complete", "empty", "failed", "unsupported", "deferred", "pending_failed",
              "local_done", "local_deferred")
    writer_fields = ("writer_reason", "writer_stage", "writer_job_stage")
    failure_fields = ("failure_reason_counts", "exhausted_failed")
    ack_fields = ('acknowledged_exhausted', 'unacknowledged_pending_failed')
    ack_optional = ('superseded_acknowledgements',)
    policy_fields = ('policy_binding', 'policy_rejected_failed',
                     'policy_rejected_exhausted', 'policy_rejected_unacknowledged')
    snapshot_fields = ("snapshot_failure", "snapshot_timing")
    defer_field = "local_deferred_reasons"
    observed_field = "local_llm_defer_reasons"
    try:
        value = strict_json(safe_io.read_private_bytes(path, limit=4096))
        if (not isinstance(value, dict) or set(value) - {
                "at", "reason", "queue_status", "paid_recovery_pending", *counts, *writer_fields,
                *failure_fields, *ack_fields, *ack_optional, *policy_fields, 'failure_cohort', *snapshot_fields,
                defer_field, observed_field}
                or not finite_number(value.get("at")) or not 0 <= value["at"] <= now):
            raise ValueError("ocr_status_invalid")
        # mcs_ocr records why its publish after new pages was deferred; the
        # verdict below comes from 'reason', these are checked and not exposed.
        if any(key in value and not _diagnostic_block(value[key]) for key in snapshot_fields):
            raise ValueError("ocr_status_invalid")
        reason = value.get("reason")
        known = {None, "disabled", "busy", "writer_busy", "writer_blocked", "config_invalid",
                 "database_unavailable", "runtime_unavailable", "local_processing_failed",
                 "snapshot_deferred", "status_unavailable", "memory_deferred"}
        if not isinstance(reason, (str, type(None))) or reason not in known:
            raise ValueError("ocr_status_invalid")
        if any(key in value and (type(value[key]) is not int or value[key] < 0) for key in counts):
            raise ValueError("ocr_status_invalid")
        if reason is None and any(key not in value for key in counts if key not in ("pending_failed", "local_done", "local_deferred")):
            raise ValueError("ocr_status_invalid")
        if "queue_status" in value and value["queue_status"] not in ("known", "partial"):
            raise ValueError("ocr_status_invalid")
        if "paid_recovery_pending" in value and type(value["paid_recovery_pending"]) is not bool:
            raise ValueError("ocr_status_invalid")
        failure_detail = {key: value[key] for key in failure_fields if key in value}
        if failure_detail:
            if len(failure_detail) != len(failure_fields) or "pending_failed" not in value:
                raise ValueError("ocr_status_invalid")
            reasons, exhausted = (failure_detail[key] for key in failure_fields)
            observed_limit = min(value["pending_failed"], 256)
            if (type(reasons) is not dict or any(
                    key not in attachment_ocr.FAILURE_REASONS or type(count) is not int or count < 0
                    for key, count in reasons.items())
                    or sum(reasons.values()) > observed_limit
                    or type(exhausted) is not int or not 0 <= exhausted <= observed_limit):
                raise ValueError("ocr_status_invalid")
        if 'failure_cohort' in value and not valid_hash(value['failure_cohort']):
            raise ValueError('ocr_status_invalid')
        if ('superseded_acknowledgements' in value
                and (type(value['superseded_acknowledgements']) is not int
                     or value['superseded_acknowledgements'] < 0)):
            raise ValueError('ocr_status_invalid')
        ack_detail = {key: value[key] for key in (*ack_fields, *ack_optional) if key in value}
        if any(key in value for key in ack_fields):
            if (any(key not in value for key in ack_fields)
                    or len(failure_detail) != len(failure_fields)
                    or not valid_hash(value.get('failure_cohort'))
                    or any(type(count) is not int or count < 0 for count in ack_detail.values())
                    or ack_detail['acknowledged_exhausted'] > value['exhausted_failed']
                    or ack_detail['acknowledged_exhausted'] > sum(
                        value['failure_reason_counts'].get(key, 0)
                        for key in ('output_schema_table_overlap', 'input_limits'))
                    or ack_detail['unacknowledged_pending_failed'] != value['pending_failed'] - ack_detail['acknowledged_exhausted']):
                raise ValueError('ocr_status_invalid')
        policy_detail = {key: value[key] for key in policy_fields if key in value}
        if policy_detail:
            rejected = value.get('policy_rejected_failed')
            rejected_exhausted = value.get('policy_rejected_exhausted')
            unack_rejected = value.get('policy_rejected_unacknowledged')
            if (len(policy_detail) != len(policy_fields) or any(key not in value for key in ack_fields)
                    or value.get('policy_binding') != attachment_ocr.rejection_policy(cfg)
                    or not valid_hash(value.get('policy_binding'))
                    or any(type(n) is not int for n in (rejected, rejected_exhausted, unack_rejected))
                    or not 0 <= unack_rejected <= rejected <= value['pending_failed']
                    or not 0 <= rejected_exhausted <= min(rejected, value['exhausted_failed'])
                    or rejected > value['failure_reason_counts'].get('output_schema_table_overlap', 0)
                    or unack_rejected > value['unacknowledged_pending_failed']
                    or rejected - unack_rejected > value['acknowledged_exhausted']):
                raise ValueError('ocr_status_invalid')
        writer_detail = {key: value[key] for key in writer_fields if key in value}
        if writer_detail and (len(writer_detail) != len(writer_fields)
                or any(type(item) is not str for item in writer_detail.values())
                or writer_detail["writer_stage"] not in writer_lock._WRITER_REFUSAL_STAGES.get(
                    writer_detail["writer_reason"], ())
                or writer_detail["writer_job_stage"] not in ("local", "ocr")):
            raise ValueError("ocr_status_invalid")
    except FileNotFoundError:
        return {"state": "unknown", "reason": "attachment_ocr_status_missing"}
    except (OSError, ValueError, TypeError, RecursionError):
        return {"state": "unknown", "reason": "attachment_ocr_status_corrupt"}
    # The deferral breakdown only explains local_deferred: an invalid one is
    # dropped (the guidance falls back to the generic text), never 'corrupt'.
    defer_reasons = value.get(defer_field)
    defer_detail = ({defer_field: defer_reasons,
                     "local_deferred_primary": attachment_inference_deferral.primary(defer_reasons)}
                    if attachment_inference_deferral.valid(defer_reasons, value.get("local_deferred")) else {})
    observed_reasons = value.get(observed_field)
    observed_detail = ({observed_field: observed_reasons}
                       if attachment_inference_deferral.observed_valid(
                           observed_reasons, value.get("local_deferred")) else {})
    detail = {"at": value["at"], "age_s": round(now - value["at"], 1),
              **{key: value[key] for key in (*counts, "paid_recovery_pending", "queue_status", 'failure_cohort') if key in value},
              **writer_detail, **failure_detail, **ack_detail, **policy_detail, **defer_detail,
              **observed_detail}
    if now - value["at"] > freshness_deadline(cfg):
        return {**detail, "state": "unknown", "reason": "attachment_ocr_status_stale"}
    waiting_reasons = (None, "busy", "writer_busy", "snapshot_deferred", "memory_deferred")
    active_unacknowledged = value.get('unacknowledged_pending_failed', value.get('pending_failed', 0)) - value.get('policy_rejected_unacknowledged', 0)
    acknowledged_failures = ((value.get('acknowledged_exhausted', 0) > 0
                              or value.get('policy_rejected_failed', 0) > 0)
                             and active_unacknowledged == 0
                             and value.get('queue_status') == 'known'
                             and not value.get('failed', 0) and reason in waiting_reasons)
    if acknowledged_failures:
        ack_reason = _ocr_ack_current(data, value, cfg if policy_detail else None, until)
        if ack_reason is not None:
            return {**detail, 'state': 'unknown', 'reason': ack_reason}
        detail.update(source_coverage='unrecovered', ack_checked_at=now,
                      clinical_review='not_proven', original_file_availability='not_rechecked')
        if (reason is None and not value.get('deferred', 0)
                and not value.get('local_deferred', 0)
                and value.get('paid_recovery_pending') is not True):
            return {**detail, 'state': 'failed', 'reason': ('attachment_ocr_policy_excluded' if policy_detail
                    else 'attachment_ocr_acknowledged_gap'),
                    'alert_required': False}
    writer_fence_wait = (reason == "writer_blocked" and writer_detail
                         and writer_detail["writer_reason"] == "source_generation_changed"
                         and writer_detail["writer_stage"] == "generation_fence")
    if (value.get("failed", 0)
            or value.get("pending_failed", 0) and not acknowledged_failures
            or reason not in waiting_reasons and not writer_fence_wait):
        return {**detail, "state": "failed", "reason": "attachment_ocr_processing_failed"}
    if value.get("paid_recovery_pending") is True:
        return {**detail, "state": "deferred", "reason": "attachment_ocr_accounting_deferred"}
    if reason == "memory_deferred":
        return {**detail, "state": "deferred", "reason": "attachment_ocr_memory_deferred"}
    if value.get("deferred", 0) or reason is not None:
        return {**detail, "state": "deferred", "reason": "attachment_ocr_processing_deferred"}
    if value.get("queue_status") != "known" or "pending_failed" not in value:
        return {**detail, "state": "unknown", "reason": "attachment_ocr_queue_unverified"}
    if value.get("local_deferred", 0):
        return {**detail, "state": "deferred", "reason": "attachment_ocr_local_inference_deferred"}
    return {**detail, "state": "ok"}

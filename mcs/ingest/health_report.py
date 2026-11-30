"""Observe subsystem health from a borrowed connection and previously published reports."""
from __future__ import annotations
import llm_availability

import math
import os
import re
import shutil
import sqlite3
import stat
import time
from contextlib import closing, contextmanager, suppress

from health_policy import (CARD_STALL_S, COVERAGE_COUNT_S, HEALTH_REL, PATIENT_CONTEXT_CARRY_S,
                           STATUS_MAX_BYTES, RUN_GRACE_S, WATCH_STATUS_REL, freshness_deadline,
                           ocr_retained_warn_days)
from stats_math import finite_number
import safe_io
from mcs_queries import ELIGIBLE_MESSAGE
from mcs_util import HOME, ATTACH_DIR, strict_json, valid_hash
from llm_availability import disk_floor_mb
import local_backup
import maintenance
import semantic_intake_hold   # top-level: keep first-import compile out of the deadline-bound tail

HEALTH_FILE = os.path.join(HOME, HEALTH_REL)
ATTACH_DISK_MARGIN_MB = 2048
DISK_WARN_MARGIN_MB = 2 * ATTACH_DISK_MARGIN_MB   # warn before disk_low
WAL_WARN_BYTES = 256 * 1024 * 1024
SNAPSHOT_VERIFY_WARN_RATIO = 0.6
# the hourly forced republish plus two ticks of slack: an older published
# copy means publishing is failing, not merely waiting out the interval
SNAPSHOT_STALE_WARN_S = maintenance.SNAPSHOT_MAX_AGE_S + 1200
DB_MAINT_OVERDUE_FACTOR = 2        # two missed daily runs, not one late tick
DB_MAINT_STATE_MAX_BYTES = 65536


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
        db.set_progress_handler(lambda: int(time.monotonic() >= until), 1000)
        db.execute('BEGIN')
        yield db


def _ocr_ack_current(data, value, cfg=None):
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
    until = time.monotonic() + 2.0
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


def _ocr_retained(data, cfg, now):
    """Count originals kept for OCR past the warning age; None when none were observed.

    A walk the deadline cut short, or a read that failed once the ledger was open,
    returns OCR_RETAINED_UNVERIFIED, never a count or None."""
    warn_days = ocr_retained_warn_days(cfg)
    until = time.monotonic() + 2.0
    if not finite_number(now) or any(os.path.lexists(path) for path in _ocr_markers(data)):
        return None
    ages, more, opened = [], False, False
    try:
        with _ocr_ledger_snapshot(data, until) as db:
            opened = True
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
    if not ages:
        return None
    # Counts and the oldest age only: never an attachment, message or patient identifier.
    return {"count": len(ages), "lower_bound": more,
            "oldest_days": int(max(ages) // 86400), "warn_days": warn_days}


def attachment_ocr_health(data: str, cfg: dict | None, now: float) -> dict:
    """Read bounded private OCR evidence and warn on originals kept for OCR past the warning age."""
    detail = _attachment_ocr_status(data, cfg, now)
    if detail["state"] == "disabled" or detail.get("reason") in (
            "attachment_ocr_config_unavailable", "attachment_ocr_config_invalid"):
        return detail
    retained = _ocr_retained(data, cfg, now)
    if retained is None:
        return detail
    # One reason per observation: the warning, or an unconfirmed walk, replaces only
    # 'ok'; under any other reason the result rides along in the detail and its text.
    detail = {**detail, "retained_originals": dict(retained)}
    if detail["state"] == "ok":
        state, reason = (("unknown", "attachment_ocr_original_retained_unverified")
                         if retained == OCR_RETAINED_UNVERIFIED
                         else ("deferred", "attachment_ocr_original_retained"))
        detail.update(state=state, reason=reason)
    return detail


def _attachment_ocr_status(data: str, cfg: dict | None, now: float) -> dict:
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
                    or ack_detail['acknowledged_exhausted'] > value['failure_reason_counts'].get('output_schema_table_overlap', 0)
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
        ack_reason = _ocr_ack_current(data, value, cfg if policy_detail else None)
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

def prev_health() -> dict:
    """The previously published health block ({} when unreadable)."""
    try:
        prev = safe_io.read_json_nofollow(HEALTH_FILE, STATUS_MAX_BYTES)
    except (OSError, ValueError, RecursionError):
        return {}
    return prev if isinstance(prev, dict) else {}


def unread_at(result: dict, status: str, now: float) -> float | None:
    """When unread collection last completed. A --jobs-only deep run or
    a failed tick does not collect unread, so it carries the previous
    value forward — deep runs alone must never keep health 'fresh'
    while the unread check has stopped."""
    if not result.get("jobs_only") \
            and status not in ("failed", "session_expired"):
        return now
    prev = prev_health().get("unread_at")
    return prev if finite_number(prev) else None


def attachment_free_mb(path=None) -> float | None:
    """Free MiB on the volume attachments (and the db) live on;
    None when unmeasurable."""
    try:
        return shutil.disk_usage(ATTACH_DIR if path is None else path).free / (1024 * 1024)
    except OSError:
        return None


def attachment_disk_low(free_mb: float | None) -> bool:
    """Free space under the attachment guard (floor + margin); an
    unmeasurable volume or a disabled floor (0) never reads as low."""
    floor = disk_floor_mb()
    return bool(floor) and free_mb is not None \
        and free_mb < floor + ATTACH_DISK_MARGIN_MB


QUARANTINE_SCAN_MAX = 2048        # directory entries per health read
QUARANTINE_SCAN_S = 0.5


def quarantined_commands(data: str) -> int | None:
    """*.json.invalid files in the two command queues (data/cmd and
    data/cmd_int), each opened no-follow; None (unknown) once the scan
    passes its entry or time bound, or a queue cannot be read."""
    count, seen = 0, 0
    stop = time.monotonic() + QUARANTINE_SCAN_S
    for queue in ("cmd", "cmd_int"):
        try:
            fd = os.open(os.path.join(data, queue),
                         os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    seen += 1
                    if seen > QUARANTINE_SCAN_MAX or time.monotonic() > stop:
                        return None
                    count += entry.name.endswith(".json.invalid")
        except OSError:
            return None
        finally:
            os.close(fd)
    return count


def early_warnings(db, result: dict, free_mb: float | None) -> dict:
    """Fixed warning codes plus counts and byte sizes only — no paths,
    names or message text. Informational: overall and state_reasons keep
    their own rules, so a warning never pages by itself."""
    data = os.path.join(HOME, "data")
    out: dict = {"warnings": []}
    out["cmd_quarantined"] = quarantined_commands(data)
    if out["cmd_quarantined"] is None:
        out["warnings"].append("cmd_quarantined_unknown")
    elif out["cmd_quarantined"]:
        out["warnings"].append("cmd_quarantined")
    wal = None
    with suppress(sqlite3.Error, OSError, TypeError, IndexError):
        main = next(r for r in db.execute("PRAGMA database_list") if r[1] == "main")[2]
        st = os.lstat(main + "-wal")
        wal = st.st_size if stat.S_ISREG(st.st_mode) else None
    out["ledger_wal_bytes"] = wal
    if wal is not None and wal > WAL_WARN_BYTES:
        out["warnings"].append("ledger_wal_large")
    # two published snapshots in a row spending most of their verify
    # budget: the next growth step fails the snapshot (and its gates)
    timing = result.get("snapshot_timing") or {}
    verify, budget = timing.get("verify_s"), timing.get("budget_s")
    prev = prev_health().get("snapshot_verify_slow_runs")
    prev = prev if type(prev) is int and prev >= 0 else 0
    if finite_number(verify) and finite_number(budget) and budget > 0:
        slow = prev + 1 if verify > SNAPSHOT_VERIFY_WARN_RATIO * budget else 0
    else:
        slow = prev                      # no publish this tick: carry forward
    out["snapshot_verify_slow_runs"] = slow
    if slow >= 2:
        out["warnings"].append("snapshot_verify_near_budget")
    age = maintenance.snapshot_published_age_s()
    out["snapshot_age_s"] = None if age is None else round(age)
    if age is not None and age > SNAPSHOT_STALE_WARN_S:
        out["warnings"].append("snapshot_stale")
    floor = disk_floor_mb()
    if floor and free_mb is not None and not attachment_disk_low(free_mb) \
            and free_mb < floor + DISK_WARN_MARGIN_MB:
        out["warnings"].append("disk_space_low_soon")
    try:
        backups = local_backup.backup_bytes_by_class()
    except Exception:
        backups = None
    out["manual_backup_bytes"] = None if backups is None else backups["manual"]
    out["backup_bytes_by_class"] = backups
    out.update(ledger_capacity(db))
    try:
        import extract_llm_local_rebuild
        out["local_rebuild"] = extract_llm_local_rebuild.health_counts(db)
    except (sqlite3.Error, ValueError, TypeError, ImportError):
        out["local_rebuild"] = None
        out["warnings"].append("local_rebuild_unknown")
    else:
        if out["local_rebuild"]["exhausted"]:
            out["warnings"].append("local_rebuild_exhausted")   # held after every retry: needs a human
    deferred = db_maintenance_ages(data, time.time())
    out.update(deferred)
    daily = deferred["db_maintenance_daily_age_s"]
    if deferred["db_maintenance_state"] == "unreadable":
        out["warnings"].append("db_maintenance_unknown")
    elif daily is not None and daily > DB_MAINT_OVERDUE_FACTOR * maintenance.DB_MAINT_INTERVAL_S:
        out["warnings"].append("db_maintenance_overdue")
    return out


def ledger_capacity(db) -> dict:
    """SQLite page totals from the header (O(1)); free pages are what a
    VACUUM could return. File allocation size is not this number."""
    out = {"ledger_bytes": None, "ledger_free_bytes": None}
    with suppress(sqlite3.Error, TypeError, IndexError):
        pages, free, size = (db.execute(f"PRAGMA {name}").fetchone()[0]
                             for name in ("page_count", "freelist_count", "page_size"))
        if all(type(v) is int and v >= 0 for v in (pages, free, size)) and free <= pages:
            out.update(ledger_bytes=pages * size, ledger_free_bytes=free * size)
    return out


def db_maintenance_ages(data: str, now: float) -> dict:
    """Seconds since the last completed daily and weekly maintenance. The
    record only moves on success, so a growing age means deferral (a
    deadline or busy reader) that run errors alone would hide."""
    out = {"db_maintenance_state": "missing", "db_maintenance_daily_age_s": None,
           "db_maintenance_fts_age_s": None, "db_checkpoint_pending": None}
    try:
        value = safe_io.read_json_nofollow(os.path.join(data, "db_maintenance.json"),
                                           DB_MAINT_STATE_MAX_BYTES)
    except FileNotFoundError:
        return out
    except (OSError, ValueError, RecursionError):
        out["db_maintenance_state"] = "unreadable"
        return out
    if not isinstance(value, dict):
        out["db_maintenance_state"] = "unreadable"
        return out
    out["db_maintenance_state"] = "present"
    for key, field in (("db_maintenance_daily_age_s", "daily_at"),
                       ("db_maintenance_fts_age_s", "fts_at")):
        at = value.get(field)
        if finite_number(at) and type(at) is not bool and 0 <= at <= now:
            out[key] = round(now - at)
    # The writer drops the flag once a checkpoint succeeds, so absence is
    # False; any value other than a real bool is unknown, never False.
    flag = value.get("checkpoint_pending", False)
    out["db_checkpoint_pending"] = flag if type(flag) is bool else None
    return out


def collection(result: dict) -> dict:
    """Collection verdict: a stalled history_head or an incomplete
    unread fetch is 'incomplete'; coverage lag alone is information.
    --jobs-only runs collect nothing, so they carry the last full
    tick's verdict forward instead of resetting it to 'ok'."""
    keys = ("collection", "incomplete_projects", "coverage_lagging",
            "coverage_stalled")
    if result.get("jobs_only"):
        prev = prev_health()
        if prev.get("collection") in ("ok", "incomplete"):
            return {k: prev.get(k) for k in keys}
    gaps = result.get("coverage_gaps") or []
    stalled = [g.get("pid") for g in result.get("coverage_stalled") or []]
    return dict(zip(keys, (
        "incomplete" if result.get("incomplete") or stalled else "ok",
        result.get("incomplete") or [],
        {"count": len(gaps),
         "max_lag_s": max((g.get("lag_s") or 0 for g in gaps), default=0)},
        stalled)))


# identity marker: a run that crashed before _config() has no backup evidence
CONFIG_NOT_LOADED: dict = {}


def backup_health(cfg: dict, now: float) -> dict:
    """Read only configured backup evidence; missing proof is never success."""
    from backup_evidence import BackupError, load_policy, status
    from backup_config import validate_backup_config

    setting = cfg.get("backup", {"enabled": False})
    if validate_backup_config(setting):
        return {"state": "invalid", "reasons": ["backup_config_invalid"]}
    if not setting["enabled"]:
        return {"state": "disabled", "reasons": []}
    try:
        policy, scheduled = load_policy(setting["policy"])
        assert policy is not None
        recorded = status(os.path.join(HOME, "data"), policy)
    except (BackupError, OSError, ValueError, TypeError, sqlite3.Error, RecursionError):
        return {"state": "failed", "reasons": ["backup_io_or_policy_failed"]}
    reasons = []
    if not scheduled:
        reasons.append("backup_schedule_disabled")
    if recorded["last_attempt_failed"]:
        reasons.append("backup_failed")
    source = recorded["source_last_successful_run"]
    if source is None:
        reasons.append("backup_source_unknown")
    elif not 0 <= now - source <= policy.max_rpo_seconds:
        reasons.append("backup_rpo_exceeded")
    for field, interval in (
            ("last_verify_at", setting["verify_interval_s"]),
            ("last_drill_at", setting["drill_interval_s"])):
        at = recorded[field]
        if at is None:
            reasons.append("backup_" + field.removeprefix("last_") + "_unknown")
        elif not 0 <= now - at <= interval:
            reasons.append("backup_" + field.removeprefix("last_") + "_stale")
    periodic_due = recorded.get("periodic_drill_due")
    if "periodic_drill_status" in recorded:
        reason = ("backup_drill_at_stale" if periodic_due is True else
                  "backup_drill_at_unknown" if periodic_due is None else None)
        if reason is not None and reason not in reasons:
            reasons.append(reason)
    return {"state": "degraded" if reasons else "ok", "reasons": reasons,
            **{key: recorded[key] for key in ("periodic_drill_status", "periodic_drill_due")
               if key in recorded},
            # backup_failed stays the reason; the known fixed code says why
            "failure_code": recorded["last_failure_code"],
            **{key: recorded[key] for key in (
                "last_offsite_at", "last_verify_at", "last_drill_at",
                "last_restore_at", "source_last_successful_run", "max_rpo_seconds")}}


BACKLOG_STALL_S = 6 * 3600  # untouched due work AND no progress this long
DUE_SLACK_S = 900           # next_try this close counts as due (defer cycles)
LOCAL_LLM_DOWN_S = 3600     # llm_down_for_s at or past this, with due work, alerts


_JEV_BLOCK_KINDS = ("payment_required", "no_api_key", "budget_exceeded",
                    "auth_error")


def jev_block_reason(db) -> str | None:
    """Report the last assessment error until later evidence of Jev recovery.

    Only an assessment can raise the alert. A readable assessment found by
    time therefore bounds the id scan, including any later QC recovery."""
    from semantic_qc import JEV_REQUESTS_POSITIVE_SQL, KIND_JEV_HEALTH_RECOVERY

    row = db.execute(
        "SELECT CASE WHEN kind='semantic_assess' THEN json_extract(meta,'$.error_kind') END "
        "FROM artifacts NOT INDEXED WHERE artifact_id>=("
        "SELECT artifact_id FROM artifacts INDEXED BY idx_artifacts_kind_created "
        "WHERE kind='semantic_assess' AND json_valid(meta) ORDER BY created_at DESC LIMIT 1) "
        "AND kind IN ('semantic_assess','extract_qc',?) AND json_valid(meta) "
        "AND (kind='semantic_assess' OR ((kind=? OR json_extract(meta,'$.qc')='done') "
        f"AND {JEV_REQUESTS_POSITIVE_SQL})) ORDER BY artifact_id DESC LIMIT 1",
        (KIND_JEV_HEALTH_RECOVERY, KIND_JEV_HEALTH_RECOVERY)).fetchone()
    kind = row[0] if row else None
    return kind if kind in _JEV_BLOCK_KINDS else None


def _cloud_would_send(settings) -> bool:
    """A sending mode with at least one route and one patient in scope."""
    return (settings["mode"] in ("on", "shadow") and bool(settings["routes"])
            and (settings["project_ids"] is None
                 or bool(set(settings["project_ids"]) - set(settings["exclude_project_ids"]))))


# external_transfer.status() without a record: the review allows every service
_REVIEW_ALLOWS_ALL = {"state": "not_required", "auto_enable": True}


def _jev_would_run(cfg) -> bool:
    """Jev's settings as approval would apply them: a valid mode other than off with a patient in scope.

    Only called while the review holds Jev, and a hold of an omitted mode
    implies a present key, so the key counts as present."""
    import semantic_policy
    settings, errors = semantic_policy.semantic_config(
        cfg, key_present=True, transfer_status=lambda: _REVIEW_ALLOWS_ALL)
    return not errors and settings["mode"] != "off" and settings["project_ids"] != []


def transfer_review_holds(cfg) -> list:
    """Fixed reasons for external sends the facility review record withholds (external_transfer).

    An unreadable record withholds every service, so it is one reason whatever
    is configured. Otherwise a cloud provider or Jev that the recorded review
    does not name is reported when its valid configuration would send with a
    patient in scope once approved; without a record nothing is withheld. An
    explicit mode is reported whether or not its key is present, while an
    omitted mode is held only with a key. A missing key is not a reason here:
    cloud_stop_reason and the Jev block reasons report it once the review
    allows the send."""
    import cloud_policy
    import external_transfer
    import semantic_policy
    if external_transfer.status()["state"] == "unreadable":
        return ["external_transfer_unreadable"]
    if not cfg:
        return []   # an unreadable config keeps every external route off
    reasons = []
    _, errors, held = cloud_policy.resolve_selection(cfg)
    # an omitted mode is held only with a key, and an explicit mode ignores
    # key_present, so this is the configuration as approval would apply it
    if held and not errors and _cloud_would_send(cloud_policy.cloud_config(cfg, key_present=True)[0]):
        reasons.append("cloud_llm_provider_not_approved")
    if semantic_policy.runtime_review_held(cfg) and _jev_would_run(cfg):
        reasons.append("semantic_jev_provider_not_approved")
    return reasons


def cloud_stop_reason(db, cfg) -> str | None:
    """Observe a configured provider's durable stop without probing it or reading source bodies."""
    from types import SimpleNamespace
    import cloud_policy
    # an unreadable config ({}) keeps the route off (cloud_inference.resolve_cloud_settings)
    settings, errors = cloud_policy.resolve_settings(cfg) if cfg else cloud_policy.cloud_config({})
    if errors or not _cloud_would_send(settings):
        return None
    key_present = bool(cloud_policy.provider_key(settings["provider"]))
    reason = cloud_policy.global_block_reason(SimpleNamespace(db=db), model=settings["model"])
    if reason == "paused":
        # a human stop is intended; the stop a database restore left needs a human
        return "restore_paused" if cloud_policy.restore_paused(db) else None
    if not key_present:
        return "no_api_key"
    if reason is None:
        return None
    return reason if reason in ("auth_error", "payment_required", "pricing_unverified") else "circuit_open"


def carried_since(key: str, active: bool, now: float) -> float | None:
    """Start of a condition observed on every health write since: the
    previous health block's mark while it held, else now; None when the
    condition is absent (the episode ends)."""
    if not active:
        return None
    marks = prev_health().get("stall_marks")
    at = marks.get(key) if isinstance(marks, dict) else None
    return at if finite_number(at) and 0 <= at <= now else now


def access_log_health(data_dir: str) -> dict:
    """Whether the newest access-log append failed (access_log.failure), without reading the log.

    The adapters withhold patient answers they cannot record; only this
    note, written by the failed append, tells the operator so."""
    import access_log
    note = access_log.failure(data_dir)
    if note is None:
        return {"state": "ok", "code": None, "since": None}
    return {"state": "failing", "code": note["code"], "since": note["since"]}


def watcher_health(data_dir: str, cfg, now: float) -> dict:
    """Is the independent watcher itself still observing?

    Nothing else reads its status file, so a watcher that never starts, hangs
    or cannot save would leave every later incident unannounced. The bound is
    the watcher's own staleness rule for this producer (freshness_deadline):
    six missed 300 s watcher runs by default. A status that was never written
    or cannot be read is given the same time before it counts as stalled."""
    deadline = freshness_deadline(cfg if isinstance(cfg, dict) else {})
    path = os.path.join(data_dir, os.path.basename(WATCH_STATUS_REL))
    watched = None
    try:
        doc = safe_io.read_json_nofollow(path, STATUS_MAX_BYTES)
        watched = doc.get("watched_at") if isinstance(doc, dict) else None
        state = "unreadable"
        if finite_number(watched) and watched <= now + RUN_GRACE_S:
            state = "ok" if now - watched <= deadline else "stale"
    except FileNotFoundError:
        state = "unreadable" if os.path.lexists(path) else "missing"
    except (OSError, ValueError, RecursionError):
        state = "unreadable"
    since = carried_since("health_watch_bad_since", state != "ok", now)
    block = {"state": state, "deadline_s": deadline, "observed_at": now, "bad_since": since,
             "watched_at": watched if state in ("ok", "stale") else None,
             "stalled": state == "stale" or (since is not None and now - since >= deadline)}
    return block


def backlog_stalls(db, cfg, now: float, *, marks: dict | None = None,
                   observation: dict | None = None, checkpoint=None) -> list:
    """Degraded reasons for work that silently stopped moving. Each
    check is gated on its feature being enabled and needs BOTH old
    waiting work and no completion inside the window, so a large but
    draining backlog (or an idle system) never trips it.
    - external sends the facility review withholds, and an unreadable
      review record (transfer_review_holds): nothing else would say that
      a configured provider or Jev is not being used.
    - card_delivery_stalled: a queued render on the active interactive
      transport not picked up for CARD_STALL_S (worker down/denied).
    - local_llm_down: local-model work (semantic jobs or pending legacy
      extraction) is due while the LLM lane's own health record says the
      local LLM has been down for LOCAL_LLM_DOWN_S (deferred jobs never
      fail, so nothing else would say so).
    - semantic_backlog_stalled: semantic mode on, no semantic job done
      for BACKLOG_STALL_S while due jobs existed throughout that window
      (tracked across health writes, independent of updated_at: a
      drainer that only defers keeps refreshing updated_at), or a due
      pending job untouched for BACKLOG_STALL_S.
    ``marks`` receives the episode start times carried in health.json.
    - extract_backlog_stalled: legacy extraction admitting (fact_source
      legacy), an eligible message without a v4 result stored
      BACKLOG_STALL_S ago with no extract_llm artifact at all, and no
      extract_llm artifact written since. Any attempt (errored, poison,
      older body) counts as started, so permanent failures surfaced
      elsewhere never pin this on."""
    import notify_scope
    import notify_spool
    import semantic_policy
    from mcs_queries import current_v4_id

    def _phase(name):
        # Phase transitions double as observation checkpoints: non-SQL work
        # (file scans, worker diagnosis) never reaches the SQLite progress
        # handler, so this is the only bound that can stop it.
        if checkpoint is not None:
            checkpoint()
        if observation is not None:
            observation["phase"] = name

    reasons = []
    _phase("cloud_policy")
    cloud_reason = cloud_stop_reason(db, cfg)
    if cloud_reason:
        reasons.append(f"cloud_llm_{cloud_reason}")
    _phase("transfer_review")
    reasons.extend(transfer_review_holds(cfg))
    if notify_scope.interactive_enabled(cfg):
        import card_worker_status
        transport = notify_scope.active_transport(cfg)
        _phase("card_queue_oldest")
        oldest = db.execute(
            "SELECT MIN(created_at) FROM notification_renders "
            "WHERE state='queued' AND transport=?",
            (transport,)).fetchone()[0]
        # Progress reads only matter once a queued render is old; a recent
        # whole-render delivery already proves the transport is moving, so
        # the per-part JOIN is skipped in that case.
        if oldest is not None and now - oldest > CARD_STALL_S:
            _phase("card_render_progress")
            progress = db.execute(
                "SELECT MAX(updated_at) FROM notification_renders "
                "WHERE state='delivered' AND transport=?",
                (transport,)).fetchone()[0]
            if progress is not None and progress <= now and now - progress <= CARD_STALL_S:
                latest_progress = progress
            else:
                _phase("card_part_progress")
                part_progress = db.execute(
                    "SELECT MAX(p.updated_at) FROM notification_render_parts p "
                    "JOIN notification_renders r ON r.delivery_id=p.delivery_id "
                    "WHERE p.state='delivered' AND r.transport=?",
                    (transport,)).fetchone()[0]
                latest_progress = max((v for v in (progress, part_progress)
                                       if v is not None and v <= now), default=None)
            if latest_progress is None or now - latest_progress > CARD_STALL_S:
                reasons.append("card_delivery_stalled")
                worker = card_worker_status.diagnose(notify_spool.data_root(db), cfg)
                if worker["state"] in ("unknown", "disabled"):
                    reasons.append(worker["reason"])
        _phase("card_worker_restart")
        if ("worker_restart_required" not in reasons
                and card_worker_status.restart_overdue(notify_spool.data_root(db), cfg, now)):
            reasons.append("worker_restart_required")
        _phase("card_restore_holds")
        if db.execute("SELECT 1 FROM notification_restore_holds "
                      "WHERE released_at IS NULL LIMIT 1").fetchone():
            reasons.append("restore_delivery_held")
    marks = {} if marks is None else marks
    window = now - BACKLOG_STALL_S
    scfg, errors = semantic_policy.runtime_config(cfg)

    def llm_due() -> bool:
        """Work that needs the local model is waiting: due semantic jobs
        (a reader of their results enabled) or legacy extraction pending (fact_source not
        canonical — the default semantic-off install has no fetch_jobs
        for it). extract_qc is Jev-only and never counts. Evaluated
        lazily: the legacy probe walks eligible messages."""
        # due "now or within the slack": a deferring drainer keeps pushing
        # next_try a minute ahead, which must still read as waiting work
        _phase("llm_due_semantic")
        if not errors and semantic_policy.primary_verdicts_consumed(scfg) and db.execute(
                "SELECT 1 FROM fetch_jobs WHERE kind='semantic' "
                "AND state='pending' AND next_try<=? LIMIT 1",
                (now + DUE_SLACK_S,)).fetchone() is not None:
            return True
        if errors or scfg["fact_source"] == "canonical":
            return False
        # extract_llm's own pending predicate, minus exhausted rows
        import extract_llm
        import upgrade_scope
        _phase("llm_due_extract")
        scope = upgrade_scope.resolve(cfg)
        if scope.error:
            raise ValueError("extract_upgrade_scope_unverified")
        scope_sql = upgrade_scope.selection_sql(scope, "llm")
        return db.execute(
            f"SELECT 1 FROM messages m WHERE {extract_llm.pending_pred(db)} "
            "AND COALESCE((SELECT MAX(COALESCE(json_extract(e.meta,"
            f"'$.attempts'),0)) {extract_llm._ERROR_ROWS_SQL}), 0) < 5 "
            + scope_sql + " LIMIT 1").fetchone() is not None

    # the LLM lane's own health record (llm_health.json): None means
    # unknown or healthy and never alerts
    _phase("llm_lane_record")
    try:
        seconds = llm_availability.llm_down_for_s(db, now=now)
    except Exception:
        seconds = None
    marks["llm_down_since"] = None   # kept in health.json for older readers
    if (finite_number(seconds) and seconds >= LOCAL_LLM_DOWN_S
            and llm_due()):
        reasons.append("local_llm_down")
    if errors:
        return reasons   # reported as stage errors; admission is closed
    _phase("jev_block")
    blocked = jev_block_reason(db) if scfg["mode"] != "off" else None
    if blocked:
        # the cause is known and external — name it. A live drainer keeps
        # touching due jobs while it waits, so the generic stall below
        # still only fires when the drainer itself stopped.
        reasons.append(f"semantic_jev_{blocked}")
    # Semantic jobs nobody reads stay queued unrun: they are not a stalled backlog.
    sem_on = semantic_policy.primary_verdicts_consumed(scfg)
    _phase("semantic_backlog")
    due = sem_on and db.execute(
        "SELECT 1 FROM fetch_jobs WHERE kind='semantic' "
        "AND state='pending' AND next_try<=? LIMIT 1",
        (now + DUE_SLACK_S,)).fetchone() is not None
    due_since = carried_since("semantic_due_since", due, now)
    marks["semantic_due_since"] = due_since
    if due and not db.execute(
            "SELECT 1 FROM fetch_jobs WHERE kind='semantic' "
            "AND state='done' AND updated_at>=? LIMIT 1",
            (window,)).fetchone() and (
            (due_since is not None and due_since < window)
            or db.execute(
                "SELECT 1 FROM fetch_jobs WHERE kind='semantic' "
                "AND state='pending' AND next_try<=? AND updated_at<? LIMIT 1",
                (now, window)).fetchone()):
        reasons.append("semantic_backlog_stalled")
    if scfg["fact_source"] != "canonical":
        _phase("extract_backlog")
        newest = db.execute(
            "SELECT created_at FROM artifacts WHERE kind='extract_llm' "
            "ORDER BY artifact_id DESC LIMIT 1").fetchone()
        if (newest is None or (newest[0] or 0) < window) and db.execute(
                f"SELECT 1 FROM messages m WHERE {ELIGIBLE_MESSAGE} "
                "AND m.first_seen < ? AND NOT EXISTS(SELECT 1 FROM artifacts a "
                "  WHERE a.kind='extract_llm' AND a.message_id=m.message_id) "
                f"AND {current_v4_id()} IS NULL LIMIT 1",
                (window,)).fetchone():
            reasons.append("extract_backlog_stalled")
    return reasons


def semantic_stall_detail(db, now: float, *, seconds=None) -> dict:
    """Counts that explain a semantic stall (never part of its verdict):
    pending user-facing vs reprocess-only jobs, and the resident lanes'
    last-24 h semantic turns that found the run lock busy. None = unread."""
    from semantic_due_selection import _ARRIVAL_FIRST_SQL
    try:
        user_facing, reprocess = bounded_health_read(db, lambda _check: db.execute(
            f"SELECT COALESCE(SUM({_ARRIVAL_FIRST_SQL}=0),0), "
            # CASE order keeps json_extract away from malformed payloads
            "COALESCE(SUM(CASE WHEN NOT json_valid(payload) THEN 0 "
            "WHEN COALESCE(json_extract(payload,'$.reprocess_only'),0)=1 THEN 1 ELSE 0 END),0) "
            "FROM fetch_jobs WHERE kind='semantic' AND state='pending'").fetchone(),
            seconds=seconds)
    except Exception:
        user_facing = reprocess = None
    try:
        turns = llm_availability.semantic_turns_24h(db, now=now)
    except Exception:
        turns = None
    return {"user_facing_pending": user_facing, "reprocess_pending": reprocess,
            "resident_turns_24h": turns}


HEALTH_OBSERVATION_S = 0.25
NOTIFICATION_OBSERVATION_S = 2.0
HEALTH_SQL_BUDGET_S = 30.0  # one shared window for every SQL read build_health owns
HEALTH_OBSERVATION_ITEMS = 10002  # 10,000 rows plus the two boundary checks
HEALTH_OBSERVATION_ROW_BYTES = 2 * 1024 * 1024


def bounded_health_read(db, read, seconds=None, *, observation=None):
    """Bound additive reads on the tick-owned connection; preserve its transaction.

    ``observation["phase"]`` records the operation active when a stop is detected.
    """
    seconds = HEALTH_OBSERVATION_S if seconds is None else seconds  # read at call time
    started = time.monotonic()
    deadline = started + seconds

    def sampled(at, stop=None):
        if observation is not None:
            observation.update(elapsed_s=round(max(0.0, at - started), 6),
                               remaining_s=round(max(0.0, deadline - at), 6))
            if stop is not None:
                observation["stop"] = stop

    if observation is not None:
        observation.update(phase="connection_setup", budget_s=max(0.0, seconds),
                           stop="read_unavailable")
    # a depleted window starts no read at all — the callback, the SQL and
    # the savepoint all stay untouched so the tick can finish on time
    at = time.monotonic()
    sampled(at)
    if at >= deadline:
        sampled(at, "budget_exhausted")
        raise RuntimeError("observation_limit")
    items = 0

    def checkpoint():
        nonlocal items
        items += 1
        at = time.monotonic()
        if at >= deadline or items > HEALTH_OBSERVATION_ITEMS:
            sampled(at, "time_limit" if at >= deadline else "item_limit")
            raise RuntimeError("observation_limit")

    def progress():
        at = time.monotonic()
        expired = at >= deadline
        if expired:
            sampled(at, "time_limit")
        return int(expired)

    # This connection has no long-lived progress handler. Backup and detailed
    # observer handlers belong to their own connections, not the tick db.
    previous_limit = db.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
    previous_wait = db.execute("PRAGMA busy_timeout").fetchone()[0]
    savepoint = False
    try:
        db.execute(f"PRAGMA busy_timeout={min(previous_wait, int(seconds * 1000))}")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH,
                    min(previous_limit, HEALTH_OBSERVATION_ROW_BYTES))
        db.execute("SAVEPOINT mcs_health_observation")
        savepoint = True
        db.set_progress_handler(progress, 1000)
        value = read(checkpoint)
        at = time.monotonic()
        sampled(at, "time_limit" if at >= deadline else "complete")
        if at >= deadline:
            raise RuntimeError("observation_limit")
        return value
    except Exception as exc:
        if observation is not None:
            try:
                # SQLite exposes stable numeric codes; never copy exception text.
                code = getattr(exc, "sqlite_errorcode", None)
                code = code & 255 if type(code) is int else None
                stop = {sqlite3.SQLITE_TOOBIG: "row_size_limit",
                        sqlite3.SQLITE_BUSY: "storage_busy",
                        sqlite3.SQLITE_LOCKED: "storage_busy"}.get(code)
                sampled(time.monotonic(), stop)
            except Exception:
                # Optional diagnostics must not replace the read failure or cleanup.
                pass
        raise
    finally:
        try:
            db.set_progress_handler(None, 0)
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, previous_limit)
            try:
                if savepoint:
                    db.execute("RELEASE mcs_health_observation")
            finally:
                # A failed RELEASE must not leave the tick connection's short wait behind.
                db.execute(f"PRAGMA busy_timeout={previous_wait}")
        except Exception:
            if observation is not None:
                observation.update(phase="connection_cleanup", stop="read_unavailable")
            raise


def collection_diagnostics_health(db, errors, now, seconds=None):
    """Observe collection details within the existing reader budget without changing the verdict."""
    import collection_diagnostics as diagnostics
    try:
        incomplete = bounded_health_read(
            db, lambda checkpoint: diagnostics.incomplete_counts(db, now, checkpoint),
            seconds=HEALTH_OBSERVATION_S if seconds is None else min(seconds, HEALTH_OBSERVATION_S))
    except (sqlite3.Error, RuntimeError, ValueError, TypeError):
        incomplete = diagnostics.unknown_incomplete()
    return {"observed_at": now, "errors": diagnostics.error_counts(errors), "incomplete": incomplete}


def pending_health(db, now, seconds=None):
    """Use the same streamed population for counts and reasons, or keep the old count."""
    import notify_scope
    try:
        breakdown = bounded_health_read(
            db, lambda check: notify_scope.pending_breakdown(db, now, checkpoint=check),
            seconds=None if seconds is None else min(seconds, HEALTH_OBSERVATION_S))
    except Exception:
        # Optional diagnostics must not hide a real count failure: a real
        # SQLite error still propagates through the existing health path;
        # only a bound stop reports an honest unknown.
        try:
            row = bounded_health_read(
                db, lambda _check: db.execute(
                    "SELECT COUNT(*) c,MIN(created_at) o FROM notify_outbox WHERE "
                    + notify_scope.OUTBOX_PENDING_WHERE, (now,)).fetchone(),
                seconds=seconds)
        except Exception as exc:
            if _observation_failure(exc) != "observation_limit":
                raise
            return {"pending": None, "oldest_age_s": None,
                    "pending_by_reason": {"status": "unavailable", "observed_at": now,
                                          "reason": "observation_limit"}}
        return {"pending": row["c"],
                "oldest_age_s": round(now - row["o"], 1) if row["o"] else 0,
                "pending_by_reason": {"status": "unavailable", "observed_at": now,
                                      "reason": "observation_unavailable"}}
    return {"pending": breakdown["total"],
            "oldest_age_s": (round(breakdown["oldest_age_s"], 1)
                             if breakdown["oldest_age_s"] is not None else
                             0 if breakdown["total"] == 0 else None),
            "pending_by_reason": {**breakdown, "status": "recorded", "observed_at": now}}


PATIENT_CONTEXT_S = 10.0    # one bounded count per COVERAGE_COUNT_S; production-scale correlated counts exceed 2s
_PATIENT_CONTEXT_COUNTS = ("published", "active_patients", "extraction_complete",
                           "focus_eligible", "focus_targets", "invalid_rows")


def _observation_failure(exc) -> str:
    """A read stopped by its bound is 'observation_limit'; any other failure is unavailable."""
    limited = str(exc) == "observation_limit" or (
        isinstance(exc, sqlite3.OperationalError) and "interrupt" in str(exc))
    return "observation_limit" if limited else "observation_unavailable"


def patient_context_health(db, checked_cfg, now, source, seconds=None) -> dict:
    """Counts only, never patients: context refresh lane outcomes, extraction-complete
    and patient-focus counts, stored published contexts. Counts are reused for
    COVERAGE_COUNT_S on the same db and extraction generation; publication is
    always read from the current checked config (None when unchecked). When a
    refresh fails, the last recorded counts of the same db and generation are
    carried as 'stale_measurement' with their own observed_at for at most
    PATIENT_CONTEXT_CARRY_S, and every later pass retries; otherwise the block
    is 'unknown', never zero."""
    import extract_llm
    import patient_context_refresh
    publication = patient_context_refresh.options(checked_cfg)["publication"] if checked_cfg is not None else None
    key = {"source": source, "extract_version": extract_llm.EXTRACT_VERSION}
    prev = prev_health().get("patient_context")
    if not (isinstance(prev, dict) and prev.get("status") in ("recorded", "stale_measurement")
            and all(prev.get(k) == v for k, v in key.items())
            and all(type(prev.get(k)) is int and prev[k] >= 0 for k in _PATIENT_CONTEXT_COUNTS)):
        prev = None
    if (prev is not None and prev["status"] == "recorded" and finite_number(prev.get("observed_at"))
            and 0 <= now - prev["observed_at"] < COVERAGE_COUNT_S):
        return {**prev, "publication": publication}
    try:
        counts = bounded_health_read(db, lambda _check: {
            **patient_context_refresh.lane_metrics(db), **extract_llm.patient_progress_counts(db)},
            seconds=min(PATIENT_CONTEXT_S, seconds) if seconds is not None else PATIENT_CONTEXT_S)
    except Exception as exc:
        unknown = {"status": "unknown", "observed_at": now, "reason": _observation_failure(exc)}
        return {**carried_measurement(unknown, prev, now, max_age_s=PATIENT_CONTEXT_CARRY_S,
                                      reasons=("observation_limit", "observation_unavailable")),
                "publication": publication}
    return {**counts, "publication": publication, "status": "recorded",
            "observed_at": now, **key}


def part_holds_health(db, now, seconds=None) -> dict:
    """Held/unknown notification parts by fixed reason and retained specs (counts only)."""
    import notify_recovery
    try:
        report = bounded_health_read(db, lambda _check: notify_recovery.part_hold_report(db),
                                     seconds=NOTIFICATION_OBSERVATION_S if seconds is None
                                     else min(seconds, NOTIFICATION_OBSERVATION_S))
    except Exception as exc:
        return {"status": "unknown", "observed_at": now, "reason": _observation_failure(exc)}
    return {**report, "status": "recorded", "observed_at": now}


def incomplete_parts_health(db, now, cfg=None, seconds=None, active_rows=None) -> dict:
    """Observe unfinished notification counts within the existing reader budget.

    ``active_rows``, when a list, is extended only after a complete read with
    the active rows that read counted; a stopped read leaves it untouched.
    On failure ``observation["phase"]`` names the operation active when the
    stop was detected."""
    import notify_scope
    collected = []
    sink = {} if active_rows is None else {"active_rows": collected}
    observation = {}
    try:
        report = bounded_health_read(
            db, lambda check: notify_scope.incomplete_parts_health(
                db, now, cfg, observation=observation, checkpoint=check, **sink),
            seconds=NOTIFICATION_OBSERVATION_S if seconds is None
            else min(seconds, NOTIFICATION_OBSERVATION_S),
            observation=observation)
        if active_rows is not None:
            active_rows.extend(collected)
    except Exception as exc:
        return {"total": None, "cards": None,
                "by_state": dict.fromkeys(("pending", "unknown", "not_sent", "held")),
                "by_plan": dict.fromkeys(("current", "superseded")),
                "oldest_age_s": None, "observed_at": now,
                "status": "unknown", "reason": _observation_failure(exc),
                "observation": observation}
    return {**report, "status": "recorded"}


RECOVERY_BREAKDOWN_S = 1.0


def incomplete_parts_breakdown_health(db, parts, active_rows, cfg, now, seconds=None):
    """Counts only: active unfinished parts by fixed code and applicable recovery plan.

    Classifies ``active_rows``, the rows the verdict's own read counted, so the
    unfinished-part scan and tracking-ack reproof are not repeated here. Runs
    in its own bounded window after every other observation and never changes
    the incomplete-part verdict. Omitted when the measured report is not
    current or has no active unknown/not_sent/held part; a stopped read is
    'unknown' with no counts, never zero."""
    import notify_recovery_breakdown
    active = parts.get("active_by_state") if parts.get("status") == "recorded" else None
    if not isinstance(active, dict) or not any(active.get(state) for state in
                                               notify_recovery_breakdown.CLASSIFIED_STATES):
        return None
    try:
        report = bounded_health_read(
            db, lambda check: notify_recovery_breakdown.recovery_breakdown(
                db, cfg, active_rows, checkpoint=check),
            seconds=RECOVERY_BREAKDOWN_S if seconds is None else min(seconds, RECOVERY_BREAKDOWN_S))
    except Exception as exc:
        return {"status": "unknown", "reason": _observation_failure(exc), "observed_at": now}
    # Never publish counts for a population other than the one the verdict
    # measured (e.g. rows that were not handed over with the report).
    if (report["total"] != sum(active.get(state) or 0 for state in notify_recovery_breakdown.CLASSIFIED_STATES)
            or report["pending_not_classified"] != (active.get("pending") or 0)):
        return {"status": "unknown", "reason": "population_mismatch", "observed_at": now}
    return {**report, "observed_at": now}


def delivery_latency_health(db, cfg, now, seconds) -> dict:
    """Sample delivery latency apart from the card verdict, so a slow sample hides no counts."""
    import notify_scope
    try:
        return bounded_health_read(db, lambda _check: notify_scope._delivery_latency(
            db, notify_scope.retired_transports(cfg), now), seconds=seconds)
    except Exception as exc:
        return {"status": "unavailable", "observed_at": now, "reason": _observation_failure(exc)}


def carried_measurement(current: dict, previous, now: float, *, max_age_s=CARD_STALL_S,
                        reasons=("observation_limit",)) -> dict:
    """Keep the previous complete measurement, marked stale, when this read failed for one of ``reasons``.

    The carried value expires ``max_age_s`` after its own observation."""
    if current.get("status") != "unknown" or current.get("reason") not in reasons:
        return current
    observed = previous.get("observed_at") if isinstance(previous, dict) else None
    if (previous is None or previous.get("status") not in (None, "recorded", "stale_measurement")
            or not finite_number(observed) or not 0 <= now - observed <= max_age_s
            # every field the unknown block would publish must be carried;
            # observation is this read's own stop diagnostic, not carried data
            or any(k not in previous for k in current
                   if k not in ("status", "reason", "observation"))):
        return current
    # The original observed_at is kept so chained carries still expire.
    return {**previous, **{k: current[k] for k in ("observation",) if k in current},
            "status": "stale_measurement", "reason": current["reason"],
            "age_s": round(now - observed, 1)}


def build_health(db, result: dict, status: str,
            run_id: int | None = None, *, cfg: dict | None = None,
            deadline: float | None = None) -> dict:
    """Per-subsystem machine-readable state: collection completeness,
    notification completion, extract/QC backlog lag, and current
    extraction-generation coverage. Observations expose only counts,
    fixed reasons and timestamps. Notification freshness checks may read
    bounded source rows; no source body is included in the report.
    `run_id` binds this evidence to the source run that produced it.
    `deadline` (monotonic, e.g. the watchdog's hard deadline) bounds every
    observation together with the shared pool — past it each section must
    report honest unknown, never keep reading while the process is killed."""
    import extract_llm
    import notify_scope
    from mcs_queries import current_extract_pred, json_or_null
    now = time.time()
    # Every SQL read this build owns shares one window; a slow table spends
    # the pool and later sections report honest 'unknown' instead of
    # stalling the tick past the watchdog's patience. The caller's hard
    # deadline caps the same window — a read started with ten seconds left
    # never claims a fresh thirty.
    observation_end = time.monotonic() + HEALTH_SQL_BUDGET_S
    if deadline is not None:
        observation_end = min(observation_end, deadline)

    def remaining():
        return max(0.0, observation_end - time.monotonic())

    notify_res = result.get("notify") or {}
    notify_state = ("incomplete"
                    if notify_res.get("failed") or notify_res.get("skipped")
                    else "parked" if notify_res.get("parked") else "ok")
    # a signal digest scheduled interval_h ahead and never attempted is
    # waiting by design, not pending delivery — everything else counts
    # from its creation, including retries with a future next_try
    card_observation = {}
    card_started = time.monotonic()
    try:
        cards_health = bounded_health_read(
            db, lambda _check: notify_scope.health_cards(db, cfg, observation=card_observation),
            seconds=min(NOTIFICATION_OBSERVATION_S, remaining()),
            observation=card_observation)
    except Exception as exc:
        cards_health = dict.fromkeys((
            "pending", "delivered", "update_failed", "delivery_unknown", "message_deleted",
            "revoked", "oldest_pending_age_s", "layout_inventory", "unknown_parts",
            "recovery_parts", "unknown_part_resolution", "renders_queued", "renders_unknown", "attempts_unsettled",
            "retired_unsettled", "retired_items", "oldest_unsettled_age_s", "unsettled",
            "last_delivered_at"))
        cards_health.update(status="unknown", observed_at=now, reason=_observation_failure(exc),
                            completion={"status": "unknown", "observed_at": now,
                                        "reason": _observation_failure(exc)})
        if card_observation.get("stop") == "complete":
            card_observation["stop"] = "read_unavailable"
    else:
        cards_health["observed_at"] = now
        if isinstance(cards_health.get("completion"), dict):
            # Only what is left of the same card window: the sample never adds time.
            cards_health["completion"]["latency"] = delivery_latency_health(
                db, cfg, now, min(remaining(), max(0.0, NOTIFICATION_OBSERVATION_S
                                                   - (time.monotonic() - card_started))))
    cards_health["observation"] = card_observation
    cards_health = carried_measurement(cards_health, prev_health().get("cards"), now)
    cards_unknown = cards_health.get("status") == "unknown"
    previous_notify = prev_health().get("notify")
    active_part_rows = []
    incomplete_parts = carried_measurement(
        incomplete_parts_health(db, now, cfg, seconds=min(NOTIFICATION_OBSERVATION_S, remaining()),
                                active_rows=active_part_rows),
        previous_notify.get("incomplete_parts") if isinstance(previous_notify, dict) else None, now)
    # an unmeasurable read is not unfinished work: it is reported under its
    # own reason, never as a measured count of incomplete parts
    parts_unmeasured = incomplete_parts['status'] == 'unknown'
    parts_incomplete = not parts_unmeasured and (bool(
        incomplete_parts.get('active_total', incomplete_parts['total'])) or bool(
        incomplete_parts.get('unknown_parts_total', 0)))
    part_holds = part_holds_health(db, now, seconds=min(NOTIFICATION_OBSERVATION_S, remaining()))
    outbox = pending_health(db, now, seconds=remaining())
    # an unmeasurable pending count can never read as delivered work
    pending_unknown = outbox["pending"] is None
    if pending_unknown:
        notify_state = "incomplete"
    retired = notify_scope.retired_transports(cfg)
    marks = ",".join("?" * len(retired))
    # Preserve retired receipts while excluding only events whose sealed
    # batches all belong to retired transports from live held work.
    on_retired = (
        "o.route='interactive' AND EXISTS(SELECT 1 FROM "
        "notification_intent_batches b WHERE b.event_id=o.event_id "
        f"AND b.transport IN ({marks})) AND NOT EXISTS(SELECT 1 FROM "
        "notification_intent_batches b WHERE b.event_id=o.event_id "
        f"AND b.transport NOT IN ({marks}))") if retired else "0"
    try:
        _held_rows = bounded_health_read(db, lambda _check: db.execute(f"""
          SELECT CASE
            WHEN code IN ('send_outcome_unknown','restore_text_unverified',
                          'payload_or_progress_invalid','delivery_changed',
                          'deferred_after_partial','policy_changed','stale_after_partial',
                          'send_usage','pre_send_failure','internal_failure',
                          'payload_invalid','resend_exhausted','dispatch_failed',
                          'restore_hold','restore_unlinked')
              THEN code
            WHEN code IS NULL THEN 'not_recorded'
            ELSE 'unknown'
          END AS reason, retired, COUNT(*) AS count
          FROM (
            SELECT json_extract({json_or_null('o.progress')},'$.hold_reason') AS code,
                   ({on_retired}) AS retired
            FROM notify_outbox o WHERE state='failed' AND next_try IS NULL
          ) GROUP BY reason, retired ORDER BY reason
        """, retired * 2).fetchall(), seconds=remaining())
    except Exception as exc:
        held = None
        retired_held = None
        held_reasons = {"status": "unknown", "observed_at": now,
                        "reason": _observation_failure(exc)}
    else:
        held_reasons = {}
        retired_held = 0
        for row in _held_rows:
            if row["retired"]:
                retired_held += row["count"]
            else:
                held_reasons[row["reason"]] = row["count"]
        held = sum(held_reasons.values())
    # an unmeasurable held queue can never read as delivered work
    if held is None:
        notify_state = "incomplete"
    # held sends keep their posts' attachments past retention; old ones
    # are counted so files kept for them never sit on disk unnoticed
    held_pins = {"count": 0, "bytes": 0}
    if held:
        notify_state = "incomplete"
        try:
            held_pins = bounded_health_read(
                db, lambda _check: maintenance.held_pinned_attachments(db, now),
                seconds=remaining())
        except Exception:
            held_pins = {"count": None, "bytes": None}
    try:
        _pending_rows = bounded_health_read(db, lambda _check: (
            db.execute(
                "SELECT COUNT(*) c, MIN(created_at) o FROM fetch_jobs "
                "WHERE kind='semantic' AND state='pending'").fetchone(),
            db.execute(
                "SELECT COUNT(*) c, MIN(created_at) o FROM fetch_jobs "
                "WHERE kind='extract_qc' AND state='pending'").fetchone()),
            seconds=remaining())
    except Exception:
        _pending_rows = None
    semantic_detail = semantic_stall_detail(db, now, seconds=remaining())
    source = ledger_key(db)
    coverage = cached_coverage(extract_llm.EXTRACT_VERSION, now, source)
    if coverage is None:
        try:
            # join from the rare artifact side: an EXISTS per eligible
            # message scans the whole table on any data shape
            poison, total, current = bounded_health_read(db, lambda _check: (
                db.execute(
                    f"SELECT COUNT(DISTINCT bad.message_id) FROM artifacts bad "
                    "JOIN messages m ON m.message_id=bad.message_id "
                    "WHERE bad.kind='extract_llm' AND NOT json_valid(bad.meta) "
                    f"AND {ELIGIBLE_MESSAGE}").fetchone()[0],
                db.execute(
                    f"SELECT COUNT(*) FROM messages m WHERE {ELIGIBLE_MESSAGE}"
                ).fetchone()[0],
                db.execute(f"""
                  SELECT COUNT(DISTINCT m.message_id) FROM artifacts a
                    JOIN messages m ON m.message_id=a.message_id
                    WHERE a.kind='extract_llm' AND {ELIGIBLE_MESSAGE}
                      {current_extract_pred('a', 'm')}
                      AND json_extract({json_or_null('a.meta')},'$.extract_version')=?
                """, (extract_llm.EXTRACT_VERSION,)).fetchone()[0]),
                seconds=remaining())
        except Exception as exc:
            coverage = {
                "extract_version": extract_llm.EXTRACT_VERSION,
                "current": None, "eligible": None, "poison_gated": None,
                "ratio": None, "counted_at": None, "source": source,
                "status": "unknown", "reason": _observation_failure(exc)}
        else:
            coverage = {
                "extract_version": extract_llm.EXTRACT_VERSION,
                "current": current, "eligible": total,
                "poison_gated": poison,
                "ratio": round(current / total, 4) if total else None,
                "counted_at": now, "source": source, "status": "recorded"}
    coll = collection(result)
    try:
        unstored_state = 'present' if bounded_health_read(
            db, lambda _check: semantic_intake_hold.unstored_epoch(db),
            seconds=remaining()) else 'none_observed'
    except Exception:
        unstored_state = 'unverified'
    previous_intake = prev_health()
    diagnostic_unpersisted = (any(
        isinstance(error, str) and ': semantic_intake_diagnostic_unpersisted' in error
        for error in result.get('errors', ()))
        or previous_intake.get('semantic_intake_diagnostic_unpersisted') is True
        and previous_intake.get('semantic_intake_source') == source)
    if diagnostic_unpersisted:
        unstored_state = 'unverified'
    if unstored_state != 'none_observed':
        coll['collection'] = 'incomplete'
    free_mb = attachment_free_mb()
    if parts_incomplete or parts_unmeasured or cards_unknown:
        notify_state = "incomplete"
    # Itemized attention separates synthetic job and delivery populations;
    # an aggregate status alone cannot identify which saved work needs review.
    # Three separate signals: fresh failures (24h), due-but-never-
    # picked rows (updated_at==created_at — attempts alone cannot tell
    # starvation from healthy rotation jobs like reconcile, which
    # progress by payload page with attempts=0), and old unsettled
    # deliveries. Informational only — 'overall' keeps its own rules.
    try:
        _failed_rows, _unstarted_rows = bounded_health_read(db, lambda _check: (
            db.execute(
                "SELECT kind,COUNT(*) c,MAX(updated_at) u FROM fetch_jobs "
                "WHERE state='failed' AND updated_at>=? GROUP BY kind",
                (now - 86400,)).fetchall(),
            db.execute(
                "SELECT kind,COUNT(*) c,MIN(created_at) o "
                "FROM fetch_jobs WHERE state='pending' "
                # extract_claim and patient quality claim rows are leases,
                # not work — an expired one is a released claim awaiting sweep
                "AND kind NOT IN ('extract_claim','patient_context_summary_quality_claim') "
                "AND COALESCE(attempts,0)=0 AND updated_at<=created_at "
                "AND next_try<=? GROUP BY kind", (now,)).fetchall()),
            seconds=remaining())
    except Exception as exc:
        attention = {"status": "unknown", "observed_at": now,
                     "reason": _observation_failure(exc)}
    else:
        attention = {
            "failed_jobs_24h": {r["kind"]: r["c"] for r in _failed_rows},
            "failed_jobs_latest_at": max(
                (r["u"] for r in _failed_rows if r["u"] is not None),
                default=None),
            "pending_unstarted": {
                r["kind"]: {"count": r["c"],
                            "oldest_age_s": round(now - r["o"], 1)}
                for r in _unstarted_rows},
            "delivery_unsettled": {
                "attempts": cards_health["attempts_unsettled"],
                "oldest_age_s": cards_health["oldest_unsettled_age_s"]},
        }
    checked = isinstance(cfg, dict) and cfg is not CONFIG_NOT_LOADED
    # an unchecked run (no config) carries the episode marks forward
    prev_marks = prev_health().get("stall_marks") if not checked else None
    stall_marks: dict = dict(prev_marks) if isinstance(prev_marks, dict) else {}
    stall_observation: dict = {}
    try:
        stalls = (bounded_health_read(
                      db, lambda _check: backlog_stalls(
                          db, cfg, now, marks=stall_marks, observation=stall_observation,
                          checkpoint=_check),
                      seconds=remaining(), observation=stall_observation)
                  if checked else [])
    except Exception as e:
        # a plain reason code: health_watch validates codes as snake_case
        # and would otherwise drop every reason in the list. An observation
        # failure is not a run error — it must not echo into result["errors"]
        # and double-report as a postprocess stage error; the bounded
        # observation record carries the fixed diagnosis instead.
        stalls = ["stall_check_failed"]
        stall_check = {"status": "unknown", "observed_at": now,
                       "reason": _observation_failure(e),
                       "observation": stall_observation}
        code = getattr(e, "sqlite_errorcode", None)
        if type(code) is int:
            stall_check["sqlite_code"] = code & 255
    else:
        stall_check = {"status": "recorded" if checked else "unknown",
                       "observed_at": now, "observation": stall_observation}
        if not checked:
            stall_check["reason"] = "config_not_loaded"
    errors = result.get("errors") or []
    # A mid-tick mcs/ change is a deploy guard, not a fault: skipped
    # stages rerun next tick on the new code. The run row keeps
    # 'partial' + code_changed for audit, but it must not degrade
    # health or fire a monitoring alert by itself.
    from collection_diagnostics import classify
    recorded_errors = [e for e in errors if e != "code_changed"]
    real_errors = [e for e in recorded_errors if classify(e) not in ("deferred", "reevaluate")]
    overall = ("failed" if status in ("failed", "session_expired")
               else "degraded"
               if (real_errors or coll["collection"] != "ok"
                   or notify_state == "incomplete" or stalls)
               else "ok")
    shadow = result.get("metadata_shadow") or {"mode": "off", "reason": "not_run"}
    shadow_health = {key: shadow[key] for key in (
        "mode", "reason", "due", "fetched", "published", "deferred", "budget_s", "elapsed_s",
        "interval_s", "backoff_s", "deferred_reasons") if key in shadow}
    shadow_health["error_count"] = len(shadow.get("errors") or [])
    run = dict(result.get("run") or {})
    from operational_status import interrupted_runs
    try:
        run["last_interrupt"] = bounded_health_read(
            db, lambda _check: interrupted_runs(db, now=now),
            seconds=min(HEALTH_OBSERVATION_S, remaining()))
    except Exception:
        run["last_interrupt"] = {"status": "unavailable", "observed_at": now,
                                 "reason": "observation_unavailable"}
    if result.get("deferred_stages"):
        run["deferred_stages"] = list(result["deferred_stages"])
    # per-stage elapsed seconds of the latest tick (unlocked model windows
    # included), readable alongside the run log
    stages = result.get("stage_elapsed_s")
    if isinstance(stages, dict):
        run["stage_elapsed_s"] = {
            name: value for name, value in stages.items()
            if type(name) is str and type(value) in (int, float) and math.isfinite(value)}
    from collection_diagnostics import valid_stop
    stop = valid_stop(result.get("stop")) if status in ("failed", "session_expired") else None
    if stop is not None:
        run["stop"] = stop
    run_overdue = run.get("overshoot_s", 0) > 0
    from ledger_audit import guard_status
    try:
        guards = bounded_health_read(db, lambda _check: guard_status(db),
                                     seconds=remaining())
    except Exception:
        # guard_status already fails to this honest 'unverifiable' shape
        guards = {"state": "unknown", "relations": []}
    guard_violations = any(
        relation["existing_count"] or relation["shadow_count"]
        for relation in guards["relations"])
    # no loaded config is no backup evidence — never report it 'disabled'
    backup = (backup_health(cfg or {}, now) if cfg is not CONFIG_NOT_LOADED
              else {"state": "unknown", "reasons": ["config_not_loaded"]})
    try:
        backup["local"] = local_backup.local_backup_status(now=now)
    except Exception:
        backup["local"] = {"state": "unknown", "newest_age_s": None,
                           "observed_at": now}
    backup_bad = backup["state"] not in ("ok", "disabled")
    import notify_spool
    ocr = attachment_ocr_health(notify_spool.data_root(db), cfg if checked else None, now)
    watch = watcher_health(notify_spool.data_root(db), cfg if checked else None, now)
    access = access_log_health(notify_spool.data_root(db))
    access_bad = access["state"] != "ok"
    stall_marks["health_watch_bad_since"] = watch["bad_since"]
    ocr_bad = ocr["state"] not in ("ok", "disabled")
    skipped = result.get("backup_skipped")
    disk_low = attachment_disk_low(free_mb) or skipped == "disk_low"
    # M7: a backup skipped for lack of time is news only once the newest
    # daily copy is older than a day — one late tick is not an incident
    age = local_backup.newest_backup_age_s() if skipped == "deadline" else 0
    backup_deferred = skipped == "deadline" and (age is None or age > 86400)
    # whatever the cause (repeated failures, ticks never reaching housekeeping),
    # a newest daily copy past the overdue age is news; no copy yet is not
    local_age = backup["local"].get("newest_age_s")
    backup_local_overdue = (not backup_deferred and finite_number(local_age)
                            and local_age > local_backup.BACKUP_OVERDUE_S)
    if (run_overdue or guard_violations or backup_bad or ocr_bad
            or backup_deferred or backup_local_overdue or access_bad) and overall == "ok":
        overall = "degraded"
    previous = prev_health()
    last_ok_at = (now if overall == "ok" else previous.get(
        "last_ok_at", previous.get("at") if previous.get("overall") == "ok" else None))
    if (isinstance(last_ok_at, bool)
            or not isinstance(last_ok_at, (int, float))
            or not 0 <= last_ok_at < float("inf")):
        last_ok_at = None
    state_reasons = [
        code for code, present in (
            ("run_failed", status == "failed"),
            ("session_expired", status == "session_expired"),
            ("stage_errors", bool(real_errors)),
            ("code_changed", "code_changed" in errors),
            ("run_deadline_exceeded", run_overdue),
            ("ledger_relation_violations", guard_violations),
            ("backup_not_verified", backup_bad),
            (ocr.get("reason"), ocr_bad),
            ("collection_incomplete", coll["collection"] != "ok"),
            ("notification_failed", bool(notify_res.get("failed"))),
            ("notification_deferred", bool(notify_res.get("skipped"))),
            ("notification_parked", bool(notify_res.get("parked"))),
            ("notification_held", bool(held)),
            ("notification_pending", bool(outbox["pending"])),
            ("notification_pending_unavailable", pending_unknown),
            ("notification_parts_incomplete", parts_incomplete),
            ("notification_parts_unavailable", parts_unmeasured),
            ("notification_cards_unavailable", cards_unknown),
            ("disk_low", disk_low),
            ("backup_deferred_deadline", backup_deferred),
            ("backup_local_overdue", backup_local_overdue),
            ("access_log_unwritable", access_bad),
        ) if present] + stalls
    report = {
        "overall": overall, "run_status": status,
        "last_ok_at": last_ok_at,
        "state_reasons": state_reasons,
        "run_id": run_id,
        "run": run,
        "ledger_guards": guards,
        "backup": backup,
        "attachment_ocr": ocr,
        "access_log": access,
        "at": now,
        "unread_at": unread_at(result, status, now),
        **coll,
        "semantic_intake_unstored": unstored_state,
        "semantic_intake_diagnostic_unpersisted": diagnostic_unpersisted,
        "semantic_intake_source": source,
        "collection_diagnostics": collection_diagnostics_health(
            db, recorded_errors, now, seconds=remaining()),
        "disk_free_mb": round(free_mb) if free_mb is not None else None,
        "disk_low": disk_low,
        "notify": {"state": notify_state,
                   **outbox,
                   "held": held,
                   "held_reasons": held_reasons,
                   "retired_held": retired_held,
                   "held_pinned_attachments": held_pins,
                   "incomplete_parts": incomplete_parts,
                   "part_holds": part_holds},
        "semantic_jobs": {**({"pending": _pending_rows[0]["c"],
                              "oldest_age_s": (round(now - _pending_rows[0]["o"], 1)
                                               if _pending_rows[0]["o"] else 0)}
                             if _pending_rows is not None else
                             {"pending": None, "oldest_age_s": None,
                              "status": "unknown", "observed_at": now}),
                          **semantic_detail},
        "extract_qc_jobs": ({"pending": _pending_rows[1]["c"],
                             "oldest_age_s": (round(now - _pending_rows[1]["o"], 1)
                                              if _pending_rows[1]["o"] else 0)}
                            if _pending_rows is not None else
                            {"pending": None, "oldest_age_s": None,
                             "status": "unknown", "observed_at": now}),
        # key kept for health.json consumers; the value is the current version
        "extract_v2_coverage": coverage,
        "cards": cards_health,
        "metadata_shadow": shadow_health,
        "attention": attention,
        "patient_context": patient_context_health(
            db, cfg if checked else None, now, source, seconds=remaining()),
        "stall_marks": stall_marks,
        "stall_check": stall_check,
        # reported beside the verdict, not in it: a watcher that reads this
        # file again has by that act disproved its own stall
        "health_watch": watch,
        **early_warnings(db, result, free_mb),
        "errors": list(result.get("errors") or []),
    }
    # Diagnostic only and last: it never takes time from the sections above.
    if incomplete_parts.get("status") == "stale_measurement":
        carried = incomplete_parts.pop("recovery_breakdown", None)
        if isinstance(carried, dict) and carried.get("status") in ("recorded", "partial", "stale_measurement"):
            incomplete_parts["recovery_breakdown"] = {
                **carried, "status": "stale_measurement",
                "age_s": incomplete_parts.get("age_s")}
    else:
        incomplete_parts.pop("recovery_breakdown", None)
        breakdown = incomplete_parts_breakdown_health(
            db, incomplete_parts, active_part_rows, cfg, now, seconds=remaining())
        if breakdown is not None:
            incomplete_parts["recovery_breakdown"] = breakdown
    return report


def ledger_key(db) -> str:
    """Short opaque identity of the db file (no path in health)."""
    import hashlib
    try:
        path = db.execute("PRAGMA database_list").fetchone()[2] or ""
    except (sqlite3.Error, IndexError, TypeError):
        path = ""
    return hashlib.sha256(os.path.realpath(path).encode()).hexdigest()[:12]


def cached_coverage(version, now: float, source: str) -> dict | None:
    """The previous health block's extraction coverage while it is
    younger than COVERAGE_COUNT_S, for the same extract version and the
    same db — three full COUNTs over every eligible message ran on
    every tick and every deep run. None means count now."""
    cov = prev_health().get("extract_v2_coverage")
    if (not isinstance(cov, dict) or cov.get("extract_version") != version
            or cov.get("source") != source):
        return None
    at = cov.get("counted_at")
    if not finite_number(at) or not 0 <= now - at < COVERAGE_COUNT_S:
        return None
    if not all(type(cov.get(k)) is int and cov[k] >= 0
               for k in ("current", "eligible", "poison_gated")):
        return None
    return cov

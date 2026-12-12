#!/usr/bin/env python3
"""MCS health watcher — independent supervised reader of health.json.

run_check exits 0 even for a partial run by design, and a dead producer
leaves the last health.json behind. This watcher never trusts process
exit codes: it re-derives service status from the file itself —
presence, parseability, freshness — so 'missing', 'stale' and 'corrupt'
are detectable even when every run "succeeded".

Freshness deadline comes from config (health.tick_interval_s, default
600 — the deployed 10-minute tick — and health.max_missed_runs, default
2). Collection runs at the same interval around the clock.

Output contract: alert content is status codes/counters only — never
patient data. stdout carries one alert line on alert transitions
(watchdog convention) and the same lines go to notify_system_target
(Slack requires a distinct channel ID); data/health_watch_status.json is the durable
machine-readable status, published atomically.
"""
import argparse
from dataclasses import dataclass
import fcntl
import json
import os
import re
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
import _mcs_path  # noqa: F401
import safe_io  # noqa: E402
import writer_lock  # noqa: E402

from health_policy import (CARD_STALL_S, HEALTH_REL, STATUS_MAX_BYTES, RUN_GRACE_S,
                           WATCH_STATUS_REL, freshness_deadline)
from mcs_util import (HOME, CONF_PATH, ProviderSettingsUnreadable, _load_config, alert_only_config,
                      load_config)

STATE_REL = os.path.join("data", "health_watch.json")
STATUS_REL = WATCH_STATUS_REL

REALERT_S = 4 * 3600        # unchanged bad state re-alerts every 4h
# Reasons that usually clear on their own: a degraded verdict made only of
# these alerts once one of them was seen in STREAK_ALERT consecutive fresh
# health observations (distinct health_at); every other reason alerts at once.
TRANSIENT_REASONS = frozenset({"stage_errors", "run_deadline_exceeded", "collection_incomplete",
                               "notification_deferred", "notification_parked",
                               "notification_pending", "notification_parts_incomplete",
                               "notification_cards_unavailable",
                               "notification_pending_unavailable",
                               "notification_parts_unavailable",
                               "notification_journal_unavailable",
                               "notification_delivery_unverified",
                               "provider_settings_unreadable"})
STREAK_ALERT = 3
CONFIG_BLOCKED = "provider_settings_unreadable"
DELIVERY_RETRY_S = 60       # only provably unsent alerts may retry
WATCH_TIMEOUT_S = 300       # the systemd unit's TimeoutStartSec; launchd has no run timeout
UNKNOWN_HISTORY = 50        # retained uncertain-delivery records

OVERALL_STATUS = {"ok": "ok", "degraded": "degraded",
                  "failed": "failed"}

_DELIVERY_CURRENT = {
    "waiting_without_progress": "notification_delivery_waiting",
    "outcome_unconfirmed": "notification_delivery_outcome_unconfirmed",
}
_DELIVERY_UNVERIFIED = "notification_delivery_unverified"
_DELIVERY_UNRESOLVED = frozenset((*_DELIVERY_CURRENT.values(), _DELIVERY_UNVERIFIED))
_RECORDED_DELIVERY_JA = {
    "recovery_postcheck_failed": "復旧後の事後検証の失敗",
    "worker_start_unverified": "通知workerの起動を確認できない記録",
    "worker_start_failed": "通知workerの起動失敗",
    "worker_restart_required": "通知workerの再起動が必要との記録",
    "route_flags_unready": "通知workerの配送条件が整っていない記録",
    "profile_mismatch": "通知workerの担当profileの不一致",
    "owner_unverified": "通知workerの所有profileを確認できない記録",
    "application_mismatch": "通知先アプリケーションの不一致",
    "standalone_owned": "独立動作が配送を担当している記録",
    "card_delivery_stalled": "通知カードの配送停滞",
    "restore_delivery_held": "復元後の通知の保留",
    "notification_failed": "通知の送信失敗",
    "notification_deferred": "通知の先送り",
    "notification_parked": "通知の待機",
    "notification_held": "通知の保留",
    "notification_pending": "通知の送信待ち",
    "notification_parts_incomplete": "通知の本文・添付の送信完了が未確認",
    "notification_parts_unavailable": "通知の本文・添付の送信完了の件数が未確認",
    "notification_cards_unavailable": "通知カードの配送状況が未確認",
    "notification_pending_unavailable": "通知の送信待ち件数が未確認",
    "notification_journal_incomplete": "通知の配送記録を読み取れません",
    "notification_journal_unavailable": "通知の配送記録の読み取りが未完了",
}
_WORKER_OBSERVATION_JA = {
    "witness_missing": "起動記録を読み取れません",
    "witness_version": "起動記録の形式に対応していません",
    "witness_reason": "起動記録の状態を確認できません",
    "witness_started_unknown": "起動記録の識別情報または時刻を確認できません",
    "launchd_pid_mismatch": "プロセスの識別番号を起動記録と照合できません",
    "birth_mismatch": "プロセスの開始時刻を起動記録と照合できません",
    "observation_timeout": "起動状態の照会が時間切れ",
}
_WORKER_REASONS = frozenset({"worker_started", "worker_start_unverified", "worker_start_failed",
    "worker_restart_required", "route_flags_unready", "profile_mismatch", "owner_unverified",
    "application_mismatch", "standalone_owned", *_WORKER_OBSERVATION_JA})
_DELIVERY_REASONS = frozenset({"marker_present", "database_identity", "database_busy", "schema_mismatch",
                               "observation_timeout", "queue_unverified"})

# runtime_mode=standalone: the host's own status file (mcs_standalone)
STANDALONE_STATUS_REL = os.path.join("data", "standalone-status.json")
STANDALONE_HOST_STALE_S = 180      # heartbeat every 5 s; restart throttle 30 s
STANDALONE_CLOCK_SKEW_S = 2        # same tolerance as mcs_standalone.service.read_status
STANDALONE_CHILD_FAILURES = 3      # consecutive failed exits of one job
STANDALONE_CONNECTOR_DOWN_S = 600
STANDALONE_UPDATE_STUCK_S = 2 * 3600
# jobs whose non-zero exit is a real failure (calendar helpers such as
# the daily LLM restart may exit non-zero by design on some hosts)
STANDALONE_WATCHED_JOBS = ("extract-0", "extract-2", "extract-night", "lineworks", "cmd",
                           "cmd_int", "mcs_check", "mcs_deep")


from stats_math import finite_number  # noqa: E402 - one shared rule






def _is_code(value) -> bool:
    """Producer reason code (run_check emits lowercase snake_case only)."""
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,64}", value) is not None


def _wait_code(value) -> bool:
    """A pending-wait reason: a producer code, optionally `kind:code`."""
    return isinstance(value, str) and re.fullmatch(
        r"[a-z0-9_]{1,64}(:[a-z0-9_]{1,64})?", value) is not None


_BACKUP_LOCAL_STATES = frozenset({"missing", "unreadable", "unverified", "verified", "unknown"})


def _count(value) -> bool:
    """A non-negative integer count (a float is not rounded into one)."""
    return type(value) is int and value >= 0


def _optional_blocks(h: dict) -> dict:
    """The additive observation blocks, each None unless well-formed — an
    absent or malformed block never changes the verdict."""
    notify = h.get("notify") if isinstance(h.get("notify"), dict) else {}
    waits = notify.get("pending_by_reason")
    wait = None
    if (isinstance(waits, dict) and isinstance(waits.get("by_reason"), dict)
            and _count(waits.get("total")) and _count(waits.get("attention"))
            and waits["attention"] <= waits["total"]):
        counts = {}
        for code, slot in waits["by_reason"].items():
            if not (_wait_code(code) and isinstance(slot, dict)
                    and _count(slot.get("count"))):
                counts = None
                break
            counts[code] = slot["count"]
        # the reasons partition the population: anything else is not read
        if counts is not None and sum(counts.values()) == waits["total"]:
            wait = {"attention": waits["attention"], "reasons": counts}
    backup = h.get("backup") if isinstance(h.get("backup"), dict) else {}
    local = backup.get("local")
    backup_local = None
    if (isinstance(local, dict) and isinstance(local.get("state"), str)
            and local["state"] in _BACKUP_LOCAL_STATES):
        age = local.get("newest_age_s")
        backup_local = {"state": local["state"],
                        "newest_age_s": age if finite_number(age) and age >= 0 else None}
        if type(local.get("staged")) is bool:
            backup_local["staged"] = local["staged"]
    run = h.get("run") if isinstance(h.get("run"), dict) else {}
    last = run.get("last_interrupt")
    interrupt = None
    if (isinstance(last, dict) and _is_code(last.get("reason"))
            and finite_number(last.get("detected_at"))):
        interrupt = {"reason": last["reason"], "detected_at": last["detected_at"]}
    from collection_diagnostics import valid_stop
    stop = valid_stop(run.get("stop")) if h.get("run_status") in ("failed", "session_expired") else None
    jobs = h.get("semantic_jobs") if isinstance(h.get("semantic_jobs"), dict) else {}
    turns = jobs.get("resident_turns_24h")
    semantic_detail = {
        "user_facing_pending": jobs.get("user_facing_pending")
        if _count(jobs.get("user_facing_pending")) else None,
        "reprocess_pending": jobs.get("reprocess_pending")
        if _count(jobs.get("reprocess_pending")) else None,
        "resident_turns_24h": turns
        if isinstance(turns, dict) and _count(turns.get("attempts")) and turns["attempts"]
        and _count(turns.get("lock_busy")) and turns["lock_busy"] <= turns["attempts"] else None}
    return {"notify_wait": wait, "backup_local": backup_local,
            "last_interrupt": interrupt, "run_stop": stop, "semantic_detail": semantic_detail}




def _load_producer(path: str, now: float) -> tuple[dict | None, str | None]:
    """Read health.json; (record, None) when usable, else (None, missing/corrupt)."""
    try:
        h = safe_io.read_json_nofollow(path, STATUS_MAX_BYTES)
    except FileNotFoundError:
        return None, "corrupt" if os.path.lexists(path) else "missing"
    except (OSError, ValueError, RecursionError):
        return None, "corrupt"
    if not isinstance(h, dict) or not finite_number(h.get("at")):
        return None, "corrupt"
    overall = h.get("overall")
    if not isinstance(overall, str) or overall not in OVERALL_STATUS:
        return None, "corrupt"
    if h["at"] > now + RUN_GRACE_S:
        return None, "corrupt"
    return h, None


def _freshness(h: dict, now: float, deadline_s: int) -> tuple[dict, float, bool]:
    """The base report and its freshness verdict: (report, binding time, unread time unknown)."""
    overall = h["overall"]
    # unread collection time, when recorded — --jobs-only deep runs
    # refresh 'at' without collecting unread and must not mask a
    # stopped unread check (older files lack the field: use 'at')
    unread_at = h.get("unread_at")
    # tie keeps unread_at (min returns its first minimal argument)
    binding = (min(unread_at, h["at"]) if finite_number(unread_at)
               else h["at"])
    age = now - binding
    report = {"health_at": h["at"], "age_s": round(max(age, 0), 1),
              "overall": overall, "run_status": h.get("run_status"),
              "run_id": h.get("run_id"), "deadline_s": deadline_s,
              "disk_low": h.get("disk_low") is True,
              "disk_free_mb": h.get("disk_free_mb")
              if finite_number(h.get("disk_free_mb")) else None}
    report["status"] = ("stale" if age > deadline_s
                        else OVERALL_STATUS[overall])
    unread_unknown = "unread_at" in h and not finite_number(unread_at)
    if report["status"] == "ok" and unread_unknown:
        report["status"] = "degraded"
    return report, binding, unread_unknown


def _part_measurement(notify: dict, now: float) -> dict:
    """How far the recorded undelivered-part counts can be trusted as a current measurement."""
    parts = notify.get('incomplete_parts')
    tracking = _tracking_parts(parts)
    tracking_present = isinstance(parts, dict) and any(key in parts for key in (
        'active_total', 'acknowledged_unresolved_total', 'unknown_parts_total'))
    states = parts.get('by_state') if isinstance(parts, dict) else None
    part_total = (
        parts['total'] if isinstance(states, dict)
        and set(states) == {'pending', 'unknown', 'not_sent', 'held'}
        and _count(parts.get('total')) and all(_count(n) for n in states.values())
        and sum(states.values()) == parts['total'] else None)
    measurement = 'unknown' if 'incomplete_parts' in notify else None
    measured = False
    if isinstance(parts, dict):
        observed = parts.get('observed_at')
        status = parts.get('status')
        clock_valid = finite_number(observed) and observed <= now
        counts_valid = part_total is not None and (not tracking_present or tracking is not None)
        if counts_valid:
            if status == 'recorded':
                measurement = 'recorded'
                measured = True
            elif clock_valid and status == 'stale_measurement':
                measured = True
                if not _measurement_unknown(parts, now):
                    measurement = 'stale'
            elif clock_valid and 'status' not in parts:
                measured = True
                measurement = 'recorded' if now - observed <= CARD_STALL_S else 'stale'
    parts_unknown = measurement == 'unknown'
    if parts_unknown:
        tracking = None
    parts_active = parts_unknown or (bool(tracking['total'] or tracking['unknown'])
                                     if tracking else bool(part_total))
    return {"parts": parts, "tracking": tracking, "tracking_present": tracking_present,
            "part_total": part_total, "measurement": measurement, "measured": measured,
            "unknown": parts_unknown, "active": parts_active}


def _explain_reasons(h: dict, report: dict, *, unread_unknown: bool, parts_active: bool,
                     parts_unknown: bool, cards_unknown: bool, pending_unknown: bool) -> list | None:
    """Explain non-ok from the producer's own codes/counters (never text), plus the unmeasured reads."""
    # absent or malformed fields stay unknown (None), never "no reason"
    reasons = h.get("state_reasons")
    reasons = (reasons if isinstance(reasons, list)
               and all(_is_code(r) for r in reasons) else None)
    if (reasons is not None and report.get('semantic_intake_unstored') in ('present', 'unverified')
            and report['status'] in ('degraded', 'failed')):
        reasons = list(reasons)
        if 'collection_incomplete' not in reasons:
            reasons.append('collection_incomplete')
    if reasons is not None and unread_unknown and report["status"] == "degraded":
        reasons = list(reasons)
        if "unread_collection_unknown" not in reasons:
            reasons.append("unread_collection_unknown")
    if reasons is not None and parts_active and report['status'] in ('degraded', 'failed'):
        reasons = list(reasons)
        if parts_unknown:
            # positive counts an expired carry still shows are the old
            # measurement's record, not current evidence: the current alert
            # is the unmeasurable read. The record itself keeps its codes,
            # so the measured-incomplete one stays visible in history.
            reasons = [r for r in reasons if r != 'notification_parts_incomplete']
            if 'notification_parts_unavailable' not in reasons:
                reasons.append('notification_parts_unavailable')
        elif 'notification_parts_incomplete' not in reasons:
            reasons.append('notification_parts_incomplete')
    if reasons is not None and cards_unknown and report['status'] in ('degraded', 'failed'):
        reasons = list(reasons)
        if 'notification_cards_unavailable' not in reasons:
            reasons.append('notification_cards_unavailable')
    if reasons is not None and pending_unknown and report['status'] in ('degraded', 'failed'):
        reasons = list(reasons)
        if 'notification_pending_unavailable' not in reasons:
            reasons.append('notification_pending_unavailable')
    return reasons


def classify_health(path: str, now: float, deadline_s: int) -> dict:
    """File evidence -> status. Staleness is checked BEFORE the recorded
    payload: a dead producer leaves a fresh-looking 'ok' forever."""
    h, unusable = _load_producer(path, now)
    if h is None:
        return {"status": unusable}
    report, binding, unread_unknown = _freshness(h, now, deadline_s)
    unstored = h.get('semantic_intake_unstored')
    if 'semantic_intake_unstored' in h:
        if unstored not in ('present', 'none_observed', 'unverified'):
            unstored = 'unverified'
        report['semantic_intake_unstored'] = unstored
        if report['status'] == 'ok' and unstored != 'none_observed':
            report['status'] = 'degraded'
    run = h.get("run")
    if isinstance(run, dict):
        overshoot = run.get("overshoot_s")
        report["run"] = run
        if (report["status"] == "ok" and isinstance(overshoot, (int, float))
                and finite_number(overshoot)
                and overshoot > 0):
            report["status"] = "degraded"
    notify = h.get("notify") if isinstance(h.get("notify"), dict) else {}
    pm = _part_measurement(notify, now)
    parts, tracking, tracking_present, part_total = (
        pm[key] for key in ("parts", "tracking", "tracking_present", "part_total"))
    parts_unknown, parts_active = pm["unknown"], pm["active"]
    if parts_active and report['status'] == 'ok':
        report['status'] = 'degraded'
    cards = h.get('cards')
    cards_unknown = _measurement_unknown(cards, now)
    if cards_unknown and report['status'] == 'ok':
        report['status'] = 'degraded'
    # a pending count the producer could not observe is unmeasured work,
    # never 'none' — same rule as the other unknown observations
    pending_unknown = 'pending' in notify and notify.get('pending') is None
    if pending_unknown and report['status'] == 'ok':
        report['status'] = 'degraded'
    reasons = _explain_reasons(h, report, unread_unknown=unread_unknown, parts_active=parts_active,
                               parts_unknown=parts_unknown, cards_unknown=cards_unknown,
                               pending_unknown=pending_unknown)
    if report["status"] == "stale":
        # the stale file's codes describe its own run, not the current
        # staleness: keep them labelled as recorded, the cause unknown
        report["recorded_state_reasons"] = reasons
        reasons = None
    report["state_reasons"] = reasons
    from collection_diagnostics import validated
    report["collection_diagnostics"] = validated(h.get("collection_diagnostics"), h["at"], fine=True)
    backup = h.get("backup")
    if (isinstance(backup, dict) and backup.get("state") in ("degraded", "failed")
            and report["status"] in ("degraded", "failed")):
        cause = backup.get("failure_code")
        backup_reasons = backup.get("reasons")
        if (isinstance(cause, str) and cause in _BACKUP_FAILURE_JA
                and isinstance(backup_reasons, list) and "backup_failed" in backup_reasons
                and reasons is not None and "backup_not_verified" in reasons):
            report["backup_failure_code"] = cause
    access = h.get("access_log")
    since = access.get("since") if isinstance(access, dict) else None
    report["access_log_since"] = since if finite_number(since) and since >= 0 else None
    last_ok = h.get("last_ok_at")
    report["last_ok_at"] = (last_ok if finite_number(last_ok)
                            and last_ok >= 0 else None)
    pending = notify.get("pending")
    report["notify_pending"] = (pending if finite_number(pending)
                                and pending >= 0 else None)
    report['notify_incomplete_parts'] = None if parts_unknown else part_total
    report['notify_parts_breakdown'] = _part_breakdown(parts, report['notify_incomplete_parts'])
    report['notify_active_incomplete_parts'] = (tracking['total'] if tracking else
        None if tracking_present else report['notify_incomplete_parts'])
    report['notify_tracking_closed_parts'] = tracking['closed'] if tracking else None
    report['notify_unknown_part_outcomes'] = tracking['unknown'] if tracking else None
    report['notify_active_parts_breakdown'] = (_part_breakdown(tracking, tracking['total'])
        if tracking else report['notify_parts_breakdown'])
    report['notify_parts_measurement'] = pm["measurement"]
    report['notify_parts_measured'] = pm["measured"]
    if report['notify_parts_measurement'] == 'stale':
        observed = parts.get('observed_at')
        report['notify_parts_observed_at'] = observed if finite_number(observed) else None
    elif report['notify_parts_measurement'] == 'unknown':
        reason = parts.get('reason') if isinstance(parts, dict) else None
        report['notify_parts_reason'] = (reason if reason in (
            'observation_limit', 'observation_unavailable') else None)
    held = notify.get("held_reasons")
    report["held_reasons"] = (
        held if isinstance(held, dict)
        and all(_is_code(k) and finite_number(v) and v >= 0
                for k, v in held.items())
        else None)
    # every queue key always present: missing block == malformed == None
    report["oldest_age_s"] = {
        q: (block.get("oldest_age_s")
            if isinstance(block, dict)
            and finite_number(block.get("oldest_age_s")) else None)
        for q, block in (("notify", h.get("notify")),
                         ("semantic_jobs", h.get("semantic_jobs")),
                         ("extract_qc_jobs", h.get("extract_qc_jobs")))}
    report.update(_optional_blocks(h))
    # a stale file's observations describe its own run, not the present
    report["observations_recorded"] = report["status"] == "stale"
    # dedup stamp: unread_at only when that age is what made it stale
    report["evidence_at"] = (binding if report["status"] == "stale"
                             else h["at"])
    return report


def _pid_alive(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:          # gone, or another user's reused pid
        return False


def _read_standalone_status(home: str):
    try:
        value = safe_io.read_json_nofollow(os.path.join(home, STANDALONE_STATUS_REL), STATUS_MAX_BYTES)
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def standalone_host_reasons(home: str, now: float, cfg: dict, *, status=None):
    """runtime_mode=standalone: (severity, reason codes, details) from the
    host's own standalone-status.json. The host runs every job — this
    watcher included when it is not installed separately — so its death,
    crash loops, a lost connection or a wedged update are checked here,
    from outside it. Details are job codes and numbers only."""
    status = _read_standalone_status(home) if status is None else status
    stamp = status.get("updated_at") if status else None
    if status is None or not finite_number(stamp) or not _pid_alive(status.get("pid")) \
            or not -STANDALONE_CLOCK_SKEW_S <= now - stamp <= STANDALONE_HOST_STALE_S:
        age = now - stamp if finite_number(stamp) else None
        # a future stamp (clock rolled back) is not freshness evidence: the
        # process may be dead while its stamp still looks fresh
        if age is not None and age < -STANDALONE_CLOCK_SKEW_S:
            reasons, details = ["standalone_clock_unverified"], {
                "standalone_clock_unverified": "記録の時刻が未来で、時計を確認できていません"}
            # A missing pid is clock-independent evidence the host is gone,
            # so the restart hint is still reported beside the clock warning.
            if status is not None and not _pid_alive(status.get("pid")):
                reasons.append("standalone_host_down")
                details["standalone_host_down"] = "プロセスを確認できません"
            return "failed", reasons, details
        return "failed", ["standalone_host_down"], (
            {"standalone_host_down": f"最終更新 {_hours(age)}前"} if age and age > 0 else {})
    unverified = []       # finite fields whose future time cannot be verified

    def _future(value):
        return finite_number(value) and value > now + STANDALONE_CLOCK_SKEW_S
    reasons, details = [], {}
    exits = status.get("exits") if isinstance(status.get("exits"), dict) else {}
    failing = []
    for job in STANDALONE_WATCHED_JOBS:
        row = exits.get(job)
        count = row.get("failures") if isinstance(row, dict) else None
        if finite_number(count) and count >= STANDALONE_CHILD_FAILURES:
            failing.append(f"{job} {int(count)}回連続")
    if failing:
        reasons.append("standalone_child_failing")
        details["standalone_child_failing"] = "、".join(failing)
    connector = status.get("connector") if isinstance(status.get("connector"), dict) else {}
    since = connector.get("failing_since")
    if connector.get("state") == "waiting" and finite_number(since):
        if _future(since):
            unverified.append("connector.failing_since")
        elif now - since >= STANDALONE_CONNECTOR_DOWN_S:
            reasons.append("standalone_connector_down")
            error = connector.get("last_error")
            details["standalone_connector_down"] = f"{_hours(now - since)}" + (
                f" {error}" if _is_code(error) else "")
    marker = status.get("update_marker") if isinstance(status.get("update_marker"), dict) else {}
    marked = marker.get("since")
    if status.get("update_in_progress") is True and finite_number(marked):
        if _future(marked):
            unverified.append("update_marker.since")
        elif now - marked >= STANDALONE_UPDATE_STUCK_S:
            reasons.append("standalone_update_stuck")
            state = marker.get("state")
            details["standalone_update_stuck"] = f"{_hours(now - marked)}" + (
                f" {state}" if _is_code(state) else "")
    check = exits.get("mcs_check") if isinstance(exits.get("mcs_check"), dict) else {}
    last_ok = check.get("last_ok_at")
    reference = last_ok if finite_number(last_ok) else status.get("started_at")
    if finite_number(reference):
        if _future(reference):
            unverified.append("last_ok_at" if finite_number(last_ok) else "started_at")
        elif now - reference > freshness_deadline(cfg):
            reasons.append("standalone_check_stalled")
            details["standalone_check_stalled"] = (f"最終成功 {_hours(now - last_ok)}前"
                                                   if finite_number(last_ok) else "起動後の成功なし")
        if finite_number(last_ok) and _future(status.get("started_at")):
            # A recent success does not verify the boot time either.
            unverified.append("started_at")
    if unverified:
        reasons.append("standalone_clock_unverified")
        details["standalone_clock_unverified"] = "、".join(unverified) + " の時刻が未来です"
    return ("degraded" if reasons else "ok"), reasons, details


def _apply_standalone(obs: dict, home: str, now: float, cfg: dict) -> None:
    """Merge the host's own evidence into the health.json verdict: a
    stale/missing file gets its current cause, a fresh one its extra
    reasons; the status only ever becomes more severe."""
    obs["runtime_mode"] = "standalone"
    severity, reasons, details = standalone_host_reasons(home, now, cfg)
    if not reasons:
        return
    obs["host_details"] = details
    rank = {"ok": 0, "degraded": 1, "failed": 2}
    if obs["status"] in rank:
        if rank[severity] > rank[obs["status"]]:
            obs["status"] = severity
        base = list(obs.get("state_reasons") or [])
        obs["state_reasons"] = base + [r for r in reasons if r not in base]
    else:
        # stale/missing/corrupt: the file's own codes are not current;
        # the host evidence is, so it names the cause
        obs["state_reasons"] = list(reasons)



def _apply_collection_lock(obs: dict, home: str, now: float) -> None:
    refusals = writer_lock.read_run_lock_refusals(os.path.join(home, "data"))
    if refusals is None:
        return
    span = refusals["last_at"] - refusals["first_at"]
    age = now - refusals["last_at"]
    if refusals["consecutive"] < 2 or span < 900 or not 0 <= age <= 900:
        return
    obs["run_lock_starved"] = {"consecutive": refusals["consecutive"], "span_s": round(span, 1),
                               "last_refusal_age_s": round(age, 1)}
    reasons = list(obs.get("state_reasons") or [])
    if "run_lock_starved" not in reasons:
        reasons.append("run_lock_starved")
    obs["state_reasons"] = reasons
    if obs["status"] == "ok":
        obs["status"] = "degraded"


def _apply_attachment_ocr(obs: dict, home: str, now: float, cfg: dict) -> None:
    """Replace recorded OCR evidence with its own current bounded observation."""
    from ocr_health import attachment_ocr_health
    detail = attachment_ocr_health(os.path.join(home, "data"), cfg, now)
    obs["attachment_ocr"] = detail
    old = obs.get("state_reasons")
    reasons = [code for code in old or [] if not code.startswith("attachment_ocr_")]
    bad = detail["state"] not in ("ok", "disabled")
    if bad:
        if obs['status'] == 'degraded' and not old and detail.get('alert_required') is False:
            reasons.append('unknown')
        reasons.append(detail["reason"])
        if obs["status"] == "ok":
            obs["status"] = "degraded"
    elif obs["status"] == "degraded" and old and not reasons:
        obs["status"] = "ok"
    if bad or old is not None:
        obs["state_reasons"] = reasons


def _observe_delivery(home: str, cfg: dict, now: float):
    import health_delivery
    return health_delivery.observe(home, cfg, now)


def _delivery_snapshot(value, now: float):
    """Keep only bounded, fixed-code observations from the independent reader."""
    if (not finite_number(now) or now < 0 or not isinstance(value, dict)
            or not finite_number(value.get("observed_at"))
            or value["observed_at"] != now):
        return None
    worker, delivery, restart = (value.get(key) for key in ("worker", "delivery", "restart_request"))
    if not all(isinstance(row, dict) for row in (worker, delivery, restart)):
        return None
    if (worker.get("state") not in ("started", "disabled", "unknown")
            or not isinstance(worker.get("reason"), str) or worker["reason"] not in _WORKER_REASONS
            or delivery.get("state") not in (*_DELIVERY_CURRENT, "progressing", "pending", "idle", "unknown")
            or delivery.get("reason") is not None and delivery["reason"] not in _DELIVERY_REASONS
            or restart.get("state") not in ("requested", "unknown", "failed",
                                             "supervisor_restart_verified", "unverified")):
        return None
    issues = delivery.get("issues") if "issues" in delivery else (
        [delivery["state"]] if delivery["state"] in _DELIVERY_CURRENT else [])
    if (not isinstance(issues, list)
            or any(not isinstance(issue, str) or issue not in _DELIVERY_CURRENT for issue in issues)
            or issues != [issue for issue in _DELIVERY_CURRENT if issue in issues]
            or (bool(issues) != (delivery["state"] in _DELIVERY_CURRENT))
            or issues and delivery["state"] != issues[0]):
        return None
    queued, sending, unknown = (delivery.get(key) for key in ("queued", "sending", "unknown"))
    if any(count is not None and not _count(count) for count in (queued, sending, unknown)):
        return None
    stamps = (worker.get("started_at"), delivery.get("oldest_created_at"),
              delivery.get("last_progress_at"), restart.get("at"))
    if any(stamp is not None and (not finite_number(stamp) or not 0 <= stamp <= now)
           for stamp in stamps):
        return None
    if ((delivery.get("reason") is not None) != (
                delivery["state"] == "unknown" and not issues and queued is None)
            or issues and None in (queued, sending, unknown)
            or "waiting_without_progress" in issues and (
            not queued or stamps[1] is None or now - stamps[1] <= CARD_STALL_S
            or stamps[2] is not None and now - stamps[2] <= CARD_STALL_S)
            or "outcome_unconfirmed" in issues and not (sending or unknown)
            or delivery["state"] in ("idle", "progressing") and None in (queued, sending, unknown)
            or delivery["state"] == "progressing" and (
                unknown != 0 or stamps[2] is None or now - stamps[2] > CARD_STALL_S)
            or delivery["state"] == "pending" and (
                None in (queued, sending, unknown) or unknown != 0 or not (queued or sending)
                or queued and (stamps[1] is None or now - stamps[1] > CARD_STALL_S)
                or stamps[2] is not None and now - stamps[2] <= CARD_STALL_S)
            or delivery["state"] == "idle" and any((queued, sending, unknown))):
        return None
    return {
        "observed_at": now,
        "worker": {key: worker.get(key) for key in ("state", "reason", "started_at")},
        "delivery": {**{key: delivery.get(key) for key in (
            "state", "reason", "queued", "sending", "unknown", "oldest_created_at", "last_progress_at")},
            "issues": list(issues)},
        "restart_request": {key: restart.get(key) for key in ("state", "at")},
    }


def _add_delivery_reason(obs: dict, reason: str) -> None:
    reasons = obs.get("state_reasons")
    if reason == _DELIVERY_UNVERIFIED and not reasons and obs["status"] in ("degraded", "failed"):
        return  # an unknown cause stays unknown: a transient probe note must not delay its alert
    obs["state_reasons"] = [reason] + [r for r in reasons or [] if r != reason]
    if obs["status"] == "ok":
        obs["status"] = "degraded"


def _apply_delivery_observation(obs: dict, state: dict, home: str, now: float,
                                cfg: dict, *, config_blocked: bool) -> bool:
    """Add current delivery evidence without treating an old receipt as a cause."""
    if config_blocked:
        return False
    previous = state.get("delivery_current_reason")
    if not isinstance(previous, str) or previous not in _DELIVERY_UNRESOLVED:
        previous = None
    notify = cfg.get("notify", {}) if isinstance(cfg, dict) else None
    mode = cfg.get("runtime_mode", "hermes") if isinstance(cfg, dict) else None
    if mode not in ("hermes", "standalone") or not isinstance(notify, dict):
        if previous in _DELIVERY_UNRESOLVED:
            _add_delivery_reason(obs, _DELIVERY_UNVERIFIED)
        return False
    try:
        import mcs_config
        import notify_scope
        from mcs_util import payload_hash, valid_hash
        if (mcs_config.validate_notify(notify) or mode == "standalone" and (
                mcs_config.validate_standalone(cfg) or mcs_config.validate_standalone_scope(cfg)
                or any(key in cfg and mcs_config.CONFIG_RULES[key][1](cfg[key])
                       for key in ("notify_target", "notify_system_target")))):
            if previous in _DELIVERY_UNRESOLVED:
                _add_delivery_reason(obs, _DELIVERY_UNVERIFIED)
            return False
        if mode == "standalone" or notify.get("interactive", "off") in ("off", "lineworks"):
            scope_changed = "delivery_current_scope" in state or "delivery_current_reason" in state
            state.pop("delivery_current_reason", None)
            state.pop("delivery_current_scope", None)
            return scope_changed
        if notify.get("interactive") not in ("slack", "discord"):
            if previous in _DELIVERY_UNRESOLVED:
                _add_delivery_reason(obs, _DELIVERY_UNVERIFIED)
            return False
        scope = notify_scope.delivery_scope(cfg)
        if scope is None:
            if previous in _DELIVERY_UNRESOLVED:
                _add_delivery_reason(obs, _DELIVERY_UNVERIFIED)
            return False
        scope_id = payload_hash({"scope": scope, "epoch": notify_scope.route_epoch(cfg)})
        prior_scope = state.get("delivery_current_scope")
        if previous in _DELIVERY_UNRESOLVED and not valid_hash(prior_scope):
            _add_delivery_reason(obs, _DELIVERY_UNVERIFIED)
            return False
        scope_changed = valid_hash(prior_scope) and prior_scope != scope_id
        state["delivery_current_scope"] = scope_id
        if scope_changed and previous in _DELIVERY_UNRESOLVED:
            previous = _DELIVERY_UNVERIFIED
            state["delivery_current_reason"] = previous
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        if previous in _DELIVERY_UNRESOLVED:
            _add_delivery_reason(obs, _DELIVERY_UNVERIFIED)
        return False
    try:
        snapshot = _delivery_snapshot(_observe_delivery(home, cfg, now), now)
    except Exception:  # the independent probe must never suppress existing health alerts
        snapshot = None
    if snapshot is not None:
        obs["delivery_observation"] = snapshot
    current = snapshot["delivery"]["state"] if snapshot is not None else "unknown"
    if current in ("unknown", "pending"):
        reasons = ([_DELIVERY_UNVERIFIED] if current == "unknown" or previous in _DELIVERY_UNRESOLVED
                   else [])
    else:
        reasons = [_DELIVERY_CURRENT[issue] for issue in snapshot["delivery"]["issues"]]
    if reasons:
        state["delivery_current_reason"] = reasons[0]
        state["delivery_current_scope"] = scope_id
    else:
        state.pop("delivery_current_reason", None)
    for reason in reversed(reasons):
        _add_delivery_reason(obs, reason)
    return scope_changed


def _recorded_delivery_reasons(obs: dict, now: float) -> list[str]:
    """Select old delivery facts without promoting them to current causes."""
    at, reasons = obs.get("health_at"), obs.get("recorded_state_reasons")
    if (obs.get("status") != "stale" or not finite_number(at) or not 0 <= at <= now
            or not isinstance(reasons, list)):
        return []
    return list(dict.fromkeys(reason for reason in reasons
                              if isinstance(reason, str) and reason in _RECORDED_DELIVERY_JA))


def _apply_config_blocked(obs: dict) -> None:
    """The watcher's own strict settings read failed: name it as current
    evidence (a settings commit window is brief, so it alerts by streak)."""
    reasons = list(obs.get("state_reasons") or [])
    if CONFIG_BLOCKED not in reasons:
        reasons.append(CONFIG_BLOCKED)
    obs["state_reasons"] = reasons
    if obs["status"] == "ok":
        obs["status"] = "degraded"


def _state_unreadable(path: str) -> bool:
    """A present state file that is no regular JSON object.

    load_config reads it as {} exactly like an absent file; only absence (or a
    readable object) may start a streak, so this never holds an alert back."""
    try:
        raw = safe_io.read_regular_nofollow(path, 1024 * 1024, OSError)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        return len(raw) > 1024 * 1024 or not isinstance(json.loads(raw), dict)
    except (ValueError, RecursionError):
        return True


def _errors_transient(obs: dict) -> bool:
    """stage_errors may wait only when every recorded error category is transient."""
    from collection_diagnostics import CATEGORIES
    errors = (obs.get("collection_diagnostics") or {}).get("errors") or {}
    counts = errors.get("categories")
    return (errors.get("state") == "known" and isinstance(counts, dict) and any(counts.values())
            and all(CATEGORIES[k][2] for k, n in counts.items() if n))


def _alert_reasons(obs: dict) -> list:
    return [r for r in obs.get("state_reasons") or [] if r.split(":")[0] != "code_changed"]


def _first_write_wait(state: dict, obs: dict, now: float, deadline: int, *,
                      unreadable: bool) -> str | None:
    """Whether a never-written health.json is held ("hold"), now due ("due"), or neither (None).

    A new install has no producer output until its first run ends, so its
    absence waits one freshness deadline from the first observation, as
    health_report's watcher_health does for this watcher's own status. A file
    once seen (health_seen, or a pre-marker state with a recorded verdict), an
    unreadable state, or a current cause other than the unverified delivery
    probe (itself only missing evidence) alerts at once."""
    if obs["status"] != "missing":
        state["health_seen"] = True
        state.pop("health_absent_since", None)
        return None
    since = state.pop("health_absent_since", None)
    started = finite_number(since) and 0 <= since <= now
    last = state.get("last")
    if (unreadable or state.get("health_seen") is True
            or any(r != _DELIVERY_UNVERIFIED for r in obs.get("state_reasons") or [])
            or not started and isinstance(last, dict) and last):
        return None
    if not started:
        since = now
    if now - since >= deadline:
        return "due"            # the wait ends once: later ticks follow the normal dedup
    state["health_absent_since"] = since
    return "hold"


def _streak(state: dict, obs: dict, *, fresh=()) -> tuple[dict | None, bool]:
    """(streak block to persist, whether it can be trusted for holding an alert back).

    ``fresh`` names transient reasons whose previous count and first
    observation belong to another target: a delivery-scope switch must not
    carry one target's failures into the next target's first observation."""
    prior = state.get("streak")
    valid = "streak" not in state or (
        isinstance(prior, dict) and finite_number(prior.get("health_at"))
        and isinstance(prior.get("count"), dict) and isinstance(prior.get("first_at"), dict)
        and all(r in TRANSIENT_REASONS and type(n) is int and n >= 1
                and finite_number(prior["first_at"].get(r)) for r, n in prior["count"].items()))
    at = obs.get("health_at")
    if obs["status"] not in OVERALL_STATUS or not finite_number(at):
        return (prior if valid else None), valid      # not a fresh observation: nothing to count
    reasons = {r.split(":")[0] for r in _alert_reasons(obs)} & TRANSIENT_REASONS
    if valid and prior and at == prior["health_at"]:
        if not fresh:
            return prior, True                        # the same observation read again
        # a scope switch under an unchanged observation still restarts the
        # named reasons: they now belong to the new target's first reading
        count = dict(prior["count"])
        first = dict(prior["first_at"])
        for r in reasons:
            if r in fresh:
                count[r] = 1
                first[r] = at
        return {"health_at": at, "count": count, "first_at": first}, True
    newer = bool(valid and prior and at > prior["health_at"])

    def _carry(r):
        if not newer or r in fresh or r not in prior["count"]:
            return 0, at
        return prior["count"][r], prior["first_at"].get(r, at)

    count = {r: _carry(r)[0] + 1 for r in reasons}
    first = {r: _carry(r)[1] for r in reasons}
    return {"health_at": at, "count": count, "first_at": first}, valid


def _dedup_stamp(record: dict):
    """Verdict timestamp. Pre-evidence_at files key on health_at."""
    if "evidence_at" in record:
        return record.get("evidence_at")
    return record.get("health_at")


def _cloud_selection(cfg, root):
    """Return only the currently selected provider and key-presence flag."""
    if not isinstance(cfg, dict) or not cfg:
        return None
    import cloud_policy
    import provider_registry
    try:
        settings, errors = cloud_policy.resolve_settings(cfg, root)
        provider = settings.get("provider")
        if errors or settings.get("mode") not in ("on", "shadow") or provider not in provider_registry.CLOUD_PROVIDERS:
            return None
        return {"provider": provider, "key_present": bool(cloud_policy.provider_key(provider, root))}
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _observe(home: str, now: float, cfg: dict, deadline: int) -> dict:
    """The health file's verdict plus the live observations this watcher makes itself."""
    obs = classify_health(os.path.join(home, HEALTH_REL), now, deadline)
    # Disk pressure changes while the producer is busy or stale.
    from health_report import attachment_free_mb, attachment_disk_low
    live_free_mb = attachment_free_mb(os.path.join(home, "data"))
    if finite_number(live_free_mb):
        obs["disk_free_mb"] = round(live_free_mb)
        obs["disk_observed_at"] = now
        obs["disk_low"] = attachment_disk_low(live_free_mb)
    notify = cfg.get("notify") if isinstance(cfg, dict) else None
    if isinstance(notify, dict) and notify.get("interactive") == "lineworks":
        obs["notify_transport"] = "lineworks"
    if isinstance(cfg, dict) and cfg.get("runtime_mode") == "standalone":
        _apply_standalone(obs, home, now, cfg)
    _apply_collection_lock(obs, home, now)
    _apply_attachment_ocr(obs, home, now, cfg)
    return obs


@dataclass
class _Episode:
    """What this observation means for the current alert episode."""
    key: tuple
    transition: bool
    recorded: list
    recorded_seen: set
    recovered_from: str | None
    reasons: list
    seen: set
    new_reason: bool
    realert: bool
    episode: dict
    episode_reasons: set | None
    acknowledged_ocr_only: bool
    alert: bool


def _episode_news(obs: dict, state: dict, now: float, cfg: dict, home: str, *,
                  scope_changed: bool, previous_delivery: str | None) -> _Episode:
    """Compare the verdict with the stored episode: transition, recovery, new reasons and re-alerts."""
    last = state.get("last")
    last = last if isinstance(last, dict) else {}
    key = (obs["status"],
           _dedup_stamp(obs) if obs["status"] == "stale" else None)
    last_key = (last.get("status"),
                _dedup_stamp(last) if last.get("status") == "stale"
                else None)
    prior_known = bool(last)
    transition = key != last_key
    recorded = _recorded_delivery_reasons(obs, now)
    recorded_seen = state.get("alerted_recorded_delivery_reasons")
    if last.get("status") != "stale":
        recorded_seen = set()
    elif recorded_seen is None:
        recorded_seen = set(recorded)  # an old state cannot prove these records are new
    else:
        recorded_seen = (set(recorded_seen) if isinstance(recorded_seen, list)
                         and all(isinstance(r, str) and r in _RECORDED_DELIVERY_JA for r in recorded_seen)
                         else set())
    recorded_new = bool(obs["status"] == "stale" and last.get("status") == "stale"
                        and set(recorded) - recorded_seen)
    if recorded:
        obs["recorded_delivery_reasons"] = recorded
    recovered_from = None
    if (transition and not (scope_changed and previous_delivery in _DELIVERY_UNRESOLVED)
            and obs["status"] == "ok"
            and isinstance(last.get("status"), str)):
        # Only a fresh in-deadline 'ok' file ends an episode. No notice is
        # sent (owner decision, 1.0.16); the bounded record is the history.
        recovered_from = last["status"]
        history = state.get("recoveries")
        history = history if isinstance(history, list) else []
        prior_reasons = state.get("alerted_reasons")
        state["recoveries"] = [*history, {
            "recovered_at": now, "from": recovered_from, "health_at": obs.get("health_at"),
            "detected_at": state.get("detected_at") if finite_number(state.get("detected_at")) else None,
            "reasons": prior_reasons if isinstance(prior_reasons, list)
            and all(isinstance(r, str) for r in prior_reasons) else None,
        }][-UNKNOWN_HISTORY:]
    # a fresh non-ok verdict whose producer codes gain a reason not yet
    # alerted in this episode is news (e.g. degraded by notifications,
    # then also by collection) — a reason that drops and returns stays
    # silent until the episode ends, so flapping codes cannot spam
    reasons = _alert_reasons(obs)
    if any(reason.split(":")[0].startswith("cloud_llm_") for reason in reasons):
        selection = _cloud_selection(cfg, home)
        if selection is not None:
            obs["cloud_selection"] = selection
    seen = state.get("alerted_reasons")
    if transition:
        seen = set()
    elif seen is None:
        seen = set(reasons)     # state from before this field: no news
    else:
        seen = (set(seen) if isinstance(seen, list)
                and all(isinstance(r, str) for r in seen) else set())
    if scope_changed:
        seen.difference_update(_DELIVERY_UNRESOLVED)
    # a stale file's own codes are not current, but the standalone
    # host's evidence merged into it is (a host that died mid-episode)
    gained = set(reasons) - seen
    new_reason = bool(prior_known and not transition and gained
                  and obs["status"] != "ok"
                  and (obs["status"] != "stale"
                       or any(r.startswith(("standalone_", "attachment_ocr_", CONFIG_BLOCKED))
                              or r == "run_lock_starved" or r in _DELIVERY_CURRENT.values()
                              for r in gained))) or recorded_new
    from mcs_util import valid_hash
    ocr_detail = obs.get('attachment_ocr') or {}
    cohort = ocr_detail.get('failure_cohort')
    if valid_hash(cohort) and ocr_detail.get('queue_status') == 'known':
        if (ocr_detail.get('reason') == 'attachment_ocr_processing_failed'
                and cohort != state.get('ocr_failure_cohort')):
            new_reason = True
        state['ocr_failure_cohort'] = cohort
    alerted_at = state.get("detected_at", state.get("alerted_at"))
    invalid_alert_at = not finite_number(alerted_at) \
        or alerted_at > now
    realert = (obs["status"] != "ok"
               and (invalid_alert_at
                    or now - alerted_at >= REALERT_S))
    # Flapping back into the same degraded episode (degraded -> ok ->
    # degraded with no new reason) inside REALERT_S is not news; severe
    # states (failed/stale/missing/corrupt) always alert on entry.
    episode = state.get("alerted_episode")
    episode = episode if isinstance(episode, dict) else {}
    episode_reasons = episode.get("reasons")
    episode_reasons = (set(episode_reasons) if isinstance(episode_reasons, list)
                       and all(isinstance(r, str) for r in episode_reasons) else None)
    if scope_changed and episode_reasons is not None:
        # A later fault in the new scope must not inherit the old scope's reflap suppression.
        episode_reasons.difference_update(_DELIVERY_UNRESOLVED)
        state["alerted_episode"] = {**episode, "reasons": sorted(episode_reasons)}
    reflap = (transition and obs["status"] == "degraded"
              and episode.get("status") == "degraded" and not realert
              and not (scope_changed and set(reasons) & _DELIVERY_UNRESOLVED)
              and episode_reasons is not None and set(reasons) <= episode_reasons)
    if reflap:
        seen = set(episode_reasons)
    acknowledged_ocr_only = (obs['status'] == 'degraded'
        and ocr_detail.get('reason') in ('attachment_ocr_acknowledged_gap', 'attachment_ocr_policy_excluded')
        and obs.get('state_reasons') == [ocr_detail['reason']]
        and ocr_detail.get('alert_required') is False)
    alert = not acknowledged_ocr_only and obs["status"] != "ok" and (
        (transition and not reflap) or realert or new_reason)
    return _Episode(key=key, transition=transition, recorded=recorded, recorded_seen=recorded_seen,
                    recovered_from=recovered_from, reasons=reasons, seen=seen, new_reason=new_reason,
                    realert=realert, episode=episode, episode_reasons=episode_reasons,
                    acknowledged_ocr_only=acknowledged_ocr_only, alert=alert)


def _hold_decision(state: dict, obs: dict, reasons: list, alert: bool, *, state_path: str,
                   scope_changed: bool, now: float,
                   deadline: int) -> tuple[bool, bool, dict | None, set, bool]:
    """Hold a degraded verdict made only of transient reasons until its streak is trusted and long enough.

    A health.json never yet written is also held for one freshness deadline
    (_first_write_wait).

    Returns (alert, held, streak, reason bases, transient_only)."""
    streak, trusted = _streak(state, obs,
                               fresh=_DELIVERY_UNRESOLVED if scope_changed else ())
    unreadable = _state_unreadable(state_path)
    trusted = trusted and not unreadable
    bases = {r.split(":")[0] for r in reasons}
    transient_only = (obs["status"] == "degraded" and bool(bases)
                      and bases <= TRANSIENT_REASONS
                      and ("stage_errors" not in bases or _errors_transient(obs)))
    ready = bool(streak) and any(streak["count"].get(r, 0) >= STREAK_ALERT for r in bases)
    held = False
    if transient_only and trusted:
        if not ready:
            held, alert = alert or state.get("held_episode") is True, False
        elif state.get("held_episode") is True:
            alert = True                    # the held episode reaches the threshold
    state["held_episode"] = held
    first_write = _first_write_wait(state, obs, now, deadline, unreadable=unreadable)
    if first_write == "hold":
        held, alert = True, False
    elif first_write == "due":
        alert = True                        # the held absence reaches its deadline
    if streak is not None:
        state["streak"] = streak
    else:
        state.pop("streak", None)
    return alert, held, streak, bases, transient_only


def _disk_decision(state: dict, obs: dict) -> tuple[bool, bool]:
    """Low disk has its own dedup; an unavailable disk read keeps the last known value."""
    disk_prev = state.get("disk_low") is True
    disk_low = (obs["disk_low"] if "disk_observed_at" in obs or obs["status"] in OVERALL_STATUS
                else disk_prev)
    disk_alert = disk_low and not disk_prev
    state["disk_low"] = disk_low
    return disk_low, disk_alert


def _build_report(obs: dict, home: str, now: float, deadline: int, *, alert: bool, held: bool,
                  disk_low: bool, disk_alert: bool, recovered_from: str | None,
                  streak: dict | None, bases: set, transient_only: bool) -> dict:
    """The published status: the observation plus this watcher's alert decision."""
    report = dict(obs)
    report.update({"deadline_s": obs.get("deadline_s", deadline), "alert": alert,
                   "disk_low": disk_low, "disk_alert": disk_alert,
                   "watched_at": now, "alert_held": held})
    # Informational only: why scheduled collection is yielding right now.
    pause = writer_lock.gateway_restart_pause(os.path.join(home, "data"), now)
    if pause:
        report["gateway_restart_pause"] = pause
    if recovered_from is not None:
        report["recovered_from"] = recovered_from
    if transient_only and streak and streak["count"]:
        top = max(bases, key=lambda r: streak["count"].get(r, 0))
        report["streak"] = {"count": streak["count"].get(top, 0),
                            "first_at": streak["first_at"].get(top)}
    return report


def _record_verdict(state: dict, obs: dict, ep: _Episode, *, alert: bool, disk_low: bool,
                    disk_alert: bool, now: float) -> dict:
    """Store this verdict and its alerted reasons in the state, and return the reconciled send record."""
    state["last"] = {"status": obs["status"],
                     "health_at": obs.get("health_at"),
                     "evidence_at": _dedup_stamp(obs)}
    if alert:
        state["detected_at"] = now
        state["alerted_episode"] = {"status": obs["status"],
                                    "reasons": sorted(set(ep.reasons) | (
                                        ep.episode_reasons or set()
                                        if ep.episode.get("status") == obs["status"]
                                        else set()))}
    state["alerted_reasons"] = sorted(ep.seen | set(ep.reasons) if alert
                                      else ep.seen)
    if obs["status"] == "stale":
        state["alerted_recorded_delivery_reasons"] = sorted(
            ep.recorded_seen | set(ep.recorded) if alert else ep.recorded_seen)
    else:
        state.pop("alerted_recorded_delivery_reasons", None)
    return _reconcile_delivery(state, obs["status"], ep.key, alert,
                               disk_low, disk_alert, ep.transition,
                               ep.new_reason or ep.realert, now,
                               alert_active=not ep.acknowledged_ocr_only)


def _publish_json(path: str, value: dict) -> bool:
    """Publish one JSON document atomically; False when the store refused it."""
    try:
        safe_io.atomic_publish_text(path, json.dumps(value, ensure_ascii=False))
    except OSError:
        return False
    return True


def _persist(state_path: str, status_path: str, state: dict, report: dict, held: bool) -> None:
    """Save the state, then the status; a failed save is recorded on the report."""
    if not _publish_json(state_path, state):
        report["delivery_error"] = "state_persist_failed"
        if held:        # an unsaved streak cannot grow: never hold the alert back silently
            report["alert"], report["alert_held"] = True, False
    if not _publish_json(status_path, report):
        report["delivery_error"] = "status_persist_failed"


def evaluate(home: str = HOME, now: float | None = None,
             cfg: dict | None = None, *, config_blocked: bool = False) -> dict:
    """Classify current evidence, apply alert dedup, persist state.

    Dedup key is (status, evidence_at) for a stale verdict —
    evidence_at is the unread-collection age or health_at, whichever
    made it stale — and the status alone otherwise: a fresh file
    carries a new health_at every tick, so keying on it would re-alert
    a persistent 'degraded' every 10 minutes. An unchanged verdict
    never re-alerts. ok->ok never alerts even when the file is fresh —
    a healthy producer keeping cadence is not an event. Alerts fire
    on: first non-ok observation, every transition INTO a non-ok
    status, and an unchanged non-ok state
    re-alerted after REALERT_S, plus a fresh non-ok verdict that gains
    a state reason not yet alerted in the current episode. A health.json
    never yet written is held for one freshness deadline first
    (_first_write_wait). 'ok' is only produced by a fresh
    in-deadline file — recovery can never be assumed. State files
    that predate evidence_at are read via health_at.

    Healthy observations and recovery are internal observations only.
    disk_low has its own dedup and a fresh disk-space observation even
    when the health producer is stale; an unavailable disk read preserves
    the last known value."""
    now = time.time() if now is None else now
    if not finite_number(now):
        raise ValueError("health_now_invalid")
    cfg = load_config() if cfg is None else cfg
    deadline = freshness_deadline(cfg)
    state_path = os.path.join(home, STATE_REL)
    status_path = os.path.join(home, STATUS_REL)

    obs = _observe(home, now, cfg, deadline)
    state = load_config(state_path)
    previous_delivery = state.get("delivery_current_reason")
    if not isinstance(previous_delivery, str) or previous_delivery not in _DELIVERY_UNRESOLVED:
        previous_delivery = None
    scope_changed = _apply_delivery_observation(obs, state, home, now, cfg,
                                                config_blocked=config_blocked)
    if config_blocked:
        _apply_config_blocked(obs)
    ep = _episode_news(obs, state, now, cfg, home, scope_changed=scope_changed,
                       previous_delivery=previous_delivery)
    alert, held, streak, bases, transient_only = _hold_decision(
        state, obs, ep.reasons, ep.alert, state_path=state_path, scope_changed=scope_changed,
        now=now, deadline=deadline)
    disk_low, disk_alert = _disk_decision(state, obs)
    report = _build_report(obs, home, now, deadline, alert=alert, held=held, disk_low=disk_low,
                           disk_alert=disk_alert, recovered_from=ep.recovered_from, streak=streak,
                           bases=bases, transient_only=transient_only)
    delivery = _record_verdict(state, obs, ep, alert=alert, disk_low=disk_low,
                               disk_alert=disk_alert, now=now)
    if delivery:
        state["delivery"] = delivery
        report["delivery"] = dict(delivery)
    _persist(state_path, status_path, state, report, held)
    return report


def _archive_unknown(state: dict, delivery: dict) -> None:
    """Unresolved history is evidence, but the state file must stay
    bounded: keep the newest UNKNOWN_HISTORY records."""
    held = state.get("unknown_deliveries")
    held = held if isinstance(held, list) else []
    state["unknown_deliveries"] = [*held[-UNKNOWN_HISTORY:], dict(delivery)][-UNKNOWN_HISTORY:]


def _reconcile_delivery(state: dict, status: str, key: tuple,
                        alert: bool, disk_low: bool, disk_alert: bool,
                        transition: bool, new_reason: bool,
                        now: float, *, alert_active: bool = True) -> dict:
    """Carry over or replace the durable send record for this verdict.

    pending/not_sent deliveries survive only while their component is
    still active; an unknown outcome is held verbatim — it can neither
    be retried nor manufactured into a success. A REALERT_S re-alert
    arrives as new_reason: it is a fresh alert, not a retry, so a lost
    send cannot silence a persisting incident forever."""
    delivery = state.get("delivery")
    delivery = delivery if isinstance(delivery, dict) else {}
    current_alert = bool(delivery.get("alert") and status != "ok" and alert_active)
    current_disk_alert = bool(delivery.get("disk_alert") and disk_low)
    if delivery.get("outcome") == "unknown" and not (current_alert or current_disk_alert):
        # Recovery resolves the incident, not its uncertain send outcome.
        # Retain the witness as unknown; do not manufacture a successful send.
        _archive_unknown(state, delivery)
        state.pop("delivery", None)
        delivery = {}
    elif delivery.get("outcome") in ("pending", "not_sent"):
        # Old provably-unsent alerts may not be retried with a healthy
        # current report. Keep any still-active low-disk component.
        delivery.update(alert=current_alert, disk_alert=current_disk_alert)
        if not (current_alert or current_disk_alert):
            delivery.update(outcome="superseded", superseded_at=now)
    delivery_key = [*key, disk_low, state["alerted_reasons"]]
    if (alert or disk_alert) and not (delivery.get("outcome") == "unknown"
                                     and not (transition or new_reason or disk_alert)):
        # An uncertain send stays held, including hourly observations
        # of the same incident. A new verdict/reason is a different alert.
        if delivery.get("key") != delivery_key or delivery.get("outcome") in ("delivered", "superseded") \
                or (new_reason and delivery.get("outcome") == "unknown"):
            if delivery.get("outcome") == "unknown":
                _archive_unknown(state, delivery)
            delivery = {"key": delivery_key, "outcome": "pending",
                        "alert": bool(alert), "disk_alert": disk_alert}
        elif delivery.get("outcome") != "unknown":
            delivery.update(alert=bool(alert or delivery.get("alert")),
                            disk_alert=bool(disk_alert or delivery.get("disk_alert")))
    return delivery


def deliver_alert(cfg: dict, text: str, *, config_path: str | None = None) -> bool | None:
    """Best-effort copy of an alert line to the system notification
    target. cron/launchd stdout only reaches a log file, and the
    outbox drains inside run_check — the very producer a stale verdict
    says is down — so this uses notify_flush's sender directly.
    Return True for delivered, False for provably unsent, None for an
    uncertain outcome which must not be blindly repeated."""
    try:
        import notify_sender
        import mcs_util
        target = notify_sender.target(cfg, "run_failed")
        if not target:
            return False
        argv = notify_sender.send_argv(cfg, target, config_path or mcs_util.CONF_PATH, kind='run_failed')
    except Exception:
        return False                   # transport has not been called
    try:
        notify_sender.send(argv,
                           "[MCSLOG] 監視警報\n" + text,
                           deadline=time.monotonic() + 60)
        return True
    except (notify_sender.SendFailed, notify_sender.SendUsage):
        return False
    except Exception:
        return None                    # includes _SendUncertain


# code -> (what happened, in plain words / what to do next)
_BACKUP_FAILURE_JA = {
    "backup_retention_capacity": (
        "前回のバックアップは保持上限で失敗しました",
        "保存済みバックアップと保持条件を管理者が確認"),
    "backup_cipher_unavailable": (
        "前回のバックアップで暗号化ツールを利用できませんでした",
        "バックアップ設定とOpenSSLの実行環境を確認"),
}


def _hours(seconds) -> str:
    return f"{seconds / 3600:.1f}時間" if finite_number(seconds) else ""


def _measurement_unknown(block, now) -> bool:
    """An unknown block, or a carried measurement past the render stall age, is unmeasured."""
    if not isinstance(block, dict):
        return False
    observed = block.get('observed_at')
    return block.get('status') == 'unknown' or block.get('status') == 'stale_measurement' and not (
        finite_number(observed) and 0 <= now - observed <= CARD_STALL_S)


def _part_breakdown(parts, total):
    if not isinstance(parts, dict) or not _count(total):
        return None
    states, plans = parts.get('by_state'), parts.get('by_plan')
    if (not isinstance(states, dict) or set(states) != {'pending', 'unknown', 'not_sent', 'held'}
            or not isinstance(plans, dict) or set(plans) != {'current', 'superseded'}
            or not all(_count(n) for n in (*states.values(), *plans.values()))
            or sum(states.values()) != total or sum(plans.values()) != total):
        return None
    return {'by_state': dict(states), 'by_plan': dict(plans)}


def _tracking_parts(parts):
    """Validate a separate operational population without changing undelivered facts."""
    if not isinstance(parts, dict) or not _count(parts.get('total')):
        return None
    total, active, closed, unknown = (parts.get(key) for key in (
        'total', 'active_total', 'acknowledged_unresolved_total', 'unknown_parts_total'))
    raw = _part_breakdown(parts, total)
    current = {'by_state': parts.get('active_by_state'), 'by_plan': parts.get('active_by_plan')}
    observed = _part_breakdown(current, active)
    if (raw is None or observed is None or not all(_count(n) for n in (active, closed, unknown))
            or active + closed != total or not _count(parts.get('active_cards'))
            or not _count(parts.get('cards')) or parts['active_cards'] > parts['cards']
            or unknown < raw['by_state']['unknown']
            or any(observed['by_state'][key] != raw['by_state'][key] for key in ('pending', 'unknown', 'held'))
            or any(observed['by_state'][key] > raw['by_state'][key] for key in raw['by_state'])
            or observed['by_plan']['current'] != raw['by_plan']['current']
            or observed['by_plan']['superseded'] > raw['by_plan']['superseded']):
        return None
    return {'total': active, **observed, 'closed': closed, 'unknown': unknown}


def _watch(args, cfg, *, config_blocked: bool = False) -> int:
    report = evaluate(home=args.home, now=args.now, cfg=cfg, config_blocked=config_blocked)
    if config_blocked:
        # recovery requests need verified settings; alerting does not
        report["auto_recovery"] = {"enabled": False, "actions": [], "reason": CONFIG_BLOCKED}
    elif getattr(args, "send", False) and args.now is None:
        try:
            from health_recovery import run as auto_recovery
            report["auto_recovery"] = auto_recovery(
                report, args.home, cfg, report["watched_at"])
        except Exception:
            report["auto_recovery"] = {"enabled": False, "actions": [],
                                       "reason": "recovery_error"}
        try:
            from notify_auto_repair import run as auto_repair
            report["auto_repair"] = auto_repair(args.home, cfg, report["watched_at"])
        except Exception:
            report["auto_repair"] = {"enabled": False, "actions": [],
                                     "reason": "repair_error"}
    if "auto_recovery" in report or "auto_repair" in report:
        if not _publish_json(os.path.join(args.home, STATUS_REL), report):
            report["delivery_error"] = "status_persist_failed"
    import health_alert_text  # renders this report; imports health_watch, so loaded here
    for line in health_alert_text._alert_lines(report):
        print(line)
    if report.get("delivery_error"):
        return 1
    delivery = report.get("delivery") or {}
    now = report["watched_at"]
    tried = delivery.get("attempted_at")
    if delivery.get("outcome") not in ("pending", "not_sent") \
            or (finite_number(tried) and now - tried < DELIVERY_RETRY_S):
        return 0
    lines = health_alert_text._alert_lines({**report, "alert": delivery.get("alert"),
                          "disk_alert": delivery.get("disk_alert")})
    if not lines:
        return 0
    state_path = os.path.join(args.home, STATE_REL)
    state = load_config(state_path)
    if state.get("delivery") != delivery:
        return 1                         # persistence failed or evidence changed
    delivery.update(outcome="unknown", attempted_at=now)
    state["delivery"] = delivery
    # Durable before crossing the wire: a killed watcher never
    # turns a possibly delivered message into a retryable send.
    if not _publish_json(state_path, state):
        report["delivery_error"] = "state_persist_failed"
        report["delivery"] = {**delivery, "outcome": "not_sent"}
        _publish_json(os.path.join(args.home, STATUS_REL), report)
        return 1                         # never send without the intent witness
    outcome = deliver_alert(cfg, "\n".join(lines), config_path=getattr(args, 'config', None) or CONF_PATH)
    delivery["outcome"] = ("delivered" if outcome is True else
                           "not_sent" if outcome is False else "unknown")
    if outcome is True:
        state["alerted_at"] = now
    report["delivery"] = dict(delivery)
    if not _publish_json(state_path, state):
        report["delivery_error"] = "state_persist_failed"
    if not _publish_json(os.path.join(args.home, STATUS_REL), report):
        return 1
    if report.get("delivery_error"):
        return 1                         # old unknown witness safely holds the send
    return 0


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description="MCS health watcher")
    ap.add_argument("--home", default=HOME)
    ap.add_argument("--now", type=float, default=None,
                    help="inject clock for tests/dry-run")
    ap.add_argument("--send", action="store_true",
                    help="allow automatic coordinated restart requests during live monitoring")
    ap.add_argument("--config", default=None,
                    help="config.json path (default ~/.mcs/config.json)")
    args = ap.parse_args(argv)
    if args.now is not None and not finite_number(args.now):
        ap.error("now must be a finite number")
    blocked = False
    try:
        cfg = _load_config(args.config or CONF_PATH)
        if cfg is None:
            raise ValueError("configuration_unreadable")
    except FileNotFoundError:
        cfg = {}                         # legacy installs may not have common settings yet
    except (ProviderSettingsUnreadable, OSError, ValueError, TypeError, RecursionError):
        # Keep the fault observable even when settings cannot supply an alert target.
        # Only the alert-only view may be used; recovery still needs verified settings.
        print(json.dumps({"status": "blocked", "reason": CONFIG_BLOCKED}), file=sys.stderr)
        blocked, cfg = True, alert_only_config(args.config or CONF_PATH)
    # A wedged watcher would hold the lock and turn every later run into a
    # silent no-op: the default SIGALRM action ends it. The send witness is
    # already durable as 'unknown' before the wire, so a kill never re-sends.
    signal.alarm(WATCH_TIMEOUT_S)
    try:
        directory = os.path.join(args.home, "data")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd = safe_io.open_lock_file(os.path.join(directory, "health_watch.lock"))
        with safe_io.fdopen_owned(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code = _watch(args, cfg, config_blocked=blocked)
            return 1 if blocked else code
    except BlockingIOError:
        return 0                         # the existing watcher owns this observation
    except OSError:
        return 1                         # unavailable state store is not successful delivery
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    # launched by path: health_alert_text and health_recovery import this module
    # back by name, so they must get this instance rather than a second copy
    sys.modules.setdefault("health_watch", sys.modules[__name__])
    sys.exit(main())

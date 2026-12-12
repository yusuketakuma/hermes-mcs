#!/usr/bin/env python3
"""MCS unread check — cron/launchd entry point (orchestrator only).

Responsibility split:
- this file      : args, flock, deadline, stage ORDER, run status,
                   outermost exception boundary
- collection_stages.py : bounded collection, cursor/ack state
- session_recovery.py  : in-run relogin + stage replay, run alerts, outage
- run_stage_budget.py  : stage timing/deferral and open-transaction checks
- run_derive.py        : derived-data stage inside the work deadline
- run_snapshot_gate.py : run-lock release/reacquire around snapshot checks
- run_command_modes.py : consent-only and commands-only entry modes
- command_drain.py     : data/cmd request ingest
- mcs_adapter.py : MCS fetch orchestration; read API, auth, CDP and download
                   live in mcs_read_api/mcs_authentication/mcs_cdp/mcs_download
                   (the only MCS network surface)
- ledger.py      : writer connection and transactions; schema, migrations,
                   outbox and jobs live in ledger_schema/ledger_migrations/
                   ledger_outbox/ledger_jobs
- job_ops.py     : fetch_jobs drains, discovery, trickle
                   deep-import seeding, thread merge
- run_check_housekeeping.py: local backup/upkeep/pruning/log rotation
                   under the caller's run lock
- local_backup.py: daily verified backups of the ledger and home-care records
- maintenance.py : log rotation, pruning, snapshot publish, DB upkeep
- extract*/rollup/notify_flush : derived-data + delivery stages

Exit codes:
  0 = run ok (may include per-patient partial failures — see result.errors)
  1 = run failed (bootstrap/network/schema-level failure)
  2 = session expired mid-run — stages attempt one auto_login at the
      failure point and retry; exit 2 means the run still aborted
      (relogin failed or the session re-died). The notice carries the
      outcome: 'session_recovered' on success, 'session_expired' with
      auto_login=<state> on failure -> human re-login
  3 = run entry refused (writer contention, source/update fence,
      or entry deadline)

Privacy: stdout/stderr carries ids, counts, states only. Patient names,
bodies, tokens never leave this process except into the local ledger and
(once external send was explicitly approved) the notify channel.

Read-ack gate: --mark-read only marks a patient when its fetch_state is
'complete' AND the ledger commit succeeded, and it always sends the exact
snapshot timestamp returned by list_unread(). A response that fails to
parse records status='unknown', never 'confirmed'.
"""
import argparse
import json
import math
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from contextlib import suppress

# flat-import bootstrap: put mcs/ root on sys.path, then _mcs_path
# registers every subdir holding .py files, at any depth, as an import root
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
import _mcs_path  # noqa: F401
import safe_io  # noqa: E402
import writer_lock

# Stamp the source before the other imports: a merge checkout that lands
# while they load then changes the stamp and the tick refuses (IA-081).
try:
    _CODE_STAMP = writer_lock.code_stamp_checked()
except OSError:
    _CODE_STAMP = None
import semantic_drain
import semantic_policy
from mcs_adapter import MCSAdapter
from mcs_contract import MCSError, SessionExpired, describe_error
from ledger import Ledger, message_write_failure_diagnostic
from mcs_util import CACHE, CONF_PATH, DB, HOME, load_config
from writer_lock import RUN_LOCK, UPDATE_MARKER_NAME, RunLockLost, acquire_run_lock
import job_ops
import collection_diagnostics
import collection_stages
import health_heartbeat
import health_report
import local_backup
import maintenance
import notify_flush
import run_interrupt
import command_drain
import run_command_modes
import run_derive
import run_check_housekeeping
import run_snapshot_gate
import session_recovery
from run_stage_budget import (
    RUN_DEADLINE_S, TickTransactionOpen, _defer_stage, _require_closed_transaction,
    _run_stage, _stage_timer)

# canonical run-lock path lives in writer_lock; the local alias keeps the
# module attribute names (monkeypatch surface for tests) unchanged
LOCKFILE = RUN_LOCK
RUN_BUSY_TIMEOUT_MS = 120_000  # heartbeat writes wait out the worker lock lottery
ARRIVAL_NOTIFY_BUDGET_S = 60  # leave time for collection even when a text sender is slow
# the armed watchdog's exit time (monotonic); backup and DB upkeep start
# only when they fit before it, less this margin for the tail stages
_WATCHDOG_EXIT_AT: float | None = None
HARD_DEADLINE_MARGIN_S = 10
BACKUP_VALIDATION_RETURN_S = 10.0
HEALTH_PUBLISH_RESERVE_S = 5.0


def _config() -> dict:
    return load_config(CONF_PATH)


# ---------- health contract (F20) ----------
# exit code says whether the PROCESS survived; health.json says how the
# SUBSYSTEMS did. Monitors must read this file — a partial run exits 0
# by design (work happened), so exit-status-only monitoring hides it.

def _unread_collection_succeeded(result: dict, status: str) -> bool:
    """Whether this tick actually completed its unread snapshot pass."""
    snapshot_ts = result.get("snapshot_ts")
    return (status not in ("failed", "session_expired")
            and not result.get("jobs_only")
            and not result.get("collection_skipped")
            and isinstance(snapshot_ts, (int, float))
            and not isinstance(snapshot_ts, bool)
            and math.isfinite(snapshot_ts))


def _write_health(ledger, result: dict, status: str,
                  run_id: int | None = None, *, cfg: dict | None = None) -> None:
    """Atomic health.json — monitoring consumes this file. A write
    failure must never turn committed ingest work into a crash, but it
    must not be silent either: a durable 'health_write_failed' incident
    is queued so the gap is itself visible (GAP-1)."""
    try:
        if "heartbeat" not in result and _unread_collection_succeeded(result, status):
            heartbeat = health_heartbeat.send_configured_heartbeat(
                cfg, deadline=_hard_deadline())
            if heartbeat is not None:
                result["heartbeat"] = heartbeat
        health = health_report.build_health(
            ledger.db, result, status, run_id=run_id, cfg=cfg,
            deadline=_hard_deadline())
        if ledger.db.in_transaction:
            result["errors"].append("tick: transaction_open")
            return
        result["health"] = health
        safe_io.atomic_publish_text(
            health_report.HEALTH_FILE, json.dumps(health, ensure_ascii=False))
        if health["health_watch"]["stalled"]:
            # the watcher is the alert path for everything else, so only the
            # producer's own outbox can say that it stopped
            with suppress(Exception):
                session_recovery.queue_run_alert(
                    ledger, "health_watch_stalled", run_id, health["health_watch"]["state"])
    except Exception as e:
        result["errors"].append(
            f"health_write_failed: {type(e).__name__}")
        if not ledger.db.in_transaction:
            with suppress(Exception):
                session_recovery.queue_run_alert(
                    ledger, "health_write_failed", run_id, type(e).__name__)
LOCK_WAIT_S = 150


def _entry_code_current() -> bool:
    """Refuse a tick when its loaded source identity is uncertain."""
    try:
        return _CODE_STAMP is not None and writer_lock.code_stamp_checked() == _CODE_STAMP
    except OSError:
        return False


def _entry_update_pending() -> bool:
    """Check the marker without interpreting an inaccessible marker as absent."""
    try:
        os.lstat(os.path.join(HOME, 'data', UPDATE_MARKER_NAME))
    except FileNotFoundError:
        return False
    return True


def _code_changed(result: dict) -> bool:
    """True once the mcs/ tree changed under this tick; records 'code_changed' once.

    Stages that import modules lazily (derive, semantic) are skipped from
    then on, so a tick overlapping a deploy never mixes code generations."""
    if "code_changed" in result["errors"]:
        return True
    if writer_lock.code_stamp() == _CODE_STAMP:
        return False
    result["errors"].append("code_changed")
    return True


# ---------- metadata orchestration ----------

def _run_metadata_shadow(adapter, ledger, result, deadline, cfg, *, manual=False):
    """Select off, storage-only shadow, or publish mode for scheduled and manual runs."""
    enabled = cfg.get("metadata_shadow", False)
    reason = ("config_invalid" if type(enabled) is not bool else
              "code_changed" if _code_changed(result) else
              "disabled" if not (enabled or manual) else None)
    if reason:
        result["metadata_shadow"] = {"mode": "off", "reason": reason}
        return
    # a non-bool switch is off: publishing or actor walks need an explicit true
    collection_stages.stage_metadata_shadow(adapter, ledger, result, deadline,
                          publish=cfg.get("metadata_refresh_publish") is True,
                          actors=cfg.get("metadata_actors") is True, cfg=cfg)


def _report_open_transaction(ledger, result):
    if not ledger.db.in_transaction:
        return False
    # A leaked transaction (bare commit failed under SQLITE_BUSY, or a crashed
    # writer) would make _fail_run/_write_health skip too: recover it here so
    # the run and health records still land. Rollback can itself hit the same
    # lock — only when the transaction is really gone may the caller proceed.
    with suppress(Exception):
        ledger.db.rollback()
    if not ledger.db.in_transaction:
        if "tick: transaction_open_rolled_back" not in result["errors"]:
            result["errors"].append("tick: transaction_open_rolled_back")
        return False
    if "tick: transaction_open" not in result["errors"]:
        result["errors"].append("tick: transaction_open")
    result["ok"] = False
    print(json.dumps(result, ensure_ascii=False))
    return True


# ---------- main ----------

def _semantic_enabled(ledger, cfg, result) -> bool:
    """Resolve the semantic layer's mode and refresh stale projections.
    Config/module trouble forces semantic OFF — but it must be visible:
    an enforced pipeline silently disabled is a missed evaluation, not
    a clean "no work" tick."""
    try:
        from semantic_publication import invalidate_projections
        scfg, errors = semantic_policy.runtime_config(cfg)
        # an invalid block also closes legacy extraction admission
        # (extract_llm.legacy_admissions) — surface it every tick
        for e in errors:
            if e not in result["errors"]:
                result["errors"].append(e)
        invalidate_projections(ledger.db, scfg)
        return scfg["mode"] != "off"
    except Exception as e:
        result["errors"].append(f"semantic_init: {type(e).__name__}")
        return False


def _semantic_seeding(cfg) -> bool:
    """Whether new input is queued as semantic jobs: only while a feature reads their results."""
    try:
        scfg, errors = semantic_policy.runtime_config(cfg)
    except Exception:
        return False   # _semantic_enabled already reported the failure
    return not errors and semantic_policy.primary_verdicts_consumed(scfg)


def _collection_account_ok(adapter, cfg, result) -> bool:
    """Verify the session against the configured execution account before
    any patient data is collected. A proven mismatch stops collection
    and read-marking for the tick (queued stamps still meet their own
    pre-send proof and are rejected); an unprovable account (no direct
    id from /users/self, or the endpoint failing) never blocks collection —
    writes stay off because their own pre-send proof cannot pass. Unbound
    legacy installs keep collecting during the v1.3.3 migration period and
    are surfaced through setup check / health instead."""
    import mcs_account
    _user_id, status = mcs_account.resolve_account(cfg)
    if status == "alias_conflict":
        result["errors"].append("config: mcs_account_user_id_conflict")
        result["account_mismatch"] = True
        return False
    verdict = mcs_account.session_account_ok(adapter, cfg)
    if verdict is False:
        result["errors"].append("account_mismatch")
        result["account_mismatch"] = True
        return False
    return True


def _stage_fetch(adapter, ledger, args, cfg, result, deadline, run_id,
                 seed_on, notify_max_age_s, ack_exclusions=None):
    """Priority fetch work — unread, optional self-post probes, then
    backfill — skipped entirely by --jobs-only runs."""
    if args.jobs_only:
        result["jobs_only"] = True
        return
    notify = not getattr(args, "no_notify", False)
    if notify:
        # A previous unread walk may have exhausted its deadline after committing arrivals.
        checked_event = _deliver_arrivals(ledger, cfg, result, deadline)
    outage_since = session_recovery.outage_since()
    if outage_since is not None:
        result["outage_since"] = outage_since
    session_recovery.with_relogin(adapter, ledger, result, "unread",
                  collection_stages.stage_unread, adapter, ledger, result, deadline,
                  run_id, mark_read=args.mark_read, semantic=seed_on,
                  notify_max_age_s=notify_max_age_s, ack_exclusions=ack_exclusions)
    _require_closed_transaction(ledger, result)
    self_posts = cfg.get("self_posts", False)
    if type(self_posts) is not bool:
        result["errors"].append("config: self_posts_invalid")
        self_posts = False
    # probe BEFORE backfill: backfill notifies unread rows only, so an
    # own / other-read post on its first pages would be stored silently
    # and the probe would then see the latest id as already stored
    window = None
    if self_posts:
        window = session_recovery.with_relogin(adapter, ledger, result, "self_probe",
                      collection_stages.stage_self_probe, adapter, ledger, result,
                      deadline, run_id, semantic=seed_on,
                      notify_max_age_s=notify_max_age_s, ack_exclusions=ack_exclusions)
        _require_closed_transaction(ledger, result)
    if notify:
        _deliver_arrivals(ledger, cfg, result, deadline, after_event=checked_event)
    probe_after = result.pop("self_probe_after", None)
    if args.no_backfill:
        # no backfill to finish the probe's walk this run
        result["errors"].extend(f"probe {pid}: history_incomplete"
                                for pid in probe_after or {})
    else:
        session_recovery.with_relogin(adapter, ledger, result, "backfill",
                      collection_stages.stage_backfill, adapter, ledger, result, deadline,
                      run_id, semantic=seed_on,
                      notify_max_age_s=notify_max_age_s,
                      notify_all_new=outage_since is not None,
                      notify_after=probe_after, ack_exclusions=ack_exclusions,
                      order=window)
        _require_closed_transaction(ledger, result)
    if outage_since is not None:
        collection_stages.seed_outage_catchup(ledger, result, outage_since)


def _drain_tick_commands(ledger, cfg, result, deadline):
    """Apply restore reconciliation and operator commands before interactive grants."""
    import notify_spool
    root = notify_spool.data_root(ledger)
    try:
        notify_spool.ensure_dirs(root)
        # a DB restore holds send grants until the journal-vs-DB reconcile
        # lands — run it before any command (a never-started approval) applies
        if notify_spool.restore_pending(root) is not None:
            import notify_reconcile
            rep = notify_reconcile.reconcile_after_restore(
                ledger, cfg)
            result["restore_reconcile"] = rep["counts"]
            _require_closed_transaction(ledger, result)
    except TickTransactionOpen:
        raise
    except Exception as e:
        result["errors"].append(f"restore_reconcile:{type(e).__name__}")
    _require_closed_transaction(ledger, result)
    command_drain.drain_commands(ledger, result)
    _require_closed_transaction(ledger, result)
    try:
        # interactive-notification command channel: plugin receipts
        # and card actions apply mid-tick, not just via the watcher
        import notify_cmds
        notify_cmds.drain_int_commands(
            ledger, result, cfg, root,
            deadline=deadline)
    except TickTransactionOpen:
        raise
    except Exception as e:
        result["errors"].append(f"cmd_int: {type(e).__name__}")
    _require_closed_transaction(ledger, result)


def _drain_human_commands(adapter, ledger, cfg, result, deadline):
    """Apply operator commands, then run the stamp drain whose own pre-send
    account proof sends, reconciles or rejects each queued operation."""
    _drain_tick_commands(ledger, cfg, result, deadline)
    # Human intent was committed above; external mutations never run in that TX.
    try:
        import stamp_write
        if stamp_write.configured(cfg):
            result["stamps"] = stamp_write.drain(
                ledger, adapter, cfg, os.path.join(HOME, "data"), deadline)
    except Exception as e:
        result["errors"].append(f"stamps: {type(e).__name__}")
    _require_closed_transaction(ledger, result)


def _run_jobs(adapter, ledger, args, cfg, result, deadline, seed_on,
              notify_max_age_s, ack_exclusions=()):
    """Durable job machinery — command ingest, discovery, reply and
    history drains, trickle seeding, reconcile and self profile."""
    # cmd ingest first so requests are due THIS run; discovery and
    # trickle seeding only enqueue — the drains below execute them.
    _drain_human_commands(adapter, ledger, cfg, result, deadline)
    job_ops.seed_discovery(ledger)
    _require_closed_transaction(ledger, result)
    discover_archived = cfg.get("discover_archived", False)
    if type(discover_archived) is not bool:
        result["errors"].append("config: discover_archived_invalid")
        discover_archived = False
    session_recovery.with_relogin(adapter, ledger, result, "discovery",
                  job_ops.run_discovery, adapter, ledger, result,
                  deadline, include_archived=discover_archived)
    _require_closed_transaction(ledger, result)
    session_recovery.with_relogin(adapter, ledger, result, "reply_jobs",
                  job_ops.run_reply_jobs, adapter, ledger, result,
                  deadline, semantic=seed_on,
                  notify_max_age_s=notify_max_age_s, ack_exclusions=ack_exclusions)
    _require_closed_transaction(ledger, result)
    session_recovery.with_relogin(adapter, ledger, result, "history_jobs",
                  job_ops.run_history_jobs, adapter, ledger, result,
                  deadline, trickle=False, semantic=seed_on,
                  notify_max_age_s=notify_max_age_s, ack_exclusions=ack_exclusions)
    _require_closed_transaction(ledger, result)
    if getattr(args, "mark_read", False):
        # after every import path of this tick has stored its replies
        session_recovery.with_relogin(adapter, ledger, result, "thread_read",
                      collection_stages.stage_thread_read, adapter, ledger, result, deadline,
                      exclude_projects=ack_exclusions)
        _require_closed_transaction(ledger, result)

    if args.download_files:
        session_recovery.with_relogin(adapter, ledger, result, "attachments",
                      collection_stages.stage_attachments, adapter, ledger, result, deadline,
                      semantic=seed_on)
        _require_closed_transaction(ledger, result)

    # -- idle-capacity deep history (trickle) ----------------------
    deep_history = cfg.get("deep_history", True)
    trickle_pages = cfg.get("trickle_pages", 3)
    if type(deep_history) is not bool:
        result["errors"].append("config: deep_history_invalid")
        deep_history = True
    if type(trickle_pages) is not int or not 1 <= trickle_pages <= 40:
        result["errors"].append("config: trickle_pages_invalid")
        trickle_pages = 3
    # deep_history gates NEW seeding only — already-pending jobs
    # (including archived patients' history_head final syncs) still
    # drain on idle capacity. Same contract as discover_archived:
    # a switch stops new work, never abandons committed work.
    if deep_history:
        seeded = job_ops.seed_trickle(ledger)
        _require_closed_transaction(ledger, result)
        if seeded:
            result["trickle_seeded"] = seeded
    # --jobs-only runs exist FOR this work: bigger slice of the
    # window, smaller safety margin than the priority tick
    session_recovery.with_relogin(adapter, ledger, result, "trickle_jobs",
                  job_ops.run_history_jobs,
                  adapter, ledger, result, deadline, trickle=True,
                  trickle_pages=trickle_pages,
                  max_jobs=8 if args.jobs_only else None,
                  min_margin=30 if args.jobs_only else None,
                  semantic=seed_on, notify_max_age_s=notify_max_age_s,
                  ack_exclusions=ack_exclusions)
    _require_closed_transaction(ledger, result)

    # -- post-import reconcile: edits/deletions below the cutoff ---
    session_recovery.with_relogin(adapter, ledger, result, "reconcile",
                  job_ops.run_reconcile_jobs, adapter, ledger, result,
                  deadline, semantic=seed_on, ack_exclusions=ack_exclusions,
                  notify_max_age_s=notify_max_age_s)
    _require_closed_transaction(ledger, result)

    # own identity: name/professions/stations from MCS, persisted
    # as the signal engine's default self (config overrides). Never
    # fails the run — an unusable profile is a logged warning. The
    # profile rarely changes: refresh it on deep (--jobs-only) runs, and
    # on a tick until a directly observed profile replaces any legacy copy.
    try:
        import self_identity
        if args.jobs_only or self_identity.needs_profile_fetch(ledger.db):
            prof = adapter.self_profile()
            _require_closed_transaction(ledger, result)
            with ledger.db:
                if self_identity.record_self_profile(ledger.db, prof):
                    result["self_profile"] = "updated"
            _require_closed_transaction(ledger, result)
            _refresh_station_staff(adapter, ledger, prof, result)
    except TickTransactionOpen:
        raise
    except Exception as e:
        result["errors"].append(f"self_profile: {type(e).__name__}")
    _require_closed_transaction(ledger, result)


def _refresh_station_staff(adapter, ledger, prof, result):
    """The own station roster (task assignee choices) follows the
    profile's cadence. Optional data: a failure keeps the stored roster
    and is reported as ``result["station_staff"]`` — never in
    ``errors``, so it cannot degrade health on every jobs-only run."""
    import self_identity
    try:
        stations = prof.get("stations") or []
        staff = adapter.station_staffs(stations)
        _require_closed_transaction(ledger, result)
        if stations:
            with ledger.db:
                if self_identity.record_station_staff(ledger.db, staff):
                    result["station_staff"] = "updated"
    except TickTransactionOpen:
        raise
    except Exception as e:
        result["station_staff"] = f"failed: {type(e).__name__}"


def _notify_max_age_s(cfg, result):
    """Validated notify_max_age_h config as seconds, or None."""
    mah = cfg.get("notify_max_age_h")
    if mah is None:
        return None
    try:
        seconds = float(mah) * 3600 if type(mah) in (int, float) else 0
    except (ValueError, OverflowError):
        seconds = 0
    if not math.isfinite(seconds) or seconds <= 0:
        result["errors"].append("config: notify_max_age_h_invalid")
        return None
    return seconds


def _flush_notifications(ledger, result, deadline, *, arrivals_after=None):
    """Retain delivery outcomes across the arrival, normal and failure flushes.

    An arrival flush is an early, budget-bounded chance: what it leaves due
    stays queued for the tick's full flush, which accounts for it itself.
    Its skips count on every exit and are withdrawn only once a full flush
    has returned its own account of the queue."""
    outcome = notify_flush.flush(ledger, deadline=deadline, arrivals_after=arrivals_after)
    counts = result.setdefault("notify", {})
    if arrivals_after is None:
        withdrawn = counts.pop("arrival_skipped", 0)
        if withdrawn:
            counts["skipped"] -= withdrawn
    else:
        # A restore-pending skip is deferred out of the due window, so no full
        # flush can recount it: only the skips left due are withdrawable.
        due_skips = outcome.get("skipped", 0) - outcome.get("restore_pending", 0)
        if due_skips > 0:
            counts["arrival_skipped"] = counts.get("arrival_skipped", 0) + due_skips
    for key, value in outcome.items():
        counts[key] = counts.get(key, 0) + value
    return outcome


def _deliver_arrivals(ledger, cfg, result, deadline, *, after_event=0):
    """Flush due arrivals, returning the queue boundary so an empty fetch does not retry them."""
    import notify_spool
    _require_closed_transaction(ledger, result)
    checked = after_event
    try:
        started = time.monotonic()
        deadline = min(deadline, started + ARRIVAL_NOTIFY_BUDGET_S)
        if started >= deadline or not ledger.db.execute(
                "SELECT 1 FROM notify_outbox WHERE kind='new_messages' AND state IN ('pending','failed') "
                "AND next_try<=? AND event_id>? LIMIT 1", (time.time(), after_event)).fetchone():
            return checked
        checked = ledger.db.execute("SELECT MAX(event_id) FROM notify_outbox").fetchone()[0]
        root = notify_spool.data_root(ledger)
        if notify_spool.restore_pending(root) is not None:
            return checked  # the normal command stage owns restore reconciliation
        _drain_tick_commands(ledger, cfg, result, deadline)
        notify_spool.publish_restore_holds(ledger, root)
        notify_spool.publish_flags(cfg, root)
        issued_at = time.time()
        outcome = _flush_notifications(ledger, result, deadline, arrivals_after=after_event)
        _require_closed_transaction(ledger, result)
        if outcome.get("dispatched") and time.monotonic() < deadline:
            _drain_tick_commands(ledger, cfg, result, deadline)
            remaining = deadline - time.monotonic()
            # A grant moves its render to sending. Only fresh specs still waiting
            # for the worker's 2s poll need another chance before a long backfill.
            if remaining > 0 and ledger.db.execute(
                    "SELECT 1 FROM notification_renders WHERE state='queued' AND updated_at>=? "
                    "AND spec_published=1 LIMIT 1", (issued_at,)).fetchone():
                time.sleep(min(3, remaining))
                _drain_tick_commands(ledger, cfg, result, deadline)
    except TickTransactionOpen:
        raise
    except Exception as e:
        result["errors"].append(f"notify: {type(e).__name__}")
    finally:
        _require_closed_transaction(ledger, result)
    return checked


def _deliver(ledger, args, cfg, result, deadline):
    """Committed sends first — notify outbox flush, live-card sweep and
    card gc — ahead of any new semantic analysis (§19.1)."""
    import notify_card_maintenance
    import notify_auto_verify
    import notify_digest
    try:
        import notify_periodic_summary
        # the morning brief must commit first: its receipt is what may suppress the digest
        if notify_periodic_summary.maybe_issue(ledger, cfg):
            result["periodic_summary"] = 1
    except Exception as e:
        result["errors"].append(f"periodic_summary: {type(e).__name__}")
    try:
        # 🌅 queued even under --no-notify; the next flush sends it
        if notify_digest.maybe_enqueue(ledger, cfg):
            result["daily_digest"] = 1
    except Exception as e:
        result["errors"].append(f"daily_digest: {type(e).__name__}")
    _require_closed_transaction(ledger, result)
    try:
        import notify_urgent
        result["urgency_followups"] = notify_urgent.maybe_enqueue(ledger, cfg)
    except Exception as e:
        result["errors"].append(f"urgency_followups: {type(e).__name__}")
    _require_closed_transaction(ledger, result)
    if not args.no_notify:
        try:
            # ⏰ due/overdue task reminders join this tick's flush
            n = _run_stage(result, "task_reminders", deadline,
                           notify_card_maintenance.task_reminders, ledger, cfg,
                           stop_sql=ledger.db)
            if n:
                result["task_reminders"] = n
        except Exception as e:
            result["errors"].append(f"task_reminders: {type(e).__name__}")
        _require_closed_transaction(ledger, result)
        try:
            _flush_notifications(ledger, result, deadline)
        except Exception as e:
            result["errors"].append(f"notify: {type(e).__name__}")
        _require_closed_transaction(ledger, result)
    try:
        # live-card sweep: edits/deletes, signal resolves, archive
        # revokes, deferral expiry, stuck spec repair — bounded; cards
        # left at the deadline keep their place for the next run
        sweep = _run_stage(result, "card_sweep", deadline,
                           lambda: notify_card_maintenance.sweep(
                               ledger, cfg, limit=50, deadline=deadline))
        if sweep is not None:
            result["card_sweep"] = sweep
            if sweep.get("failed"):
                result["errors"].append("card_sweep: card_sweep_card_failed")
            if sweep.get("deferred"):
                _defer_stage(result, "card_sweep")
    except Exception as e:
        result["errors"].append(f"card_sweep: {type(e).__name__}")
    _require_closed_transaction(ledger, result)
    if not args.no_notify:
        try:
            # holds recorded evidence proves: settled once each, others stay human
            auto = _run_stage(result, "notify_auto_verify", deadline,
                              notify_auto_verify.run, ledger, cfg)
            if auto and any(auto.values()):
                result["notify_auto_verify"] = auto
        except Exception as e:
            result["errors"].append(f"notify_auto_verify: {type(e).__name__}")
        _require_closed_transaction(ledger, result)
    try:
        # expired tokens + settled spec payloads — bounded per tick
        gc = _run_stage(result, "card_gc", deadline, notify_card_maintenance.gc, ledger, cfg)
        if gc is not None:
            result["card_gc"] = gc
    except Exception as e:
        result["errors"].append(f"card_gc: {type(e).__name__}")
    _require_closed_transaction(ledger, result)


# Realtime never waits for background slots or pauses on a night schedule.
# Minimum snapshot work window required before a realtime drain may start;
# the dispatch deadline itself is the shared size-based work deadline.
SEMANTIC_MIN_WORK_S = 60


def _semantic_skipped(cfg, reason: str, **extra) -> dict:
    mode = semantic_policy.runtime_config(cfg)[0]["mode"]
    return {"mode": mode, "skipped": reason, "done": 0, "deferred": 0,
            "failed": 0, "elapsed_s": 0.0, "job_metrics": [],
            "oldest_pending_job_age_s": None, **extra}


def _run_semantic(ledger, args, cfg, result, deadline, sem_on,
                  run_lock_fd=None):
    """Serve arrival jobs on realtime while residents drain the backlog."""
    if not sem_on:
        return
    if args.jobs_only:
        result["semantic"] = _semantic_skipped(cfg, "background_worker")
        return
    try:
        work_deadline = run_derive._optional_work_deadline(ledger, result, deadline,
                                                           _snapshot_deadline())
    except Exception as e:
        result["errors"].append(f"semantic: {type(e).__name__}")
        result["semantic"] = _semantic_skipped(cfg, "work_deadline_unavailable")
        return
    if work_deadline - time.monotonic() <= SEMANTIC_MIN_WORK_S:
        result["semantic"] = _semantic_skipped(cfg, "no_budget")
        return
    import extract_llm
    try:
        with extract_llm.local_llm.scheduling_scope(os.path.join(HOME, "data"), realtime=True):
            if extract_llm.pinned_slot_busy(work_deadline):
                result["semantic"] = _semantic_skipped(cfg, "slot_busy")
                return
            if time.monotonic() >= work_deadline:
                result["semantic"] = _semantic_skipped(cfg, "no_budget")
                return
            result["semantic"] = semantic_drain.run_due(
                ledger, cfg, result, work_deadline,
                cfg_path=CONF_PATH, max_jobs=4, run_lock_fd=run_lock_fd,
                lane="realtime")
    except Exception as e:
        result["errors"].append(f"semantic: {type(e).__name__}")
        return
    lost = result["semantic"].get("run_lock_lost")
    if lost:
        # the drain stopped without touching its job; end the tick
        raise RunLockLost(held=lost == "held", updated=lost == "updated")


# ---------- local housekeeping ----------


def _housekeeping(result):
    """Run the local maintenance stage with this process's configured DB and deadline."""
    run_check_housekeeping.housekeeping(result, db=DB, deadline=_snapshot_deadline())


def _rotate_logs(result) -> None:
    """Rotate capped run logs through the separated local maintenance helper."""
    run_check_housekeeping.rotate_logs(result)


def _overdue_housekeeping(result) -> None:
    """Run overdue local maintenance while preserving the monkeypatchable call chain."""
    run_check_housekeeping.overdue_housekeeping(
        result, backup_overdue=local_backup.backup_overdue,
        run_housekeeping=_housekeeping, rotate_logs=_rotate_logs)


def _backup_followup_needed(result) -> bool:
    return (result.get("backup_staged") is True
            or result.get("backup_skipped") == "deadline")


def _backup_followup_deadline(deadline: float | None) -> float | None:
    """Use the ordinary run budget, less the margin a bounded copy/check needs
    to return before the stage itself can count as overshoot."""
    snapshot_deadline = _snapshot_deadline()
    if deadline is None:
        limit = snapshot_deadline
    elif snapshot_deadline is None:
        limit = deadline
    else:
        limit = min(deadline, snapshot_deadline)
    return None if limit is None else limit - BACKUP_VALIDATION_RETURN_S


def _note_backup_followup(result, skipped) -> None:
    if skipped == "staged":
        result["backup_staged"] = True
        result["backup_skipped"] = "deadline"
        return
    result.pop("backup_staged", None)
    if skipped in ("skipped_disk_low", "skipped_deadline"):
        result["backup_skipped"] = skipped.removeprefix("skipped_")
    elif skipped is None:
        result.pop("backup_skipped", None)


def _finish_backup_validation(ledger, result, run_id, status: str, deadline: float | None) -> str:
    """Finish a staged daily backup after the snapshot, when the copy could fit
    housekeeping but its verification could not."""
    if not _backup_followup_needed(result):
        return status
    backup_deadline = _backup_followup_deadline(deadline)
    error = None
    try:
        if deadline is None:
            started = time.monotonic()
            try:
                skipped = local_backup.daily_backup(DB, deadline=backup_deadline)
            finally:
                durations = result.setdefault("stage_elapsed_s", {})
                durations["backup_validation"] = round(max(0, time.monotonic() - started), 3)
        else:
            with _stage_timer(result, "backup_validation", deadline):
                skipped = local_backup.daily_backup(DB, deadline=backup_deadline)
    except maintenance.MaintenanceError as e:
        error = f"backup: {e}"
    except Exception as e:
        error = f"backup: {type(e).__name__}"
    else:
        _note_backup_followup(result, skipped)
    if error is None:
        return status
    if local_backup.ledger_staged_backup_present() is False:
        result.pop("backup_staged", None)
    result["errors"].append(error)
    try:
        ledger.finish_run(run_id, "partial", "; ".join(result["errors"][:8]))
    except Exception as record_error:
        result["errors"].append(f"run_record_failed: {type(record_error).__name__}")
    return "partial"


def _finish_run(ledger, cfg, result, run_id, deadline, *, run_lock_fd=None,
                db_baseline=None) -> str:
    """Tail drain, run record and snapshot publish — returns the final
    run status for the health write."""
    if result.get("notify", {}).get("failed") \
            or result.get("notify", {}).get("skipped"):
        result["errors"].append("notify_incomplete")

    result["ok"] = True
    import notify_cards
    import notify_spool
    import notify_cmds
    try:
        # last-chance drain: interactions queued while this tick ran
        _run_stage(result, "finish_commands", deadline,
                   lambda: notify_cmds.drain_int_commands(
                       ledger, result, cfg, os.path.join(HOME, "data"),
                       deadline=deadline, limit=16), required=True)
        _require_closed_transaction(ledger, result)
        notify_spool.publish_flags(cfg, os.path.join(HOME, "data"))
        notify_spool.publish_restore_holds(ledger, os.path.join(HOME, "data"))
    except TickTransactionOpen:
        raise
    except Exception as e:
        result["errors"].append(f"cmd_int_tail: {type(e).__name__}")
    _require_closed_transaction(ledger, result)
    # Tail command failures must be included in the recorded run
    # before its read-only snapshot is published.
    status = "ok" if not result["errors"] and not result["incomplete"] \
        else "partial"
    ledger.finish_run(run_id, status,
                      "; ".join(result["errors"][:8]))
    # 'attempted' distinguishes "gate never invoked" (an unchanged
    # snapshot skips the publisher entirely) from a gate that ran and
    # left writes forbidden — checked before ANY correction write.
    gate_state = {"allowed": False, "attempted": False} \
        if run_lock_fd is not None else None

    def gate_forbade_writes():
        return gate_state is not None and gate_state["attempted"] \
            and not gate_state["allowed"]

    try:
        # H4: a full copy + quick_check only when the ledger changed, the
        # notification flag asks for it, or the copy is an hour old; an
        # append-only change or the flag within SNAPSHOT_MIN_INTERVAL_S is
        # 'deferred' and the flag stays set
        dirty = notify_cards.snapshot_dirty(ledger)
        snapshot_deadline = _snapshot_deadline()
        if snapshot_deadline is None:
            gate_state = None      # no finite window: legacy held-lock path
        state = _run_stage(result, "finish_snapshot", deadline,
                           lambda: maintenance.refresh_snapshot(
                               DB, dirty=bool(dirty), deadline=snapshot_deadline,
                               publish=(result.get("snapshot_reserve") != "released"
                                        or result.get("snapshot_reserve_reason") == "window_short"),
                               verification_context=(
                                   run_snapshot_gate._verification_context_factory(
                                       ledger, run_lock_fd, gate_state, db_baseline)
                                   if gate_state is not None else None)), required=True)
        result["snapshot"] = state is not None
        result["snapshot_state"] = state
        if state is None:
            import snapshots
            result["snapshot_failure"] = snapshots.last_failure()
            raise RuntimeError("snapshot_verify_failed")
        if gate_forbade_writes():
            run_snapshot_gate._record_gate_failure(result, gate_state)
            raise run_snapshot_gate._SnapshotGateUnverified("snapshot_gate_unverified")
        if state == "published":
            import snapshots
            result["snapshot_timing"] = snapshots.last_timing()
            notify_cards.clear_snapshot_dirty(ledger, dirty)
    except run_snapshot_gate._SnapshotGateUnverified:
        run_snapshot_gate._record_gate_failure(result, gate_state)
        raise
    except Exception as e:
        if gate_forbade_writes():
            run_snapshot_gate._record_gate_failure(result, gate_state)
            raise run_snapshot_gate._SnapshotGateUnverified("snapshot_gate_unverified") from e
        result["errors"].append(f"snapshot: {type(e).__name__}")
        ledger.finish_run(run_id, "partial",
                          "; ".join(result["errors"][:8]))
        status = "partial"
    return status


def _fail_run(ledger, args, result, run_id, status, error, detail,
              deadline, alert):
    """Shared failed-run epilogue — record the run, its stop point and
    the detail, then best-effort alert + pending flush. A failed alert
    must never mask the original failure; the caller still writes
    health and prints the result."""
    result["errors"].append(detail)
    result["stop"] = collection_diagnostics.stop_point(error, detail)
    try:
        ledger.finish_run(run_id, status, detail)
    except Exception as e:  # health + exit code must still report the failure
        result["errors"].append(f"run_record_failed: {type(e).__name__}")
        if ledger.db.in_transaction:
            return
    if ledger.db.in_transaction:
        return
    try:  # operational alert — silent death is worse than noise
        if alert == "session":
            session_recovery.queue_session_expired(ledger, run_id, detail, stop=result["stop"])
        elif alert:
            # an unthrottled run_failed could alert every 10-minute tick
            session_recovery.queue_run_alert(ledger, "run_failed", run_id, detail,
                                              stop=result["stop"])
        if ledger.db.in_transaction:
            return
        # alert=None: the session_recovered notice was already queued by
        # the relogin attempt — the flush below still delivers it
        if not args.no_notify:  # --no-notify suppresses ALL sends;
            _flush_notifications(ledger, result, deadline)
    except Exception as e:  # queued for a later flush — but visible
        result["errors"].append(f"alert_enqueue_failed: {type(e).__name__}")


# ---------- watchdog and interruption evidence ----------


def _hard_deadline() -> float | None:
    """When this process is killed (monotonic): the armed watchdog's
    exit time less a margin, or None when no watchdog is armed."""
    if _WATCHDOG_EXIT_AT is None:
        return None
    return _WATCHDOG_EXIT_AT - HARD_DEADLINE_MARGIN_S


def _snapshot_deadline() -> float | None:
    """The finish snapshot's deadline: the hard deadline less the health
    build and publish reserve, or None when no watchdog is armed."""
    hard = _hard_deadline()
    return (None if hard is None else
            hard - health_report.HEALTH_SQL_BUDGET_S - HEALTH_PUBLISH_RESERVE_S)


def _arm_watchdog(deadline: float, grace_s: int, evidence=None) -> None:
    """Exit a wedged tick after its deadline and explicit operator grace.

    With ``evidence`` the traceback goes to its private dump file (the next
    run proves the watchdog exit from it and copies it to the log) and the
    exit time is recorded; otherwise to stderr as before."""
    import faulthandler
    global _WATCHDOG_EXIT_AT
    delay = max(0.001, deadline - time.monotonic() + grace_s)
    _WATCHDOG_EXIT_AT = time.monotonic() + delay
    dump = getattr(evidence, "dump", None)
    if dump is None:
        faulthandler.dump_traceback_later(delay, exit=True)
        return
    faulthandler.dump_traceback_later(delay, exit=True, file=dump)
    evidence.armed(time.time() + delay)


def _bind_evidence(ledger, evidence, run_id, interrupt) -> None:
    """Tie this run's evidence to its row and keep the evidence folder bounded.

    Runs right after begin_run, under the run lock: every finished watchdog
    traceback of earlier runs goes to stderr (the run log) before pruning,
    labelled with its run when proven for a row and as unmatched otherwise."""
    run_interrupt.transcribe(interrupt, sys.stderr)
    if evidence is None:
        return
    try:
        row = ledger.db.execute(
            "SELECT started_at FROM runs WHERE run_id=?", (run_id,)).fetchone()
    except sqlite3.Error:
        row = None
    if row is not None:
        evidence.bind(run_id, row[0])
    run_interrupt.prune(os.path.join(HOME, "data"), own=evidence.stem, stream=sys.stderr)


def _disarm_watchdog() -> None:
    import faulthandler
    global _WATCHDOG_EXIT_AT
    faulthandler.cancel_dump_traceback_later()
    _WATCHDOG_EXIT_AT = None


def _not_started(args, lock_started):
    """Observation of a run that started but never took the run lock: no DB is
    opened, so this printed line is its only record (the run log keeps stdout)."""
    mode = "commands" if args.commands_only else "jobs" if args.jobs_only else "collection"
    return {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": mode,
            "phase": "run_lock", "outcome": "not_started",
            "wait_s": round(max(0.0, time.monotonic() - lock_started), 3)}


def main() -> int:
    import local_llm
    with local_llm.pinned_slot(local_llm.REALTIME_SLOT):
        return _main()


def _parse_args():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--mark-read", action="store_true",
                    help="acknowledge fetched unreads (snapshot-gated)")
    ap.add_argument("--download-files", action="store_true")
    ap.add_argument("--no-backfill", action="store_true")
    ap.add_argument("--no-notify", action="store_true")
    ap.add_argument("--jobs-only", action="store_true",
                    help="skip unread/backfill; only drain durable jobs "
                         "(used by the idle-time deep-import agent)")
    ap.add_argument("--metadata-shadow", action="store_true",
                    help="opt-in bounded metadata GETs after contract verification; storage only")
    ap.add_argument("--watchdog-grace", type=int,
                    help="opt-in process watchdog grace seconds (1..3600)")
    ap.add_argument("--commands-only", action="store_true",
                    help="drain cmd/cmd_int command traffic only — no "
                         "adapter, network, ingest, derive or notify; "
                         "the interactive-card watcher job uses this")
    ap.add_argument("--snapshot-only", action="store_true",
                    help="publish the commands snapshot only — no adapter, "
                         "network, ingest, derive or notify")
    args = ap.parse_args()
    if args.commands_only and args.snapshot_only:
        ap.error("--commands-only and --snapshot-only cannot be combined")
    if args.watchdog_grace is not None and not 1 <= args.watchdog_grace <= 3600:
        ap.error("--watchdog-grace must be 1..3600")
    return args


def _acquire_or_refuse(args, deadline, collecting):
    """Take the run lock, waiting a bounded time; on refusal print the
    not-started observation and return None."""
    lock_started = time.monotonic()
    lock_fd = acquire_run_lock(LOCKFILE)
    if lock_fd is None:
        with writer_lock.capture_writer_refusal() as diagnostic:
            lock_fd = writer_lock.wait_run_lock(LOCKFILE, wait_s=(LOCK_WAIT_S if deadline is None else min(
                                                    LOCK_WAIT_S, max(0, deadline - time.monotonic()))),
                                                    expected_code_stamp=_CODE_STAMP,
                                                    marker_path=os.path.join(HOME, "data", UPDATE_MARKER_NAME))
        if lock_fd is None:
            refusal = {"ok": False, "error": "lock_held"}
            if diagnostic["writer_reason"] != "writer_refusal_unclassified":
                refusal.update(writer_reason=diagnostic["writer_reason"],
                               writer_stage=diagnostic["writer_stage"])
            refusal.update(_not_started(args, lock_started))
            if collecting and diagnostic["writer_reason"] == "run_lock_not_acquired":
                writer_lock.record_run_lock_refusal(os.path.join(HOME, "data"))
            print(json.dumps(refusal))
            return None

    if collecting:
        writer_lock.clear_run_lock_refusals(os.path.join(HOME, "data"))
    return lock_fd


def _entry_gate(lock_fd):
    """(code_current, consent_only) under the held run lock: the loaded
    source must still be current and no update pending, except that a
    restore awaiting consent admits the consent drain alone. Closes the
    lock before any exception escapes."""
    try:
        code_current = _entry_code_current()
        consent_only = False
        if code_current:
            try:
                update_pending = _entry_update_pending()
            except OSError:
                code_current = False
            else:
                if update_pending:
                    import notify_spool
                    try:
                        hold = notify_spool.restore_awaiting_consent(
                            os.path.join(HOME, 'data'))
                        consent_only = (isinstance(hold, dict)
                                        and hold.get('phase') == 'awaiting_consent'
                                        and not hold.get('unreadable'))
                    except (OSError, ValueError, TypeError, RecursionError):
                        pass
                    code_current = False
        if code_current:
            os.makedirs(collection_stages.ATTACH_DIR, mode=0o700, exist_ok=True)
            os.chmod(collection_stages.ATTACH_DIR, 0o700)
    except BaseException:
        os.close(lock_fd)
        raise
    return code_current, consent_only


def _open_run(args, deadline, lock_fd):
    """Adapter, interruption evidence, optional watchdog and the writer
    Ledger with its snapshot-gate baseline; None (lock released, refusal
    printed) when the Ledger cannot be opened."""
    adapter = MCSAdapter(token_cache=CACHE)
    adapter.set_deadline(deadline)
    # this process's own interruption evidence; None never blocks the run
    evidence = run_interrupt.open_evidence(os.path.join(HOME, "data"))
    watchdog_armed = args.watchdog_grace is not None
    if args.watchdog_grace is not None:
        _arm_watchdog(deadline, args.watchdog_grace, evidence)
    try:
        ledger = Ledger(
            DB, notify_all_replies=(not args.jobs_only
                                    and _config().get("notify_all_replies") is True),
            busy_timeout_ms=RUN_BUSY_TIMEOUT_MS)
        # Writer-owned baseline for the snapshot gate: taken while the
        # run lock is held and the connection just opened this path.
        db_baseline = run_snapshot_gate._db_identity(ledger)
    except Exception:
        if watchdog_armed:
            _disarm_watchdog()
        if evidence is not None:
            evidence.close()
        os.close(lock_fd)
        print(json.dumps({"ok": False, "error": "ledger_init_failed"}))
        return None
    return adapter, evidence, watchdog_armed, ledger, db_baseline


def _collect_or_drain(adapter, ledger, args, cfg, result, deadline, run_id,
                      seed_on, notify_max_age_s):
    """Collect and run jobs on the configured account; on a proven mismatch
    skip collection but still drain human commands, so queued stamp
    operations reach their own pre-send proof and are rejected with a
    receipt instead of staying accepted-but-silent."""
    if not _collection_account_ok(adapter, cfg, result):
        result["collection_skipped"] = "account_mismatch"
        _drain_human_commands(adapter, ledger, cfg, result, deadline)
        return
    ack_exclusions = set()
    # Human commands are local writes and validate against the live ledger. Apply them
    # before the network collection so a queued confirmation does not wait for the tick.
    _drain_tick_commands(ledger, cfg, result, deadline)
    _run_stage(result, "fetch", deadline, _stage_fetch,
               adapter, ledger, args, cfg, result, deadline,
               run_id, seed_on, notify_max_age_s, ack_exclusions)
    _require_closed_transaction(ledger, result)
    _run_stage(result, "jobs", deadline, _run_jobs,
               adapter, ledger, args, cfg, result, deadline, seed_on,
               notify_max_age_s, ack_exclusions)
    _require_closed_transaction(ledger, result)


def _run_tick_stages(adapter, ledger, args, cfg, result, deadline, run_id,
                     lock_fd, db_baseline):
    """Stage ORDER of one tick after its run row exists: collection,
    jobs, derive, delivery, summaries, semantic, metadata, housekeeping,
    finish, post-finish backup validation and the health write."""
    sem_on = _semantic_enabled(ledger, cfg, result)
    seed_on = sem_on and _semantic_seeding(cfg)
    notify_max_age_s = _notify_max_age_s(cfg, result)
    jobs_input_fingerprint = None
    jobs_input_written = False
    if args.jobs_only:
        import derive_inputs
        jobs_input_fingerprint = derive_inputs.fingerprint(ledger.db)
        with derive_inputs.input_write_probe(ledger.db) as probe:
            _collect_or_drain(adapter, ledger, args, cfg, result, deadline, run_id,
                              seed_on, notify_max_age_s)
            jobs_input_written = probe.wrote_input()
    else:
        _collect_or_drain(adapter, ledger, args, cfg, result, deadline, run_id,
                          seed_on, notify_max_age_s)

    # -- derived data ----------------------------------------------
    # jobs-only runs give the realtime LLM slice no budget: the
    # resident backlog workers own background extraction. They spend no
    # scan time at all when their jobs wrote no derive input.
    if not _code_changed(result):
        jobs_data_unchanged = False
        if args.jobs_only:
            import derive_inputs
            jobs_data_unchanged = (jobs_input_fingerprint == derive_inputs.fingerprint(ledger.db)
                                   or not jobs_input_written)
        if jobs_data_unchanged:
            result["derive"] = {"skipped": "jobs_data_unchanged"}
            _run_stage(result, "derive", deadline, lambda: result["derive"])
        else:
            _run_stage(result, "derive", deadline, run_derive.stage_derive,
                       ledger, result, deadline, cfg,
                       llm_budget_cap=0 if args.jobs_only else 90, run_lock_fd=lock_fd,
                       finish_deadline=_snapshot_deadline())
    _require_closed_transaction(ledger, result)

    _run_stage(result, "deliver", deadline, _deliver,
               ledger, args, cfg, result, deadline)
    _require_closed_transaction(ledger, result)
    # 連携サマリー GETs sit behind unread collection and notify (spec:
    # 取得段は unread 収集・通知の後) so a late tick spends its tail
    # on sends, not on summaries
    if not result.get("account_mismatch"):
        _run_stage(result, "karte_summary", deadline, session_recovery.with_relogin,
                   adapter, ledger, result, "karte_summary",
                   collection_stages.stage_karte_summary, adapter, ledger, result,
                   deadline, jobs_only=args.jobs_only)
        _require_closed_transaction(ledger, result)
    if not _code_changed(result):
        _run_stage(result, "semantic", deadline, _run_semantic,
                   ledger, args, cfg, result, deadline, sem_on,
                   run_lock_fd=lock_fd)
    _require_closed_transaction(ledger, result)
    if not result.get("account_mismatch"):
        _run_stage(result, "metadata_shadow", deadline, _run_metadata_shadow,
                   adapter, ledger, result, deadline, cfg,
                   manual=args.metadata_shadow, stop_sql=ledger.db)
        _require_closed_transaction(ledger, result)
    if args.jobs_only and cfg.get("clinical_metadata") is True and not _code_changed(result) \
            and not result.get("account_mismatch"):
        import project_metadata
        result["clinical_metadata"] = project_metadata.sync_clinical_metadata(
            ledger, adapter, enabled=True, deadline=deadline)
    _require_closed_transaction(ledger, result)
    # optional, but a slow MCS can spend every tick's budget on unread
    # — once the daily backup is overdue it runs past the deadline
    _rotate_logs(result)
    _run_stage(result, "housekeeping", deadline, _housekeeping, result,
               required=local_backup.backup_overdue())
    status = _run_stage(result, "finish", deadline, _finish_run,
                        ledger, cfg, result, run_id, deadline,
                        run_lock_fd=lock_fd, db_baseline=db_baseline,
                        required=True)
    assert isinstance(status, str)
    status = _finish_backup_validation(ledger, result, run_id, status, deadline)
    _require_closed_transaction(ledger, result)
    _write_health(ledger, result, status, run_id=run_id, cfg=cfg)
    _require_closed_transaction(ledger, result)


def _record_failure(ledger, result, status, run_id, cfg, code, *, crash=None):
    """Shared tail of a failed run after _fail_run: overdue backup, health
    and the printed result; 1 whenever a transaction stays open."""
    if _report_open_transaction(ledger, result):
        return 1
    if crash is not None:
        result["errors"].append(f"crash_site: {collection_diagnostics.crash_site(crash)}")
    _overdue_housekeeping(result)
    _write_health(ledger, result, status, run_id=run_id, cfg=cfg)
    if _report_open_transaction(ledger, result):
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return code


def _main() -> int:
    args = _parse_args()

    os.makedirs(os.path.join(HOME, "data"), exist_ok=True)

    deadline = time.monotonic() + RUN_DEADLINE_S if args.commands_only else None
    # Command receipts also wait for short writer windows. The existing
    # generation/update fence applies. Only commands count waiting against
    # their run budget; scheduled collection retains its full work budget.
    if not args.commands_only and writer_lock.gateway_restart_pause(os.path.join(HOME, "data")):
        # Free the single cron slot before any lock wait or fetch so the
        # pending gateway restart can pass; fetch and mark-read stay coupled.
        print(json.dumps({"ok": False, "error": "gateway_restart_pending"}))
        return 3
    if args.commands_only and run_command_modes.commands_idle():
        # An empty queue between recovery passes needs no run lock and no ledger.
        print(json.dumps({"ok": True, "commands": 0, "idle": True}))
        return 0
    collecting = not args.commands_only and not args.snapshot_only and not args.jobs_only
    lock_fd = _acquire_or_refuse(args, deadline, collecting)
    if lock_fd is None:
        return 3
    if not args.commands_only and writer_lock.gateway_restart_pause(os.path.join(HOME, "data")):
        # A tick that started before the updater published the restart receipt
        # can win the lock only after that publication. Recheck here: the first
        # check above cannot cover the lock-wait window, and notification sends
        # must not begin while the gateway is being replaced.
        os.close(lock_fd)
        print(json.dumps({"ok": False, "error": "gateway_restart_pending"}))
        return 3
    code_current, consent_only = _entry_gate(lock_fd)
    if consent_only:
        return run_command_modes._consent_only(lock_fd, args.commands_only)
    if not code_current:
        os.close(lock_fd)
        print(json.dumps({"ok": False, "error": "code_changed_or_update_pending"}))
        return 3

    if deadline is None:
        deadline = time.monotonic() + (
            run_command_modes.SNAPSHOT_PUBLISH_WINDOW_S if args.snapshot_only else RUN_DEADLINE_S)
    elif time.monotonic() >= deadline:
        os.close(lock_fd)
        print(json.dumps({"ok": False, "error": "run_deadline_exceeded"}))
        return 3
    import notify_spool
    if notify_spool.restore_awaiting_consent(
            os.path.join(HOME, "data")) is not None:
        # schema-bump DB replace held for human consent — ingest,
        # derive, reconcile and sends all stay frozen so the approved
        # loss report cannot drift; only the consent command drains
        return run_command_modes._consent_only(lock_fd, args.commands_only)
    if args.commands_only:
        return run_command_modes._commands_only(lock_fd, deadline, _CODE_STAMP)
    if args.snapshot_only:
        return run_command_modes._snapshot_only(lock_fd, deadline)
    opened = _open_run(args, deadline, lock_fd)
    if opened is None:
        return 1
    adapter, evidence, watchdog_armed, ledger, db_baseline = opened
    started = time.time()
    run_id = None
    result = {"run_id": run_id, "ok": False, "projects": 0, "messages": 0,
              "new_messages": 0, "backfilled": 0, "incomplete": [],
              "marked_read": [], "notify": {}, "errors": []}
    cfg = health_report.CONFIG_NOT_LOADED
    try:
        interrupt = run_interrupt.Classifier(
            os.path.join(HOME, "data"),
            own=evidence.stem if evidence is not None else None)
        run_id = ledger.begin_run(
            None, kind="deep" if args.jobs_only else "tick",
            interrupt_reason=interrupt)
        result["run_id"] = run_id
        _bind_evidence(ledger, evidence, run_id, interrupt)
        cfg = _config()
        _run_tick_stages(adapter, ledger, args, cfg, result, deadline, run_id,
                         lock_fd, db_baseline)
    except RunLockLost as e:
        if not e.held and e.updated and evidence is not None:
            # only this process's private evidence file, never the DB
            evidence.mark_update_preempted()
        if not e.held and not e.updated and evidence is not None:
            evidence.mark_lock_lost()
        if _report_open_transaction(ledger, result):
            return 1
        # The lock could not be safely retaken after LLM transport. Held:
        # an updater ran in the window — record the run as partial and
        # stop, no further stage runs old code. Not held: the bounded wait
        # expired (with ``updated`` when the update state changed in it);
        # no DB write at all — the 'running' row is closed as 'crashed'
        # by the next begin_run, which reads the evidence noted above.
        result["errors"].append("run_lock_lost")
        if e.held:
            try:
                ledger.finish_run(run_id, "partial",
                                  "; ".join(result["errors"][:8]))
            except Exception as record_error:
                result["errors"].append(
                    f"run_record_failed: {type(record_error).__name__}")
            if _report_open_transaction(ledger, result):
                return 1
            _write_health(ledger, result, "partial", run_id=run_id, cfg=cfg)
            if _report_open_transaction(ledger, result):
                return 1
        print(json.dumps(result, ensure_ascii=False))
        return 1
    except run_snapshot_gate._SnapshotGateUnverified:
        # The snapshot gate could not prove writer identity after the
        # unlock window — health/outbox/run-record corrections are all
        # forbidden. The run record was already written before publish.
        result["ok"] = False
        result["errors"].append("snapshot_gate_unverified")
        if _report_open_transaction(ledger, result):
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 1
    except TickTransactionOpen:
        # The tick owns this connection; close will roll back the open work.
        # Do not record a run or send an alert using the uncommitted connection.
        result["ok"] = False
        print(json.dumps(result, ensure_ascii=False))
        return 1
    except SessionExpired as e:
        if _report_open_transaction(ledger, result):
            return 1
        detail = describe_error(e)
        recovered = False
        if "auto_login=" not in detail:
            # an expiry escaping an unwrapped path still earns one
            # recovery attempt before a manual-login alert goes out;
            # the wrapped stages already tried (their detail carries
            # 'auto_login=<state>'), so don't double-attempt them.
            # session_recovery.attempt_relogin enforces the run budget, so a capped run
            # gets 'auto_login=budget_exhausted' with no adapter call.
            state = session_recovery.attempt_relogin(adapter, ledger, result, "run", e)
            detail = f"{detail} auto_login={state}"
            recovered = state == "ok"
        _fail_run(ledger, args, result, run_id, "session_expired",
                  e, detail, deadline,
                  alert=None if recovered else "session")
        return _record_failure(ledger, result, "session_expired", run_id, cfg, 2)
    except MCSError as e:
        if _report_open_transaction(ledger, result):
            return 1
        _fail_run(ledger, args, result, run_id, "failed", e, describe_error(e),
                  deadline, alert="run_failed")
        return _record_failure(ledger, result, "failed", run_id, cfg, 1)
    except Exception as e:
        if _report_open_transaction(ledger, result):
            return 1
        # outermost boundary — non-MCSError crashes (AttributeError, sqlite,
        # ...) must still record a failed run and alert, not die silently
        if isinstance(e, sqlite3.Error):
            result["sqlite_failure"] = None
            with suppress(Exception):
                result["sqlite_failure"] = message_write_failure_diagnostic(
                    getattr(e, "_mcs_message_write_failure", None))
        with suppress(Exception):
            _fail_run(ledger, args, result, run_id, "failed",
                      e, f"crash: {type(e).__name__}", deadline,
                      alert="run_failed")
        return _record_failure(ledger, result, "failed", run_id, cfg, 1, crash=e)
    finally:
        if watchdog_armed:
            _disarm_watchdog()
        if evidence is not None:
            evidence.close()
        try:
            ledger.close()
        finally:
            os.close(lock_fd)

    result["elapsed_s"] = round(time.time() - started, 1)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

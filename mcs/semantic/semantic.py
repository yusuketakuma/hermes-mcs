#!/usr/bin/env python3
"""MCS semantic layer — Jev-shaped meaning evaluation (Phase J).

An omitted mode runs the semantic pipeline locally. The external Jev judge is
an optional quality check from this MCS dotenv's key, honestly SKIPPED while
unavailable; `semantic.judge=local` is an opt-in local implementation.
Explicit modes remain authoritative:

- off:     no job seeding, no drain, no external communication — pending
           state and raw data are preserved untouched (INV-22, AT-053)
- shadow:  artifacts are recorded under semantic_*/loop_*/notify_plan
           kinds. With the default legacy fact source, existing extraction
           selection stays unchanged. The separately gated canonical fact
           source publishes audited projections even in shadow mode.
           ACK policy, outbox and formal requests stay unchanged
           (INV-16, AT-049/062)
- assist:  same artifacts; humans read them via mcs_view `semantic` /
           `loops` snapshot views
- enforce: additionally, an audited summary may attach a section to the
           existing new_messages notification and a degraded minimal
           notice may be enqueued when the audited path overruns its
           target delay — both through the SAME existing outbox sender
           (INV-14/23)

Storage reuses artifacts/fetch_jobs/notify_outbox — no schema change, so
snapshot readers (mcs_view v5-7 gate) keep working unchanged (AT-065).

Pipeline per durable job (kind='semantic', keyed by thread root):
  bundle snapshot -> per-target primary propositions (noul)
  -> conditional med-detail (choice) -> LLM fact candidates
  with verified evidence spans -> LLM summary with common Claim
  schema -> code audit + per-claim support choice + coverage check
  -> at most ONE repair -> artifacts persisted in one transaction.

Invariants honored: evaluation never changes ACK eligibility (INV-03),
summary claims all carry evidence refs (INV-07), unknown/incomplete is
never presented as verified (INV-04/08), repair is once per input
generation (INV-10), Open Loop candidates never mutate formal requests
(INV-11/19), a stale input fingerprint demotes results instead of
publishing them (INV-15/21).
"""
import argparse
from contextlib import closing
import json
import math
import os
import sqlite3
import sys
import time

# flat-import bootstrap: put mcs/ root on sys.path, then _mcs_path
# registers every subdir holding .py files (any depth) as an import root
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
import _mcs_path  # noqa: F401
import semantic_drain
import semantic_policy
import semantic_store
from ledger import Ledger, LedgerReader
from mcs_util import CONF_PATH, DB, load_config, loads_dict
from writer_lock import acquire_run_lock
import semantic_runtime as runtime


def seed(ledger, message_id: int, origin: str = "replay",
         cfg_path: str = CONF_PATH) -> int | None:
    """Explicit finite replay/retry seed — notification-free. OFF blocks
    even this (no new job generation, AT-053), and so does a configuration
    in which no feature reads the job's results."""
    cfg, _ = semantic_policy.runtime_config(load_config(cfg_path), root=os.path.dirname(cfg_path))
    if not semantic_policy.primary_verdicts_consumed(cfg):
        return None
    row = ledger.db.execute(
        "SELECT project_id, COALESCE(parent_id,message_id) r "
        "FROM messages WHERE message_id=?", (message_id,)).fetchone()
    from mcs_queries import paused
    if row is None or paused(ledger.db, row["project_id"]):
        return None
    if cfg["project_ids"] is not None \
            and row["project_id"] not in cfg["project_ids"]:
        # out of the rollout scope — seeding it would only churn in
        # drain-time defers
        return None
    ledger.semantic_seed(row["project_id"], [message_id],
                         {"source": origin, "notification_free": True})
    return row["r"]


def _canonical_readiness(ledger, cfg: dict | None) -> dict:
    """Shadow -> canonical migration readout (read-only counts).

    Answers the promotion question — how much v2 shadow material
    exists, how much of it completed coverage, and how much has already
    passed the audit/publish stages — without running any model call.
    The promotion gate itself (fact_source=canonical needs human-
    labelled gate evidence) stays with `mcs_setup fact-source`."""
    from semantic_policy import (KIND_FACTS_V2, KIND_FACT_AUDIT,
                                 KIND_FACT_PROJ)
    from semantic_publication import KIND_V4
    from mcs_queries import json_object_or_null
    out = {"scope": "history", "fact_source": None, "shadow_v2_docs": 0,
           "v2_coverage_complete": 0, "v2_needs_review": 0,
           "fact_audits": {}, "canonical_projection": 0,
           "semantic_facts_v4": 0}
    if cfg is None:
        out["available"] = False
        return out
    scfg, errors = semantic_policy.runtime_config(cfg)
    if errors:
        out.update(available=False, reason="config_invalid")
        return out
    out["available"] = True
    out["fact_source"] = scfg["fact_source"]
    for r in ledger.db.execute(
            "SELECT meta FROM artifacts WHERE kind=?",
            (KIND_FACTS_V2,)):
        out["shadow_v2_docs"] += 1
        meta = loads_dict(r["meta"]) or {}
        if meta.get("coverage_status") == "complete":
            out["v2_coverage_complete"] += 1
        if meta.get("needs_review"):
            out["v2_needs_review"] += 1
    for r in ledger.db.execute(
            f"SELECT json_extract({json_object_or_null('meta')},"
            "'$.audit_status') s, COUNT(*) c "
            "FROM artifacts WHERE kind=? GROUP BY s",
            (KIND_FACT_AUDIT,)):
        out["fact_audits"][r["s"] or "unknown"] = r["c"]
    for kind, key in ((KIND_FACT_PROJ, "canonical_projection"),
                      (KIND_V4, "semantic_facts_v4")):
        out[key] = ledger.db.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE kind=?",
            (kind,)).fetchone()["c"]
    return out


def _reprocess_cap_report(progress) -> dict:
    """Whether past-post reprocessing is waiting for the next JST day's cap window."""
    from inference_version import is_current
    unknown = {'status': 'unverified', 'wait_until': None, 'deferred': None, 'day': None, 'adopted': None}
    if not isinstance(progress, dict) or not is_current(progress):
        return unknown
    if 'cap_day' not in progress:
        return dict(unknown, status='none_observed')
    day, wait = progress['cap_day'], progress.get('cap_wait_until')
    total, deferred = progress.get('cap_total'), progress.get('cap_deferred_ids')
    if (not isinstance(day, str) or type(total) is not int or total < 0
            or not isinstance(deferred, list)
            or wait is not None and (type(wait) not in (int, float) or not math.isfinite(wait))):
        return unknown
    waiting = wait is not None and time.time() < wait
    return {'status': 'cap_waiting' if waiting else 'cap_deferred' if deferred else 'none_observed',
            'wait_until': wait if waiting else None,
            'deferred': len(deferred), 'day': day, 'adopted': total}


def status_report(ledger, cfg: dict | None = None) -> dict:
    from semantic_metrics import audit_history, current_quality
    jobs = {"pending": 0, "failed": 0, "done": 0}
    for r in ledger.db.execute(
            "SELECT state,COUNT(*) c FROM fetch_jobs WHERE kind=? "
            "GROUP BY state", (semantic_policy.JOB_KIND,)):
        jobs[r["state"]] = r["c"]
    history = audit_history(ledger)
    loops = ledger.db.execute(
        "SELECT COUNT(*) c FROM artifacts WHERE kind=?",
        (semantic_policy.KIND_LOOP,)).fetchone()["c"]
    from mcs_queries import paused
    paused_projects = [r[0] for r in ledger.db.execute(
        "SELECT DISTINCT project_id FROM artifacts WHERE kind='semantic_control' "
        "AND project_id IS NOT NULL ORDER BY project_id") if paused(ledger.db, r[0])]
    oldest = ledger.db.execute(
        "SELECT MIN(created_at) FROM fetch_jobs WHERE kind=? AND state='pending'",
        (semantic_policy.JOB_KIND,)).fetchone()[0]
    reprocess_held = {'status': 'unverified', 'count': None, 'observed_at': None}
    reprocess_cap = _reprocess_cap_report(None)
    row = ledger.db.execute(
        'SELECT substr(payload,1,?) FROM fetch_jobs WHERE kind=? AND project_id=0 AND message_id=0',
        (semantic_drain._REPROCESS_JOB_MAX_BYTES + 1, semantic_policy.SCHED_KIND)).fetchone()
    raw = row[0] if row else None
    if isinstance(raw, str) and len(raw.encode('utf-8')) <= semantic_drain._REPROCESS_JOB_MAX_BYTES:
        from inference_version import is_current
        from mcs_util import strict_json
        try:
            scheduler = strict_json(raw)
        except (TypeError, ValueError, RecursionError):
            scheduler = None
        progress = scheduler.get('inference_reprocess') if isinstance(scheduler, dict) else None
        coverage = progress.get('coverage') if isinstance(progress, dict) and is_current(progress) else None
        counts = coverage.get('counts') if isinstance(coverage, dict) else None
        observed = coverage.get('observed_at') if isinstance(coverage, dict) else None
        held = counts.get('held', 0) if isinstance(counts, dict) else None
        if (type(held) is int and 0 <= held < 2**63
                and type(observed) in (int, float) and math.isfinite(observed) and observed >= 0):
            reprocess_held = {'status': 'previous_scan', 'count': held, 'observed_at': observed}
        reprocess_cap = _reprocess_cap_report(progress)
    try:
        usage = {"jev_requests_today": semantic_store.jev_usage_today(ledger)}
    except ValueError:
        usage = {"jev_requests_today": None, "jev_usage_error": "semantic_usage_invalid"}
    try:
        index = next((r for r in ledger.db.execute('PRAGMA main.index_list(artifacts)')
                      if r[1] == 'idx_semantic_intake_hold_root'), None)
        keys = [r[2] for r in ledger.db.execute(
            'PRAGMA main.index_xinfo(idx_semantic_intake_hold_root)') if r[5]]
        sql = ledger.db.execute(
            "SELECT sql FROM main.sqlite_schema WHERE type='index' "
            "AND name='idx_semantic_intake_hold_root'").fetchone()
        expected = ("create index idx_semantic_intake_hold_root on artifacts"
                    "(kind, project_id, model) where kind='semantic_intake_hold_v1'")
        normalized = ' '.join(sql[0].lower().split()) if sql and isinstance(sql[0], str) else ''
        if (index is None or index[4] != 1 or keys != ['kind', 'project_id', 'model']
                or normalized != expected):
            raise sqlite3.DatabaseError('semantic_hold_index_unverified')
        held = ledger.db.execute(
            "SELECT 1 FROM main.artifacts INDEXED BY idx_semantic_intake_hold_root "
            "WHERE kind='semantic_intake_hold_v1' LIMIT 1").fetchone()
        intake_hold = 'present' if held else 'none_observed'
    except sqlite3.Error:
        intake_hold = 'unverified'
    try:
        import semantic_intake_unstored
        unstored = semantic_intake_unstored.unstored_epoch(ledger.db)
        intake_unstored = 'present' if unstored else 'none_observed'
    except sqlite3.Error:
        intake_unstored = 'unverified'
    return {"semantic_jobs": jobs, "reprocess_held": reprocess_held,
            "reprocess_cap": reprocess_cap,
            "intake_hold": intake_hold, "intake_unstored": intake_unstored,
            "audit_statuses": history["audit_statuses"],
            "canonical_readiness": _canonical_readiness(ledger, cfg),
            "audit_statuses_scope": "history", "history": history,
            "current_quality": current_quality(ledger, cfg),
            "oldest_pending_job_age_s": (max(0.0, time.time() - oldest)
                                         if oldest is not None else None),
            "semantic_paused_projects": paused_projects,
            "loop_candidates": loops,
            **usage,
            "jev_circuit_open": runtime.circuit_open(ledger)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    actions = ap.add_mutually_exclusive_group(required=True)
    actions.add_argument("--status", action="store_true",
                    help="read-only status (LedgerReader, no lock)")
    actions.add_argument("--drain", action="store_true",
                    help="process due semantic jobs now (writer lock)")
    actions.add_argument("--replay", type=int, metavar="MESSAGE_ID",
                    help="seed one finite evaluation job (writer lock)")
    actions.add_argument("--intake-preview", nargs=2, type=int, metavar=("PROJECT_ID", "ROOT_ID"),
                    help="read a bounded page of locally held intake identities")
    actions.add_argument("--intake-release", nargs=2, type=int, metavar=("PROJECT_ID", "ROOT_ID"),
                    help="replay verified held intake while retaining its evidence")
    actions.add_argument("--intake-prepare", nargs=2, type=int, metavar=("PROJECT_ID", "ROOT_ID"),
                    help="prepare a bounded, read-only intake release snapshot")
    ap.add_argument('--expected-job-sha256')
    ap.add_argument('--expected-snapshot-sha256')
    ap.add_argument('--expected-hold-epoch', type=int)
    ap.add_argument("--max-jobs", type=int, default=4)
    ap.add_argument("--after-hold-id", type=int, default=0)
    ap.add_argument("--offline", action="store_true",
                    help="forbid network; status and local replay seeding only")
    args = ap.parse_args()
    if not 1 <= args.max_jobs <= 32:
        ap.error("max-jobs must be between 1 and 32")
    if args.replay is not None and not 0 < args.replay < 2**63:
        ap.error("replay message ID must be a positive SQLite integer")
    if not 0 <= args.after_hold_id < 2**63 or args.after_hold_id and args.intake_preview is None:
        ap.error("after-hold-id requires intake-preview and must be nonnegative")
    if args.offline and args.drain:
        ap.error("offline mode cannot drain model jobs")
    if args.intake_release is None and (args.expected_job_sha256 is not None or args.expected_hold_epoch is not None
                                      or args.expected_snapshot_sha256 is not None):
        ap.error('expected release identities require intake-release')
    if args.intake_release is not None:
        from mcs_util import valid_hash
        if (not valid_hash(args.expected_job_sha256) or not valid_hash(args.expected_snapshot_sha256)
                or type(args.expected_hold_epoch) is not int or not 0 < args.expected_hold_epoch < 2**63):
            ap.error('intake-release requires the job hash, snapshot hash and positive hold epoch from intake-prepare')
    if args.status or args.intake_preview is not None or args.intake_prepare is not None:
        try:
            reader = LedgerReader(DB)
        except Exception as e:
            print(json.dumps({"ok": False,
                              "error": type(e).__name__}))
            return 1
        with closing(reader):
            if args.intake_prepare is not None:
                import semantic_intake_hold
                try:
                    report = semantic_intake_hold.prepare_release(reader, *args.intake_prepare)
                except (ValueError, sqlite3.Error):
                    print(json.dumps({'ok': False, 'error': 'intake_release_unverified'}))
                    return 1
            elif args.intake_preview is not None:
                import semantic_intake_hold
                try:
                    report = semantic_intake_hold.preview_root(
                        reader.db, *args.intake_preview, after=args.after_hold_id)
                except (ValueError, sqlite3.Error):
                    print(json.dumps({'ok': False, 'error': 'intake_preview_unverified'}))
                    return 1
            else:
                report = status_report(reader, load_config(CONF_PATH))
            print(json.dumps(report, ensure_ascii=False))
        return 0
    lock_fd = acquire_run_lock()
    if lock_fd is None:
        print(json.dumps({"ok": False, "error": "lock_held"}))
        return 3
    try:
        ledger = Ledger(DB)
    except Exception:
        os.close(lock_fd)
        print(json.dumps({"ok": False, "error": "ledger_init_failed"}))
        return 1
    try:
        if args.intake_release is not None:
            import semantic_intake_hold
            try:
                out = semantic_intake_hold.release_root(
                    ledger, *args.intake_release, expected_job_sha256=args.expected_job_sha256,
                    expected_hold_epoch=args.expected_hold_epoch, expected_snapshot_sha256=args.expected_snapshot_sha256,
                    cfg=load_config(CONF_PATH), run_lock_fd=lock_fd)
            except (ValueError, sqlite3.Error):
                print(json.dumps({'ok': False, 'error': 'intake_release_unverified'}))
                return 1
            print(json.dumps({'ok': True, **out}))
            return 0
        if args.replay is not None:
            root = seed(ledger, args.replay)
            print(json.dumps({"ok": root is not None, "root": root}))
            return 0 if root else 1
        result = {"errors": []}
        out = semantic_drain.run_due(ledger, load_config(CONF_PATH), result,
                      time.monotonic() + 600, max_jobs=args.max_jobs,
                      cfg_path=CONF_PATH)
        out["errors"] = result["errors"]
        print(json.dumps(out, ensure_ascii=False))
        return 0 if not result["errors"] else 1
    finally:
        try:
            ledger.close()
        finally:
            os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""MCS initial data import — bulk-fetch recent history for all active patients.

Enumerates GET /projects (ordered by last_message recency), keeps projects
active within --days, and walks each timeline back to the cutoff via
fetch_history. Full thread replies are fetched for every message that has
replies. Attachment metadata is queued for the scheduled --download-files
drain; binaries are not fetched here.

Safety: read-only (all GETs), no mark-as-read, NO Discord notifications —
historical imports never enter the notify_outbox. Each listed project is
registered exactly as discovery registers it, so a new patient's imported
posts belong to its initial-history cohort and collection never announces
them one by one. Progress prints ids/counts only, never patient names or bodies.

Resumable: patients.history_floor records the deepest completed cutoff;
re-running skips patients already floored at/below --since.
"""
import argparse
from contextlib import ExitStack
import json
import math
import os
import sys
import time

# flat-import bootstrap: put mcs/ root on sys.path, then _mcs_path
# registers every subdir holding .py files, at any depth, as an import root
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
import _mcs_path  # noqa: F401
from mcs_adapter import MCSAdapter
from mcs_contract import MCSError, SessionExpired
from ledger import Ledger
from job_ops import merge_full_replies
from mcs_config import positive_number_problem
from mcs_util import CACHE, CHROME_BIN, CHROME_PROFILE, CONF_PATH, DB, config_read_state
import notify_spool
from writer_lock import (RUN_LOCK, UPDATE_MARKER_NAME, acquire_run_lock,
                         code_stamp)

# canonical path constants live in mcs_util; the local aliases keep the
# module attribute names (monkeypatch surface for tests) unchanged
LOCKFILE = RUN_LOCK


def _walk_patient_history(adapter, ledger, p, since, args, deadline, stats, result,
                         notify_max_age_s=None) -> tuple:
    """One patient's incremental timeline walk: fetch→replies→save→cursor
    advances per chunk, so a deadline or crash resumes from the last stored
    page. Returns (total_new, cursor) for the caller's progress print."""
    # Resume the stored cursor for the same or a shallower cutoff:
    # pages are newest-first so a shallower one reaches its cutoff on
    # the next fetched page. Restarting at page 1 on that drift made
    # `--days` re-runs (whose `since` moves later every invocation)
    # re-walk already-saved pages forever (P-3). A DEEPER cutoff must
    # restart: fetch_history drops messages older than the old target
    # and the cursor may sit past them (even at the timeline end), so
    # resuming would skip [since, target) and still set the floor.
    # save_messages dedups the re-fetched pages.
    cursor = ledger.history_cursor(p.project_id)
    target = ledger.history_target(p.project_id)
    if not cursor or (target and since < target):
        ledger.reset_history_cursor(p.project_id, since)
        cursor = 1
    elif target != since:
        ledger.set_history_target(p.project_id, since)
    pages_left = args.pages
    total_new = 0
    reached = False
    reauthed = False  # one re-login attempt per patient (FIX-ID1)
    # incremental walk: each chunk is fetched->replies->saved->cursor
    # advances, so deadline/crash resumes from the last stored page
    while pages_left > 0 and not reached:
        if time.monotonic() > deadline:
            stats["deadline"] = True
            break
        n_pages = min(args.chunk, pages_left)
        sp = cursor if n_pages <= 1 else max(1, cursor - 1)
        try:
            batch = adapter.fetch_history(
                p.project_id, since, max_pages=n_pages, start_page=sp)
        except Exception as e:
            # fetch_history embeds every MCSError in batch.error — a
            # bare raise would be an adapter bug; keep the JSON
            # contract instead of a traceback (FIX-ID1)
            stats["errors"].append(
                f"history {p.project_id}: {type(e).__name__}")
            break
        hist = batch.messages
        merged = merge_full_replies(
            adapter, hist, args.delay, deadline, stats, ledger=ledger)
        try:
            ledger.upsert_patient_info(p)
            new_ids = ledger.save_messages(
                hist, notify_max_age_s=notify_max_age_s)
        except Exception as exc:
            import semantic_intake_unstored
            recorded = semantic_intake_unstored.report_write_failure(
                ledger, result, p.project_id, exc, messages=hist)
            stats["errors"].append(f"db {p.project_id}: write_failed")
            expired = (isinstance(batch.error, SessionExpired)
                       or isinstance(merged.error, SessionExpired))
            if recorded and expired:
                if not reauthed:
                    reauthed = True
                    state = adapter.auto_login(profile_dir=CHROME_PROFILE,
                                               chrome_bin=CHROME_BIN)
                    if state == 'ok':
                        # No page was committed; retry the same cursor.
                        continue
                    stats['errors'].append(f'history {p.project_id}: auto_login={state}')
                else:
                    stats['errors'].append('session_expired')
                stats['deadline'] = True
            break
        total_new += len(new_ids)
        pages_used = batch.pages
        if merged.checkpoint_safe:
            cursor = sp + pages_used
        pages_left -= pages_used
        ledger.set_history_cursor(p.project_id, cursor)
        # floor requires: full walk to cutoff AND no failed/missing
        # replies AND no mid-merge deadline hit (Oracle B08);
        # 'snippet' parent bodies already forced
        # checkpoint_safe=False inside merge (Oracle R3/F9) —
        # 'unknown' parents are body-less post types the API never
        # resolves, so they do not block
        replies_pending = ledger.pending_reply_jobs(p.project_id) > 0
        if batch.reached and not batch.error and merged.checkpoint_safe \
                and not replies_pending and not merged.deadline:
            # contiguous-with-coverage walks extend the verified
            # upper boundary — later head syncs anchor there
            if since <= ledger.coverage_ts(p.project_id):
                ledger.set_coverage(p.project_id,
                                    ledger.high_watermark(
                                        p.project_id))
            ledger.set_history_floor(p.project_id, since)
            reached = True
        elif batch.reached:
            reached = True  # walk done but floor withheld — replies pending
        # auth failure arrives embedded — fetch_history puts it in
        # batch.error, the reply merge in merged.error. Attempt ONE
        # re-login per patient, then resume the chunk from the
        # persisted cursor (partial pages are already saved above).
        # The old `except SessionExpired` around fetch_history could
        # never fire, so this path was previously unreachable (FIX-ID1)
        if (isinstance(batch.error, SessionExpired)
                or isinstance(merged.error, SessionExpired)) \
                and not reauthed:
            reauthed = True
            state = adapter.auto_login(profile_dir=CHROME_PROFILE,
                                       chrome_bin=CHROME_BIN)
            if state == "ok":
                # the expired chunk is re-fetched: un-mark the walk
                # as done and refund its pages when the cursor did
                # not advance, or the loop exits with replies unfetched
                reached = False
                if not merged.checkpoint_safe:
                    pages_left += pages_used
                continue
            stats["errors"].append(
                f"history {p.project_id}: auto_login={state}")
        if batch.error:
            stats["errors"].append(
                f"history {p.project_id}: {batch.error.kind}")
            if isinstance(batch.error, SessionExpired):
                stats["deadline"] = True
            break
        if merged.error:
            stats["errors"].append("session_expired")
            stats["deadline"] = True
            break
        if pages_used < n_pages:
            break  # short page = end of timeline
        time.sleep(args.delay)
    return total_new, cursor


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--since", type=int, default=0,
                    help="epoch cutoff (overrides --days)")
    ap.add_argument("--pages", type=int, default=40,
                    help="max timeline pages per patient per run")
    ap.add_argument("--chunk", type=int, default=10,
                    help="pages per fetch/save batch (cursor advances per chunk)")
    ap.add_argument("--delay", type=float, default=0.15,
                    help="politeness sleep between API calls")
    ap.add_argument("--deadline", type=int, default=1800)
    ap.add_argument("--project", type=int, action="append", default=[],
                    help="restrict to specific project id(s)")
    args = ap.parse_args()
    if (args.days < 1 or args.pages < 1 or args.chunk < 1
            or not math.isfinite(args.delay) or args.delay < 0 or args.deadline < 1
            or any(pid <= 0 for pid in args.project)):
        ap.error("days/pages/chunk/deadline/project must be positive; delay must be finite and >= 0")

    since = args.since or int(time.time() - args.days * 86400)
    deadline = time.monotonic() + args.deadline

    expected_code = code_stamp()
    lock_fd = acquire_run_lock(LOCKFILE)
    if lock_fd is None:
        print(json.dumps({"ok": False, "error": "lock_held"}))
        return 3

    with ExitStack() as resources:
        resources.callback(os.close, lock_fd)
        data_dir = os.path.dirname(DB)
        if (os.path.lexists(os.path.join(data_dir, UPDATE_MARKER_NAME))
                or code_stamp() != expected_code):
            print(json.dumps({"ok": False, "error": "update_in_progress"}))
            return 3
        if notify_spool.restore_writer_hold(data_dir) is not None:
            print(json.dumps({"ok": False, "error": "restore_in_progress"}))
            return 3
        adapter = MCSAdapter(token_cache=CACHE)
        adapter.set_deadline(deadline)
        ledger = Ledger(DB)
        resources.callback(ledger.close)
        stats = {"errors": [], "threads": 0, "deadline": False}
        cfg, config_state = config_read_state(CONF_PATH)
        if config_state == "unreadable":
            print(json.dumps({"ok": False, "error": "config_unreadable"}))
            return 2
        notify_max_age_s = None
        if "notify_max_age_h" in cfg:
            notify_hours = cfg.get("notify_max_age_h")
            if notify_hours is not None and positive_number_problem(notify_hours) is None:
                notify_max_age_s = notify_hours * 3600
            else:
                print(json.dumps({"ok": False, "error": "notify_max_age_h_invalid"}))
                return 2

        # The listing's observation time bounds each patient's initial history.
        observed_at = int(time.time())
        try:
            projects = adapter.list_projects()
        except SessionExpired:
            state = adapter.auto_login(profile_dir=CHROME_PROFILE,
                                       chrome_bin=CHROME_BIN)
            if state != "ok":
                print(json.dumps({"ok": False, "error": f"auto_login={state}"}))
                return 2
            try:
                projects = adapter.list_projects()
            except MCSError as e:
                print(json.dumps({"ok": False, "error": e.kind}))
                return 1
        except MCSError as e:
            print(json.dumps({"ok": False, "error": e.kind}))
            return 1

        if args.project:
            wanted = set(args.project)
            active = [p for p in projects if p.project_id in wanted]
        else:
            active = [p for p in projects
                      if p.last_activity and p.last_activity >= since]

        result = {"ok": True, "since": since,
                  "projects_total": len(projects), "projects_active": len(active),
                  "done": 0, "skipped_floored": 0, "messages_new": 0,
                  "threads_fetched": 0, "errors": stats["errors"]}
        print(json.dumps({"plan": result["projects_active"],
                          "since": since}, ensure_ascii=False))

        for i, p in enumerate(active):
            if time.monotonic() > deadline:
                stats["errors"].append("deadline_exceeded")
                break
            if stats["deadline"]:
                break  # expired session (re-login failed) ends the run
            # Register like discovery: a new row starts its initial-history
            # cohort, so collection never announces the posts imported here.
            ledger.upsert_patient_info(p, is_archived=False, notify_new=True,
                                       observation_ts=observed_at, observation_source="local")
            floor = ledger.history_floor(p.project_id)
            if floor and floor <= since:
                result["skipped_floored"] += 1
                continue
            total_new, cursor = _walk_patient_history(
                adapter, ledger, p, since, args, deadline, stats, result,
                notify_max_age_s=notify_max_age_s)
            result["messages_new"] += total_new
            result["threads_fetched"] = stats["threads"]
            result["done"] += 1
            floor = ledger.history_floor(p.project_id)
            print(json.dumps({"i": i + 1, "of": len(active),
                              "pid": p.project_id, "new": total_new,
                              "cursor": cursor,
                              "floored": bool(floor and floor <= since)},
                             ensure_ascii=False))
            time.sleep(args.delay)

        result["ok"] = not stats["deadline"] and not stats["errors"]
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

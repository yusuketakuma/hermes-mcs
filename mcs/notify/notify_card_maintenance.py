"""通知カードのタスク催促・取消・掃除・保存期間切れ削除を行う。"""
from __future__ import annotations

from notify_card_state import _cancel_open_renders as _cancel_open_renders, complete_intent as complete_intent, connection as connection, mark_snapshot_dirty as mark_snapshot_dirty
from notify_card_threads import _signal_route_witness as _signal_route_witness
from notify_card_renders import issue_render as issue_render
import notify_scope
import notify_body_coverage
import notify_delivery_health
import notify_spool
import notify_history
from notify_values import finite_time
import json
import os
import time
from contextlib import suppress
from itertools import zip_longest
from mcs_util import canonical, positive
from mcs_util import strict_json, valid_text
from safe_io import read_private_bytes
from notify_preview import preview_header, preview_line, preview_privacy
from notify_card_identity import plain_notice
import notify_parts
import notify_attachment_identity
import notify_action_tokens as action_tokens


# reminders post inside this JST hour window only — a due-day reminder
# at 3 a.m. helps nobody; the next tick in the window sends it
REMINDER_HOURS = (8, 21)


# a few per tick — reminders share notify_flush's per-tick budget with
# new-message notices and must never delay them
REMINDER_LIMIT = 3


def task_reminders(ledger, cfg, now=None, limit=REMINDER_LIMIT) -> int:
    """⏰ due-day and ⚠ overdue reminders for open tasks linked to a live
    thread card: one notify_outbox text notice per (task, stage,
    due_date) — the notification_task_reminders row is the once-only
    marker, set in the same transaction, so changing a due date re-arms.
    A task already past due when first seen gets only the overdue
    reminder. The first run with the interactive switch on records every
    already-overdue task without sending (baseline) — only tasks that
    fall due afterwards are announced. Off with the interactive switch
    and outside REMINDER_HOURS; at most ``limit`` per call."""
    if not notify_scope.interactive_enabled(cfg):
        return 0
    from datetime import datetime
    from mcs_queries import JST
    now = time.time() if now is None else now
    local = datetime.fromtimestamp(now, JST)
    today = local.date().isoformat()
    db = connection(ledger)
    pending = """FROM requests r
               JOIN messages m ON m.message_id=r.source_message_id
                AND m.project_id=r.project_id
               WHERE r.status IN ('open','in_progress')
                 AND r.due_date IS NOT NULL AND r.due_date<=?
                 AND EXISTS (SELECT 1 FROM notification_cards c
                     WHERE c.kind='thread' AND c.project_id=r.project_id
                       AND c.transport=? AND c.delivery_state!='revoked'
                       AND c.root_message_id IN (m.message_id, m.parent_id))
                 AND NOT EXISTS (SELECT 1
                     FROM notification_task_reminders t
                     WHERE t.request_id=r.request_id
                       AND t.due_date=r.due_date
                       AND t.stage=CASE WHEN r.due_date=? THEN 'due'
                                        ELSE 'overdue' END)"""
    args = (today, notify_scope.active_transport(cfg), today)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM notification_task_reminders"
                      " WHERE stage='baseline'").fetchone() is None:
            db.execute(
                "INSERT INTO notification_task_reminders(request_id,"
                "stage,due_date,event_id,created_at) SELECT r.request_id,"
                f"'overdue',r.due_date,NULL,? {pending}"
                " AND r.due_date<?", (now, *args, today))
            db.execute(
                "INSERT INTO notification_task_reminders VALUES"
                "(0,'baseline',?,NULL,?)", (today, now))
    if not REMINDER_HOURS[0] <= local.hour < REMINDER_HOURS[1]:
        return 0
    sent = 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            f"""SELECT r.request_id, r.project_id, r.title, r.assignee,
                      r.due_date, m.sender_name, m.organization, m.posted_at {pending}
               ORDER BY r.due_date, r.request_id LIMIT ?""",
            (*args, limit)).fetchall()
        privacy = preview_privacy(cfg)
        for r in rows:
            stage = "due" if r["due_date"] == today else "overdue"
            head = (f"⏰ 期限リマインド（本日 {r['due_date']}）" if stage == "due"
                    else f"⚠ 期限切れ（期限 {r['due_date']}）")
            if privacy == "minimal":
                text = f"{head} MCS: 依頼の期限"
            else:
                header = preview_header(db, r["project_id"], r, privacy)
                text = (plain_notice(preview_line(header, f"{plain_notice(r['title'], 200)} — {head}"), 600)
                        + f" — 担当 {plain_notice(r['assignee'] or '未設定', 200)}")
            eid = ledger.outbox_add_tx(
                "task_reminder", r["project_id"],
                {"text": text, "request_id": r["request_id"],
                 "stage": stage})
            db.execute(
                "INSERT INTO notification_task_reminders(request_id,"
                "stage,due_date,event_id,created_at) VALUES(?,?,?,?,?)",
                (r["request_id"], stage, r["due_date"], eid, now))
            sent += 1
    return sent


def task_reminder_stale(ledger, cfg, event_id, now=None) -> str | None:
    """Send-time recheck of a queued task reminder: None while it is still
    true, otherwise the stale reason, or 'outside_hours' to wait."""
    if not notify_scope.interactive_enabled(cfg):
        return "interactive_off"
    from datetime import datetime
    from mcs_queries import JST
    local = datetime.fromtimestamp(time.time() if now is None else now, JST)
    db = connection(ledger)
    mark = db.execute(
        "SELECT request_id,stage,due_date FROM notification_task_reminders "
        "WHERE event_id=? AND stage IN ('due','overdue')",
        (event_id,)).fetchone()
    if mark is None:
        return "reminder_record_missing"
    today = local.date().isoformat()
    # a due-day text says 本日 — the next day only the overdue one is true
    if (mark["due_date"] != today) if mark["stage"] == "due" \
            else not mark["due_date"] < today:
        return "reminder_stage_passed"
    live = db.execute(
        """SELECT 1 FROM requests r
           JOIN messages m ON m.message_id=r.source_message_id
            AND m.project_id=r.project_id
           WHERE r.request_id=? AND r.status IN ('open','in_progress')
             AND r.due_date=?
             AND EXISTS (SELECT 1 FROM notification_cards c
                 WHERE c.kind='thread' AND c.project_id=r.project_id
                   AND c.transport=? AND c.delivery_state!='revoked'
                   AND c.root_message_id IN (m.message_id, m.parent_id))""",
        (mark["request_id"], mark["due_date"],
         notify_scope.active_transport(cfg))).fetchone()
    if live is None:
        return "task_not_pending"
    if not REMINDER_HOURS[0] <= local.hour < REMINDER_HOURS[1]:
        return "outside_hours"
    return None


def revoke_card(db, card_id, now) -> list:
    """Revocation decision: flag the card once, then suppress any still-
    pending coverage — it can never legitimately deliver now, and an
    intent must not stay pending forever on a revoked card. Returns the
    (delivery_id, transport) renders whose unsent parts it held; the
    caller withdraws their spec files after commit."""
    cur = db.execute(
        "UPDATE notification_cards SET delivery_state='revoked',"
        "revoked_at=?,updated_at=? WHERE card_id=? "
        "AND delivery_state!='revoked' AND revoked_at IS NULL",
        (now, now, card_id))
    if not cur.rowcount:
        return []
    # a queued-but-unsent render must not linger claimable — a worker
    # picking it up would post a card for an archived/dead unit
    _cancel_open_renders(db, card_id, now)
    # A delivered card's unsent thread/body/attachment parts would
    # otherwise resume from the retained spec. 'held' marks them
    # planned-but-blocked. The worker reports only results, so a part it
    # already posted is still 'pending' here and is held too; a late
    # receipt is still applied — settle_part_receipt keeps a
    # card_revoked hold non-terminal so the true outcome is recorded.
    withdrawn = db.execute(
        "SELECT DISTINCT r.delivery_id,r.transport FROM notification_renders r "
        "JOIN notification_render_parts p ON p.delivery_id=r.delivery_id "
        "WHERE r.card_id=? AND p.state='pending' AND p.kind!='card'",
        (card_id,)).fetchall()
    for r in withdrawn:
        db.execute(
            "UPDATE notification_render_parts SET state='held',"
            "error_code='card_revoked',updated_at=? WHERE delivery_id=? "
            "AND state='pending' AND kind!='card'", (now, r["delivery_id"]))
        notify_parts.update_state(db, r["delivery_id"], now)
    db.execute(
        "UPDATE notification_intent_cards SET state='suppressed' "
        "WHERE card_id=? AND state='pending'", (card_id,))
    for r in db.execute(
            "SELECT DISTINCT event_id FROM notification_intent_cards "
            "WHERE card_id=?", (card_id,)).fetchall():
        complete_intent(db, r["event_id"], now)
    return [(r["delivery_id"], r["transport"]) for r in withdrawn]


def sweep(ledger, cfg, limit=100, now=None, deadline=None) -> dict:
    """Tick-side change detection over live cards: edited/deleted
    thread messages, signal state transitions, archive revokes,
    defer_until arrival, and renders stuck unpublished. Bounded per
    call: at most limit ordinary cards and limit history checks, taken
    alternately, with at most two history renders, and no card started at
    or after the monotonic ``deadline`` (those stay first for the next
    call and are counted as ``deferred``).
    Each group rotates independently; cards with an unsettled attempt
    are left to the settle path."""
    db = connection(ledger)
    now = time.time() if now is None else now
    root = notify_spool.data_root(ledger)
    dirs = notify_spool.notify_dirs(root)
    notify_spool.ensure_dirs(root)
    specs = []
    withdrawn = []
    scanned = updated = deferred = 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        ordinary = db.execute(
            """SELECT card_id,kind,project_id,delivery_state FROM
                 notification_cards
               WHERE kind!='patient_history' AND delivery_state IN ('pending','delivered',
                                        'update_failed','delivery_unknown',
                                        'message_deleted','revoked')
               ORDER BY updated_at,card_id LIMIT ?""", (max(0, limit),)).fetchall()
        history = db.execute(
            """SELECT card_id,kind,project_id,delivery_state FROM notification_cards
               WHERE kind='patient_history' AND delivery_state IN ('pending','delivered',
                                        'update_failed','delivery_unknown',
                                        'message_deleted','revoked')
               ORDER BY updated_at,card_id LIMIT ?""", (max(0, limit),)).fetchall()
        # Alternate the groups: a deadline that stops the walk part-way must
        # not leave history cards behind a full window of ordinary ones.
        cards = [row for pair in zip_longest(ordinary, history) for row in pair if row is not None]
        scanned = len(cards)
        history_renders = 0
        failed = []
        for index, row in enumerate(cards):
            if deadline is not None and time.monotonic() >= deadline:
                deferred = scanned - index
                break
            card = notify_scope.card_row(db, row["card_id"])
            if card is None:
                continue
            marks = len(specs), len(withdrawn), history_renders
            history_deferred = False
            db.execute("SAVEPOINT sweep_card")
            try:
                if positive(card["project_id"]) and db.execute(
                        "SELECT 1 FROM patients WHERE project_id=? "
                        "AND is_archived=1", (card["project_id"],)).fetchone():
                    withdrawn += revoke_card(db, card["card_id"], now)
                tri = db.execute(
                    "SELECT state,defer_until FROM notification_triage "
                    "WHERE card_id=?", (card["card_id"],)).fetchone()
                if tri and tri["state"] == "deferred" \
                        and tri["defer_until"] is not None \
                        and tri["defer_until"] <= now:
                    db.execute(
                        "UPDATE notification_triage SET state='open',"
                        "revision=revision+1,updated_at=? WHERE card_id=?",
                        (now, card["card_id"]))
                before = (card["source_generation"],
                          card["presentation_generation"],
                          card["desired_render_rev"])
                history_due = card["kind"] == "patient_history" and notify_history.refresh_needed(db, card, now)
                history_deferred = history_due and history_renders >= 2
                if card["kind"] != "patient_history" or history_due and not history_deferred:
                    issue_render(db, card["card_id"], cfg, now, specs)
                    history_renders += card["kind"] == "patient_history"
                after = notify_scope.card_row(db, card["card_id"])
                if (after["source_generation"], after["presentation_generation"],
                        after["desired_render_rev"]) != before:
                    updated += 1
            except Exception as error:
                # One poison card must not stop the sweep or pin the window:
                # undo its work, record a fixed code (no text) and rotate on.
                db.execute("ROLLBACK TO sweep_card")
                del specs[marks[0]:], withdrawn[marks[1]:]
                history_renders, history_deferred = marks[2], False
                failed.append({"card_id": card["card_id"], "error": "card_sweep_card_failed",
                               "type": type(error).__name__})
            finally:
                db.execute("RELEASE sweep_card")
            # Rotate inert history too; quota-deferred work keeps its place
            # ahead of the two renders just processed in this separate window.
            if not history_deferred:
                db.execute("UPDATE notification_cards SET updated_at=? WHERE card_id=?",
                           (now, card["card_id"]))
        # watchdog: live renders whose spec never published (or whose
        # file vanished) get their stored bytes republished
        specs.extend(
            json.loads(r["spec_json"])
            for r in db.execute(
                "SELECT delivery_id,spec_json FROM notification_renders "
                "WHERE state='queued' AND spec_published=0").fetchall()
            if r["spec_json"])
        if specs:
            mark_snapshot_dirty(db)
    # The worker never reads the DB: a withdrawn spec file is what stops
    # it sending revoked parts. Withdraw before publishing, so a failed
    # publish (disk full, permissions) cannot leave it in place; a crash
    # before this leaves gc to do it.
    for delivery_id, transport in withdrawn:
        with suppress(OSError):
            os.unlink(os.path.join(dirs[transport + "_render"],
                                   delivery_id + ".json"))
    notify_spool.publish_specs(db, dirs, specs, now)
    out = {"scanned": scanned, "updated": updated, "republished": len(specs)}
    if failed:
        out["failed"] = failed
    if deferred:
        out["deferred"] = deferred
    return out


def gc(ledger, cfg=None, now=None, limit=500) -> dict:
    """Delete expired action tokens and strip PHI-bearing spec_json
    (containers and thread_body_parts) once nothing can replay it:
    superseded renders (cancelled/not_sent with a delivered successor)
    and delivered renders whose durable parts are all settled and no
    active restore hold covers the render or its card — in both cases
    only with no unsettled attempt on the card and no pending intent
    binding. Delivered signal creates retain a content-free thread-route
    witness; verified split-body repairs retain only coverage hashes.
    DB readers of spec_json (dispatch re-entry, sweep watchdog,
    recover) republish queued/held renders or delivered plans with
    pending parts; the latter cannot enter this clearing path. The
    worker and reconcile read the spec file, which a pending part plan
    keeps. Any part with an unknown outcome keeps both specs across all
    transports until its result is resolved. Definitive Slack body length
    rejections keep both sealed copies until matching delivery proof exists. Rows, hashes,
    correlations and part metadata stay for audit. Each clearing pass examines
    at most limit candidates; a private restart-safe cursor rotates past
    retained rows without changing delivery facts."""
    db = connection(ledger)
    now = time.time() if now is None else now
    root = notify_spool.data_root(ledger)
    dirs = notify_spool.notify_dirs(root)
    database = os.stat(db.execute("PRAGMA database_list").fetchone()["file"])
    cursor = {"version": 1, "database": [database.st_dev, database.st_ino],
              "positions": {"spec_json": None, "spec_files": None}}
    try:
        saved = strict_json(read_private_bytes(os.path.join(dirs["flags"], "notify_gc_cursor.json"), 4096))
        if (not isinstance(saved, dict) or saved.keys() != cursor.keys()
                or type(saved["version"]) is not int or saved["version"] != 1
                or saved["database"] != cursor["database"]
                or not isinstance(saved["database"], list)
                or any(type(value) is not int for value in saved["database"])
                or not isinstance(saved["positions"], dict)
                or saved["positions"].keys() != cursor["positions"].keys()):
            raise ValueError("invalid_gc_cursor")
        for after in saved["positions"].values():
            if after is not None and (not isinstance(after, list) or len(after) != 2
                    or finite_time(after[0]) is None or not valid_text(after[1], 128)):
                raise ValueError("invalid_gc_cursor")
        cursor = saved
    except (OSError, ValueError, TypeError, RecursionError):
        pass  # Cursor loss only repeats bounded read-only proof checks.
    with db:
        tokens = db.execute(
            "DELETE FROM notification_action_tokens WHERE expires_at<?",
            (now,)).rowcount
        cleared = 0
        coverage_cache = {}
        proof_state = (set(), set(), coverage_cache)

        def candidates(query, phase):
            after = cursor["positions"][phase]
            if limit <= 0:
                return
            bounds = " AND (r.updated_at,r.delivery_id)>(?,?)" if after else ""
            rows = db.execute(query + bounds + " ORDER BY r.updated_at,r.delivery_id LIMIT ?",
                              (*after, limit) if after else (limit,)).fetchall()
            position = [rows[-1]["updated_at"], rows[-1]["delivery_id"]] if len(rows) == limit else None
            if position is not None and (finite_time(position[0]) is None
                                        or not valid_text(position[1], 128)):
                position = None
            cursor["positions"][phase] = position
            retained = notify_delivery_health.unresolved_length_deliveries(
                db, [row["delivery_id"] for row in rows], proof_state=proof_state)
            yield from (row for row in rows if row["delivery_id"] not in retained)

        for r in candidates(
                f"""SELECT r.delivery_id,r.op,r.state,r.spec_json,r.updated_at,c.kind FROM notification_renders r INDEXED BY idx_nrenders_spec_json_gc
                   LEFT JOIN notification_cards c ON c.card_id=r.card_id
                   WHERE r.spec_json IS NOT NULL
                     AND CASE WHEN json_valid(r.spec_json) THEN NOT (
                       json_type(r.spec_json,'$.signal_thread_route') IS NOT NULL
                       AND json_type(r.spec_json,'$.thread_id') IS NOT NULL
                       AND (SELECT COUNT(*) FROM json_each(r.spec_json))=2)
                       AND NOT {notify_body_coverage.BODY_COVERAGE_WITNESS_SQL}
                       AND NOT {notify_body_coverage.ATTACHMENT_IDENTITY_WITNESS_SQL} ELSE 1 END
                     AND NOT EXISTS (
                       SELECT 1 FROM notification_delivery_attempts a
                       JOIN notification_renders active
                         ON active.delivery_id=a.delivery_id
                       WHERE active.card_id=r.card_id
                         AND a.state IN ('granted','unknown'))
                     AND NOT EXISTS (
                       SELECT 1 FROM notification_intent_cards ic
                       WHERE ic.delivery_id=r.delivery_id AND ic.state='pending')
                     AND NOT EXISTS (
                       SELECT 1 FROM notification_render_parts p
                       WHERE p.delivery_id=r.delivery_id AND p.state='unknown')
                     AND ((r.card_id IS NULL AND r.op='notice'
                           AND r.state IN ('cancelled','not_sent'))
                          OR (r.state IN ('cancelled','not_sent')
                           AND EXISTS (
                             SELECT 1 FROM notification_renders successor
                             WHERE successor.card_id=r.card_id
                               AND successor.render_rev>r.render_rev
                               AND successor.state='delivered'))
                          OR (r.state='delivered'
                              AND NOT EXISTS (
                                SELECT 1 FROM notification_render_parts p
                                WHERE p.delivery_id=r.delivery_id
                                  AND p.state='pending')
                              AND NOT EXISTS (
                                SELECT 1 FROM notification_restore_holds h
                                WHERE h.released_at IS NULL
                                  AND (h.delivery_id=r.delivery_id
                                       OR h.card_id=r.card_id))))
                   """, "spec_json"):
            witness = (_signal_route_witness(r["spec_json"]) if r["kind"] == "signal"
                       and r["op"] == "create" and r["state"] == "delivered" else None)
            if witness is None and r['op'] == 'update':
                witness = notify_body_coverage.body_coverage_witness(db, r['delivery_id'], coverage_cache)
            attachment = notify_attachment_identity.attachment_identity_witness(db, r['delivery_id'])
            if attachment is not None:
                if witness is not None and 'signal_thread_route' in witness:
                    continue
                witness = {**(witness or {}), 'attachment_identity': attachment}
            db.execute(
                "UPDATE notification_renders SET spec_json=?,"
                "updated_at=? WHERE delivery_id=?",
                (canonical(witness).decode() if witness is not None else None, now, r["delivery_id"]))
            cleared += 1
        # spec files for terminal renders can go — a begin against them
        # would be denied anyway; unknown stays for investigation. A
        # delivered render whose durable parts are held keeps its spec:
        # the worker never reads the DB, so the file is the only copy its
        # hold-release resume can replay. Held dependents of a card that
        # never delivered have no such resume path and do not keep it.
        removed = 0
        for r in candidates(
                "SELECT delivery_id,transport,updated_at FROM notification_renders r INDEXED BY idx_nrenders_spec_file_gc "
                "WHERE state IN ('delivered','not_sent','cancelled') "
                "AND spec_published=1 AND parts_state!='pending' "
                "AND NOT EXISTS (SELECT 1 FROM notification_render_parts p "
                "WHERE p.delivery_id=r.delivery_id AND p.state='pending') "
                "AND NOT EXISTS (SELECT 1 FROM notification_render_parts p "
                "WHERE p.delivery_id=r.delivery_id AND p.state='unknown') "
                "AND NOT (r.state='delivered' AND EXISTS (SELECT 1 FROM notification_render_parts p "
                "WHERE p.delivery_id=r.delivery_id AND p.state='held')) ",
                "spec_files"):
            path = os.path.join(dirs[r["transport"] + "_render"],
                                r["delivery_id"] + ".json")
            try:
                os.unlink(path)
                removed += 1
            except FileNotFoundError:
                pass
            except OSError:
                continue
            # Terminal renders are never republished. Remember successful
            # cleanup so a bounded GC can reach older files on later ticks.
            db.execute("UPDATE notification_renders SET spec_published=0 "
                       "WHERE delivery_id=?", (r["delivery_id"],))
    # Publish only after the page's DB transaction committed. Failed cursor
    # publication repeats a page; it never authorizes deleting a held spec.
    os.makedirs(dirs["flags"], mode=0o700, exist_ok=True)
    notify_spool.publish_file(dirs["flags"], "notify_gc_cursor.json", canonical(cursor))
    # cmd_results files are a transport artifact — the durable audit
    # lives in command_receipts. The plugin polls a result for
    # minutes at most; anything a week old is dead weight.
    # Names are random uuids, so pick candidates by age, oldest first
    # — a name-sorted window would stall once it held only fresh files.
    # Outside the write transaction: ~20k entries must not hold the
    # ledger lock a card click or tick needs.
    results = 0
    expired = []
    try:
        with os.scandir(dirs["cmd_results"]) as it:
            for e in it:
                if not e.name.endswith(".json"):
                    continue
                with suppress(OSError):
                    mtime = e.stat(follow_symlinks=False).st_mtime
                    if now - mtime > action_tokens.TOKEN_WRITE_S:
                        expired.append((mtime, e.path))
    except OSError:
        pass
    expired.sort()
    for _mtime, path in expired[:limit]:
        with suppress(OSError):
            os.unlink(path)
            results += 1
    return {"tokens": tokens, "spec_json_cleared": cleared,
            "spec_files": removed, "result_files": results}

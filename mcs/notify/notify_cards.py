"""Interactive notification cards — delivery ledger and neutral render specs.

This module owns card intents and transactional render issuance in the
interactive notification pipeline (plan: .omo/plans/discord-interactive-cards.md):

- notify_outbox intents routed 'interactive' are FROZEN into sealed
  batches, fanned out to durable cards (1 intent -> N cards), and
  rendered as immutable, neutral specs published atomically to
  data/discord_render/<delivery_id>.json.
- notify_actions owns commands/checkpoints, notify_action_tokens owns tokens,
  and notify_action_context owns read-only source pins and task prefill.
- notify_parts owns sealed part planning/state on the borrowed transaction;
  notify_scope owns config/scope reads, notify_delivery_health the health
  reads; notify_render owns display.
- notify_card_notices owns notice renders; notify_card_maintenance owns
  task reminders, revocation, sweep and gc.
- notify_spool owns file publication and restore gates after committed issuance.
- notify_transport owns delivery grants and factual receipt settlement;
  notify_recovery owns human-confirmed operator recovery.
  Discord HTTP and the DB commit are never one transaction: attempts hold
  exclusive per-card send ownership until their factual result is settled
  (delivered/not_sent/unknown).
- 'unknown' is a first-class state: time alone never moves it back to
  undelivered; only a real receipt or an operator ops.card_resolve does.

The SQLite ledger stays the source of truth; this process (the runner)
is the only writer. The plugin reads published snapshots/spec files and
writes the protected cmd_int inbox.

Config (config.json):
  "notify": {
    "interactive": "slack" | "discord" | "lineworks" | "off",  # kill switch
    "route_epoch": 1,                        # bump on delivery change
    "operator": "<discord user id>",
    "card_thread": true,
    "card_thread_archive_min": 10080,
    "discord": {"profile": "...", "application_id": "...",
                "guild_id": "...", "channel_id": "..."}
  }
"""
from __future__ import annotations
from notify_card_state import (
    LIVE_RENDER as LIVE_RENDER,
    MAX_RESEND as MAX_RESEND,
    RESEAT_S as RESEAT_S,
    _REAL_FAILURE as _REAL_FAILURE,
    _WAIT_PROGRESS_SET as _WAIT_PROGRESS_SET,
    _cancel_open_renders as _cancel_open_renders,
    _cancel_render as _cancel_render,
    _parts_in_flight as _parts_in_flight,
    _reseat as _reseat,
    _restore_hold_active as _restore_hold_active,
    clear_snapshot_dirty as clear_snapshot_dirty,
    complete_intent as complete_intent,
    connection as connection,
    mark_snapshot_dirty as mark_snapshot_dirty,
    release_holds as release_holds,
    resend_exhausted as resend_exhausted,
    snapshot_dirty as snapshot_dirty,
    unsettled_attempt as unsettled_attempt
)
from notify_card_threads import (
    SIGNAL_SOURCE_HOLD_MAX_S as SIGNAL_SOURCE_HOLD_MAX_S,
    _bind_reply_thread as _bind_reply_thread,
    _bind_signal_thread as _bind_signal_thread,
    _clear_thread_hold as _clear_thread_hold,
    _hold_pending_for_thread as _hold_pending_for_thread,
    _move_signal as _move_signal,
    _never_sent,
    _signal_evidence_mid as _signal_evidence_mid,
    _signal_route_witness as _signal_route_witness,
    _signal_thread_route as _signal_thread_route,
    _source_thread_target as _source_thread_target,
    _thread_binding_creates as _thread_binding_creates,
    _thread_root as _thread_root,
    reply_thread_matches as reply_thread_matches,
    reply_thread_target as reply_thread_target,
    signal_thread_target as signal_thread_target,
    urgent_thread_target as urgent_thread_target,
    wake_ready_reply_holds as wake_ready_reply_holds
)
from notify_card_renders import (
    LINEWORKS_SUMMARY_WAIT_S as LINEWORKS_SUMMARY_WAIT_S,
    MAX_BUTTONS as MAX_BUTTONS,
    MAX_COMPONENTS as MAX_COMPONENTS,
    MAX_POST_ACTIONS as MAX_POST_ACTIONS,
    MAX_ROWS as MAX_ROWS,
    _action_rows as _action_rows,
    _build_spec as _build_spec,
    _digest_thread_name as _digest_thread_name,
    _generation_drift as _generation_drift,
    _manual_attachment_hold_ready as _manual_attachment_hold_ready,
    _persist_render as _persist_render,
    _post_action_targets as _post_action_targets,
    _post_actions as _post_actions,
    _presentation_fp as _presentation_fp,
    _ready_intent_ids as _ready_intent_ids,
    _render_gates as _render_gates,
    _render_needed as _render_needed,
    _render_op as _render_op,
    _stamp_enabled as _stamp_enabled,
    _stamp_target as _stamp_target,
    _thread_name as _thread_name,
    issue_render as issue_render
)
import initial_import_state
import notify_scope
import notify_spool
import notify_history

import json
import time

from extraction_predicates import HOLD_PROGRESS_SET
from mcs_util import canonical, payload_hash, positive
from mcs_util import loads_dict, valid_hash
from notify_render import card_content as card_content, content_fingerprint as content_fingerprint, live_notification_rows
from notify_card_identity import REPLY_LAYOUTS, anchor_keys, reply_layout, reply_source, own_post as own_post

import notify_parts
from notify_card_notices import _close_notice as _close_notice, _dispatch_notice, _dispatch_urgent_notice, _notice_renders as _notice_renders, _notice_spec as _notice_spec, _notice_unsent as _notice_unsent, _persist_notice_render as _persist_notice_render
from notify_card_maintenance import REMINDER_LIMIT as REMINDER_LIMIT, gc as gc, revoke_card as revoke_card, sweep as sweep, task_reminder_stale as task_reminder_stale, task_reminders as task_reminders

_REPLY_LAYOUT_SQL = ",".join(str(layout) for layout in sorted(REPLY_LAYOUTS))


# outbox kinds that become interactive cards when notify.interactive is
# on; everything else (ops alerts, semantic notices) stays legacy text.
# kinds delivered as one card-less ``op=notice`` render (no card row,
# manifest, tokens or thread) — see _dispatch_notice
NOTICE_KINDS = frozenset({"daily_digest"})


DISPATCH_GROUP_LIMIT = 10  # the ordinary flush window, without a new configuration knob


# Card face layout stamped at creation: existing cards keep layout 1/2 (no
# fingerprint change, no mass re-render / LINE WORKS re-post); cards
# created from now on use the current one (owner decision 2026-10-08).
# Layout 4 introduced reply cards (notify.reply_cards): the root card shows
# the root post only and each later reply gets its own card in the root's
# thread. Layout 5 retains that format and adds initial-history summaries.
# Layout 6 (notify_card_identity.ACTION_FIRST_LAYOUT) retains that format, leads
# each post summary with 📌 依頼 and shows the card state as the heading icon.
# Layout 7 brings the layout-6 face to every card that is not a reply-card
# thread (they were layout 3) and quiets LINE WORKS stamp-only reposts;
# notify_card_identity.reply_layout tells the two families apart.
# Layouts 8 and 9 retain the faces of 6 and 7 and word each post's summary
# in tiers (notify_card_identity.TIERED_LAYOUT).
# Layouts 10 and 11 keep those faces and part the confirmed output from what
# remains to check in the original (notify_card_identity.SUMMARY_CLARITY_LAYOUT).
# CARD_LAYOUT is the newest layout this code can write; rollback checks the
# stored layout on the DB selected by the updater's schema/backup contract.
CARD_LAYOUT = 11
REPLY_LAYOUT = 10             # reply-card threads and patient history
FACE_LAYOUT = 11              # every card that is not a reply-card thread


# ---------- cards / renders ----------


def _find_signal_card(db, pid, keys, scope):
    """A member key of an existing signal card resolves to that card —
    a fresh card_key must never fork a second card for the same unit."""
    keyset = set(keys)
    for r in db.execute(
            "SELECT * FROM notification_cards "
            "WHERE kind='signal' AND project_id=? AND delivery_state!='revoked'",
            (pid,)).fetchall():
        if r["transport"] != scope.get("transport", "discord"):
            continue
        if r["transport"] in ("slack", "lineworks") and not notify_scope.scope_matches(r, scope):
            continue
        if keyset & set(anchor_keys(r)):
            return r["card_id"]
    return None


def _card_for(db, target, scope, now, *, force_scoped_key=False) -> int:
    if target["kind"] == "signal":
        found = _find_signal_card(db, target["project_id"],
                                  target["anchor"]["signal_keys"], scope)
        if found is not None:
            # widen the anchor if this intent adds member keys
            row = db.execute("SELECT kind,anchor_key FROM notification_cards "
                             "WHERE card_id=?", (found,)).fetchone()
            prior_keys = anchor_keys(row)
            merged = list(dict.fromkeys(
                prior_keys + target["anchor"]["signal_keys"]))
            if merged != prior_keys:
                db.execute("UPDATE notification_cards SET anchor_key=?,"
                           "updated_at=? WHERE card_id=?",
                           (json.dumps({"signal_keys": merged},
                                       ensure_ascii=False), now, found))
            return found
    key = _scoped_card_key(target["card_key"], scope, force=force_scoped_key)
    row = db.execute("SELECT card_id,project_id,delivery_state,route_id,"
                     "profile,application_id,guild_id,channel_id,team_id "
                     "FROM notification_cards WHERE card_key=?",
                     (key,)).fetchone()
    if row is not None and row["delivery_state"] == "revoked" and not (
            positive(row["project_id"]) and db.execute(
                "SELECT 1 FROM patients WHERE project_id=? "
                "AND is_archived=1", (row["project_id"],)).fetchone()):
        # a revocation stands only until a new intent arrives for a
        # reactivated unit: retire the revoked card's key and mint a
        # fresh card, which is never revoked and renders a new post
        db.execute("UPDATE notification_cards SET card_key=card_key"
                   "||'|revoked:'||card_id WHERE card_id=?",
                   (row["card_id"],))
        row = None
    if row is not None:
        wanted_route = target.get("route_id", "default")
        # A route renamed with its destination unchanged reuses the card (the key
        # is scope-hashed); re-bind it to the live route id so renders can resolve it.
        # Rows at a different destination keep their own route — an unscoped legacy
        # key can collide across destinations, and rebinding those would misroute.
        if row["route_id"] != wanted_route and scope is not None and all(
                row[field] == scope.get(field) for field in
                ("profile", "application_id", "guild_id", "channel_id", "team_id")
                if scope.get(field) is not None):
            db.execute("UPDATE notification_cards SET route_id=?,updated_at=? WHERE card_id=?",
                       (wanted_route, now, row["card_id"]))
        return row["card_id"]
    cur = db.execute(
        """INSERT INTO notification_cards(
             card_key,kind,project_id,root_message_id,anchor_key,
             profile,application_id,guild_id,channel_id,
             transport,team_id,
             ui_state,created_at,updated_at,layout,route_id)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (key, target["kind"], target.get("project_id"),
         target.get("root_message_id"),
         json.dumps(target["anchor"], ensure_ascii=False,
                    sort_keys=True),
         scope.get("profile"), scope.get("application_id"),
         scope.get("guild_id"), scope.get("channel_id"),
         scope.get("transport", "discord"), scope.get("team_id"),
         "{}", now, now,
         min(CARD_LAYOUT, REPLY_LAYOUT if target.get("reply_layout") or target["kind"] == "patient_history"
             else FACE_LAYOUT), target.get("route_id", "default")))
    return cur.lastrowid


def _scoped_card_key(key, scope, *, force=False):
    # Multi-scope fan-out (assignment routing) needs distinct keys on every transport;
    # the legacy single-scope discord key stays byte-identical without force.
    if force or scope.get("transport") in ("slack", "lineworks"):
        transport = scope.get("transport", "discord")
        version = notify_scope.TRANSPORT_VERSIONS.get(transport, 1)
        key = f"v{version}|{transport}|{payload_hash(scope)}|{key.removeprefix('v1|')}"
    return key


# LINE WORKS has no native thread to hold a reply card; it keeps collecting
REPLY_CARD_TRANSPORTS = ("slack", "discord")
# on unless notify.reply_cards is false (owner decision 2026-10-23)
REPLY_CARDS_DEFAULT = True


def reply_cards_on(cfg) -> bool:
    """Keep Slack replies in root threads; Discord follows the configured switches."""
    transport = notify_scope.active_transport(cfg)
    return (transport == "slack" or (transport in REPLY_CARD_TRANSPORTS
            and notify_scope.notify_cfg(cfg).get("reply_cards", REPLY_CARDS_DEFAULT) is True
            and notify_scope.notify_cfg(cfg).get("card_thread") is True))


def _split_reply_targets(db, targets, scope, cfg):
    """Give each later reply of a layout-4 root its own card in the root's thread.

    Slack roots use reply cards even for old layouts. Discord retains its
    stored-layout behavior. The root target keeps the whole coverage for
    intent completion and the root-thread attachment route."""
    if notify_scope.active_transport(cfg) not in REPLY_CARD_TRANSPORTS:
        return targets
    on = reply_cards_on(cfg)
    out = []
    for target in targets:
        if target.get("kind") != "thread" or "|reply:" in target["card_key"]                 or isinstance(target.get("anchor"), dict) and target["anchor"].get("batch_message_ids"):
            out.append(target)
            continue
        row = db.execute("SELECT layout FROM notification_cards WHERE card_key=?",
                         (_scoped_card_key(target["card_key"], scope),)).fetchone()
        # the stored layout decides an existing root (a layout-4 root shows no
        # replies itself, even after the switch is turned off); the switch
        # only decides whether a new root is created as layout 4
        if scope.get("transport") != "slack" and (not reply_layout(row["layout"]) if row is not None else not on):
            out.append(target)
            continue
        root = target["root_message_id"]
        out.append({**target, "reply_layout": True})
        for mid in target["coverage"]:
            if mid != root:
                out.append({"card_key": f"{target['card_key']}|reply:{mid}",
                            "kind": "thread", "project_id": target["project_id"],
                            "root_message_id": root, "coverage": [mid],
                            "anchor": {"root": root, "source": mid},
                            "reply_layout": True})
    return out


# ---------- dispatch (intent -> cards -> renders) ----------

def _resolve_targets(db, ev, payload, *, cfg=None) -> list:
    """Frozen intent -> [(card_key, coverage, anchor)] fan-out."""
    kind = ev["kind"]
    if kind == "attachment_followup":
        aid, mid = payload.get("attachment_id"), payload.get("message_id")
        if not positive(aid) or not positive(mid) or not positive(ev["project_id"]):
            return []
        rows = db.execute(
            """SELECT DISTINCT c.card_id,a.sha256,c.thread_state FROM attachments a
               JOIN messages m ON m.message_id=a.message_id
               JOIN notification_intent_cards ic ON ic.state='delivered'
               JOIN notification_intent_batches b ON b.event_id=ic.event_id
               JOIN notify_outbox o ON o.event_id=ic.event_id
               JOIN notification_cards c ON c.card_id=ic.card_id
               WHERE a.attachment_id=? AND m.message_id=? AND m.project_id=?
                 AND a.state='downloaded' AND a.local_path IS NOT NULL
                 AND m.body_state IS NOT 'deleted' AND c.project_id=m.project_id
                 AND NOT EXISTS(SELECT 1 FROM patients patient
                     WHERE patient.project_id=m.project_id AND patient.is_archived=1)
                 AND c.kind='thread'
                 -- reply-card layouts: notify_card_identity.REPLY_LAYOUTS
                 AND NOT (c.layout IN (@REPLY_LAYOUTS@) AND m.message_id<>c.root_message_id
                          AND (NOT json_valid(c.anchor_key)
                               OR json_extract(c.anchor_key,'$.source') IS NULL))
                 AND c.delivery_state IN ('delivered','update_failed')
                 AND c.message_id IS NOT NULL
                 AND ((c.thread_state='created' AND c.thread_id IS NOT NULL)
                   OR (c.thread_state='failed' AND EXISTS(
                     SELECT 1 FROM notification_render_parts t
                     WHERE t.delivery_id=ic.delivery_id AND t.kind='thread'
                       AND t.state='not_sent' AND t.remote_id IS NULL)
                     AND NOT EXISTS(SELECT 1 FROM notification_render_parts p
                       WHERE p.attachment_id=a.attachment_id
                         AND p.kind='attachment_part'
                         AND (p.state NOT IN ('held','not_sent')
                              OR p.remote_id IS NOT NULL))))
                 AND o.kind='new_messages' AND o.state='accepted'
                 AND EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(b.frozen_payload)
                     THEN b.frozen_payload ELSE '{}' END,'$.message_ids') x
                     WHERE x.type='integer' AND x.value=m.message_id)
                 AND EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(ic.coverage)
                     THEN ic.coverage ELSE '[]' END) x
                     WHERE x.type='integer' AND x.value=m.message_id)
               ORDER BY c.card_id""".replace("@REPLY_LAYOUTS@", _REPLY_LAYOUT_SQL),
            (aid, mid, ev["project_id"])).fetchall()
        return [{"card_id": r["card_id"], "coverage": [mid],
                 "attachment_sha256": r["sha256"],
                 "text_fallback": r["thread_state"] == "failed"} for r in rows
                if valid_hash(r["sha256"])]
    if kind == "new_messages":
        ids = sorted({m for m in (payload.get("message_ids") or [])
                      if positive(m)})
        pid = ev["project_id"]
        is_batch = payload.get("_patient_batch") is True
        rows = db.execute("SELECT message_id,project_id FROM messages WHERE message_id IN "
                          "(SELECT value FROM json_each(?)) AND (? IS NULL OR project_id=?) "
                          "ORDER BY message_id", (json.dumps(ids), None if is_batch else pid,
                                                  None if is_batch else pid))
        rows = list(live_notification_rows(db, None if is_batch else pid, rows))
        if payload.get("_patient_batch") is True:
            rows = [row for row in rows if positive(row["project_id"])]
            if not rows:
                return []
            pid = rows[0]["project_id"]
            coverage = sorted(row["message_id"] for row in rows)
            root_mid = _thread_root(db, coverage[0], pid)
            group = payload.get("group")
            if isinstance(group, list) and len(group) == 2 and group[0] in ("facility", "unit"):
                card_key = f"v1|{group[0]}-batch|{group[1]}|{ev['event_id']}"
            else:
                card_key = f"v1|patient-batch|{pid}|{ev['event_id']}"
            by_project = {}
            for row in rows:
                by_project.setdefault(row["project_id"], []).append(row["message_id"])
            anchor = {"root": root_mid, "batch_message_ids": coverage,
                      "batch_groups": {str(gpid): sorted(mids)
                                       for gpid, mids in sorted(by_project.items())}}
            return [{"card_key": card_key,
                     "kind": "thread", "project_id": pid,
                     "root_message_id": root_mid,
                     "coverage": coverage,
                     "anchor": anchor}]
        roots = {}
        for row in rows:
            mid, project_id = row["message_id"], row["project_id"]
            if positive(project_id):
                roots.setdefault((project_id, _thread_root(db, mid, project_id)), []).append(mid)
        out = []
        for (pid, root_mid), mids in roots.items():
            out.append({"card_key": f"v1|thread|{pid}|{root_mid}",
                        "kind": "thread", "project_id": pid,
                        "root_message_id": root_mid,
                        "coverage": sorted(mids),
                        "anchor": {"root": root_mid}})
        return out
    if kind == "signal":
        if payload.get("digest") is True:
            keys = [k for k in (payload.get("signal_keys") or [])
                    if type(k) is str and k]
            if not keys:
                return []
            return [{"card_key": f"v1|digest|{ev['event_id']}",
                     "kind": "digest", "project_id": None,
                     "coverage": keys,
                     "anchor": {"signal_keys": keys}}]
        keys = [k for k in (payload.get("signal_keys") or [])
                if type(k) is str and k]
        skey = payload.get("signal_key")
        if not keys and type(skey) is str and skey:
            keys = [skey]
        if not keys or not positive(payload.get("project_id")):
            return []
        pid = payload["project_id"]
        if ev["project_id"] is not None and ev["project_id"] != pid:
            return []
        return [{"card_key": f"v1|signal|{pid}|{keys[0]}",
                 "kind": "signal", "project_id": pid,
                 "coverage": keys, "anchor": {"signal_keys": keys}}]
    return []


def _link_intent_card(db, event_id, target, scope, now, *, force_scoped_key=False):
    cid = (target["card_id"] if "card_id" in target
           else _card_for(db, target, scope, now, force_scoped_key=force_scoped_key))
    db.execute(
        "INSERT OR IGNORE INTO notification_intent_cards("
        "event_id,card_id,coverage) VALUES(?,?,?)",
        (event_id, cid,
         json.dumps(target["coverage"],
                    ensure_ascii=False)))
    # still archived: a revoked card can never deliver this
    # coverage — suppress it so the intent can complete
    db.execute(
        "UPDATE notification_intent_cards SET state='suppressed' "
        "WHERE event_id=? AND card_id=? AND state='pending' "
        "AND EXISTS(SELECT 1 FROM notification_cards c WHERE "
        "c.card_id=? AND c.delivery_state='revoked')",
        (event_id, cid, cid))
    return cid


def _reroute_unsent_history_threads(db, event, scope, cfg, now, specs):
    """Replace a sealed thread whose historical parent never reached the wire."""
    if event["state"] != "pending" or not scope:
        return
    transport = scope.get("transport") or notify_scope.active_transport(cfg)
    if transport not in ("slack", "discord", "lineworks"):
        return
    event_id = event["event_id"]
    families = {}
    for row in db.execute(
            "SELECT c.*,i.coverage,i.state AS intent_state,i.delivery_id "
            "FROM notification_intent_cards i JOIN notification_cards c USING(card_id) "
            "WHERE i.event_id=? AND c.kind='thread'", (event_id,)):
        families.setdefault((row["project_id"], row["root_message_id"]), []).append(row)
    for (pid, root), family in families.items():
        if not initial_import_state.quiet_notification_ids(db, pid, [root]):
            continue
        if db.execute("SELECT 1 FROM patients WHERE project_id=? AND is_archived=1", (pid,)).fetchone():
            continue
        if any(card["intent_state"] != "pending" or card["delivery_state"] != "pending"
               or card["message_id"] or card["thread_id"] or not notify_scope.scope_matches(card, scope)
               or _restore_hold_active(db, card_id=card["card_id"], delivery_id=card["delivery_id"])
               or not _never_sent(db, card["card_id"]) for card in family):
            continue
        parent = next((card for card in family if not reply_source(card)), None)
        if parent is None:
            continue
        # The original root link covers every member, including any split replies.
        targets = _resolve_targets(db, {"kind": "new_messages", "project_id": pid},
                                   {"message_ids": json.loads(parent["coverage"])}, cfg=cfg)
        _clear_thread_hold(db, "event_id=?", event_id)
        card_ids = [_link_intent_card(db, event_id, target, scope, now)
                    for target in _split_reply_targets(db, targets, scope, cfg)]
        for card in family:
            cid = card["card_id"]
            db.execute("UPDATE notification_intent_cards SET state='suppressed' "
                       "WHERE event_id=? AND card_id=?", (event_id, cid))
            # Other frozen events sharing the root still need their own coverage to reroute.
            if not db.execute("SELECT 1 FROM notification_intent_cards WHERE card_id=? "
                              "AND state='pending' LIMIT 1", (cid,)).fetchone():
                revoke_card(db, cid, now)
        for cid in card_ids:
            issue_render(db, cid, cfg, now, specs)


def _dispatch_connection(ledger):
    db = connection(ledger)
    if db.in_transaction:
        raise ValueError("notification_dispatch_transaction_active")
    return db


def dispatch_intent(ledger, ev, cfg, now=None) -> dict:
    """Freeze an interactive intent: sealed batch -> card fan-out ->
    immutable render -> atomic spec publication. Idempotent re-entry on
    a sealed intent repairs missing spec files and re-checks completion."""
    db = _dispatch_connection(ledger)
    now = time.time() if now is None else now
    if ev["kind"] == "urgent_notice":
        return _dispatch_urgent_notice(ledger, ev, cfg, now)
    if ev["kind"] in NOTICE_KINDS:
        return _dispatch_notice(ledger, ev, cfg, now)
    root = notify_spool.data_root(ledger)
    dirs = notify_spool.notify_dirs(root)
    notify_spool.ensure_dirs(root)
    specs = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        outcome = _dispatch_intent_tx(ledger, ev, cfg, now, specs)
    notify_spool.publish_specs(db, dirs, specs, now)
    return outcome



def _event_routes(db, cfg, row, frozen):
    """Canonical routes this intent fans out to: the assignee's route plus the shared
    copy the assignment config keeps (#546); the plain default route otherwise."""
    import notify_assignment
    default = notify_scope.default_route(cfg)
    group = frozen.get("group") if isinstance(frozen, dict) else None
    facility_batch = isinstance(group, list) and len(group) == 2 and group[0] in ("facility", "unit")
    if row["kind"] != "new_messages" or not isinstance(frozen, dict) \
            or not positive(row["project_id"]) or notify_assignment.settings(cfg) is None:
        return [default] if default is not None else []
    if facility_batch:
        # A facility batch is shared-route delivery; the duty window still applies,
        # since the on-call staff cover every patient of the office during their shift.
        routes = [default] if default is not None else []
        for route_id in notify_assignment.shared_batch_audience_route_ids(cfg) or []:
            if route_id == "default":
                continue
            route = notify_scope.route_by_id(cfg, route_id)
            if route is not None and notify_scope.route_scope(route) is not None \
                    and all(notify_scope.route_scope(route) != notify_scope.route_scope(seen)
                            for seen in routes):
                routes.append(route)
        return routes
    import notify_levels
    ids = [m for m in (frozen.get("message_ids") or []) if positive(m)]
    always_pass = not ids or any(
        notify_levels.must_deliver_immediately(db, mid, cfg) for mid in ids)
    routes = []
    for route in notify_assignment.routes_for_event(cfg, row["project_id"], always_pass=always_pass):
        if notify_scope.route_scope(route) is not None and route not in routes:
            routes.append(route)
    return routes or ([default] if default is not None else [])

def _dispatch_intent_tx(ledger, ev, cfg, now, specs) -> dict:
    """Freeze one ordinary intent in the caller's write transaction."""
    spec_start = len(specs)
    db = connection(ledger)
    scope = notify_scope.delivery_scope(cfg)
    epoch = notify_scope.route_epoch(cfg)
    outcome = {"dispatched": False, "cards": 0}
    event_id = ev["event_id"]
    row = db.execute(
        "SELECT event_id,kind,project_id,payload,state,route "
        "FROM notify_outbox WHERE event_id=?", (event_id,)).fetchone()
    if row is None or row["route"] != "interactive" \
            or row["state"] not in ("pending", "failed"):
        return {"skipped": True}
    batch = db.execute(
        "SELECT * FROM notification_intent_batches "
        "WHERE event_id=?", (event_id,)).fetchone()
    if row["kind"] == "patient_history":
        # Older versions queued these even after a summary had been delivered.
        # A granted or unknown send stays bound until its factual receipt arrives.
        pending = db.execute(
            "SELECT i.card_id,i.delivery_id,r.state,r.op FROM notification_intent_cards i "
            "LEFT JOIN notification_renders r USING(delivery_id) WHERE i.event_id=? AND i.state='pending'",
            (event_id,)).fetchall()
        for item in pending:
            if (item["state"] in ("sending", "unknown", "delivered") or unsettled_attempt(db, item["card_id"])
                    or _restore_hold_active(db, card_id=item["card_id"], delivery_id=item["delivery_id"])):
                _reseat(db, event_id, now, "intent_cards_unsettled")
                return {"skipped": True}
        for item in pending:
            if item["state"] in ("queued", "held") and item["op"] != "revoke":
                _cancel_render(db, item["delivery_id"], now)
        db.execute("UPDATE notification_intent_cards SET state='suppressed' "
                   "WHERE event_id=? AND state='pending'", (event_id,))
        settled = complete_intent(db, event_id, now)
        if settled is None:
            db.execute("UPDATE notify_outbox SET state='suppressed',next_try=NULL,updated_at=? WHERE event_id=?",
                       (now, event_id))
        mark_snapshot_dirty(db)
        return {"suppressed": settled != "accepted"}
    if row["kind"] == "signal" and not notify_scope.signals_notify(cfg):
        if batch is None:
            db.execute(
                "UPDATE notify_outbox SET state='suppressed',"
                "next_try=NULL,updated_at=? WHERE event_id=?",
                (now, event_id))
            mark_snapshot_dirty(db)
            return {"suppressed": True}
        # sealed with signals off: re-examine hourly, never every
        # flush — a due-forever intent would starve outbox_due slots
        _reseat(db, event_id, now, "signals_off_sealed")
        return {"skipped": True}
    if batch is None and row["kind"] == "signal" and not notify_scope.interactive_enabled(cfg):
        # kill switch off: never seal onto the discord fallback; wait unsealed
        # (no attempt used) until a real transport is configured again
        _reseat(db, event_id, now, "signals_interactive_off")
        return {"skipped": True}
    if batch is not None:
        if notify_scope.interactive_enabled(cfg) and batch["transport"] != notify_scope.active_transport(cfg):
            return {"error": "transport_mismatch"}
        # off: notify_scope.active_transport() falls back to discord, so the
        # stored scope can't match — fall through to reseat instead
        if notify_scope.interactive_enabled(cfg) \
                and batch["transport"] in ("slack", "lineworks"):
            valid = {canonical(notify_scope.route_scope(route)).decode()
                     for route in notify_scope.routes(cfg)
                     if notify_scope.route_scope(route) is not None}
            valid.add(canonical(scope).decode())
            if batch["scope_json"] not in valid:
                return {"error": "scope_mismatch"}
        # A held signal resumes after its original source thread becomes
        # deliverable; no fresh event or new patient room is necessary.
        if row["kind"] == "signal":
            for pending in db.execute("SELECT card_id FROM notification_intent_cards WHERE event_id=? AND state='pending'", (event_id,)).fetchall():
                issue_render(db, pending[0], cfg, now, specs)
            outcome["dispatched"] = len(specs) > spec_start
        elif row["kind"] == "new_messages":
            _reroute_unsent_history_threads(db, row, scope, cfg, now, specs)
            # Initial root and replies share one intent. A root receipt
            # can leave a reply without any render; resume only those
            # unbound replies when the already sealed event re-enters.
            for pending in db.execute(
                    "SELECT card_id FROM notification_intent_cards WHERE event_id=? "
                    "AND state='pending' AND delivery_id IS NULL", (event_id,)).fetchall():
                card = notify_scope.card_row(db, pending[0])
                if card is not None and reply_source(card):
                    issue_render(db, pending[0], cfg, now, specs)
            outcome["dispatched"] = len(specs) > spec_start
        elif row["kind"] == "attachment_followup":
            # Retry only unbound work after existing attempts/parts settle.
            # A bound held/unknown plan remains owned by its receipt path.
            if not notify_parts.late_attachment_thread(cfg):
                return {"error": "attachment_thread_unavailable"}
            for pending in db.execute(
                    "SELECT card_id FROM notification_intent_cards WHERE event_id=? "
                    "AND state='pending' AND delivery_id IS NULL", (event_id,)).fetchall():
                card = notify_scope.card_row(db, pending[0])
                if card is None or card["delivery_state"] == "revoked" \
                        or card["thread_state"] != "created" or not card["thread_id"]:
                    return {"error": "attachment_thread_unavailable"}
                import notify_assignment
                if not notify_assignment.card_may_update(cfg, card):
                    continue   # a frozen card binds no intent; the file waits for the resumed card
                issue_render(db, pending[0], cfg, now, specs, force=True)
            outcome["dispatched"] = len(specs) > spec_start
        # sealed already — a flush re-entry repairs + completes
        if complete_intent(db, event_id, now) is None:
            _reseat(db, event_id, now, "intent_cards_unsettled")
        specs.extend(
            json.loads(r["spec_json"])
            for r in db.execute(
                """SELECT r.spec_json, r.delivery_id
                       FROM notification_renders r
                       JOIN notification_intent_cards ic
                         ON ic.delivery_id = r.delivery_id
                       WHERE ic.event_id=? AND r.state='queued'
                         AND (r.spec_published=0 OR r.spec_json IS NULL)""",
                (event_id,)).fetchall()
            if r["spec_json"])
        outcome["resealed"] = True
    else:
        if scope is None:
            return {"error": "delivery_scope_missing"}
        try:
            frozen = json.loads(row["payload"])
        except (json.JSONDecodeError, TypeError):
            frozen = None
        if not isinstance(frozen, dict):
            db.execute(
                "UPDATE notify_outbox SET state='failed',"
                f"next_try=NULL,{HOLD_PROGRESS_SET},updated_at=? "
                "WHERE event_id=?",
                ("payload_invalid", now, event_id))
            return {"error": "payload_invalid"}
        import notify_batch
        frozen, fully_batched = notify_batch.apply(ledger, db, row, frozen, cfg, now)
        if fully_batched:
            mark_snapshot_dirty(db)
            return {"batched": True}
        targets = _resolve_targets(db, row, frozen, cfg=cfg)
        if row["kind"] == "new_messages":
            targets = _split_reply_targets(db, targets, scope, cfg)
        routes = _event_routes(db, cfg, row, frozen)
        if not routes:
            return {"error": "delivery_scope_missing"}
        scope = notify_scope.route_scope(routes[0])
        if row["kind"] == "attachment_followup":
            if positive(frozen.get("message_id")) and initial_import_state.quiet_notification_ids(
                    db, row["project_id"], [frozen["message_id"]]):
                db.execute("UPDATE notify_outbox SET state='suppressed',next_try=NULL,updated_at=? WHERE event_id=?",
                           (now, event_id))
                return {"suppressed": True}
            if not notify_parts.late_attachment_thread(cfg):
                return {"error": "attachment_thread_unavailable"}
            # The original post may have been fanned out to several route copies.
            # The followup stays single-target (one attachment plan per event): the
            # shared-route copy when there is one, else the first live configured copy.
            valid_scopes = [notify_scope.route_scope(route) for route in notify_scope.routes(cfg)]
            targets = [target for target in targets
                       if any(notify_scope.scope_matches(notify_scope.card_row(db, target["card_id"]), valid)
                              for valid in valid_scopes if valid is not None)]
            default_scope = notify_scope.delivery_scope(cfg)

            def _pick(candidates):
                shared = [target for target in candidates
                          if default_scope is not None
                          and notify_scope.scope_matches(notify_scope.card_row(db, target["card_id"]),
                                                         default_scope)]
                return (shared or candidates)[:1]

            # Assignment may have changed since the original post: copies on a
            # route that is no longer in the audience (a previous assignee) must
            # not receive the attachment. Re-resolve the audience for this post.
            import notify_assignment
            stg = notify_assignment.settings(cfg)
            if stg is not None and positive(row["project_id"]):
                import notify_levels
                mid = frozen.get("message_id")
                always = positive(mid) and notify_levels.must_deliver_immediately(db, mid, cfg)
                allowed = {route["route_id"]
                           for route in notify_assignment.routes_for_event(cfg, row["project_id"],
                                                                           always_pass=bool(always))}
                targets = [target for target in targets
                           if notify_scope.card_row(db, target["card_id"]) is not None
                           and notify_scope.card_row(db, target["card_id"])["route_id"] in allowed]
                if not targets:
                    return {"error": "attachment_thread_unavailable"}
            # A copy with a working thread wins over the shared copy whose thread
            # creation failed; the attachment follows wherever it can actually land.
            created = [target for target in targets if not target["text_fallback"]]
            targets = _pick(created) if created else _pick(targets)
            if len(targets) != 1:
                return {"error": "attachment_thread_unavailable"}
            if targets[0]["text_fallback"]:
                return {"error": "attachment_thread_unavailable", "text_fallback": True}
            frozen = {**frozen, "attachment_sha256": targets[0]["attachment_sha256"]}
        db.execute(
            "INSERT INTO notification_intent_batches("
            "event_id,frozen_payload,payload_hash,route_epoch,sealed_at,"
            "transport,scope_json) VALUES(?,?,?,?,?,?,?)",
            (event_id, canonical(frozen).decode(),
             payload_hash(frozen), epoch, now, notify_scope.active_transport(cfg),
             canonical(scope).decode() if notify_scope.active_transport(cfg) in ("slack", "lineworks") else None))
        card_ids = []
        covered = set()
        default_scope = notify_scope.delivery_scope(cfg)
        if row["kind"] == "attachment_followup":
            # Pre-bound existing cards: link each once, in whichever route it already lives.
            fanout = [(routes[0], scope)]
        else:
            fanout = [(route, notify_scope.route_scope(route)) for route in routes]
        for route, fan_scope in fanout:
            for target in targets:
                keyed = {**target, "route_id": route["route_id"]}
                card_ids.append(_link_intent_card(db, event_id, keyed, fan_scope, now,
                                                  force_scoped_key=fan_scope != default_scope))
                covered.update(target["coverage"])
        if card_ids:
            for cid in card_ids:
                issue_render(db, cid, cfg, now, specs,
                              force=row["kind"] == "attachment_followup")
            if row["kind"] == "new_messages":
                from notify_urgent import capture_initial
                capture_initial(ledger, cfg, {
                    "event_id": event_id, "kind": row["kind"],
                    "project_id": row["project_id"],
                    "payload": json.dumps({**frozen, "message_ids": sorted(covered)}),
                }, now=now)
            _reseat(db, event_id, now, "intent_cards_issued")
            outcome.update(dispatched=True, cards=len(card_ids))
        else:
            # nothing deliverable — suppress like a stale text send
            db.execute(
                "UPDATE notify_outbox SET state='suppressed',"
                "next_try=NULL,updated_at=? WHERE event_id=?",
                (now, event_id))
            outcome["suppressed"] = True
        complete_intent(db, event_id, now)
    mark_snapshot_dirty(db)
    return outcome


def dispatch_intents(ledger, events, cfg, now=None, *, deadline=None) -> list:
    """Commit up to one flush window of ordinary intents before publishing their specs."""
    if len(events) > DISPATCH_GROUP_LIMIT or any(
            ev["kind"] != "new_messages" or ev["route"] != "interactive" for ev in events):
        raise ValueError("notification_dispatch_group_invalid")
    if not events:
        return []
    db = _dispatch_connection(ledger)
    root = notify_spool.data_root(ledger)
    dirs = notify_spool.notify_dirs(root)
    notify_spool.ensure_dirs(root)
    specs, outcomes = [], []
    now = time.time() if now is None else now
    with db:
        db.execute("BEGIN IMMEDIATE")
        for ev in events:
            if deadline is not None and time.monotonic() >= deadline:
                outcomes.append({"deadline": True})
                continue
            row = db.execute("SELECT * FROM notify_outbox WHERE event_id=?", (ev["event_id"],)).fetchone()
            if row is None or row["kind"] != "new_messages" or row["route"] != "interactive" \
                    or row["state"] not in ("pending", "failed"):
                outcomes.append({"skipped": True})
                continue
            try:
                ev_payload = json.loads(row["payload"] or "{}")
            except (ValueError, TypeError):
                ev_payload = {}
            groups = ev_payload.get("groups") if isinstance(ev_payload, dict) else None
            if isinstance(groups, dict) and groups and ev_payload.get("_patient_batch") is True:
                live = {pid_s: ids for pid_s, ids in groups.items()
                        if not (pid_s.isdigit() and ledger.is_archived(int(pid_s)))}
                if not live:
                    db.execute("UPDATE notify_outbox SET state='suppressed',next_try=NULL,updated_at=?"
                               " WHERE event_id=?", (now, row["event_id"]))
                    outcomes.append({"archived": dict(row)})
                    continue
                if len(live) != len(groups):
                    remaining = sorted({m for ids in live.values() for m in ids})
                    ev_payload = {**ev_payload, "message_ids": remaining,
                                  "groups": {pid_s: sorted(ids) for pid_s, ids in sorted(live.items())}}
                    db.execute("UPDATE notify_outbox SET payload=?,updated_at=? WHERE event_id=?",
                               (json.dumps(ev_payload, ensure_ascii=False), now, row["event_id"]))
            elif row["project_id"] and ledger.is_archived(row["project_id"]):
                outcomes.append({"archived": dict(row)})
                continue
            if notify_spool.restore_pending(root) is not None:
                outcomes.append({"restore_pending": True})
                continue
            before = len(specs)
            db.execute("SAVEPOINT notification_dispatch_item")
            try:
                outcome = _dispatch_intent_tx(ledger, row, cfg, now, specs)
            except Exception as error:
                db.execute("ROLLBACK TO notification_dispatch_item")
                del specs[before:]
                outcomes.append(error)
            else:
                outcomes.append(outcome)
            finally:
                db.execute("RELEASE notification_dispatch_item")
    notify_spool.publish_specs(db, dirs, specs, now)
    return outcomes


def revert_to_text(ledger, event_id, now=None, *, expected=None) -> bool:
    """Kill-switch path: an UNSEALED interactive intent is provably
    unsent (no batch row, no card, no attempt), so converting its route
    to text can never double-deliver. A sealed intent is untouched."""
    now = time.time() if now is None else now
    db = connection(ledger)
    predicate = ""
    params = [now, event_id]
    if expected is not None:
        try:
            params.extend(expected[key] for key in ("state", "next_try", "attempts", "payload", "progress"))
        except (KeyError, IndexError, TypeError):
            return False
        predicate = " AND state IS ? AND next_try IS ? AND attempts IS ? AND payload IS ? AND progress IS ?"
    with db:
        cur = db.execute(
            """UPDATE notify_outbox SET route='text',updated_at=?
               WHERE event_id=? AND route='interactive' AND kind!='patient_history'
                 AND NOT EXISTS(SELECT 1 FROM notification_intent_batches b
                                WHERE b.event_id=notify_outbox.event_id)""" + predicate,
            params)
        return cur.rowcount == 1


# ---------- command-side apply ----------


def rerender_message_cards(ledger, cfg, project_id, message_id,
                           now=None) -> list:
    """Issue the next render of the live thread card holding a message
    (root or reply) — its footer shows a task/report that just landed.
    The drain's bounded sweep alone may not reach it among many cards."""
    if not positive(project_id) or not positive(message_id):
        return []
    db = connection(ledger)
    now = time.time() if now is None else now
    specs = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        root = _thread_root(db, message_id, project_id)
        membership = db.execute("SELECT content FROM message_metadata WHERE message_id=? AND source='capture'", (message_id,)).fetchone()
        role = ((loads_dict(membership[0]) or {}).get("_initial_import") or {}) if membership else {}
        if role.get("role") == "history":
            for history in db.execute("SELECT * FROM notification_cards WHERE kind='patient_history' AND project_id=? "
                    "AND delivery_state!='revoked'", (project_id,)).fetchall():
                notify_history.analysis_changed(db, history, cfg, now)
        for r in db.execute(
                "SELECT card_id FROM notification_cards WHERE kind='thread' "
                "AND project_id=? AND root_message_id=? "
                "AND delivery_state!='revoked'",
                (project_id, root)).fetchall():
            issue_render(db, r["card_id"], cfg, now, specs)
        if specs:
            mark_snapshot_dirty(db)
    notify_spool.publish_committed(ledger, db, specs, now)
    return [s["delivery_id"] for s in specs]


# ---------- sweep / GC / watchdog / health ----------



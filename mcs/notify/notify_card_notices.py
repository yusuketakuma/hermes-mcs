"""通知カードに付く短い告知（要約・緊急）の発行と取消を扱う。"""
from __future__ import annotations

from notify_card_state import LIVE_RENDER as LIVE_RENDER, MAX_RESEND as MAX_RESEND, RESEAT_S as RESEAT_S, _REAL_FAILURE as _REAL_FAILURE, _cancel_render as _cancel_render, _reseat as _reseat, connection as connection, mark_snapshot_dirty as mark_snapshot_dirty
from notify_card_threads import SIGNAL_SOURCE_HOLD_MAX_S as SIGNAL_SOURCE_HOLD_MAX_S, _clear_thread_hold as _clear_thread_hold, urgent_thread_target as urgent_thread_target
import notify_scope
import notify_sender
import notify_spool
import hashlib
import json
import secrets
import uuid
from mcs_queries import HOLD_PROGRESS_SET
from mcs_util import canonical, payload_hash
from notify_render import fit_parts, presenter
import notify_parts
import notify_part_chunks


def _notice_spec(event_id, parts, cfg, scope, rev, transport) -> dict:
    """A self-contained card-less notice: no buttons, tokens, manifest
    row or thread — only the sealed part plan (card, plus the LINE WORKS
    overflow body parts behind a thread part)."""
    correlation = secrets.token_hex(16)
    key = f"v1|notice|{event_id}"
    present = presenter(transport)
    if hasattr(present, "overflow"):
        parts = fit_parts(parts, present.CARD_LIMIT)
    body = {"containers": parts["containers"], "action_rows": [],
            "footer": [f for f in parts["footer"] if f.get("type") == "text"]
                      + [{"type": "meta", "correlation": correlation}]}
    main = next((c.get("text", "").split("\n")[-1] for c in parts["containers"]
                 if c.get("type") == "text"), "日次集計")
    body["preview_text"] = parts.get("preview_text") or " ".join(main.split())[:600] or "MCS 日次集計"
    spec = {
        "schema": f"mcs-card-render/v{notify_scope.TRANSPORT_VERSIONS[transport]}",
        "delivery_id": str(uuid.uuid4()),
        "logical_intent_id": key, "card_key": key, "op": "notice",
        "render_rev": rev, "source_generation": 0,
        "presentation_generation": 0, "ui_revision": 0,
        "delivery": {**scope, "intent_event_ids": [event_id],
                     "route_epoch": notify_scope.route_epoch(cfg),
                     "correlation": correlation},
        "parts": body}
    payload = canonical({k: body[k] for k in
                         ("containers", "footer", "action_rows", "preview_text")})
    manifest = [{"part_id": "card", "kind": "card", "index": 0,
                 "sha256": hashlib.sha256(payload).hexdigest(),
                 "bytes": len(payload)}]
    keyed = (present.overflow(body, notify_part_chunks.split_body_chunks)
             if hasattr(present, "overflow") else [])
    if keyed:
        manifest.append({"part_id": "thread", "kind": "thread", "index": 1,
                         "name": key, "sha256": notify_parts.text_sha256(key)})
        body["thread_body_parts"] = [c for _k, c in keyed]
        manifest += [{"part_id": f"body:{i + 1:04d}", "kind": "body_part",
                      "index": i + 2, "name": k, "sha256": notify_parts.text_sha256(c),
                      "bytes": len(c.encode("utf-8"))}
                     for i, (k, c) in enumerate(keyed)]
    body["manifest"] = manifest
    return spec


def _persist_notice_render(db, spec, event_id, now) -> bool:
    """Persist a sealed card-less notice and seed its parts in the borrowed transaction.

    The caller owns the transaction and publishes the spec after commit.
    """
    delivery = spec["delivery"]
    db.execute(
        """INSERT INTO notification_renders(
             delivery_id,card_id,op,render_rev,manifest_id,
             route_epoch,profile,application_id,guild_id,
             channel_id,transport,team_id,spec_json,payload_hash,
             correlation,state,parts_state,intent_event_id,
             created_at,updated_at)
           VALUES(?,NULL,'notice',?,NULL,?,?,?,?,?,?,?,?,?,?,
                  'queued','pending',?,?,?)""",
        (spec["delivery_id"], spec["render_rev"], delivery["route_epoch"],
         delivery.get("profile"), delivery.get("application_id"),
         delivery.get("guild_id"), delivery.get("channel_id"),
         delivery.get("transport", "discord"), delivery.get("team_id"),
         canonical(spec).decode(), payload_hash(spec), delivery["correlation"],
         event_id, now, now))
    notify_parts.seed_parts(db, spec, now)
    if any(not chunk.strip() for chunk in spec["parts"].get("thread_body_parts", [])):
        reason = "blank_part_unrepresentable"
        db.execute("UPDATE notification_renders SET state='held',parts_state='held' "
                   "WHERE delivery_id=?", (spec["delivery_id"],))
        db.execute("UPDATE notification_render_parts SET state='held',error_code=? "
                   "WHERE delivery_id=?", (reason, spec["delivery_id"]))
        db.execute("UPDATE notify_outbox SET state='failed',next_try=NULL,"
                   + HOLD_PROGRESS_SET + ",updated_at=? WHERE event_id=?",
                   (reason, now, event_id))
        return False
    return True


def _notice_renders(db, event_id) -> list:
    return db.execute(
        "SELECT * FROM notification_renders WHERE card_id IS NULL "
        "AND op='notice' AND intent_event_id=? ORDER BY render_rev",
        (event_id,)).fetchall()


def _notice_failures(db, event_id) -> int:
    """Real failed sends of this event's notices — begin denials
    (``denied_*``) are not send attempts and never spend the budget."""
    return db.execute(
        """SELECT count(*) FROM notification_delivery_attempts a
           JOIN notification_renders r ON r.delivery_id=a.delivery_id
           WHERE r.card_id IS NULL AND r.intent_event_id=?
             AND a.state='not_sent'
             AND """ + _REAL_FAILURE,
        (event_id,)).fetchone()[0]


def _notice_unsent(db, renders) -> bool:
    """Provably never delivered: every render queued/not_sent/cancelled
    and no attempt granted or unknown."""
    ids = [r["delivery_id"] for r in renders]
    if any(r["state"] not in ("queued", "not_sent", "cancelled")
           for r in renders):
        return False
    return not ids or not db.execute(
        "SELECT 1 FROM notification_delivery_attempts WHERE delivery_id IN "
        f"({','.join('?' * len(ids))}) AND state IN ('granted','unknown')",
        ids).fetchone()


def _close_notice(db, event_id, renders, now, state="suppressed") -> None:
    for r in renders:
        if r["state"] in ("queued", "held"):
            _cancel_render(db, r["delivery_id"], now)
    db.execute("UPDATE notify_outbox SET state=?,next_try=NULL,"
               "updated_at=? WHERE event_id=?", (state, now, event_id))


def _cancel_moved_notices(db, event_id, renders, cfg, now) -> list:
    """Cancel never-sent queued notices whose route the config left; return the fresh renders."""
    # never sent (queued, no attempt): a fresh render aims at the current route
    moved = [r for r in renders if r["state"] == "queued"
             and _notice_route_moved(r, cfg) and _notice_unsent(db, [r])]
    for r in moved:
        _cancel_render(db, r["delivery_id"], now)
    return _notice_renders(db, event_id) if moved else renders


def _notice_route_moved(render, cfg) -> bool:
    """A queued notice aimed at a route the config no longer has (epoch,
    transport or destination changed) — begin would deny it forever."""
    scope = notify_scope.delivery_scope(cfg) or {}
    return (render["route_epoch"] != notify_scope.route_epoch(cfg)
            or render["transport"] != notify_scope.active_transport(cfg)
            or any(render[k] != scope.get(k) for k in
                   ("application_id", "channel_id", "team_id", "guild_id")
                   if k in scope)
            # begin checks the full scope (profile included) for these
            or (render["transport"] in ("slack", "lineworks")
                and not notify_scope.scope_matches(render, scope)))


def notice_settings(cfg, kind) -> dict | None:
    """The settings of a notice kind's owner, or None when that notice is turned off."""
    import notify_digest
    import notify_periodic_summary
    owner = notify_periodic_summary if kind == notify_periodic_summary.KIND else notify_digest
    return owner.settings(cfg)


def _dispatch_notice(ledger, ev, cfg, now) -> dict:
    """Card-less notice intents (📊 daily summary, 🗒 定期まとめ): seal once, issue a
    ``notice`` render, and on re-entry finish it — delivered → accepted,
    a real failure → a fresh render up to MAX_RESEND, then held. Turned
    off: a stale/disabled day is suppressed; cards switched off while
    provably unsent fall back to the frozen text exactly once."""
    db = connection(ledger)
    specs: list = []
    event_id = ev["event_id"]
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT event_id,kind,payload,state,route FROM notify_outbox "
            "WHERE event_id=?", (event_id,)).fetchone()
        if row is None or row["route"] != "interactive" \
                or row["state"] not in ("pending", "failed"):
            return {"skipped": True}
        renders = _notice_renders(db, event_id)
        if notify_scope.interactive_enabled(cfg):
            renders = _cancel_moved_notices(db, event_id, renders, cfg, now)
        if any(r["state"] == "delivered" for r in renders):
            db.execute("UPDATE notify_outbox SET state='accepted',"
                       "next_try=NULL,accepted_ref='notice',updated_at=? "
                       "WHERE event_id=?", (now, event_id))
            mark_snapshot_dirty(db)
            return {"accepted": True}
        newer = db.execute(
            "SELECT 1 FROM notify_outbox WHERE kind=? AND event_id>?",
            (row["kind"], event_id)).fetchone()
        disabled = notice_settings(cfg, row["kind"]) is None
        if disabled or newer:
            # an undelivered summary has no value once disabled or a
            # newer day exists — never sent late
            if _notice_unsent(db, renders):
                _close_notice(db, event_id, renders, now)
                mark_snapshot_dirty(db)
                return {"suppressed": True}
        elif not notify_scope.interactive_enabled(cfg) and _notice_unsent(db, renders):
            if notify_sender.target(cfg, row["kind"]) is None:
                # no text destination to fall back to — never send late
                _close_notice(db, event_id, renders, now)
                mark_snapshot_dirty(db)
                return {"suppressed": True}
            # the kill switch: provably unsent → the frozen text, once
            _close_notice(db, event_id, renders, now, state="pending")
            db.execute("DELETE FROM notification_intent_batches "
                       "WHERE event_id=?", (event_id,))
            db.execute("UPDATE notify_outbox SET route='text',next_try=? "
                       "WHERE event_id=?", (now, event_id))
            mark_snapshot_dirty(db)
            return {"reverted": True}
        live = [r for r in renders if r["state"] in LIVE_RENDER]
        if live or not notify_scope.interactive_enabled(cfg) \
                or disabled or newer:
            specs.extend(json.loads(r["spec_json"]) for r in live
                         if r["state"] == "queued" and r["spec_json"]
                         and not r["spec_published"])
            _reseat(db, event_id, now,
                    "notice_render_live" if live
                    else "notice_interactive_off"
                    if not notify_scope.interactive_enabled(cfg)
                    else "notice_digest_unset" if disabled
                    else "notice_superseded")
        elif _notice_failures(db, event_id) >= MAX_RESEND:
            db.execute("UPDATE notify_outbox SET state='failed',"
                       f"next_try=NULL,{HOLD_PROGRESS_SET},updated_at=? "
                       "WHERE event_id=?",
                       ("resend_exhausted", now, event_id))
            mark_snapshot_dirty(db)
            return {"error": "resend_exhausted"}
        else:
            scope = notify_scope.delivery_scope(cfg)
            if scope is None:
                return {"error": "delivery_scope_missing"}
            try:
                frozen = json.loads(row["payload"])
                parts = frozen["parts"]
                ok = isinstance(parts.get("containers"), list) \
                    and isinstance(parts.get("footer"), list)
            except (ValueError, TypeError, KeyError, AttributeError):
                ok = False
            if not ok:
                db.execute("UPDATE notify_outbox SET state='failed',"
                           f"next_try=NULL,{HOLD_PROGRESS_SET},updated_at=? "
                           "WHERE event_id=?",
                           ("payload_invalid", now, event_id))
                return {"error": "payload_invalid"}
            transport = notify_scope.active_transport(cfg)
            db.execute(
                "INSERT OR IGNORE INTO notification_intent_batches("
                "event_id,frozen_payload,payload_hash,route_epoch,sealed_at,"
                "transport,scope_json) VALUES(?,?,?,?,?,?,?)",
                (event_id, canonical(frozen).decode(), payload_hash(frozen),
                 notify_scope.route_epoch(cfg), now, transport,
                 canonical(scope).decode()
                 if transport in ("slack", "lineworks") else None))
            spec = _notice_spec(event_id, parts, cfg, scope,
                                len(renders) + 1, transport)
            if _persist_notice_render(db, spec, event_id, now):
                specs.append(spec)
                _reseat(db, event_id, now, "notice_render_issued")
        mark_snapshot_dirty(db)
    notify_spool.publish_committed(ledger, db, specs, now)
    return {"dispatched": bool(specs)}


def _dispatch_urgent_notice(ledger, ev, cfg, now):
    """Journal a thread-only alert; an unavailable thread never becomes a channel post."""
    import alert_view
    import notify_urgent
    db, event_id = ledger.db, ev["event_id"]
    specs = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM notify_outbox WHERE event_id=?", (event_id,)).fetchone()
        if row is None or row["state"] not in ("pending", "failed"):
            return {"skipped": True}
        renders = _cancel_moved_notices(db, event_id, _notice_renders(db, event_id), cfg, now)
        checked = notify_urgent.check_delivery(ledger, cfg, row, now=now)
        if not checked["ok"]:
            if _notice_unsent(db, renders):
                _close_notice(db, event_id, renders, now)
                return {"suppressed": True}
            _reseat(db, event_id, now, "alert_outcome_pending")
            return {"parked": "alert_outcome_pending"}
        scope = urgent_thread_target(ledger, row, cfg)
        if scope is not None:
            _clear_thread_hold(db, "event_id=?", event_id)
        if scope is None:
            # only Slack/Discord reach here: a room transport's target is its scope
            reason = "source_thread_not_ready"
            age = now - (row["created_at"] or now)
            if age > SIGNAL_SOURCE_HOLD_MAX_S:
                # the thread never came (card_thread off, the post's card
                # suppressed): a thread-only alert parked forever would
                # occupy a flush slot and the daily quota for nothing
                if _notice_unsent(db, renders):
                    _close_notice(db, event_id, renders, now)
                    return {"suppressed": reason}
                # a granted/unknown send must stay open for its receipt
                held = "alert_render_live" if any(render["state"] in LIVE_RENDER for render in renders) else "alert_outcome_pending"
                _reseat(db, event_id, now, held)
                return {"parked": held}
            # the card usually lands within minutes; afterwards an hourly
            # look is enough and keeps the due queue free for other sends
            db.execute("UPDATE notify_outbox SET next_try=?,progress=?,updated_at=? WHERE event_id=?",
                       (now + (60 if age < 600 else RESEAT_S), json.dumps({"thread_hold": reason}), now, event_id))
            return {"parked": reason}
        live = [render for render in renders if render["state"] in LIVE_RENDER]
        if live:
            specs.extend(json.loads(render["spec_json"]) for render in live
                         if render["state"] == "queued" and not render["spec_published"])
            _reseat(db, event_id, now, "alert_render_live")
        elif _notice_failures(db, event_id) >= MAX_RESEND:
            db.execute("UPDATE notify_outbox SET state='failed',next_try=NULL," + HOLD_PROGRESS_SET +
                       ",updated_at=? WHERE event_id=?", ("resend_exhausted", now, event_id))
            return {"error": "resend_exhausted"}
        else:
            parts = alert_view.render_parts(checked, db, cfg)
            present = presenter(notify_scope.active_transport(cfg))
            if not present.SOURCE_THREAD:
                parts = present.urgent_room_head(parts)
            spec = _notice_spec(event_id, parts, cfg, scope, len(renders) + 1, notify_scope.active_transport(cfg))
            if present.SOURCE_THREAD:
                spec["parts"]["thread_notice"] = True
            payload = json.loads(row["payload"])
            db.execute("INSERT OR IGNORE INTO notification_intent_batches("
                       "event_id,frozen_payload,payload_hash,route_epoch,sealed_at,transport,scope_json) "
                       "VALUES(?,?,?,?,?,?,?)", (event_id, canonical(payload).decode(), payload_hash(payload),
                       notify_scope.route_epoch(cfg), now, notify_scope.active_transport(cfg), canonical(notify_scope.delivery_scope(cfg)).decode()))
            if _persist_notice_render(db, spec, event_id, now):
                specs.append(spec)
                db.execute("UPDATE notify_outbox SET route='interactive',progress=NULL WHERE event_id=?", (event_id,))
                _reseat(db, event_id, now, "alert_render_issued")
        mark_snapshot_dirty(db)
    notify_spool.publish_committed(ledger, db, specs, now)
    return {"dispatched": bool(specs)}

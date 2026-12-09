"""Proven source and reply thread routing for notification cards."""
from __future__ import annotations
import initial_import_state
import notify_scope
import json
from mcs_util import loads_dict
from notify_render import presenter
from notify_signal_text import signal_evidence
from notify_card_identity import anchor_keys, batch_message_ids, batch_pairs, own_post, reply_source
import notify_action_context as action_context
from notify_card_state import (
    LIVE_RENDER, RESEAT_S, _parts_in_flight, latest_render
)

def _thread_root(db, mid, project_id):
    """Resolve the notification thread without promoting a pre-join parent."""
    cur, child, seen = mid, mid, set()
    for _ in range(32):
        if cur is None or cur in seen:
            return mid
        seen.add(cur)
        r = db.execute("SELECT parent_id,project_id FROM messages "
                       "WHERE message_id=?", (cur,)).fetchone()
        if r is not None and r["project_id"] != project_id:
            return mid
        if r is None:
            return child if initial_import_state.load(db, project_id) else cur
        if cur != mid and initial_import_state.quiet_notification_ids(db, project_id, [cur]):
            return child
        if r["parent_id"] is None:
            return cur
        child, cur = cur, r["parent_id"]
    return cur or mid


def cards_showing_message(db, project_id, mid) -> list:
    """Live thread cards whose face shows one (project, message) pair: its
    thread's ordinary cards that cover the whole thread or own this post,
    and every patient/facility batch card holding the pair."""
    root = _thread_root(db, mid, project_id)
    ordinary = db.execute(
        "SELECT * FROM notification_cards WHERE kind='thread' AND project_id=? "
        "AND root_message_id=? AND delivery_state!='revoked' ORDER BY card_id",
        (project_id, root)).fetchall()
    batches = db.execute(
        """SELECT * FROM notification_cards WHERE kind='thread'
             AND delivery_state!='revoked'
             AND instr(anchor_key,'"batch_message_ids"')>0
             AND EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(anchor_key)
                 THEN anchor_key ELSE '{}' END,'$.batch_message_ids') x
                 WHERE x.type='integer' AND x.value=?)
           ORDER BY card_id""", (mid,)).fetchall()
    out, seen = [], set()
    for card in (*ordinary, *batches):
        ids = batch_message_ids(card)
        shows = ((project_id, mid) in batch_pairs(card, ids) if ids is not None
                 else own_post(card) in (None, mid))
        if shows and card["card_id"] not in seen:
            seen.add(card["card_id"])
            out.append(card)
    return out


def urgent_thread_target(ledger, ev, cfg):
    """Return only this source's delivered companion-thread binding in the current scope.

    Without source threads (LINE WORKS) the notice is a room post headed
    with the patient, so its target is the delivery scope itself."""
    scope = notify_scope.delivery_scope(cfg)
    if not notify_scope.interactive_enabled(cfg) or scope is None:
        return None
    if not presenter(notify_scope.active_transport(cfg)).SOURCE_THREAD:
        return scope
    if notify_scope.active_transport(cfg) not in ("slack", "discord"):
        return None
    try:
        payload = json.loads(ev["payload"])
        mid, base = payload["message_id"], payload["base_event_id"]
    except (ValueError, TypeError, KeyError):
        return None
    return _source_thread_target(ledger.db, ev["project_id"], mid, cfg, base=base)


def _source_thread_target(db, project_id, mid, cfg, *, base=None):
    scope = notify_scope.delivery_scope(cfg)
    if not notify_scope.interactive_enabled(cfg) or scope is None or notify_scope.active_transport(cfg) not in ("slack", "discord"):
        return None
    if action_context.source_hash(db, mid, project_id) is None:
        return None
    root = _thread_root(db, mid, project_id)
    rows = db.execute("""SELECT DISTINCT c.* FROM notification_cards c
        JOIN notification_intent_cards ic ON ic.card_id=c.card_id
        JOIN json_each(CASE WHEN json_valid(ic.coverage) THEN ic.coverage ELSE '[]' END) j
        JOIN notify_outbox o ON o.event_id=ic.event_id
        WHERE (? IS NULL OR ic.event_id=?) AND o.kind='new_messages' AND ic.state='delivered' AND j.type='integer' AND j.value=?
          AND c.kind='thread' AND c.project_id=? AND c.root_message_id=?
          AND c.delivery_state IN ('delivered','update_failed') AND c.message_id IS NOT NULL
          AND c.thread_state='created' AND c.thread_id IS NOT NULL
          AND (NOT json_valid(c.anchor_key) OR json_extract(c.anchor_key,'$.source') IS NULL)""",
        (base, base, mid, project_id, root)).fetchall()
    bound = [dict(row) for row in rows if notify_scope.scope_matches(row, scope)
             and (row["delivery_state"] == "delivered" or _thread_binding_creates(db, row))]
    if len(bound) != 1:
        return None
    card = bound[0]
    if card["transport"] == "slack" and card["thread_id"] != card["message_id"]:
        return None
    return {**scope, "message_id": card["message_id"], "thread_id": card["thread_id"]}


def _signal_evidence_mid(db, card):
    """The latest full evidence message of the card's signals, or None
    when any signal's evidence is missing or unverifiable."""
    signals = notify_scope.latest_signals(db, anchor_keys(card), card["project_id"])
    candidates = []
    for signal in signals.values():
        mid, message = signal_evidence(db, signal["content"])
        if message is None or action_context.source_hash(db, mid, card["project_id"]) is None:
            return None
        stamp = db.execute("SELECT posted_at_ts FROM messages WHERE message_id=? AND project_id=?", (mid, card["project_id"])).fetchone()[0]
        candidates.append((stamp or 0, mid))
    return max(candidates)[1] if candidates else None


def signal_thread_target(db, card, cfg):
    """Choose the latest full evidence message's verified patient thread."""
    mid = _signal_evidence_mid(db, card)
    if mid is None:
        return None
    return _source_thread_target(db, card["project_id"], mid, cfg)


SIGNAL_SOURCE_HOLD_MAX_S = 6 * 3600


def _thread_binding_creates(db, card):
    """Delivered creates proving this card message and companion thread in the same scope."""
    if not card["message_id"] or not card["thread_id"]:
        return []
    return [row for row in db.execute("""SELECT r.* FROM notification_renders r
        JOIN notification_render_parts c ON c.delivery_id=r.delivery_id AND c.part_id='card'
        JOIN notification_render_parts t ON t.delivery_id=r.delivery_id AND t.part_id='thread'
        WHERE r.card_id=? AND r.op='create' AND r.state='delivered'
          AND c.state='delivered' AND c.remote_id=? AND t.state='delivered' AND t.remote_id=?
        ORDER BY r.render_rev DESC""", (card["card_id"], card["message_id"], card["thread_id"]))
        if notify_scope.scope_matches(row, notify_scope.stored_scope(card))]


def _signal_route_witness(raw):
    """Content-free source/card route evidence from a sealed spec or its GC witness."""
    spec = loads_dict(raw)
    if spec is None:
        return None
    if set(spec) == {"signal_thread_route", "thread_id"}:
        route, thread = spec["signal_thread_route"], spec["thread_id"]
        return spec if (route == "card" and thread is None or route == "source"
                        and isinstance(thread, str) and thread) else None
    delivery, parts = spec.get("delivery"), spec.get("parts")
    if not isinstance(delivery, dict) or not isinstance(parts, dict) or "schema" not in spec:
        return None
    thread = delivery.get("thread_id")
    if parts.get("source_thread") is True and isinstance(thread, str) and thread:
        return {"signal_thread_route": "source", "thread_id": thread}
    if parts.get("source_thread") is None and thread is None:
        return {"signal_thread_route": "card", "thread_id": None}
    return None


def _signal_thread_route(db, card):
    """Identify a bound signal route without guessing from missing historical specs."""
    if (card["transport"] == "slack" and card["thread_state"] == "created"
            and card["delivery_state"] in ("delivered", "update_failed")
            and card["message_id"] and card["thread_id"] == card["message_id"]):
        return "card"
    rows = _thread_binding_creates(db, card)
    if card["message_id"] is None:
        row = db.execute("SELECT * FROM notification_renders WHERE card_id=? AND op='create' "
                         "AND state IN ('queued','held') ORDER BY render_rev DESC LIMIT 1",
                         (card["card_id"],)).fetchone()
        rows = [row] if row is not None and notify_scope.scope_matches(row, notify_scope.stored_scope(card)) else []
    for row in rows:
        witness = _signal_route_witness(row["spec_json"])
        if witness is not None and (witness["signal_thread_route"] == "card"
                                    or witness["thread_id"] == card["thread_id"]):
            return witness["signal_thread_route"]
    return None


def _clear_thread_hold(db, where: str, *params) -> None:
    """Drop a resolved thread hold from progress so health no longer reports
    it; other keys and updated_at (the wait's freshness anchor) stay."""
    db.execute("UPDATE notify_outbox SET progress=json_remove(progress,'$.thread_hold') "
               f"WHERE {where} AND CASE WHEN json_valid(progress) "
               "THEN json_type(progress,'$.thread_hold') END IS NOT NULL", params)


def reply_thread_target(db, card):
    """Return the canonical root's current thread in the reply's exact scope."""
    if not reply_source(card):
        return None
    root_key = card["card_key"].rsplit("|reply:", 1)[0]
    root = db.execute("SELECT * FROM notification_cards WHERE card_key=?", (root_key,)).fetchone()
    if (root is not None and root["kind"] == "thread" and not reply_source(root)
            and root["project_id"] == card["project_id"]
            and root["root_message_id"] == card["root_message_id"]
            and root["delivery_state"] in ("delivered", "update_failed")
            and root["message_id"] and root["thread_state"] == "created" and root["thread_id"]
            # a Slack thread is rooted at the card's own ts; Discord's is its own channel
            and (root["transport"] != "slack" or root["thread_id"] == root["message_id"])
            and notify_scope.scope_matches(root, notify_scope.stored_scope(card))):
        return dict(root)
    return None


def reply_thread_matches(db, card, spec) -> bool:
    """Check sealed reply remote identities against its current canonical root."""
    if not isinstance(spec, dict) or not isinstance(spec.get("delivery"), dict) \
            or not isinstance(spec.get("parts"), dict):
        return False
    root = reply_thread_target(db, card)
    delivery = spec["delivery"]
    parts = spec["parts"]
    return (root is not None and card["thread_state"] == "created"
            and card["thread_id"] == root["thread_id"]
            and parts.get("source_thread") is True
            and delivery.get("thread_id") == root["thread_id"]
            and delivery.get("message_id") == card["message_id"]
            and notify_scope.scope_matches(card, delivery))


def wake_ready_reply_holds(db, now, limit: int = 200) -> int:
    """Re-arm reply-card intents parked on their parent's thread once that
    thread is proven (delivered card, created thread, same root/scope).

    A held reply waits RESEAT_S; without this the parent's receipt would
    leave it parked for up to an hour. Only never-issued children qualify
    (no live render, no remote identity); dispatch re-checks every gate.
    """
    rows = db.execute(
        "SELECT DISTINCT o.event_id, c.card_id FROM notify_outbox o "
        "JOIN notification_intent_cards ic ON ic.event_id=o.event_id AND ic.state='pending' "
        "JOIN notification_cards c ON c.card_id=ic.card_id "
        "WHERE o.state='pending' AND o.next_try > ? AND json_valid(o.progress) "
        "AND json_extract(o.progress,'$.thread_hold')='source_thread_not_ready' "
        "AND instr(c.card_key,'|reply:') > 0 AND c.message_id IS NULL "
        "AND c.delivery_state!='revoked' AND ic.delivery_id IS NULL "
        # narrow to parents already proven before the LIMIT, so an older
        # unready backlog can never starve a ready reply behind it
        "AND EXISTS (SELECT 1 FROM notification_cards p "
        "WHERE p.card_key=substr(c.card_key,1,instr(c.card_key,'|reply:')-1) "
        "AND p.kind='thread' AND p.project_id=c.project_id AND p.transport=c.transport "
        "AND p.delivery_state IN ('delivered','update_failed') AND p.message_id IS NOT NULL "
        "AND p.thread_state='created' AND p.thread_id IS NOT NULL) "
        "AND NOT EXISTS (SELECT 1 FROM notification_renders r WHERE r.card_id=c.card_id "
        "AND r.state IN (" + ",".join("?" * len(LIVE_RENDER)) + ")) "
        "ORDER BY o.event_id LIMIT ?", (now, *LIVE_RENDER, limit)).fetchall()
    woken = set()
    for event_id, card_id in rows:
        if event_id in woken:
            continue
        card = notify_scope.card_row(db, card_id)
        if card is not None and reply_thread_target(db, card) is not None:
            db.execute("UPDATE notify_outbox SET next_try=? WHERE event_id=? AND state='pending'",
                       (now, event_id))
            woken.add(event_id)
    return len(woken)


# Adds the thread hold beside any existing receipt, as _WAIT_PROGRESS_SET.
_THREAD_HOLD_SET = (
    "progress=json_set(CASE WHEN progress IS NULL OR progress='' THEN '{}' "
    "WHEN json_valid(progress) AND json_type(progress)='object' "
    "THEN progress ELSE json_object('invalid_progress',progress) END,"
    "'$.thread_hold',?)")


def _hold_pending_for_thread(db, card_id, now) -> None:
    """Defer the card's pending intents until its source thread is ready.

    Only a live pending event is touched: a quarantined one (failed with
    next_try NULL and its hold_reason) must never become due again."""
    db.execute(
        f"UPDATE notify_outbox SET {_THREAD_HOLD_SET},next_try=?,updated_at=? "
        "WHERE event_id IN (SELECT event_id FROM notification_intent_cards "
        "WHERE card_id=? AND state='pending') AND state='pending' AND next_try IS NOT NULL",
        ("source_thread_not_ready", now + RESEAT_S, now, card_id))


def _never_sent(db, card_id) -> bool:
    """No render of this card may have reached the transport: no granted,
    delivered or unknown attempt, no in-flight or settled-sent render and
    no delivered/unknown part. Anything else may be a remote post."""
    return db.execute(
        "SELECT 1 FROM notification_renders r WHERE r.card_id=? AND ("
        "r.state IN ('sending','delivered','unknown','held') "
        "OR EXISTS (SELECT 1 FROM notification_delivery_attempts a WHERE a.delivery_id=r.delivery_id "
        "AND a.state IN ('granted','delivered','unknown')) "
        "OR EXISTS (SELECT 1 FROM notification_render_parts p WHERE p.delivery_id=r.delivery_id "
        "AND p.state IN ('delivered','unknown'))) LIMIT 1", (card_id,)).fetchone() is None


def _bind_reply_thread(db, card, now) -> tuple[dict, bool]:
    """Bind an undelivered reply; rebind a stale thread only when nothing was ever sent."""
    root = reply_thread_target(db, card)
    if (root is not None and card["thread_state"] == "created"
            and card["thread_id"] == root["thread_id"]):
        return card, False
    # the root was re-created in a new thread: a reply that never reached
    # the transport follows it, or it would wait on the dead thread forever
    if root is not None and not card["message_id"] and (
            not card["thread_id"] or _never_sent(db, card["card_id"])):
        db.execute("UPDATE notification_cards SET thread_id=?,thread_state='created',updated_at=? "
                   "WHERE card_id=?", (root["thread_id"], now, card["card_id"]))
        return notify_scope.card_row(db, card["card_id"]), False
    # Native messages cannot move threads. Keep any delivered/unknown remote
    # identity intact, and never turn an unproven parent into a channel post.
    _hold_pending_for_thread(db, card["card_id"], now)
    return card, True


def _bind_signal_thread(db, card, cfg, now) -> tuple[dict, bool, bool]:
    """Return (card, changed, wait) after borrowing the caller's transaction.

    The input card is unchanged; a moved route returns its updated copy.
    An unchanged route may render, while wait keeps issuance paused.
    """
    target = signal_thread_target(db, card, cfg)
    if target is None:
        waited = now - (card["created_at"] or now)
        if notify_scope.notify_cfg(cfg).get("card_thread") is not True:
            # no new thread will open here (a thread created while the
            # switch was on is still used above): nothing to wait for
            waited = SIGNAL_SOURCE_HOLD_MAX_S + 1
        if waited <= SIGNAL_SOURCE_HOLD_MAX_S:
            _hold_pending_for_thread(db, card["card_id"], now)
            return card, False, True
        # a post whose card never arrives (history/probe import, a
        # suppressed notification) would hold the alert forever: after
        # the bounded wait it goes to the channel instead (owner
        # 2026-10-08 — an unreachable alert is worse than one outside
        # its source thread). A bound thread that is gone (deleted, or
        # its evidence post deleted) falls back the same way.
        if card["thread_id"] is None:
            return card, False, False
        route = _signal_thread_route(db, card)
        if route == "card":
            return card, False, False
        if route is None:
            return card, False, True
        return _move_signal(db, card, None, now)
    if card["thread_id"] == target["thread_id"] and card["thread_state"] == "created":
        return card, False, False
    return _move_signal(db, card, target["thread_id"], now)


def _move_signal(db, card, thread_id, now) -> tuple[dict, bool, bool]:
    """Re-home a signal card in ``thread_id`` (the channel when None).
    Native posts cannot move threads: the old post and its audit rows
    stay, its controls retire, and the replacement is created on the new
    route. Return (new_card, changed, wait) without changing the input;
    wait is true while delivered parts are still settling. Borrow the
    caller's transaction without committing or publishing.
    """
    latest = latest_render(db, card["card_id"])
    if _parts_in_flight(db, latest):
        return card, False, True
    state = "created" if thread_id else "none"
    db.execute("UPDATE notification_action_tokens SET expires_at=? WHERE card_id=? AND expires_at>?", (now, card["card_id"], now))
    db.execute("UPDATE notification_cards SET message_id=NULL,thread_id=?,thread_state=?,delivery_state='pending',updated_at=? WHERE card_id=?", (thread_id, state, now, card["card_id"]))
    return {**card, "message_id": None, "thread_id": thread_id,
            "thread_state": state, "delivery_state": "pending"}, True, False

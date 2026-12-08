"""Interactive notification delivery grants and factual transport receipt settlement.

The runner settles factual transport outcomes atomically with card bindings,
coverage, and intent completion. Unknown delivery never becomes retryable
without a factual receipt or human-confirmed operator resolution.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager, suppress

import notify_cards as cards
import notify_scope
import notify_spool
import notify_parts
from notify_render import presenter, quiet_thread_card, source_fingerprint, thread_notification_rows
from notify_scope import card_row, render_row, scope_matches, stored_scope
from notify_transport_settle import _sealed_echo, _settle_file_group_members, files_echo_error as files_echo_error, settle_attempt_tx as settle_attempt_tx
from notify_part_receipts import _discord_group_part_error as _discord_group_part_error, apply_part_receipt as apply_part_receipt, settle_part_receipt as settle_part_receipt


# ---------- settle (receipt / resolve shared finalization) ----------


@contextmanager
def transport_transaction(db):
    """Own one transport transaction without committing or rolling back a caller's work."""
    if db.in_transaction:
        raise sqlite3.ProgrammingError("transport_transaction_already_active")
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield


def apply_transport_begin(ledger, req, cfg, now=None) -> dict:
    """Commit a factual send grant before publishing any transport effects."""
    db = cards.connection(ledger)
    now = time.time() if now is None else now
    if notify_spool.restore_pending(notify_spool.data_root(ledger)) is not None:
        return {"granted": False, "error": "denied_restore_pending",
                "command_id": req["command_id"]}
    specs, unlinks = [], []
    with transport_transaction(db):
        result = apply_transport_begin_tx(ledger, req, cfg, now, specs, unlinks)
    publish_transport_effects(ledger, specs, unlinks, now)
    return result


def apply_transport_begin_tx(ledger, req, cfg, now, specs, unlinks) -> dict:
    """Prepare a factual grant inside a borrowed transaction; defer all file effects."""
    db = cards.connection(ledger)
    cid = req["command_id"]
    if notify_spool.restore_pending(notify_spool.data_root(ledger)) is not None:
        return {"granted": False, "error": "denied_restore_pending",
                "command_id": cid}
    # A per-delivery hold also blocks replay of a pre-restore grant. A rewind
    # may have erased its render, so do not record a new attempt against it.
    if db.execute(
            "SELECT 1 FROM notification_restore_holds WHERE "
            "released_at IS NULL AND delivery_id=? LIMIT 1",
            (req["delivery_id"],)).fetchone():
        return {"granted": False, "error": "denied_restore_hold",
                "command_id": cid}
    old = db.execute(
        "SELECT * FROM notification_delivery_attempts "
        "WHERE begin_command_id=?", (cid,)).fetchone()
    if old is not None:
        render = render_row(db, old["delivery_id"])
        if not scope_matches(render, req):
            return {"granted": False, "error": "denied_scope_mismatch",
                    "command_id": cid}
        if old["attempt_id"] != req["attempt_id"] \
                or old["delivery_id"] != req["delivery_id"] \
                or old["worker_id"] != req["worker_id"] \
                or any(render[k] != req.get(k) for k in
                       ("render_rev", "payload_hash", "route_epoch")):
            return {"granted": False, "error": "command_id_conflict",
                    "command_id": cid}
        return _begin_result(db, old)
    clash = db.execute(
        "SELECT 1 FROM notification_delivery_attempts "
        "WHERE attempt_id=?", (req["attempt_id"],)).fetchone()
    if clash is not None:
        return {"granted": False, "error": "attempt_id_conflict",
                "command_id": cid}
    reason = _begin_check(db, req, cfg)
    if reason == "unknown_delivery":
        # nothing to reference — a denied attempt row needs the
        # render FK; the result file carries the audit instead.
        # The spec file is definitively dead — remove it so a
        # worker stops re-claiming bytes that can never grant.
        unlinks.append((req["delivery_id"], req.get("transport", "discord")))
        return {"granted": False, "error": "denied_unknown_delivery",
                "command_id": cid, "attempt_id": req["attempt_id"],
                "delivery_id": req["delivery_id"]}
    state = "granted" if reason is None else "not_sent"
    db.execute(
        """INSERT INTO notification_delivery_attempts(
             attempt_id,delivery_id,begin_command_id,state,
             error_code,worker_id,created_at,finished_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (req["attempt_id"], req["delivery_id"], cid, state,
         None if reason is None else f"denied_{reason}",
         req["worker_id"], now, None if reason is None else now))
    if reason is None:
        external_resume = db.execute(
            "SELECT 1 FROM notification_renders r JOIN notification_render_parts p "
            "ON p.delivery_id=r.delivery_id WHERE r.delivery_id=? AND r.state='held' "
            "AND p.part_id='card' AND p.state='held' "
            "AND p.error_code='channel_external_shared' LIMIT 1",
            (req["delivery_id"],)).fetchone() is not None
        db.execute(
            "UPDATE notification_renders SET state='sending',"
            "updated_at=? WHERE delivery_id=? AND state IN ('queued','held')",
            (now, req["delivery_id"]))
        if external_resume:
            # The same admission that resumes the card also re-arms every
            # dependent part parked only for the external share. Otherwise the
            # card posts while its thread/body/file parts stay invisible forever.
            db.execute(
                "UPDATE notification_render_parts SET state='pending',error_code=NULL,"
                "updated_at=? WHERE delivery_id=? AND state='held' "
                "AND error_code='channel_external_shared'",
                (now, req["delivery_id"]))
            notify_parts.update_state(db, req["delivery_id"], now)
    reissued = []
    if reason in ("urgent_thread_changed", "history_notification_disabled"):
        # Retire this never-granted plan so the watchdog cannot republish it.
        cards._cancel_render(db, req["delivery_id"], now)
    if reason in ("slack_thread_policy_changed", "source_thread_changed"):
        stale = render_row(db, req["delivery_id"])
        card_id = stale["card_id"] if stale is not None else None
        started = db.execute(
            "SELECT 1 FROM notification_render_parts WHERE delivery_id=? "
            "AND (remote_id IS NOT NULL OR attempt_id IS NOT NULL OR "
            "(state NOT IN ('pending','held') AND NOT (state='not_sent' "
            "AND kind='attachment_part' AND COALESCE(error_code,'')='attachment_unavailable'))) LIMIT 1",
            (req["delivery_id"],)).fetchone()
        if not started:
            seeded = db.execute(
                "SELECT part_id FROM notification_render_parts WHERE delivery_id=? AND state='not_sent'",
                (req["delivery_id"],)).fetchall()
            if seeded:
                try:
                    manifest = json.loads(stale["spec_json"])["parts"]["manifest"]
                    unavailable = {part["part_id"] for part in manifest
                                   if part.get("kind") == "attachment_part"
                                   and part.get("unavailable") is True and not part.get("caption")}
                    started = any(row["part_id"] not in unavailable for row in seeded)
                except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                    started = True
        prior_in_flight = db.execute(
            "SELECT 1 FROM notification_renders r WHERE r.card_id=? AND r.delivery_id<>? AND "
            "(r.state IN ('sending','unknown') OR (r.state='delivered' AND EXISTS ("
            "SELECT 1 FROM notification_render_parts p WHERE p.delivery_id=r.delivery_id "
            "AND p.kind IN ('thread','body_part','attachment_part','file_group') "
            "AND p.state IN ('pending','unknown')))) LIMIT 1",
            (card_id, req["delivery_id"])).fetchone()
        if (stale is not None and stale["state"] == "queued" and card_id is not None
                and not started and not prior_in_flight and not cards.unsettled_attempt(db, card_id)):
            cards._cancel_render(db, req["delivery_id"], now)
            cards.issue_render(db, card_id, cfg, now, reissued, force=True)
    if reason in ("source_changed", "reply_thread_changed"):
        # Re-evaluate source/parent changes in the same commit. An
        # unproven reply parent cancels only queued work and holds;
        # a safely bound reply can replace a stale channel spec.
        card_id = db.execute(
            "SELECT card_id FROM notification_renders "
            "WHERE delivery_id=?", (req["delivery_id"],)).fetchone()
        cards.issue_render(db, card_id["card_id"], cfg, now, reissued)
    cards.mark_snapshot_dirty(db)
    result = _begin_result(db, db.execute(
        "SELECT * FROM notification_delivery_attempts "
        "WHERE begin_command_id=?", (cid,)).fetchone())
    specs.extend(reissued)
    if reason is not None and (reissued or _denial_is_final(
            db, req["delivery_id"], reason)):
        render = db.execute(
            "SELECT transport FROM notification_renders WHERE delivery_id=?",
            (req["delivery_id"],)).fetchone()
        unlinks.append((req["delivery_id"], render["transport"]))
    return result


_FINAL_DENIALS = frozenset({
    "hash_mismatch", "rev_mismatch", "epoch_mismatch",
    "render_cancelled", "card_revoked", "urgent_payload_invalid", "history_notification_disabled"})


def _denial_is_final(db, delivery_id, reason) -> bool:
    """Whether a denied begin means the spec bytes can never grant —
    stale/forged content, a cancelled render, a revoked card, or a
    render that already reached a terminal state. Transient answers
    (in_flight, interactive_off, sending) and scope_mismatch — the spec
    may simply be addressed to another worker — keep the file."""
    if reason in _FINAL_DENIALS:
        return True
    if reason in ("not_queued", "reply_thread_changed", "source_thread_changed",
                  "urgent_thread_changed"):
        r = db.execute(
            "SELECT state FROM notification_renders WHERE delivery_id=?",
            (delivery_id,)).fetchone()
        return r is not None and r["state"] in (
            "delivered", "not_sent", "cancelled")
    return False


def _unlink_spec(ledger, delivery_id, transport) -> None:
    """Remove a definitively dead spec file. The runner owns
    discord_render; a missing file just means 'nothing to claim' —
    the watchdog republishes a live render's spec_json if needed."""
    with suppress(OSError):
        os.unlink(os.path.join(
            notify_spool.notify_dirs(notify_spool.data_root(ledger))[transport + "_render"],
            str(delivery_id) + ".json"))
def _channel_external_hold(db, render) -> bool:
    """A render parked only because its Slack channel was externally shared."""
    return render["state"] == "held" and db.execute(
        "SELECT 1 FROM notification_render_parts WHERE delivery_id=? "
        "AND part_id='card' AND state='held' AND error_code='channel_external_shared' LIMIT 1",
        (render["delivery_id"],)).fetchone() is not None


def _begin_check(db, req, cfg) -> str | None:
    if not notify_scope.interactive_enabled(cfg):
        return "interactive_off"
    render = render_row(db, req["delivery_id"])
    if render is None:
        return "unknown_delivery"
    route = notify_scope.route_by_id(cfg, render["route_id"])
    if route is None:
        return "scope_mismatch"
    if render["transport"] != route["transport"] \
            or render["transport"] != req.get("transport", "discord"):
        return "transport_mismatch"
    if render["payload_hash"] != req["payload_hash"]:
        return "hash_mismatch"
    if render["render_rev"] != req["render_rev"]:
        return "rev_mismatch"
    if render["route_epoch"] != req["route_epoch"] \
            or render["route_epoch"] != notify_scope.route_epoch(cfg, render["route_id"]):
        return "epoch_mismatch"
    if not scope_matches(render, req):
        return "scope_mismatch"
    if render["transport"] in ("slack", "lineworks") \
            and not scope_matches(render, notify_scope.route_scope(route)):
        return "scope_mismatch"
    if render["state"] == "cancelled":
        return "render_cancelled"
    if render["state"] != "queued" and not _channel_external_hold(db, render):
        return "not_queued"
    card = card_row(db, render["card_id"]) \
        if render["card_id"] is not None else None
    if card is not None:
        if render["op"] != "revoke" and (card["kind"] == "patient_history" or quiet_thread_card(db, card)):
            if cards.unsettled_attempt(db, card["card_id"]):
                return "in_flight"
            return "history_notification_disabled"
        if card["kind"] == "thread" and cards.own_post(card) is None and render["op"] != "revoke":
            # A pre-upgrade queued face may still name a reply excluded at capture.
            shown = db.execute(
                """SELECT m.message_id,m.first_seen,m.posted_at_ts,m.notify_age_excluded
                   FROM notification_view_manifests v JOIN json_each(v.shown) j
                   JOIN messages m ON m.message_id=j.value AND m.project_id=?
                   WHERE v.manifest_id=? AND v.card_id=?""",
                (card["project_id"], render["manifest_id"], card["card_id"])).fetchall()
            if len(thread_notification_rows(db, card, shown, cfg)) != len(shown):
                return "source_changed"
        if card["transport"] == "slack" and card["kind"] == "thread" and render["op"] != "revoke":
            try:
                parts = json.loads(render["spec_json"])["parts"]
            except (ValueError, TypeError, KeyError, RecursionError):
                return "slack_thread_policy_changed"
            if (not isinstance(parts, dict) or type(parts.get("slack_thread_policy")) is not int
                    or parts["slack_thread_policy"] != 1
                    or parts.get("post_source_id") != cards.own_post(card)):
                return "slack_thread_policy_changed"
        if cards.reply_source(card) and render["op"] != "revoke" \
                and not cards.reply_thread_matches(db, card, json.loads(render["spec_json"])):
            return "reply_thread_changed"
        if card["kind"] == "signal" and render["op"] != "revoke" \
                and card["transport"] in ("slack", "discord"):
            target = cards.signal_thread_target(db, card, cfg)
            spec = json.loads(render["spec_json"])
            if spec["parts"].get("source_thread") is True:
                if (target is None
                        or spec["delivery"].get("thread_id") != target["thread_id"]
                        or not scope_matches(render, target)):
                    return "source_thread_changed"
            elif target is not None:
                # a channel-routed signal whose post now has a proven
                # thread must be re-rendered into it
                return "source_thread_changed"
        if card["kind"] in ("signal", "digest") \
                and not notify_scope.signals_notify(cfg):
            return "signal_notify_off"
        if card["delivery_state"] == "revoked" \
                and render["op"] != "revoke":
            # a revoke render against a revoked card is exactly the
            # delete Discord is owed — every other op is refused
            return "card_revoked"
        if render["op"] != "revoke" and card["source_fp"] is not None \
                and source_fingerprint(db, card) != card["source_fp"]:
            # the sealed bytes predate a source edit — never post stale
            # PHI; transient: apply_transport_begin reissues from the
            # new source in the same commit and unlinks this spec
            return "source_changed"
        if cards.unsettled_attempt(db, card["card_id"]):
            return "in_flight"
    elif render["op"] == "notice" and render["intent_event_id"] is not None:
        event = db.execute("SELECT * FROM notify_outbox WHERE event_id=?", (render["intent_event_id"],)).fetchone()
        if event is not None and event["kind"] == "urgent_notice":
            from types import SimpleNamespace
            import notify_urgent
            ledger = SimpleNamespace(db=db)
            checked = notify_urgent.check_delivery(ledger, cfg, event)
            if not checked["ok"]:
                # a corrupted notice can never grant: a final denial that
                # retires its spec; every other reason stays transient
                return ("urgent_payload_invalid"
                        if checked["reason"] == "urgent_payload_invalid"
                        else "urgent_source_changed")
            target = cards.urgent_thread_target(ledger, event, cfg)
            try:
                spec = json.loads(render["spec_json"])
            except (ValueError, TypeError):
                return "urgent_spec_invalid"
            # thread transports seal thread_notice; LINE WORKS posts to the room
            in_thread = presenter(render["transport"]).SOURCE_THREAD
            if (target is None or (spec["parts"].get("thread_notice") is True) != in_thread
                    or any(spec["delivery"].get(key) != value for key, value in target.items())):
                return "urgent_thread_changed"
    return None


def _begin_result(db, attempt) -> dict:
    """The durable grant/denial record a worker consumes once — it
    echoes the render identity fields so the worker can verify the
    grant still matches the spec file it claimed."""
    render = render_row(db, attempt["delivery_id"])
    granted = attempt["state"] == "granted"
    out = {"granted": granted, "command_id": attempt["begin_command_id"],
           "attempt_id": attempt["attempt_id"],
           "delivery_id": attempt["delivery_id"],
           "attempt_state": attempt["state"],
           "worker_id": attempt["worker_id"]}
    if render is not None:
        out.update(render_rev=render["render_rev"],
                   payload_hash=render["payload_hash"],
                   route_epoch=render["route_epoch"],
                   correlation=render["correlation"], op=render["op"])
        if render["transport"] in ("slack", "lineworks"):
            out.update(stored_scope(render))
    if not granted:
        out["error"] = attempt["error_code"] or attempt["state"]
    return out


def apply_transport_receipt(ledger, req, cfg, now=None) -> dict:
    """Commit a factual transport outcome before publishing any successor plan."""
    db = cards.connection(ledger)
    now = time.time() if now is None else now
    specs = []
    with transport_transaction(db):
        receipt = apply_transport_receipt_tx(ledger, req, cfg, now, specs)
    publish_transport_effects(ledger, specs, [], now)
    return receipt


def apply_transport_receipt_tx(ledger, req, cfg, now, specs) -> dict:
    """Settle the exact grant/render in a borrowed transaction without file publication."""
    db = cards.connection(ledger)
    attempt = db.execute(
        "SELECT * FROM notification_delivery_attempts "
        "WHERE attempt_id=?", (req["attempt_id"],)).fetchone()
    render = None
    if attempt is not None:
        render = render_row(db, attempt["delivery_id"])
    error = _receipt_check(attempt, render, req)
    if error:
        receipt = {"applied": False, "error": error,
                   "attempt_id": req["attempt_id"],
                   "delivery_id": req["delivery_id"]}
    else:
        prior = attempt["state"]
        result = req["result"]
        if prior in ("delivered", "not_sent"):
            # terminal already: same fact is idempotent, a different
            # fact is a conflict — never silently overwrite (§4)
            same = prior == result and (
                result != "delivered"
                or str(attempt["message_id"]) == str(req["message_id"]))
            if same and result == "delivered" and render["transport"] == "discord":
                _settle_file_group_members(db, render, "card", str(req["message_id"]),
                                          req["attempt_id"], req.get("files"), now)
                notify_parts.update_state(db, render["delivery_id"], now)
                for owner in db.execute("SELECT event_id FROM notification_intent_cards WHERE delivery_id=?",
                                        (render["delivery_id"],)).fetchall():
                    cards.complete_intent(db, owner["event_id"], now)
            receipt = {"applied": same,
                       "error": None if same else "attempt_conflict",
                       "conflict": not same,
                       "attempt_id": attempt["attempt_id"],
                       "delivery_id": attempt["delivery_id"],
                       "attempt_state": prior}
        else:
            settle_attempt_tx(db, attempt, render, result, now,
                            message_id=req.get("message_id"),
                            error_code=req.get("error_code"),
                            files=req.get("files"))
            receipt = {"applied": True, "attempt_id": attempt["attempt_id"],
                       "delivery_id": attempt["delivery_id"],
                       "attempt_state": result}
            if render["card_id"] is not None:
                # the successor plan must never undo the settled fact
                kept = len(specs)
                db.execute("SAVEPOINT receipt_successor")
                try:
                    cards.issue_render(db, render["card_id"], cfg, now, specs)
                except sqlite3.Error as exc:
                    if not isinstance(exc, (sqlite3.IntegrityError, sqlite3.DataError)):
                        raise  # transient storage failure: retry the whole receipt
                    failed = exc
                except Exception as exc:
                    failed = exc
                else:
                    failed = None
                if failed is not None:
                    db.execute("ROLLBACK TO receipt_successor")
                    del specs[kept:]
                    receipt["successor_error"] = f"crash:{type(failed).__name__}"
                db.execute("RELEASE receipt_successor")
    return receipt


def publish_transport_effects(ledger, specs, unlinks, now) -> None:
    """Publish only effects whose owning transport transaction has committed."""
    notify_spool.publish_committed(ledger, cards.connection(ledger), specs, now)
    for delivery_id, transport in unlinks:
        _unlink_spec(ledger, delivery_id, transport)


def _receipt_check(attempt, render, req) -> str | None:
    if attempt is None or render is None:
        return "unknown_attempt"
    if attempt["delivery_id"] != req["delivery_id"]:
        return "delivery_mismatch"
    err = _sealed_echo(render, req)
    if err:
        return err
    if req["result"] == "delivered" \
            and not isinstance(req.get("message_id"), str):
        return "message_id_required"
    if req["result"] == "not_sent" \
            and not req.get("error_code"):
        return "error_code_required"
    if files_echo_error(req):
        return "bad_files_echo"
    return None


def apply_thread_receipt(ledger, req, cfg, now=None) -> dict:
    """thread_receipt: thread creation is independent of the primary
    card delivery — failure here never resends the card."""
    db = cards.connection(ledger)
    now = time.time() if now is None else now
    with db:
        db.execute("BEGIN IMMEDIATE")
        render = render_row(db, req["delivery_id"])
        if render is None or render["card_id"] is None:
            return {"applied": False, "error": "unknown_delivery"}
        if render["transport"] != req.get("transport", "discord") \
                or (render["transport"] in ("slack", "lineworks")
                    and not scope_matches(render, req)):
            return {"applied": False, "error": "scope_mismatch"}
        card = card_row(db, render["card_id"])
        if card["message_id"] is not None \
                and str(req["message_id"]) != card["message_id"]:
            return {"applied": False, "error": "message_id_mismatch"}
        tid, err = req.get("thread_id"), req.get("error_code")
        if isinstance(tid, str) and tid:
            if card["thread_state"] == "deleted":
                state, thread_id = "deleted", card["thread_id"]
            else:
                state = "created"
                thread_id = card["thread_id"] or tid   # bind once
        elif err == "thread_deleted":
            state, thread_id = "deleted", card["thread_id"]
        else:
            state, thread_id = "failed", card["thread_id"]
        db.execute(
            "UPDATE notification_cards SET thread_id=?,thread_state=?,"
            "updated_at=? WHERE card_id=?",
            (thread_id, state, now, card["card_id"]))
        cards.mark_snapshot_dirty(db)
        return {"applied": True, "thread_state": state,
                "thread_id": thread_id}

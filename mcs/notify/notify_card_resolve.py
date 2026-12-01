"""人承認の通知カード決着（再結合・解決）を検証して適用する。"""
from __future__ import annotations

import json
import time
from mcs_requests import replay_receipt
from mcs_util import canonical, payload_hash, positive, valid_uuid
import notify_cards as cards
import notify_spool
import notify_journal
import notify_transport_settle
from notify_scope import card_projects, card_row, render_row, stored_scope, scope_fields, TRANSPORT_VERSIONS
from notify_recovery_guidance import UNKNOWN_ATTEMPT_BEYOND_HORIZON


_RESOLVE_RESULTS = ("mark_not_sent", "mark_delivered")


# receipt note for an operator-declared LINE WORKS remote absence
_LINEWORKS_ABSENT_LIMIT = "操作者の申告。未送信の確定ではなく、重複送信のリスクが残ります。"


def validate_card_resolve(req) -> str | None:
    """Dedicated validator — deliberately NOT routed through
    mcs_requests.validate (its positive project_id rule does not apply:
    the project set is derived from the stored render/coverage)."""
    if not isinstance(req, dict):
        return "bad_command"
    allowed = {"version", "cmd", "command_id", "actor", "human_confirmed",
               "reason", "delivery_id", "attempt_id", "result",
               "profile", "application_id", "guild_id", "channel_id",
               "message_id", "evidence"}
    tenant = req.get("version") in (2, 3)
    if tenant:
        allowed = (allowed - {"guild_id"}) | {"transport", "team_id"}
    if req.keys() - allowed:
        return "unknown_field"
    if req.get("cmd") != "ops.card_resolve":
        return "unknown_cmd"
    if type(req.get("version")) is not int or req["version"] not in (1, 2, 3):
        return "bad_version"
    if tenant and req.get("transport") != {2: "slack", 3: "lineworks"}[req["version"]]:
        return "bad_transport"
    if not valid_uuid(req.get("command_id")):
        return "bad_command_id"
    if req.get("human_confirmed") is not True:
        return "human_confirmation_required"
    from mcs_util import valid_text
    if not valid_text(req.get("actor"), 120):
        return "bad_actor"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    if not valid_uuid(req.get("delivery_id")):
        return "bad_delivery_id"
    if not valid_text(req.get("attempt_id"), 120):
        return "bad_attempt_id"
    if req.get("result") not in _RESOLVE_RESULTS:
        return "bad_result"
    for k in scope_fields(req["transport"] if tenant else "discord"):
        if not valid_text(req.get(k), 200):
            return f"bad_{k}"
    if req["result"] == "mark_delivered" \
            and not valid_text(req.get("message_id"), 64):
        return "bad_message_id"
    ev = req.get("evidence")
    if not isinstance(ev, dict) or not ev:
        return "bad_evidence"
    if not valid_text(ev.get("method"), 200):
        return "bad_evidence_method"
    if not valid_text(ev.get("ref"), 500):
        return "bad_evidence_ref"
    if req["result"] == "mark_not_sent":
        if ev.get("worker_stopped") is not True:
            return "worker_not_proven_stopped"
        # remote_absent: after a restore the journal alone cannot prove
        # non-delivery — the operator may instead attest the remote
        # channel lacks the message (checked against the remote itself)
        if ev.get("proof") not in ("no_journal_started", "api_rejected",
                                   "remote_absent"):
            return "bad_proof"
    return None


def apply_card_resolve(ledger, req, cfg=None, now=None) -> dict:
    """Operator-only recovery for an unsettled attempt. Verifies the
    stored grant/render/card scope and evidence, then runs the SAME
    shared settlement as a normal receipt — resolve never sends."""
    db = cards.connection(ledger)
    now = time.time() if now is None else now
    if cfg is None:
        try:
            import mcs_util
            cfg = mcs_util.load_config(mcs_util.CONF_PATH)
        except Exception:
            cfg = {}
    digest = payload_hash(req)
    specs = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        found, old = replay_receipt(db, req["command_id"], digest)
        if found:
            return old
        error = validate_card_resolve(req)
        receipt = {"kind": "ops.card_resolve", "command_id": req["command_id"],
                   "actor": req.get("actor"), "reason": req.get("reason"),
                   "delivery_id": req.get("delivery_id"),
                   "attempt_id": req.get("attempt_id"),
                   "processed_at": now}
        attempt = render = None
        hold = None
        if error is None:
            attempt = db.execute(
                "SELECT * FROM notification_delivery_attempts "
                "WHERE attempt_id=?", (req["attempt_id"],)).fetchone()
            render = render_row(db, req["delivery_id"]) \
                if attempt else None
            card = (card_row(db, render["card_id"])
                    if render is not None
                    and render["card_id"] is not None else None)
            error = _resolve_check(attempt, render, card, req)
            if error is None and attempt["state"] not in (
                    "delivered", "not_sent"):
                # the operator's proof never outranks the worker's own
                # witness — settling not_sent over a journaled send
                # would reissue it (double post)
                error = (_journal_contradiction(ledger, req)
                         or _horizon_hold_cannot_vouch(db, req))
            if error == "unknown_attempt":
                # the restore may have erased the attempt row — a
                # recorded restore hold is the operator's handle for
                # rebind/resume, verified against the scope reconcile
                # captured at hold time
                hold = db.execute(
                    "SELECT * FROM notification_restore_holds "
                    "WHERE delivery_id=? AND released_at IS NULL "
                    "ORDER BY hold_id DESC LIMIT 1",
                    (req["delivery_id"],)).fetchone()
                if hold is not None:
                    card = card_row(db, hold["card_id"]) \
                        if hold["card_id"] is not None else None
                    error = _rebind_check(hold, card, req)
                    if error is None:
                        error = _journal_contradiction(ledger, req)
        if error is None and hold is not None:
            survived = render_row(db, req["delivery_id"]) is not None
            _rebind_apply(db, req, hold, card, now)
            cards.release_holds(db, delivery_id=req["delivery_id"],
                                card_id=hold["card_id"],
                                command_id=req["command_id"], now=now)
            if survived and card is not None:
                # the same follow-up as an attempt-row resolve: the settled
                # render's card issues its next render once unfrozen
                cards.issue_render(db, card["card_id"], cfg, now, specs)
            receipt["scope"] = json.loads(hold["scope_json"] or "{}")
            receipt["projects"] = (
                [card["project_id"]]
                if card is not None and positive(card["project_id"])
                else [])
            receipt["outcome"] = "applied"
            receipt["attempt_state"] = (
                "delivered" if req["result"] == "mark_delivered"
                else "not_sent")
            receipt["rebound"] = True
        elif error is None:
            receipt["scope"] = stored_scope(render)
            receipt["projects"] = card_projects(db, render, card)
            if attempt["state"] in ("delivered", "not_sent"):
                same = (attempt["state"]
                        == ("delivered" if req["result"] == "mark_delivered"
                            else "not_sent")
                        and (req["result"] != "mark_delivered"
                             or str(attempt["message_id"]) == str(req["message_id"])))
                receipt["outcome"] = "applied" if same else "rejected"
                if not same:
                    receipt["error"] = "attempt_conflict"
                receipt["attempt_state"] = attempt["state"]
            else:
                result = ("delivered" if req["result"] == "mark_delivered"
                          else "not_sent")
                notify_transport_settle.settle_attempt_tx(db, attempt, render, result, now,
                                message_id=req.get("message_id"),
                                error_code=f"resolve:{req['result']}")
                receipt["outcome"] = "applied"
                receipt["attempt_state"] = result
                if card is not None:
                    cards.issue_render(db, card["card_id"], cfg, now, specs)
        else:
            receipt["outcome"] = "rejected"
            receipt["error"] = error
        if req.get("transport") == "lineworks" and req.get("evidence", {}).get("proof") == "remote_absent":
            receipt["evidence_limit"] = _LINEWORKS_ABSENT_LIMIT
        db.execute(
            "INSERT INTO command_receipts VALUES(?,?,?,?,?,?,?)",
            (req["command_id"], digest, None, None,
             receipt["outcome"], canonical(receipt).decode(), now))
        cards.mark_snapshot_dirty(db)
    notify_spool.publish_committed(ledger, db, specs, now)
    return receipt


def hold_events(hold) -> list[int] | None:
    """The outbox event ids a restore hold quarantined, or None when the
    stored list is not exactly a JSON list of positive event ids. The one
    reading shared by authorization and the rebind writes: a malformed
    entry is never skipped, coerced or partly honoured."""
    try:
        events = json.loads(hold["events_json"] or "[]")
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(events, list) or not all(positive(e) for e in events):
        return None
    return events


def _rebind_check(hold, card, req) -> str | None:
    """Verify an attempt-lost resolve against the scope reconcile
    captured when it held the scope — the render row is gone, so the
    hold record is the identity witness. A hold with no attempt (a
    render that never began, held because the journal cannot vouch
    for its backup) is named by its delivery_id instead, and needs proof
    independent of the journal — the rows that could witness its send
    may be the ones compacted away."""
    if (hold["attempt_id"] if hold["attempt_id"] is not None
            else hold["delivery_id"]) != req["attempt_id"]:
        return "attempt_mismatch"
    if hold["attempt_id"] is None and req["result"] == "mark_not_sent" \
            and req["evidence"].get("proof") == "no_journal_started":
        return "journal_cannot_vouch"
    if hold_events(hold) is None:
        return "hold_events_corrupt"
    try:
        scope = json.loads(hold["scope_json"] or "{}")
    except (ValueError, TypeError, RecursionError):
        return "hold_scope_corrupt"
    if not isinstance(scope, dict):
        return "hold_scope_corrupt"
    transport = scope.get("transport", "discord")
    if not isinstance(transport, str):
        return "hold_scope_corrupt"
    if TRANSPORT_VERSIONS.get(transport) != req.get("version") \
            or transport != req.get("transport", "discord"):
        return "scope_mismatch"
    for k in scope_fields(transport):
        if scope.get(k) != req.get(k):
            return "scope_mismatch"
    if req["result"] == "mark_delivered" and card is not None \
            and card["message_id"] is not None \
            and str(card["message_id"]) != str(req["message_id"]):
        return "message_id_conflict"
    return None


def _rebind_apply(db, req, hold, card, now) -> None:
    """Operator-verified settlement for a scope whose attempt row the
    restore erased. mark_delivered rebinds the card to the proven
    remote message (never resends); mark_not_sent proves the remote is
    absent and returns the card/events to the sendable queue."""
    delivered = req["result"] == "mark_delivered"
    render = render_row(db, req["delivery_id"])
    if render is not None:
        # A surviving render still owns the part plan and fan-out coverage.
        # The operator proves this card's result, never its sibling cards.
        notify_transport_settle.settle_attempt_tx(db, {"attempt_id": req["attempt_id"]}, render,
                        "delivered" if delivered else "not_sent", now,
                        message_id=req.get("message_id") if delivered else None,
                        error_code=f"resolve:{req['result']}")
        return
    if card is not None and card["delivery_state"] == "revoked":
        # a revocation is permanent (the shared settle contract): a proven
        # delivery only binds the remote message the revoke must delete
        if delivered and card["message_id"] is None:
            db.execute(
                "UPDATE notification_cards SET message_id=?,updated_at=? "
                "WHERE card_id=?", (str(req["message_id"]), now, card["card_id"]))
    elif card is not None:
        if delivered:
            db.execute(
                "UPDATE notification_cards SET message_id=?,"
                "delivery_state='delivered',applied_render_rev="
                "MAX(applied_render_rev,desired_render_rev),"
                "last_delivery_error=NULL,updated_at=? WHERE card_id=?",
                (str(req["message_id"]), now, card["card_id"]))
        else:
            db.execute(
                "UPDATE notification_cards SET delivery_state='pending',"
                "last_delivery_error=?,updated_at=? WHERE card_id=?",
                (f"resolve:{req['result']}", now, card["card_id"]))
    db.execute(
        "UPDATE notification_renders SET state=?,updated_at=? "
        "WHERE delivery_id=? AND state='held'",
        ("delivered" if delivered else "not_sent",
         now, req["delivery_id"]))
    # _rebind_check refused a hold whose list is not positive ids
    for eid in hold_events(hold) or []:
        if delivered:
            # the remote card exists — the intent's work is done
            db.execute(
                "UPDATE notify_outbox SET state='accepted',"
                "next_try=NULL,updated_at=? WHERE event_id=? "
                "AND state='failed'", (now, eid))
        else:
            db.execute(
                "UPDATE notify_outbox SET state='pending',next_try=?,"
                "updated_at=? WHERE event_id=? AND state='failed' "
                "AND next_try IS NULL", (now, now, eid))


def _resolve_check(attempt, render, card, req) -> str | None:
    if attempt is None:
        return "unknown_attempt"
    if render is None or attempt["delivery_id"] != req["delivery_id"]:
        return "delivery_mismatch"
    if render["transport"] != req.get("transport", "discord"):
        return "scope_mismatch"
    for k in scope_fields(render["transport"]):
        if render[k] != req.get(k):
            return "scope_mismatch"
    # create binds a discovered message once; update/revoke must
    # match the message the card already knows
    if req["result"] == "mark_delivered" and card is not None \
            and render["op"] != "create" \
            and card.get("message_id") is not None \
            and str(req["message_id"]) != card["message_id"]:
        return "message_id_mismatch"
    return None


def _horizon_hold_cannot_vouch(db, req) -> str | None:
    """An attempt row held after a restore past the journal horizon needs
    proof independent of the journal, like an attempt-less hold
    (_rebind_check): the rows that could witness its send may be compacted."""
    if req["result"] == "mark_not_sent" \
            and req["evidence"].get("proof") == "no_journal_started" \
            and db.execute(
                "SELECT 1 FROM notification_restore_holds WHERE attempt_id=? "
                "AND delivery_id=? AND reason=? AND released_at IS NULL",
                (req["attempt_id"], req["delivery_id"],
                 UNKNOWN_ATTEMPT_BEYOND_HORIZON)).fetchone():
        return "journal_cannot_vouch"
    return None


def _journal_contradiction(ledger, req) -> str | None:
    """Check an attempt-row resolve against the delivery journal (the
    same scan post-restore reconcile trusts). A delivered ``result``
    refutes any mark_not_sent and pins mark_delivered's message id; a
    ``started`` row or a tainted journal (a corrupt line could hide
    one) refutes the ``no_journal_started`` proof. An unreadable
    journal proves nothing — fail closed."""
    if (req["result"] == "mark_not_sent"
            and req["evidence"].get("proof") == "no_journal_started"
            and cards.connection(ledger).execute(
                "SELECT 1 FROM notification_restore_holds WHERE "
                "released_at IS NULL AND reason=? "
                "AND (attempt_id IS ? OR delivery_id IS ?) LIMIT 1",
                ("unknown_attempt:beyond_horizon",
                 req["attempt_id"], req["delivery_id"])).fetchone()):
        # the recorded hold marks a scope the journal's capped horizon may
        # already have compacted away — its absence of a started row
        # vouches for nothing; an external proof is required
        return "journal_cannot_vouch"
    root = notify_spool.data_root(ledger)
    try:
        notify_spool.ensure_dirs(root)
        attempts, incomplete = notify_journal.scan_journals(
            notify_spool.notify_dirs(root))
    except OSError:
        return "journal_unverifiable"
    rec = attempts.get(req["attempt_id"]) or {"rows": [], "tainted": False}
    rows = list(rec["rows"])
    for aid, record in attempts.items():
        if aid != req["attempt_id"]:
            rows.extend(row for row in record["rows"]
                        if row.get("delivery_id") == req["delivery_id"] and row.get("part_id"))
    delivered = [r for r in rows if r.get("phase") == "result"
                 and r.get("result") == "delivered"]
    if req["result"] == "mark_delivered":
        # a delivered row that recorded no message id witnesses the send
        # but cannot contradict the operator's id
        ids = {str(r["message_id"]) for r in delivered
               if not r.get("part_id") and r.get("message_id") not in (None, "")}
        return "message_id_mismatch" \
            if ids - {str(req["message_id"])} else None
    if (delivered or any(r.get("part_id") not in (None, "", "card")
                         and r.get("phase") == "started" for r in rows)
            or cards.connection(ledger).execute(
                "SELECT 1 FROM notification_render_parts WHERE delivery_id=? "
                "AND (state='delivered' OR (kind!='card' AND state='unknown')) LIMIT 1",
                (req["delivery_id"],)).fetchone()):
        return "journal_contradicts_proof"
    if req["evidence"].get("proof") == "no_journal_started" and (
            any(r.get("phase") == "started" for r in rows)
            or rec["tainted"] or incomplete):
        return "journal_contradicts_proof"
    return None

"""通知パート単位の配送受領を検証し、決着させる。"""
from __future__ import annotations

import sqlite3
import time
import notify_cards as cards
import notify_parts
from notify_scope import card_row, render_row
from notify_transport_settle import _sealed_echo, _settle_discord_group_members, _settle_file_group_members, _settle_group_dependents, files_echo_error


def _discord_group_part_error(db, render, part, req) -> str | None:
    """Operator resolution inside a discord ``file_group``: the spec was
    already hash-verified at seal, so this re-checks the live binding —
    for an anchor, the manifest entry plus every member row consistent
    with it; for a member, its own sealed identity. Both require the
    group surface part delivered, and ``delivered`` requires the
    supplied remote id to equal the surface message id. Anything less
    stays unresolved."""
    try:
        from adapters.common import spec as _spec
        from mcs_util import strict_json
        spec = _spec.validate(strict_json(render["spec_json"]))
        manifest = spec["parts"]["manifest"]
        by_id = {p["part_id"]: p for p in manifest}
        anchor = next((p for p in manifest
                       if p.get("kind") == "file_group"
                       and p.get("part_id") == part["part_id"]), None)
        member_of = next((p for p in manifest
                          if p.get("kind") == "file_group"
                          and part["part_id"] in (p.get("members") or ())),
                         None)
        if anchor is not None:
            if not anchor.get("surface") or not anchor.get("members") \
                    or anchor.get("sha256") != part["payload_sha256"]:
                return "file_group_identity_unverified"
        elif member_of is not None:
            return "file_group_anchor_required"
        else:
            return None
        surface = db.execute(
            "SELECT * FROM notification_render_parts WHERE delivery_id=? "
            "AND part_id=?",
            (render["delivery_id"], anchor["surface"])
        ).fetchone()
        if surface is None or surface["state"] != "delivered" \
                or not isinstance(surface["remote_id"], str) \
                or not surface["remote_id"]:
            return "file_group_identity_unverified"
        if req["result"] == "delivered" \
                and req.get("remote_id") != surface["remote_id"]:
            return "file_group_identity_unverified"
        for mid in anchor["members"]:
            member = by_id.get(mid)
            row = db.execute(
                "SELECT * FROM notification_render_parts "
                "WHERE delivery_id=? AND part_id=?",
                (render["delivery_id"], mid)).fetchone() \
                if member is not None else None
            if member is None or row is None \
                    or member.get("kind") != "attachment_part" \
                    or row["kind"] != "attachment_part" \
                    or row["state"] not in ("pending", "unknown",
                                            "delivered") \
                    or any(row[column] != member.get(key)
                           for column, key in (
                        ("idx", "index"),
                        ("attachment_id", "attachment_id"),
                        ("payload_sha256", "sha256"),
                        ("bytes", "bytes"), ("name", "name"))):
                return "file_group_dependencies_unverified"
        if req.get("result") in ("delivered", "mark_delivered"):
            evidence = req.get("files", (req.get("evidence") or {}).get("files"))
            if files_echo_error({"files": evidence}):
                return "file_group_identity_unverified"
            members = [by_id[mid] for mid in anchor["members"]]
            from adapters.common.spec import discord_file_name
            if len(evidence) != len(members) or any(
                    f["part_id"] != member["part_id"] or f["bytes"] != member["bytes"]
                    or f["wire_name"] != discord_file_name(member)
                    for f, member in zip(evidence, members)):
                return "file_group_identity_unverified"
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return "file_group_identity_unverified"
    return None


def apply_part_receipt(ledger, req, cfg, now=None, *, issue_successor=True) -> dict:
    """Settle one sealed part receipt in an owned transaction on the borrowed connection.

    When the settlement is the part's first state transition and no part of
    its card is in flight any more, the successor render is issued inside a
    savepoint like the card-attempt receipt, and its effects publish only
    after the commit. Restore reconcile passes ``issue_successor=False``:
    the rebuild sweep owns planning there, never one receipt."""
    db = cards.connection(ledger)
    now = time.time() if now is None else now
    specs = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        before = db.execute(
            "SELECT state FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
            (req["delivery_id"], req["part_id"])).fetchone()
        prior_state = before["state"] if before is not None else None
        receipt = settle_part_receipt(db, req, now)
        if receipt.get("applied") and issue_successor:
            after = db.execute(
                "SELECT state FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
                (req["delivery_id"], req["part_id"])).fetchone()
            render = render_row(db, req["delivery_id"])
            # only the first state transition renders: an idempotent resend
            # settles 'applied' without changing anything
            if (after is not None and after["state"] != prior_state
                    and render is not None and render["card_id"] is not None):
                import notify_card_state
                held = db.execute(
                    "SELECT 1 FROM notification_renders r JOIN notification_render_parts p "
                    "ON p.delivery_id=r.delivery_id WHERE r.card_id=? AND p.state='held' LIMIT 1",
                    (render["card_id"],)).fetchone() is not None
                # 'held' is not in flight, but an unproven/operator-held part must
                # never replan from a receipt — the sweep owns that decision
                if not held and not notify_card_state._card_parts_in_flight(db, render["card_id"]):
                    import notify_card_renders
                    kept = len(specs)
                    db.execute("SAVEPOINT receipt_successor")
                    try:
                        notify_card_renders.issue_render(db, render["card_id"], cfg, now, specs)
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
    if specs:
        import notify_transport
        notify_transport.publish_transport_effects(ledger, specs, [], now)
    return receipt


def settle_part_receipt(db, req, now) -> dict:
    """Settle a non-card part inside the caller's transaction; never commit or close db.

    The receipt must echo the sealed part identity. A failed thread holds its
    dependents; primary card settlement remains owned by transport_receipt.
    """
    render = render_row(db, req["delivery_id"])
    part = db.execute(
        "SELECT * FROM notification_render_parts WHERE delivery_id=? "
        "AND part_id=?",
        (req["delivery_id"], req["part_id"])).fetchone() \
        if render is not None else None
    error = _part_receipt_check(db, render, part, req)
    if error:
        receipt = {"applied": False, "error": error,
                   "delivery_id": req["delivery_id"],
                   "part_id": req["part_id"]}
    elif part["state"] == "unknown" and req["result"] == "not_sent" \
            and req.get("error_code") == "channel_external_shared":
        # UUID-order receipt draining can deliver an older external-share
        # refusal after a newer attempt already became honestly unknown.
        # Never erase that unknown back into an operator hold.
        receipt = {"applied": False, "error": "part_conflict",
                   "delivery_id": render["delivery_id"],
                   "part_id": part["part_id"],
                   "part_state": part["state"],
                   "parts_state": notify_parts.rollup_state(
                       db, render["delivery_id"])}
    elif part["state"] in ("delivered", "not_sent") or (
            part["state"] == "held" and part["error_code"] not in
            (None, "card_revoked", "channel_external_shared")):
        # terminal already: same fact is idempotent, a different
        # fact is a conflict — never silently overwrite
        prior = part["state"]
        same = prior == req["result"] and (
            req["result"] != "delivered"
            or str(part["remote_id"]) == str(req["remote_id"]))
        if (same and req["result"] == "delivered" and render["transport"] == "discord"
                and req.get("attempt_id") == part["attempt_id"]):
            _settle_file_group_members(db, render, part["part_id"], str(req["remote_id"]),
                                      req["attempt_id"], req.get("files"), now)
            notify_parts.update_state(db, render["delivery_id"], now)
        receipt = {"applied": same,
                   "error": None if same else "part_conflict",
                   "delivery_id": render["delivery_id"],
                   "part_id": part["part_id"],
                   "part_state": prior,
                   "parts_state": notify_parts.rollup_state(
                       db, render["delivery_id"])}
    else:
        part_was_external_hold = part["state"] == "held" \
            and part["error_code"] == "channel_external_shared"
        stored_result = "held" if req["result"] == "not_sent" \
            and req.get("error_code") == "channel_external_shared" else req["result"]
        db.execute(
            "UPDATE notification_render_parts SET state=?,"
            "remote_id=?,error_code=?,attempt_id=?,updated_at=? "
            "WHERE delivery_id=? AND part_id=?",
            (stored_result, req.get("remote_id"),
             req.get("error_code"), req.get("attempt_id"), now,
             render["delivery_id"], part["part_id"]))
        if part_was_external_hold and req.get("error_code") != "channel_external_shared":
            # Only the group anchor can stay behind after its member retry is
            # blocked. Broadly clearing body/attachment holds here is racy:
            # UUID-order draining can apply an older private receipt after a
            # newer external re-hold and wrongly reopen that part.
            db.execute(
                "UPDATE notification_render_parts SET state='pending',error_code=NULL,"
                "updated_at=? WHERE delivery_id=? AND kind='file_group' AND state='held' "
                "AND error_code='channel_external_shared'",
                (now, render["delivery_id"]))
        if '"file_group"' in (render["spec_json"] or ""):
            if render["transport"] == "discord" and part["kind"] == "body_part":
                # group parts a restore left without this surface's attempt
                # take it now, so this receipt settles them as it would have
                import notify_reconcile
                notify_reconcile.promote_group_parts(db, now, render["delivery_id"])
            if req["result"] == "delivered":
                # a body_part surface's file group fans out from this
                # same receipt — members and the anchor settle with this
                # message id inside this transaction
                _settle_file_group_members(
                    db, render, part["part_id"], str(req.get("remote_id")),
                    req.get("attempt_id"), req.get("files"), now)
            elif part["kind"] == "body_part":
                # a failed surface leaves its group unproven — propagate
                # the factual state so members resolve or re-plan
                _settle_group_dependents(
                    db, render, part["part_id"], req["result"],
                    req.get("attempt_id"), req.get("error_code"), now)
        if part["kind"] == "file_group" \
                and render["transport"] == "discord":
            # an operator-resolved discord group anchor fans out to its
            # members in this same transaction — identity was verified
            # by _discord_group_anchor_error before any write
            if req["result"] == "delivered":
                _settle_file_group_members(db, render, part["name"],
                    req.get("remote_id"), req.get("attempt_id"), req.get("files"), now)
            else:
                _settle_discord_group_members(
                    db, render, part["part_id"], req["result"],
                    req.get("remote_id"), req.get("attempt_id"),
                    req.get("error_code"), now)
        if req["result"] == "not_sent" \
                and req.get("error_code") == "channel_external_shared":
            # The channel-wide hold applies to every later dependent part,
            # whether the first refused part was the thread check or a body.
            db.execute(
                "UPDATE notification_render_parts SET state='held',"
                "error_code=?,updated_at=? WHERE delivery_id=? AND idx>? "
                "AND state='pending' AND kind IN "
                "('body_part','attachment_part','file_group')",
                (req["error_code"], now, render["delivery_id"], part["idx"]))
        if part["kind"] == "thread":
            # the durable path carries the card's thread binding —
            # same contract apply_thread_receipt holds for legacy
            # renders: bind once, a deleted thread never rebinds
            card = card_row(db, render["card_id"]) \
                if render["card_id"] is not None else None
            if card is not None:
                tid = req.get("remote_id")
                if req["result"] == "delivered" and tid:
                    state, thread_id = ("deleted", card["thread_id"]) \
                        if card["thread_state"] == "deleted" \
                        else ("created",
                              card["thread_id"] or str(tid))
                elif req["result"] == "unknown" or (
                        req["result"] == "not_sent"
                        and req.get("error_code") == "channel_external_shared"):
                    state, thread_id = (card["thread_state"],
                                        card["thread_id"])
                else:
                    state, thread_id = "failed", card["thread_id"]
                db.execute(
                    "UPDATE notification_cards SET thread_id=?,"
                    "thread_state=?,updated_at=? WHERE card_id=?",
                    (thread_id, state, now, card["card_id"]))
            if req["result"] != "delivered":
                # a failed/absent thread blocks every dependent
                # part — they were never attempted, so 'held',
                # never 'not_sent'
                db.execute(
                    "UPDATE notification_render_parts SET state='held',"
                    "error_code=?,updated_at=? WHERE delivery_id=? AND idx>? "
                    "AND (state='pending' OR (state='held' AND error_code='channel_external_shared')) "
                    "AND kind IN "
                    "('body_part','attachment_part','file_group')",
                    (req.get("error_code") if req.get("error_code") == "channel_external_shared" else None,
                     now, render["delivery_id"], part["idx"]))
            if req["result"] == "not_sent" \
                    and req.get("error_code") != "channel_external_shared":
                # a failed thread never carries these files and the
                # next render is card-only — hand each held file to
                # the text followup (deduped per attachment). An external-share
                # hold never attempted the thread, so it is not that failure.
                from attachment_followups import enqueue_attachment_followup_tx
                for row in db.execute(
                        "SELECT p.attachment_id,m.project_id,m.message_id "
                        "FROM notification_render_parts p "
                        "JOIN attachments a ON a.attachment_id=p.attachment_id "
                        "JOIN messages m ON m.message_id=a.message_id "
                        "WHERE p.delivery_id=? AND p.kind='attachment_part' "
                        "AND p.state='held' AND p.error_code IS NOT 'card_revoked' AND NOT EXISTS("
                        "SELECT 1 FROM notification_render_parts d "
                        "WHERE d.attachment_id=p.attachment_id "
                        "AND d.kind='attachment_part' AND d.state='delivered')",
                        (render["delivery_id"],)).fetchall():
                    enqueue_attachment_followup_tx(
                        db, row["attachment_id"], row["project_id"],
                        row["message_id"], now)
        receipt = {"applied": True,
                   "delivery_id": render["delivery_id"],
                   "part_id": part["part_id"],
                   "part_state": stored_result,
                   "parts_state": notify_parts.update_state(
                       db, render["delivery_id"], now)}
    if receipt.get("applied") and render is not None and part is not None \
            and part["kind"] in ("attachment_part", "thread", "file_group", "body_part"):
        for owner in db.execute(
                "SELECT ic.event_id FROM notification_intent_cards ic "
                "JOIN notify_outbox o ON o.event_id=ic.event_id "
                "WHERE ic.delivery_id=? AND o.kind='attachment_followup'",
                (render["delivery_id"],)).fetchall():
            cards.complete_intent(db, owner["event_id"], now)
    if receipt.get("applied") and render is not None and part is not None \
            and req["result"] in ("delivered", "not_sent"):
        # part-confirmed evidence: only this exact part scope releases —
        # never the parent's or a sibling part's hold, and never on an
        # 'unknown' outcome, which proves nothing.
        cards.release_holds(
            db, attempt_id=f"p:{render['delivery_id'].replace('-', '')}:{part['part_id']}",
            command_id=req.get("command_id") or f"settle_part:{req['result']}", now=now)
    cards.mark_snapshot_dirty(db)
    return receipt


def _part_receipt_check(db, render, part, req) -> str | None:
    if render is None:
        return "unknown_delivery"
    if part is None:
        return "unknown_part"
    if part["kind"] == "card":
        return "card_part_excluded"
    err = _sealed_echo(render, req)
    if err:
        return err
    if part["state"] == "held" and part["error_code"] in (None, "card_revoked"):
        expected = f"p:{render['delivery_id'].replace('-', '')}:{part['part_id']}"
        if req.get("attempt_id") != expected or part["attempt_id"] not in (None, expected):
            return "attempt_mismatch"
        card = card_row(db, render["card_id"]) if render["card_id"] is not None else None
        revoked = card is not None and card["delivery_state"] == "revoked"
        if part["error_code"] == "card_revoked":
            # revoke held a part the worker may already have been sending:
            # its own sealed attempt records the fact; the card stays revoked
            if not revoked or render["state"] not in ("sending", "delivered", "unknown"):
                return "part_conflict"
        elif render["state"] not in ("delivered", "unknown") or revoked:
            return "part_conflict"
    if req["result"] == "delivered" \
            and not (isinstance(req.get("remote_id"), str)
                     and req["remote_id"]):
        return "remote_id_required"
    if req["result"] == "not_sent" and not req.get("error_code"):
        return "error_code_required"
    if files_echo_error(req):
        return "bad_files_echo"
    if render["transport"] == "discord" \
            and '"file_group"' in (render["spec_json"] or ""):
        if (part["kind"] == "body_part" and part["attempt_id"] is not None
                and part["attempt_id"] != req.get("attempt_id")):
            return "attempt_mismatch"
        return _discord_group_part_error(db, render, part, req)
    return None

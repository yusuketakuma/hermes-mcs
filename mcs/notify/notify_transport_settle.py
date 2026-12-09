"""配送試行の結果を記録し、ファイル群と依存パートの決着を確定する。"""
from __future__ import annotations

import json
import notify_cards as cards
import notify_parts
from notify_scope import card_row, scope_matches


# receipt error_codes proving the bound Discord message no longer
# exists — an update/revoke against it must never retry as-is
MESSAGE_GONE = frozenset(
    {"http_404", "http_410", "unknown_message", "message_deleted",
     "gone"})


def _not_sent_state(db, card, render, error_code):
    """(delivery_state, unbind_message_id) after a factual not_sent.

    - update/revoke reporting the bound message provably gone unbinds it:
      revoke reaches its goal (stays revoked), update becomes
      message_deleted so the next render re-creates rather than PATCHing
      a ghost forever.
    - a revoked card keeps its intent until the resend budget is spent.
    - a failed create stays pending (nothing was ever posted); a failed
      update on a live card keeps 'delivered' (old content still stands).
    - MAX_RESEND real failures suspend auto-retry as update_failed."""
    cur = card["delivery_state"]
    gone = render["op"] in ("update", "revoke") \
        and isinstance(error_code, str) and error_code in MESSAGE_GONE
    if cur == "revoked":
        state = "revoked"   # goal achieved iff gone, else retry pending
        if gone:
            return state, True
        # Failure never revives a revoked card. Issuance enforces the
        # retry budget while preserving the permanent revocation decision.
        return state, False
    if gone:
        return "message_deleted", True
    if cards.resend_exhausted(db, card["card_id"]):
        return "update_failed", False
    if render["op"] == "create":
        return "pending", False
    return cur, False


def _settle_file_group_members(db, render, surface, remote_id,
                               attempt_id, files, now) -> bool:
    """Discord file_group fan-out inside the caller's transaction: the
    surface's factual receipt proves every member file in one HTTP
    call, so each member — and the group anchor — settles delivered
    with ``remote_id`` = the surface message id. The echo is
    re-verified against the sealed manifest: exact member set, order,
    bytes, wire-name binding and unique file ids; malformed evidence
    settles the group unknown, never delivered."""
    try:
        manifest = json.loads(render["spec_json"])["parts"]["manifest"]
    except (KeyError, TypeError, ValueError):
        manifest = []
    group = next((p for p in manifest
                  if p.get("kind") == "file_group"
                  and p.get("surface") == surface), None)
    if group is None:
        return False
    if render["state"] == "cancelled":
        return False
    by_id = {p["part_id"]: p for p in manifest}
    members = [by_id[m] for m in group.get("members") or () if m in by_id]
    ok = isinstance(files, list) and len(files) == len(members)
    from adapters.common.spec import discord_file_name
    seen_files = set()
    if ok:
        for m, f in zip(members, files):
            fid = f.get("remote_file_id") if isinstance(f, dict) else None
            if (not isinstance(f, dict)
                    or f.get("part_id") != m["part_id"]
                    or f.get("bytes") != m.get("bytes")
                    or f.get("wire_name") != discord_file_name(m)
                    or not isinstance(fid, str) or not fid
                    or fid in seen_files):
                ok = False
                break
            seen_files.add(fid)
    pids = [m["part_id"] for m in members] + [group["part_id"]]
    if ok:
        for pid in pids:
            file_id = next((f["remote_file_id"] for f in files if f["part_id"] == pid), None)
            db.execute(
                "UPDATE notification_render_parts SET state='delivered',error_code=NULL,"
                "remote_id=?,remote_file_id=?,attempt_id=?,updated_at=? "
                "WHERE delivery_id=? AND part_id=? AND "
                "(state='pending' OR (state IN ('held','unknown') AND attempt_id=?) "
                "OR (state='held' AND error_code='card_revoked' AND attempt_id IS NULL))",
                (remote_id, file_id, attempt_id, now, render["delivery_id"], pid, attempt_id))
        return all(db.execute(
            "SELECT state='delivered' AND remote_id=? AND attempt_id=? "
            "FROM notification_render_parts WHERE delivery_id=? AND part_id=?",
            (remote_id, attempt_id, render["delivery_id"], pid)).fetchone()[0] for pid in pids)
    for pid in pids:
        db.execute(
            "UPDATE notification_render_parts SET state='unknown',"
            "error_code='file_group_unverified',attempt_id=?,updated_at=? "
            "WHERE delivery_id=? AND part_id=? AND state='pending'",
            (attempt_id, now, render["delivery_id"], pid))
    return False


def _settle_group_dependents(db, render, surface, result, attempt_id,
                             error_code, now):
    """A body_part surface that did not deliver leaves its group
    unproven: members and the anchor take the surface's factual state
    inside this transaction — ``unknown`` stays human-resolvable (the
    settling attempt id is recorded), ``not_sent`` is honest — instead
    of pending forever with no wire attempt of their own."""
    try:
        manifest = json.loads(render["spec_json"])["parts"]["manifest"]
    except (KeyError, TypeError, ValueError):
        return
    group = next((p for p in manifest
                  if p.get("kind") == "file_group"
                  and p.get("surface") == surface), None)
    if group is None:
        return
    if render["state"] == "cancelled":
        return
    by_id = {p["part_id"]: p for p in manifest}
    pids = [m for m in group.get("members") or () if m in by_id]
    pids.append(group["part_id"])
    for pid in pids:
        db.execute(
            "UPDATE notification_render_parts SET state=?,remote_id=NULL,remote_file_id=NULL,"
            "error_code=?,attempt_id=?,updated_at=? "
            "WHERE delivery_id=? AND part_id=? AND (state='pending' "
            "OR (state IN ('unknown','held') AND attempt_id=?) "
            "OR (state='held' AND error_code='card_revoked' AND attempt_id IS NULL))",
            (result, error_code, attempt_id, now,
             render["delivery_id"], pid, attempt_id))


def _settle_discord_group_members(db, render, group_part_id, result,
                                  remote_id, attempt_id, error_code, now):
    """Fan a resolved discord group anchor out to its members inside the
    caller's transaction. ``delivered`` requires the surface-verified
    remote id checked by ``_discord_group_anchor_error``; ``not_sent``
    marks members honestly unsent so the next render can re-plan."""
    try:
        manifest = json.loads(render["spec_json"])["parts"]["manifest"]
    except (KeyError, TypeError, ValueError):
        return
    group = next((p for p in manifest
                  if p.get("kind") == "file_group"
                  and p.get("part_id") == group_part_id), None)
    if group is None:
        return
    by_id = {p["part_id"]: p for p in manifest}
    for mid in group.get("members") or ():
        if mid not in by_id:
            continue
        db.execute(
            "UPDATE notification_render_parts SET state=?,remote_id=?,"
            "error_code=?,attempt_id=?,updated_at=? "
            "WHERE delivery_id=? AND part_id=? "
            "AND state IN ('pending','unknown','held')",
            (result, remote_id if result == "delivered" else None,
             error_code, attempt_id, now,
             render["delivery_id"], mid))


def settle_attempt_tx(db, attempt, render, result, now,
                      message_id=None, error_code=None,
                      files=None) -> dict:
    """Settle factual state on borrowed db inside the caller's transaction.

    Never begin, commit, close, publish or send; the validated outer receipt
    or recovery operation owns those boundaries. The input render/attempt
    rows are read only; the card dict is loaded locally. State updates cover every
    dependent: render state, card message binding, coverage rows, and
    each owning intent's completion. A cancelled render's late success
    records the fact (message binding, applied rev) without reviving the
    cancelled render or rolling back a newer one."""
    aid = attempt["attempt_id"]
    card = (card_row(db, render["card_id"])
            if render["card_id"] is not None else None)
    operator_hold = result == "not_sent" and error_code == "channel_external_shared"
    db.execute(
        "UPDATE notification_delivery_attempts SET state=?,"
        "message_id=?,error_code=?,finished_at=? WHERE attempt_id=?",
        (result, message_id, error_code, now, aid))
    # the 'card' part mirrors the attempt's factual outcome — card
    # success alone never completes the sealed part plan (T7)
    db.execute(
        "UPDATE notification_render_parts SET state=?,remote_id=?,"
        "error_code=?,attempt_id=?,updated_at=? WHERE delivery_id=? "
        "AND part_id='card'",
        ("held" if operator_hold else result, message_id, error_code, aid, now,
         render["delivery_id"]))
    if result != "delivered":
        if render["transport"] == "discord":
            _settle_group_dependents(db, render, "card", result, aid, error_code, now)
        # dependent parts have nothing to attach to — 'held' honestly
        # marks them planned-but-blocked instead of pending forever
        if operator_hold:
            db.execute(
                "UPDATE notification_render_parts SET state='held',error_code=?,"
                "updated_at=? WHERE delivery_id=? AND state='pending' "
                "AND kind IN ('thread','body_part','attachment_part','file_group')",
                (error_code, now, render["delivery_id"]))
        else:
            db.execute(
                "UPDATE notification_render_parts SET state='held',"
                "updated_at=? WHERE delivery_id=? AND state='pending' "
                "AND kind IN ('thread','body_part','attachment_part','file_group')",
                (now, render["delivery_id"]))
    elif '"file_group"' in (render["spec_json"] or ""):
        # the card surface's file group fans out from this same
        # factual receipt — members and the anchor settle with the
        # card message id, never a second wire attempt; a delivered
        # surface without a provable echo leaves them unknown
        _settle_file_group_members(
            db, render, "card", str(message_id), aid, files, now)
    notify_parts.update_state(db, render["delivery_id"], now)
    if render["state"] != "cancelled":
        db.execute(
            "UPDATE notification_renders SET state=?,updated_at=? "
            "WHERE delivery_id=?",
            ("held" if operator_hold else result, now, render["delivery_id"]))
    if result == "delivered" and card is not None:
        applied = card["applied_render_rev"]
        conflict = False
        if render["op"] == "create":
            if card["message_id"] is None:
                db.execute(
                    """UPDATE notification_cards SET message_id=?,
                         profile=?,application_id=?,guild_id=?,
                         channel_id=?,transport=?,team_id=?,updated_at=? WHERE card_id=?""",
                    (str(message_id), render["profile"],
                     render["application_id"], render["guild_id"],
                     render["channel_id"], render["transport"], render["team_id"],
                     now, card["card_id"]))
                card["message_id"] = str(message_id)
            elif card["message_id"] != str(message_id):
                conflict = True
        elif card["message_id"] is not None \
                and str(message_id) != card["message_id"]:
            conflict = True
        if conflict:
            db.execute(
                "UPDATE notification_cards SET delivery_state="
                "'delivery_unknown',last_delivery_error=?,updated_at=? "
                "WHERE card_id=?",
                ("message_id_conflict", now, card["card_id"]))
        else:
            new_applied = max(applied, render["render_rev"])
            state = card["delivery_state"]
            if state not in ("revoked",):
                state = "delivered"
            db.execute(
                """UPDATE notification_cards SET applied_render_rev=?,
                     delivery_state=?,last_delivery_error=NULL,updated_at=?
                   WHERE card_id=?""",
                (new_applied, state, now, card["card_id"]))
        cov = "delivered"
    elif result == "not_sent":
        if card is not None:
            if operator_hold:
                db.execute(
                    "UPDATE notification_cards SET last_delivery_error=?,updated_at=? "
                    "WHERE card_id=?", (error_code, now, card["card_id"]))
            else:
                state, unbind_mid = _not_sent_state(db, card, render,
                                                  error_code)
                db.execute(
                    """UPDATE notification_cards SET delivery_state=?,
                         message_id=?, thread_id=?, thread_state=?,
                         last_delivery_error=?, updated_at=?
                       WHERE card_id=?""",
                    (state,
                     None if unbind_mid else card["message_id"],
                     # the thread lived under the bound message — once the
                     # message is proven gone its thread binding is stale
                     # and must not carry into the re-created card
                     None if unbind_mid else card["thread_id"],
                     "none" if unbind_mid else card["thread_state"],
                     error_code, now, card["card_id"]))
        cov = "keep" if operator_hold else "unbind"
    else:  # unknown — never auto-resend; waits for reconcile/resolve
        if card is not None and card["delivery_state"] not in (
                "revoked", "delivered"):
            db.execute(
                "UPDATE notification_cards SET delivery_state="
                "'delivery_unknown',last_delivery_error=?,updated_at=? "
                "WHERE card_id=?",
                (error_code or "unknown", now, card["card_id"]))
        cov = "keep"
    if cov == "delivered":
        db.execute(
            "UPDATE notification_intent_cards SET state='delivered' "
            "WHERE delivery_id=?", (render["delivery_id"],))
    elif cov == "unbind":
        db.execute(
            "UPDATE notification_intent_cards SET delivery_id=NULL,"
            "required_render_rev=0 WHERE delivery_id=? AND state='pending'",
            (render["delivery_id"],))
    for r in db.execute(
            "SELECT DISTINCT event_id FROM notification_intent_cards "
            "WHERE card_id=?", (render["card_id"],)).fetchall() \
            if render["card_id"] is not None else []:
        cards.complete_intent(db, r["event_id"], now)
    if render["card_id"] is None and render["op"] == "notice" \
            and render["intent_event_id"] is not None:
        # card-less notice (📊 daily summary): its outbox event IS the
        # intent — delivered accepts it; a real failure re-arms the
        # dispatch now (a fresh render, bounded by MAX_RESEND); a begin
        # denial waits for the hourly re-examination
        if result == "delivered":
            db.execute(
                "UPDATE notify_outbox SET state='accepted',next_try=NULL,"
                "accepted_ref='notice',updated_at=? WHERE event_id=? "
                "AND state IN ('pending','failed')",
                (now, render["intent_event_id"]))
        elif result == "not_sent" and not operator_hold \
                and not str(error_code or "").startswith("denied_"):
            db.execute(
                "UPDATE notify_outbox SET next_try=?,updated_at=? "
                "WHERE event_id=? AND state IN ('pending','failed')",
                (now, now, render["intent_event_id"]))
    # a factual settlement also answers any post-restore hold on this
    # delivery — the disputed evidence is resolved. Part-level holds are
    # not the parent's evidence: an independent body/thread/attachment
    # journal_conflict stays held until its own part-confirmed receipt.
    cards.release_holds(db, delivery_id=render["delivery_id"],
                        skip_part_attempts=True,
                        command_id=f"settle:{result}", now=now)
    cards.mark_snapshot_dirty(db)
    return {"settled": result}


def _sealed_echo(render, req) -> str | None:
    """Receipt echo fields must equal the sealed render's — a receipt
    settles only the exact render it names (card attempt and render
    part share this chain)."""
    for k in ("render_rev", "payload_hash", "route_epoch", "correlation"):
        if req.get(k) != render[k]:
            return f"{k}_mismatch"
    return None if scope_matches(render, req) else "scope_mismatch"


def files_echo_error(req) -> str | None:
    """Validate bounded Discord surface file evidence before receipt ingestion."""
    if "files" not in req:
        return None
    if (req.get("transport", "discord") != "discord"
            or (req.get("op") == "part_receipt" and req.get("kind") != "body_part")):
        return "bad_files_echo"
    files = req["files"]
    if not isinstance(files, list) or len(files) > 10:
        return "bad_files_echo"
    parts, remote_ids = set(), set()
    for f in files:
        if (not isinstance(f, dict)
                or set(f) != {"part_id", "wire_name", "bytes", "remote_file_id"}
                or not isinstance(f["part_id"], str) or not 0 < len(f["part_id"]) <= 64
                or not isinstance(f["wire_name"], str) or not 0 < len(f["wire_name"]) <= 1024
                or type(f["bytes"]) is not int or not 0 <= f["bytes"] <= 20 * 1024 * 1024
                or not isinstance(f["remote_file_id"], str)
                or not 0 < len(f["remote_file_id"]) <= 128):
            return "bad_files_echo"
        if f["part_id"] in parts or f["remote_file_id"] in remote_ids:
            return "bad_files_echo"
        parts.add(f["part_id"])
        remote_ids.add(f["remote_file_id"])
    return None

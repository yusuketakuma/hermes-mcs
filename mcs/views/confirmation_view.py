"""投稿ごとの確認記録を、カード・MCS・巡回・外部対応の記録から読み取る。"""
from __future__ import annotations

import json
import self_identity
from snapshot_access import table_exists

SOURCES = frozenset({"card_ack", "card_assign", "mcs_stamp", "mcs_reply", "outside", "local_round"})
_BATCH = 400


def _ids(message_ids):
    return list(dict.fromkeys(mid for mid in message_ids if type(mid) is int and mid > 0))


def _chunks(ids):
    for start in range(0, len(ids), _BATCH):
        chunk = ids[start:start + _BATCH]
        yield chunk, ",".join("?" for _ in chunk)


def _add(out, mid, source, actor_ref, at, **extra):
    if type(at) not in (int, float):
        return
    row = {"source": source, "actor_ref": actor_ref, "at": float(at), **extra}
    if row not in out[mid]:
        out[mid].append(row)


def _shown_rows(db, ids, as_of):
    if not table_exists(db, "notification_cards"):
        return []
    rows = []
    for chunk, marks in _chunks(ids):
        rows.extend(db.execute(
            f"""SELECT c.card_id,c.project_id,c.root_message_id,c.source_generation,c.source_fp,
                       c.delivery_state,m.manifest_id,m.source_generation AS manifest_generation,m.shown,m.invalidated,
                       j.value AS message_id
                FROM notification_cards c
                JOIN notification_view_manifests m ON m.card_id=c.card_id
                JOIN json_each(m.shown) j ON j.type='integer'
                WHERE j.value IN ({marks}) AND m.created_at<=?""",
            [*chunk, as_of]).fetchall())
    return rows


def _current_cards(rows):
    cards = {}
    for row in rows:
        card = cards.get(row["card_id"])
        if row["invalidated"]:
            continue
        if card is None or row["manifest_id"] > card["manifest_id"]:
            cards[row["card_id"]] = row
    return cards


def _by_card(db, table, columns, card_ids):
    """One IN query per chunk for the given cards, keyed by card_id."""
    found = {}
    for chunk, marks in _chunks(sorted(card_ids)):
        for row in db.execute(f"SELECT {columns} FROM {table} WHERE card_id IN ({marks})", chunk):
            found[row["card_id"]] = row
    return found


def _card_sources(db, cards, as_of, out):
    if not cards or not table_exists(db, "notification_acknowledgements"):
        return
    import notify_render
    candidates = {card_id: row for card_id, row in cards.items()
                  if row["delivery_state"] != "revoked" and row["manifest_generation"] == row["source_generation"]}
    valid_cards = {}
    for card_id, card in _by_card(db, "notification_cards", "*", candidates).items():
        card = dict(card)
        if card.get("source_fp") == notify_render.source_fingerprint(db, card):
            valid_cards[card_id] = candidates[card_id]["manifest_id"]
    if not valid_cards:
        return
    card_marks = ",".join("?" for _ in valid_cards)
    for ack in db.execute(
            f"""SELECT a.card_id,a.actor,a.created_at,a.receipt_ref,m.shown
                FROM notification_acknowledgements a
                JOIN notification_view_manifests m ON m.manifest_id=a.manifest_id
                JOIN notification_cards c ON c.card_id=a.card_id
                WHERE m.invalidated=0 AND m.source_generation=c.source_generation
                  AND a.card_id IN ({card_marks}) AND a.created_at<=?
                  AND (a.withdrawn_at IS NULL OR a.withdrawn_at>?)""",
            [*valid_cards, as_of, as_of]):
        if ack["card_id"] not in valid_cards:
            continue
        try:
            shown = json.loads(ack["shown"] or "[]")
        except (TypeError, ValueError, RecursionError):
            continue
        for mid in shown:
            if mid in out:
                _add(out, mid, "card_ack", ack["actor"], ack["created_at"], receipt_ref=ack["receipt_ref"])


def _card_assignments(db, cards, as_of, out):
    if not cards or not table_exists(db, "notification_triage"):
        return
    triage = _by_card(db, "notification_triage", "card_id,owner,state,last_actor,updated_at,defer_until", cards)
    for card_id, row in cards.items():
        tri = triage.get(card_id)
        if tri is None or type(tri["updated_at"]) not in (int, float) or tri["updated_at"] > as_of:
            continue
        active = tri["state"] == "assigned" or (
            tri["state"] == "deferred" and (tri["defer_until"] is None or tri["defer_until"] > as_of))
        if not active:
            continue
        try:
            shown = json.loads(row["shown"] or "[]")
        except (TypeError, ValueError, RecursionError):
            continue
        for mid in shown:
            if mid in out:
                _add(out, mid, "card_assign", tri["owner"] or tri["last_actor"], tri["updated_at"],
                     state=tri["state"])


def _mcs_stamps(db, ids, as_of, out):
    if not table_exists(db, "message_reaction_actors"):
        return
    own_ids = self_identity.own_sender_ids(db)
    own_orgs, _, _ = self_identity.self_sets({}, db)
    if not own_ids and not own_orgs:
        return
    columns = {row[1] for row in db.execute("PRAGMA table_info(message_reaction_actors)")}
    removed = "removed_at" in columns
    org = "organization" in columns
    for chunk, marks in _chunks(ids):
        rows = db.execute(
            f"""SELECT message_id,actor_id,reaction_type,observed_at{',organization' if org else ''}
                {',removed_at' if removed else ''}
                FROM message_reaction_actors
                WHERE message_id IN ({marks}) AND observed_at<=?""",
            [*chunk, as_of]).fetchall()
        for row in rows:
            if removed and row["removed_at"] is not None and row["removed_at"] <= as_of:
                continue
            own = row["actor_id"] in own_ids or (org and row["organization"] in own_orgs)
            if own:
                _add(out, row["message_id"], "mcs_stamp", row["actor_id"], row["observed_at"],
                     reaction_type=row["reaction_type"])


def _mcs_replies(db, ids, as_of, out):
    own_ids = self_identity.own_sender_ids(db)
    if not own_ids:
        return
    sender_marks = ",".join("?" for _ in own_ids)
    for chunk, marks in _chunks(ids):
        rows = db.execute(
            f"""SELECT message_id,parent_id,sender_id,posted_at_ts FROM messages
                WHERE parent_id IN ({marks}) AND sender_id IN ({sender_marks})
                  AND posted_at_ts<=? AND body_state IS NOT 'deleted'""",
            [*chunk, *own_ids, as_of]).fetchall()
        for row in rows:
            _add(out, row["parent_id"], "mcs_reply", row["sender_id"], row["posted_at_ts"],
                 reply_message_id=row["message_id"])


def _outside(db, ids, as_of, out):
    if not table_exists(db, "artifacts"):
        return
    rows = {}
    for chunk, marks in _chunks(ids):
        found = db.execute(
            f"""SELECT artifact_id,message_id,content,meta,created_at FROM artifacts
                WHERE kind='signal_v1' AND message_id IN ({marks}) AND created_at<=?
                ORDER BY artifact_id""",
            [*chunk, as_of]).fetchall()
        for row in found:
            try:
                meta = json.loads(row["meta"] or "{}")
                content = json.loads(row["content"] or "{}")
            except (TypeError, ValueError, RecursionError):
                continue
            key = meta.get("key")
            if isinstance(key, str):
                rows[key] = (row, content)
    for row, content in rows.values():
        if content.get("state") == "dismissed" and row["message_id"] in out:
            _add(out, row["message_id"], "outside", content.get("dismissed_by"),
                 content.get("dismissed_at", row["created_at"]), kind="signal_dismiss")


def _local_round(db, ids, as_of, out):
    if not table_exists(db, "round_confirmations"):
        return
    for chunk, marks in _chunks(ids):
        rows = db.execute(
            f"""SELECT message_id,actor,state,at,receipt_ref FROM round_confirmations
                WHERE message_id IN ({marks}) AND at<=? AND (withdrawn_at IS NULL OR withdrawn_at>?)""",
            [*chunk, as_of, as_of]).fetchall()
        for row in rows:
            if row["state"] in ("confirmed", "deferred_to_summary", "assigned", "external_done"):
                source = "outside" if row["state"] == "external_done" else "local_round"
                _add(out, row["message_id"], source, row["actor"], row["at"],
                     state=row["state"], receipt_ref=row["receipt_ref"])


def _sort(records):
    order = {name: index for index, name in enumerate(sorted(SOURCES))}
    return sorted(records, key=lambda row: (row["at"], order.get(row["source"], 99), str(row["actor_ref"])))


def confirmations(db, message_ids, *, as_of):
    """``{message_id: [{source, actor_ref, at, ...}]}`` at ``as_of``.

    Card-level records are expanded to the message ids their shown set contained. Withdrawals and
    removals count only by their timestamps; an absent row is no confirmation, never proof of none.
    """
    if type(as_of) not in (int, float):
        raise ValueError("bad_as_of")
    ids = _ids(message_ids)
    out = {mid: [] for mid in ids}
    if not ids:
        return out
    # one manifest scan serves both card-level sources
    cards = _current_cards(_shown_rows(db, ids, as_of))
    _card_sources(db, cards, as_of, out)
    _card_assignments(db, cards, as_of, out)
    _mcs_stamps(db, ids, as_of, out)
    _mcs_replies(db, ids, as_of, out)
    _outside(db, ids, as_of, out)
    _local_round(db, ids, as_of, out)
    return {mid: _sort(rows) for mid, rows in out.items()}


def stamp_observation_states(db, message_ids, *, now=None):
    """``{message_id: complete|stale|failed|not_fetched|unavailable}`` for MCS stamp actors."""
    ids = _ids(message_ids)
    out = {mid: "not_fetched" for mid in ids}
    if not ids:
        return out
    if not table_exists(db, "message_reaction_actor_fetch"):
        return {mid: "unavailable" for mid in ids}
    import stamp_read
    return {mid: stamp_read.reaction_actor_summaries(db, ids, now=now)[mid]["state"] for mid in ids}


def confirmation_states(db, message_ids, *, as_of, stamp_states=None):
    """Per-message records plus whether missing evidence makes “no record” indeterminate."""
    records = confirmations(db, message_ids, as_of=as_of)
    stamps = (stamp_observation_states(db, message_ids, now=as_of) if stamp_states is None
              else {mid: stamp_states.get(mid, "unavailable") for mid in records})
    return {mid: {"confirmations": records[mid],
                  "indeterminate": stamps.get(mid) in ("not_fetched", "failed", "stale", "unavailable"),
                  "stamp_observation": stamps.get(mid, "not_fetched")}
            for mid in records}

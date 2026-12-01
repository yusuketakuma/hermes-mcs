"""シグナルの通知本文・ダイジェスト・通知キューへの登録を扱う。"""
from __future__ import annotations
import hashlib
import json

import clinical_urgency
from mcs_queries import DAY_S
from mcs_util import loads_dict
from signal_store import (DIGEST_INTERVAL_H, _signal_tier, open_signal_rows)


def _med_followup_note(meds, days):
    """med_change_no_followup note for one or several meds sharing a
    post — 「A」「B」 juxtaposition keeps the single-med wording intact."""
    names = "".join(f"「{m}」" for m in meds)
    return f"薬{names}の変更言及後{days}日以内の後続記録を確認できませんでした"


def evidence_fp(evidence) -> str:
    """Fingerprint of a signal's evidence set — the outbox pins it so the
    send path can tell 'the signal I queued' from 'the signal now' (F18)."""
    return hashlib.sha256(json.dumps(
        evidence, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def signal_notice_text(sig: dict) -> str:
    """The notice body built from a signal ROW (not the frozen payload) —
    enqueue and send-time re-render share this so an evidence update can
    never mix an old explanation with new evidence (F18)."""
    ev = sig.get("evidence") or {}
    where = f"project {sig['project_id']}"
    for label in ("request_id", "message_id", "discharge_message_id",
                  "med"):
        if ev.get(label):
            where += f" / {label.split('_')[0]} {ev[label]}"
            break
    else:
        mids = ev.get("message_ids")
        if mids:
            where += f" / message {mids[0]}"
    return (f"[MCS] アラート ({sig['type']})\n"
            f"{where}\n{sig['note']}")


def med_followup_group_notice(sigs):
    """One notice body for med_change_no_followup signals whose latest
    mention is the same post — 'med A・B' plus a combined note instead
    of N near-identical sends. Returns None when a member lacks the
    fields a merged rendering needs (caller falls back to per-signal
    text)."""
    meds, days = [], None
    for s in sigs:
        ev = s.get("evidence") or {}
        med = ev.get("med")
        if not isinstance(med, str) or not med:
            return None
        meds.append(med)
        if days is None:
            d = (s.get("context") or {}).get("window_days")
            if type(d) is int:
                days = d
            elif type(d) is float and d.is_integer():
                days = int(d)
    if len(meds) < 2 or days is None:
        return None
    sig = sigs[0]
    return (f"[MCS] アラート ({sig['type']})\n"
            f"project {sig['project_id']} / med {'・'.join(meds)}\n"
            + _med_followup_note(meds, days))


def med_group_key(sig):
    """Grouping key for same-post med_change_no_followup signals —
    (project_id, latest mention mid); None for anything else."""
    ev = sig.get("evidence") or {}
    mids = ev.get("message_ids")
    if (sig.get("type") == "med_change_no_followup"
            and isinstance(mids, list) and mids
            and type(mids[-1]) is int):
        return (sig["project_id"], mids[-1])
    return None


def sig_units(pairs):
    """[(group_key|None, item)] -> [[item...]] — items sharing a
    non-None group key merge into one render/enqueue unit (insertion
    order kept). Shared by the enqueue path and the send-time
    digest/merged renderer."""
    units, groups = [], {}
    for gkey, item in pairs:
        if gkey is None:
            units.append([item])
        elif gkey in groups:
            groups[gkey].append(item)
        else:
            members = [item]
            groups[gkey] = members
            units.append(members)
    return units


def _urgency_high(db, sig):
    """True when the signal's primary evidence message carries a
    high-urgency extraction — escalates a digest-tier signal to
    immediate delivery. Same reading as the cards and text notices
    (clinical_urgency.message_urgency): either extractor kind (rule
    extract_v1 or extract_llm) can carry the flag."""
    ev = sig.get("evidence") or {}
    mids = ev.get("message_ids")
    mid = ((mids[-1] if isinstance(mids, list) and mids else None)
           or ev.get("message_id") or ev.get("discharge_message_id"))
    if type(mid) is not int:
        return False
    return clinical_urgency.message_urgency(db, mid) is not None


def _digest_text(n):
    return f"[MCS] アラートダイジェスト（{n}件）"


def rescue_digest_members(ledger, payload, now, interval_h,
                          origin_id=None):
    """A quarantined signal intent strands its member keys — signals
    notify only at the open transition, so members of a held intent
    would never be re-enqueued. Fold the still-open ones into a fresh
    intent preserving the original shape: a held digest reschedules as
    a digest (interval_h out); a held merged/single intent re-enqueues
    immediately with the same signal_keys/signal_key carrier. Caller
    decides it's safe (no sent progress — salvage after a partial send
    could duplicate a delivered post). A rescued intent carries
    rescue_of=origin_id so a SECOND quarantine does not respawn —
    rescue is single-shot, not an immortal retry loop. Returns the
    rescued keys."""
    pl = payload or {}
    if pl.get("rescue_of") is not None:
        return []
    keys = [k for k in (pl.get("signal_keys") or [])
            if type(k) is str and k]
    skey = pl.get("signal_key")
    if not keys and type(skey) is str and skey:
        keys = [skey]
    live = [k for k, _ in open_signal_rows(ledger.db, keys)]
    if not live:
        return []
    if pl.get("digest") is True:
        ledger.outbox_add_tx(
            "signal", None,
            {"digest": True, "type": "signal_digest", "signal_keys": live,
             "text": _digest_text(len(live)),
             "rescue_of": origin_id},
            next_try=now + interval_h * 3600)
    else:
        new_pl = {"signal_keys": live,
                  "type": pl.get("type"),
                  "project_id": pl.get("project_id"),
                  "rescue_of": origin_id}
        if pl.get("urgent") is True:
            new_pl["urgent"] = True
        if len(live) == 1:
            new_pl["signal_key"] = live[0]
            del new_pl["signal_keys"]
        ledger.outbox_add_tx("signal", pl.get("project_id"), new_pl)
    return live


def _digest_add(ledger, key, now, th, interval_h):
    """Fold a digest-tier signal into the pending digest intent (or
    start one scheduled interval_h out). Pending-payload merge is safe:
    an unsent intent carries ids only, and the send-time renderer
    regroups same-post meds and drops members that resolved meanwhile.
    Returns (rows_added, merged_into_pending)."""
    if _notify_suppressed(ledger.db, key, now, th):
        return 0, False
    row = ledger.db.execute(
        """SELECT event_id, payload FROM notify_outbox
           WHERE kind='signal' AND state IN ('pending','failed')
             AND next_try IS NOT NULL
             AND CASE WHEN json_valid(payload) THEN
                 json_extract(payload,'$.digest')=1
                 AND json_type(payload,'$.signal_keys')='array'
                 ELSE 0 END
             AND NOT EXISTS(SELECT 1 FROM notification_intent_batches b
                            WHERE b.event_id=notify_outbox.event_id)
           ORDER BY event_id DESC LIMIT 1""").fetchone()
    pl = loads_dict(row["payload"]) if row else None
    if pl is not None:
        keys = pl.setdefault("signal_keys", [])
        if key not in keys:
            keys.append(key)
            pl["text"] = _digest_text(len(keys))
            ledger.db.execute(
                "UPDATE notify_outbox SET payload=?,updated_at=? "
                "WHERE event_id=?",
                (json.dumps(pl, ensure_ascii=False), now,
                 row["event_id"]))
            return 0, True
        return 0, False
    ledger.outbox_add_tx(
        "signal", None,
        {"digest": True, "type": "signal_digest",
         "signal_keys": [key], "text": _digest_text(1)},
        next_try=now + interval_h * 3600)
    return 1, False


def _notify_opened(ledger, items, now, th, sig_cfg):
    """Enqueue notify intents for signals opened this evaluation —
    immediate-tier signals get their own intent (same-post med_change
    members coalesce into ONE merged intent listing every med, since a
    per-med burst off one post reads as a duplicate send); digest-tier
    signals fold into the pending digest intent instead of pinging
    one-by-one. Signal rows/keys stay per-signal — only notifications
    merge. A med whose mention lands in a later evaluation still
    notifies on its own (merging into an already-queued NON-digest
    intent would rewrite a pending payload — kept simple on purpose).
    Returns (rows_added, keys_merged_into_digest)."""
    sc = sig_cfg if isinstance(sig_cfg, dict) else {}
    digest_on = sc.get("digest", True) is not False
    ih = sc.get("digest_interval_h")
    interval_h = (ih if type(ih) in (int, float) and 0 < ih <= 1e9
                  else DIGEST_INTERVAL_H)
    imm, dig = [], []
    for key, sig in items:
        tier = _signal_tier(sc, sig.get("type"))
        if digest_on and tier == "digest" \
                and not _urgency_high(ledger.db, sig):
            dig.append((key, sig))
        else:
            imm.append((key, sig))
    n = merged = 0
    for members in sig_units(
            [(med_group_key(s), (k, s)) for k, s in imm]):
        n += _notify(ledger, members, now, th)
    for key, _sig in dig:
        added, m = _digest_add(ledger, key, now, th, interval_h)
        n += added
        merged += 1 if m else 0
    return n, merged


def _notify_suppressed(db, key, now, th):
    """True when an undelivered intent already covers this signal key
    or one was accepted inside the cooldown — 'covers' includes the
    signal_keys[] of a merged same-post med intent."""
    covered = ("(json_extract(payload,'$.signal_key')=? OR EXISTS("
               "SELECT 1 FROM json_each(CASE WHEN "
               "json_type(payload,'$.signal_keys')='array' THEN "
               "json_extract(payload,'$.signal_keys') ELSE '[]' END) je "
               "WHERE je.value=?))")
    # quarantined intents (state='failed', next_try NULL) never
    # deliver — they must NOT count as covering the key
    if db.execute(
            "SELECT 1 FROM notify_outbox WHERE kind='signal' "
            "AND state IN ('pending','failed') AND next_try IS NOT NULL"
            " AND json_valid(payload) "
            f"AND {covered} LIMIT 1", (key, key)).fetchone():
        return True
    return db.execute(
        "SELECT 1 FROM notify_outbox WHERE kind='signal' "
        "AND state='accepted' AND json_valid(payload) "
        f"AND {covered} AND updated_at > ? LIMIT 1",
        (key, key, now - th["notify_cooldown_d"] * DAY_S)
    ).fetchone() is not None


def _notify(ledger, members, now, th):
    """Frozen-text notify intent via the existing outbox — payload
    carries ids and the fixed note, never message bodies. The send path
    re-checks at flush time: signals.notify revoked OR no member signal
    still open -> _StaleSend (terminal drop). An undelivered intent
    covering a member key is not duplicated (reopen flapping), and a
    key that was already notified inside the cooldown stays silent — a
    signal that flaps open/resolved must not spam the channel.
    members>1 is a same-post med_change group: ONE merged intent keyed
    by signal_keys[] instead of one intent per med. Returns the number
    of outbox rows added."""
    live = [(k, s) for k, s in members
            if not _notify_suppressed(ledger.db, k, now, th)]
    if not live:
        return 0
    text = (med_followup_group_notice([s for _, s in live])
            if len(live) > 1 else None)
    if len(live) == 1 or text is None:
        # singleton unit, or a member that can't render merged — fall
        # back to per-signal intents rather than losing a medication
        for key, sig in live:
            payload = {
                "text": signal_notice_text(sig),
                "signal_key": key, "type": sig["type"],
                "project_id": sig["project_id"],
                "evidence_fp": evidence_fp(sig["evidence"])}
            if _urgency_high(ledger.db, sig):
                payload["urgent"] = True
            ledger.outbox_add_tx("signal", sig["project_id"], payload)
        return len(live)
    sigs = [s for _, s in live]
    mids = sorted({m for s in sigs
                   for m in ((s.get("evidence") or {})
                             .get("message_ids") or [])
                   if type(m) is int})
    payload = {
        "text": text,
        "signal_keys": [k for k, _ in live],
        "type": "med_change_no_followup",
        "project_id": sigs[0]["project_id"],
        "evidence_fp": evidence_fp(
            {"meds": [s["evidence"]["med"] for s in sigs],
             "message_ids": mids})}
    if any(_urgency_high(ledger.db, s) for s in sigs):
        payload["urgent"] = True
    ledger.outbox_add_tx("signal", sigs[0]["project_id"], payload)
    return 1

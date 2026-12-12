"""通知カードのフッター（確認者・スタンプ・未完了タスク・フィードバック）を組み立てる。"""
from __future__ import annotations

from notify_render_layout import MENTION_TOKEN_PATTERN
from local_chat_vocabulary import ACQUISITION_STATES
import json
import re
import time
from mcs_queries import EXTRACT_FEEDBACK_KIND, JST, feedback_current
from mcs_util import positive
from notify_values import jst_label
from message_observations import get_message_metadata
from message_metadata import is_self_sender
from stamp_format import self_stamps, stamp_counts
from notify_scope import latest_signals
from notify_card_identity import anchor_keys, own_post
from notify_signal_text import signal_evidence


_DISCORD_UID = re.compile(r"[0-9]{1,20}")


_LINEWORKS_UID = re.compile(r"[A-Za-z0-9._@-]{1,128}")


def lineworks_member_names(text: str, names) -> str:
    """LINE WORKS has no silent mention: ``<@user>`` becomes the member
    name configured in ``notify.lineworks.user_names`` or メンバー."""
    names = names if isinstance(names, dict) else {}

    def name(m):
        value = names.get(m.group(1))
        return value.strip()[:40] if isinstance(value, str) and value.strip() \
            else "メンバー"
    return MENTION_TOKEN_PATTERN.sub(name, text)


_SLACK_UID = re.compile(r"[UW][A-Z0-9]{1,30}")


UNKNOWN_ACTOR = "不明なユーザー"


def actor_label(actor) -> str:
    """A stored actor id as a ``<@id>`` user mention. The Discord worker
    sends it with allowed_mentions=none (rendered as the name, no ping);
    the Slack worker has no such switch and replaces every ``<@U…>``
    with the member's display name or a neutral label before sending,
    so no Slack card carries mention syntax. An unparsable actor gets a
    neutral label, never the raw id."""
    kind, _, rest = (actor if isinstance(actor, str) else "").partition(":")
    if kind == "discord" and _DISCORD_UID.fullmatch(rest):
        return f"<@{rest}>"
    if kind == "slack":
        uid = rest.rpartition(":")[2]          # slack:<team>:<user>
        if ":" in rest and _SLACK_UID.fullmatch(uid):
            return f"<@{uid}>"
    if kind == "lineworks":
        uid = rest.partition(":")[2]           # lineworks:<team>:<user>
        if _LINEWORKS_UID.fullmatch(uid):
            # the runner swaps it for the configured member name before
            # a LINE WORKS card is sealed (lineworks_member_names)
            return f"<@{uid}>"
    if kind == "homecare" and rest.isdecimal():
        return f"在宅職員{int(rest)}"
    return UNKNOWN_ACTOR


def homecare_actor_names(actor_refs) -> dict[int, str]:
    """Home-care staff names for ``homecare:<id>`` actor refs, keyed by staff id."""
    ids = sorted({int(ref.split(":", 1)[1]) for ref in actor_refs
                  if isinstance(ref, str) and ref.startswith("homecare:")
                  and ref.split(":", 1)[1].isdecimal()})
    if not ids:
        return {}
    import notify_homecare
    marks = ",".join("?" for _ in ids)
    rows = notify_homecare.read(
        lambda hc: hc.execute(f"SELECT staff_id,name FROM staff WHERE staff_id IN ({marks})", ids).fetchall(), [])
    return {row[0]: row[1] for row in rows if isinstance(row[1], str) and row[1]}


def current_ackers(db, card_id, generation, shown) -> list:
    """Actors whose live acknowledgement covers exactly this content —
    the same source generation and shown set. New content (a reply, a
    moved page) starts unconfirmed again; a withdrawn ack never counts."""
    return [r["actor"] for r in db.execute(
        """SELECT a.actor, MIN(a.ack_id) first
           FROM notification_acknowledgements a
           JOIN notification_view_manifests m
             ON m.manifest_id=a.manifest_id
           WHERE a.card_id=? AND a.withdrawn_at IS NULL
             AND m.source_generation=? AND m.shown=?
           GROUP BY a.actor ORDER BY first""",
        (card_id, generation, json.dumps(shown, ensure_ascii=False)))]


def open_tasks(db, card, *, legacy_scope=False) -> list:
    """Open/in-progress requests anchored to a thread card's messages —
    the same anchor the task list view uses."""
    if card["kind"] != "thread" or not positive(card["root_message_id"]) \
            or not positive(card["project_id"]):
        return []
    from notify_card_identity import batch_message_ids, batch_pairs
    batch_ids = batch_message_ids(card)
    if batch_ids is not None:
        pairs = batch_pairs(card, batch_ids)
        marks = ",".join("(?,?)" for _ in pairs)
        args = [v for pair in pairs for v in pair]
        return db.execute(
            """SELECT request_id,title,assignee,due_date FROM requests
               WHERE status IN ('open','in_progress')
               AND (project_id,source_message_id) IN (VALUES """ + marks + """)
               ORDER BY due_date IS NULL, due_date, request_id""", args).fetchall()
    return db.execute(
        """SELECT request_id,title,assignee,due_date FROM requests
           WHERE project_id=? AND status IN ('open','in_progress')
           AND source_message_id IN (
             SELECT message_id FROM messages
             WHERE (message_id=? OR parent_id=?) AND (? IS NULL OR message_id=?))
           ORDER BY due_date IS NULL, due_date, request_id""",
        (card["project_id"], card["root_message_id"],
         card["root_message_id"], own_post(card, legacy_scope=legacy_scope),
         own_post(card, legacy_scope=legacy_scope))).fetchall()


FOOTER_ACKERS = 8
# 画面の記録の表示順（巡回の状態、外部対応、アラート却下）
SHARED_RECORD_LABELS = {"confirmed": "確認", "assigned": "担当", "deferred_to_summary": "まとめ",
                        "external_done": "MCSの外で対応", "signal_dismiss": "アラート却下"}


def card_reactions(db, card, shown=None, *, legacy_scope=False) -> list:
    """カードが参照する同患者の未削除投稿についてcaptureの反応だけを読む。"""
    if card["kind"] == "thread":
        own = own_post(card, legacy_scope=legacy_scope)
        params = [card["project_id"], card["root_message_id"], card["root_message_id"], own, own]
        selected = ""
        if shown is not None:
            selected = " AND message_id IN (" + ",".join("?" for _ in shown) + ")"
            params.extend(shown)
        from notify_card_identity import batch_message_ids, batch_pairs
        batch_ids = batch_message_ids(card)
        if batch_ids is not None:
            pairs = batch_pairs(card, batch_ids)
            marks = ",".join("(?,?)" for _ in pairs)
            params = [v for pair in pairs for v in pair]
            if shown is not None:
                params.extend(shown)
                selected = " AND message_id IN (" + ",".join("?" for _ in shown) + ")"
            posts = [(r[0], r[1]) for r in db.execute(
                "SELECT message_id,sender_id FROM messages WHERE (project_id,message_id) IN (VALUES "
                + marks + ") AND body_state IS NOT 'deleted'"
                + selected + " ORDER BY posted_at_ts,message_id", params)]
        else:
            posts = [(r[0], r[1]) for r in db.execute(
                "SELECT message_id,sender_id FROM messages WHERE project_id=? "
                "AND (message_id=? OR parent_id=?) AND body_state IS NOT 'deleted' "
                "AND (? IS NULL OR message_id=?)"
                + selected + " ORDER BY posted_at_ts,message_id", params)]
    else:
        keys = shown if shown is not None else anchor_keys(card)
        sigs = latest_signals(db, keys, card["project_id"])
        posts, seen = [], set()
        for signal in sigs.values():
            mid, message = signal_evidence(db, signal["content"])
            if message and message["body_state"] != "deleted" and mid not in seen:
                seen.add(mid)
                posts.append((mid, message["sender_id"]))
    out = []
    for mid, sender_id in posts:
        meta = get_message_metadata(db, mid)
        # 送信者IDで判定する（同名別人を自分にしない）
        meta["own_post"] = is_self_sender(db, sender_id)
        out.append((mid, meta))
    return out


def card_reaction_lines(reactions) -> list:
    """The card face's single stamp line: emoji totals over the shown
    posts (one's own posts count others only), how many posts carry
    one's own stamp, and how many are still unfetched. Per-post detail
    lives in each post's thread message, keeping the face short."""
    if not reactions:
        return []
    totals: dict = {}
    mine = unfetched = 0
    for _mid, meta in reactions:
        counts = stamp_counts(meta)
        if counts is None:
            unfetched += 1
            continue
        for e, n in counts.items():
            totals[e] = totals.get(e, 0) + n
        mine += bool(self_stamps(meta))
    # an observed zero is not shown (owner 2026-10-07): the row exists
    # only for counts, own stamps, or an explicit unfetched/failed state
    parts = [" ".join(f"{e}{n}" for e, n in totals.items())]
    if mine:
        parts.append(f"自分 {mine}投稿")
    if unfetched:
        parts.append(f"未取得 {unfetched}投稿")
    if any(meta["last_error"] for _mid, meta in reactions):
        parts.append("再" + ACQUISITION_STATES["fetch_failed"])
    shown = [p for p in parts if p]
    return ["スタンプ " + " · ".join(shown)] if shown else []


def today_jst(now=None) -> str:
    """The JST calendar day (YYYY-MM-DD) due dates are compared against."""
    from datetime import datetime
    return datetime.fromtimestamp(time.time() if now is None else now,
                                  JST).date().isoformat()


def feedback_pending(db, card, *, legacy_scope=False) -> bool:
    """A ⚠ report still pins a current extraction of this card's
    messages — the mark clears once a newer extraction replaced it or
    a v4 read model became the message's current extraction."""
    if card["kind"] != "thread":
        return False
    from notify_card_identity import batch_message_ids, batch_pairs
    batch_ids = batch_message_ids(card)
    if batch_ids is not None:
        pairs = batch_pairs(card, batch_ids)
        marks = ",".join("(?,?)" for _ in pairs)
        args = [v for pair in pairs for v in pair]
        return db.execute(
            f"""SELECT 1 FROM artifacts h
                JOIN messages hm ON hm.message_id=h.message_id
                WHERE h.kind='{EXTRACT_FEEDBACK_KIND}'
                  AND (hm.project_id,hm.message_id) IN (VALUES """ + marks + f""")
                  AND {feedback_current('h')}
                LIMIT 1""", args).fetchone() is not None
    own = own_post(card, legacy_scope=legacy_scope)
    return db.execute(
        f"""SELECT 1 FROM artifacts h
            JOIN messages hm ON hm.message_id=h.message_id
            WHERE h.kind='{EXTRACT_FEEDBACK_KIND}' AND hm.project_id=?
              AND (hm.message_id=? OR hm.parent_id=?)
              AND (? IS NULL OR hm.message_id=?)
              AND {feedback_current('h')}
            LIMIT 1""", (card["project_id"], card["root_message_id"],
                         card["root_message_id"], own, own)).fetchone() is not None


def _footer(db, card, shown, generation, *, stamp_details, legacy_scope=False, cfg=None) -> tuple:
    """(footer items, toggles) — ``toggles`` is the same card state the
    button faces show (acked / assigned / has_tasks), handed to
    notify_cards._action_rows so a render queries it once. Not part of
    the content fingerprint: the footer text already carries it."""
    lines, who = [], []
    tri = db.execute(
        "SELECT owner,state,defer_until,last_actor FROM notification_triage"
        " WHERE card_id=?", (card["card_id"],)).fetchone()
    if tri and tri["state"] == "assigned" and tri["owner"]:
        who.append(f"👤 担当: {actor_label(tri['owner'])}")
    elif tri and tri["state"] == "deferred" and tri["defer_until"]:
        # legacy state — 保留 is no longer offered; the sweep reopens it
        who.append(f"⏸ 保留中（〜{jst_label(tri['defer_until'])}）")
    ackers = current_ackers(db, card["card_id"], generation, shown)
    if ackers:
        names = "・".join(actor_label(a) for a in ackers[:FOOTER_ACKERS])
        if len(ackers) > FOOTER_ACKERS:
            names += f" 他{len(ackers) - FOOTER_ACKERS}名"
        who.append("✅ 確認: " + names)
    if who:
        lines.append(" · ".join(who))
    mids = [mid for mid in shown if positive(mid)]
    if mids:
        import confirmation_view
        shared = {}
        for mid in mids:
            for record in confirmation_view.confirmations(db, [mid], as_of=time.time()).get(mid, []):
                if record["source"] in ("local_round", "outside"):
                    key = record.get("state") or record.get("kind") or record["source"]
                    if key not in shared or record["at"] > shared[key]["at"]:
                        shared[key] = record
        staff_names = homecare_actor_names(record["actor_ref"] for record in shared.values())

        def shared_actor_label(ref):
            if isinstance(ref, str) and ref.startswith("homecare:") and ref.split(":", 1)[1].isdecimal():
                return staff_names.get(int(ref.split(":", 1)[1]), "在宅の職員")
            return actor_label(ref)
        round_who = [f"{label}: {shared_actor_label(shared[key]['actor_ref'])} {jst_label(shared[key]['at'])}"
                     for key, label in SHARED_RECORD_LABELS.items() if key in shared]
        if round_who:
            lines.append("画面の記録 — " + " · ".join(round_who))
    work = []
    tasks = open_tasks(db, card, **({"legacy_scope": True} if legacy_scope else {}))
    if tasks:
        today = today_jst()
        late = sum(1 for t in tasks if t["due_date"] and t["due_date"] < today)
        work.append(f"📝 タスク {len(tasks)}件"
                    + (f"（期限切れ {late}）" if late else ""))
    # Keep the only stamp summary when per-post details cannot be displayed.
    if not stamp_details:
        work.extend(card_reaction_lines(card_reactions(db, card, shown,
                                                      **({"legacy_scope": True} if legacy_scope else {}))))
    if work:
        lines.append(" · ".join(work))
    if feedback_pending(db, card, **({"legacy_scope": True} if legacy_scope else {})):
        lines.append("⚠ 誤り報告あり・再抽出待ち")
    if card["kind"] == "thread" and db.execute(
            "SELECT 1 FROM patients WHERE project_id=? "
            "AND fetch_state='incomplete'", (card["project_id"],)).fetchone():
        lines.append("⚠ 履歴取得未完了")
    if card["delivery_state"] == "revoked":
        lines.append("⛔ 取り下げ済み")
    if card["kind"] == "thread" and positive(card["root_message_id"]) and len(shown) == 1 \
            and shown[0] == card["root_message_id"]:
        import notify_local_link
        link = notify_local_link.screen_link(db, cfg, card["project_id"], card["root_message_id"])
        if link is not None:
            lines.append(f"画面で開く: {link}")
    # one footer item: every item costs a component slot on Discord
    out = [{"type": "text", "text": "\n".join(lines)}] if lines else []
    return out, {"acked": bool(ackers), "has_tasks": bool(tasks),
                 "assigned": bool(tri and tri["state"] == "assigned"
                                  and tri["owner"])}

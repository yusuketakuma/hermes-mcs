"""前回のまとめ以降に届いた投稿を、設定した時刻ごとに1通で伝える定期まとめを組み立てる。

The summary is a second, coarser view next to the per-patient cards: one
relayed notice per configured time slot (``summary_schedule``),
built only from what extraction already stored — each post's ``summary``,
``events``, ``meds`` and ``requests``. No inference runs here and
attachments are not read. Every post lands in exactly one place: 逝去・
看取り, 入院, 薬局に関係, 自事業所に関係, or the count of the rest.

A window starts where the last delivered summary ended, so a post is
reported once. A post whose extraction is still running closes the window
just before it (it moves to the next summary) until ``GRACE_S`` passes;
after that it is listed as not summarized instead of being held forever.
The ``notify_outbox`` row is the durable marker (``payload.slot`` /
``payload.until``).
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime

import followup_queue
import mcs_queries
import self_identity
from mcs_queries import JST
from notify_card_identity import plain_notice, project_display_name
from notify_render import fit_parts, parts_text
from summary_schedule import due_slot, next_slot, settings as settings

KIND = "periodic_summary"
DAY_S = 86400
FIRST_WINDOW_S = 3600     # the first summary never reaches into older unread posts
GRACE_S = 900             # how long a post may wait for its extraction
NOTICE_BUDGET = 1900      # relayed text notice (one chat message)
SECTIONS = ("pharmacy", "own", "admission", "eol")
# requests.to spellings that address a pharmacy (signal_detectors.PHARM_TARGET_SQL)
_PHARMACY_WORDS = re.compile(r"薬剤師|薬局|調剤")
_PHARMACY_TEXT = re.compile(r"薬剤師|薬局|調剤|処方|残薬|一包化")


def _section(facts, row, own_names) -> str:
    """The one place a summarized post is reported under."""
    events = facts.get("events") if isinstance(facts.get("events"), list) else []
    if "eol" in events:
        return "eol"
    if "admission" in events:
        return "admission"
    requests = facts.get("requests") if isinstance(facts.get("requests"), list) else []
    if (facts.get("meds") or "prescription_inquiry" in events
            or any(isinstance(r, dict) and _PHARMACY_WORDS.search(str(r.get("to") or "")) for r in requests)):
        return "pharmacy"
    text = f"{row['body_text'] or ''}\n{facts['summary']}"
    if row["organization"] in own_names or any(name in text for name in own_names):
        return "own"
    return "pharmacy" if _PHARMACY_TEXT.search(text) else "other"


def _rows(db, since, until) -> list:
    """Posts first seen in the window whose post time is recent (a history fetch is not a new post)."""
    found = followup_queue.new_message_rows(db, since, until, lambda _pid: True, since - DAY_S)
    return [db.execute(
        "SELECT message_id,project_id,organization,posted_at_ts,first_seen,body_text "
        "FROM messages WHERE message_id=?", (r["message_id"],)).fetchone() for r in found]


def _summary(db, row) -> dict | None:
    """The post's current extraction when it carries a summary text."""
    facts = mcs_queries.current_message_facts(db, row["message_id"])
    text = facts.get("summary") if isinstance(facts, dict) else None
    return facts if isinstance(text, str) and text.strip() else None


def _window_end(db, since, now) -> float:
    """``now``, or just before the first post still waiting (within GRACE_S) for its extraction."""
    for row in _rows(db, since, now):
        if (row["body_text"] or "").strip() and row["first_seen"] > now - GRACE_S and _summary(db, row) is None:
            return row["first_seen"]
    return now


def build(db, cfg, since: float, until: float, *, slot: datetime, upcoming: datetime | None,
          clamped: bool = False) -> dict:
    """The summary display model for posts first seen in [since, until)."""
    own_names = self_identity.self_sets((cfg or {}).get("signals"), db)[0]
    end = datetime.fromtimestamp(until, JST)
    listed: dict = {key: [] for key in (*SECTIONS, "unsummarized")}
    other = 0
    rows = _rows(db, since, until)
    for row in rows:
        posted = datetime.fromtimestamp(row["posted_at_ts"] or row["first_seen"], JST)
        who = (plain_notice(project_display_name(db, row["project_id"]), 40) or f"project {row['project_id']}")
        who += f"（{posted:%H:%M}）" if posted.date() == end.date() else f"（{posted:%m-%d %H:%M}）"
        facts = _summary(db, row)
        if facts is None:
            if (row["body_text"] or "").strip():
                listed["unsummarized"].append(f"・{who}")
            else:
                other += 1          # an attachment-only post: attachments are not read here
            continue
        section = _section(facts, row, own_names)
        if section == "other":
            other += 1
        else:
            listed[section].append(f"・{who}— {plain_notice(facts['summary'], 200)}")
    own_label = plain_notice(own_names[0], 30) if own_names else "自事業所"
    titles = {"pharmacy": "薬局に関係する内容", "own": f"{own_label}に関係する内容",
              "admission": "入院の連絡", "eol": "ご逝去・お看取り",
              "unsummarized": "要約がまだない投稿"}
    lead = f"{slot:%H:%M}のまとめです。" + (f"新しい投稿は{len(rows)}件。" if rows else "新しい投稿はありません。")
    containers = [{"type": "heading", "text": f"🗒 MCS 定期まとめ（{slot:%m-%d %H:%M}）"},
                  {"type": "text", "text": lead}]
    containers += [{"type": "text", "fold": True,
                    "text": "\n".join([f"■ {titles[key]}（{len(lines)}件）", *lines])}
                   for key, lines in listed.items() if lines]
    closing = []
    if rows and not any(listed[key] for key in SECTIONS):
        closing.append("薬局に関係する内容・入院・ご逝去の連絡はありません。")
    if other:
        closing.append(f"薬局に関係しない投稿は{other}件でした。")
    if clamped:
        closing.append("前回のまとめから24時間以上あいたため、直近24時間の投稿だけを対象にしています。")
    if upcoming is not None:
        day = "" if upcoming.date() == end.date() else f"{upcoming:%m-%d} "
        closing.append(f"{end:%H:%M}以降の投稿は、次回（{day}{upcoming:%H:%M}）のまとめで確認します。")
    if closing:
        containers.append({"type": "text", "text": "\n".join(closing)})
    # the push preview carries the count only — names and summaries stay in the body
    return fit_parts({"containers": containers, "footer": [], "preview_text": lead})


def maybe_enqueue(ledger, cfg, now=None) -> int:
    """Queue the due slot's summary once. Waits while the previous summary is still being
    sent, so a window is only chained onto a delivered one."""
    import notify_scope
    import notify_sender
    s = settings(cfg)
    cards_on = notify_scope.interactive_enabled(cfg or {}) \
        and notify_scope.delivery_scope(cfg or {}) is not None
    if s is None or not (cards_on or notify_sender.target(cfg or {}, KIND) is not None):
        return 0
    now = time.time() if now is None else now
    slot = due_slot(s, now)
    if slot is None:
        return 0
    db = ledger.db

    def last_summary():
        return db.execute(
            "SELECT event_id,payload,state,next_try FROM notify_outbox WHERE kind=? "
            "ORDER BY event_id DESC LIMIT 1", (KIND,)).fetchone()

    def payload(row) -> dict:
        try:
            doc = json.loads(row["payload"]) if row else {}
        except (ValueError, TypeError):
            doc = {}
        return doc if isinstance(doc, dict) else {}

    last = last_summary()
    if last is not None and (payload(last).get("slot") == slot.isoformat()
                             or last["state"] == "pending"
                             or (last["state"] == "failed" and last["next_try"] is not None)):
        return 0
    # chain onto the last delivered summary; before any delivery, an undelivered
    # one's window is covered again from its start
    since = payload(db.execute(
        "SELECT payload FROM notify_outbox WHERE kind=? AND state='accepted' "
        "ORDER BY event_id DESC LIMIT 1", (KIND,)).fetchone()).get("until") or payload(db.execute(
            "SELECT payload FROM notify_outbox WHERE kind=? ORDER BY event_id LIMIT 1",
            (KIND,)).fetchone()).get("since")
    if type(since) not in (int, float) or not 0 < since < now:
        since = now - FIRST_WINDOW_S
    clamped = since < now - DAY_S
    since = max(since, now - DAY_S)
    # the read-heavy body is built outside the write lock; the insert
    # re-checks that no other writer queued a summary meanwhile
    until = _window_end(db, since, now)
    if until < now and not _rows(db, since, until):
        return 0                     # only waiting posts so far — the next run looks again
    parts = build(db, cfg, since, until, slot=slot, upcoming=next_slot(s, now), clamped=clamped)
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = last_summary()
        if (current["event_id"] if current else None) != (last["event_id"] if last else None):
            return 0
        ledger.outbox_add_tx(KIND, None, {
            "text": parts_text(fit_parts(parts, NOTICE_BUDGET), "plain"),
            "parts": parts, "slot": slot.isoformat(), "since": since, "until": until},
            route="interactive" if cards_on else "text")
    return 1

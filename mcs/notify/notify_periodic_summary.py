"""前回のまとめ以降に届いた投稿を、設定した時刻ごとに1件の記録にまとめ、専用の通知先へ送る「まとめ配信」を組み立てる。

The summary is a second, coarser view next to the per-patient cards. Each
due time slot (``summary_schedule``) issues one record — an artifact of
kind ``periodic_summary`` — built only from what extraction already
stored: each post's ``summary`` (else the lines its card shows), ``events``, ``meds`` and ``requests``.
No inference runs here and attachments are not read. Every post lands in
exactly one place: 逝去・看取り, 入院, 薬局に関係, 自事業所に関係, the
count of the rest, or — when it could not be read — an explicit
not-summarized / attachment-only count.

The record is what "already reported" means: the next window starts where
the last record ended, whatever happened to its chat delivery. Posts the
per-patient notification leaves out (archived rooms, initial history,
``notify_max_age_h``) are left out here too. A post whose extraction is
still running closes the window just before it until ``GRACE_S`` passes.
The chat copy is a frozen text event for ``periodic_summary.target`` only;
the record itself stores ids, never names.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime

import mcs_queries
import self_identity
from addressee import own_target_words, target_text_matches
from mcs_config import positive_number_problem
from mcs_queries import JST
from notify_card_identity import plain_notice, project_display_name
from notify_render import live_notification_rows
from structured_view import structured_summary
import summary_markup as markup
from summary_schedule import due_slot, next_slot, settings as settings

KIND = "periodic_summary"          # the artifact kind and the outbox kind
DAY_S = 86400
FIRST_WINDOW_S = 3600     # the first summary never reaches into older unread posts
GRACE_S = 900             # how long a post may wait for its extraction
SUMMARY_CAP = 200         # characters of one entry's summary in the chat text
TITLES = {"pharmacy": "薬局に関係する内容", "own": "{own}に関係する内容",
          "admission": "入院の連絡", "eol": "ご逝去・お看取り",
          "unsummarized": "要約がまだない投稿"}
SHORT = {"pharmacy": "薬局", "own": "{own}", "admission": "入院", "eol": "ご逝去・お看取り", "unsummarized": "要約待ち"}
ICONS = {"pharmacy": "💊", "own": "🏠", "admission": "🏥", "eol": "🕊", "unsummarized": "⏳"}
# Body/summary words that make a post medication-related even when its
# request target was absent or extracted for another profession. The
# own-office target itself is centralized in addressee.py.
_PHARMACY_TEXT = re.compile(r"薬剤師|薬局|調剤|処方|残薬|一包化")


def _patient_items(facts, key) -> list:
    """Items the post states about the patient: not negated, not another person's."""
    items = facts.get(key) if isinstance(facts.get(key), list) else []
    return [i for i in items if isinstance(i, dict) and i.get("negated") is not True
            and i.get("subject") in (None, "patient", "unknown")]


def _events(facts) -> set:
    """Event kinds of the post — from records when extraction kept their subject and time."""
    if isinstance(facts.get("event_records"), list) and facts["event_records"]:
        return {r.get("kind") for r in _patient_items(facts, "event_records") if r.get("status") != "past" and r.get("unverified") is not True}
    return {e for e in facts.get("events") or [] if isinstance(e, str)} \
        if isinstance(facts.get("events"), list) else set()


def _summary(db, mid, facts) -> str | None:
    """The post's summary: the extraction's own text, else the first lines the cards show
    (a canonical projection carries facts but no free-text summary)."""
    summary = facts.get("summary")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    # whole card lines only: a line cut short could drop a request's condition
    kept = []
    for line in structured_summary(db, mid, drug_candidates=False, plain=True)[0][:2]:
        text = " ".join(line.split())
        if text and len(" / ".join([*kept, text])) > SUMMARY_CAP:
            break
        kept += [text] if text else []
    return " / ".join(kept) or None


def _section(facts, row, own_names, summary, target_words) -> str:
    """The one place a summarized post is reported under."""
    events = _events(facts)
    if "eol" in events:
        return "eol"
    if "admission" in events:
        return "admission"
    requests = facts.get("requests") if isinstance(facts.get("requests"), list) else []
    if (_patient_items(facts, "meds") or "prescription_inquiry" in events
            or any(isinstance(r, dict) and target_text_matches(r.get("to"), target_words) for r in requests)):
        return "pharmacy"
    text = f"{row['body_text'] or ''}\n{summary or ''}"
    if row["organization"] in own_names or any(name in text for name in own_names):
        return "own"
    return "pharmacy" if _PHARMACY_TEXT.search(text) else "other"


def _rows(db, cfg, since, until) -> list:
    """Posts first seen in [since, until) that the per-patient notification would also announce,
    oldest first: active rooms only, no initial history, nothing older than ``notify_max_age_h``
    or posted more than a day before the window (a history fetch is not a new post)."""
    hours = (cfg or {}).get("notify_max_age_h")
    age = hours * 3600 if positive_number_problem(hours) is None else None
    rows = [r for r in db.execute(
        """SELECT m.message_id,m.project_id,m.organization,m.posted_at_ts,m.first_seen,m.body_text,
                  m.body_state,m.notify_age_excluded
           FROM messages m JOIN patients p ON p.project_id=m.project_id
           WHERE m.first_seen>=? AND m.first_seen<? AND COALESCE(p.is_archived,0)=0
             AND COALESCE(m.body_state,'')!='deleted'
           ORDER BY m.first_seen,m.message_id""", (since, until))
        if not r["notify_age_excluded"]
        and not (r["posted_at_ts"] and r["posted_at_ts"] < max(
            since - DAY_S, r["first_seen"] - age if r["notify_age_excluded"] is None and age else 0))]
    return live_notification_rows(db, None, rows)


def _waiting(db, row, now) -> bool:
    """A post with text whose extraction may still arrive."""
    return bool((row["body_text"] or "").strip()) and row["first_seen"] > now - GRACE_S \
        and mcs_queries.current_message_facts(db, row["message_id"]) is None


def collect(db, cfg, since: float, now: float) -> dict | None:
    """The record for posts first seen from ``since``: the window ends at ``now`` or just before
    the first post still waiting for extraction. None when only waiting posts exist so far."""
    rows = _rows(db, cfg, since, now)
    until = next((r["first_seen"] for r in rows if _waiting(db, r, now)), now)
    rows = [r for r in rows if r["first_seen"] < until]
    if until < now and not rows:
        return None
    sig_cfg = (cfg or {}).get("signals")
    own_names = self_identity.self_sets(sig_cfg, db)[0]
    target_words = own_target_words(sig_cfg, db)
    record = {"since": since, "until": until, "total": len(rows), "other": 0, "attachment_only": 0, "unfetched": 0,
              "own": own_names[0] if own_names else None, "entries": []}
    for row in rows:
        facts = mcs_queries.current_message_facts(db, row["message_id"])
        if not (row["body_text"] or "").strip():
            # an empty fetched body is an attachment-only post (attachments are not read here);
            # an empty body not yet fetched is said to be not fetched, never "attachment only"
            record["attachment_only" if row["body_state"] == "full" else "unfetched"] += 1
            continue
        summary = _summary(db, row["message_id"], facts) if isinstance(facts, dict) else None
        section = "unsummarized" if not isinstance(facts, dict) else _section(facts, row, own_names, summary, target_words)
        if section == "other":
            record["other"] += 1
            continue
        record["entries"].append({
            "section": section, "project_id": row["project_id"], "message_id": row["message_id"],
            "posted_at": row["posted_at_ts"] or row["first_seen"], "summary": summary})
    return record


def _when(moment, today) -> str:
    return f"{moment:%H:%M}" if moment.date() == today else f"{moment.month}/{moment.day} {moment:%H:%M}"


def render_text(db, record, *, subtext: bool = False) -> str:
    """The record as the chat text, in ``summary_markup``'s line grammar: a title, one line of
    counts, then each section's posts and the notes. Patient names are resolved here, not stored.
    ``subtext`` writes the notes in Discord's small text."""
    slot = datetime.fromisoformat(record["slot"])
    end = datetime.fromtimestamp(record["until"], JST)
    own = markup.literal(plain_notice(record["own"], 30) or "自事業所")
    grouped = {key: [e for e in record["entries"] if e["section"] == key] for key in TITLES}
    counts = [f"{ICONS[key]} {SHORT[key].format(own=own)} {len(found)}" for key, found in grouped.items() if found]
    if record["other"]:
        counts.append(f"その他 {record['other']}")
    lines = [markup.title(f"🗒 MCS まとめ配信　{slot.month}/{slot.day}（{'月火水木金土日'[slot.weekday()]}）{slot:%H:%M}"),
             f"新着 {record['total']}件" + ("　｜　" + "　".join(counts) if counts else "")
             if record["total"] else "新しい投稿はありません。"]
    for key, entries in grouped.items():
        if not entries:
            continue
        lines += ["", markup.section(f"{ICONS[key]} {TITLES[key].format(own=own)}（{len(entries)}件）")]
        for entry in entries:
            who = plain_notice(project_display_name(db, entry["project_id"]), 40) or f"project {entry['project_id']}"
            summary = None if key == "unsummarized" else (
                plain_notice(entry["summary"], SUMMARY_CAP) or "要約なし（本文を確認してください）")
            lines.append(markup.entry(markup.literal(who), _when(datetime.fromtimestamp(entry["posted_at"], JST), end.date()),
                                      summary and markup.literal(summary)))
    notes = []
    if record["other"]:
        notes.append(f"薬局に関係しない投稿は{record['other']}件でした。")
    if record["attachment_only"]:
        notes.append(f"添付だけの投稿は{record['attachment_only']}件ありました（添付の中身は読んでいません）。")
    if record.get("unfetched"):
        notes.append(f"本文をまだ取得できていない投稿が{record['unfetched']}件あります（内容は確認できていません）。")
    if record.get("skipped"):
        notes.append(f"前回のまとめから24時間以上あいたため、それより前の{record['skipped']}件は対象にしていません。")
    if record.get("upcoming"):
        upcoming = datetime.fromisoformat(record["upcoming"])
        notes.append(f"{end:%H:%M}以降の投稿は、次回（{_when(upcoming, end.date())}）のまとめで確認します。")
    if notes:
        lines += ["", *(markup.note(text, subtext=subtext) for text in notes)]
    return "\n".join(lines)


def maybe_issue(ledger, cfg, now=None) -> int:
    """Issue the due slot's record once, and queue its chat copy when a dedicated target is set."""
    import notify_sender
    s = settings(cfg)
    if s is None:
        return 0
    now = time.time() if now is None else now
    slot = due_slot(s, now)
    if slot is None:
        return 0
    db = ledger.db
    last_id, last = mcs_queries.latest_artifact(db, KIND)
    last = last or {}
    if last.get("slot") == slot.isoformat():
        return 0
    since = last.get("until")
    if type(since) not in (int, float) or not 0 < since < now:
        since = now - FIRST_WINDOW_S
    # the read-heavy body is built outside the write lock; the insert
    # re-checks that no other writer issued a summary meanwhile
    record = collect(db, cfg, max(since, now - DAY_S), now)
    if record is None:
        return 0                     # only waiting posts so far — the next run looks again
    upcoming = next_slot(s, now)
    record.update(slot=slot.isoformat(), upcoming=upcoming.isoformat() if upcoming else None,
                  skipped=len(_rows(db, cfg, since, now - DAY_S)) if since < now - DAY_S else 0)
    target = notify_sender.target(cfg or {}, KIND)
    text = render_text(db, record, subtext=(target or "").startswith("discord:"))
    with db:
        db.execute("BEGIN IMMEDIATE")
        if mcs_queries.latest_artifact(db, KIND)[0] != last_id:
            return 0
        ledger.artifact_add_tx(KIND, json.dumps(record, ensure_ascii=False))
        if target is not None:
            ledger.outbox_add_tx(KIND, None, {"text": text, "slot": record["slot"]})
    return 1

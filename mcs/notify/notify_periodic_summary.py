"""前回のまとめ以降に届いた投稿を、設定した時刻ごとに1件の記録にまとめ、専用の通知先へ送る「まとめ配信」を組み立てる。

The summary is a second, coarser view next to the per-patient cards. Each
due time slot (``summary_schedule``) issues one record — an artifact of
kind ``periodic_summary`` — built only from what extraction already
stored: each post's ``summary`` (else the lines its card shows), ``events``, ``meds``,
``patient_context`` and ``requests``. No inference runs here and attachments are not read.
Every post lands in exactly one place: 逝去・看取り, 入院, 退院・転院, 処方の変更, 服薬状況,
薬局に関係, 自事業所に関係, the count of the rest, or — when it could not be read — an
explicit not-summarized / attachment-only count. What a post states is reported as stated:
nothing here compares it with an earlier post.

The record is what "already reported" means: the next window starts where
the last record ended, whatever happened to its chat delivery. Posts the
per-patient notification leaves out (archived rooms, initial history,
``notify_max_age_h``) are left out here too. A post whose extraction is
still running closes the window just before it until ``GRACE_S`` passes.
The chat copy is a frozen text event for ``periodic_summary.target`` only;
the record itself stores ids, never names. When a home-care ledger exists, its
facility, room and absence context is read once, read-only, and drawn straight
into that text; the record keeps none of it, only a flag when it could not be read.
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
from medication_queries import CHANGE_ACTIONS, med_capability_evidence, med_is_patient_current
from mcs_queries import JST
from notify_card_identity import plain_notice, project_display_name, project_identity
from notify_preview import masked_name, preview_privacy
from notify_render import live_notification_rows
from structured_view import structured_summary
import homecare_mcs_context
import summary_markup as markup
from summary_schedule import due_slot, next_slot, settings as settings

KIND = "periodic_summary"          # the artifact kind and the outbox kind
DAY_S = 86400
FIRST_WINDOW_S = 3600     # the first summary never reaches into older unread posts
GRACE_S = 900             # how long a post may wait for its extraction
SUMMARY_CAP = 200         # characters of one entry's summary in the chat text
# One badge per place a post is reported under, in display order: (icon, short name, full name).
# Each listed post carries its icon; the counts line pairs every icon with its short name.
SECTIONS = {
    "med_change": ("🔄", "処方変更", "処方の変更"),
    "adherence": ("📋", "服薬状況", "服薬状況（残薬・飲み忘れなど）"),
    "pharmacy": ("💊", "薬局", "薬局に関係する内容"),
    "own": ("🏠", "{own}", "{own}に関係する内容"),
    "admission": ("🏥", "入院", "入院の連絡"),
    "discharge": ("🚪", "退院・転院", "退院・転院の連絡"),
    "eol": ("🕊", "逝去・看取り", "ご逝去・お看取り"),
    "unsummarized": ("⏳", "要約待ち", "要約がまだない投稿"),
}
# medication_management details that describe how the medicines are actually taken and kept
_ADHERENCE_KEYS = frozenset({
    "actual_dose", "actual_frequency", "residual_quantity", "missed_doses", "swallowing", "self_management",
    "supporter", "support_method", "medication_manager", "storage_status", "storage_place"})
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
        # 「入院した場合は連絡を」 is not an admission; a scheduled one is still an admission notice
        return {r["kind"] for r in _patient_items(facts, "event_records") if isinstance(r.get("kind"), str)
                and r.get("status") not in ("past", "conditional") and r.get("unverified") is not True}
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
    for key, kinds in (("eol", {"eol"}), ("admission", {"admission"}), ("discharge", {"discharge", "transfer"})):
        if events & kinds:
            return key
    meds = _patient_items(facts, "meds")
    # the same reading of "the prescription changed" as the signals: not a past report, not 「〜は出来ない」
    if any(m.get("action") in CHANGE_ACTIONS and med_is_patient_current(m)
           and not med_capability_evidence(m.get("evidence")) for m in meds):
        return "med_change"
    if any(c.get("category") == "medication_management" and c.get("unverified", False) is False
           and any(isinstance(d, dict) and isinstance(d.get("key"), str) and d["key"] in _ADHERENCE_KEYS
                   for d in (c["details"] if isinstance(c.get("details"), list) else ()))
           for c in _patient_items(facts, "patient_context")):
        return "adherence"
    requests = facts.get("requests") if isinstance(facts.get("requests"), list) else []
    if (meds or "prescription_inquiry" in events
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


COUNTED = ("other", "attachment_only", "unfetched")   # buckets the text counts without listing


def record_project_ids(record) -> list[int]:
    """Every room the record lists or counts, so archiving any of them reaches the queued text."""
    ids = {e["project_id"] for e in record["entries"]}
    ids.update(int(pid) for pid in (record.get("project_counts") or {}))
    return sorted(ids)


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
    # project_counts keeps each room's share of the counted-only buckets, so a room archived
    # before the send leaves the counts as well as the entries (text_without_archived)
    record = {"since": since, "until": until, "total": len(rows), **dict.fromkeys(COUNTED, 0),
              "own": own_names[0] if own_names else None, "entries": [], "project_counts": {}}

    def count(row, bucket):
        record[bucket] += 1
        room = record["project_counts"].setdefault(str(row["project_id"]), dict.fromkeys(COUNTED, 0))
        room[bucket] += 1

    for row in rows:
        facts = mcs_queries.current_message_facts(db, row["message_id"])
        if not (row["body_text"] or "").strip():
            # an empty fetched body is an attachment-only post (attachments are not read here);
            # an empty body not yet fetched is said to be not fetched, never "attachment only"
            count(row, "attachment_only" if row["body_state"] == "full" else "unfetched")
            continue
        summary = _summary(db, row["message_id"], facts) if isinstance(facts, dict) else None
        section = "unsummarized" if not isinstance(facts, dict) else _section(facts, row, own_names, summary, target_words)
        if section == "other":
            count(row, "other")
            continue
        entry = {"section": section, "project_id": row["project_id"], "message_id": row["message_id"],
                 "posted_at": row["posted_at_ts"] or row["first_seen"], "summary": summary}
        record["entries"].append(entry)
    return record


def _when(moment, today) -> str:
    return f"{moment:%H:%M}" if moment.date() == today else f"{moment.month}/{moment.day} {moment:%H:%M}"


_ABSENCE_LABELS = {"hospital": "入院中", "overnight": "外泊中", "short_stay": "短期入所中", "pause": "休止中"}


def _homecare_suffix(project, base, privacy) -> str:
    """A compact place/status suffix; a facility group is never drawn as if it were one resident."""
    if not isinstance(project, dict) or not project.get("residents"):
        return ""
    residents = project["residents"]
    if privacy == "minimal":
        return ""
    if project.get("kind") == "facility_group":
        facilities = sorted({r.get("facility_name") for r in residents if r.get("facility_name")})
        facility = facilities[0] if len(facilities) == 1 else "複数施設" if facilities else "施設"
        if facility == base:
            facility = "施設"
        return f"（{facility}グループ・入居者{len(residents)}名・入居者未仕分け）"
    resident = residents[0]
    room = resident.get("room_label") if privacy == "full" else ""
    place = " ".join(part for part in (resident.get("facility_name"), resident.get("unit_name"), room) if part)
    parts = [place] if place else []
    if resident.get("absence_kind") in _ABSENCE_LABELS:
        parts.append(_ABSENCE_LABELS[resident["absence_kind"]])
    return f"（{'・'.join(parts)}）" if parts else ""


def _is_group(db, project_id, place) -> bool:
    """A facility group room by its ledger link, else by the MCS room type when the ledger has no link."""
    if place:
        return place.get("kind") == "facility_group"
    identity = project_identity(db, project_id)
    return bool(identity and identity["group"])


def render_text(db, record, *, subtext: bool = False, places=None, privacy="full") -> str:
    """The record as the chat text, in ``summary_markup``'s line grammar: a title, one line of
    counts that names every icon, each post led by its icon, and one line of notes. Patient names
    are resolved here, not stored; ``places`` is the home-care context read for this text only.
    ``subtext`` writes the notes in Discord's small text."""
    slot = datetime.fromisoformat(record["slot"])
    end = datetime.fromtimestamp(record["until"], JST)
    own = markup.literal(plain_notice(record["own"], 30) or "自事業所")
    grouped = {key: [e for e in record["entries"] if e["section"] == key] for key in SECTIONS}
    counts = [f"{SECTIONS[key][0]} {SECTIONS[key][1].format(own=own)} {len(found)}" for key, found in grouped.items() if found]
    if record["other"]:
        counts.append(f"その他 {record['other']}")
    lines = [markup.title(f"🗒 MCS まとめ配信　{slot.month}/{slot.day}（{'月火水木金土日'[slot.weekday()]}）{slot:%H:%M}"),
             f"新着 {record['total']}件" + ("　｜　" + "　".join(counts) if counts else "")
             if record["total"] else "記録された新しい投稿はありません。"]
    for key, entries in grouped.items():
        for entry in entries:
            who = plain_notice(project_display_name(db, entry["project_id"]), 40) or f"project {entry['project_id']}"
            place = (places or {}).get(entry["project_id"])
            if privacy != "full":
                group = _is_group(db, entry["project_id"], place)
                who = ("施設グループ" if group else "患者記録") if privacy == "minimal" else who if group else masked_name(who)
            who += _homecare_suffix(place, who, privacy)
            summary = None if key == "unsummarized" or privacy == "minimal" else (
                plain_notice(entry["summary"], SUMMARY_CAP) or "要約なし（本文を確認してください）")
            lines.append(markup.entry(SECTIONS[key][0], markup.literal(who),
                                      _when(datetime.fromtimestamp(entry["posted_at"], JST), end.date()),
                                      summary and markup.literal(summary)))
    # what was not read is said, never left out: an unread attachment or body is not "nothing there"
    notes = []
    if record["attachment_only"]:
        notes.append(f"添付のみ {record['attachment_only']}件（中身は未読）")
    if record.get("unfetched"):
        notes.append(f"本文未取得 {record['unfetched']}件（内容は未確認）")
    if record.get("homecare_unread") and privacy != "minimal":  # minimal shows no place, so nothing is missing
        notes.append("施設・居室の情報は読めませんでした")
    if record.get("archived_omitted"):
        notes.append(f"アーカイブした患者の{record['archived_omitted']}件は省きました")
    if record.get("skipped"):
        notes.append(f"24時間より前の{record['skipped']}件は対象外")
    if record.get("upcoming"):
        upcoming = datetime.fromisoformat(record["upcoming"])
        notes.append(f"{end:%H:%M}以降は次回（{_when(upcoming, end.date())}）")
    if notes:
        lines.append(markup.note(" ／ ".join(notes), subtext=subtext))
    return "\n".join(lines)


def _homecare_places(record, now):
    """The home-care context of the record's rooms, read-only, and whether a ledger that exists could not be read.

    No ledger file means the feature is not in use: no context and nothing to say. A locked ledger, an
    older or foreign schema or any read error gives no context and a note, never a lost summary.
    """
    import notify_homecare
    on_date = datetime.fromtimestamp(now, JST).date().isoformat()
    homecare, state = notify_homecare.open_readonly()
    if homecare is None:
        return {}, state == "unreadable"
    try:
        return homecare_mcs_context.projects(
            homecare, {entry["project_id"] for entry in record["entries"]}, on_date=on_date), False
    except notify_homecare.READ_ERRORS:
        return {}, True
    finally:
        homecare.close()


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
    places, unread = _homecare_places(record, now)
    if unread:
        record["homecare_unread"] = True
    target = notify_sender.target(cfg or {}, KIND)
    render = {"subtext": (target or "").startswith("discord:"), "privacy": preview_privacy(cfg),
              "places": {str(pid): place for pid, place in places.items()}}
    text = render_text(db, record, subtext=render["subtext"], places=places, privacy=render["privacy"])
    with db:
        db.execute("BEGIN IMMEDIATE")
        if mcs_queries.latest_artifact(db, KIND)[0] != last_id:
            return 0
        record_id = ledger.artifact_add_tx(KIND, json.dumps(record, ensure_ascii=False))
        if target is not None:
            # the listed patients travel with the text; the record and its render inputs let the
            # send drop a patient archived meanwhile (text_without_archived) instead of the whole text
            ledger.outbox_add_tx(KIND, None, {"text": text, "slot": record["slot"],
                                              "project_ids": record_project_ids(record),
                                              "record_id": record_id, "render": render})
    return 1


def payload_without_archived(db, payload, archived) -> dict | None:
    """The queued payload fixed without ``archived`` patients: its text re-rendered from the record,
    those patients dropped from ``project_ids`` and kept in ``archived_project_ids`` (so a later trim
    leaves them out too). None when the text cannot be re-rendered (see ``text_without_archived``)."""
    earlier = payload.get("archived_project_ids")
    omitted = set(archived) | {pid for pid in (earlier if isinstance(earlier, list) else [])
                               if type(pid) is int}
    text = text_without_archived(db, payload, omitted)
    if text is None:
        return None
    return {**payload, "text": text,
            "project_ids": [pid for pid in payload["project_ids"] if pid not in omitted],
            "archived_project_ids": sorted(omitted)}


def text_without_archived(db, payload, archived) -> str | None:
    """The queued summary's text again without the entries of ``archived`` patients and with a note
    saying so, or None when the event froze only its text (queued by an older version) or its record is gone."""
    render = payload.get("render")
    record_id = payload.get("record_id")
    if not isinstance(render, dict) or type(record_id) is not int:
        return None
    row = db.execute("SELECT content FROM artifacts WHERE artifact_id=? AND kind=?", (record_id, KIND)).fetchone()
    try:
        record = json.loads(row["content"]) if row is not None else None
        places = {int(pid): place for pid, place in (render.get("places") or {}).items()}
    except (ValueError, TypeError, AttributeError, RecursionError):
        return None
    if not isinstance(record, dict) or not isinstance(record.get("entries"), list):
        return None
    kept = [entry for entry in record["entries"] if entry.get("project_id") not in archived]
    omitted = len(record["entries"]) - len(kept)
    rooms = record.get("project_counts")
    rooms = rooms if isinstance(rooms, dict) else {}
    for pid in archived:
        room = rooms.get(str(pid))
        if not isinstance(room, dict):
            continue
        for bucket in COUNTED:
            n = room.get(bucket)
            if type(n) is int and 0 < n <= record.get(bucket, 0):
                record[bucket] -= n
                omitted += n
    record.update(entries=kept, total=record["total"] - omitted, archived_omitted=omitted)
    return render_text(db, record, subtext=render.get("subtext") is True, places=places,
                       privacy=render.get("privacy", "full"))

"""通知カードが指す投稿と患者・日時の識別および短い表示名を求める。"""
from __future__ import annotations

import json
import sqlite3
from mcs_util import positive
from mcs_contract import project_url, valid_group_name, valid_id


# Card layouts 6 and 7: each post's summary leads with 📌 依頼 and 薬剤,
# and the heading icon follows the card state. Layouts 4-6 are reply-card
# threads (a card per post); 1-3 and 7 cover their whole thread. The
# later pairs below (8 with 9, 10 with 11) keep those two faces, so the
# action-first features stay a linear ``layout >= ACTION_FIRST_LAYOUT``.
ACTION_FIRST_LAYOUT = 6


REPLY_LAYOUTS = frozenset({4, 5, 6, 8, 10, 12})


# Layout 7 is the face-card counterpart of 6 (LINE WORKS, Discord without
# reply cards, signal and digest cards). On LINE WORKS a stamp-only change
# no longer issues a new post there (owner decision 2026-11-16).
QUIET_STAMP_LAYOUT = 7


# Layouts 8 and 9 keep the faces of 6 (reply-card threads) and 7 (every other
# card) and word each post's summary in tiers: the summary sentence, what to
# do, what changed, then what is not a confirmed statement about the patient
# (post_summary_tiers). Earlier cards keep their wording, so none is re-posted.
TIERED_LAYOUT = 8


# Layouts 10 and 11 keep the tiered faces and part the original-check rows from
# the confirmed output with a rule line; their section label, counted bare-event rows,
# and duplicate 要点 wording are render-time wording only. Earlier cards keep their wording.
SUMMARY_CLARITY_LAYOUT = 10


# Layouts 12 and 13 keep the clarity faces and use concise Japanese wording
# in newly written cards. Earlier cards keep their wording and fingerprints.
CONCISE_LAYOUT = 12


def reply_layout(layout) -> bool:
    """Whether a card of ``layout`` is one post's reply card (or its root)."""
    return (layout or 1) in REPLY_LAYOUTS


def quiet_stamp_layout(layout) -> bool:
    """Whether a card of ``layout`` leaves a stamp-only change to its next render (face cards from layout 7)."""
    return (layout or 1) >= QUIET_STAMP_LAYOUT and not reply_layout(layout)


def patient_name(db, pid) -> str:
    if not positive(pid):
        return ""
    r = db.execute("SELECT patient_name FROM patients "
                   "WHERE project_id=?", (pid,)).fetchone()
    return (r["patient_name"] or "").strip() if r else ""


def project_identity(db, pid, *, extra=None, bounded_patient=False, sqlite_id=False):
    """Read display identity and an optional field from one patient row."""
    if not valid_id(pid) and not (sqlite_id and type(pid) is int):
        return None
    if extra not in (None, "station_name", "is_archived"):
        raise ValueError("invalid identity field")
    patient = ("CASE WHEN typeof(patient_name)='text' AND octet_length(patient_name)<=1024 "
               "AND instr(CAST(patient_name AS BLOB),x'00')=0 THEN patient_name END"
               if bounded_patient else "patient_name")
    extra_sql = f",{extra} AS extra" if extra else ",NULL AS extra"
    group_test = "CASE WHEN typeof(project_type)='text' AND project_type='group' THEN 1 ELSE 0 END"
    try:
        row = db.execute(
            f"SELECT {patient} AS patient_name,{group_test} AS is_group,"
            "CASE WHEN typeof(group_id)='integer' AND group_id>0 THEN group_id END AS group_id,"
            "CASE WHEN project_type='group' AND typeof(group_id)='integer' AND group_id>0 "
            "THEN CASE WHEN typeof(group_name)='text' AND octet_length(group_name)<=512 "
            "THEN CASE WHEN instr(CAST(group_name AS BLOB),x'00')=0 THEN group_name END END END AS group_name "
            f"{extra_sql} FROM patients WHERE project_id=?", (pid,)).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) in {"no such column: group_name", "no such column: group_id",
                        "no such column: project_type"}:
            try:
                row = db.execute(f"SELECT {patient} AS patient_name,{group_test} AS is_group,"
                                 f"NULL AS group_id,NULL AS group_name {extra_sql} "
                                 "FROM patients WHERE project_id=?", (pid,)).fetchone()
            except sqlite3.OperationalError as old_exc:
                if str(old_exc) != "no such column: project_type":
                    raise
                row = db.execute(f"SELECT {patient} AS patient_name,0 AS is_group,"
                                 f"NULL AS group_id,NULL AS group_name {extra_sql} "
                                 "FROM patients WHERE project_id=?", (pid,)).fetchone()
        else:
            raise
    if row is None:
        return None
    group = row["is_group"] == 1
    name = valid_group_name(row["group_name"]) if group and valid_id(pid) and valid_id(row["group_id"]) else None
    return {"group": group, "group_name": plain_notice(name, 120) if name else "",
            "patient_name": row["patient_name"], "extra": row["extra"]}


def project_display_name(db, pid, *, sqlite_id=False) -> str:
    """Display name only; never use for clinical patient identification."""
    identity = project_identity(db, pid, sqlite_id=sqlite_id)
    if identity is None:
        return ""
    if identity["group"]:
        return identity["group_name"]
    return (identity["patient_name"] or "").strip()


def room_url(db, pid) -> str | None:
    """The MCS address of a patient room; None for a group room or unknown row, whose address is not
    derived from the project ID."""
    identity = project_identity(db, pid)
    return None if identity is None or identity["group"] else project_url(pid)


def patient_label(db, pid) -> str:
    """Display label capped at 30 characters, else ``project <pid>``."""
    return inline_text(project_display_name(db, pid), 30) or f"project {pid}"


UNKNOWN_DATE = "日付不明"


UNKNOWN_CLOCK_LABEL = "時刻不明"


def mmdd(posted_at) -> str:
    """MM-DD of ISO local text without re-parsing zones, or UNKNOWN_DATE — never a row of ?? placeholders."""
    if isinstance(posted_at, str) and len(posted_at) >= 10:
        return posted_at[5:10]
    return UNKNOWN_DATE


def posted_hhmm(posted_at) -> str:
    if isinstance(posted_at, str) and len(posted_at) >= 16:
        return posted_at[11:16]
    return UNKNOWN_CLOCK_LABEL


def posted_time_label(posted_at) -> str:
    """MM-DD HH:MM of a post, or plain words when no time is stored (日時未取得) or it cannot be read
    (日時不明); a known day without a time keeps the day."""
    if not posted_at:
        return "日時未取得"
    day = mmdd(posted_at)
    return "日時不明" if day == UNKNOWN_DATE else f"{day} {posted_hhmm(posted_at)}"



def batch_message_ids(card):
    """Message ids of a patient-batch thread card, or None for an ordinary thread."""
    if card["kind"] != "thread":
        return None
    try:
        anchor_raw = card["anchor_key"]
    except (KeyError, IndexError):
        return None
    try:
        anchor = json.loads(anchor_raw or "{}")
    except (ValueError, TypeError, RecursionError):
        return None
    ids = anchor.get("batch_message_ids") if isinstance(anchor, dict) else None
    if not isinstance(ids, list) or not ids or not all(type(x) is int and x > 0 for x in ids):
        return None
    return sorted(set(ids))

def batch_groups(card):
    """{project_id: [message_id]} of a batch thread card spanning several projects,
    or None for an ordinary thread or a legacy single-project batch."""
    if batch_message_ids(card) is None:
        return None
    try:
        anchor = json.loads(card["anchor_key"] or "{}")
    except (ValueError, TypeError, RecursionError, KeyError):
        return None
    groups = anchor.get("batch_groups") if isinstance(anchor, dict) else None
    if not isinstance(groups, dict) or not groups:
        return None
    out = {}
    for key, ids in groups.items():
        try:
            pid = int(key)
        except (TypeError, ValueError):
            continue
        if pid > 0 and isinstance(ids, list) and all(type(x) is int and x > 0 for x in ids):
            out[pid] = sorted(set(ids))
    return out or None


def multi_project_batch(card):
    """True when a batch card spans more than one resident project."""
    groups = batch_groups(card)
    return groups is not None and len(groups) > 1


def batch_pairs(card, message_ids):
    """[(project_id, message_id)] of exact batch membership — group pairs when the
    batch spans projects, else the card's project for each id."""
    groups = batch_groups(card)
    if groups:
        return [(pid, mid) for pid, ids in sorted(groups.items()) for mid in ids]
    return [(card["project_id"], mid) for mid in message_ids]


def batch_where(card, message_ids):
    """(sql, args) matching exactly this batch's rows: project pairs when the batch
    spans projects, else the card's own project with exact membership."""
    import json as _json
    groups = batch_groups(card)
    if groups:
        pairs = [(pid, mid) for pid, ids in sorted(groups.items()) for mid in ids]
        marks = ",".join("(?,?)" for _ in pairs)
        args = [v for pair in pairs for v in pair]
        return f"(project_id,message_id) IN (VALUES {marks})", args
    return "project_id=? AND message_id IN (SELECT value FROM json_each(?))",             [card["project_id"], _json.dumps(message_ids)]


def reply_source(card):
    """The reply a layout-4 reply card shows, or None for any other card."""
    if card["kind"] != "thread":
        return None
    try:
        anchor = json.loads(card["anchor_key"] or "{}")
    except (ValueError, TypeError, RecursionError):
        return None
    source = anchor.get("source") if isinstance(anchor, dict) else None
    return source if type(source) is int and source > 0 else None


def own_post(card, *, legacy_scope=False):
    """The one post a layout-4 thread card is about (its reply, or the root),
    or None for cards that cover their whole thread."""
    if card["kind"] != "thread" or batch_message_ids(card) is not None:
        return None
    layout = (card["layout"] if "layout" in card.keys() else 1) or 1
    if not legacy_scope and "transport" in card.keys() and card["transport"] == "slack":
        return reply_source(card) or card["root_message_id"]
    return (reply_source(card) or card["root_message_id"]) if reply_layout(layout) else None


def anchor_keys(card) -> list:
    try:
        anchor = json.loads(card["anchor_key"] or "{}")
    except (ValueError, TypeError, RecursionError):
        anchor = {}
    if card["kind"] == "thread":
        return [card["root_message_id"]]
    keys = anchor.get("signal_keys") if isinstance(anchor, dict) else None
    return [k for k in keys if type(k) is str and k] if isinstance(keys, list) else []


def plain_notice(text, cap) -> str:
    """Frozen outbox-notice text (⏰ reminders, 🌅 digest) — one line,
    at most ``cap`` characters, no mention/broadcast syntax."""
    t = " ".join(str(text or "").split())[:cap]
    return t.replace("<", "＜").replace(">", "＞").replace("@", "＠")


def inline_text(text, cap) -> str:
    """Free text (typed by staff) shown on one footer line — no line
    breaks and no ``<``/``>`` so it can never form a mention/broadcast."""
    t = " ".join(str(text or "").split())
    t = t.replace("<", "＜").replace(">", "＞")
    return t if len(t) <= cap else t[:cap - 1] + "…"

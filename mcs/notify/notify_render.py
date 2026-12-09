"""Interactive notification cards — display model.

Pure read-only "what the card looks like" half of notify_cards: given a
db handle and a card row it computes containers, footer, the shown-set
and page packing. No state mutation, no token minting, no transport —
notify_cards owns the lifecycle; this module owns the pixels. Everything
here is deterministic over the ledger so content fingerprints (source_fp
/ content_fp) can detect drift.
"""
from __future__ import annotations

from notify_render_layout import (
    MENTION_TOKEN_PATTERN as MENTION_TOKEN_PATTERN,
    PAGE_TEXT_BUDGET as PAGE_TEXT_BUDGET,
    PARTS_TEXT_BUDGET as PARTS_TEXT_BUDGET,
    SECTION_RULE as SECTION_RULE,
    _FOLD_RE as _FOLD_RE,
    _PAGE_RESERVE as _PAGE_RESERVE,
    _add_page_marker as _add_page_marker,
    _blocks_len as _blocks_len,
    _cap_card_text as _cap_card_text,
    _fit_item as _fit_item,
    _footer_len as _footer_len,
    _pack_pages as _pack_pages,
    _text_cost as _text_cost,
    display_text as display_text,
    fit_parts as fit_parts,
    parts_text as parts_text,
    presenter as presenter,
    render_text as render_text
)


import json
import notify_homecare
import mcs_queries
import initial_import_state

from stamp_read import reaction_actor_summary
from mcs_util import payload_hash, positive
from mcs_config import positive_number_problem
from message_observations import get_message_metadata
from message_metadata import is_self_sender, mentions_self
from stamp_format import stamp_counts, thread_stamp_line, actor_line
import structured_view
from notify_scope import latest_signals, notify_cfg
from signal_store import _signal_tier
import clinical_urgency
from notify_card_identity import ACTION_FIRST_LAYOUT as ACTION_FIRST_LAYOUT, QUIET_STAMP_LAYOUT as QUIET_STAMP_LAYOUT, REPLY_LAYOUTS as REPLY_LAYOUTS, TIERED_LAYOUT as TIERED_LAYOUT, SUMMARY_CLARITY_LAYOUT as SUMMARY_CLARITY_LAYOUT, CONCISE_LAYOUT as CONCISE_LAYOUT, quiet_stamp_layout as quiet_stamp_layout, UNKNOWN_DATE as UNKNOWN_DATE, anchor_keys as anchor_keys, batch_message_ids as batch_message_ids, inline_text as inline_text, mmdd as mmdd, own_post as own_post, patient_label as patient_label, patient_name as patient_name, plain_notice as plain_notice, posted_time_label as posted_time_label, project_display_name as project_display_name, project_identity as project_identity, reply_layout as reply_layout, reply_source as reply_source, room_url as room_url
from notify_signal_text import SIGNAL_TYPE_LABEL as SIGNAL_TYPE_LABEL, URGENCY_PLAIN as URGENCY_PLAIN, _signal_compact as _signal_compact, patient_heading as patient_heading, signal_evidence as signal_evidence, signal_label as signal_label, signal_state_suffix
from notify_preview import _preview_post as _preview_post, extraction_failed as extraction_failed, masked_name as masked_name, notification_preview as notification_preview, preview_header as preview_header, preview_line as preview_line, preview_privacy as preview_privacy, structured_block as structured_block
from notify_card_footer import UNKNOWN_ACTOR as UNKNOWN_ACTOR, _footer as _footer, actor_label as actor_label, card_reaction_lines as card_reaction_lines, card_reactions as card_reactions, current_ackers as current_ackers, feedback_pending as feedback_pending, lineworks_member_names as lineworks_member_names, open_tasks as open_tasks, today_jst as today_jst


# heading icon by card state on layout-6 thread cards (owner 2026-11-15):
# 確認 is the ack record of the current content, not completed work
STATE_ICONS = {"acked": "✅", "assigned": "👤", None: "💬"}

PAGE_DIGEST = 5           # digest candidates per page (count cap)
PAGE_THREAD = 8           # messages per page on a thread card (count cap)
# Components V2 hard ceiling: 4000 chars summed over all TextDisplay
# items including heading/footer/wrappers (cards.py MAX_TOTAL_TEXT).
# Pages pack items until this budget — a signal item alone over budget
# gets its own page and a hard cap marker.
CARD_TEXT_BUDGET = 4000
BODY_MAX_CHARS = 6000


def _deleted_line(posted_at, sender: str) -> str:
    """A deleted post's line: its time and sender when known, never a
    placeholder for an unknown time."""
    when = posted_time_label(posted_at)
    known = [x for x in (when if when not in ("日時未取得", "日時不明") else "",
                         sender if sender not in ("", "?") else "") if x]
    return " ".join(known + ["（削除された投稿）"])


def thread_stamp_row(db, mid, sender_id, *, observed_time=True) -> str:
    """A post's stamp row for its thread message, or "" for an observed
    zero (owner 2026-10-07) or only one's own stamp (owner 2026-10-26):
    unfetched and failed still show."""
    meta = get_message_metadata(db, mid)
    meta["own_post"] = is_self_sender(db, sender_id)
    if stamp_counts(meta) == {} and not meta["last_error"]:
        return ""
    return thread_stamp_line(meta, reaction_actor_summary(db, mid), observed_time=observed_time)


def _sender_tag(m, db=None) -> str:
    """Message sender header — name plus profession・organization when
    the ledger stores them (same metadata the text notify path shows)."""
    name = m["sender_name"] or "?"
    if db is not None and is_self_sender(db, m["sender_id"]):
        name += "（自分）"
    meta = "・".join(x for x in (m["profession"], m["organization"]) if x)
    return f"{name}（{meta}）" if meta else name


def _card_created(card):
    try:
        return card["created_at"]
    except (KeyError, IndexError):
        return None


def batch_residency_names(db, card) -> tuple[str | None, str | None, int]:
    """(facility name, unit name, resident project count) a batch card spans —
    (None, None, 0) for an ordinary thread; no names when the homecare ledger has no
    placement or cannot answer (missing, unreadable, older schema)."""
    from notify_card_identity import batch_groups
    groups = batch_groups(card)
    if not groups:
        return None, None, 0

    def query(hc):
        import homecare_links
        patients = []
        for project_id in groups:
            patients += homecare_links.patients_of(hc, project_id)
        if not patients:
            return None, None
        from datetime import datetime
        from mcs_queries import JST
        today = datetime.now(JST).strftime("%Y-%m-%d")
        marks = ",".join("?" for _ in patients)
        rows = hc.execute(
            "SELECT DISTINCT r.facility_id,r.unit_id FROM patient_residencies r"
            " WHERE r.patient_id IN (" + marks + ")"
            " AND r.started_on<=? AND (r.ended_on IS NULL OR r.ended_on>=?)",
            (*patients, today, today)).fetchall()
        facilities = {row["facility_id"] for row in rows}
        units = {row["unit_id"] for row in rows if row["unit_id"]}
        facility = unit = None
        if len(facilities) == 1:
            row = hc.execute("SELECT name FROM facilities WHERE facility_id=?",
                             (next(iter(facilities)),)).fetchone()
            facility = row["name"] if row else None
        if len(units) == 1 and len(facilities) == 1:
            row = hc.execute("SELECT name FROM facility_units WHERE unit_id=?",
                             (next(iter(units)),)).fetchone()
            unit = row["name"] if row else None
        return facility, unit

    facility, unit = notify_homecare.read(query, (None, None))
    return facility, unit, len(groups)


def thread_heading(db, card) -> str:
    """The card face heading: the facility for a multi-resident batch, the patient otherwise."""
    facility, unit, count = batch_residency_names(db, card)
    if facility is not None and count > 1:
        place = f"{facility} {unit}" if unit else facility
        return f"💬 {place} まとめ"
    if count > 1:
        return "💬 まとめ配信"
    return f"💬 {patient_heading(db, card['project_id'])}"


def _thread_context(db, card, msgs, stored, *, legacy_scope=False) -> str:
    """② 投稿数 · 未取得の返信 · 添付件数 · 自分宛て — only facts that
    are present; '' when there is nothing to say beyond the posts."""
    live = [m for m in msgs if m["body_state"] != "deleted"]
    parts = [f"{len(msgs)}投稿"] if msgs else []
    own = own_post(card, legacy_scope=legacy_scope)
    replies = (msgs[0].get("reply_count") or 0) if msgs else 0
    if stored != len(msgs) or own == card["root_message_id"]:
        root = db.execute("SELECT reply_count FROM messages WHERE message_id=? AND project_id=?",
                          (card["root_message_id"], card["project_id"])).fetchone()
        replies = (root[0] or 0) if root else 0
    if own == card["root_message_id"]:
        # A one-post root face does not show its saved replies. Count their
        # identities, including deleted/held posts, before declaring a gap.
        saved = db.execute(
            "SELECT COUNT(*) FROM messages WHERE parent_id=? AND project_id=? "
            "AND message_id<>?", (card["root_message_id"], card["project_id"],
                                    card["root_message_id"])).fetchone()[0]
        missing = replies - saved
    elif own is not None:
        missing = 0       # thread-wide fetch gaps belong to the root card
    else:
        missing = replies - (stored - 1)
    if missing > 0:
        parts.append(f"返信未取得 {missing}件")
    ids = [m["message_id"] for m in live]
    if ids:
        ph = ",".join("?" * len(ids))
        files = db.execute(f"SELECT COUNT(*) FROM attachments "
                           f"WHERE message_id IN ({ph})", ids).fetchone()[0]
        if files:
            parts.append(f"📎 {files}")
        import self_identity
        me = self_identity.self_sender_id(db)
        if me is not None and any(
                mentions_self(get_message_metadata(db, mid), me)
                for mid in ids):
            parts.append("@自分宛て")
    return " · ".join(parts)


def progress_state(db, mid, cfg):
    if not isinstance(cfg, dict):
        return None
    import extraction_progress
    row = db.execute("SELECT * FROM messages WHERE message_id=?", (mid,)).fetchone()
    return extraction_progress.message_progress(db, row, cfg=cfg) if row is not None else None


PROCESSING_STATUS_LABELS = {
    "attention": "解析未完了・要確認", "unknown": "状況不明", "processing": "解析中",
    "preparing": "結果を準備中", "complete": "解析完了",
}


def _page_processing_status(progresses):
    if not progresses:
        return "unknown"
    valid = []
    for progress in progresses:
        if (not isinstance(progress, dict)
                or progress.get("state") not in ("processing", "complete", "attention")
                or type(progress.get("completed")) is not int
                or type(progress.get("total")) is not int
                or not 0 <= progress["completed"] <= progress["total"]
                or (progress["state"] == "complete" and progress["completed"] != progress["total"])):
            valid.append(None)
        else:
            valid.append(progress)
    if any(progress and progress["state"] == "attention" for progress in valid):
        return "attention"
    if any(progress is None for progress in valid):
        return "unknown"
    pending = [progress for progress in valid if progress["state"] == "processing"]
    if any(progress["total"] == 0 or progress["completed"] < progress["total"] for progress in pending):
        return "processing"
    return "preparing" if pending else "complete"


SUMMARY_EMPTY_LABELS = {"failed": "作成失敗", "attention": "要確認", "pending": "処理待ち"}


def summary_empty_state(db, mid, progress) -> str:
    """Why a post has no usable summary: ``failed`` (retries exhausted on the current body),
    ``attention`` (verified progress needs review) or ``pending``; SUMMARY_EMPTY_LABELS words it."""
    return ("failed" if extraction_failed(db, mid) else
            "attention" if progress and progress["state"] == "attention" else "pending")


def _summary_block(db, mid, *, cfg=None, progress_by_mid=None, label=True,
                   include_progress=True, compact_progress=True, legacy_ocr=False,
                   request_first=False, tiered=False, clarity=False, concise=False) -> dict:
    """📋 要約 of one post, or its visible empty state — a post with no
    usable extraction says whether it is still queued or exhausted its
    retries instead of silently showing nothing."""
    block = structured_block(db, mid, plain=not label, request_first=request_first, grouped=True, tiered=tiered, clarity=clarity,
                             concise=concise)
    if block and not label:
        # layout 2: the post line above already heads the summary
        block = dict(block, text=block["text"].removeprefix("📋 要約\n"))
    state = (progress_by_mid.get(mid) if progress_by_mid is not None
             else progress_state(db, mid, cfg))
    if not block:
        empty = SUMMARY_EMPTY_LABELS[summary_empty_state(db, mid, state)]
        block = {"type": "text", "text": ("📋 要約 " if label else "要約 ") + empty}
    if (include_progress and (label or progress_by_mid is not None)
            and state and state["state"] != "complete"):
        if compact_progress:
            from extraction_progress import compact_label
            progress = compact_label(state)
        else:
            progress = "解析更新中" if state["state"] == "processing" else "解析要確認"
            if state["total"]:
                progress += f"（{state['total']}区間中{state['completed']}区間完了）"
        block["text"] += "\n" + progress
    records = attachment_ocr_records(db, mid)
    if records:
        block["text"] += "\n📎 文字起こし " + " · ".join(
            f"{_ocr_label(record)} {len(record['pages'])}ページ{_ocr_unrecovered_label(record)} "
            f"{_ocr_analysis_label(record, legacy=legacy_ocr)}" if record["pages"]
            else _ocr_label(record) for record in records)
        rejected = next((record['rejection'] for record in records if record.get('rejection')), None)
        if rejected:
            block['text'] += "\nOCR除外資料の原本: " + rejected['original_project_url']
    return block


def attachment_ocr_records(db, mid):
    """Read current OCR sources for this post without treating their text as metadata."""
    import attachment_ocr
    import attachment_extraction
    from mcs_util import load_config
    cfg = load_config()
    records = []
    for row in db.execute(
            "SELECT a.attachment_id,a.name,m.project_id FROM attachments a "
            "JOIN messages m ON m.message_id=a.message_id "
            "WHERE a.message_id=? AND m.body_state IS NOT 'deleted' ORDER BY a.attachment_id", (mid,)):
        doc = attachment_ocr.current(db, row["attachment_id"], project_id=row["project_id"])
        status = (doc if doc else attachment_ocr.view(
            db, row["attachment_id"], project_id=row["project_id"], cfg=cfg))
        # A pruned original without a current result stays hidden like an unprocessed one,
        # so its card source generation does not move when its state is reclassified.
        if not doc and (status["state"] in ("unprocessed", "unavailable") and not status.get("artifact_id")
                        or status.get("original_available") is False):
            continue
        analysis = []
        for page in doc['pages'] if doc else []:
            if not page['text'].strip():
                continue
            key = f"attachment_ocr:{doc['artifact_id']}:{page['page']}"
            result = attachment_extraction.current(db, row['project_id'], key, cfg=cfg)
            analysis.append((result['artifact_id'], result['result_hash'], result['stage'],
                             result['require_cloud'], result['ready']) if result else None)
        records.append({"attachment_id": row["attachment_id"], "name": row["name"],
                        "state": status["state"], "artifact_id": status.get("artifact_id"),
                        "text_hash": status.get("text_hash"), "pages": doc["pages"] if doc else [],
                        'analysis': analysis, **({'rejection': status} if status['state'] == 'rejected_by_policy' else {})})
    return records


# Every state attachment_ocr.view / current reports; an unknown one says so instead of a wrong word.
OCR_STATE_LABELS = {"complete": "完了", "empty": "文字なし", "unprocessed": "未処理", "failed": "失敗",
                    "unsupported": "対応していない形式", "unavailable": "原本を取得できていないため作成できず",
                    "rejected_by_policy": "表の読み取りが不確かなため除外",
                    "original_pruned": "原本の保持期間が過ぎたため作成できず"}


def _ocr_label(record):
    return OCR_STATE_LABELS.get(record["state"], "状態不明")


def _ocr_unrecovered_label(record):
    import attachment_ocr
    count = attachment_ocr.tables_unrecovered(record["pages"])
    return f"（読み取れなかった表 {count}件）" if count else ""


def _ocr_analysis_label(record, *, legacy=False):
    pages = record['analysis']
    if not pages:
        return ''
    local = sum(value is not None for value in pages)
    local_label = '✓' if local == len(pages) else f'{local}/{len(pages)}'
    if legacy:
        cloud = sum(value is not None and value[2] == 'cloud' and value[4] for value in pages)
        cloud_label = ('待ち' if any(value is None for value in pages)
            else '?' if any(value[3] is None for value in pages)
            else '対象外' if all(value[3] is False for value in pages)
            else '✓' if cloud == len(pages) else f'{cloud}/{len(pages)}')
        return f'🖥 {local_label} · ☁ {cloud_label}'
    return f'🖥 {local_label}'


def original_post_text(db, mid, message, *, concise=False):
    """Keep the chat body intact and append separately labelled attachment text."""
    body = message["body_text"] or ("（本文なし）" if message["body_state"] in (None, "full")
                                    else "（本文未取得）")
    records = attachment_ocr_records(db, mid)
    if not records:
        return body
    sections = [body, SECTION_RULE, "📎 添付の文字起こし"]
    for record in records:
        name = inline_text(record["name"] or "添付ファイル", 120)
        sections.append(f"{name} · {_ocr_label(record)}{_ocr_unrecovered_label(record)} "
                        f"{_ocr_analysis_label(record)}".rstrip())
        if record.get("rejection"):
            sections.append("原本の投稿: " + record["rejection"]["original_project_url"])
        for page in record["pages"]:
            sections.extend([f"{page['page']}ページ", page["text"]])
            if page.get("tables_unrecovered"):
                sections.append((f"（表 {page['tables_unrecovered']}件 未読取。原本参照）" if concise else
                                 f"（このページの表 {page['tables_unrecovered']}件は読み取れなかったため含まれていません。"
                                 "原本を確認してください）"))
    return "\n".join(sections)


def _ocr_generations(db, mids):
    return {mid: [(r["attachment_id"], r["name"], r["artifact_id"], r["text_hash"], r["state"], r['analysis'],
                  *([r['rejection']] if r.get('rejection') else []))
                  for r in records]
            for mid in mids if (records := attachment_ocr_records(db, mid))}


def quiet_thread_card(db, card):
    """Identify a thread card tied to an initial-history post, including legacy cards."""
    if card["kind"] != "thread":
        return False
    source = own_post(card) or card["root_message_id"]
    return bool(initial_import_state.quiet_notification_ids(db, card["project_id"], [source]))


def live_notification_rows(db, project_id, rows):
    """Keep the supplied rows in order, excluding the project's initial history."""
    rows = list(rows)
    by_project = {}
    for row in rows:
        pid = project_id if project_id is not None else row["project_id"]
        by_project.setdefault(pid, []).append(row["message_id"])
    quiet = set()
    for pid, mids in by_project.items():
        quiet.update(initial_import_state.quiet_notification_ids(db, pid, mids))
    return [row for row in rows if row["message_id"] not in quiet]


def thread_notification_rows(db, card, rows, cfg):
    """Retain capture eligibility and this card's already delivered posts."""
    rows = live_notification_rows(db, card["project_id"], rows)
    import notify_batch
    pending = notify_batch.pending_message_ids(db, card["project_id"])
    if pending:
        own = set(batch_message_ids(card) or [])
        rows = [row for row in rows if row["message_id"] not in pending or row["message_id"] in own]
    if "transport" not in card.keys() or own_post(card) is not None:
        return rows
    # Older ledgers only know the post and discovery times. Keep any positive
    # intent or delivered face even when today's setting would exclude it.
    hours = cfg.get("notify_max_age_h") if isinstance(cfg, dict) else None
    age = hours * 3600 if positive_number_problem(hours) is None else None
    excluded = {r["message_id"] for r in rows if r["notify_age_excluded"] or (
        r["notify_age_excluded"] is None and age is not None and r["first_seen"]
        and r["posted_at_ts"] and r["posted_at_ts"] < r["first_seen"] - age)}
    if not excluded:
        return rows
    for row in db.execute(
            """SELECT i.coverage FROM notification_intent_cards i JOIN notify_outbox o USING(event_id)
               WHERE i.card_id=? AND o.kind='new_messages' AND i.state IN ('pending','delivered')
               UNION ALL SELECT m.shown FROM notification_view_manifests m
               JOIN notification_renders r ON r.manifest_id=m.manifest_id
               JOIN notification_render_parts p ON p.delivery_id=r.delivery_id
               WHERE m.card_id=? AND p.part_id='card' AND p.state='delivered'""",
            (card["card_id"], card["card_id"])):
        try:
            ids = json.loads(row[0])
        except (ValueError, TypeError, RecursionError):
            continue
        if isinstance(ids, list) and all(positive(mid) for mid in ids):
            excluded.difference_update(ids)
    return [row for row in rows if row["message_id"] not in excluded]


def source_fingerprint(db, card, *, legacy_scope=False) -> str:
    """Fingerprint of the source material a card renders — a change here
    bumps source_generation."""
    card = dict(card)
    kind = card["kind"]
    if kind == "patient_history":
        import notify_history
        return notify_history.fingerprint(db, card)
    if kind == "thread":
        own = own_post(card, legacy_scope=legacy_scope)
        batch_ids = batch_message_ids(card)
        from notify_card_identity import multi_project_batch
        multi_batch = multi_project_batch(card)
        if batch_ids is not None and multi_batch:
            from notify_card_identity import batch_where
            where, args = batch_where(card, batch_ids)
            msgs = db.execute(
                "SELECT project_id,message_id,content_hash,body_state FROM messages "
                f"WHERE {where} "
                "ORDER BY posted_at_ts,message_id", args).fetchall()
        elif batch_ids is not None:
            msgs = db.execute(
                "SELECT message_id,content_hash,body_state FROM messages "
                "WHERE project_id=? AND message_id IN (SELECT value FROM json_each(?)) "
                "ORDER BY posted_at_ts,message_id",
                (card["project_id"], json.dumps(batch_ids))).fetchall()
        else:
            msgs = db.execute(
                "SELECT message_id,content_hash,body_state FROM messages "
                "WHERE (message_id=? OR parent_id=?) AND project_id=? "
                "AND (? IS NULL OR message_id=?) "
                "ORDER BY posted_at_ts,message_id",
                (card["root_message_id"], card["root_message_id"],
                 card["project_id"], own, own)).fetchall()
        msgs = live_notification_rows(
            db, None if multi_batch else card["project_id"], msgs)
        # Selected artifact generations invalidate actions after corrections.
        ready = structured_view.fact_generations(
            db, [m["message_id"] for m in msgs])
        ocr = _ocr_generations(db, [m["message_id"] for m in msgs])
        msg_state = [
            ((m["project_id"], patient_heading(db, m["project_id"])) if multi_batch else ()) +
            (m["message_id"], m["content_hash"], m["body_state"],
             ready.get(m["message_id"], {}))
            for m in msgs]
        return payload_hash({**({"attachment_ocr": ocr} if ocr else {}), "k": "t", "msgs": msg_state,
            "name": project_display_name(db, card["project_id"]),
            "drug_dictionary": structured_view.generation_signature(db), "drug_view_version": 2,
            "drug_thread_unavailable": card.get("transport") == "slack"
            and card.get("thread_state") in ("failed", "deleted")})
    keys = anchor_keys(card)
    sigs = latest_signals(db, keys, card["project_id"])
    names = sorted({project_display_name(db, s["content"].get("project_id"))
                    for s in sigs.values()})
    evidence_ids = set()
    for signal in sigs.values():
        evidence = signal["content"].get("evidence") or {}
        if not isinstance(evidence, dict):
            continue
        pid = signal["content"]["project_id"]
        mids = evidence.get("message_ids")
        if isinstance(mids, list):
            evidence_ids.update((pid, mid) for mid in mids if positive(mid))
        for key in ("message_id", "discharge_message_id"):
            if positive(evidence.get(key)):
                evidence_ids.add((pid, evidence[key]))
    # Evidence may change before the signal evaluator publishes its
    # next artifact, including on pages other than the one displayed.
    evidence_state = []
    visible_evidence_ids = []
    ready = structured_view.fact_generations(db, [mid for _, mid in evidence_ids])
    for pid, mid in sorted(evidence_ids):
        row = db.execute(
            "SELECT content_hash,body_state FROM messages WHERE message_id=? AND project_id=?",
            (mid, pid)).fetchone()
        if row:
            visible_evidence_ids.append(mid)
        evidence_state.append((pid, mid, tuple(row) if row else None,
                               ready.get(mid, {}) if row else {}))
    ocr = _ocr_generations(db, visible_evidence_ids)
    return payload_hash({**({"attachment_ocr": ocr} if ocr else {}), "k": kind, "m": [
        (k, sigs[k]["artifact_id"], sigs[k]["content"].get("state"))
        for k in keys if k in sigs], "names": names,
        "evidence": evidence_state,
        "drug_dictionary": structured_view.generation_signature(db), "drug_view_version": 2,
        "drug_thread_unavailable": card.get("transport") == "slack"
        and card.get("thread_state") in ("failed", "deleted")})


def _page(ui_state, pages: int, default: int = 0) -> int:
    try:
        state = json.loads(ui_state or "{}")
        p = state.get("page", default) if isinstance(state, dict) else default
    except (ValueError, TypeError, RecursionError):
        p = default
    if type(p) is not int:
        p = default
    return max(0, min(p, max(0, pages - 1)))


# ---------- card content ----------


# Plain-text rule between a thread post's sections (owner request
# 2026-10-05): thread text on every transport has no native divider.


def _message_post(db, mid, m, sender, head="", stamps=True, *, cfg=None,
                  include_summary=True, layout=1, stamp_time=True, provider_states=None,
                  visible_providers=None, include_progress=True) -> str:
    """One MCS post as a thread message.

    Each post shows its summary, stamp observation, then source body.
    Layout 1 retains its section labels; layout 2 uses the post header.
    ``stamps=False`` and ``include_summary=False`` remain available to
    callers that explicitly request only the original text."""
    if m["body_state"] == "deleted":
        return " ".join((head + _deleted_line(m["posted_at"], sender)).splitlines())
    # A sender or patient label is source data; it cannot introduce a
    # second header line that a transport could mistake for status metadata.
    title = " ".join(f"{head}{posted_time_label(m['posted_at'])} {sender}".splitlines())
    out = [title]
    if provider_states is not None:
        import processing_route
        out.append(processing_route.provider_text(provider_states, visible_providers))
    if include_summary:
        # the same plain wording and item rows as the card face
        out.append(_summary_block(db, mid, cfg=cfg, label=layout < 2,
                                  include_progress=include_progress,
                                  request_first=layout >= ACTION_FIRST_LAYOUT,
                                  tiered=layout >= TIERED_LAYOUT, clarity=layout >= SUMMARY_CLARITY_LAYOUT,
                                  concise=layout >= CONCISE_LAYOUT)["text"])
    stamp_line = ""
    if stamps:
        stamp_line = thread_stamp_row(
            db, mid, m["sender_id"] if "sender_id" in m.keys() else None,
            observed_time=stamp_time)
    body = original_post_text(db, mid, m, concise=layout >= CONCISE_LAYOUT)
    if layout >= 2:
        if stamp_line:
            out.append(stamp_line)
        if include_summary or stamp_line:
            out.append(SECTION_RULE)
        out.append(body)
        return "\n".join(out)
    if stamp_line:
        out.append(stamp_line)
    out += [SECTION_RULE, "📄 本文", body]
    return "\n".join(out)


def _signal_body(db, sig: dict, stamps=True, *, cfg=None, include_summary=True,
                 layout=1, stamp_time=True) -> str:
    """Full-text view of one signal — the thread post and 'body'
    action surface: 【種別】note / state, then the evidence post."""
    lines = [f"{signal_label(sig)}{sig.get('note') or ''}{signal_state_suffix(sig)}"]
    mid, m = signal_evidence(db, sig)
    if mid is None:
        # no evidence post (register alerts): the patient must still be named
        lines[0] = f"{patient_heading(db, sig.get('project_id'))} · {lines[0]}"
    if m:
        lines.append(_message_post(
            db, mid, m, _sender_tag(m, db),
            head=f"↳ {patient_heading(db, sig.get('project_id'))} · ",
            stamps=stamps, cfg=cfg, include_summary=include_summary,
            layout=layout, stamp_time=stamp_time))
    return "\n".join(lines)


def card_body_text(db, card, man, max_chars=BODY_MAX_CHARS,
                    stamps=True, *, cfg=None, include_summary=True, visible_providers=None) -> tuple:
    """Full text of the shown set frozen into the click's manifest —
    'body' answers what the button rendered, never the card's *current*
    page, so a concurrent nav cannot swap the view under the click.
    ``max_chars=None`` returns the untruncated body — durable thread
    delivery plans every part instead of dropping a tail."""
    try:
        shown = json.loads(man["shown"] or "[]")
    except (ValueError, TypeError, RecursionError):
        shown = []
    if not isinstance(shown, list):
        shown = []
    layout = card["layout"] if "layout" in card.keys() else 1
    stamp_time = "transport" not in card.keys() or card["transport"] != "lineworks"
    if card["kind"] == "thread":
        import processing_route
        if visible_providers is None:
            visible_providers = processing_route.visible_providers()
        lines = []
        bundle_cache = {}
        bare = ("transport" in card.keys()
                and not presenter(card["transport"]).THREAD_HEAD_PATIENT)
        head = ("↳ " if bare
                else f"↳ {patient_heading(db, card['project_id'])} · ")
        shown_ids = [mid for mid in shown if positive(mid)]
        from notify_card_identity import batch_message_ids, batch_pairs, multi_project_batch
        multi_batch = multi_project_batch(card)
        if batch_message_ids(card) is not None:
            pair_by_mid = {mid: pid for pid, mid in batch_pairs(card, shown_ids)}
        else:
            pair_by_mid = {mid: card["project_id"] for mid in shown_ids}
        for mid in shown_ids:
            pid = pair_by_mid.get(mid)
            if pid is None:
                continue
            m = db.execute(
                "SELECT sender_id,sender_name,profession,organization,"
                "posted_at,body_text,body_state "
                "FROM messages WHERE message_id=? AND project_id=?",
                (mid, pid)).fetchone()
            if m is None:
                continue
            states = (processing_route.provider_states(db, pid, mid, cfg=cfg,
                                                       bundle_cache=bundle_cache)
                      if m["body_state"] != "deleted" and include_summary else None)
            row_head = (f"↳ {patient_heading(db, pid)} · " if multi_batch
                        else head)
            lines.append(_message_post(db, mid, m, _sender_tag(m, db),
                                       head=row_head, stamps=stamps, cfg=cfg,
                                       include_summary=include_summary, layout=layout, stamp_time=stamp_time,
                                       provider_states=states, visible_providers=visible_providers,
                                       include_progress=False))
        title = f"💬 {patient_heading(db, card['project_id'])} — 本文"
        text = "\n\n".join(lines)
    else:
        shown = [k for k in shown if isinstance(k, str)]
        sigs = latest_signals(db, shown, card["project_id"])
        text = "\n\n— — —\n\n".join(
            _signal_body(db, sigs[k]["content"], stamps, cfg=cfg,
                         include_summary=include_summary, layout=layout, stamp_time=stamp_time) for k in shown
            if k in sigs)
        title = ("アラート — 本文" if card["kind"] == "digest"
                 else "シグナル — 本文")
    if max_chars is not None and len(text) > max_chars:
        text = text[:max_chars - 1] + "…\n（省略 — 原本を参照）"
    empty = "（表示本文なし）" if layout >= CONCISE_LAYOUT else "（表示できる本文がありません）"
    return title, text or empty



def _thread_message_rows(db, card, *, legacy_scope=False):
    """Current message rows a thread card renders: exact batch membership or its whole thread."""
    batch_ids = batch_message_ids(card)
    fields = ("message_id,project_id,sender_id,sender_name,profession,organization,"
              "posted_at,posted_at_ts,body_state,first_seen,notify_age_excluded,reply_count")
    if batch_ids is not None:
        from notify_card_identity import batch_where
        where, args = batch_where(card, batch_ids)
        return [dict(m) for m in db.execute(
            f"""SELECT {fields} FROM messages
               WHERE {where}
               ORDER BY posted_at_ts, message_id""", args)]
    only = own_post(card, legacy_scope=legacy_scope)
    return [dict(m) for m in db.execute(
        f"""SELECT {fields} FROM messages
           WHERE (message_id=? OR parent_id=?) AND project_id=?
             AND (? IS NULL OR message_id=?)
           ORDER BY message_id<>?, posted_at_ts, message_id""",
        (card["root_message_id"], card["root_message_id"],
         card["project_id"], only, only, card["root_message_id"]))]

def card_content(db, card, *, cfg=None, waiting=frozenset(), visible_providers=None,
                 audience_open=None, _provider_version=4) -> dict:
    """Build a deterministic card display on one bounded current-document snapshot.

    ``audience_open`` lets a caller that builds several displays of one card
    pass the route-audience answer it already read; None reads it here."""
    with mcs_queries.current_message_read_scope(db):
        return _card_content(db, card, cfg=cfg, waiting=waiting,
                             visible_providers=visible_providers,
                             audience_open=audience_open,
                             _provider_version=_provider_version)


def _terminal_content(db, card) -> dict:
    """The final display of a thread card whose route left the patient's audience:
    no patient facts, no post contents, no buttons — only why the updates stopped.
    The source fingerprint is the live one so the pre-send seal check passes;
    ``frozen`` tells the render path to drop the action rows and thread bodies."""
    concise = (card["layout"] if "layout" in card.keys() else 1) >= CONCISE_LAYOUT
    heading = "💬 更新停止" if concise else "💬 更新を止めています"
    detail = ("担当変更で更新停止。担当復帰で再開。" if concise else
              "担当・当番の変更により、このスレッドの新しい返信はこのカードに表示されません。"
              "担当が戻ると更新を再開します。")
    return {"containers": [{"type": "heading", "text": heading},
                           {"type": "text", "text": detail}],
            "footer": [], "shown": [], "shown_kind": "message_ids",
            "page": 0, "pages": 1, "source_fp": source_fingerprint(db, card),
            "toggles": {"acked": False, "assigned": False, "has_tasks": False},
            "actor_fp": payload_hash([]),
            "urgent": False, "card_state": None,
            "preview_text": "MCS: スレッド更新停止" if concise else "MCS: スレッドの更新を止めています",
            "frozen": True}


def _card_content(db, card, *, cfg=None, waiting=frozenset(), visible_providers=None,
                 audience_open=None, _provider_version=4) -> dict:
    """The deterministic display model for a card at its current page:
    containers + footer + shown-set + pages. Tokens/buttons are added
    per-render and are NOT part of the content fingerprint."""
    kind = card["kind"]
    if kind == "patient_history":
        import notify_history
        return notify_history.content(db, card, cfg if isinstance(cfg, dict) else None)
    ui = card["ui_state"]
    progress_by_mid = None
    preview_urgencies = {}
    urgent = False
    layout = card["layout"] if "layout" in card.keys() else 1
    legacy_scope = _provider_version < 4
    if kind == "thread":
        if isinstance(cfg, dict):
            if audience_open is None:
                import notify_assignment
                audience_open = notify_assignment.card_may_update(cfg, card)
            if not audience_open:
                return _terminal_content(db, card)
        import processing_route
        if visible_providers is None:
            visible_providers = processing_route.visible_providers()
        # layout 4: a reply card shows its one reply, the root card its root only
        only = own_post(card, legacy_scope=legacy_scope)
        msgs = _thread_message_rows(db, card, legacy_scope=legacy_scope)
        stored = len(msgs)
        msgs = [m for m in thread_notification_rows(db, card, msgs, cfg) if m["message_id"] not in waiting]
        if isinstance(cfg, dict):
            progress_by_mid = {m["message_id"]: progress_state(db, m["message_id"], cfg)
                               for m in msgs if m["body_state"] != "deleted"}
        first = msgs[0] if msgs else {}
        urgency = set()
        for m in msgs:
            if m["body_state"] != "deleted":
                verdict = clinical_urgency.message_urgency(db, m["message_id"])
                urgency.add(verdict)
                if len(preview_urgencies) == PAGE_THREAD:
                    preview_urgencies.pop(next(iter(preview_urgencies)))
                preview_urgencies[m["message_id"]] = verdict
        tag = next((URGENCY_PLAIN[u] for u in ("llm", "rule") if u in urgency), "")
        urgent = bool(tag)
        context = _thread_context(db, card, msgs, stored, legacy_scope=legacy_scope)
        if layout >= 2:
            # the title is the patient alone (never cut on a phone); the
            # urgency leads the line under it, then start date and counts
            containers = [{"type": "heading", "text": thread_heading(db, card)}]
            meta = [URGENCY_PLAIN[u] for u in ("llm", "rule") if u in urgency][:1]
            if mmdd(first.get("posted_at")) != UNKNOWN_DATE:
                meta.append(f"{mmdd(first.get('posted_at'))}〜")
            if context:
                meta.append(context)
            if _provider_version == 1 or (layout == 2 and _provider_version == 0):
                states = [p["state"] for p in (progress_by_mid or {}).values() if p]
                for state, label in (("processing", "解析中"), ("attention", "解析要確認")):
                    if count := states.count(state):
                        meta.append(f"{label} {count}")
            if meta:
                containers.append({"type": "text", "text": " · ".join(meta)})
        else:
            containers = [{"type": "heading", "text":
                           thread_heading(db, card)
                           + ("" if mmdd(first.get("posted_at")) == UNKNOWN_DATE
                              else f" · 起点 {mmdd(first.get('posted_at'))}")
                           + (f" {tag}" if tag else "")}]
            if context:
                containers.append({"type": "text", "text": context})
        new = sum(1 for m in msgs if m["message_id"] != card["root_message_id"]
                  and (m.get("first_seen") or 0) > (_card_created(card) or float("inf")))
        if new:
            containers.append({"type": "text", "text": f"🆕 返信+{new}"})
        if only == card["root_message_id"]:
            replies = db.execute(
                "SELECT COUNT(*) FROM messages WHERE parent_id=? AND project_id=? "
                "AND message_id<>? AND body_state<>'deleted'",
                (card["root_message_id"], card["project_id"],
                 card["root_message_id"])).fetchone()[0]
            if replies:
                containers.append({"type": "text", "text": (f"↳ 返信 {replies}件保存" if layout >= CONCISE_LAYOUT
                                                               else f"↳ 返信 {replies}件を保存済み")})
        # per post: sender line + its full 📋 要約 (or its empty state)
        rendered = []
        post_sequences = []
        post_cloud_providers = []
        bundle_cache = {}
        from notify_card_identity import batch_groups as _batch_groups
        multi = (_batch_groups(card) or {})
        multi = len(multi) > 1
        for m in msgs:
            line = (_deleted_line(m["posted_at"], _sender_tag(m, db))
                    if m["body_state"] == "deleted" else
                    f"{posted_time_label(m['posted_at'])} {_sender_tag(m, db)}")
            if multi and positive(m["project_id"]):
                line = f"{patient_label(db, m['project_id'])} · {line}"
            post_line = {"type": "text", "rule": True, "text": line}
            sequence = {}
            if _provider_version >= 2 and m["body_state"] != "deleted":
                states = processing_route.provider_states(db, card["project_id"], m["message_id"], cfg=cfg,
                                                          bundle_cache=bundle_cache, sequence_out=sequence,
                                                          followup=_provider_version == 4)
                post_line.update(text=_cap_card_text(line, 500), provider_states=states)
            post_sequences.append(sequence.get("sequence"))
            post_cloud_providers.append(sequence.get("cloud_provider"))
            blocks = [post_line]
            if m["body_state"] != "deleted":
                blocks.append(_summary_block(db, m["message_id"], cfg=cfg,
                                             progress_by_mid=progress_by_mid,
                                             label=layout < 2, include_progress=(layout < 2 if _provider_version == 0 else _provider_version in (1, 2)),
                                             compact_progress=_provider_version >= 4, legacy_ocr=True,
                                             request_first=layout >= ACTION_FIRST_LAYOUT,
                                             tiered=layout >= TIERED_LAYOUT, clarity=layout >= SUMMARY_CLARITY_LAYOUT,
                                             concise=layout >= CONCISE_LAYOUT))
            rendered.append(_fit_item(blocks))
        item_shown = [[m["message_id"]] for m in msgs]
        max_count = PAGE_THREAD
        shown_kind = "message_ids"
    else:
        keys = anchor_keys(card)
        sigs = latest_signals(db, keys, card["project_id"])
        ordered = [k for k in keys if k in sigs]
        if isinstance(cfg, dict):
            progress_ids = {mid for k in ordered for mid, message in [
                signal_evidence(db, sigs[k]["content"])] if message is not None}
            progress_by_mid = {mid: progress_state(db, mid, cfg) for mid in sorted(progress_ids)}
        # one face item per patient — the card stays at key points;
        # the evidence quote and 📋要約 ride the companion thread
        # (or the 本文表示 action when no thread carries them)
        groups, gidx = [], {}
        for k in ordered:
            pid = sigs[k]["content"].get("project_id")
            if pid not in gidx:
                gidx[pid] = len(groups)
                groups.append((pid, []))
            groups[gidx[pid]][1].append(k)
        rendered = [_signal_compact(
            db, pid, [sigs[k]["content"] for k in ks], plain=layout >= 2)
            for pid, ks in groups]
        sig_cfg = cfg.get("signals") if isinstance(cfg, dict) else None
        urgent = any(_signal_tier(sig_cfg, sigs[k]["content"].get("type")) == "immediate"
                     for k in ordered)
        count = (f"（{len(groups)}名 / {len(ordered)}件）"
                 if kind == "digest" else "")
        containers = [{"type": "heading", "text":
                       (f"🔔 アラート{count}" + (" · 要確認" if urgent else ""))
                       if layout >= 2 else
                       (f"💬 アラート{count}" + (" ［要確認］" if urgent else ""))}]
        item_shown = [ks for _, ks in groups]
        max_count = PAGE_DIGEST if kind == "digest" else PAGE_THREAD
        shown_kind = "signal_keys"
    header_placeholder = None
    if kind == "thread" and _provider_version >= 2:
        # Reserve the longest possible provider line before packing pages.
        header_placeholder = processing_route.provider_text(
            dict.fromkeys(processing_route.PROVIDERS, "partial"),
            visible_providers if _provider_version == 4 else None)
        if _provider_version == 4:
            header_placeholder = (PROCESSING_STATUS_LABELS["attention"] + " · 採用結果の処理順: Anthropic → OpenAI · その他（順序不明） · "
                                  + header_placeholder)
        if len(containers) > 1 and containers[1]["type"] == "text" and not containers[1].get("rule"):
            containers[1]["text"] += " · " + header_placeholder
        else:
            containers.insert(1, {"type": "text", "text": header_placeholder})
        containers[1].update(provider_scope="header", provider_states=dict.fromkeys(processing_route.PROVIDERS, "partial"))
        if _provider_version == 4:
            containers[1]["visible_providers"] = list(visible_providers)
    source_fp = source_fingerprint(db, card, legacy_scope=legacy_scope)
    generation = render_source_generation(card, source_fp)
    # A long heading shares the old 800-character reserve with the footer.
    # Any physical truncation retains the existing explicit original/body link.
    reserve_rules = (layout >= 3 and not legacy_scope and "transport" in card.keys()
                     and card["transport"] == "discord")
    def divider_cost(blocks):
        return 14 * sum(bool(c.get("rule")) and c.get("type") != "meta" for c in blocks) if reserve_rules else 0
    containers = _fit_item(containers, CARD_TEXT_BUDGET - PAGE_TEXT_BUDGET - divider_cost(containers))
    budget = PAGE_TEXT_BUDGET
    pages_idx = _pack_pages([_blocks_len(b) + divider_cost(b) for b in rendered], max_count)
    # LINE WORKS cannot edit a post: on layout 7 its per-post stamp rows
    # refresh with the next render for another reason, and a stamp-only
    # change neither enters the fingerprint nor the footer aggregate
    quiet_stamps = (kind == "thread" and quiet_stamp_layout(layout) and "transport" in card.keys()
                    and getattr(presenter(card["transport"]), "QUIET_STAMPS", False))
    stamp_details = quiet_stamps or (kind == "thread" and layout >= 3
                     and "transport" in card.keys()
                     and getattr(presenter(card["transport"]), "STAMP_DETAILS", False)
                     and notify_cfg(cfg).get("card_thread") is True
                     and card["thread_state"] not in ("failed", "deleted")
                     and card["delivery_state"] != "revoked")
    # card/generation/stamp_details are fixed for this render; only the shown
    # set varies, so repacking reuses each page's footer within this call
    footer_memo = {}
    while True:
        page_states = []
        for p, indices in enumerate(pages_idx):
            shown = [key for i in indices for key in item_shown[i]]
            key = tuple(shown)
            if key not in footer_memo:
                footer_memo[key] = _footer(db, card, shown, generation, stamp_details=stamp_details,
                                           **({"legacy_scope": True} if legacy_scope else {}))
            footer, toggles = footer_memo[key]
            page_states.append((shown, footer, toggles))
        # the page marker joins the context line after paging; reserve it
        budget = min(budget, CARD_TEXT_BUDGET - _blocks_len(containers)
                     - divider_cost(containers)
                     - _PAGE_RESERVE
                     - max(_footer_len(state[1]) for state in page_states))
        if all(sum(_blocks_len(rendered[i]) + divider_cost(rendered[i]) for i in indices) <= budget
               for indices in pages_idx):
            break
        # The budget only decreases: pages split without dropping/reordering items.
        rendered = [_fit_item(blocks, max(0, budget - divider_cost(blocks))) for blocks in rendered]
        pages_idx = _pack_pages(
            [_blocks_len(b) + divider_cost(b) for b in rendered], max_count, budget)
    pages = len(pages_idx)
    page = _page(ui, pages, default=pages - 1 if kind == "thread" else 0)
    shown, footer, toggles = page_states[page]
    state = "acked" if toggles["acked"] else "assigned" if toggles["assigned"] else None
    if kind == "thread" and layout >= ACTION_FIRST_LAYOUT:
        containers[0]["text"] = STATE_ICONS[state] + containers[0]["text"].removeprefix("💬")
    if pages > 1:
        _add_page_marker(containers, page, pages)
    if header_placeholder is not None:
        post_states = []
        for i in pages_idx[page]:
            for item in rendered[i]:
                if item.get("type") == "text" and item.get("rule"):
                    post_states.append(item.get("provider_states", dict.fromkeys(
                        processing_route.PROVIDERS, "unknown")))
        states = processing_route.aggregate_provider_states(post_states, followup=_provider_version == 4)
        required = {post_cloud_providers[i] for i in pages_idx[page]}
        visible_providers = [key for key in processing_route.PROVIDERS if key in visible_providers or key in required]
        if _provider_version == 4:
            containers[1]["visible_providers"] = visible_providers
        header = containers[1]
        if _provider_version == 2:
            prefix = header["text"].replace(header_placeholder, "", 1).strip(" ·")
        else:
            before, _, after = header["text"].partition(header_placeholder)
            prefix = " · ".join(part for part in (before.strip(" ·"), after.strip(" ·")) if part)
        shown_progress = [(progress_by_mid or {}).get(msgs[i]["message_id"])
                          for i in pages_idx[page] if msgs[i]["body_state"] != "deleted"]
        status = _page_processing_status(shown_progress)
        if _provider_version == 4:
            if any(value in ("attention", "unverified") for value in states.values()):
                status = "attention"
            elif "incomplete" in states.values() and status in ("complete", "unknown"):
                status = "processing"
        if _provider_version == 4:
            header["processing_status"] = status
        visible_posts = [i for i in pages_idx[page] if msgs[i]["body_state"] != "deleted"]
        sequence = post_sequences[visible_posts[0]] if len(visible_posts) == 1 else None
        if (not isinstance(sequence, list) or len(sequence) != 2 or not all(isinstance(key, str) for key in sequence)
                or "jev" not in sequence
                or len(set(sequence)) != 2 or any(key not in visible_providers for key in sequence)):
            sequence = None
        if _provider_version == 4:
            header["provider_sequence"] = sequence
        order = " → ".join(processing_route.PROVIDER_NAMES[key] for key in sequence) if sequence else "不明"
        if _provider_version == 4:
            header["text"] = ((prefix + " · " if prefix else "") + PROCESSING_STATUS_LABELS[status]
                              + " · 採用結果の処理順: " + order + " · "
                              + processing_route.provider_text(states, visible_providers, sequence))
        else:
            header["text"] = (prefix + " · " if prefix else "") + processing_route.provider_text(states)
        header["provider_states"] = states
    for i in pages_idx[page]:
        containers.extend(rendered[i])
    reactions = []
    stamp_time = "transport" not in card.keys() or card["transport"] != "lineworks"
    for mid, meta in card_reactions(db, card, None if kind == "thread" else shown,
                                    legacy_scope=legacy_scope):
        if mid in waiting:
            continue
        actors = reaction_actor_summary(db, mid)
        if layout < 3:
            # Retain the deployed fingerprint: upgrading alone must not resend.
            reactions.append((mid, actor_line(actors)))
        elif quiet_stamps:
            # only a failed stamp read (counts or who pressed) still owes
            # the room a new post; recovering from it does too
            failed = [name for name, bad in (("counts", meta["last_error"]),
                                             ("actors", actors["state"] == "failed")) if bad]
            if failed:
                reactions.append((mid, "stamp_error", *failed))
        else:
            stamp = (thread_stamp_line(meta, actors, observed_time=stamp_time)
                     if stamp_counts(meta) != {} or meta["last_error"] else "")
            reactions.append((mid, actor_line(actors) if stamp_time else "", stamp))
    actor_fp = payload_hash(reactions)
    content = {"containers": containers, "footer": footer,
            "shown": shown, "shown_kind": shown_kind,
            "page": page, "pages": pages,
            "source_fp": source_fp, "toggles": toggles,
            "actor_fp": actor_fp,
            # outside content_fingerprint: a presentation hint (accent colour),
            # from the computed urgency verdict — never from text, which
            # may quote a staff-typed 🚨
            "urgent": urgent,
            # likewise outside the fingerprint (the footer carries it): the
            # ack/assign state for a transport's state accent
            "card_state": state}
    if layout >= 3:
        content["thread_layout"] = "native-summary-stamps-body/v3"
    elif "transport" in card.keys() and card["transport"] in ("slack", "discord"):
        content["thread_layout"] = "native-body-without-summary/v1"
    if layout >= 2:
        content["layout"] = layout
    if isinstance(cfg, dict):
        content["progress_fp"] = payload_hash([
            (mid, progress_by_mid[mid]) for mid in sorted(progress_by_mid)])
    content["preview_text"] = notification_preview(
        db, card, content, _urgencies={mid: preview_urgencies[mid]
                                     for mid in shown if mid in preview_urgencies},
        cfg=cfg if isinstance(cfg, dict) else None)
    return content


def render_source_generation(card, source_fp) -> int:
    """The source generation this content will render under — the
    drift bump ``_generation_drift`` applies right after this model is
    built (the first observation only seeds the baseline)."""
    gen = card["source_generation"]
    if card["source_fp"] is not None and source_fp != card["source_fp"]:
        gen += 1
    return gen


def content_fingerprint(content: dict) -> str:
    # preview_text is derived from shown/containers; keeping it out keeps
    # fingerprints stored by earlier versions stable (no mass re-render).
    value = {"c": content["containers"], "f": content["footer"],
                "s": content["shown"], "p": content["page"],
                "a": content.get("actor_fp")}
    if "progress_fp" in content:
        value["progress"] = content["progress_fp"]
    if "thread_layout" in content:
        value["thread_layout"] = content["thread_layout"]
    if "layout" in content:
        value["layout"] = content["layout"]
    return payload_hash(value)

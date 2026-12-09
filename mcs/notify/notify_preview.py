"""通知プレビューの一行表示と投稿の要約ブロックを組み立てる。"""
from __future__ import annotations

import re
from mcs_util import positive
from mcs_util import valid_hash
import structured_view
from notify_scope import latest_signals, notify_cfg
import clinical_urgency
from notify_card_identity import CONCISE_LAYOUT, inline_text, patient_label, posted_time_label
from notify_signal_text import URGENCY_PLAIN, signal_evidence, signal_label, signal_state_suffix


def _preview_post(text) -> str:
    """依頼・質問を含む原文の一文を優先し、判断や新しい指示を足さない。"""
    raw = str(text or "")
    hit = re.search(r"依頼|確認(?:して|をお願い)|教えて|[？?]|お願いします|ください", raw)
    if hit:
        start = max(raw.rfind(mark, 0, hit.start()) for mark in ("\n", "。", "！", "？", "?")) + 1
        ends = [at for mark in ("\n", "。", "！", "？", "?")
                if (at := raw.find(mark, hit.start())) >= 0]
        raw = raw[start:min(ends) + 1 if ends else len(raw)]
    return inline_text(raw, 220)


# notify.preview_privacy: how much patient detail a push/lock-screen
# preview, the Discord thread name and the LINE WORKS altText carry. The
# card body never changes. Default full (owner decision 2026-11-16).
PREVIEW_PRIVACY = ("full", "initial", "minimal")


def preview_privacy(cfg=None) -> str:
    """The configured preview level; ``cfg=None`` reads the saved config."""
    if cfg is None:
        from mcs_util import load_config
        cfg = load_config()
    value = notify_cfg(cfg).get("preview_privacy", "full")
    return value if value in PREVIEW_PRIVACY else "full"


def masked_name(label: str) -> str:
    """Keep the first character of each name part: 山田 花子 -> 山○ 花○."""
    if label.startswith("project "):
        return label
    return " ".join(part[0] + "○" * (len(part) - 1) for part in label.split())


def preview_patient(db, pid, privacy="full") -> str:
    label = patient_label(db, pid)
    return masked_name(label) if privacy != "full" else label


def preview_header(db, pid, message, privacy="full") -> str:
    """保存済み投稿だけから短い5項目表示のヘッダーを作り、欠測を明示する。
    ``initial`` masks the patient and leaves the sender's name out."""
    patient = preview_patient(db, pid, privacy)
    sender = (inline_text(message["sender_name"], 24) if message else "") or "発信者未取得"
    organization = (inline_text(message["organization"], 24) if message else "") or "所属未取得"
    posted = message["posted_at"] if message else None
    source = organization if privacy != "full" else f"{sender}（{organization}）"
    return f"{patient} / {source} / {posted_time_label(posted)}"


def preview_line(header, summary, limit=600):
    patient, _separator, source = header.partition(" / ")
    summary = inline_text(summary, limit - len(header) - 2)
    return f"{patient}: {summary} / {source}"


def notification_preview(db, card, content, *, limit=600, _urgencies=None, cfg=None) -> str:
    """表示対象の患者・発信者・所属・時刻・内容を通知プレビュー向けに短く示す。
    ``notify.preview_privacy`` minimal keeps only the urgency, MCS and
    whether a request is present; initial masks the patient's name."""
    privacy = preview_privacy(cfg)
    if card["kind"] == "thread":
        rows = []                                   # newest first
        for mid in reversed(content["shown"]):
            if not positive(mid):
                continue
            message = db.execute(
                "SELECT sender_name,profession,organization,posted_at,body_text,body_state,content_hash "
                "FROM messages WHERE message_id=? AND project_id=?",
                (mid, card["project_id"])).fetchone()
            if message:
                rows.append((mid, message))
        if not rows:
            if privacy == "minimal":
                return "MCS: 新しい投稿"
            patient = preview_patient(db, card["project_id"], privacy)
            concise = (card["layout"] if "layout" in card.keys() else 1) >= CONCISE_LAYOUT
            return f"{patient}: {'本文不明。' if concise else '投稿本文を確認できません。'}"
        urgencies = dict(_urgencies or {})  # this preview owns its bounded read cache

        def urgency_of(m):
            if m not in urgencies:
                urgencies[m] = clinical_urgency.message_urgency(db, m)
            return urgencies[m]
        # the urgent post is what the push must carry, even under newer
        # replies; otherwise the newest post (deleted or not) speaks
        mid, message = next(((m, row) for m, row in rows
                             if row["body_state"] != "deleted"
                             and urgency_of(m) == "llm"),
                            rows[0])
        # Unavailable/unverified content must not fall back to an identifying
        # header when the owner selected a minimal preview.
        if privacy == "minimal" and (message["body_state"] != "full"
                                     or not valid_hash(message["content_hash"])):
            return "MCS: 新しい投稿"
        header = preview_header(db, card["project_id"], message, privacy)
        concise = (card["layout"] if "layout" in card.keys() else 1) >= CONCISE_LAYOUT
        if message["body_state"] == "deleted":
            return preview_line(header, "投稿は削除済み。" if concise else "表示対象の投稿は削除済みです。", limit)
        if message["body_state"] != "full" or not valid_hash(message["content_hash"]):
            return preview_line(header, "本文未取得・確認不可。" if concise else "投稿本文が未取得か確認できない状態です。", limit)
        block = structured_block(db, mid, plain=True, concise=concise)
        if block:
            facts: list[str] = []
            for line in block["text"].splitlines()[1:]:
                if line.startswith("・") or not facts:
                    facts.append(line.removeprefix("・"))
                else:   # an indented item row belongs to the fact above
                    facts[-1] += ("" if facts[-1].endswith(":") else "、") \
                        + line.strip("　").removeprefix("・")
            # the urgency fact is the badge below; never repeat it as the main text
            facts = [line for line in facts if not line.startswith("🚨")]
            main = next((line for line in facts if any(
                word in line for word in ("依頼", "予定", "症状", "注意"))),
                facts[0] if facts else _preview_post(message["body_text"]) or ("要約不明" if concise else "要約内容を確認できません"))
        else:
            state = "要約作成失敗" if extraction_failed(db, mid) else "要約処理待ち"
            main = f"原文・{state}: " + (_preview_post(message["body_text"]) or "本文なし")
        urgency = urgency_of(mid)
        badge = URGENCY_PLAIN.get(urgency, "")
        if urgency == "llm":
            badge += structured_view.urgency_qc_suffix(db, mid)
        if badge:
            badge += " · "
        if privacy == "minimal":
            request = block and any(line.startswith("依頼:") for line in facts)
            return badge + "MCS: 新しい投稿" + ("（依頼あり）" if request else "")
        return preview_line(header, badge + inline_text(main, 260), limit)
    signals = latest_signals(db, content["shown"], card["project_id"])
    if privacy == "minimal":
        return f"MCS: 確認候補 {len(signals)}件" if signals else "MCS: 確認候補"
    items = []
    for entry in signals.values():
        signal = entry["content"]
        mid, message = signal_evidence(db, signal)
        summary = f"{signal_label(signal)}{inline_text(signal.get('note'), 120)}{signal_state_suffix(signal)}"
        if mid is None:
            # a register alert has no post by design: no sender/time to be 未取得
            patient = preview_patient(db, signal.get("project_id"), privacy)
            items.append(f"{patient}: {summary}")
            continue
        header = preview_header(db, signal.get("project_id"), message, privacy)
        items.append(preview_line(header, summary))
    if not items:
        return "確認候補: 表示対象不明。" if (card["layout"] if "layout" in card.keys() else 1) >= CONCISE_LAYOUT else "確認候補: 現在の表示対象を確認できません。"
    prefix = f"確認候補 {len(signals)}件: " if card["kind"] == "digest" else "確認候補（記録上）: "
    return (prefix + " / ".join(items[:3]))[:600]


def structured_block(db, mid, plain=False, request_first=False, grouped=False, tiered=False, clarity=False,
                     concise=False) -> dict | None:
    """Per-message 📋 要約 block with dictionary details kept on demand.

    Raw medication facts use the shared extractor view. Artifact freshness and the
    deleted-message gate live in structured_view's SQL; a build failure
    must never sink the card."""
    try:
        lines = structured_view.structured_lines(db, mid, drug_candidates=False, plain=plain,
                                                 request_first=request_first, grouped=grouped, tiered=tiered, clarity=clarity,
                                                 concise=concise)
    except Exception:
        return None
    if not lines:
        return None
    # tiered lines lead with their own zone mark, so they take no bullet
    return {"type": "text",
            "text": "📋 要約\n" + "\n".join(lines if tiered else ("・" + ln for ln in lines))}


def extraction_failed(db, mid) -> bool:
    """The LLM extraction of the post's current body ran out of retries."""
    return db.execute(
        """SELECT 1 FROM artifacts a JOIN messages m
             ON m.message_id=a.message_id
           WHERE a.message_id=? AND a.kind='extract_llm'
             AND json_valid(a.meta)
             AND json_extract(a.meta,'$.error')=1
             AND COALESCE(json_extract(a.meta,'$.attempts'),0)>=5
             AND json_extract(a.meta,'$.hash') IS m.content_hash
           LIMIT 1""", (mid,)).fetchone() is not None

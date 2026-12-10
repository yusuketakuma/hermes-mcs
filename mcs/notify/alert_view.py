"""再確認候補の対象・根拠・時点を短い通知に表示する。"""
from datetime import datetime

from mcs_contract import project_url
from mcs_queries import JST
from mcs_util import positive
import notify_preview
import notify_signal_text
import notify_card_identity
from notify_values import valid_epoch


def _when(value):
    if not valid_epoch(value):
        return "日時未取得"
    return datetime.fromtimestamp(value, JST).strftime("%m-%d %H:%M")


def render_parts(checked, db=None, cfg=None):
    """検証済み候補を、見出し → 対象 → 理由の引用 → 発信者・時点 → 注記の順で表示する。

    患者名と投稿日時は1回だけ出し、理由（原文引用）を発信者より先に置く。"""
    pid, mid = checked.get("project_id"), checked.get("message_id")
    message = None
    if db is not None and positive(pid) and positive(mid):
        message = db.execute(
            "SELECT body_text,body_state,sender_name,organization,posted_at FROM messages "
            "WHERE project_id=? AND message_id=?", (pid, mid)).fetchone()
    subject = "患者本人" if checked.get("subject") == "patient" else "対象人物は未確認"
    name = notify_signal_text.patient_heading(db, pid) if db is not None and positive(pid) else "患者記録"
    request_notice = checked.get("notice_kind") == "request"
    parts = {"containers": [
        {"type": "heading", "text": "📨 自事業所宛ての依頼・再確認候補" if request_notice else "🚨 緊急度高・再確認候補"},
        {"type": "text", "rule": True, "text": f"{name} · {subject}"}], "footer": []}
    reasons = checked.get("reasons")
    seen = set()
    if message is not None and message["body_state"] == "full" and isinstance(reasons, list):
        body = message["body_text"] or ""
        for quote in reasons:
            if (not isinstance(quote, str) or not quote.strip() or len(quote) > 180
                    or body.count(quote) != 1 or quote in seen):
                continue
            seen.add(quote)
            parts["containers"].append({"type": "quote", "text": quote})
            if len(seen) == 2:
                break
    if not seen:
        parts["containers"].append({"type": "text", "text": "依頼理由の引用は未取得" if request_notice else "緊急理由の引用は未取得"})
    sender = (notify_card_identity.inline_text(message["sender_name"], 24) if message else "") or "発信者未取得"
    organization = (notify_card_identity.inline_text(message["organization"], 24) if message else "") or "所属未取得"
    # the same stored post time (and missing-time word) the preview header shows
    posted = notify_card_identity.posted_time_label(message["posted_at"] if message else None)
    parts["containers"].append({"type": "text", "text":
        f"{sender}（{organization}） · 投稿 {posted} · 判定 {_when(checked.get('observed_at'))}"})
    if message is not None and message["body_state"] == "full" and notify_preview.structured_block(db, mid) is None:
        pending = "要約作成失敗" if notify_preview.extraction_failed(db, mid) else "要約処理待ち"
        parts["containers"].append({"type": "text", "text": pending})
    if positive(pid):
        parts["footer"].append({"type": "text", "text":
            f"原本確認: MCSで開く {project_url(pid)} · 投稿 #{mid}"})
    # the push/notification line: urgency first, so a lock screen tells
    # it apart from a routine request; notify.preview_privacy decides how
    # much of the patient, sender and quotation it carries
    privacy = notify_preview.preview_privacy(cfg)
    if privacy == "minimal":
        parts["preview_text"] = ("📨 自事業所宛ての依頼 MCS: 再確認候補" if request_notice else "🚨 緊急度高 MCS: 再確認候補")
        return parts
    header = (notify_preview.preview_header(db, pid, message, privacy) if db is not None and positive(pid)
              else f"患者記録 / {organization if privacy != 'full' else f'{sender}（{organization}）'} / {posted}")
    main = next((part["text"] for part in parts["containers"] if part["type"] == "quote"), "依頼理由の引用は未取得" if request_notice else "緊急理由の引用は未取得")
    if privacy != "full":
        main = "原文はMCSで確認"
    parts["preview_text"] = ("📨 自事業所宛ての依頼 " if request_notice else "🚨 緊急度高 ") + notify_preview.preview_line(
        header, f"再確認候補（{subject}）: {main}", limit=393)
    return parts

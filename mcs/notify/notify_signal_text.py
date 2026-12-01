"""通知カードのシグナル種別・状態・緊急度の表示文と根拠投稿を求める。"""
from __future__ import annotations

from notify_render_layout import _fit_item
import sqlite3
from mcs_util import positive
import structured_view
import clinical_urgency
from notify_card_identity import project_identity


SIGNAL_TYPE_LABEL = {
    "pharmacist_request_unanswered": "依頼への返信未記録",
    "discharge_notice": "退院連絡",
    "transition_reconciliation": "移行時の薬確認",
    "med_change_no_followup": "服薬変更後の記録なし",
    "rx_request_visibility": "処方依頼",
    "pharmacist_inquiry_unanswered": "照会の返答未記録",
    "adherence_concern": "服薬状況",
    "symptom_after_med_change": "服薬変更後の症状",
    "request_overdue": "期限超過",
    "request_aging": "長期未完了",
    "comm_concentration": "投稿集中",
    "rx_period_expiry": "処方期限間近",
    "rx_period_lapsed": "処方期限切れ",
}


SIGNAL_STATE_LABEL = {"open": "未解消", "resolved": "解消",
                      "dismissed": "却下"}


# One spelling on every surface and layout, no source qualifier (owner
# 2026-10-09): the model verdict carries 🚨 plus words so it never reads
# weaker than the icon-only lexical rule match.
URGENCY_PLAIN = structured_view.URGENCY_LABEL_PLAIN


def signal_label(sig: dict) -> str:
    """【種別】 of a signal in Japanese — never the internal type id."""
    return "【" + SIGNAL_TYPE_LABEL.get(sig.get("type"), "アラート") + "】"


def signal_state(sig: dict) -> str:
    return SIGNAL_STATE_LABEL.get(sig.get("state") or "open", "状態不明")


def signal_state_suffix(sig: dict) -> str:
    """「 · 解消」 etc.; nothing for an open signal, which is the default
    state and must not read as a human confirmation (未確認)."""
    return "" if (sig.get("state") or "open") == "open" else f" · {signal_state(sig)}"


def patient_heading(db, pid) -> str:
    """患者名（施設）、または識別子を付けたグループ名を返す。"""
    if not positive(pid):
        return ""
    r = project_identity(db, pid, extra="station_name")
    if r and r["group"]:
        group = r["group_name"]
        return f"{group} #{pid}" if group else f"project {pid}"
    name = ((r["patient_name"] or "").strip() if r else "")
    if not name:
        return f"project {pid}"
    out = name
    station = (r["extra"] or "").strip()
    if station:
        out += f"（{station}）"
    if db.execute("SELECT 1 FROM patients WHERE patient_name=? AND "
                  "project_id!=? LIMIT 1", (r["patient_name"], pid)).fetchone():
        out += f" #{str(pid)[-4:]}"
    return out


def signal_evidence(db, sig) -> tuple[int | None, sqlite3.Row | None]:
    """Select and fetch the message cited by a signal's latest evidence."""
    ev = sig.get("evidence") or {}
    if not isinstance(ev, dict) or not positive(sig.get("project_id")):
        return None, None
    mids = ev.get("message_ids")
    mids = mids if isinstance(mids, list) else []
    mid = (mids[-1] if mids and type(mids[-1]) is int else None) \
        or ev.get("discharge_message_id") or ev.get("message_id")
    if not positive(mid):
        return None, None
    message = db.execute(
        "SELECT sender_id,sender_name,profession,organization,posted_at,"
        "body_text,body_state "
        "FROM messages WHERE message_id=? AND project_id=?",
        (mid, sig["project_id"])).fetchone()
    return mid, message


def _signal_compact(db, pid, contents: list, plain: bool = False) -> list:
    """Card-face item for one patient's candidate signals — the
    patient line plus each signal's 【種別】note（状態）. The evidence
    quote and 📋要約 stay on the companion thread (or behind the 本文表示
    action when no thread carries them)."""
    lines = []
    for s in contents:
        line = signal_label(s)
        mid, message = signal_evidence(db, s)
        urgency = (clinical_urgency.message_urgency(db, mid)
                   if message is not None and mid is not None and s.get("project_id") == pid
                   else None)
        if urgency:
            # the worded verdict needs a separator before the note
            line += URGENCY_PLAIN[urgency] + (
                " " if plain or urgency == "llm" else "")
            if urgency == "llm":
                line += structured_view.urgency_qc_suffix(db, mid)
        lines.append(f"・{line}{s.get('note') or ''}{signal_state_suffix(s)}")
    return _fit_item([{"type": "text", "rule": True,
                       "text": patient_heading(db, pid)},
                      {"type": "text", "text": "\n".join(lines)}])

"""通知カードのシグナル種別・状態・緊急度の表示文と根拠投稿を求める。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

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
    "posting_silence": "投稿の途絶え",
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


JST = timezone(timedelta(hours=9))
HANDLED_OUTSIDE_CHANNEL_LABELS = {"phone": "電話", "fax": "FAX", "in_person": "対面", "other": "その他"}


def external_handling_suffix(db, signal_key: str, artifact_id: int) -> str:
    """Short redacted proof that a person recorded off-MCS handling of this signal generation."""
    if not isinstance(signal_key, str) or not signal_key or not positive(artifact_id):
        return ""
    row = db.execute(
        """SELECT content FROM artifacts
           WHERE kind='external_handling_v1' AND json_valid(content)
             AND json_extract(content,'$.target_kind')='signal'
             AND json_extract(content,'$.signal_key')=?
             AND json_extract(content,'$.signal_artifact_id')=?
           ORDER BY artifact_id DESC LIMIT 1""",
        (signal_key, artifact_id)).fetchone()
    if row is None:
        return ""
    try:
        content = json.loads(row["content"])
    except (ValueError, TypeError, RecursionError):
        return ""
    if not isinstance(content, dict):
        return ""
    channel = HANDLED_OUTSIDE_CHANNEL_LABELS.get(content.get("channel"))
    handled_at = content.get("handled_at")
    if (channel is None or type(handled_at) not in (int, float)
            or isinstance(handled_at, bool) or not 0 <= handled_at < 1e12):
        return ""
    moment = datetime.fromtimestamp(handled_at, JST)
    stamp = f"{moment.month}/{moment.day} {moment.hour:02d}:{moment.minute:02d}"
    return f" · {channel}で対応済みの記録あり（{stamp}）"


def _signal_compact(db, pid, contents: list, plain: bool = False,
                    signal_keys: list | None = None, artifact_ids: list | None = None) -> list:
    """Card-face item for one patient's candidate signals — the
    patient line plus each signal's 【種別】note（状態）. The evidence
    quote and 📋要約 stay on the companion thread (or behind the 本文表示
    action when no thread carries them)."""
    lines = []
    keys = signal_keys if isinstance(signal_keys, list) else []
    artifacts = artifact_ids if isinstance(artifact_ids, list) else []
    for index, s in enumerate(contents):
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
        external = ""
        if index < len(keys) and index < len(artifacts):
            external = external_handling_suffix(db, keys[index], artifacts[index])
        lines.append(f"・{line}{s.get('note') or ''}{external}{signal_state_suffix(s)}")
    return _fit_item([{"type": "text", "rule": True,
                       "text": patient_heading(db, pid)},
                      {"type": "text", "text": "\n".join(lines)}])

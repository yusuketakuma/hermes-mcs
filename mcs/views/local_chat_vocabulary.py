"""Canonical labels for follow-up kinds, states, and acquisition states."""

FOLLOWUP_KINDS = {
    "urgent": "緊急",
    "request": "依頼",
    "unanswered": "返信の記録なし",
    "silence": "沈黙",
    "unusual": "いつもと違う",
    "handoff": "伝達の確認",
    "unknown_resident": "入居者不明",
    "rx_deadline": "処方の期限",
    "acceptance": "受け入れ待ち",
    "work": "作業",
}

FOLLOWUP_STATES = {
    "unseen": "未確認",
    "acknowledged": "確認済み",
    "assigned": "担当あり",
    "digest": "まとめへ",
    "external_done": "MCSの外で対応済み",
}

ACQUISITION_STATES = {
    "not_fetched": "未取得",
    "fetch_failed": "取得失敗",
    "pending": "判定中",
}

REQUEST_STATUSES = {
    "open": FOLLOWUP_KINDS["acceptance"],
    "in_progress": "対応中",
    "done": "完了",
    "cancelled": "取り消し",
}

FORBIDDEN_TERMS = ("未対応", "見ていない", "放置")


def payload():
    """The browser-visible vocabulary as plain JSON-compatible mappings."""
    return {"followup_kinds": FOLLOWUP_KINDS, "followup_states": FOLLOWUP_STATES,
            "acquisition_states": ACQUISITION_STATES, "request_statuses": REQUEST_STATUSES}

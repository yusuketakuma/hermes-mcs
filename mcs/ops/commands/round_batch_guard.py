"""巡回の「まとめて確認」に載せてよい投稿かを、プレビュー・確定・適用で同じ規則で判定する。"""

BATCHABLE_KINDS = frozenset({"mention"})
ATTENTION_KINDS = frozenset({"urgent", "signal", "task", "rx_period"})


def entry_error(db, project_id, message_id):
    """``None`` when the post may be confirmed in a batch, else ``"batch_forbidden_kind"``.

    Only posts that carry a mention follow-up row qualify. A post with an open attention row,
    an urgency verdict or an actionable request must be confirmed one by one, so a crafted
    batch payload cannot skip that rule after the preview.
    """
    kinds = sorted(BATCHABLE_KINDS)
    if db.execute(
            "SELECT 1 FROM followup_items WHERE message_id=? AND project_id=? AND kind IN ("
            + ",".join("?" for _ in kinds) + ") LIMIT 1",
            (message_id, project_id, *kinds)).fetchone() is None:
        return "batch_forbidden_kind"
    attention = sorted(ATTENTION_KINDS)
    if db.execute(
            "SELECT 1 FROM followup_items WHERE message_id=? AND closed_at IS NULL AND kind IN ("
            + ",".join("?" for _ in attention) + ") LIMIT 1",
            (message_id, *attention)).fetchone():
        return "batch_forbidden_kind"
    import clinical_urgency
    if clinical_urgency.message_urgency(db, message_id):
        return "batch_forbidden_kind"
    import notify_urgent
    if notify_urgent.actionable_request_state(db, message_id):
        return "batch_forbidden_kind"
    return None

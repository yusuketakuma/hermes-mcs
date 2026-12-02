"""Shared read-model rows for follow-up lists and the daily digest."""

from message_observations import get_message_metadata
from stamp_contract import STAMP_EMOJI, reaction_label


def self_reaction_counts(db, since, until, keep=None) -> tuple:
    """Count current self reactions on posts whose capture observation is in the window."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='message_metadata'").fetchone():
        return 0, {}
    rows = db.execute(
        "SELECT x.message_id,m.project_id FROM message_metadata x "
        "JOIN messages m ON m.message_id=x.message_id "
        "JOIN patients p ON p.project_id=m.project_id "
        "WHERE x.source='capture' AND json_valid(x.content) "
        "AND json_extract(x.content,'$.reactions.observed_at')>=? "
        "AND json_extract(x.content,'$.reactions.observed_at')<? "
        "AND COALESCE(p.is_archived,0)=0 AND COALESCE(m.body_state,'')!='deleted'",
        (since, until))
    posts, counts = 0, {}
    for row in rows:
        if keep is not None and row["project_id"] not in keep:
            continue
        meta = get_message_metadata(db, row[0])
        labels = {STAMP_EMOJI.get(r["type"], "❔") + reaction_label(r["type"])
                  for r in meta["reactions"] or [] if r["self_reacted"]}
        if not labels:
            continue
        posts += 1
        for label in labels:
            counts[label] = counts.get(label, 0) + 1
    return posts, counts

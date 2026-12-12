"""常駐画面で開く1件へのリンクを、対応待ちの識別子から作る。"""
import mcs_config
from snapshot_access import table_exists


def item_id_for_message(db, project_id, message_id, *, kinds=None):
    """The stable id of one open follow-up item for a post, or None when it is not uniquely known.

    ``kinds`` is a preference order for callers whose notice means one kind of item. Without it,
    a post with several open items has no single destination and no link is made. Closed items
    never get a link: the notice would open work that is already settled.
    """
    if not table_exists(db, "followup_items"):
        return None
    if kinds:
        for kind in kinds:
            row = db.execute(
                """SELECT item_id FROM followup_items
                   WHERE project_id=? AND message_id=? AND kind=? AND closed_at IS NULL
                   ORDER BY last_seen_at DESC LIMIT 1""",
                (project_id, message_id, kind)).fetchone()
            if row is not None:
                return row["item_id"]
        return None
    rows = db.execute(
        """SELECT item_id FROM followup_items
           WHERE project_id=? AND message_id=? AND closed_at IS NULL
           ORDER BY last_seen_at DESC LIMIT 2""",
        (project_id, message_id)).fetchall()
    return rows[0]["item_id"] if len(rows) == 1 else None


def screen_link(db, cfg, project_id, message_id, *, kinds=None):
    """``https://<tailnet>/#item=<item-id>`` when the deployment explicitly enables card links."""
    notify = cfg.get("notify") if isinstance(cfg, dict) and isinstance(cfg.get("notify"), dict) else {}
    remote = mcs_config.remote_access(cfg or {})
    if notify.get("card_local_link") is not True or remote is None:
        return None
    item_id = item_id_for_message(db, project_id, message_id, kinds=kinds)
    if item_id is None:
        return None
    return f"https://{remote['tailnet_host']}/#item={item_id}"

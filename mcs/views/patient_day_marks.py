"""患者×日の変化の印を、投稿本文を含まない派生表へ同期する。"""
import json
import time
from datetime import datetime, timedelta, timezone

from snapshot_access import table_exists

JST = timezone(timedelta(hours=9))
KEEP_DAYS = 35


def _day(ts):
    return datetime.fromtimestamp(ts, JST).date().isoformat()


def sync(db, *, now=None):
    """Refresh the days touched by current follow-up rows and drop rows beyond 35 days.

    The source refs are message/signal ids only. A day whose inputs did not change keeps the same
    row values; the write is small because follow-up rows are already the machine-derived inbox.
    """
    now = time.time() if now is None else now
    if not table_exists(db, "patient_day_marks") or not table_exists(db, "followup_items"):
        return {"days": 0, "rows": 0}
    floor = (datetime.fromtimestamp(now, JST).date() - timedelta(days=KEEP_DAYS - 1)).isoformat()
    rows = db.execute(
        """SELECT project_id,kind,message_id,signal_key,first_seen_at,closed_at FROM followup_items
           WHERE first_seen_at IS NOT NULL""").fetchall()
    grouped = {}
    for row in rows:
        day = _day(row["first_seen_at"])
        if day < floor:
            continue
        key = (row["project_id"], day, row["kind"])
        item = grouped.setdefault(key, {"count": 0, "refs": []})
        item["count"] += 1
        if row["message_id"] is not None:
            item["refs"].append({"message_id": row["message_id"]})
        elif row["signal_key"]:
            item["refs"].append({"signal_key": row["signal_key"]})
    days = sorted({key[1] for key in grouped} | {floor})
    written = 0
    for day in days:
        db.execute("DELETE FROM patient_day_marks WHERE day=?", (day,))
        for (project_id, mark_day, kind), item in sorted(grouped.items()):
            if mark_day != day:
                continue
            db.execute(
                """INSERT INTO patient_day_marks(project_id,day,kind,count,source_refs,updated_at)
                   VALUES(?,?,?,?,?,?)""",
                (project_id, mark_day, kind, item["count"], json.dumps(item["refs"], separators=(",", ":")), now))
            written += 1
    db.execute("DELETE FROM patient_day_marks WHERE day<?", (floor,))
    return {"days": len(days), "rows": written}

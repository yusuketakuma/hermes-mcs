"""保存済みの連携サマリー(カルテ要約)の行・原本記録・紐付け判定を読む。"""
import json
from datetime import datetime
from typing import Optional

from mcs_util import loads_dict, payload_hash


def karte_summary_row(db, project_id: int):
    """Newest summary row in the borrowed connection, including its metadata."""
    return db.execute(
        "SELECT artifact_id,content,meta FROM artifacts "
        "WHERE kind='karte_summary' AND project_id=? "
        "ORDER BY artifact_id DESC LIMIT 1", (project_id,)).fetchone()



def karte_source_record(row, project_id, *, historical=False):
    """Shape one immutable Karte original and anchor only timezone-aware source timestamps."""
    content = loads_dict(row['content']) or {}
    body = content.get('comment')
    posted = content.get('updated_at')
    timestamp = None
    if isinstance(posted, str):
        try:
            parsed = datetime.fromisoformat(posted.replace('Z', '+00:00'))
            if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                timestamp = parsed.timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return {'message_id': 0, 'source_key': 'karte:' + str(row['artifact_id']),
            'source_artifact_id': row['artifact_id'], 'historical': historical,
            'project_id': project_id, 'body_text': body if isinstance(body, str) else '',
            'body_state': 'full' if isinstance(body, str) or content.get('empty') is True else 'partial',
            'empty': content.get('empty') is True, 'content_hash': payload_hash(content),
            'source': 'karte_summary', 'body_length': len(body) if isinstance(body, str) else 0,
            'posted_at': posted, 'posted_at_ts': timestamp, 'first_seen': 0,
            'sender_name': (content.get('updater') or {}).get('name')}

def karte_summary_bound(meta, karte_id) -> bool:
    """Whether a stored 連携サマリー belongs to the patient's current karte: both IDs are the same integer.

    A patient without a linked karte_id has no summary of its own, so nothing binds to it."""
    return (isinstance(meta, dict) and type(meta.get("karte_id")) is int
            and type(karte_id) is int and meta["karte_id"] == karte_id)


def karte_summary_current(db, project_id: int) -> Optional[dict]:
    """Newest stored 連携サマリー content plus fetched_at; None if never fetched."""
    row = karte_summary_row(db, project_id)
    if not row:
        return None
    try:
        content = json.loads(row["content"])
        meta = json.loads(row["meta"] or "{}")
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(content, dict):
        return None
    content["fetched_at"] = (meta.get("fetched_at")
                             if isinstance(meta, dict) else None)
    return content


def karte_summary_block(content: dict) -> dict:
    """The read-model shape one stored 連携サマリー content maps to —
    shared by the patient rollup and the 🧾 summary line so the two
    never drift on the same artifact."""
    updater = content.get("updater") \
        if isinstance(content.get("updater"), dict) else {}
    return {"comment": content.get("comment"),
            "updated_at": content.get("updated_at"),
            "updater_profession": updater.get("profession"),
            "empty": bool(content.get("empty"))}

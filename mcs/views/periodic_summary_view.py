"""ローカル画面「まとめ配信」に、保存したまとめの記録を新しい順に、閲覧範囲の患者だけで返す。"""
from mcs_queries import loads_dict
from notify_card_identity import project_display_name
from notify_periodic_summary import ICONS, KIND, SHORT, TITLES
import summary_schedule

PAGE = 10
_NUMBERS = ("total", "other", "attachment_only", "unfetched", "skipped")


def enabled() -> bool:
    """Whether まとめ配信 is turned on in config.json, which is what shows the screen."""
    from mcs_util import config_read_state

    cfg, state = config_read_state()
    return state != "unreadable" and summary_schedule.settings(cfg) is not None


def _number(value):
    return value if type(value) is int and value >= 0 else 0


def _entry(view, entry):
    """One listed post with its room name resolved now; None when the stored row is malformed."""
    pid, mid, posted = entry.get("project_id"), entry.get("message_id"), entry.get("posted_at")
    if type(pid) is not int or type(mid) is not int or type(posted) not in (int, float):
        return None
    summary = entry.get("summary")
    return {"project_id": pid, "message_id": mid, "posted_at": posted,
            "name": project_display_name(view.db, pid) or None,
            "summary": summary if isinstance(summary, str) and summary.strip() else None}


def _item(view, artifact_id, record, allowed):
    """A record as the screen shows it. Posts of rooms outside ``allowed`` are counted, never listed."""
    sections, outside = [], 0
    entries = [e for e in record.get("entries") or [] if isinstance(e, dict)]
    for key, title in TITLES.items():
        shown = []
        for entry in entries:
            if entry.get("section") != key:
                continue
            row = _entry(view, entry)
            if row is None:
                continue
            if allowed is not None and row["project_id"] not in allowed:
                outside += 1
                continue
            shown.append(row)
        if shown:
            own = record.get("own") if isinstance(record.get("own"), str) and record.get("own").strip() else "自事業所"
            sections.append({"key": key, "title": title.format(own=own), "short": SHORT[key].format(own=own),
                             "icon": ICONS[key], "entries": shown})
    item = {"id": artifact_id, "slot": record.get("slot"), "since": record.get("since"),
            "until": record.get("until"), "upcoming": record.get("upcoming"),
            "sections": sections, "outside_scope": outside}
    item.update({key: _number(record.get(key)) for key in _NUMBERS})
    return item


def summaries(view, allowed, *, cursor=None):
    """``{"items", "next_cursor"}``: the newest records first, ``PAGE`` at a time; the cursor is the
    record id the next page starts below."""
    if cursor is not None and not (cursor.isascii() and cursor.isdigit() and len(cursor) <= 18):
        raise ValueError("bad_arguments")
    below = int(cursor) if cursor is not None else 2 ** 62
    rows = view.db.execute("SELECT artifact_id, content FROM artifacts WHERE kind=? AND artifact_id<? "
                           "ORDER BY artifact_id DESC LIMIT ?", (KIND, below, PAGE + 1)).fetchall()
    items = []
    for row in rows[:PAGE]:
        record = loads_dict(row["content"])
        if isinstance(record, dict) and isinstance(record.get("slot"), str):
            items.append(_item(view, row["artifact_id"], record, allowed))
    return {"snapshot": view.meta, "items": items,
            "next_cursor": str(rows[PAGE - 1]["artifact_id"]) if len(rows) > PAGE else None}


def listed_projects(result) -> list:
    """Every room an answer listed, for the access record."""
    return sorted({entry["project_id"] for item in (result or {}).get("items", ())
                   for section in item["sections"] for entry in section["entries"]})

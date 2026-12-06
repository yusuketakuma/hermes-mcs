"""受信箱に出す対応待ち項目を派生表へ同期する。"""
import base64
import json
import secrets
import sqlite3
import time

import signal_store

RETENTION_S = 30 * 86400


def _new_id(existing):
    while (item_id := secrets.token_hex(16)) in existing:
        pass
    existing.add(item_id)
    return item_id


def _desired(db, cfg, now):
    """Current machine-computed follow-up sources, without patient names or post bodies."""
    latest = signal_store.latest_signal_states(db)
    rows = {}
    archived = {r[0] for r in db.execute("SELECT project_id FROM patients WHERE COALESCE(is_archived,0)!=0")}
    patient_ids = {r[0] for r in db.execute("SELECT project_id FROM patients")}
    def active(pid):
        return pid in patient_ids
    for key, state in latest.items():
        if not state or state["state"] != "open" or not active(state["project_id"]):
            continue
        kind = "rx_period" if state["type"] in ("rx_period_expiry", "rx_period_lapsed") else "signal"
        rows[f"{kind}:{key}"] = dict(kind=kind, project_id=state["project_id"], signal_key=key,
                                     priority=10 if kind == "signal" else 8)
    try:
        import clinical_urgency
        import followup_queue
        import self_identity
        self_id = self_identity.self_sender_id(db)
        addressed = followup_queue.addressed_unanswered_rows(
            db, now, active, self_id, True, archived, latest=latest)["rows"]
        for row in addressed:
            key = f"mention:{row['message_id']}"
            rows[key] = dict(kind="mention", project_id=row["project_id"], message_id=row["message_id"],
                             priority=5)
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        for task in followup_queue.task_due_rows(db, today, active):
            if task["due_date"] and task["due_date"] <= today:
                rows[f"task:{task['request_id']}"] = dict(
                    kind="task", project_id=task["project_id"],
                    priority=4 if task["due_date"] < today else 6)
        for post in followup_queue.recent_posts(db, now, active, ""):
            if clinical_urgency.message_urgency(db, post["message_id"]):
                rows[f"urgent:{post['message_id']}"] = dict(
                    kind="urgent", project_id=post["project_id"], message_id=post["message_id"], priority=3)
        for post in followup_queue.own_unreacted_rows(db, now, active, self_id)["rows"]:
            rows[f"own_unreacted:{post['message_id']}"] = dict(
                kind="own_unreacted", project_id=post["project_id"], message_id=post["message_id"], priority=20)
    except (sqlite3.Error, TypeError, KeyError, ValueError):
        # Older partially migrated fixture DBs can lack an optional source table;
        # durable signal rows above still synchronize instead of disabling the inbox.
        pass
    return rows


def sync(db, cfg, now=None):
    """Recompute open follow-up rows and close rows whose source disappeared."""
    now = time.time() if now is None else now
    desired = _desired(db, cfg, now)
    current = {r["source_key"]: dict(r) for r in db.execute(
        "SELECT item_id,source_key,kind,project_id,message_id,signal_key,priority,first_seen_at,closed_at "
        "FROM followup_items")}
    ids = {row["item_id"] for row in current.values()}
    opened = reopened = closed = 0
    for source_key, row in desired.items():
        old = current.get(source_key)
        if old is None:
            item_id = _new_id(ids)
            db.execute(
                "INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,signal_key,priority,"
                "first_seen_at,last_seen_at,closed_at) VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                (item_id, source_key, row["kind"], row["project_id"], row.get("message_id"),
                 row.get("signal_key"), row["priority"], now, now))
            opened += 1
        else:
            db.execute(
                "UPDATE followup_items SET kind=?,project_id=?,message_id=?,signal_key=?,priority=?,last_seen_at=?,"
                "closed_at=NULL WHERE item_id=?",
                (row["kind"], row["project_id"], row.get("message_id"), row.get("signal_key"),
                 row["priority"], now, old["item_id"]))
            reopened += old["closed_at"] is not None
    for source_key, old in current.items():
        if source_key not in desired and old["closed_at"] is None:
            db.execute("UPDATE followup_items SET closed_at=? WHERE item_id=?", (now, old["item_id"]))
            closed += 1
    db.execute("DELETE FROM followup_items WHERE closed_at IS NOT NULL AND closed_at<?", (now - RETENTION_S,))
    return {"open": len(desired), "opened": opened, "reopened": reopened, "closed": closed}


KIND_TITLES = {
    "mention": ("宛先の確認", "自分や事業所への連絡に返信の記録が見つかりません"),
    "signal": ("シグナル", "未解消のシグナルがあります"),
    "urgent": ("緊急", "至急を示す投稿があります"),
    "task": ("期限のある作業", "依頼の期限が近いか過ぎています"),
    "rx_period": ("処方期間", "処方期間の終了が近いか過ぎています"),
    "own_unreacted": ("自分の投稿の反応", "自分の投稿に反応の記録が見つかりません"),
}


def _encode_cursor(row):
    return base64.urlsafe_b64encode(json.dumps(
        {"priority": row["priority"], "seen": row["last_seen_at"], "id": row["item_id"]},
        separators=(",", ":")).encode()).decode().rstrip("=")


def _decode_cursor(cursor):
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        value = json.loads(raw)
        if type(value.get("priority")) is not int or type(value.get("seen")) not in (int, float)                 or type(value.get("id")) is not str or len(value["id"]) != 32:
            raise ValueError
        return value["priority"], value["seen"], value["id"]
    except (ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
        raise ValueError("bad_arguments") from None


def rows(db, *, include_closed=False, limit=200, cursor=None, kinds=None, projects=None, now=None):
    """One stable inbox page newest-first, free of patient post bodies."""
    limit = max(1, min(int(limit), 200))
    now = time.time() if now is None else now
    where, params = ([] if include_closed else ["f.closed_at IS NULL"]), []
    if kinds is not None:
        kinds = list(kinds)
        if not kinds or any(kind not in KIND_TITLES for kind in kinds):
            raise ValueError("bad_arguments")
        where.append("f.kind IN (" + ",".join("?" for _ in kinds) + ")")
        params.extend(kinds)
    if projects is not None:
        projects = sorted(projects)
        if not projects:
            return {"items": [], "next_cursor": None}
        where.append("f.project_id IN (" + ",".join("?" for _ in projects) + ")")
        params.extend(projects)
    if cursor is not None:
        priority, seen, item_id = _decode_cursor(cursor)
        where.append("(f.priority>? OR (f.priority=? AND f.last_seen_at<?) "
                     "OR (f.priority=? AND f.last_seen_at=? AND f.item_id>?))")
        params.extend((priority, priority, seen, priority, seen, item_id))
    sql = ("SELECT f.item_id,f.kind,f.project_id,f.message_id,f.signal_key,f.priority,f.first_seen_at,"
           "f.last_seen_at,f.closed_at,p.patient_name FROM followup_items f "
           "JOIN patients p ON p.project_id=f.project_id " +
           ("WHERE " + " AND ".join(where) if where else "") +
           " ORDER BY f.priority,f.last_seen_at DESC,f.item_id LIMIT ?")
    rows = [dict(r) for r in db.execute(sql, (*params, limit + 1))]
    page, rows = rows[:limit], rows[limit:]
    items = []
    for row in page:
        title, reason = KIND_TITLES[row["kind"]]
        items.append({**row, "title": title, "reason": reason, "age_s": max(0, now - row["first_seen_at"]),
                      "due": None, "state": "closed" if row["closed_at"] is not None else "open"})
    return {"items": items, "next_cursor": _encode_cursor(page[-1]) if rows and page else None}

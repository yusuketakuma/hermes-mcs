"""受信箱に出す対応待ち項目を派生表へ同期する。"""
import secrets
import time
from datetime import datetime, timedelta, timezone

import signal_store

RETENTION_DAYS = 180
JST = timezone(timedelta(hours=9))
# Request/deadline signals belong to the task rows, as in the daily digest's alert section.
TASK_SIGNALS = frozenset({"request_overdue", "request_aging"})
RX_PERIOD_SIGNALS = frozenset({"rx_period_expiry", "rx_period_lapsed"})


def _new_id(existing):
    while (item_id := secrets.token_hex(16)) in existing:
        pass
    existing.add(item_id)
    return item_id


def retention_s(cfg):
    """Seconds a closed item is kept, from ``followup_items.retention_days`` (default 180 days)."""
    days = ((cfg or {}).get("followup_items") or {}).get("retention_days", RETENTION_DAYS)
    return (days if type(days) is int and days > 0 else RETENTION_DAYS) * 86400


def _desired(db, now):
    """Current machine-computed follow-up sources, without patient names or post bodies.

    Archived patients stay in, as in the daily digest; a failing source read raises, so an
    incomplete collection never closes the items it did not see."""
    import clinical_urgency
    import followup_queue
    import self_identity
    latest = signal_store.latest_signal_states(db)
    rows = {}
    archived = {r[0] for r in db.execute("SELECT project_id FROM patients WHERE COALESCE(is_archived,0)!=0")}
    patient_ids = {r[0] for r in db.execute("SELECT project_id FROM patients")}

    def known(pid):
        return pid in patient_ids
    for key, state in latest.items():
        if not state or state["state"] != "open" or state["type"] in TASK_SIGNALS or not known(state["project_id"]):
            continue
        kind = "rx_period" if state["type"] in RX_PERIOD_SIGNALS else "signal"
        rows[f"{kind}:{key}"] = dict(kind=kind, project_id=state["project_id"], signal_key=key,
                                     priority=10 if kind == "signal" else 8)
    self_id = self_identity.self_sender_id(db)
    addressed = followup_queue.addressed_unanswered_rows(
        db, now, known, self_id, True, archived, latest=latest)["rows"]
    for row in addressed:
        rows[f"mention:{row['message_id']}"] = dict(
            kind="mention", project_id=row["project_id"], message_id=row["message_id"], priority=5)
    # The digest's calendar day, so 期限切れ・本日期限 agree with it on any host time zone.
    today = datetime.fromtimestamp(now, JST).date().isoformat()
    for task in followup_queue.task_due_rows(db, today, known):
        if task["due_date"] and task["due_date"] <= today:
            rows[f"task:{task['request_id']}"] = dict(
                kind="task", project_id=task["project_id"],
                priority=4 if task["due_date"] < today else 6)
    for post in followup_queue.recent_posts(db, now, known, ""):
        if clinical_urgency.message_urgency(db, post["message_id"]):
            rows[f"urgent:{post['message_id']}"] = dict(
                kind="urgent", project_id=post["project_id"], message_id=post["message_id"], priority=3)
    for post in followup_queue.own_unreacted_rows(db, now, known, self_id)["rows"]:
        rows[f"own_unreacted:{post['message_id']}"] = dict(
            kind="own_unreacted", project_id=post["project_id"], message_id=post["message_id"], priority=20)
    return rows


def sync(db, cfg, now=None):
    """Open, update or close follow-up rows against their current sources; unchanged rows are not written.

    ``last_seen_at`` is the time a row was opened, reopened or changed, so a steady row costs no write per tick."""
    now = time.time() if now is None else now
    desired = _desired(db, now)
    current = {r["source_key"]: dict(r) for r in db.execute(
        "SELECT item_id,source_key,kind,project_id,message_id,signal_key,priority,closed_at FROM followup_items")}
    ids = {row["item_id"] for row in current.values()}
    opened = reopened = changed = closed = 0
    for source_key, row in desired.items():
        values = (row["kind"], row["project_id"], row.get("message_id"), row.get("signal_key"), row["priority"])
        old = current.get(source_key)
        if old is None:
            db.execute(
                "INSERT INTO followup_items(item_id,source_key,kind,project_id,message_id,signal_key,priority,"
                "first_seen_at,last_seen_at,closed_at) VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                (_new_id(ids), source_key, *values, now, now))
            opened += 1
        elif old["closed_at"] is not None or values != tuple(old[k] for k in _VALUE_COLUMNS):
            db.execute(
                "UPDATE followup_items SET kind=?,project_id=?,message_id=?,signal_key=?,priority=?,last_seen_at=?,"
                "closed_at=NULL WHERE item_id=?", (*values, now, old["item_id"]))
            reopened += old["closed_at"] is not None
            changed += old["closed_at"] is None
    for source_key, old in current.items():
        if source_key not in desired and old["closed_at"] is None:
            db.execute("UPDATE followup_items SET closed_at=? WHERE item_id=?", (now, old["item_id"]))
            closed += 1
    db.execute("DELETE FROM followup_items WHERE closed_at IS NOT NULL AND closed_at<?", (now - retention_s(cfg),))
    return {"open": len(desired), "opened": opened, "reopened": reopened, "changed": changed, "closed": closed}


_VALUE_COLUMNS = ("kind", "project_id", "message_id", "signal_key", "priority")
KIND_TITLES = {
    "mention": ("宛先の確認", "自分や事業所への連絡に返信の記録が見つかりません"),
    "signal": ("シグナル", "未解消のシグナルがあります"),
    "urgent": ("緊急", "至急を示す投稿があります"),
    "task": ("期限のある作業", "依頼の期限が近いか過ぎています"),
    "rx_period": ("処方期間", "処方期間の終了が近いか過ぎています"),
    "own_unreacted": ("自分の投稿の反応", "自分の投稿に反応の記録が見つかりません"),
}


def page(view, allowed, *, cursor=None, kinds=None, now=None):
    """One keyset page of open items in the caller's scope: priority, then the longest waiting, then item id.

    The order uses only values fixed at first sight, so later syncs neither skip nor repeat rows; the
    cursor is bound to the snapshot generation, the scope and the kinds through ``view._page``."""
    now = time.time() if now is None else now
    params = []
    sql = ("SELECT f.item_id,f.kind,f.project_id,f.message_id,f.signal_key,f.priority,f.first_seen_at,"
           "f.last_seen_at,p.patient_name,COALESCE(p.is_archived,0) AS is_archived,f.priority AS _rank,f.first_seen_at AS _seen,"
           "f.item_id AS _key FROM followup_items f JOIN patients p ON p.project_id=f.project_id "
           "WHERE f.closed_at IS NULL")
    if kinds is not None:
        kinds = sorted(set(kinds))
        if not kinds or any(kind not in KIND_TITLES for kind in kinds):
            raise ValueError("bad_arguments")
        sql += " AND f.kind IN (" + ",".join("?" for _ in kinds) + ")"
        params.extend(kinds)
    scope = None if allowed is None else sorted(allowed)
    if scope is not None:
        import scope_temp
        sql += " AND f.project_id IN (SELECT project_id FROM " + scope_temp.project_table(view.db, scope) + ")"
    result = view._page(sql, params, ["f.priority", "f.first_seen_at", "f.item_id"],
                        ["local-chat-followups", scope, kinds],
                        100, cursor, key_fields=("_rank", "_seen", "_key"), ascending=True)
    for row in result["items"]:
        title, reason = KIND_TITLES[row["kind"]]
        row.update(title=title, reason=reason, age_s=max(0, now - row["first_seen_at"]), due=None, state="open")
    return result


def _message_evidence(view, message_ids):
    """Stored post excerpts for evidence references that still exist in this snapshot."""
    rows = []
    for message_id in list(dict.fromkeys(message_ids))[:5]:
        row = view.db.execute(
            "SELECT message_id,sender_name,posted_at_ts,body_text,body_state FROM messages WHERE message_id=?",
            (message_id,)).fetchone()
        if row is None or row["body_state"] == "deleted":
            continue
        text = " ".join((row["body_text"] or "").split())[:500]
        rows.append({"kind": "post", "message_id": row["message_id"], "source": "根拠の投稿",
                     "sender_name": row["sender_name"], "posted_at": row["posted_at_ts"], "text": text})
    return rows


def detail(view, allowed, item_id, *, now=None):
    """One durable inbox item's common detail: classification, evidence references and what is missing."""
    import re
    import signal_store
    if not re.fullmatch(r"[0-9a-f]{32}", item_id or ""):
        raise ValueError("bad_arguments")
    row = view.db.execute(
        "SELECT f.item_id,f.source_key,f.kind,f.project_id,f.message_id,f.signal_key,f.priority,"
        "f.first_seen_at,f.last_seen_at,f.closed_at,p.patient_name "
        "FROM followup_items f JOIN patients p ON p.project_id=f.project_id WHERE f.item_id=?",
        (item_id,)).fetchone()
    if row is None:
        raise ValueError("item_not_found")
    if allowed is not None and row["project_id"] not in allowed:
        raise ValueError("project_not_allowed")
    now = time.time() if now is None else now
    title, reason = KIND_TITLES[row["kind"]]
    item = {"item_id": row["item_id"], "kind": row["kind"], "title": title, "reason": reason,
            "project_id": row["project_id"], "patient_name": row["patient_name"], "priority": row["priority"],
            "first_seen_at": row["first_seen_at"], "last_seen_at": row["last_seen_at"],
            "closed_at": row["closed_at"], "state": "closed" if row["closed_at"] is not None else "open",
            "age_s": max(0, now - row["first_seen_at"]), "message_id": row["message_id"],
            "signal_key": row["signal_key"], "evidence": [], "missing": [], "facts": {}}
    post_ids = []
    if row["message_id"] is not None:
        post_ids.append(row["message_id"])
    if row["signal_key"]:
        found = dict(signal_store.open_signal_rows(view.db, [row["signal_key"]])).get(row["signal_key"])
        if found is None:
            item["missing"].append("シグナルの記録は見つかっていません")
        else:
            item["facts"]["signal_type"] = found["type"]
            post_ids.extend(signal_store.signal_message_ids(found))
    if row["kind"] == "task":
        request_id = row["source_key"].split(":", 1)[1]
        if request_id.isascii() and request_id.isdigit():
            request = view.db.execute(
                "SELECT request_id,source_message_id,title,assignee,due_date,status FROM requests WHERE request_id=?",
                (int(request_id),)).fetchone()
            if request is None:
                item["missing"].append("依頼の記録は見つかっていません")
            else:
                item["facts"].update({"request_id": request["request_id"], "request_title": request["title"],
                                      "assignee": request["assignee"], "due_date": request["due_date"],
                                      "request_status": request["status"]})
                post_ids.append(request["source_message_id"])
        else:
            item["missing"].append("依頼の記録は見つかっていません")
    item["evidence"] = _message_evidence(view, post_ids)
    if post_ids and not item["evidence"]:
        item["missing"].append("根拠の投稿は見つかっていません")
    if not post_ids and row["message_id"] is None and not row["signal_key"] and row["kind"] != "task":
        item["missing"].append("根拠の投稿は特定されていません")
    return {"snapshot": view.meta, "item": item}


def item_projects(view, allowed, item_ids):
    """``{item_id: project_id}`` of the listed items that this snapshot holds inside the caller's scope."""
    ids = list(dict.fromkeys(item_ids))[:200]
    if not ids:
        return {}
    rows = view.db.execute("SELECT item_id,project_id FROM followup_items WHERE item_id IN ("
                           + ",".join("?" for _ in ids) + ")", ids)
    return {row["item_id"]: row["project_id"] for row in rows if allowed is None or row["project_id"] in allowed}


def not_counted(view, allowed):
    """Active patients in scope whose fetch is not complete: their follow-ups may be missing, not absent."""
    params, sql = [], ("SELECT project_id,patient_name,fetch_state,fetch_reason,history_floor,last_complete_fetch "
                       "FROM patients WHERE COALESCE(fetch_state,'')!='complete' AND COALESCE(is_archived,0)=0")
    if allowed is not None:
        import scope_temp
        sql += " AND project_id IN (SELECT project_id FROM " + scope_temp.project_table(view.db, sorted(allowed)) + ")"
    return [dict(row) for row in view.db.execute(sql + " ORDER BY project_id", params)]

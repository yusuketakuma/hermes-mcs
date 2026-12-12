"""受信箱に出す対応待ち項目を派生表へ同期する。"""
import json
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import signal_store
from snapshot_access import table_exists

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


def external_handled_targets(db):
    """Current targets closed by a human's off-MCS handling record.

    The record is not a dismissal. It suppresses only the exact target generation it
    names: a newer signal transition or task revision starts a new follow-up row.
    Unreadable records are ignored rather than suppressing work."""
    signals, loops, tasks, messages = set(), set(), {}, set()
    rows = db.execute("SELECT artifact_id,content FROM artifacts "
                      "WHERE kind='external_handling_v1' AND json_valid(content) ORDER BY artifact_id").fetchall()
    for row in rows:
        try:
            content = json.loads(row["content"])
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(content, dict):
            continue
        if content.get("target_kind") == "signal" and isinstance(content.get("signal_key"), str) \
                and (positive_int := content.get("signal_artifact_id")):
            latest = db.execute(
                "SELECT artifact_id FROM artifacts WHERE kind='signal_v1' AND json_valid(meta) "
                "AND json_extract(meta,'$.key')=? ORDER BY artifact_id DESC LIMIT 1",
                (content["signal_key"],)).fetchone()
            if latest and latest[0] == positive_int:
                signals.add(content["signal_key"])
        elif content.get("target_kind") == "loop" and type(content.get("loop_artifact_id")) is int:
            loops.add(content["loop_artifact_id"])
        elif content.get("target_kind") == "task" and type(content.get("request_id")) is int \
                and type(content.get("expected_revision")) is int:
            tasks[content["request_id"]] = content["expected_revision"]
        elif content.get("target_kind") == "message" and type(content.get("message_id")) is int:
            messages.add(content["message_id"])
    return signals, loops, tasks, messages


def _desired(db, now, cfg=None):
    """Current machine-computed follow-up sources, without patient names or post bodies.

    Archived patients stay in, as in the daily digest; a failing source read raises, so an
    incomplete collection never closes the items it did not see."""
    import clinical_urgency
    import followup_queue
    import self_identity
    latest = signal_store.latest_signal_states(db)
    external_signals, external_loops, external_tasks, external_messages = external_handled_targets(db)
    rows = {}
    archived = {r[0] for r in db.execute("SELECT project_id FROM patients WHERE COALESCE(is_archived,0)!=0")}
    patient_ids = {r[0] for r in db.execute("SELECT project_id FROM patients")}

    def known(pid):
        return pid in patient_ids
    for key, state in latest.items():
        if (not state or state["state"] != "open" or state["type"] in TASK_SIGNALS
                or key in external_signals or not known(state["project_id"])):
            continue
        kind = "rx_period" if state["type"] in RX_PERIOD_SIGNALS else "signal"
        # The inbox order is the triage order: urgent, addressed, overdue, due today,
        # immediate signals, digest signals, prescription periods, then Loop candidates.
        priority = 7 if kind == "rx_period" else (5 if signal_store._signal_tier(
            (cfg or {}).get("signals"), state["type"]) == "immediate" else 6)
        rows[f"{kind}:{key}"] = dict(kind=kind, project_id=state["project_id"], signal_key=key,
                                     priority=priority)
    self_id = self_identity.self_sender_id(db)
    addressed = followup_queue.addressed_unanswered_rows(
        db, now, known, self_id, True, archived, latest=latest)["rows"]
    for row in addressed:
        if row["message_id"] not in external_messages:
            rows[f"mention:{row['message_id']}"] = dict(
                kind="mention", project_id=row["project_id"], message_id=row["message_id"], priority=2)
    # The digest's calendar day, so 期限切れ・本日期限 agree with it on any host time zone.
    today = datetime.fromtimestamp(now, JST).date().isoformat()
    for task in followup_queue.task_due_rows(db, today, known):
        handled_revision = external_tasks.get(task["request_id"])
        if handled_revision is not None and task["revision"] == handled_revision + 1:
            continue
        if task["due_date"] and task["due_date"] <= today:
            rows[f"task:{task['request_id']}"] = dict(
                kind="task", project_id=task["project_id"],
                priority=3 if task["due_date"] < today else 4)
    for post in followup_queue.recent_posts(db, now, known, ""):
        if clinical_urgency.message_urgency(db, post["message_id"]) \
                and post["message_id"] not in external_messages:
            rows[f"urgent:{post['message_id']}"] = dict(
                kind="urgent", project_id=post["project_id"], message_id=post["message_id"], priority=1)
    for post in followup_queue.own_unreacted_rows(db, now, known, self_id)["rows"]:
        if post["message_id"] not in external_messages:
            rows[f"own_unreacted:{post['message_id']}"] = dict(
                kind="own_unreacted", project_id=post["project_id"], message_id=post["message_id"], priority=20)
    # Adoption-eligible Open Loop candidates are work waiting for a human decision. Like the
    # other source reads, an unreadable candidate raises before anything is closed.
    try:
        from request_loops import effective_loop_states
        candidates = db.execute(
            "SELECT artifact_id,project_id,message_id,content,meta,created_at FROM artifacts "
            "WHERE kind='loop_candidate' ORDER BY artifact_id DESC LIMIT 500").fetchall()
        for candidate in effective_loop_states(db, candidates, eligible_only=True):
            if known(candidate["project_id"]) and candidate["artifact_id"] not in external_loops:
                rows[f"loop:{candidate['artifact_id']}"] = dict(
                    kind="loop", project_id=candidate["project_id"], message_id=candidate.get("message_id"),
                    priority=8)
    except (sqlite3.Error, ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise
    import notify_levels
    for pid, deadline in notify_levels.review_due(db, now):
        if known(pid):
            # one item per review cycle: confirming this cycle must not reuse the last one's record
            rows[f"notify_review:{pid}:{int(deadline)}"] = dict(
                kind="notify_review", project_id=pid, priority=15)
    return rows


def sync(db, cfg, now=None):
    """Open, update or close follow-up rows against their current sources; unchanged rows are not written.

    ``last_seen_at`` is the time a row was opened, reopened or changed, so a steady row costs no write per tick;
    ``opened_at`` is the start of the current open episode (open or reopen only), which a priority change keeps."""
    now = time.time() if now is None else now
    desired = _desired(db, now, cfg)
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
                "first_seen_at,last_seen_at,closed_at,opened_at) VALUES(?,?,?,?,?,?,?,?,?,NULL,?)",
                (_new_id(ids), source_key, *values, now, now, now))
            opened += 1
        elif old["closed_at"] is not None or values != tuple(old[k] for k in _VALUE_COLUMNS):
            # a row from before opened_at existed keeps last_seen_at as its open time until it reopens
            db.execute(
                "UPDATE followup_items SET kind=?,project_id=?,message_id=?,signal_key=?,priority=?,last_seen_at=?,"
                "opened_at=CASE WHEN closed_at IS NOT NULL THEN ? ELSE COALESCE(opened_at,last_seen_at) END,"
                "closed_at=NULL WHERE item_id=?", (*values, now, now, old["item_id"]))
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
    "loop": ("Loop候補", "採用の確認を待つLoop候補があります"),
    "notify_review": ("通知レベルの見直し", "通知を控える設定の見直し時期を過ぎています"),
}



MESSAGE_KINDS = ("mention", "urgent", "own_unreacted")


def _external_targets(view, items):
    """Display-generation pins for the item kinds ops.handled_outside can record."""
    signal_keys = sorted({row["signal_key"] for row in items
                          if row["kind"] in ("signal", "rx_period") and row["signal_key"]})
    message_ids = sorted({row["message_id"] for row in items
                          if row["kind"] in MESSAGE_KINDS and row.get("message_id")})
    messages = set()
    if message_ids:
        marks = ",".join("?" for _ in message_ids)
        rows = view.db.execute(f"SELECT message_id FROM messages WHERE message_id IN ({marks}) "
                               "AND body_state='full'", message_ids).fetchall()
        messages = {row["message_id"] for row in rows}
    signals = {}
    if signal_keys:
        marks = ",".join("?" for _ in signal_keys)
        rows = view.db.execute(
            "SELECT json_extract(meta,'$.key') AS key,MAX(artifact_id) AS artifact_id "
            "FROM artifacts WHERE kind='signal_v1' AND json_valid(meta) "
            f"AND json_extract(meta,'$.key') IN ({marks}) GROUP BY key", signal_keys).fetchall()
        signals = {row["key"]: row["artifact_id"] for row in rows}
    task_ids, loop_ids = [], []
    for row in items:
        try:
            if row["kind"] == "task":
                task_ids.append(int((row.get("source_key") or "").split(":", 1)[1]))
            elif row["kind"] == "loop":
                loop_ids.append(int((row.get("source_key") or "").split(":", 1)[1]))
        except (TypeError, ValueError, IndexError):
            pass
    tasks = {}
    if task_ids:
        marks = ",".join("?" for _ in task_ids)
        rows = view.db.execute(f"SELECT request_id,revision FROM requests WHERE request_id IN ({marks})",
                               sorted(set(task_ids))).fetchall()
        tasks = {row["request_id"]: row["revision"] for row in rows}
    loops = set()
    if loop_ids:
        marks = ",".join("?" for _ in loop_ids)
        rows = view.db.execute("SELECT artifact_id FROM artifacts WHERE kind='loop_candidate' "
                               f"AND artifact_id IN ({marks})", sorted(set(loop_ids))).fetchall()
        loops = {row["artifact_id"] for row in rows}
    for row in items:
        source_key = row.pop("source_key", None)
        if row["kind"] in MESSAGE_KINDS and row.get("message_id") in messages:
            row["external_target"] = {"target_kind": "message", "message_id": row["message_id"]}
        elif row["kind"] in ("signal", "rx_period") and row["signal_key"] in signals:
            row["external_target"] = {"target_kind": "signal", "signal_key": row["signal_key"],
                                      "expected_signal_artifact_id": signals[row["signal_key"]]}
        elif row["kind"] == "task":
            try:
                request_id = int((source_key or "").split(":", 1)[1])
            except (TypeError, ValueError, IndexError):
                continue
            if request_id in tasks:
                row["external_target"] = {"target_kind": "task", "request_id": request_id,
                                          "expected_revision": tasks[request_id]}
        elif row["kind"] == "loop":
            try:
                loop_id = int((source_key or "").split(":", 1)[1])
            except (TypeError, ValueError, IndexError):
                continue
            if loop_id in loops:
                row["external_target"] = {"target_kind": "loop", "loop_artifact_id": loop_id}


def page(view, allowed, *, cursor=None, kinds=None, now=None):
    """One keyset page of open items in the caller's scope: priority, then the longest waiting, then item id.

    The order uses only values fixed at first sight, so later syncs neither skip nor repeat rows; the
    cursor is bound to the snapshot generation, the scope and the kinds through ``view._page``.
    A snapshot published before this table existed answers ``computed: False``, never an empty "none found".
    ``opened_at`` is when the current open episode began; a snapshot or row without it reads ``last_seen_at``."""
    now = time.time() if now is None else now
    if kinds is not None:
        kinds = sorted(set(kinds))
        if not kinds or any(kind not in KIND_TITLES for kind in kinds):
            raise ValueError("bad_arguments")
    if not table_exists(view.db, "followup_items"):
        return {"items": [], "next_cursor": None, "computed": False}
    params = []
    has_opened = any(row[1] == "opened_at" for row in view.db.execute("PRAGMA table_info(followup_items)"))
    opened = "COALESCE(f.opened_at,f.last_seen_at)" if has_opened else "f.last_seen_at"
    sql = ("SELECT f.item_id,f.source_key,f.kind,f.project_id,f.message_id,f.signal_key,f.priority,f.first_seen_at,"
           f"f.last_seen_at,{opened} AS opened_at,p.patient_name,p.station_name,p.group_name,COALESCE(p.is_archived,0) AS is_archived,f.priority AS _rank,f.first_seen_at AS _seen,"
           "f.item_id AS _key FROM followup_items f JOIN patients p ON p.project_id=f.project_id "
           "WHERE f.closed_at IS NULL")
    if kinds is not None:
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
    _external_targets(view, result["items"])
    return {**result, "computed": True}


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
    if not ids or not table_exists(view.db, "followup_items"):
        return {}
    rows = view.db.execute("SELECT item_id,project_id FROM followup_items WHERE item_id IN ("
                           + ",".join("?" for _ in ids) + ")", ids)
    return {row["item_id"]: row["project_id"] for row in rows if allowed is None or row["project_id"] in allowed}


def counts(view, allowed):
    """Open per-kind counts in the caller's scope, regardless of the page's kind filter."""
    if not table_exists(view.db, "followup_items"):
        return {}
    sql = "SELECT kind,count(*) FROM followup_items WHERE closed_at IS NULL"
    params = []
    if allowed is not None:
        import scope_temp
        sql += " AND project_id IN (SELECT project_id FROM " + scope_temp.project_table(view.db, sorted(allowed)) + ")"
    sql += " GROUP BY kind"
    return {row[0]: row[1] for row in view.db.execute(sql, params)}


def not_counted(view, allowed):
    """Active patients in scope whose fetch is not complete: their follow-ups may be missing, not absent."""
    params, sql = [], ("SELECT project_id,patient_name,fetch_state,fetch_reason,history_floor,last_complete_fetch "
                       "FROM patients WHERE COALESCE(fetch_state,'')!='complete' AND COALESCE(is_archived,0)=0")
    if allowed is not None:
        import scope_temp
        sql += " AND project_id IN (SELECT project_id FROM " + scope_temp.project_table(view.db, sorted(allowed)) + ")"
    return [dict(row) for row in view.db.execute(sql + " ORDER BY project_id", params)]

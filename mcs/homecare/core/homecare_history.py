"""予定の変更の履歴の読取り: 監査の記録を、訪問・患者・日・職員ごとに読む。書込みは一切しない。"""
import json

# 画面の語と項目の対応（#583 の語に合わせる）。知らない列は列名のまま出す（設計5）。
FIELD_LABELS = {
    "staff_id": "担当", "visit_date": "日付", "start_time": "時刻", "status": "状態",
    "kind": "種類", "note": "備考", "patient_id": "患者", "round_id": "巡回",
}
KIND_LABELS = {
    "visit.create": "予定の登録", "visit.update": "予定の変更",
    "visit_batch.apply": "まとめての操作", "visit_batch.revert": "まとめての操作の取り消し",
}
BATCH_KIND_LABELS = {
    "core.series": "繰り返しの生成", "core.facility_visit": "施設訪問", "core.absence": "不在のまとめての取り消し",
    "core.proposal": "提案の確定", "core.reassign": "振り直し", "core.revert": "取り消し",
}
SYSTEM_ACTOR_LABEL = "仕組み"


def _row(entry):
    before = json.loads(entry["before_json"]) if entry["before_json"] else None
    after = json.loads(entry["after_json"]) if entry["after_json"] else None
    changed = []
    if before is None and after is not None:
        changed = list(after)
    elif before is not None and after is not None:
        changed = [key for key in set(before) | set(after)
                   if before.get(key) != after.get(key) and not (before.get(key) is None and key not in after)
                   and not (after.get(key) is None and key not in before)]
    fields = []
    for key in sorted(changed):
        if key in ("version", "updated_at"):
            continue
        label = FIELD_LABELS.get(key, key)  # 知らない列は落とさず列名のまま
        if key == "note":
            fields.append({"field": label, "changed": True})
        else:
            fields.append({"field": label, "before": None if before is None else before.get(key),
                           "after": None if after is None else after.get(key)})
    return {"at": entry["at"], "kind": entry["kind"], "kind_label": KIND_LABELS.get(entry["kind"], entry["kind"]),
            "actor": entry["actor_name"] if entry["actor_name"] else SYSTEM_ACTOR_LABEL,
            "entity_id": entry["entity_id"], "fields": fields}


def _entries(db, where, params, *, limit=50, offset=0):
    rows = db.execute(
        "SELECT a.*, s.name AS actor_name FROM audit_events a LEFT JOIN staff s ON s.staff_id=a.actor_staff_id "
        f"WHERE {where} ORDER BY a.at DESC, a.rowid DESC LIMIT ? OFFSET ?", (*params, limit + 1, offset)).fetchall()
    page = [_row(row) for row in rows[:limit]]
    return {"items": page, "more": len(rows) > limit, "offset": offset + limit}


def _attach_batches(db, result, visit_ids):
    """Batch kind labels onto the visits written by a batch, so the history can move across the batch (#693 design 6)."""
    if not visit_ids:
        return result
    marks = ",".join("?" * len(visit_ids))
    rows = db.execute(
        f"SELECT i.visit_id, i.batch_id, b.kind FROM visit_batch_items i JOIN visit_batches b USING(batch_id) "
        f"WHERE i.visit_id IN ({marks})", tuple(visit_ids)).fetchall()
    by_visit = {}
    for row in rows:
        by_visit.setdefault(row["visit_id"], []).append(
            {"batch_id": row["batch_id"], "kind": row["kind"], "kind_label": BATCH_KIND_LABELS.get(row["kind"], row["kind"])})
    for item in result["items"]:
        batches = by_visit.get(item["entity_id"])
        if batches:
            item["batches"] = batches
    return result


def of_visit(db, visit_id, *, limit=50, offset=0):
    """One visit's history, newest first; a fixed number of queries however many visits exist."""
    result = _entries(db, "a.kind IN ('visit.create','visit.update') AND a.entity_id=?", (visit_id,), limit=limit, offset=offset)
    return _attach_batches(db, result, [visit_id])


def of_patient(db, patient_id, *, limit=50, offset=0):
    """A patient's visit changes: ids come from visits first (never a search inside the audit JSON)."""
    ids = [row[0] for row in db.execute("SELECT visit_id FROM visits WHERE patient_id=?", (patient_id,))]
    if not ids:
        return {"items": [], "more": False, "offset": 0}
    marks = ",".join("?" * len(ids))
    return _entries(db, f"a.kind IN ('visit.create','visit.update') AND a.entity_id IN ({marks})", tuple(ids),
                    limit=limit, offset=offset)


def of_day(db, day, *, limit=50, offset=0):
    """Changes to visits scheduled on ``day`` (the visits' own day, not the day of the change), newest first."""
    ids = [row[0] for row in db.execute("SELECT visit_id FROM visits WHERE visit_date=?", (day,))]
    if not ids:
        return {"items": [], "more": False, "offset": 0}
    marks = ",".join("?" * len(ids))
    return _entries(db, f"a.kind IN ('visit.create','visit.update') AND a.entity_id IN ({marks})", tuple(ids),
                    limit=limit, offset=offset)


def of_batch(db, batch_id, *, limit=200):
    """The batch's own row plus every visit it wrote, so one can move across the batch's other visits."""
    rows = db.execute(
        "SELECT a.*, s.name AS actor_name FROM audit_events a LEFT JOIN staff s ON s.staff_id=a.actor_staff_id "
        "WHERE (a.kind IN ('visit_batch.apply','visit_batch.revert') AND a.entity_id=?) ORDER BY a.at DESC",
        (batch_id,)).fetchall()
    batch = db.execute("SELECT kind,actor_staff_id,at,reverted_at FROM visit_batches WHERE batch_id=?", (batch_id,)).fetchone()
    visits = db.execute("SELECT visit_id FROM visit_batch_items WHERE batch_id=? ORDER BY item_order", (batch_id,)).fetchall()
    return {"entries": [_row(row) for row in rows],
            "kind": batch["kind"] if batch else None,
            "kind_label": BATCH_KIND_LABELS.get(batch["kind"], batch["kind"]) if batch else None,
            "visits": [row[0] for row in visits]}

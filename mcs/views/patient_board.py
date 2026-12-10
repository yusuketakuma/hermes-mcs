"""患者×直近7日の変化ボードを、派生済みの印だけから読む。"""
import json
import time
from datetime import datetime, timedelta, timezone

from snapshot_access import table_exists

JST = timezone(timedelta(hours=9))
KIND_LABELS = {"mention": "宛", "signal": "シ", "urgent": "緊", "task": "依", "rx_period": "薬",
               "own_unreacted": "返", "notify_review": "通", "visit": "訪"}


def board(view, allowed, *, now=None):
    """Rows for every patient in scope, seven JST day cells, no post bodies or counts of posts.

    ``state`` is ``incomplete`` whenever the patient's fetch is incomplete, so an empty cell can
    never be read as proof that nothing changed there.
    """
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, JST).date()
    days = [(today - timedelta(days=offset)).isoformat() for offset in range(6, -1, -1)]
    params = []
    sql = """SELECT project_id,patient_name,fetch_state,fetch_reason,COALESCE(is_archived,0) AS is_archived
             FROM patients WHERE 1=1"""
    if allowed is not None:
        import scope_temp
        sql += " AND project_id IN (SELECT project_id FROM " + scope_temp.project_table(view.db, sorted(allowed)) + ")"
    patients = [dict(row) for row in view.db.execute(sql + " ORDER BY patient_name,project_id", params)]
    marks = {}
    if patients and table_exists(view.db, "patient_day_marks"):
        ids = [row["project_id"] for row in patients]
        rows = view.db.execute(
            "SELECT project_id,day,kind,count,source_refs FROM patient_day_marks WHERE day>=? AND day<=?"
            " AND project_id IN (" + ",".join("?" for _ in ids) + ")",
            [days[0], days[-1], *ids]).fetchall()
        for row in rows:
            try:
                refs = json.loads(row["source_refs"] or "[]")
            except (TypeError, ValueError, RecursionError):
                refs = []
            marks.setdefault(row["project_id"], {}).setdefault(row["day"], []).append(
                {"kind": row["kind"], "label": KIND_LABELS.get(row["kind"], row["kind"]),
                 "count": row["count"], "refs": refs})
    items = []
    for patient in patients:
        cells = []
        by_day = marks.get(patient["project_id"], {})
        for day in days:
            cells.append({"date": day, "marks": by_day.get(day, []),
                          "state": "incomplete" if patient["fetch_state"] != "complete" else "complete"})
        items.append({"project_id": patient["project_id"], "patient_name": patient["patient_name"],
                      "is_archived": bool(patient["is_archived"]), "fetch_state": patient["fetch_state"],
                      "fetch_reason": patient["fetch_reason"], "days": cells})
    return {"snapshot": view.meta, "days": days, "items": items, "computed": table_exists(view.db, "patient_day_marks")}

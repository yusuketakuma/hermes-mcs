"""患者×直近7日の変化ボードを、派生済みの印だけから読む。"""
import json
import time
from datetime import datetime, timedelta, timezone

from snapshot_access import table_exists

JST = timezone(timedelta(hours=9))
KIND_LABELS = {"mention": "宛", "signal": "シ", "urgent": "緊", "task": "依", "rx_period": "薬",
               "rx_change": "薬", "admission": "入", "discharge": "退", "transfer": "移", "fall": "倒",
               "own_unreacted": "返", "notify_review": "通", "visit": "訪"}
# Each mark carries at most this many jump targets; ``ref_count`` keeps the full number.
MAX_REFS = 20


def _mark(kind, count, refs):
    return {"kind": kind, "label": KIND_LABELS.get(kind, kind), "count": count,
            "refs": refs[:MAX_REFS], "ref_count": len(refs)}


def board(view, allowed, *, homecare_db=None, now=None):
    """Rows for every patient in scope, seven JST day cells, no post bodies or counts of posts.

    ``state`` is ``incomplete`` whenever the patient's fetch is incomplete, so an empty cell can
    never be read as proof that nothing changed there.
    """
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now, JST).date()
    days = [(today - timedelta(days=offset)).isoformat() for offset in range(6, -1, -1)]
    params = []
    sql = """SELECT project_id,patient_name,fetch_state,fetch_reason,COALESCE(is_archived,0) AS is_archived,
                    coverage_ts
             FROM patients WHERE 1=1"""
    if allowed is not None:
        import scope_temp
        sql += " AND project_id IN (SELECT project_id FROM " + scope_temp.project_table(view.db, sorted(allowed)) + ")"
    patients = [dict(row) for row in view.db.execute(sql + " ORDER BY patient_name,project_id", params)]
    marks = {}
    open_counts = {}
    marks_computed = table_exists(view.db, "patient_day_marks")
    if patients and table_exists(view.db, "followup_items"):
        ids = [row["project_id"] for row in patients]
        rows = view.db.execute(
            "SELECT project_id,kind,count(*) AS count FROM followup_items WHERE closed_at IS NULL"
            " AND project_id IN (" + ",".join("?" for _ in ids) + ") GROUP BY project_id,kind",
            ids).fetchall()
        for row in rows:
            open_counts.setdefault(row["project_id"], {})[row["kind"]] = row["count"]
    if patients and marks_computed:
        ids = [row["project_id"] for row in patients]
        rows = view.db.execute(
            "SELECT project_id,day,kind,count,source_refs FROM patient_day_marks WHERE day>=? AND day<=?"
            " AND project_id IN (" + ",".join("?" for _ in ids) + ")",
            [days[0], days[-1], *ids]).fetchall()
        for row in rows:
            if row["kind"] == "post":
                continue  # stored for longer clinical review; this board never turns into a post counter
            try:
                refs = json.loads(row["source_refs"] or "[]")
            except (TypeError, ValueError, RecursionError):
                refs = []
            if not isinstance(refs, list):
                refs = []
            marks.setdefault(row["project_id"], {}).setdefault(row["day"], []).append(
                _mark(row["kind"], row["count"], refs))
    if homecare_db is not None and patients:
        import homecare_links
        links = {}
        for row in homecare_links.current_rows(homecare_db):
            links.setdefault(row["patient_id"], set()).add(row["project_id"])
        rows = homecare_db.execute(
            """SELECT patient_id,visit_date,visit_id FROM visits
               WHERE visit_date BETWEEN ? AND ? AND status='planned'""", (days[0], days[-1])).fetchall()
        patient_ids = {patient["project_id"] for patient in patients}
        for row in rows:
            for project_id in links.get(row["patient_id"], set()) & patient_ids:
                marks.setdefault(project_id, {}).setdefault(row["visit_date"], []).append(
                    _mark("visit", 1, [{"visit_id": row["visit_id"]}]))
        # the next planned visit may lie beyond the seven-day window, so it is read on its own
        next_visits = {}
        for row in homecare_db.execute(
                """SELECT patient_id,MIN(visit_date) AS visit_date FROM visits
                   WHERE visit_date>=? AND status='planned' GROUP BY patient_id""", (today.isoformat(),)):
            for project_id in links.get(row["patient_id"], set()) & patient_ids:
                next_visits[project_id] = min(row["visit_date"], next_visits.get(project_id, row["visit_date"]))
    else:
        next_visits = {}

    def status_for(project_id):
        parts = []
        counts = open_counts.get(project_id, {})
        for kind, label in (("urgent", "緊急"), ("task", "作業"), ("mention", "宛先確認"),
                            ("own_unreacted", "返答待ち"), ("rx_period", "処方期限"),
                            ("signal", "シグナル"), ("notify_review", "通知確認")):
            count = counts.get(kind, 0)
            if count:
                parts.append(f"{label}{count}")
        visit = next_visits.get(project_id)
        if visit:
            month, day = int(visit[5:7]), int(visit[8:10])
            parts.append(f"次回訪問 {month}/{day}")
        return "・".join(parts)

    items = []
    for patient in patients:
        cells = []
        by_day = marks.get(patient["project_id"], {})
        verified_until = patient["coverage_ts"] or 0
        for day in days:
            day_end = (datetime.fromisoformat(day).replace(tzinfo=JST) + timedelta(days=1)).timestamp()
            if patient["fetch_state"] != "complete":
                state = "incomplete"
            elif day == today.isoformat():
                state = "open"
            elif day_end <= verified_until:
                state = "complete"
            else:
                state = "unverified"
            cells.append({"date": day, "marks": by_day.get(day, []), "state": state})
        items.append({"project_id": patient["project_id"], "patient_name": patient["patient_name"],
                      "is_archived": bool(patient["is_archived"]), "fetch_state": patient["fetch_state"],
                      "fetch_reason": patient["fetch_reason"], "status": status_for(patient["project_id"]),
                      "days": cells})
    return {"snapshot": view.meta, "days": days, "items": items, "computed": marks_computed}

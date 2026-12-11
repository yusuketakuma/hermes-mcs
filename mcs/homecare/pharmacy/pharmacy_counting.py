"""訪問の回数を種類ごとに数える読取り。#646・#441・#442 が共有する1つの関数。種類は算定の可否を決めない。"""
from __future__ import annotations


def month_counts(db, module_decl, patient_id, year_month):
    """Done visits of one patient in one month, counted per kind; kinds never merge into each other.

    The module's declaration says which kinds belong to the monthly or weekly counting, and those group
    totals come next to the per-kind counts. Counts are facts about the ledger, not a billing decision."""
    if type(patient_id) is not int or not isinstance(year_month, str) or len(year_month) != 7:
        raise ValueError("invalid_fields")
    kinds = tuple(module_decl.visit_kinds)
    counts = {kind: 0 for kind in kinds}
    start, end = f"{year_month}-01", f"{year_month}-32"
    for row in db.execute(
            "SELECT kind, COUNT(*) AS n FROM visits WHERE patient_id=? AND status='done' "
            "AND visit_date>=? AND visit_date<? GROUP BY kind", (patient_id, start, end)):
        if row["kind"] in counts:
            counts[row["kind"]] = row["n"]
    groups = {}
    for group, members in (module_decl.visit_counting or {}).items():
        groups[group] = sum(counts.get(kind, 0) for kind in members)
    return {"patient_id": patient_id, "month": year_month, "per_kind": {k: v for k, v in counts.items() if v},
            "groups": groups}


def staff_week_counts(db, module_decl, week_start):
    """Done visits per staff member in the 7 days from ``week_start``, in the module's weekly counting kinds.

    The weekly-40 check counts what happened per pharmacist; this is a reference tally for the
    confirmation display, never a billing decision (#441 一次情報の正本).
    """
    import datetime
    start = datetime.date.fromisoformat(week_start)
    end = (start + datetime.timedelta(days=7)).isoformat()
    start = start.isoformat()
    weekly_kinds = set()
    for group, members in (module_decl.visit_counting or {}).items():
        if "weekly" in group or "monthly" in group:
            weekly_kinds.update(members)
    rows = db.execute(
        "SELECT staff_id, COUNT(*) AS n FROM visits WHERE status='done' AND visit_date>=? AND visit_date<? "
        "AND kind IN (%s) GROUP BY staff_id" % ",".join("?" * len(weekly_kinds)) if weekly_kinds else
        "SELECT staff_id, 0 AS n WHERE 0",
        (start, end, *sorted(weekly_kinds)) if weekly_kinds else ()).fetchall()
    return {"week_start": start, "per_staff": {row["staff_id"]: row["n"] for row in rows}, "limit": 40}

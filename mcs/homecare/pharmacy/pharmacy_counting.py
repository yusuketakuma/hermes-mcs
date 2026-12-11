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

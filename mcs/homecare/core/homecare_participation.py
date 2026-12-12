"""Read-only lists of home-care patients whose MCS participation is missing or narrow."""
from __future__ import annotations

import homecare_links as links
import homecare_visits as visits


def measured_project_ids(db):
    """Own-room MCS projects whose metadata the participation read needs."""
    return sorted({row["project_id"] for row in links.current_rows(db)
                   if row["kind"] == "patient_room" and type(row["project_id"]) is int})


def participation(db, mcs_rows, *, today):
    """Patients without an MCS link and linked patients whose recent posts have one recorded profession.

    Only metadata is read. A shared facility group room cannot attribute posts to one resident,
    so it is counted as unmeasurable rather than treated as that resident's participation."""
    mcs_rows = list(mcs_rows)
    activities = {row["project_id"]: row for row in mcs_rows if type(row.get("project_id")) is int}
    upcoming = visits.next_planned(db, today)
    patients = [dict(row) for row in db.execute(
        "SELECT patient_id,name,kana FROM patients WHERE status='active' ORDER BY kana,name,patient_id")]
    current = {row["patient_id"]: row for row in links.current_rows(db)}

    unlinked = []
    for patient in patients:
        if patient["patient_id"] not in current:
            unlinked.append({**patient, "next_visit": upcoming.get(patient["patient_id"])})
    unlinked.sort(key=lambda row: (
        row["next_visit"] is None,
        (row["next_visit"] or {}).get("visit_date") or "9999-12-31",
        (row["next_visit"] or {}).get("start_time") or "99:99",
        row["kana"], row["name"], row["patient_id"]))

    narrow = []
    measured = set()
    unmeasured = {"out_of_scope": 0, "incomplete": 0, "no_posts": 0,
                  "profession_unknown": 0, "shared_room": 0}
    for patient in patients:
        link = current.get(patient["patient_id"])
        if link is None:
            continue
        project_id = link["project_id"]
        if link["kind"] != "patient_room":
            unmeasured["shared_room"] += 1
            continue
        activity = activities.get(project_id)
        if activity is None:
            unmeasured["out_of_scope"] += 1
            continue
        measured.add(project_id)
        if activity.get("fetch_state") != "complete" or activity.get("history_floor") != -1:
            unmeasured["incomplete"] += 1
            continue
        posts = activity.get("posts") if type(activity.get("posts")) is int else 0
        professions = sorted(profession for profession in activity.get("professions") or []
                             if isinstance(profession, str) and profession)
        if posts == 0:
            unmeasured["no_posts"] += 1
        elif not professions:
            unmeasured["profession_unknown"] += 1
        elif len(professions) == 1:
            narrow.append({**patient, "project_id": project_id, "profession": professions[0],
                           "posts": posts, "window_days": activity.get("window_days")})
    return {"unlinked": unlinked, "narrow": narrow, "unmeasured": unmeasured,
            "projects": sorted(measured),
            "window_days": next((row.get("window_days") for row in mcs_rows
                                 if type(row.get("window_days")) is int), 30)}

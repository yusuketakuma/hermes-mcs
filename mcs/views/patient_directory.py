"""MCSの部屋と在宅台帳の患者を、人ごとに1行へ射影する。"""
import homecare_links
import local_chat_view


def people(view, allowed, hc, *, query=""):
    """Unified patient rows without joining the two databases.

    ``hc`` is a read-only home-care ledger connection. Rows carry no contact or clinical details;
    a linked MCS room outside the launch scope keeps the person visible but is not exposed as a room.
    """
    if not isinstance(query, str) or len(query) > 200:
        raise ValueError("bad_query")
    rooms = local_chat_view.patient_names(view, allowed)
    rooms_by_id = {row["project_id"]: row for row in rooms}
    links = homecare_links.current_rows(hc)
    by_patient = {row["patient_id"]: row for row in links}
    patients = [dict(row) for row in hc.execute(
        "SELECT patient_id,name,kana,status FROM patients ORDER BY name,patient_id")]
    rows = []
    used_projects = set()
    for patient in patients:
        link = by_patient.get(patient["patient_id"])
        project_id = link["project_id"] if link is not None else None
        room = rooms_by_id.get(project_id) if project_id is not None else None
        if room is not None:
            used_projects.add(project_id)
        # a link to a room outside the scope says only that one exists, never which room or how
        rows.append({"key": f"hc:{patient['patient_id']}", "patient_id": patient["patient_id"],
                     "project_id": project_id if room is not None else None,
                     "linked_project_id": project_id if room is not None else None,
                     "link_kind": link["kind"] if room is not None else None,
                     "name": patient["name"], "kana": patient["kana"], "status": patient["status"],
                     "ledger": True, "mcs": room is not None,
                     "mcs_state": "in_scope" if room is not None else ("out_of_scope" if project_id is not None else "missing"),
                     "fetch_state": room.get("fetch_state") if room is not None else None})
    for room in rooms:
        if room["project_id"] in used_projects:
            continue
        rows.append({"key": f"mcs:{room['project_id']}", "patient_id": None,
                     "project_id": room["project_id"], "linked_project_id": None, "link_kind": None,
                     "name": room["patient_name"] or f"患者ID {room['project_id']}", "kana": "", "status": None,
                     "ledger": False, "mcs": True, "mcs_state": "in_scope",
                     "fetch_state": room.get("fetch_state")})
    folded = query.strip().lower()
    if folded:
        rows = [row for row in rows if folded in row["name"].lower() or folded in (row["kana"] or "").lower()]
    rows.sort(key=lambda row: (row["name"], row["patient_id"] or 0, row["project_id"] or 0))
    return {"snapshot": view.meta, "items": rows,
            "counts": {"total": len(rows), "both": sum(row["ledger"] and row["mcs"] for row in rows),
                       "ledger_only": sum(row["ledger"] and not row["mcs"] for row in rows),
                       "mcs_only": sum(not row["ledger"] and row["mcs"] for row in rows)}}

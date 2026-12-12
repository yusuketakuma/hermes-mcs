"""Read-side projection from confirmed MCS links to the residents and facility places they mean.

The projection is for immediate display only."""
from __future__ import annotations

from homecare_absences import active_on
from homecare_facilities import RESIDENT_ON
from homecare_links import current_rows


def projects(db, project_ids, *, on_date):
    """``{project_id: {"kind", "residents"}}`` for the requested MCS rooms, with names for display now.

    ``on_date`` is the calendar day whose residency and absence are meant; no row is invented for an unlinked
    room. The result is drawn at once and never stored, so the MCS side keeps no copy of ledger data.
    """
    if db is None:
        return {}
    wanted = {int(project) for project in project_ids if type(project) is int or str(project).isdigit()}
    rows = [row for row in current_rows(db) if row["project_id"] in wanted] if wanted else []
    patient_ids = sorted({row["patient_id"] for row in rows})
    if not patient_ids:
        return {}
    marks = ",".join("?" for _ in patient_ids)
    patients = {row["patient_id"]: row["name"] for row in db.execute(
        f"SELECT patient_id,name FROM patients WHERE patient_id IN ({marks})", patient_ids)}
    residencies = {row["patient_id"]: dict(row) for row in db.execute(
        f"""SELECT r.patient_id,f.name AS facility_name,u.name AS unit_name,r.room_label
            FROM patient_residencies r JOIN facilities f ON f.facility_id=r.facility_id
            LEFT JOIN facility_units u ON u.unit_id=r.unit_id AND u.facility_id=r.facility_id
            WHERE r.patient_id IN ({marks}) AND {RESIDENT_ON}""", [*patient_ids, on_date, on_date])}
    absences = active_on(db, on_date, patient_ids)
    grouped = {}
    for row in rows:
        patient_id = row["patient_id"]
        place = residencies.get(patient_id, {})
        resident = {"patient_id": patient_id, "name": patients.get(patient_id),
                    "facility_name": place.get("facility_name"), "unit_name": place.get("unit_name"),
                    "room_label": place.get("room_label") or "",
                    "absence_kind": (absences.get(patient_id) or {}).get("kind")}
        project = grouped.setdefault(row["project_id"], {"kind": row["kind"], "residents": []})
        project["residents"].append(resident)
    for project in grouped.values():
        project["residents"].sort(key=lambda row: row["patient_id"])
    return grouped

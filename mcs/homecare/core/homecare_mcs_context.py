"""Read-side projection from confirmed MCS links to the residents and facility places they mean."""
from __future__ import annotations

from homecare_links import current_rows


def projects(db, project_ids, *, on_date):
    """``{project_id: {"kind", "residents"}}`` for the requested MCS rooms.

    A resident carries names for immediate display plus the ids a record may store. ``on_date`` is
    the calendar day whose residency and absence are meant; no row is invented for an unlinked room.
    """
    if db is None:
        return {}
    wanted = {int(project) for project in project_ids if type(project) is int or str(project).isdigit()}
    if not wanted:
        return {}
    rows = [row for row in current_rows(db) if row["project_id"] in wanted]
    patient_ids = sorted({row["patient_id"] for row in rows})
    if not patient_ids:
        return {}
    marks = ",".join("?" for _ in patient_ids)
    patients = {row["patient_id"]: row["name"] for row in db.execute(
        f"SELECT patient_id,name FROM patients WHERE patient_id IN ({marks})", patient_ids)}
    residencies = {row["patient_id"]: dict(row) for row in db.execute(
        f"""SELECT r.patient_id,r.facility_id,f.name AS facility_name,r.unit_id,u.name AS unit_name,r.room_label
            FROM patient_residencies r JOIN facilities f ON f.facility_id=r.facility_id
            LEFT JOIN facility_units u ON u.unit_id=r.unit_id AND u.facility_id=r.facility_id
            WHERE r.patient_id IN ({marks}) AND r.started_on<=? AND (r.ended_on IS NULL OR r.ended_on>=?)""",
        [*patient_ids, on_date, on_date])}
    absences = {row["patient_id"]: row["kind"] for row in db.execute(
        f"""SELECT patient_id,kind FROM patient_absences
            WHERE patient_id IN ({marks}) AND started_on<=? AND (ended_on IS NULL OR ended_on>=?)
            ORDER BY absence_id""", [*patient_ids, on_date, on_date])}
    grouped = {}
    for row in rows:
        patient_id = row["patient_id"]
        place = residencies.get(patient_id, {})
        resident = {"patient_id": patient_id, "name": patients.get(patient_id),
                    "facility_id": place.get("facility_id"), "facility_name": place.get("facility_name"),
                    "unit_id": place.get("unit_id"), "unit_name": place.get("unit_name"),
                    "room_label": place.get("room_label") or "", "absence_kind": absences.get(patient_id)}
        project = grouped.setdefault(row["project_id"], {"kind": row["kind"], "residents": []})
        project["residents"].append(resident)
    for project in grouped.values():
        project["residents"].sort(key=lambda row: row["patient_id"])
    return grouped


def stored(project):
    """The ids and stable room labels of one projection, without names, for a frozen summary record."""
    return {"kind": project["kind"], "residents": [
        {key: resident[key] for key in ("patient_id", "facility_id", "unit_id", "room_label", "absence_kind")}
        for resident in project["residents"]]}


def resolve(db, project):
    """Resolve the patient, facility and unit ids stored in a record to their current display names."""
    if db is None or not isinstance(project, dict):
        return project
    patients = {resident.get("patient_id") for resident in project.get("residents", [])}
    facilities = {resident.get("facility_id") for resident in project.get("residents", [])}
    units = {resident.get("unit_id") for resident in project.get("residents", [])}
    patients.discard(None)
    facilities.discard(None)
    units.discard(None)

    def names(table, column, ids):
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        return {row[column]: row["name"] for row in db.execute(
            f"SELECT {column},name FROM {table} WHERE {column} IN ({marks})", sorted(ids))}

    patient_names = names("patients", "patient_id", patients)
    facility_names = names("facilities", "facility_id", facilities)
    unit_names = names("facility_units", "unit_id", units)
    return {**project, "residents": [
        {**resident, "name": patient_names.get(resident.get("patient_id")),
         "facility_name": facility_names.get(resident.get("facility_id")),
         "unit_name": unit_names.get(resident.get("unit_id"))}
        for resident in project.get("residents", [])]}

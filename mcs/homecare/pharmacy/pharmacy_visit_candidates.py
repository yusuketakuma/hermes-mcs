"""届いた処方から、次の訪問・配達の予定の候補を規則で出す（#690）。

決まった規則だけ: 服用が始まる日までに、担当の薬剤師の空き（#694 の読取り）がある最初の日。
患者の都合・入院は外す。推論は使わない。採用は人が確かめてから行う。"""
import datetime

import homecare_schedule as schedule


def candidates(db, registry, prescription_id, *, days=7, minutes=60):
    """Date candidates for the next visit or delivery after a prescription arrived.

    Rule: the visit should happen before the dosing starts (or within the first days of it),
    in a free window of a pharmacist of the patient's care team. Without a computable start,
    the candidate window opens the day after the issue."""
    row = db.execute("SELECT * FROM pharmacy_prescriptions WHERE prescription_id=?", (prescription_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    patient_id = row["patient_id"]
    lines = db.execute(
        "SELECT started_on,days FROM pharmacy_prescription_lines WHERE prescription_id=? ORDER BY position",
        (prescription_id,)).fetchall()
    starts = [line["started_on"] for line in lines if line["started_on"]]
    first_day = min(starts) if starts else (
        datetime.date.fromisoformat(row["issued_on"]) + datetime.timedelta(days=1)).isoformat()
    # 担当の薬剤師（ケアチーム）の空きを調べる。担当がいなければ全員から。
    team = [r[0] for r in db.execute(
        "SELECT staff_id FROM care_team WHERE patient_id=? AND role LIKE '%pharmacist%' AND ended_at IS NULL",
        (patient_id,))]
    open_day = (datetime.date.fromisoformat(row["issued_on"]) + datetime.timedelta(days=1)).isoformat()
    until = min(first_day, (datetime.date.fromisoformat(open_day) + datetime.timedelta(days=days)).isoformat())
    absence = db.execute(
        "SELECT 1 FROM patient_absences WHERE patient_id=? AND started_on<=? AND coalesce(ended_on,'9999-12-31')>=?",
        (patient_id, until, open_day)).fetchone()
    # Only staff qualified for a pharmacist's visit are offered, team or not.
    slots = schedule.free_slots(db, registry, open_day, minutes, kind="pharmacy.home_visit",
                                staff_ids=set(team) if team else None,
                                horizon_days=(datetime.date.fromisoformat(until)
                                              - datetime.date.fromisoformat(open_day)).days + 1)
    out = []
    for staff_id, windows in sorted(slots["staff"].items()):
        for window in windows:
            if window["date"] <= first_day:
                out.append({"date": window["date"], "start": window["start"], "staff_id": staff_id})
                break
        if out:
            break
    return {"prescription_id": prescription_id, "patient_id": patient_id, "first_dosing_day": first_day,
            "candidates": out[:3], "patient_absent": bool(absence),
            "note": "規則の候補。採用は人が確かめる"}

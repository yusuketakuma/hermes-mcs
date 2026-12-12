"""緊急の訪問の人員の提案（#665）。空きと今日の負担から候補を並べる読取り。判断は人が行う。"""
import datetime

import homecare_schedule as schedule
import homecare_visits as visits


def staffing(db, registry, day, minutes=60):
    """Active staff who can take an urgent visit on ``day``, earliest free window first.

    The proposal is a read only — it does not order anyone and records nothing. Load is the count
    of that member's visits on the day; the pharmacy module's weekly tally stays the check of #646."""
    windows = schedule.free_slots(db, registry, day, minutes)["staff"]
    proposals = []
    for staff_id, days in windows.items():
        if not days:
            continue
        first_window = days[0]
        count = db.execute(
            "SELECT COUNT(*) AS c FROM visits WHERE staff_id=? AND visit_date=? AND status NOT IN ('cancelled','voided')",
            (staff_id, day)).fetchone()["c"]
        name_row = db.execute("SELECT name FROM staff WHERE staff_id=?", (staff_id,)).fetchone()
        proposals.append({
            "staff_id": staff_id,
            "name": name_row["name"] if name_row else "",
            "free_from": first_window["start"],
            "free_until": first_window["end"],
            "date": first_window.get("date", day),
            "visits_that_day": count,
        })
    proposals.sort(key=lambda p: (p["date"], p["free_from"] or "99:99", p["visits_that_day"]))
    return {"day": day, "minutes": minutes, "proposals": proposals,
            "generated_at": datetime.datetime.now(visits.SITE_TIME).isoformat(timespec="seconds")}

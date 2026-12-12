"""月の訪問の実績を確かめる読取り: 予定と実施の突合・個人宅と施設の別・一覧と集計（#661）。

個人宅と施設の区分は一次資料の確かめが決まるまで台帳の施設の結びつき（#562）による「台帳の区分」。
点数の計算と算定の可否の判定はしない。確かめ終えた月に印を付け、あとから変わった訪問を出す。"""
import datetime
import hashlib
import re
import time

import homecare_records as records
import homecare_store as store
import homecare_visits as visits

_FINGERPRINT = re.compile(r"[0-9a-f]{24}")


def review(db, registry, year_month):
    """One month's visits: per-patient rows, anomalies first, the tallies, and home/facility split.

    All fact, no billing judgment."""
    start, end = records.month_bounds(year_month)
    rows = [dict(row) for row in db.execute(
        "SELECT v.*,p.name AS patient_name,s.name AS staff_name FROM visits v "
        "JOIN patients p USING(patient_id) LEFT JOIN staff s ON s.staff_id=v.staff_id "
        "WHERE v.visit_date>=? AND v.visit_date<=? ORDER BY v.visit_date,v.start_time IS NULL,v.start_time",
        (start, end))]
    today = visits.site_today()

    anomalies = []
    for row in rows:
        if row["status"] == "planned" and row["visit_date"] < today:
            anomalies.append({"code": "still_planned", "visit_id": row["visit_id"], "date": row["visit_date"],
                              "patient_id": row["patient_id"]})
        if row["status"] == "planned" and row["staff_id"] is None:
            anomalies.append({"code": "unassigned", "visit_id": row["visit_id"], "date": row["visit_date"],
                              "patient_id": row["patient_id"]})
    seen = {}
    for row in rows:
        key = (row["patient_id"], row["visit_date"], row["kind"])
        if key in seen and row["status"] != "cancelled":
            anomalies.append({"code": "same_day_overlap", "visit_id": row["visit_id"], "date": row["visit_date"],
                              "patient_id": row["patient_id"]})
        seen[key] = row

    patients = {}
    for row in rows:
        entry = patients.setdefault(row["patient_id"], {"patient_id": row["patient_id"], "name": row["patient_name"],
                                                        "planned": 0, "done": 0, "cancelled": 0, "visits": []})
        entry[row["status"]] += 1
        entry["visits"].append({"visit_id": row["visit_id"], "date": row["visit_date"], "status": row["status"],
                                "kind": registry.visit_kinds.get(row["kind"], row["kind"]),
                                "staff": row["staff_name"] or "未定"})

    by_staff, by_week, by_kind = {}, {}, {}
    for row in rows:
        if row["status"] != "done":
            continue
        by_staff[row["staff_name"] or "未定"] = by_staff.get(row["staff_name"] or "未定", 0) + 1
        day = datetime.date.fromisoformat(row["visit_date"])
        week = (day - datetime.timedelta(days=day.weekday())).isoformat()
        by_week[week] = by_week.get(week, 0) + 1
        kind_label = registry.visit_kinds.get(row["kind"], row["kind"])
        by_kind[kind_label] = by_kind.get(kind_label, 0) + 1

    # 個人宅と施設の別は台帳の施設の結びつきによる「台帳の区分」(#559 の確かめまで)
    stays = {}
    for stay in db.execute("SELECT patient_id,started_on,coalesce(ended_on,'9999-12-31') AS ended_on "
                           "FROM patient_residencies WHERE started_on<=? AND coalesce(ended_on,'9999-12-31')>=?",
                           (end, start)):
        stays.setdefault(stay["patient_id"], []).append((stay["started_on"], stay["ended_on"]))
    home, facility = 0, 0
    for row in rows:
        if row["status"] != "done":
            continue
        if any(first <= row["visit_date"] <= last for first, last in stays.get(row["patient_id"], ())):
            facility += 1
        else:
            home += 1

    fingerprint = hashlib.sha256(
        ";;".join(f"{row['visit_id']}|{row['status']}|{row['version']}" for row in rows).encode()).hexdigest()[:24]
    mark = db.execute("SELECT hash,created_at FROM monthly_review_marks WHERE month=?", (year_month,)).fetchone()
    return {"month": year_month, "patients": sorted(patients.values(), key=lambda entry: entry["name"]),
            "anomalies": anomalies, "tallies": {"by_staff": by_staff, "by_week": by_week, "by_kind": by_kind},
            "ledger_split": {"home": home, "facility": facility, "note": "台帳の区分"},
            "hash": fingerprint,
            "reviewed": bool(mark and mark["hash"] == fingerprint),
            "changed_since_review": bool(mark and mark["hash"] != fingerprint)}


def mark_reviewed(db, year_month, fingerprint, *, actor):
    """Mark the month as reviewed at the fingerprint the reviewer saw."""
    records.require_actor(db, actor)
    bad = [field for field, ok in (("month", records.calendar_month(year_month)),
                                   ("hash", isinstance(fingerprint, str) and _FINGERPRINT.fullmatch(fingerprint)))
           if not ok]
    if bad:
        raise records.InvalidFields(bad)
    db.execute(
        "INSERT INTO monthly_review_marks(month,hash,actor,created_at) VALUES(?,?,?,?) "
        "ON CONFLICT(month) DO UPDATE SET hash=excluded.hash,actor=excluded.actor,created_at=excluded.created_at",
        (year_month, fingerprint, actor, time.time()))
    store.audit(db, actor, "monthly.review", 0, None, {"month": year_month})

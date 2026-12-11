"""渡す相手ごとの予定表: 患者・家族向けと施設向け（#660）。

載せる項目は相手ごとの組として固定し、薬の名前・病名・他の事業所の情報は入れない。出したときに
相手・期間・行の要約（訪問の ID・日・時間帯・取消の別のハッシュ。氏名は入れない）を台帳に残し、
最後に出した要約と今の予定が食い違う相手を「前に出した予定表と違う」として出す。
刷っただけでは渡したことにならないので、渡した事実の記録は #707 が扱う。"""
import datetime
import hashlib

import homecare_settings
from homecare_store import transaction

FIELDS = {
    # 患者・家族向け: 日・時間帯・種類・来る職員（設定）。大きな字の出し方は画面の側。
    "patient": ("date", "time_band", "kind", "staff"),
    # 施設向け: 入居者・日・時間帯・種類。訪問の日にその施設に入居している入居者だけ。
    "facility": ("resident", "date", "time_band", "kind"),
    "organization": ("resident", "date", "time_band", "kind"),
}


def _band(start_time):
    if not start_time:
        return "時間未定"
    hour = int(start_time.split(":")[0])
    if hour < 12:
        return "午前"
    if hour < 18:
        return "午後"
    return "夕方以降"


def _month_bounds(year_month):
    first = datetime.date.fromisoformat(f"{year_month}-01")
    last = (datetime.date(first.year + (first.month == 12), first.month % 12 + 1, 1)
            - datetime.timedelta(days=1))
    return first.isoformat(), last.isoformat()


def _rows_for_patient(db, registry, patient_id, year_month):
    start, end = _month_bounds(year_month)
    show_staff = bool(homecare_settings.value(db, registry, "core.schedule.show_staff_names")) \
        if registry else True
    rows = []
    for row in db.execute(
            "SELECT v.visit_id,v.visit_date,v.start_time,v.kind,v.status,s.name AS staff_name FROM visits v "
            "LEFT JOIN staff s ON s.staff_id=v.staff_id WHERE v.patient_id=? AND v.visit_date>=? AND v.visit_date<=? "
            "ORDER BY v.visit_date,v.start_time IS NULL,v.start_time", (patient_id, start, end)):
        rows.append({"visit_id": row["visit_id"], "date": row["visit_date"],
                     "time_band": _band(row["start_time"]) if row["status"] != "cancelled" else "取消",
                     "kind": registry.visit_kinds.get(row["kind"], row["kind"]),
                     "staff": row["staff_name"] or "未定" if show_staff else "",
                     "cancelled": row["status"] == "cancelled", "start_time": row["start_time"] or ""})
    return rows


def _rows_for_facility(db, registry, facility_id, year_month):
    start, end = _month_bounds(year_month)
    rows = []
    # 訪問の日にその施設に入居している入居者だけ（#562 の入居の読取り）。他の施設の入居者は載らない。
    for row in db.execute(
            "SELECT v.visit_id,v.visit_date,v.start_time,v.kind,v.status,p.name AS resident_name,p.patient_id "
            "FROM visits v JOIN patients p USING(patient_id) "
            "JOIN patient_residencies r ON r.patient_id=v.patient_id AND r.facility_id=? "
            "AND r.started_on<=v.visit_date AND coalesce(r.ended_on,'9999-12-31')>=v.visit_date "
            "WHERE v.visit_date>=? AND v.visit_date<=? "
            "ORDER BY p.name,v.visit_date,v.start_time IS NULL,v.start_time", (facility_id, start, end)):
        rows.append({"visit_id": row["visit_id"], "resident": row["resident_name"], "date": row["visit_date"],
                     "time_band": _band(row["start_time"]) if row["status"] != "cancelled" else "取消",
                     "kind": registry.visit_kinds.get(row["kind"], row["kind"]),
                     "cancelled": row["status"] == "cancelled", "start_time": row["start_time"] or ""})
    return rows


def _hash(rows):
    """A summary of the rows: visit id, day, time band, cancelled — never a name."""
    parts = sorted(f"{row['visit_id']}|{row['date']}|{row['time_band']}|{int(row['cancelled'])}" for row in rows)
    return hashlib.sha256(";;".join(parts).encode()).hexdigest()[:24]


def _rows_for_organization(db, registry, organization_id, year_month):
    """The visits of patients with a current relation to the organization; ended relations are not listed."""
    start, end = _month_bounds(year_month)
    rows = []
    for row in db.execute(
            "SELECT v.visit_id,v.visit_date,v.start_time,v.kind,v.status,p.name AS patient_name "
            "FROM visits v JOIN patients p USING(patient_id) "
            "JOIN patient_organizations l ON l.patient_id=v.patient_id AND l.organization_id=? AND l.ended_on IS NULL "
            "WHERE v.visit_date>=? AND v.visit_date<=? "
            "ORDER BY p.name,v.visit_date,v.start_time IS NULL,v.start_time", (organization_id, start, end)):
        rows.append({"visit_id": row["visit_id"], "resident": row["patient_name"], "date": row["visit_date"],
                     "time_band": _band(row["start_time"]) if row["status"] != "cancelled" else "取消",
                     "kind": registry.visit_kinds.get(row["kind"], row["kind"]),
                     "cancelled": row["status"] == "cancelled", "start_time": row["start_time"] or ""})
    return rows


def rows(db, registry, recipient_type, recipient_id, year_month):
    if recipient_type == "patient":
        return _rows_for_patient(db, registry, recipient_id, year_month)
    if recipient_type == "facility":
        return _rows_for_facility(db, registry, recipient_id, year_month)
    if recipient_type == "organization":
        return _rows_for_organization(db, registry, recipient_id, year_month)
    raise ValueError("bad_request")


def issue(db, registry, recipient_type, recipient_id, year_month, *, actor):
    """Build the rows and record the output with the row summary in one transaction."""
    built = rows(db, registry, recipient_type, recipient_id, year_month)
    digest = _hash(built)
    with transaction(db):
        import homecare_outputs as outputs
        import time
        outputs.record_output(db, actor, f"schedule-{recipient_type}",
                              {"recipient": recipient_id, "month": year_month}, "print", recipient_type, len(built))
        output_id = db.execute("SELECT max(output_id) AS n FROM output_events").fetchone()["n"]
        db.execute(
            "INSERT INTO schedule_output_summaries(recipient_type,recipient_id,month,hash,output_id,at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(recipient_type,recipient_id,month) DO UPDATE SET hash=excluded.hash,output_id=excluded.output_id,"
            "at=excluded.at",
            (recipient_type, recipient_id, year_month, digest, output_id, time.time()))
    return {"rows": built, "fields": FIELDS[recipient_type], "month": year_month, "hash": digest}


def stale(db, registry, year_month):
    """Recipients whose current schedule differs from the summary when it was last issued.

    Never says 'not notified': printing is not handing over, and the handover record is #707's."""
    out = []
    for row in db.execute("SELECT * FROM schedule_output_summaries WHERE month=?", (year_month,)):
        current = _hash(rows(db, registry, row["recipient_type"], row["recipient_id"], year_month))
        if current != row["hash"]:
            out.append({"recipient_type": row["recipient_type"], "recipient_id": row["recipient_id"],
                        "month": year_month})
    return out

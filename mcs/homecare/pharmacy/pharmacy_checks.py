"""薬局の予定チェックの規則: 週の回数・月の回数・訪問の間隔（#646 のモジュール側）。

数の根拠は一次資料で確かめるまでの「目安」として出す。間隔の規則は保険の別で分け、
事業所の設定「全員に6日以上あける」が入っているときは保険に関わらず先に当てる（#679 の決定）。
回数の例外の印がある患者は週2回・月8回までで見る。保険が未登録なら規則を当てずにその旨を出す。"""
import datetime

import homecare_settings
import pharmacy_count_exceptions as count_exceptions
import pharmacy_coverages as coverages
import pharmacy_module

LIMIT_WEEK = 40
EXCEPTION_WEEK, EXCEPTION_MONTH = 2, 8


def _days(row):
    return row["visit_date"]


def run(db, registry, start, end):
    """start〜end の薬局の訪問（予定と実施）を週の回数・訪問の間隔で確かめる。戻り値は findings の一覧。

    いずれも目安で、書込みを止めない。core の run() の findings と同じ形で返し、API で連結する。"""
    findings = []
    visits = [dict(row) for row in db.execute(
        "SELECT * FROM visits WHERE visit_date>=? AND visit_date<=? AND status IN ('planned','done') "
        "AND kind LIKE 'pharmacy.%' ORDER BY visit_date,start_time", (start, end))]
    counting_kinds = set()
    for members in (pharmacy_module.MODULE.visit_counting or {}).values():
        counting_kinds.update(members)

    # 職員ごとの週の回数（週40回の目安。月曜始まり）
    by_staff_week = {}
    for row in visits:
        if row["kind"] in counting_kinds and row.get("staff_id") is not None:
            day = datetime.date.fromisoformat(row["visit_date"])
            week = (day - datetime.timedelta(days=day.weekday())).isoformat()
            by_staff_week.setdefault((row["staff_id"], week), []).append(row)
    for (staff_id, week), rows in sorted(by_staff_week.items()):
        if len(rows) > LIMIT_WEEK:
            findings.append({"rule": "pharmacy_weekly_limit", "target_key": f"week:{staff_id}:{week}",
                             "visits": [row["visit_id"] for row in rows],
                             "detail": {"staff_id": staff_id, "week": week, "count": len(rows), "limit": LIMIT_WEEK,
                                        "note": "目安"}})

    # 患者ごとの訪問の間隔: 保険の別で規則を分ける
    six_for_all = bool(homecare_settings.value(db, registry, "pharmacy.spacing.six_days_for_all")) \
        if registry else False
    patients = sorted({row["patient_id"] for row in visits})
    exception_ids = count_exceptions.on_day_of(db, patients, start) if patients else set()
    for patient_id in patients:
        rows = [row for row in visits if row["patient_id"] == patient_id and row["kind"] in counting_kinds]
        rows.sort(key=_days)
        if len(rows) < 2:
            continue
        coverage = coverages.on_day(db, patient_id, start)
        if patient_id in exception_ids:
            rule_name, min_gap, per_week = "exception", 0, EXCEPTION_WEEK
        elif six_for_all:
            rule_name, min_gap, per_week = "six_days", 6, 0
        elif coverage is None:
            findings.append({"rule": "pharmacy_no_coverage", "target_key": f"coverage:{patient_id}",
                             "visits": [row["visit_id"] for row in rows],
                             "detail": {"patient_id": patient_id, "note": "保険の別が未登録"}})
            continue
        elif coverage["kind"] == "medical":
            rule_name, min_gap, per_week = "medical_weekly", 0, 1
        else:
            rule_name, min_gap, per_week = "care_six_days", 6, 0
        bad = []
        for first, second in zip(rows, rows[1:]):
            gap = (datetime.date.fromisoformat(second["visit_date"])
                   - datetime.date.fromisoformat(first["visit_date"])).days
            if min_gap and gap < min_gap:
                bad.append((first, second, gap))
        if per_week:
            by_week = {}
            for row in rows:
                day = datetime.date.fromisoformat(row["visit_date"])
                week = (day - datetime.timedelta(days=day.weekday())).isoformat()
                by_week.setdefault(week, []).append(row)
            for week, week_rows in sorted(by_week.items()):
                if len(week_rows) > per_week:
                    bad.append(tuple(week_rows) + (week,))
        if bad:
            involved = sorted({row["visit_id"] for pair in bad for row in pair if isinstance(row, dict)})
            findings.append({"rule": f"pharmacy_spacing_{rule_name}",
                             "target_key": f"spacing:{patient_id}:{rule_name}",
                             "visits": involved,
                             "detail": {"patient_id": patient_id, "occurrences": len(bad), "note": "目安"}})
    return findings

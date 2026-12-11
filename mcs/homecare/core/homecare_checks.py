"""期間をまとめて確かめる予定チェック: 重なり・入れ忘れ・回数の超過を規則ごとに並べる（#646）。

#441 の警告と同じ読取り（稼働・不在・訪問以外の予定）を使い、1件のときの警告と期間のときの一覧で判定を
2か所に分けない。判定できない予定（時刻の決まっていないもの）は該当なしに入れず、件数を別に出す。
「このままでよい」は規則と対象の指紋つきで記録し、対象が変われば再び出る。"""
import datetime
import hashlib
import re
import time

import homecare_availability as availability
import homecare_records as records
import homecare_schedule as schedule
import homecare_store

_RULE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_TARGET = re.compile(r"[a-z][a-z_-]{0,31}(:[A-Za-z0-9_.-]{1,32}){1,3}")
_PRINT = re.compile(r"([0-9a-f]{16})?")
OVERLAP_MINUTES = 60  # 所要時間は #639 が決めるまでの目安: 同じ時間枠は重なりとみなす幅


def _minutes(text):
    hour, minute = text.split(":")
    return int(hour) * 60 + int(minute)


def _fingerprint(rows):
    parts = []
    for row in rows:
        parts.append("|".join(str(row.get(key)) for key in
                              ("visit_id", "patient_id", "staff_id", "kind", "visit_date", "start_time", "status", "version")))
    return hashlib.sha256(";;".join(sorted(parts)).encode()).hexdigest()[:16]


def _load(db, start, end):
    rows = db.execute(
        "SELECT * FROM visits WHERE visit_date>=? AND visit_date<=? AND status='planned' ORDER BY visit_date,start_time",
        (start, end)).fetchall()
    return [dict(row) for row in rows]


def _dismissed(db):
    return {(row["rule"], row["target_key"]): row["fingerprint"]
            for row in db.execute("SELECT rule,target_key,fingerprint FROM schedule_check_dismissals")}


def _finding(rule, target_key, rows, detail, dismissed, out):
    fingerprint = _fingerprint(rows)
    if dismissed.get((rule, target_key)) == fingerprint:
        return  # 「このままでよい」のあと対象が変わっていない
    out.append({"rule": rule, "target_key": target_key, "fingerprint": fingerprint,
                "visits": [row["visit_id"] for row in rows if row.get("visit_id")], "detail": detail})


def preferences_warnings(db, visit):
    import homecare_preferences
    return homecare_preferences.warnings_for_visit(db, visit)


def run(db, registry, start, end):
    """期間 start〜end（日付の文字列）の予定を規則ごとに確かめる。戻り値は findings・undecidable・未対応の内訳。"""
    visits = _load(db, start, end)
    dismissed = _dismissed(db)
    findings = []
    undecidable = {"no_start_time": sum(1 for row in visits if not row.get("start_time"))}
    timed = [row for row in visits if row.get("start_time")]

    # 同じ職員の時間の重なり（施設の訪問は親ユニットと同じ時刻でも別ユニット同士は重なりにしない: series/rounds の子は対象外）
    by_staff = {}
    for row in timed:
        if row.get("staff_id") is not None:
            by_staff.setdefault(row["staff_id"], []).append(row)
    for staff_id, rows in sorted(by_staff.items()):
        rows.sort(key=lambda row: (row["visit_date"], _minutes(row["start_time"])))
        for first, second in zip(rows, rows[1:]):
            same_day = first["visit_date"] == second["visit_date"]
            close = same_day and abs(_minutes(first["start_time"]) - _minutes(second["start_time"])) < OVERLAP_MINUTES
            same_round = first.get("round_id") and first.get("round_id") == second.get("round_id")
            if close and not same_round:
                key = f"staff:{staff_id}:{first['visit_date']}"
                _finding("staff_time_overlap", key, [first, second],
                         {"staff_id": staff_id, "date": first["visit_date"]}, dismissed, findings)

    # 同じ患者の同じ日の2件（種類の組の扱いは決まるまで: 同じ種類だけを重複とする）
    by_patient_day = {}
    for row in timed:
        by_patient_day.setdefault((row["patient_id"], row["visit_date"]), []).append(row)
    for (patient_id, day), rows in sorted(by_patient_day.items()):
        if len({row["kind"] for row in rows}) < len(rows):
            dup = [row for row in rows if sum(1 for other in rows if other["kind"] == row["kind"]) > 1]
            key = f"patient:{patient_id}:{day}"
            _finding("patient_same_day", key, dup, {"patient_id": patient_id, "date": day}, dismissed, findings)

    # 患者の入院・外泊などに当たる予定
    for row in visits:
        open_absences = db.execute(
            "SELECT * FROM patient_absences WHERE patient_id=? AND started_on<=? AND coalesce(ended_on,'9999-12-31')>=?",
            (row["patient_id"], row["visit_date"], row["visit_date"])).fetchall()
        if open_absences:
            key = f"absence:{row['visit_id']}"
            _finding("during_absence", key, [row],
                     {"patient_id": row["patient_id"], "date": row["visit_date"],
                      "kind": open_absences[0]["kind"]}, dismissed, findings)

    # 職員の不在・訪問以外の予定との重なり、稼働外（#441 と同じ読取り）
    for row in timed:
        conflicts = schedule.visit_conflicts(db, registry, row["staff_id"], row["visit_date"], row["start_time"]) \
            if row.get("staff_id") is not None else []
        if conflicts:
            key = f"event:{row['visit_id']}"
            _finding("staff_event_overlap", key, [row],
                     {"visit_id": row["visit_id"], "events": [c["event_id"] for c in conflicts]}, dismissed, findings)
        for warning in availability.warnings_for_visit(db, row) + preferences_warnings(db, row):
            key = f"availability:{row['visit_id']}:{warning['code']}"
            _finding(f"availability_{warning['code']}", key, [row],
                     {"visit_id": row["visit_id"], **{k: v for k, v in warning.items() if k != "code"}},
                     dismissed, findings)

    # 担当のいない予定
    unassigned = [row for row in visits if row.get("staff_id") is None]
    for row in unassigned:
        key = f"unassigned:{row['visit_id']}"
        _finding("unassigned", key, [row], {"visit_id": row["visit_id"], "date": row["visit_date"]},
                 dismissed, findings)

    # 活動中なのに期間内に予定がない患者（系列に未生成の回がある患者は出さない）
    import homecare_series as series
    horizon = (datetime.date.fromisoformat(end) - datetime.date.fromisoformat(start)).days + 1
    patients = db.execute("SELECT patient_id FROM patients WHERE status='active'").fetchall()
    have_visit = {row["patient_id"] for row in visits}
    for patient in patients:
        patient_id = patient["patient_id"]
        if patient_id in have_visit:
            continue
        pending = False
        for row in series.of_patient(db, patient_id):
            if row.get("stopped_at"):
                continue
            for day in series.expand(row["rule"], row["weekday"], row["start_date"],
                                     row["end_date"] or end, horizon_days=horizon + 62):
                if start <= day <= end:
                    pending = True
                    break
            if pending:
                break
        if not pending:
            key = f"no-visit:{patient_id}"
            _finding("no_visits_in_period", key, [{"visit_id": None, "patient_id": patient_id}],
                     {"patient_id": patient_id}, dismissed, findings)

    return {"start": start, "end": end, "findings": findings, "undecidable": undecidable,
            "dismissed_count": len(dismissed)}


def _clean_target(rule, target_key, fingerprint=""):
    """A finding's rule, target key and fingerprint as ``run`` (or a module's checks) writes them."""
    bad = [field for field, ok in (("rule", isinstance(rule, str) and _RULE.fullmatch(rule)),
                                   ("target_key", isinstance(target_key, str) and _TARGET.fullmatch(target_key)),
                                   # module findings carry no fingerprint yet, so an empty one is kept
                                   ("fingerprint", isinstance(fingerprint, str) and _PRINT.fullmatch(fingerprint)))
           if not ok]
    if bad:
        raise records.InvalidFields(bad)


def _entity(target_key):
    last = target_key.rsplit(":", 1)[-1]
    return int(last) if last.isdigit() else 0


def dismiss(db, rule, target_key, fingerprint, *, note, actor):
    """Record 「このままでよい」 for one finding at the fingerprint the member saw."""
    records.require_actor(db, actor)
    _clean_target(rule, target_key, fingerprint)
    bad = []
    note = records.text_field({"note": note}, bad, "note", 200)
    if bad:
        raise records.InvalidFields(bad)
    db.execute(
        "INSERT INTO schedule_check_dismissals(rule,target_key,fingerprint,note,actor,created_at) VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(rule,target_key) DO UPDATE SET fingerprint=excluded.fingerprint,note=excluded.note,"
        "actor=excluded.actor,created_at=excluded.created_at",
        (rule, target_key, fingerprint, note, actor, time.time()))
    homecare_store.audit(db, actor, "check.dismiss", _entity(target_key), None, {"rule": rule, "target_key": target_key})


def restore(db, rule, target_key, *, actor):
    """Take back a 「このままでよい」 so the finding is listed again."""
    records.require_actor(db, actor)
    _clean_target(rule, target_key)
    if not db.execute("DELETE FROM schedule_check_dismissals WHERE rule=? AND target_key=?",
                      (rule, target_key)).rowcount:
        raise ValueError("not_found")
    homecare_store.audit(db, actor, "check.restore", _entity(target_key), None, {"rule": rule, "target_key": target_key})

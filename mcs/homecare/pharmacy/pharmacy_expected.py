"""次回処方の見込み日と、見込みと実際の差（#624 の読取りと #714）。

見込み日は日数からの計算: 直近の処方（取消されていないもの）の服用の終わりの翌日。
差は過去の見込みと実際の処方日を患者・処方元ごとに数え、中央値を「幅」として添える。
決まった計算だけで行い、推論は使わない。"""
import datetime
import statistics


def _period_end(row):
    started = row["started_on"] or row["issued_on"]
    days = row["days"]
    if not started or type(days) is not int or days < 1:
        return None
    return datetime.date.fromisoformat(started) + datetime.timedelta(days=days - 1)


def expected_next(db, patient_id):
    """The day after the latest non-voided prescription's longest dosing period ends, per patient.

    Lines without a period don't count. No expectation without a computable line."""
    rows = db.execute(
        "SELECT p.issued_on,l.started_on,l.days,l.ended_on FROM pharmacy_prescriptions p "
        "JOIN pharmacy_prescription_lines l USING(prescription_id) "
        "WHERE p.patient_id=? AND p.voided_at IS NULL ORDER BY p.issued_on DESC LIMIT 30",
        (patient_id,)).fetchall()
    if not rows:
        return None
    latest_issued = rows[0]["issued_on"]
    ends = []
    for row in rows:
        if row["issued_on"] != latest_issued:
            break
        if row["ended_on"]:
            ends.append(datetime.date.fromisoformat(row["ended_on"]))
            continue
        end = _period_end(row)
        if end:
            ends.append(end)
    if not ends:
        return None
    return (max(ends) + datetime.timedelta(days=1)).isoformat()


def variance(db, patient_id):
    """The median gap in days between expected and actual prescription dates of the past, per patient.

    Pairs each prescription with the one before it: expectation from the earlier one's lines,
    actual is the later one's issued_on. Needs at least two pairs to say anything."""
    prescriptions = [dict(row) for row in db.execute(
        "SELECT prescription_id,issued_on,prescriber,institution FROM pharmacy_prescriptions "
        "WHERE patient_id=? AND voided_at IS NULL ORDER BY issued_on", (patient_id,))]
    gaps = []
    for previous, current in zip(prescriptions, prescriptions[1:]):
        lines = db.execute(
            "SELECT started_on,days,ended_on FROM pharmacy_prescription_lines WHERE prescription_id=?",
            (previous["prescription_id"],)).fetchall()
        ends = []
        for line in lines:
            line = dict(line, issued_on=previous["issued_on"])
            if line["ended_on"]:
                ends.append(datetime.date.fromisoformat(line["ended_on"]))
            else:
                end = _period_end(line)
                if end:
                    ends.append(end)
        if not ends:
            continue
        expected = max(ends) + datetime.timedelta(days=1)
        actual = datetime.date.fromisoformat(current["issued_on"])
        gaps.append((actual - expected).days)
    if len(gaps) < 2:
        return None
    median = statistics.median(gaps)
    return {"pairs": len(gaps), "median_gap": median,
            "label": "早く来ることが多い" if median < -1 else "遅く来ることが多い" if median > 1 else "だいたい見込みどおり"}


def expected_with_width(db, patient_id):
    """The expected next date with the width from the patient's own history (#714)."""
    expected = expected_next(db, patient_id)
    if expected is None:
        return None
    stats = variance(db, patient_id)
    result = {"expected": expected}
    if stats:
        day = datetime.date.fromisoformat(expected) + datetime.timedelta(days=int(stats["median_gap"]))
        result.update({"adjusted": day.isoformat(), "median_gap": stats["median_gap"], "pairs": stats["pairs"],
                       "label": stats["label"]})
    return result

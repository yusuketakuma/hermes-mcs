"""次回処方の見込み日と、見込みと実際の差（#624 の読取りと #714）。

見込み日は日数からの計算: 直近の処方（取消されていないもの）の服用の終わりの翌日。
差は過去の見込みと実際の処方日を患者・処方元ごとに数え、中央値を「幅」として添える。
決まった計算だけで行い、推論は使わない。"""
import datetime
import statistics

from pharmacy_prescriptions import EFFECTIVE

# Only lines taken every day set the expectation: a long prn, topical or injection line is not a supply that runs out.
# A line whose kind is not recorded yet ('') still counts, as before kinds existed.
_COUNTED_KINDS = ("regular", "")


def _period_end(row):
    started = row["started_on"] or row["issued_on"]
    days = row["days"]
    if not started or type(days) is not int or days < 1:
        return None
    return datetime.date.fromisoformat(started) + datetime.timedelta(days=days - 1)


def _expected_after(lines, issued_on):
    """The day after the longest counted dosing period of one prescription's lines ends, or None."""
    ends = []
    for line in lines:
        if (line["line_kind"] or "") not in _COUNTED_KINDS:
            continue
        if line["ended_on"]:
            ends.append(datetime.date.fromisoformat(line["ended_on"]))
            continue
        end = _period_end({**dict(line), "issued_on": issued_on})
        if end:
            ends.append(end)
    return max(ends) + datetime.timedelta(days=1) if ends else None


def _effective(db, patient_id):
    """The patient's effective prescriptions, oldest first, each with its lines' periods and kinds."""
    prescriptions = [dict(row) for row in db.execute(
        "SELECT prescription_id,issued_on FROM pharmacy_prescriptions "
        f"WHERE patient_id=? AND {EFFECTIVE} ORDER BY issued_on, prescription_id", (patient_id,))]
    lines = {row["prescription_id"]: [] for row in prescriptions}
    for line in db.execute(
            "SELECT l.prescription_id,l.started_on,l.days,l.ended_on,l.line_kind FROM pharmacy_prescription_lines l "
            f"JOIN pharmacy_prescriptions p USING(prescription_id) WHERE p.patient_id=? AND {EFFECTIVE}", (patient_id,)):
        lines[line["prescription_id"]].append(line)
    return [{**row, "lines": lines[row["prescription_id"]]} for row in prescriptions]


def expected_next(db, patient_id):
    """The day after the latest non-voided prescription's longest daily dosing period ends, per patient.

    Lines without a period, and as-needed, topical or injection lines, don't count. No expectation without a
    computable line."""
    return _next(_effective(db, patient_id))


def _next(prescriptions):
    if not prescriptions:
        return None
    latest_issued = prescriptions[-1]["issued_on"]
    latest_lines = [line for row in prescriptions if row["issued_on"] == latest_issued for line in row["lines"]]
    expected = _expected_after(latest_lines, latest_issued)
    return expected.isoformat() if expected else None


def variance(db, patient_id):
    """The median gap in days between expected and actual prescription dates of the past, per patient.

    Pairs each prescription with the one before it: expectation from the earlier one's lines,
    actual is the later one's issued_on. Needs at least two pairs to say anything."""
    return _variance(_effective(db, patient_id))


def _variance(prescriptions):
    gaps = []
    for previous, current in zip(prescriptions, prescriptions[1:]):
        expected = _expected_after(previous["lines"], previous["issued_on"])
        if expected is None:
            continue
        actual = datetime.date.fromisoformat(current["issued_on"])
        gaps.append((actual - expected).days)
    if len(gaps) < 2:
        return None
    median = statistics.median(gaps)
    return {"pairs": len(gaps), "median_gap": median,
            "label": "早く来ることが多い" if median < -1 else "遅く来ることが多い" if median > 1 else "だいたい見込みどおり"}


def expected_with_width(db, patient_id):
    """The expected next date with the width from the patient's own history (#714)."""
    prescriptions = _effective(db, patient_id)  # read once for both
    expected = _next(prescriptions)
    if expected is None:
        return None
    stats = _variance(prescriptions)
    result = {"expected": expected}
    if stats:
        day = datetime.date.fromisoformat(expected) + datetime.timedelta(days=int(stats["median_gap"]))
        result.update({"adjusted": day.isoformat(), "median_gap": stats["median_gap"], "pairs": stats["pairs"],
                       "label": stats["label"]})
    return result

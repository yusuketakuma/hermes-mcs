"""休みの前のまとめ: 休みの間に見込み日が来る患者と、前倒しで要る処方・訪問（#685）。

規則だけで出し、推論は使わない。見込み日は #624/#714 の読取り。前倒しの依頼は人が行う。"""
import datetime

import pharmacy_expected as expected


def due_during(db, start, end):
    """Patients whose expected next prescription date falls inside the holiday period start〜end.

    Each row carries the expectation (with the width when known) and the patient's recent prescriptions
    so the office can ask for the prescription early and finish the delivery before the holiday."""
    patients = [row[0] for row in db.execute("SELECT patient_id FROM patients WHERE status='active'")]
    out = []
    for patient_id in patients:
        expectation = expected.expected_with_width(db, patient_id)
        if expectation is None:
            continue
        basis = expectation.get("adjusted") or expectation["expected"]
        if start <= basis <= end:
            name = db.execute("SELECT name FROM patients WHERE patient_id=?", (patient_id,)).fetchone()["name"]
            visits = [dict(row) for row in db.execute(
                "SELECT visit_id,visit_date,start_time,status FROM visits WHERE patient_id=? AND visit_date>=? "
                "AND visit_date<=? AND status='planned'", (patient_id, start, end))]
            out.append({"patient_id": patient_id, "name": name, "expected": expectation["expected"],
                        "adjusted": expectation.get("adjusted"), "label": expectation.get("label", ""),
                        "visits_in_period": visits})
    out.sort(key=lambda row: row["adjusted"] or row["expected"])
    return {"start": start, "end": end, "patients": out}

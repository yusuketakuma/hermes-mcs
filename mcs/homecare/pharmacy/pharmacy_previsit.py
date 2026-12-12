"""訪問前の1枚（#654）の決まった並べ方の部分。推論は使わない。材料はすべて既にある読取りから。

出すのは事実の指摘だけで、薬学的な判断・提案の文は作らない。読むたびに材料から作り、保存しない。
MCS の変化の節は MCS 側の visit_brief が持つので、ここでは台帳の材料を束ねる。
"""
import pharmacy_copy as copying
import pharmacy_expected as expected
import pharmacy_prescriptions as prescriptions
import pharmacy_records_reports as records_reports


def sheet(db, patient_id):
    """The deterministic one-pager before a visit: prescription difference, expected day, carryovers.

    Every item carries its evidence (prescription id, record id) so the screen can open it. Sections with no
    material say so plainly — 「該当なし」 — instead of guessing."""
    rx_list = prescriptions.effective_for_patient(db, patient_id, limit=2)
    diff_section = {"items": [], "state": "none", "evidence": []}
    if len(rx_list) >= 2:
        current, previous = rx_list[0], rx_list[1]
        lines = copying.compare_lines(previous["lines"], current["lines"])
        diff_section = {"items": lines, "state": "ok" if lines else "no_change",
                        "evidence": [{"prescription_id": current["prescription_id"]},
                                     {"prescription_id": previous["prescription_id"]}]}
    elif len(rx_list) == 1:
        diff_section = {"items": [], "state": "first_only",
                        "evidence": [{"prescription_id": rx_list[0]["prescription_id"]}]}
    expected_day = expected.expected_next(db, patient_id)
    carryover = {"items": [], "state": "none", "evidence": []}
    for record in records_reports.of_patient(db, patient_id):
        if record["status"] != "confirmed":
            continue
        items = []
        if record["patient_specific"]:
            items.append({"label": "前回の留意点", "text": record["patient_specific"]})
        if record["leftover"] and not record["leftover_none"]:
            items.append({"label": "前回の残薬", "text": record["leftover"]})
        if record["condition_change"]:
            items.append({"label": "前回の体調の変化", "text": record["condition_change"]})
        carryover = {"items": items, "state": "ok" if items else "empty",
                     "evidence": [{"record_id": record["record_id"], "visit_id": record["visit_id"]}]}
        break
    return {"patient_id": patient_id,
            "prescription_diff": diff_section,
            "expected_next": expected_day,
            "carryover": carryover,
            "note": "決まった並べ方の1枚です。推論は使っていません。MCS の変化は訪問前の確認ノートを開いてください"}

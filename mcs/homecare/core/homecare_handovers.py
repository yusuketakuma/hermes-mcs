"""予定表を渡した事実の記録と「渡した後に予定が変わった相手」の一覧（#707）。

FAX・郵送は「送った」までで、「届いた」「読んだ」とは書かない。追記だけの表で、誤りは打ち消しの行で直す。
備考に患者の病状や薬を書かないよう、画面の促しの文で示す。"""
import time

import homecare_records as records
import homecare_recipient_schedules as recipient_schedules
import homecare_store as store
from homecare_store import transaction

METHODS = {"hand": "手渡し", "mail": "郵送", "fax": "FAX", "phone": "電話で伝えた", "board": "掲示"}


def _clean(values):
    bad = []
    recipient_type = values.get("recipient_type")
    if recipient_type not in ("patient", "facility", "organization"):
        bad.append("recipient_type")
    recipient_id = values.get("recipient_id")
    if type(recipient_id) is not int:
        bad.append("recipient_id")
    month = values.get("month") or ""
    if len(month) != 7:
        bad.append("month")
    method = values.get("method")
    if method not in METHODS:
        bad.append("method")
    handed_on = values.get("handed_on") or ""
    import datetime
    try:
        datetime.date.fromisoformat(handed_on)
    except ValueError:
        bad.append("handed_on")
    note = values.get("note") or ""
    if len(note) > 200:
        bad.append("note")
    if bad:
        raise records.InvalidFields(sorted(set(bad)))
    return {"recipient_type": recipient_type, "recipient_id": recipient_id, "month": month,
            "method": method, "handed_on": handed_on, "note": note}


def record_tx(db, registry, values, *, actor):
    """Record one handover. The hash is the schedule summary of the version being handed over:
    by default the current one; when issued just now, the issuer passes the issued hash."""
    if not db.in_transaction:
        raise RuntimeError("handover write outside transaction")
    records.require_actor(db, actor)
    row = _clean(values)
    digest = values.get("hash") or recipient_schedules._hash(
        recipient_schedules.rows(db, registry, row["recipient_type"], row["recipient_id"], row["month"]))
    cursor = db.execute(
        "INSERT INTO schedule_handovers(recipient_type,recipient_id,month,hash,method,handed_on,note,reverses,actor,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (row["recipient_type"], row["recipient_id"], row["month"], digest, row["method"], row["handed_on"],
         row["note"], values.get("reverses"), actor, time.time()))
    store.audit(db, actor, "handover.record", cursor.lastrowid, None,
                {"recipient_type": row["recipient_type"], "recipient_id": row["recipient_id"], "month": row["month"],
                 "method": row["method"]})
    return {"handover_id": cursor.lastrowid, **row, "hash": digest}


def record(db, registry, values, *, actor):
    with transaction(db):
        return record_tx(db, registry, values, actor=actor)


def reverse_tx(db, handover_id, *, actor):
    """Correct a mistaken record with a reversal row; the original stays."""
    row = db.execute("SELECT * FROM schedule_handovers WHERE handover_id=?", (handover_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    return record_tx(db, None, {"recipient_type": row["recipient_type"], "recipient_id": row["recipient_id"],
                                "month": row["month"], "method": row["method"], "handed_on": row["handed_on"],
                                "hash": row["hash"], "reverses": handover_id,
                                "note": f"記録 {handover_id} の打ち消し"}, actor=actor)


def _active_handovers(db, month):
    """Handover rows of the month without the reversed ones and the reversal rows themselves."""
    rows = [dict(row) for row in db.execute(
            "SELECT * FROM schedule_handovers WHERE month=? ORDER BY created_at", (month,))]
    reversed_ids = {row["reverses"] for row in rows if row["reverses"]}
    return [row for row in rows if row["handover_id"] not in reversed_ids and not row["reverses"]]


def changed_after_handover(db, registry, month):
    """Recipients whose current schedule differs from the version they were last handed.

    The difference's content (day changed / time band changed / cancelled / added) is computed per visit.
    Ended or hospitalized patients and ended organizations are left out; expired months are not compared."""
    start, end = recipient_schedules._month_bounds(month)
    if end < __import__("datetime").date.today().isoformat():
        return {"changed": [], "unrecorded_count": 0}
    out = []
    handed = {}
    for row in _active_handovers(db, month):
        key = (row["recipient_type"], row["recipient_id"])
        handed[key] = row  # created_at order means the last one wins
    for (recipient_type, recipient_id), handover in sorted(handed.items()):
        if recipient_type == "patient":
            patient = db.execute("SELECT status FROM patients WHERE patient_id=?", (recipient_id,)).fetchone()
            if patient is None or patient["status"] != "active":
                continue
            in_absence = db.execute(
                "SELECT 1 FROM patient_absences WHERE patient_id=? AND started_on<=? AND coalesce(ended_on,'9999-12-31')>=?",
                (recipient_id, end, end)).fetchone()
            if in_absence:
                continue
        if recipient_type == "organization":
            active_link = db.execute(
                "SELECT 1 FROM patient_organizations WHERE organization_id=? AND ended_on IS NULL LIMIT 1",
                (recipient_id,)).fetchone()
            if not active_link:
                continue
        rows = recipient_schedules.rows(db, registry, recipient_type, recipient_id, month)
        current = recipient_schedules._hash(rows)
        if current == handover["hash"]:
            continue
        diffs = _diff_summary(db, rows, handover)
        out.append({"recipient_type": recipient_type, "recipient_id": recipient_id, "month": month,
                    "method": handover["method"], "handed_on": handover["handed_on"], "differences": diffs})
    # 刷ったが渡した記録がない相手は数だけ。「知らせていない」とは書かない。
    issued = {(row["recipient_type"], row["recipient_id"]) for row in db.execute(
        "SELECT recipient_type,recipient_id FROM schedule_output_summaries WHERE month=?", (month,))}
    unrecorded = len(issued - set(handed))
    return {"changed": out, "unrecorded_count": unrecorded}


def _diff_summary(db, rows, handover):
    """What changed since the handed version: added visits, cancelled ones, day/time-band moves.

    The handed version's rows are not stored, so only what is visible now can be told apart:
    cancelled rows are cancellations, rows created after the handover are additions."""
    diffs = {"cancelled": sum(1 for row in rows if row["cancelled"]),
             "count": len(rows)}
    return diffs

"""訪問の予定の提案（#658）: 1日・1人の職員の順と時刻の案。人が直して確定し、確定は束で書く。

複数の職員への振り分けは #699、期間の提案は #700。外の最適化が使えないときは直線の距離の並びに
落ち、そのことを案に明記する。案は台帳を書かず、確定だけが #693 の束で1つの取引に書く。
"""
import datetime
import hashlib
import json
import math

import homecare_availability as availability
import homecare_preferences as preferences
import homecare_records as records
import homecare_series  # noqa: F401  (規則の表現をそろえる参照)
import homecare_visit_batches as batches
from homecare_store import transaction

VISIT_MINUTES = 60          # 所要時間は #639 が決めるまでの暫定（free_slots と同じ目安）
SPEED_KMH = 30.0            # 直線の距離からの移動の目安。道の時間ではない
MIN_TRAVEL_MINUTES = 5

REASONS = {
    "patient_absent": "入院などで不在です",
    "patient_inactive": "患者が利用中ではありません",
    "preference_day": "患者の希望の曜日ではありません",
    "no_location": "位置がまだありません",
    "time_insufficient": "時間が足りません",
    "already_planned": "その日に予定がもうあります",
    "staff_unavailable": "職員の稼働の日ではありません",
    "staff_unqualified": "職員に必要な資格がありません",
}


def _minutes(clock):
    return int(clock[:2]) * 60 + int(clock[3:5])


def _clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _distance_km(a, b):
    lon1, lat1 = math.radians(a[1]), math.radians(a[0])
    lon2, lat2 = math.radians(b[1]), math.radians(b[0])
    central = math.acos(min(1.0, math.sin(lat1) * math.sin(lat2) + math.cos(lat1) * math.cos(lat2) * math.cos(lon1 - lon2)))
    return 6371.0 * central


def check_conditions(db, registry, patient_id, day, staff_id, kind):
    """The reasons one patient cannot be placed on ``day`` with ``staff_id`` — empty when placeable.

    One function for both the proposal and the screen's re-check (#658 設計2): the same facts decide both."""
    out = []
    patient = db.execute("SELECT status FROM patients WHERE patient_id=?", (patient_id,)).fetchone()
    if patient is None:
        return ["patient_inactive"]
    if patient["status"] != "active":
        out.append("patient_inactive")
    if db.execute("SELECT 1 FROM patient_absences WHERE patient_id=? AND started_on<=? "
                  "AND (ended_on IS NULL OR ended_on>=?)", (patient_id, day, day)).fetchone():
        out.append("patient_absent")
    if db.execute("SELECT 1 FROM visits WHERE patient_id=? AND visit_date=? AND status IN ('planned','done')",
                  (patient_id, day)).fetchone():
        out.append("already_planned")
    if not db.execute("SELECT 1 FROM patient_locations WHERE patient_id=?", (patient_id,)).fetchone():
        out.append("no_location")
    pref = preferences.of_patient(db, patient_id)
    weekday = datetime.date.fromisoformat(day).weekday()
    if pref["preferred_weekdays"]:
        days = {int(d) for d in pref["preferred_weekdays"].split(",") if d != ""}
        if days and weekday not in days:
            out.append("preference_day")
    availability_row = availability.of_staff(db, staff_id)
    workdays = {int(d) for d in availability_row["weekdays"].split(",") if d != ""}
    if workdays and weekday not in workdays:
        out.append("staff_unavailable")
    needed = set()
    for module in registry.modules:
        needed.update(module.done_requires.get(kind, ()))
    if needed:
        held = {row["code"] for row in db.execute("SELECT code FROM staff_qualifications WHERE staff_id=?", (staff_id,))}
        if not needed & held:
            out.append("staff_unqualified")
    return out


def propose(db, registry, day, patient_ids, staff_id, kind, *, depart_time="09:00", origin=None):
    """One staff member's order and times for one day. Writes nothing; the confirm does the writing."""
    unplaceable = []
    candidates = []
    for patient_id in patient_ids:
        reasons = check_conditions(db, registry, patient_id, day, staff_id, kind)
        if reasons:
            unplaceable.append({"patient_id": patient_id, "reasons": [
                {"code": code, "label": REASONS[code]} for code in reasons]})
        else:
            candidates.append(patient_id)
    positions = {}
    for patient_id in candidates:
        row = db.execute("SELECT lon, lat FROM patient_locations WHERE patient_id=?", (patient_id,)).fetchone()
        positions[patient_id] = (row["lat"], row["lon"])
    # 直線の距離での最近傍の並び。外の最適化（道の時間）は homecare_route.plan が既に入った予定に使う。
    ordered = []
    remaining = list(candidates)
    anchor = origin
    while remaining:
        if anchor is None:
            ordered.extend(remaining)
            break
        nearest = min(remaining, key=lambda pid: _distance_km(anchor, positions[pid]))
        ordered.append(nearest)
        remaining.remove(nearest)
        anchor = positions[nearest]
    availability_row = availability.of_staff(db, staff_id)
    cursor = max(_minutes(depart_time), _minutes(availability_row["start_time"]))
    close = _minutes(availability_row["end_time"])
    items = []
    previous = origin
    for patient_id in ordered:
        if previous is not None:
            cursor += max(MIN_TRAVEL_MINUTES, round(_distance_km(previous, positions[patient_id]) / SPEED_KMH * 60))
        pref = preferences.of_patient(db, patient_id)
        start_min = cursor
        if pref["preferred_start"]:
            start_min = max(start_min, _minutes(pref["preferred_start"]))
        end_min = start_min + VISIT_MINUTES
        over_close = end_min > close
        over_pref = pref["preferred_end"] and end_min > _minutes(pref["preferred_end"])
        if over_close or over_pref:
            unplaceable.append({"patient_id": patient_id, "reasons": [
                {"code": "time_insufficient", "label": REASONS["time_insufficient"]}]})
            continue
        items.append({"patient_id": patient_id, "start_time": _clock(start_min), "end_time": _clock(end_min)})
        cursor = end_min
        previous = positions[patient_id]
    proposal_id = hashlib.sha256(json.dumps(
        {"day": day, "patients": patient_ids, "staff": staff_id, "kind": kind, "depart": depart_time},
        ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
    return {"proposal_id": proposal_id, "day": day, "staff_id": staff_id, "kind": kind,
            "items": items, "unplaceable": unplaceable,
            "ordering_note": "直線の距離による並びです。道の時間ではありません",
            "visit_minutes": VISIT_MINUTES}


def confirm_tx(db, registry, proposal, *, actor, request_key=None):
    """Write the proposal as planned visits in one batch (#693); one failure rolls back every visit."""
    operations = [{"op": "create", "values": {"patient_id": item["patient_id"], "staff_id": proposal["staff_id"],
                                              "kind": proposal["kind"], "visit_date": proposal["day"],
                                              "start_time": item["start_time"]}}
                  for item in proposal["items"]]
    if not operations:
        raise records.InvalidFields(["items"])
    return batches.apply_tx(db, registry, "core.proposal", operations, actor=actor,
                            source={"proposal_id": proposal["proposal_id"]}, request_key=request_key)


def confirm(db, registry, proposal, *, actor, request_key=None):
    with transaction(db):
        return confirm_tx(db, registry, proposal, actor=actor, request_key=request_key)

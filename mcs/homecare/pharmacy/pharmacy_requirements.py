"""算定要件の確認の補助（#442）。点数の計算・算定の可否の決定はしない。事実と「要確認」だけを出す。"""
from __future__ import annotations

import math
import re
import unicodedata

import homecare_records as records
from homecare_store import Conflict, audit
import pharmacy_count_exceptions as exceptions
import pharmacy_counting as counting

MONTHLY_LIMIT = 4
EXCEPTION_MONTHLY_LIMIT = 8
EXCEPTION_WEEKLY_LIMIT = 2
STAFF_WEEKLY_LIMIT = 40
ROAD_LIMIT_KM = 16.0
_CHECK_NEAR = 0.85  # 上限に近い、の目安

_WIDTH_DIGITS = str.maketrans("０１２３４５６７８９Ａ-Ｚａ-ｚ", "0123456789A-Za-z")
_ROOM = re.compile(r"(\d+(号室|室|階|F)|[A-Za-z]?\d+[-−–]\d+.*)$")


def normalize_address(text):
    """Width-folded, whitespace-free address with the room part cut — a same-building candidate key.

    Never a proof of one building: a name or room number can differ while the building is one, and the
    ledger says so only through a human confirmation row."""
    if not text:
        return ""
    folded = unicodedata.normalize("NFKC", text).translate(_WIDTH_DIGITS)
    folded = re.sub(r"[\s　]", "", folded)
    match = _ROOM.search(folded)
    if match:
        folded = folded[:match.start()] or folded
    return folded


def building_candidates(db, patient_id):
    """Other active patients whose normalized address matches — possibilities, never a decision."""
    row = db.execute("SELECT address FROM patients WHERE patient_id=?", (patient_id,)).fetchone()
    if row is None:
        raise ValueError("not_found")
    key = normalize_address(row["address"])
    if not key:
        return []
    out = []
    for other in db.execute("SELECT patient_id, name, address FROM patients WHERE patient_id!=? AND status='active'",
                            (patient_id,)):
        if normalize_address(other["address"]) == key:
            a, b = sorted((patient_id, other["patient_id"]))
            confirmed = db.execute(
                "SELECT same_building, version FROM pharmacy_building_confirmations WHERE patient_a=? AND patient_b=?",
                (a, b)).fetchone()
            out.append({"patient_id": other["patient_id"], "name": other["name"],
                        "confirmed": None if confirmed is None else bool(confirmed["same_building"]),
                        "confirmation_version": None if confirmed is None else confirmed["version"]})
    return out


def confirm_building_tx(db, patient_a, patient_b, same_building, note, *, actor, expected_version=None):
    """A human's answer to a same-building possibility; only people decide, and the decision can change."""
    import datetime
    if type(same_building) is not bool:
        raise records.InvalidFields(["same_building"])
    a, b = sorted((patient_a, patient_b))
    if a == b or not db.execute("SELECT 1 FROM patients WHERE patient_id=?", (a,)).fetchone() \
            or not db.execute("SELECT 1 FROM patients WHERE patient_id=?", (b,)).fetchone():
        raise ValueError("not_found")
    note = note or ""
    if len(note) > 200:
        raise records.InvalidFields(["note"])
    existing = db.execute(
        "SELECT confirmation_id, version FROM pharmacy_building_confirmations WHERE patient_a=? AND patient_b=?",
        (a, b)).fetchone()
    stored = existing["version"] if existing else 0
    if expected_version is not None and expected_version != stored:
        raise Conflict("version_conflict")
    now = datetime.datetime.now().isoformat(timespec="seconds")
    if existing:
        db.execute("UPDATE pharmacy_building_confirmations SET same_building=?,note=?,confirmed_by=?,"
                   "confirmed_at=?,version=version+1 WHERE confirmation_id=?",
                   (int(same_building), note, actor, now, existing["confirmation_id"]))
    else:
        db.execute("INSERT INTO pharmacy_building_confirmations(patient_a,patient_b,same_building,note,"
                   "confirmed_by,confirmed_at) VALUES(?,?,?,?,?,?)", (a, b, int(same_building), note, actor, now))
    audit(db, actor, "building.confirm", a, None, {"patient_b": b, "same_building": same_building})


def distance_km(db, patient_id, office):
    """Straight-line kilometres patient↔office when both positions exist, else None (未取得).

    Straight line understates the road; the 16km check stays a human confirmation either way."""
    if office is None:
        return None
    row = db.execute("SELECT lon, lat FROM patient_locations WHERE patient_id=?", (patient_id,)).fetchone()
    if row is None:
        return None
    lon1, lat1 = math.radians(row["lon"]), math.radians(row["lat"])
    lon2, lat2 = math.radians(office[1]), math.radians(office[0])
    central = math.acos(min(1.0, math.sin(lat1) * math.sin(lat2)
                            + math.cos(lat1) * math.cos(lat2) * math.cos(lon1 - lon2)))
    return round(6371.0 * central, 2)


def check(db, registry, patient_id, month, *, office=None):
    """The confirmation items of one patient for one month — facts and cautions, never a billing decision."""
    import pharmacy_module
    decl = pharmacy_module.MODULE
    counts = counting.month_counts(db, decl, patient_id, month)
    monthly = counts["groups"].get("pharmacy.monthly", 0)
    import datetime
    first = datetime.date.fromisoformat(f"{month}-01")
    week_start = (first - datetime.timedelta(days=first.weekday())).isoformat()
    staff_week = counting.staff_week_counts(db, decl, week_start)
    has_exception = bool(exceptions.for_patient(db, patient_id, day=first.isoformat()))
    items = []
    monthly_limit = EXCEPTION_MONTHLY_LIMIT if has_exception else MONTHLY_LIMIT
    if monthly > monthly_limit:
        items.append({"code": "monthly_over", "level": "confirm",
                      "label": f"月の回数が目安（{monthly_limit}回）を超えています。理由の記録を確かめてください"})
    elif monthly >= monthly_limit * _CHECK_NEAR:
        items.append({"code": "monthly_near", "level": "note", "label": "月の回数が目安に近づいています"})
    if not has_exception and monthly > MONTHLY_LIMIT:
        items.append({"code": "over_without_reason", "level": "confirm",
                      "label": "回数の例外の記録なしに目安を超えています"})
    filing = filing_state(db, registry)
    if not filing["filed"]:
        items.append({"code": "filing_missing", "level": "confirm", "label": "届出が未整備です"})
    candidates = building_candidates(db, patient_id)
    unconfirmed = [c for c in candidates if c["confirmed"] is None]
    if unconfirmed:
        items.append({"code": "building_unconfirmed", "level": "note",
                      "label": f"同一建物の可能性がある患者が{len(unconfirmed)}人います。確かめは人が行います",
                      "candidates": unconfirmed})
    distance = distance_km(db, patient_id, office)
    if distance is None:
        distance_status = "unknown"
    elif distance >= ROAD_LIMIT_KM:
        items.append({"code": "distance_over", "level": "confirm",
                      "label": "薬局からの直線距離が16kmを超えています。道路距離と特別な事情を人が確かめてください"})
        distance_status = "over"
    elif distance >= ROAD_LIMIT_KM * _CHECK_NEAR:
        items.append({"code": "distance_near", "level": "note", "label": "薬局からの距離が16kmに近づいています"})
        distance_status = "near"
    else:
        distance_status = "within"
    return {"patient_id": patient_id, "month": month, "monthly_count": monthly,
            "per_kind": counts["per_kind"], "staff_week": staff_week, "has_count_exception": has_exception,
            "filing": filing, "building_candidates": candidates,
            "distance_km": distance, "distance_status": distance_status, "items": items,
            "note": "確認の補助です。算定の可否・点数の計算はしません"}


def filing_state(db, registry):
    """The office's filing record — the paper itself is never stored, only the facts about it."""
    import homecare_settings as settings
    values = settings.read(db, registry, module="pharmacy")["settings"]
    def _v(key):
        row = values.get(key)
        return row.get("value") if isinstance(row, dict) else row
    filed = bool(_v("pharmacy.filing.filed"))
    return {"filed": filed, "filed_on": _v("pharmacy.filing.filed_on") or "",
            "destination": _v("pharmacy.filing.destination") or "",
            "reviewed_on": _v("pharmacy.filing.reviewed_on") or "",
            "needs_review": filed and not (_v("pharmacy.filing.reviewed_on") or "")}

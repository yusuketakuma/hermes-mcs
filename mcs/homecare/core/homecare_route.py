"""Order a day's planned visits with two external services, sending addresses only and only when asked.

Addresses go to the GSI address search (国土地理院) to become coordinates; coordinates go to
openrouteservice to order the visits by road. Names, IDs, notes and phone numbers are never sent. The feature
is off unless a private settings file names the openrouteservice key and the starting address.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request

from mcs_util import NoRedirect, no_proxy_opener
from safe_io import read_regular_nofollow
from homecare_records import require_actor
from homecare_store import audit, transaction
from homecare_facilities import RESIDENT_ON
import homecare_visits as visits

GEOCODE_URL = "https://msearch.gsi.go.jp/address-search/AddressSearch"
OPTIMIZE_URL = "https://api.openrouteservice.org/optimization"
SERVICE_SECONDS = 20 * 60
WINDOW_SECONDS = 15 * 60   # a booked visit is reached within 15 minutes either side of its time
SAME_PLACE_METRES = 300    # several search results count as one place only when they lie this close
_CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
MAX_STOPS = 40
DAY_END = 24 * 3600        # the route, including the drive back, fits inside the visit day
_TIMEOUT = 15
_SETTINGS_LIMIT = 64 * 1024
_PRIVATE = "route settings must be a regular file readable only by its owner (chmod 600)"
_HOSTS = ("msearch.gsi.go.jp", "api.openrouteservice.org")


class RouteSettings:
    """``{"openrouteservice_key", "origin_address", "depart_time"?}`` from a file only its owner can read."""

    def __init__(self, path):
        # A symlink fails to open (OSError); the checks run on the opened descriptor, not on the path.
        raw, info = read_regular_nofollow(path, _SETTINGS_LIMIT, lambda: SystemExit(_PRIVATE),
                                         check_size=False, with_stat=True)
        if info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise SystemExit(_PRIVATE)
        if len(raw) > _SETTINGS_LIMIT:
            raise SystemExit("route settings file is too large")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise SystemExit("route settings must be a JSON object") from None
        if not isinstance(data, dict):
            raise SystemExit("route settings must be a JSON object")
        key, origin = data.get("openrouteservice_key"), data.get("origin_address")
        if not isinstance(key, str) or not 10 <= len(key) <= 200 or not isinstance(origin, str) \
                or not 1 <= len(origin.strip()) <= 200:
            raise SystemExit("route settings need openrouteservice_key and origin_address")
        depart = data.get("depart_time", "09:00")
        if not isinstance(depart, str) or not _CLOCK.match(depart):
            raise SystemExit("route settings depart_time must be HH:MM")
        self.key, self.origin, self.depart = key, origin.strip(), _seconds(depart)


def _seconds(clock):
    hours, minutes = clock.split(":")
    return int(hours) * 3600 + int(minutes) * 60


def _clock(seconds):
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}"


def _fetch(request):
    """HTTPS to the two fixed hosts only: no proxy, no redirects."""
    url = urllib.parse.urlsplit(request.full_url)
    try:
        port = url.port
    except ValueError:
        raise ValueError("route_failed") from None
    if url.scheme != "https" or url.hostname not in _HOSTS or port not in (None, 443):
        raise ValueError("route_failed")
    with no_proxy_opener(NoRedirect()).open(request, timeout=_TIMEOUT) as response:
        return json.loads(response.read(2_000_000))


def geocode(address, *, fetch=_fetch):
    """(lon, lat) when the search names one place inside Japan; None when it finds none or several apart.

    A search that cannot be reached or answers in an unexpected shape is a failure, not an unlocated address.
    """
    query = urllib.parse.urlencode({"q": address})
    try:
        found = fetch(urllib.request.Request(f"{GEOCODE_URL}?{query}", headers={"Accept": "application/json"}))
        points = [tuple(feature["geometry"]["coordinates"]) for feature in found]
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("route_failed") from None
    if not all(len(point) == 2 and all(type(v) in (int, float) for v in point) for point in points):
        raise ValueError("route_failed")
    if not points or not all(122 <= lon <= 154 and 20 <= lat <= 46 for lon, lat in points):
        return None
    scale = math.cos(math.radians(points[0][1]))
    # A partial address ("中央区") matches several towns; guessing one would route to the wrong place.
    if any(math.hypot((x - u) * 111_320 * scale, (y - v) * 110_540) > SAME_PLACE_METRES
           for i, (x, y) in enumerate(points) for u, v in points[i + 1:]):
        return None
    lon, lat = points[0]
    return float(lon), float(lat)


def _located(db, patient, *, fetch):
    address = (patient["address"] or "").strip()
    if not address:
        return None
    digest = hashlib.sha256(address.encode()).hexdigest()
    row = db.execute("SELECT lon, lat FROM patient_locations WHERE patient_id=? AND address_sha256=?",
                     (patient["patient_id"], digest)).fetchone()
    if row is not None:
        return row["lon"], row["lat"]
    point = geocode(address, fetch=fetch)
    if point is not None:
        db.execute("INSERT INTO patient_locations VALUES(?,?,?,?,?) ON CONFLICT(patient_id) DO UPDATE SET "
                   "address_sha256=excluded.address_sha256, lon=excluded.lon, lat=excluded.lat, "
                   "located_at=excluded.located_at", (patient["patient_id"], digest, *point, time.time()))
    return point


def _located_facility(db, facility_id, address, *, fetch):
    digest = hashlib.sha256(address.encode()).hexdigest()
    row = db.execute("SELECT lon, lat FROM facility_locations WHERE facility_id=? AND address_sha256=?",
                     (facility_id, digest)).fetchone()
    if row is not None:
        return row["lon"], row["lat"]
    point = geocode(address, fetch=fetch)
    if point is not None:
        db.execute("INSERT INTO facility_locations VALUES(?,?,?,?,?) ON CONFLICT(facility_id) DO UPDATE SET "
                   "address_sha256=excluded.address_sha256, lon=excluded.lon, lat=excluded.lat, "
                   "located_at=excluded.located_at", (facility_id, digest, *point, time.time()))
    return point


def _round(db, round_id):
    return dict(db.execute("SELECT r.round_id,r.start_time,r.facility_id,f.name AS facility_name,f.address "
                           "FROM visit_rounds r JOIN facilities f USING(facility_id) WHERE r.round_id=?",
                           (round_id,)).fetchone())


def _homes(db, day, patient_ids):
    """The facility each of ``patient_ids`` lives in on ``day``, for visits made one resident at a time."""
    ids = list(dict.fromkeys(patient_ids))
    if not ids:
        return {}
    rows = db.execute("SELECT r.patient_id,r.facility_id,f.address FROM patient_residencies r "
                      f"JOIN facilities f USING(facility_id) WHERE {RESIDENT_ON} AND r.patient_id IN "
                      f"({','.join('?' * len(ids))})", (day, day, *ids))
    return {row["patient_id"]: dict(row) for row in rows}


def _stop_place(db, rows, facility, cache, *, fetch):
    """A stop's place: its facility when that has an address, else the first of its patients that has one.

    Each facility and each patient address is looked up at most once per plan.
    """
    address = (facility["address"] or "").strip() if facility is not None else ""
    if address:
        key = ("facility", facility["facility_id"])
        if key not in cache:
            cache[key] = _located_facility(db, facility["facility_id"], address, fetch=fetch)
        return cache[key]
    patient = next((row for row in rows if (row["address"] or "").strip()), None)
    if patient is None:
        return None
    key = ("address", patient["address"].strip())
    if key not in cache:
        cache[key] = _located(db, patient, fetch=fetch)
    return cache[key]


def plan(db, settings, visit_date, *, actor, staff_id=None, fetch=_fetch):
    """The day's planned visits in driving order from the starting address and back, with arrival estimates.

    A booked time is a window the route must meet. Visits without a usable address, and visits the route cannot
    reach in their window, are listed apart, never guessed into the route. Jobs carry positions, not ledger IDs.
    """
    if settings is None:
        raise ValueError("route_unavailable")
    require_actor(db, actor)
    if staff_id is not None and type(staff_id) is not int:
        raise ValueError("bad_request")
    day = [row for row in visits.for_day(db, visit_date)
           if row["status"] == "planned" and (staff_id is None or row["staff_id"] == staff_id)]
    # A round is one stop however many residents it visits, so the cap counts stops, not visits.
    grouped = {}
    for row in day:
        grouped.setdefault(("round", row["round_id"]) if row.get("round_id") else ("visit", row["visit_id"]), []).append(row)
    if len(grouped) > MAX_STOPS:
        raise ValueError("too_many_stops")
    # The request is recorded before the first address leaves this Mac: who asked, for which day and how
    # many visits.  No address, name or patient ID.
    with transaction(db):
        audit(db, actor, "route.plan", actor, None, {"date": visit_date, "visits": len(day)})
    origin = geocode(settings.origin, fetch=fetch)
    if origin is None:
        raise ValueError("route_failed")
    homes = _homes(db, visit_date, [row["patient_id"] for row in day if not row.get("round_id")])
    jobs, unlocated, placed, cache = [], [], [], {}
    for rows in grouped.values():
        first = rows[0]
        round_row = _round(db, first["round_id"]) if first.get("round_id") else None
        point = _stop_place(db, rows, round_row or homes.get(first["patient_id"]), cache, fetch=fetch)
        if point is None:
            unlocated.extend(row["visit_id"] for row in rows)
            continue
        item = {"rows": rows, "round": round_row, "service": SERVICE_SECONDS * len(rows),
                "start_time": round_row["start_time"] if round_row is not None else first["start_time"]}
        placed.append(item)
        job = {"id": len(placed), "location": list(point), "service": item["service"]}
        if item["start_time"]:
            booked = _seconds(item["start_time"])
            job["time_windows"] = [[max(0, booked - WINDOW_SECONDS), min(DAY_END, booked + WINDOW_SECONDS)]]
        jobs.append(job)
    stops, unscheduled = [], []
    if jobs:
        vehicle = {"id": 1, "profile": "driving-car", "start": list(origin), "end": list(origin),
                   "time_window": [settings.depart, DAY_END]}
        body = json.dumps({"jobs": jobs, "vehicles": [vehicle]}).encode()
        request = urllib.request.Request(OPTIMIZE_URL, data=body, method="POST", headers={
            "Authorization": settings.key, "Content-Type": "application/json", "Accept": "application/json"})
        try:
            result = fetch(request)
            routes = result["routes"]
            if not isinstance(routes, list) or len(routes) > 1:
                raise ValueError("route_failed")
            # A successful empty answer means no visit could be placed; they all count as unscheduled.
            steps = routes[0]["steps"] if routes else []
            if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps):
                raise ValueError("route_failed")
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            raise ValueError("route_failed") from None
        positions = set()
        previous_finish = settings.depart
        for step in steps:
            kind = step.get("type")
            if kind in ("start", "end"):
                continue
            position = step.get("id") if kind == "job" else None
            waiting = step.get("waiting_time", 0)
            arrival = step.get("arrival")
            if type(position) is not int or not 1 <= position <= len(placed) or position in positions \
                    or type(arrival) is not int or type(waiting) is not int or waiting < 0 \
                    or not settings.depart <= arrival <= DAY_END or arrival + waiting > DAY_END:
                raise ValueError("route_failed")
            positions.add(position)
            item = placed[position - 1]
            start = arrival + waiting
            if start < previous_finish or start + item["service"] > DAY_END:
                raise ValueError("route_failed")
            previous_finish = start + item["service"]
            if item["start_time"]:
                booked = _seconds(item["start_time"])
                if not max(0, booked - WINDOW_SECONDS) <= start <= min(DAY_END, booked + WINDOW_SECONDS):
                    raise ValueError("route_failed")
            first = item["rows"][0]
            name = item["round"]["facility_name"] if item["round"] is not None else first["patient_name"]
            # Arriving early means waiting for the booked window, so the shown time is when the visit can start.
            stops.append({"visit_id": first["visit_id"], "visit_ids": [row["visit_id"] for row in item["rows"]],
                          "round_id": first.get("round_id"), "patient_name": name, "visits": len(item["rows"]),
                          "start_time": item["start_time"], "arrival": _clock(start),
                          "travel_seconds": step.get("duration")})
        routed = {visit for stop in stops for visit in stop["visit_ids"]}
        unscheduled = [row["visit_id"] for item in placed for row in item["rows"] if row["visit_id"] not in routed]
    return {"date": visit_date, "stops": stops, "unlocated": unlocated, "unscheduled": unscheduled}

"""Facility rounds, their route stop and the facility ledger edits, all with synthetic residents only."""
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

import homecare_api
import homecare_catalog
import homecare_facilities
import homecare_records as records
import homecare_route as route
import homecare_store

REGISTRY = homecare_catalog.registry(["pharmacy"])
DAY = "2026-11-24"
KIND = "pharmacy.home_visit"


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def _write(db, op, body, actor):
    return homecare_api.write(db, op, {**body, "actor": actor}, registry=REGISTRY, allowed=None, mcs_patients=list)


def _read(db, path, params):
    return homecare_api.read(db, path, params, registry=REGISTRY, mcs_patients=list)


def _staff(db, name="合成 薬剤師", qualifications=("pharmacy.pharmacist",), actor=None):
    return records.create(db, "staff", {"name": name, "qualifications": list(qualifications)}, actor=actor,
                          registry=REGISTRY)["staff_id"]


def _patient(db, actor, name, **extra):
    return records.create(db, "patient", {"name": name, "phone": "000-0000-0000", **extra}, actor=actor,
                          registry=REGISTRY)["patient_id"]


def _facility(db, actor, units=("北棟",), **values):
    facility = _write(db, "facility.create", {"values": {"name": "見本ホーム", **values}}, actor)["record"]["facility_id"]
    made = [_write(db, "facility-unit.create", {"values": {"facility_id": facility, "name": name}}, actor)["record"]["unit_id"]
            for name in units]
    return facility, made


def _residents(db, actor, facility, unit, count, prefix="合成 入居", **extra):
    ids = []
    for n in range(1, count + 1):
        patient = _patient(db, actor, f"{prefix}{n}", **extra)
        _write(db, "residency.start", {"values": {"patient_id": patient, "facility_id": facility, "unit_id": unit,
                                                  "started_on": "2026-01-01", "round_order": n}}, actor)
        ids.append(patient)
    return ids


def _round(db, actor, facility, unit, **values):
    base = {"facility_id": facility, "unit_id": unit, "round_date": DAY, "kind": KIND}
    return _write(db, "round.create", {"values": {**base, **values}}, actor)


def test_a_round_without_staff_is_refused_on_completion_until_an_edit_names_the_staff(db):
    actor = _staff(db)
    facility, (unit,) = _facility(db, actor)
    _residents(db, actor, facility, unit, 2)
    made = _round(db, actor, facility, unit, start_time="10:00")["record"]
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "round.complete", {"id": made["round_id"], "expected_version": 1}, actor)
    assert raised.value.fields == ["staff_id"]
    assert homecare_api.error_body(raised.value) == {"error": "invalid_fields", "fields": ["staff_id"]}
    with pytest.raises(records.InvalidFields):
        _write(db, "round.complete", {"id": made["round_id"]}, actor)  # the version shown is required
    updated = _write(db, "round.update", {"id": made["round_id"], "expected_version": 1,
                                          "values": {"staff_id": actor, "start_time": "11:30", "note": "合成メモ"}},
                     actor)
    assert updated["record"]["staff_id"] == actor and updated["record"]["version"] == 2 and updated["warnings"] == []
    children = db.execute("SELECT staff_id,start_time FROM visits WHERE round_id=?", (made["round_id"],)).fetchall()
    assert [tuple(row) for row in children] == [(actor, "11:30"), (actor, "11:30")]
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        _write(db, "round.complete", {"id": made["round_id"], "expected_version": 1}, actor)
    done = _write(db, "round.complete", {"id": made["round_id"], "expected_version": 2}, actor)["record"]
    assert done["status"] == "done"
    kinds = [row[0] for row in db.execute("SELECT kind FROM audit_events WHERE kind LIKE 'visit_round.%' ORDER BY event_id")]
    assert kinds == ["visit_round.create", "visit_round.update", "visit_round.done"]
    with pytest.raises(ValueError, match="round_not_planned"):
        _write(db, "round.update", {"id": made["round_id"], "expected_version": 3, "values": {"note": "x"}}, actor)


def test_an_unqualified_completion_is_refused_for_the_whole_round_and_names_the_resident(db):
    actor = _staff(db)
    clerk = _staff(db, "合成 事務", ("core.clerk",), actor=actor)
    facility, (unit,) = _facility(db, actor)
    first, second = _residents(db, actor, facility, unit, 2)
    made = _round(db, actor, facility, unit, staff_id=actor)["record"]
    _write(db, "round.update", {"id": made["round_id"], "expected_version": 1, "values": {"staff_id": clerk}}, actor)
    with pytest.raises(ValueError, match="visit_not_qualified") as raised:
        _write(db, "round.complete", {"id": made["round_id"], "expected_version": 2}, actor)
    assert homecare_api.error_body(raised.value) == {"error": "visit_not_qualified",
                                                     "fields": [f"patient:{first}", f"patient:{second}"]}
    assert db.execute("SELECT count(*) FROM visits WHERE status='done'").fetchone()[0] == 0  # nothing half done
    assert db.execute("SELECT status FROM visit_rounds").fetchone()[0] == "planned"
    assert first != second


def test_residents_are_chosen_per_unit_and_day_and_absences_are_reported(db):
    actor = _staff(db)
    facility, (north, south) = _facility(db, actor, units=("北棟", "南棟"))
    north_ids = _residents(db, actor, facility, north, 2, prefix="合成 北")
    south_ids = _residents(db, actor, facility, south, 1, prefix="合成 南")
    _write(db, "absence.start", {"values": {"patient_id": north_ids[1], "kind": "hospital", "started_on": DAY}}, actor)
    listed = _read(db, "round-candidates", {"facility": str(facility), "unit": str(north), "date": DAY})["items"]
    assert [(row["patient_id"], row["absence_kind"]) for row in listed] == [(north_ids[0], None), (north_ids[1], "hospital")]
    assert [row["absence_kind"] for row in _read(db, "round-candidates", {"facility": str(facility), "unit": str(north),
                                                                           "date": "2026-11-23"})["items"]] == [None, None]
    everyone = _read(db, "round-candidates", {"facility": str(facility), "unit": "", "date": DAY})["items"]
    assert {row["patient_id"] for row in everyone} == {*north_ids, *south_ids}
    with pytest.raises(records.InvalidFields) as raised:
        _round(db, actor, facility, north, patient_ids=[north_ids[0], south_ids[0]])
    assert raised.value.fields == [f"patient:{south_ids[0]}", "patient_ids"]
    default = _round(db, actor, facility, north, start_time="10:00")["record"]
    assert [row["patient_id"] for row in default["visits"]] == [north_ids[0]]
    assert default["skipped"] == [{"patient_id": north_ids[1], "name": "合成 北2", "absence_kind": "hospital",
                                   "patient_status": "active"}]
    assert default["absent"] == []
    chosen = _round(db, actor, facility, north, start_time="14:00", patient_ids=north_ids)["record"]
    assert len(chosen["visits"]) == 2 and chosen["skipped"] == []
    assert chosen["absent"] == [{"patient_id": north_ids[1], "name": "合成 北2", "absence_kind": "hospital",
                                 "patient_status": "active"}]
    day = _read(db, "rounds", {"date": DAY})["items"]
    assert [visit["absence_kind"] for visit in day[1]["visits"]] == [None, "hospital"]


def test_a_default_round_leaves_out_residents_whose_service_is_not_active(db):
    """A resident whose patient status is ended or suspended is left out by default and named like an absent one."""
    actor = _staff(db)
    facility, (unit,) = _facility(db, actor)
    active, ended, paused = _residents(db, actor, facility, unit, 3)
    db.execute("UPDATE patients SET status='ended' WHERE patient_id=?", (ended,))
    db.execute("UPDATE patients SET status='suspended' WHERE patient_id=?", (paused,))
    db.commit()
    listed = _read(db, "round-candidates", {"facility": str(facility), "unit": str(unit), "date": DAY})["items"]
    assert [row["patient_status"] for row in listed] == ["active", "ended", "suspended"]
    made = _round(db, actor, facility, unit, start_time="10:00")["record"]
    assert [row["patient_id"] for row in made["visits"]] == [active]
    assert made["skipped"] == [
        {"patient_id": ended, "name": "合成 入居2", "absence_kind": None, "patient_status": "ended"},
        {"patient_id": paused, "name": "合成 入居3", "absence_kind": None, "patient_status": "suspended"}]
    chosen = _round(db, actor, facility, unit, start_time="14:00", patient_ids=[active, ended])["record"]
    assert [row["patient_id"] for row in chosen["visits"]] == [active, ended] and chosen["skipped"] == []


def test_a_repeated_round_is_refused_and_overlapping_days_are_warned(db):
    actor = _staff(db)
    facility, (unit,) = _facility(db, actor)
    first, _second = _residents(db, actor, facility, unit, 2)
    _write(db, "staff-event.create", {"values": {"staff_id": actor, "kind": "core.meeting", "event_date": DAY,
                                                 "start_time": "09:30", "end_time": "11:00", "title": "合成会議"}}, actor)
    _write(db, "visit.create", {"values": {"patient_id": first, "kind": KIND, "visit_date": DAY}}, actor)
    made = _round(db, actor, facility, unit, staff_id=actor, start_time="10:00")
    codes = sorted((row["code"], row.get("patient_id")) for row in made["warnings"])
    assert codes == [("patient_has_visit", first), ("staff_unavailable", None)]
    with pytest.raises(homecare_store.Conflict, match="round_already_planned"):
        _round(db, actor, facility, unit, staff_id=actor, start_time="10:00")
    assert db.execute("SELECT count(*) FROM visit_rounds").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM visits WHERE round_id IS NOT NULL").fetchone()[0] == 2
    assert homecare_api.error_body(homecare_store.Conflict("round_already_planned")) == {"error": "round_already_planned"}
    # An edit cannot move a round onto the start time of another planned round of the same place and day.
    later = _round(db, actor, facility, unit, staff_id=actor, start_time="14:00")["record"]
    with pytest.raises(homecare_store.Conflict, match="round_already_planned"):
        _write(db, "round.update", {"id": later["round_id"], "expected_version": later["version"],
                                    "values": {"start_time": "10:00"}}, actor)
    assert db.execute("SELECT start_time FROM visit_rounds WHERE round_id=?", (later["round_id"],)).fetchone()[0] == "14:00"


def test_a_moved_child_leaves_the_round_and_an_all_cancelled_round_cannot_be_completed(db):
    actor = _staff(db)
    facility, (unit,) = _facility(db, actor)
    _residents(db, actor, facility, unit, 2)
    made = _round(db, actor, facility, unit, staff_id=actor)["record"]
    moved, other = made["visits"]
    after = _write(db, "visit.update", {"id": moved["visit_id"], "expected_version": 1,
                                        "values": {"visit_date": "2026-11-30"}}, actor)["record"]
    assert after["round_id"] is None
    # The round lost a visit, so a card still showing the old version is refused.
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        _write(db, "round.complete", {"id": made["round_id"], "expected_version": 1}, actor)
    _write(db, "visit.update", {"id": other["visit_id"], "expected_version": 1, "values": {"status": "cancelled"}}, actor)
    with pytest.raises(ValueError, match="round_has_no_visits"):
        _write(db, "round.complete", {"id": made["round_id"], "expected_version": 2}, actor)
    assert db.execute("SELECT status FROM visits WHERE visit_id=?", (moved["visit_id"],)).fetchone()[0] == "planned"
    # A planned round with no live visit does not block a new round for the same place, day and time.
    again = _round(db, actor, facility, unit, staff_id=actor)["record"]
    assert again["round_id"] != made["round_id"]
    cancelled = _write(db, "round.cancel", {"id": made["round_id"], "expected_version": 2}, actor)["record"]
    assert cancelled["status"] == "cancelled"
    assert db.execute("SELECT status FROM visits WHERE visit_id=?", (other["visit_id"],)).fetchone()[0] == "cancelled"


def test_a_child_whose_staff_or_time_no_longer_matches_leaves_the_round(db):
    actor = _staff(db)
    clerk = _staff(db, "合成 事務", ("core.clerk",), actor=actor)
    facility, (unit,) = _facility(db, actor)
    _residents(db, actor, facility, unit, 1)
    made = _round(db, actor, facility, unit, staff_id=actor, start_time="10:00")["record"]
    child = made["visits"][0]
    changed = _write(db, "visit.update", {"id": child["visit_id"], "expected_version": 1,
                                          "values": {"staff_id": clerk}}, actor)["record"]
    assert changed["round_id"] is None
    assert db.execute("SELECT version FROM visit_rounds WHERE round_id=?", (made["round_id"],)).fetchone()[0] == 2

    again = _round(db, actor, facility, unit, staff_id=actor, start_time="11:00")["record"]
    child = again["visits"][0]
    changed = _write(db, "visit.update", {"id": child["visit_id"], "expected_version": 1,
                                          "values": {"start_time": "11:30"}}, actor)["record"]
    assert changed["round_id"] is None
    assert db.execute("SELECT version FROM visit_rounds WHERE round_id=?", (again["round_id"],)).fetchone()[0] == 2


def test_a_late_resident_joins_a_planned_round(db):
    actor = _staff(db)
    facility, (unit,) = _facility(db, actor)
    first, = _residents(db, actor, facility, unit, 1)
    made = _round(db, actor, facility, unit, staff_id=actor, start_time="10:00")["record"]
    late, = _residents(db, actor, facility, unit, 1, prefix="合成 追加")
    outside = _patient(db, actor, "合成 個人宅")
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "round.add", {"id": made["round_id"], "expected_version": 1, "values": {"patient_id": outside}}, actor)
    assert raised.value.fields == [f"patient:{outside}", "patient_id"]
    with pytest.raises(records.InvalidFields):
        _write(db, "round.add", {"id": made["round_id"], "expected_version": 1, "values": {"patient_id": first}}, actor)
    added = _write(db, "round.add", {"id": made["round_id"], "expected_version": 1, "values": {"patient_id": late}}, actor)
    assert added["record"]["version"] == 2 and added["record"]["absent"] == []
    visit = added["record"]["added"]
    assert (visit["patient_id"], visit["round_id"], visit["staff_id"], visit["start_time"], visit["kind"]) == (
        late, made["round_id"], actor, "10:00", KIND)
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        _write(db, "round.add", {"id": made["round_id"], "expected_version": 1, "values": {"patient_id": late}}, actor)


def test_unit_and_facility_end_wait_for_residents_and_residency_end_checks_its_version(db):
    actor = _staff(db)
    facility, (unit,) = _facility(db, actor)
    resident, = _residents(db, actor, facility, unit, 1)
    renamed = _write(db, "unit.update", {"id": unit, "values": {"name": "東棟", "sort_order": 2}}, actor)["record"]
    assert (renamed["name"], renamed["sort_order"], renamed["active"]) == ("東棟", 2, 1)
    with pytest.raises(homecare_store.Conflict, match="unit_in_use"):
        _write(db, "unit.update", {"id": unit, "values": {"active": 0}}, actor)
    version = _read(db, "facilities", {})["items"][0]["version"]
    with pytest.raises(homecare_store.Conflict, match="facility_in_use"):
        _write(db, "facility.update", {"id": facility, "expected_version": version, "values": {"active": 0}}, actor)
    stay = _read(db, "facilities", {})["items"][0]["residencies"][0]
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2026-01-31",
                                     "expected_version": stay["version"] + 1}, actor)
    _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2026-01-31",
                                 "expected_version": stay["version"]}, actor)
    assert _write(db, "unit.update", {"id": unit, "values": {"active": 0}}, actor)["record"]["active"] == 0
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "residency.start", {"values": {"patient_id": resident, "facility_id": facility, "unit_id": unit,
                                                  "started_on": "2026-02-01"}}, actor)
    assert raised.value.fields == ["unit_id"]
    ended = _write(db, "facility.update", {"id": facility, "expected_version": version, "values": {"active": 0}}, actor)
    assert ended["record"]["active"] == 0
    with pytest.raises(records.InvalidFields) as raised:
        _round(db, actor, facility, None)
    assert raised.value.fields == ["facility_id"]
    kinds = {row[0] for row in db.execute("SELECT kind FROM audit_events")}
    assert {"facility_unit.update", "facility.update", "residency.end"} <= kinds


def test_the_facility_list_counts_absent_residents_and_carries_birth_dates(db):
    actor = _staff(db)
    facility, (unit,) = _facility(db, actor)
    twins = [_patient(db, actor, "合成 花子", birth_date=born) for born in ("1940-01-02", "1942-03-04")]
    for patient in twins:
        _write(db, "residency.start", {"values": {"patient_id": patient, "facility_id": facility, "unit_id": unit,
                                                  "started_on": "2026-01-01"}}, actor)
    _write(db, "absence.start", {"values": {"patient_id": twins[0], "kind": "overnight", "started_on": "2026-01-02"}},
           actor)
    listed = homecare_facilities.list_facilities(db, today="2026-06-01")[0]
    assert (listed["residents"], listed["absent"]) == (2, 1)
    assert sorted(row["birth_date"] for row in listed["residencies"]) == ["1940-01-02", "1942-03-04"]
    assert {row["absence_kind"] for row in listed["residencies"]} == {"overnight", None}


class Services:
    """Stands in for the address search and the optimiser; every job is visited in the order sent."""

    def __init__(self, places):
        self.places, self.searched, self.jobs = places, [], None

    def __call__(self, request):
        if request.full_url.startswith(route.GEOCODE_URL):
            address = parse_qs(urlsplit(request.full_url).query)["q"][0]
            self.searched.append(address)
            return [{"geometry": {"coordinates": point}} for point in self.places.get(address, [])]
        self.jobs, clock, steps = json.loads(request.data)["jobs"], 9 * 3600, []
        for job in self.jobs:  # one minute's drive between stops; an early arrival waits for its window
            arrival = clock + 60
            waiting = max(0, job.get("time_windows", [[0]])[0][0] - arrival)
            steps.append({"type": "job", "id": job["id"], "arrival": arrival, "waiting_time": waiting, "duration": 60})
            clock = arrival + waiting + job["service"]
        return {"routes": [{"steps": steps}]}


def _settings(tmp_path):
    path = Path(tmp_path) / "route.json"
    path.write_text(json.dumps({"openrouteservice_key": "synthetic-key-0000", "origin_address": "合成市1-1",
                                "depart_time": "09:00"}))
    path.chmod(0o600)
    return route.RouteSettings(path)


def _plan(db, tmp_path, actor, places):
    services = Services({"合成市1-1": [[139.7, 35.6]], **places})
    return route.plan(db, _settings(tmp_path), DAY, actor=actor, fetch=services), services


def test_a_round_of_41_residents_is_one_stop_under_the_cap(db, tmp_path, monkeypatch):
    monkeypatch.setattr(route, "SERVICE_SECONDS", 60)  # 41 residents still fit in the synthetic day
    actor = _staff(db)
    facility, (unit,) = _facility(db, actor, address="合成市9-9")
    _residents(db, actor, facility, unit, 41)
    _round(db, actor, facility, unit, staff_id=actor)
    result, services = _plan(db, tmp_path, actor, {"合成市9-9": [[139.79, 35.69]]})
    assert len(result["stops"]) == 1 and result["stops"][0]["visits"] == 41
    homes = [_patient(db, actor, f"合成 自宅{n}", address=f"合成町{n}") for n in range(40)]
    for patient in homes:
        _write(db, "visit.create", {"values": {"patient_id": patient, "kind": KIND, "visit_date": DAY}}, actor)
    with pytest.raises(ValueError, match="too_many_stops"):
        _plan(db, tmp_path, actor, {})


def test_a_facility_without_address_uses_the_first_resident_that_has_one(db, tmp_path):
    actor = _staff(db)
    facility, (unit,) = _facility(db, actor)
    _residents(db, actor, facility, unit, 1, prefix="合成 住所なし")
    _residents(db, actor, facility, unit, 1, prefix="合成 住所あり", address="合成市5-5")
    _round(db, actor, facility, unit, staff_id=actor)
    result, services = _plan(db, tmp_path, actor, {"合成市5-5": [[139.75, 35.65]]})
    assert len(result["stops"]) == 1 and result["unlocated"] == [] and services.searched == ["合成市1-1", "合成市5-5"]


def test_two_rounds_at_one_facility_are_two_stops_with_one_lookup(db, tmp_path):
    actor = _staff(db)
    facility, (north, south) = _facility(db, actor, units=("北棟", "南棟"), address="合成市9-9")
    _residents(db, actor, facility, north, 2, prefix="合成 北")
    _residents(db, actor, facility, south, 2, prefix="合成 南")
    _round(db, actor, facility, north, staff_id=actor, start_time="10:00")
    _round(db, actor, facility, south, staff_id=actor, start_time="14:00")
    result, services = _plan(db, tmp_path, actor, {"合成市9-9": [[139.79, 35.69]]})
    assert len(result["stops"]) == 2 and services.searched.count("合成市9-9") == 1


def test_twelve_residents_and_five_homes_are_six_stops_and_a_single_resident_visit_uses_the_facility(db, tmp_path):
    actor = _staff(db)
    facility, (unit,) = _facility(db, actor, address="合成市9-9")
    residents = _residents(db, actor, facility, unit, 12, address="合成市の居室")
    _round(db, actor, facility, unit, staff_id=actor, start_time="13:00")
    homes = [_patient(db, actor, f"合成 自宅{n}", address=f"合成町{n}") for n in range(5)]
    for patient in homes:
        _write(db, "visit.create", {"values": {"patient_id": patient, "kind": KIND, "visit_date": DAY}}, actor)
    places = {"合成市9-9": [[139.79, 35.69]], **{f"合成町{n}": [[139.7 + n / 100, 35.7]] for n in range(5)}}
    result, services = _plan(db, tmp_path, actor, places)
    assert len(result["stops"]) == 6 and len(services.jobs) == 6
    _write(db, "visit.create", {"values": {"patient_id": residents[0], "kind": KIND, "visit_date": DAY}}, actor)
    result, services = _plan(db, tmp_path, actor, places)
    assert len(result["stops"]) == 7 and result["unlocated"] == []
    assert "合成市の居室" not in services.searched  # the resident's own visit goes to the facility's place
    assert services.searched.count("合成市9-9") == 0  # the building is already stored from the first plan

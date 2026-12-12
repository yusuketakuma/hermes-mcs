"""職員の稼働と週の回数の確認表示: 稼働外の警告・1日の目安・週40回の集計 — 完全合成。"""
import datetime

import pytest

import homecare_availability as availability
import homecare_catalog
import homecare_records
import homecare_store
import homecare_visits
import pharmacy_counting

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    conn = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield conn
    conn.close()


@pytest.fixture
def world(db):
    actor = homecare_records.create(db, "staff", {"name": "合成 職員", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    return actor, pid


def test_defaults_and_write_with_version(db, world):
    actor, _ = world
    assert availability.of_staff(db, actor)["daily_target"] == 8
    with homecare_store.transaction(db):
        availability.set_tx(db, actor, {"weekdays": "1,2,3", "start_time": "10:00", "end_time": "16:00",
                                        "daily_target": 5}, expected_version=0, actor=actor)
    row = availability.of_staff(db, actor)
    assert row["weekdays"] == "1,2,3" and row["daily_target"] == 5 and row["version"] == 1
    with pytest.raises(homecare_store.Conflict):
        with homecare_store.transaction(db):
            availability.set_tx(db, actor, {"weekdays": "1", "start_time": "10:00", "end_time": "16:00",
                                            "daily_target": 5}, expected_version=0, actor=actor)


def test_outside_availability_warnings(db, world):
    actor, pid = world
    with homecare_store.transaction(db):
        availability.set_tx(db, actor, {"weekdays": "0", "start_time": "09:00", "end_time": "17:00",
                                        "daily_target": 2}, expected_version=0, actor=actor)
    # find a Monday (weekday 0) and a Tuesday
    monday = datetime.date.today() + datetime.timedelta(days=(7 - datetime.date.today().weekday()) % 7 or 7)
    tuesday = monday + datetime.timedelta(days=1)
    inside = {"staff_id": actor, "visit_date": monday.isoformat(), "start_time": "10:00", "status": "planned"}
    assert availability.warnings_for_visit(db, inside) == []
    outside_day = {"staff_id": actor, "visit_date": tuesday.isoformat(), "start_time": "10:00", "status": "planned"}
    codes = [w["code"] for w in availability.warnings_for_visit(db, outside_day)]
    assert "outside_working_day" in codes
    outside_hours = {"staff_id": actor, "visit_date": monday.isoformat(), "start_time": "18:00", "status": "planned"}
    assert "outside_working_hours" in [w["code"] for w in availability.warnings_for_visit(db, outside_hours)]


def test_over_daily_target_and_week40_counts(db, world):
    actor, pid = world
    monday = datetime.date.today() + datetime.timedelta(days=(7 - datetime.date.today().weekday()) % 7 or 7)
    with homecare_store.transaction(db):
        availability.set_tx(db, actor, {"weekdays": "0,1,2,3,4,5,6", "start_time": "00:00", "end_time": "23:59",
                                        "daily_target": 1}, expected_version=0, actor=actor)
    for index, hour in enumerate(("09:00", "10:00")):
        homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                              "visit_date": monday.isoformat(), "start_time": hour, "status": "planned"},
                               actor=actor)
    warning = availability.warnings_for_visit(db, {"staff_id": actor, "visit_date": monday.isoformat(),
                                                   "start_time": "11:00", "status": "planned"})
    assert any(w["code"] == "over_daily_target" for w in warning)
    # week-40 counting counts done visits in the counting kinds per staff
    visit = db.execute("SELECT visit_id,version FROM visits WHERE start_time='09:00'").fetchone()
    homecare_visits.update(db, REGISTRY, visit["visit_id"], {"status": "done"}, expected_version=visit["version"], actor=actor)
    counts = pharmacy_counting.staff_week_counts(db, REGISTRY.module("pharmacy"), monday.isoformat())
    assert counts["per_staff"].get(actor) == 1 and counts["limit"] == 40


@pytest.mark.parametrize("values, field", [
    ({"weekdays": "03"}, "weekdays"), ({"weekdays": "0,12"}, "weekdays"), ({"weekdays": "0,"}, "weekdays"),
    ({"start_time": "29:00"}, "start_time"), ({"end_time": "24:00"}, "start_time")])
def test_weekdays_and_clock_times_are_checked_as_a_whole(db, world, values, field):
    actor, _ = world
    with pytest.raises(homecare_records.InvalidFields) as error:
        with homecare_store.transaction(db):
            availability.set_tx(db, actor, {"weekdays": "0,1", "start_time": "09:00", "end_time": "17:00",
                                            "daily_target": 5, **values}, expected_version=0, actor=actor)
    assert error.value.fields == [field]


def test_writing_availability_needs_an_active_actor(db, world):
    actor, _ = world
    with pytest.raises(ValueError, match="actor_required"):
        with homecare_store.transaction(db):
            availability.set_tx(db, actor, dict(availability.DEFAULTS), expected_version=0, actor=None)


def test_visit_move_preview_reads_warnings_without_writing(db, world):
    import homecare_api
    actor, pid = world
    with homecare_store.transaction(db):
        availability.set_tx(db, actor, {"weekdays": "0", "start_time": "09:00", "end_time": "17:00",
                                        "daily_target": 2}, expected_version=0, actor=actor)
    monday = datetime.date.today() + datetime.timedelta(days=(7 - datetime.date.today().weekday()) % 7 or 7)
    tuesday = monday + datetime.timedelta(days=1)
    created = homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                                    "visit_date": monday.isoformat(), "start_time": "10:00"},
                                     actor=actor)
    # moving to Tuesday warns about the working day; nothing is written
    answer = homecare_api.read(db, "visit-move-preview",
                               {"id": str(created["visit_id"]), "visit_date": tuesday.isoformat(),
                                "staff_id": str(actor), "start_time": "10:00"},
                               registry=REGISTRY, mcs_patients=[])
    assert "outside_working_day" in [w["code"] for w in answer["warnings"]]
    row = homecare_visits.visit(db, created["visit_id"])
    assert row["visit_date"] == monday.isoformat() and row["version"] == created["version"]
    # omitting the new values previews the visit as it stands: no warning on Monday
    answer = homecare_api.read(db, "visit-move-preview", {"id": str(created["visit_id"])},
                               registry=REGISTRY, mcs_patients=[])
    assert "outside_working_day" not in [w["code"] for w in answer["warnings"]]

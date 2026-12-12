"""患者の都合: 曜日・時間帯の希望と予定への警告 — 完全合成。"""
import datetime

import pytest

import homecare_catalog
import homecare_preferences as preferences
import homecare_records
import homecare_store

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 職員", "qualifications": []}, actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def test_set_and_warnings(world):
    db, actor, pid = world
    with homecare_store.transaction(db):
        preferences.set_tx(db, pid, {"preferred_weekdays": "1,3", "preferred_start": "10:00", "preferred_end": "16:00",
                                     "avoid_note": ""}, expected_version=0, actor=actor)
    monday = datetime.date.today() + datetime.timedelta(days=(7 - datetime.date.today().weekday()) % 7 or 7)
    tuesday = monday + datetime.timedelta(days=1)
    inside = {"patient_id": pid, "visit_date": tuesday.isoformat(), "start_time": "11:00", "status": "planned"}
    assert preferences.warnings_for_visit(db, inside) == []
    outside_day = {"patient_id": pid, "visit_date": monday.isoformat(), "start_time": "11:00", "status": "planned"}
    assert "outside_preferred_day" in [w["code"] for w in preferences.warnings_for_visit(db, outside_day)]
    early = {"patient_id": pid, "visit_date": tuesday.isoformat(), "start_time": "08:00", "status": "planned"}
    assert "before_preferred_hours" in [w["code"] for w in preferences.warnings_for_visit(db, early)]


@pytest.mark.parametrize("values, field", [
    ({"preferred_weekdays": "03"}, "preferred_weekdays"), ({"preferred_weekdays": "0,12"}, "preferred_weekdays"),
    ({"preferred_start": "29:00"}, "preferred_start")])
def test_weekdays_and_clock_times_are_checked_as_a_whole(world, values, field):
    db, actor, pid = world
    with pytest.raises(homecare_records.InvalidFields) as error:
        with homecare_store.transaction(db):
            preferences.set_tx(db, pid, values, expected_version=0, actor=actor)
    assert error.value.fields == [field]


def test_writing_preferences_needs_an_active_actor(world):
    db, _, pid = world
    with pytest.raises(ValueError, match="actor_required"):
        with homecare_store.transaction(db):
            preferences.set_tx(db, pid, {"preferred_weekdays": "1"}, expected_version=0, actor=None)

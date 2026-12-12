"""空きの検索: 稼働の時間帯から予定と訪問以外の予定を引いた窓 — 完全合成。所要時間は60分の目安。"""
import datetime

import pytest

import homecare_catalog
import homecare_records
import homecare_schedule
import homecare_store
import homecare_visits

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def world(tmp_path):
    db = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    actor = homecare_records.create(db, "staff", {"name": "合成 職員", "qualifications": ["pharmacy.pharmacist"]},
                                    actor=None, registry=REGISTRY)["staff_id"]
    pid = homecare_records.create(db, "patient", {"name": "合成 患者", "phone": "0"}, actor=actor, registry=REGISTRY)["patient_id"]
    yield db, actor, pid
    db.close()


def test_windows_around_visits(world):
    db, actor, pid = world
    monday = datetime.date.today() + datetime.timedelta(days=(7 - datetime.date.today().weekday()) % 7 or 7)
    day = monday.isoformat()
    result = homecare_schedule.free_slots(db, REGISTRY, day, 30)
    assert actor in result["staff"] and result["staff"][actor][0]["start"] == "09:00"
    homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                          "visit_date": day, "start_time": "10:00", "status": "planned"}, actor=actor)
    windows = homecare_schedule.free_slots(db, REGISTRY, day, 30)["staff"][actor]
    assert windows[0]["start"] == "09:00" and windows[0]["end"] == "10:00"
    assert windows[1]["start"] == "11:00"
    assert actor not in homecare_schedule.free_slots(db, REGISTRY, day, 600)["staff"]


def test_blocking_events_close_the_day(world):
    db, actor, pid = world
    monday = datetime.date.today() + datetime.timedelta(days=(7 - datetime.date.today().weekday()) % 7 or 7)
    day = monday.isoformat()
    homecare_schedule.create(db, REGISTRY, {"staff_id": actor, "kind": "core.leave", "event_date": day,
                                            "all_day": True, "title": "休み"}, actor=actor)
    assert actor not in homecare_schedule.free_slots(db, REGISTRY, day, 30)["staff"]

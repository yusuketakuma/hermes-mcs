"""渡した記録: 追記と打ち消し、「渡した後に変わった相手」、刷ったが記録のない数 — 完全合成。"""
import datetime

import pytest

import homecare_catalog
import homecare_handovers as handovers
import homecare_records
import homecare_recipient_schedules as recipient_schedules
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


def _month():
    today = datetime.date.today()
    return f"{today.year:04d}-{today.month:02d}"


def _visit(db, actor, pid, day, time_):
    return homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                                 "visit_date": day, "start_time": time_, "status": "planned"}, actor=actor)


def test_record_and_changed_listing(world):
    db, actor, pid = world
    month = _month()
    day = datetime.date.today().isoformat()
    visit = _visit(db, actor, pid, day, "10:00")
    recipient_schedules.issue(db, REGISTRY, "patient", pid, month, actor=actor)
    # 刷ったが渡した記録がない → 数だけ出る
    result = handovers.changed_after_handover(db, REGISTRY, month)
    assert result["unrecorded_count"] == 1 and result["changed"] == []
    # 渡した記録を足すと数が消える。予定が変わっていないので一覧には出ない
    handovers.record(db, REGISTRY, {"recipient_type": "patient", "recipient_id": pid, "month": month,
                                    "method": "hand", "handed_on": day, "note": ""}, actor=actor)
    result = handovers.changed_after_handover(db, REGISTRY, month)
    assert result["unrecorded_count"] == 0 and result["changed"] == []
    # 渡した後に予定が変わると一覧に出る
    homecare_visits.update(db, REGISTRY, visit["visit_id"], {"start_time": "15:00"},
                           expected_version=visit["version"], actor=actor)
    result = handovers.changed_after_handover(db, REGISTRY, month)
    assert any(row["recipient_id"] == pid for row in result["changed"])
    # 電話で変更を伝えた記録（今の版に結ぶ）を足すと一覧から外れる
    handovers.record(db, REGISTRY, {"recipient_type": "patient", "recipient_id": pid, "month": month,
                                    "method": "phone", "handed_on": day, "note": ""}, actor=actor)
    result = handovers.changed_after_handover(db, REGISTRY, month)
    assert result["changed"] == []


def test_reversal_keeps_original(world):
    db, actor, pid = world
    month = _month()
    day = datetime.date.today().isoformat()
    _visit(db, actor, pid, day, "10:00")
    first = handovers.record(db, REGISTRY, {"recipient_type": "patient", "recipient_id": pid, "month": month,
                                            "method": "fax", "handed_on": day, "note": ""}, actor=actor)
    with homecare_store.transaction(db):
        handovers.reverse_tx(db, first["handover_id"], actor=actor)
    rows = db.execute("SELECT count(*) AS n FROM schedule_handovers").fetchone()["n"]
    assert rows == 2  # 元の行は残り、打ち消しの行が足される
    active = handovers._active_handovers(db, month)
    assert active == []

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
    return homecare_visits.site_today()[:7]


def _visit(db, actor, pid, day, time_):
    return homecare_visits.create(db, REGISTRY, {"patient_id": pid, "staff_id": actor, "kind": "pharmacy.home_visit",
                                                 "visit_date": day, "start_time": time_, "status": "planned"}, actor=actor)


def test_record_and_changed_listing(world):
    db, actor, pid = world
    month = _month()
    day = homecare_visits.site_today()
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
    day = homecare_visits.site_today()
    _visit(db, actor, pid, day, "10:00")
    first = handovers.record(db, REGISTRY, {"recipient_type": "patient", "recipient_id": pid, "month": month,
                                            "method": "fax", "handed_on": day, "note": ""}, actor=actor)
    with homecare_store.transaction(db):
        handovers.reverse_tx(db, first["handover_id"], actor=actor)
    rows = db.execute("SELECT count(*) AS n FROM schedule_handovers").fetchone()["n"]
    assert rows == 2  # 元の行は残り、打ち消しの行が足される
    active = handovers._active_handovers(db, month)
    assert active == []



def _values(pid, month, day, **extra):
    return {"recipient_type": "patient", "recipient_id": pid, "month": month, "method": "hand", "handed_on": day,
            "note": "", **extra}


def test_a_reversal_is_made_once_and_never_reversed_itself(world):
    db, actor, pid = world
    month, day = _month(), homecare_visits.site_today()
    first = handovers.record(db, REGISTRY, _values(pid, month, day), actor=actor)
    reversal = handovers.reverse(db, first["handover_id"], actor=actor)
    assert reversal["reverses"] == first["handover_id"] and reversal["hash"] == first["hash"]
    with pytest.raises(homecare_store.Conflict, match="already_reversed"):
        handovers.reverse(db, first["handover_id"], actor=actor)
    with pytest.raises(homecare_store.Conflict, match="not_reversible"):
        handovers.reverse(db, reversal["handover_id"], actor=actor)
    with pytest.raises(ValueError, match="not_found"):
        handovers.reverse(db, 999, actor=actor)


def test_the_client_cannot_choose_the_hash_or_a_reversal(world):
    db, actor, pid = world
    month, day = _month(), homecare_visits.site_today()
    first = handovers.record(db, REGISTRY, _values(pid, month, day), actor=actor)
    for extra in ({"hash": "0" * 24}, {"reverses": first["handover_id"]}):
        with pytest.raises(homecare_records.InvalidFields) as error:
            handovers.record(db, REGISTRY, _values(pid, month, day, **extra), actor=actor)
        assert error.value.fields == ["values"]
    assert first["hash"] == recipient_schedules._hash(recipient_schedules.rows(db, REGISTRY, "patient", pid, month))


@pytest.mark.parametrize("field, value", [("handed_on", "20260101"), ("handed_on", "2026-02-30"),
                                          ("handed_on", "future"), ("month", "2026-13"), ("month", "2026-1")])
def test_dates_and_months_are_checked_and_a_handover_is_never_in_the_future(world, field, value):
    db, actor, pid = world
    if value == "future":
        value = (datetime.date.fromisoformat(homecare_visits.site_today()) + datetime.timedelta(days=1)).isoformat()
    with pytest.raises(homecare_records.InvalidFields) as error:
        handovers.record(db, REGISTRY, {**_values(pid, _month(), homecare_visits.site_today()), field: value},
                         actor=actor)
    assert error.value.fields == [field]


def test_an_unknown_recipient_is_not_found_and_rows_are_append_only(world):
    db, actor, pid = world
    month, day = _month(), homecare_visits.site_today()
    with pytest.raises(ValueError, match="not_found"):
        handovers.record(db, REGISTRY, _values(pid + 100, month, day), actor=actor)
    first = handovers.record(db, REGISTRY, _values(pid, month, day), actor=actor)
    for statement in ("UPDATE schedule_handovers SET note='x' WHERE handover_id=?",
                      "DELETE FROM schedule_handovers WHERE handover_id=?"):
        with pytest.raises(Exception, match="append_only"):
            db.execute(statement, (first["handover_id"],))

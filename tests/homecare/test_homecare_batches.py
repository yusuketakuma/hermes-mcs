"""Absence periods, bulk cancels as visit batches, their undo, and the same-address facility import."""
from datetime import date, timedelta

import pytest

import homecare_api
import homecare_catalog
import homecare_facilities as facilities
import homecare_records as records
import homecare_store
import homecare_visit_batches as visit_batches

REGISTRY = homecare_catalog.registry(["pharmacy"])
TODAY = "2026-06-15"
KIND = "pharmacy.home_visit"


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def _actor(db):
    return records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                          actor=None, registry=REGISTRY)["staff_id"]


def _patient(db, actor, name, **values):
    return records.create(db, "patient", {"name": name, "phone": "000-0000-0000", **values}, actor=actor,
                          registry=REGISTRY)["patient_id"]


def _write(db, op, body):
    return homecare_api.write(db, op, body, registry=REGISTRY, allowed=None, mcs_patients=list)


def _read(db, route, params):
    return homecare_api.read(db, route, params, registry=REGISTRY, mcs_patients=list)


def _cancel(db, actor, absence_id):
    """Cancel an absence's planned visits the way the screen does: preview first, then send its digest back."""
    digest = _read(db, "absence-visits", {"absence": str(absence_id)})["digest"]
    return _write(db, "absence.cancel-visits", {"actor": actor, "id": absence_id, "expected_digest": digest})


def _visit(db, actor, patient, day):
    return _write(db, "visit.create", {"actor": actor, "values": {"patient_id": patient, "kind": KIND,
                                                                  "visit_date": day}})["record"]


def _absence(db, actor, patient, started_on, ended_on=None, kind="hospital"):
    values = {"patient_id": patient, "kind": kind, "started_on": started_on}
    if ended_on:
        values["ended_on"] = ended_on
    return _write(db, "absence.start", {"actor": actor, "values": values})["record"]


def _status(db, visit_id):
    return db.execute("SELECT status FROM visits WHERE visit_id=?", (visit_id,)).fetchone()[0]


# ---------- absence rules ----------

def test_absences_refuse_only_a_real_overlap_and_can_be_created_closed(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 花子")
    later = _absence(db, actor, patient, "2026-12-20", "2026-12-25")
    assert later["ended_on"] == "2026-12-25"
    earlier = _absence(db, actor, patient, "2026-12-10", "2026-12-12")  # ends before the later one starts
    assert earlier["ended_on"] == "2026-12-12"
    for started_on, ended_on in (("2026-12-12", "2026-12-14"), ("2026-12-24", None), ("2026-12-01", "2026-12-31"),
                                 ("2026-12-13", None)):
        with pytest.raises(homecare_store.Conflict, match="already_absent"):
            _absence(db, actor, patient, started_on, ended_on)
    assert _absence(db, actor, patient, "2026-12-13", "2026-12-19")["kind"] == "hospital"
    with pytest.raises(records.InvalidFields) as raised:
        _absence(db, actor, patient, "2026-11-10", "2026-11-09")
    assert raised.value.fields == ["ended_on"]
    open_one = _absence(db, actor, patient, "2027-01-05")
    assert open_one["ended_on"] is None
    with pytest.raises(homecare_store.Conflict, match="already_absent"):
        _absence(db, actor, patient, "2027-03-01")  # an open period runs on, so a later open one overlaps it


def test_an_absence_can_be_corrected_with_a_version_check_and_audit(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 太郎")
    first = _absence(db, actor, patient, "2026-12-01", "2026-12-05")
    second = _absence(db, actor, patient, "2026-12-10")
    fixed = _write(db, "absence.update", {"actor": actor, "id": first["absence_id"], "expected_version": 1,
                                          "values": {"kind": "short_stay", "ended_on": "2026-12-08"}})["record"]
    assert (fixed["kind"], fixed["started_on"], fixed["ended_on"], fixed["version"]) == \
        ("short_stay", "2026-12-01", "2026-12-08", 2)
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        _write(db, "absence.update", {"actor": actor, "id": first["absence_id"], "expected_version": 1,
                                      "values": {"note": "古い版"}})
    with pytest.raises(homecare_store.Conflict, match="already_absent"):
        _write(db, "absence.update", {"actor": actor, "id": first["absence_id"], "expected_version": 2,
                                      "values": {"ended_on": "2026-12-10"}})
    for values, fields in (({"kind": "trip"}, ["kind"]), ({"patient_id": patient}, ["values"]),
                           ({"started_on": "2026-12-09"}, ["ended_on"])):
        with pytest.raises(records.InvalidFields) as raised:
            _write(db, "absence.update", {"actor": actor, "id": first["absence_id"], "expected_version": 2,
                                          "values": values})
        assert raised.value.fields == fields
    with pytest.raises(records.InvalidFields):
        _write(db, "absence.update", {"actor": actor, "id": first["absence_id"], "values": {"note": "版なし"}})
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "absence.end", {"actor": actor, "id": second["absence_id"], "ended_on": "2026-12-12"})
    assert raised.value.fields == ["expected_version"]
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        _write(db, "absence.end", {"actor": actor, "id": second["absence_id"], "ended_on": "2026-12-12",
                                   "expected_version": 5})
    ended = _write(db, "absence.end", {"actor": actor, "id": second["absence_id"], "ended_on": "2026-12-12",
                                       "expected_version": 1})["record"]
    assert ended["ended_on"] == "2026-12-12"
    kinds = [row[0] for row in db.execute("SELECT kind FROM audit_events WHERE kind LIKE 'absence.%' ORDER BY event_id")]
    assert kinds == ["absence.start", "absence.start", "absence.update", "absence.end"]


# ---------- bulk cancel ----------

def test_the_cancel_preview_counts_inclusive_days_and_says_an_open_period_is_open(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 次郎")
    for day in ("2026-06-09", "2026-06-10", "2026-06-12", "2026-06-14", "2026-06-15"):
        _visit(db, actor, patient, day)
    closed = _absence(db, actor, patient, "2026-06-10", "2026-06-14")
    preview = _read(db, "absence-visits", {"absence": str(closed["absence_id"])})
    assert (preview["count"], preview["first_date"], preview["last_date"], preview["open_ended"]) == \
        (3, "2026-06-10", "2026-06-14", False)
    opened = _absence(db, actor, patient, "2026-06-15")
    preview = _read(db, "absence-visits", {"absence": str(opened["absence_id"])})
    assert (preview["count"], preview["first_date"], preview["open_ended"]) == (1, "2026-06-15", True)
    empty = _absence(db, actor, _patient(db, actor, "合成 予定なし"), TODAY)
    assert _read(db, "absence-visits", {"absence": str(empty["absence_id"])})["count"] == 0
    with pytest.raises(ValueError, match="not_found"):
        _read(db, "absence-visits", {"absence": "999"})


def test_a_second_cancel_cancels_a_newly_planned_visit_and_works_again_after_a_revert(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 三郎")
    first = _visit(db, actor, patient, "2026-06-16")
    absence = _absence(db, actor, patient, TODAY, "2026-06-30")
    done = _cancel(db, actor, absence["absence_id"])["record"]
    assert done["count"] == 1 and len(done["batch_ids"]) == 1
    added = _visit(db, actor, patient, "2026-06-20")  # planned inside the period after the first cancel
    again = _cancel(db, actor, absence["absence_id"])["record"]
    assert [row["visit_id"] for row in again["visits"]] == [added["visit_id"]]
    assert _status(db, added["visit_id"]) == "cancelled"
    _write(db, "visit-batch.revert", {"actor": actor, "id": done["batch_ids"][0]})
    assert _status(db, first["visit_id"]) == "planned"
    third = _cancel(db, actor, absence["absence_id"])["record"]
    assert [row["visit_id"] for row in third["visits"]] == [first["visit_id"]]
    assert _status(db, first["visit_id"]) == "cancelled"
    nothing = _cancel(db, actor, absence["absence_id"])["record"]
    assert nothing["count"] == 0 and nothing["batch_ids"] == []
    assert db.execute("SELECT count(*) FROM visit_batches WHERE kind='core.absence'").fetchone()[0] == 3


def test_a_cancel_refuses_when_the_planned_visits_changed_after_the_preview(db):
    """The confirm cancels what the preview showed: a visit added or edited since makes it batch_stale."""
    actor = _actor(db)
    patient = _patient(db, actor, "合成 確認後")
    shown = _visit(db, actor, patient, "2026-06-16")
    absence = _absence(db, actor, patient, TODAY, "2026-06-30")
    preview = _read(db, "absence-visits", {"absence": str(absence["absence_id"])})
    added = _visit(db, actor, patient, "2026-06-20")  # planned by someone else while the dialog was open
    with pytest.raises(homecare_store.Conflict, match="batch_stale"):
        _write(db, "absence.cancel-visits", {"actor": actor, "id": absence["absence_id"],
                                             "expected_digest": preview["digest"]})
    assert _status(db, shown["visit_id"]) == "planned" and _status(db, added["visit_id"]) == "planned"
    assert db.execute("SELECT count(*) FROM visit_batches").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM visit_batch_items").fetchone()[0] == 0
    # an edit of a previewed visit (its version moves) is stale too, and writes nothing either
    edited = _read(db, "absence-visits", {"absence": str(absence["absence_id"])})
    version = db.execute("SELECT version FROM visits WHERE visit_id=?", (shown["visit_id"],)).fetchone()[0]
    _write(db, "visit.update", {"actor": actor, "id": shown["visit_id"], "values": {"note": "確認後の修正"},
                                "expected_version": version})
    events = db.execute("SELECT count(*) FROM audit_events").fetchone()[0]
    with pytest.raises(homecare_store.Conflict, match="batch_stale"):
        _write(db, "absence.cancel-visits", {"actor": actor, "id": absence["absence_id"],
                                             "expected_digest": edited["digest"]})
    assert _status(db, shown["visit_id"]) == "planned"
    assert db.execute("SELECT count(*) FROM visit_batch_items").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM audit_events").fetchone()[0] == events
    with pytest.raises(records.InvalidFields):
        _write(db, "absence.cancel-visits", {"actor": actor, "id": absence["absence_id"]})
    assert homecare_api.error_body(homecare_store.Conflict("batch_stale")) == {"error": "batch_stale"}
    fresh = _read(db, "absence-visits", {"absence": str(absence["absence_id"])})
    assert fresh["count"] == 2 and fresh["digest"] != preview["digest"]
    done = _write(db, "absence.cancel-visits", {"actor": actor, "id": absence["absence_id"],
                                                "expected_digest": fresh["digest"]})["record"]
    assert [row["visit_id"] for row in done["visits"]] == [shown["visit_id"], added["visit_id"]]


def test_more_than_200_planned_visits_are_cancelled_in_chunks_of_one_transaction(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 多数")
    start = date(2026, 7, 1)
    days = [(start + timedelta(days=offset)).isoformat() for offset in range(201)]
    for chunk in (days[:200], days[200:]):
        visit_batches.apply(db, REGISTRY, "core.series", [{"op": "create", "values": {
            "patient_id": patient, "kind": KIND, "visit_date": day}} for day in chunk], actor=actor)
    absence = _absence(db, actor, patient, days[0])
    assert _read(db, "absence-visits", {"absence": str(absence["absence_id"])})["count"] == 201
    result = _cancel(db, actor, absence["absence_id"])["record"]
    assert result["count"] == 201 and len(result["batch_ids"]) == 2
    assert db.execute("SELECT count(*) FROM visits WHERE status='planned'").fetchone()[0] == 0
    listed = _read(db, "visit-batches", {"absence": str(absence["absence_id"])})["items"]
    assert sorted(row["item_count"] for row in listed) == [1, 200]


def test_a_cancel_that_fails_part_way_leaves_every_chunk_unwritten(db, monkeypatch):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 失敗")
    start = date(2026, 7, 1)
    visit_batches.apply(db, REGISTRY, "core.series", [{"op": "create", "values": {
        "patient_id": patient, "kind": KIND, "visit_date": (start + timedelta(days=offset)).isoformat()}}
        for offset in range(200)], actor=actor)
    _visit(db, actor, patient, "2026-12-31")
    absence = _absence(db, actor, patient, "2026-07-01")
    real = visit_batches.apply_tx
    calls = []

    def second_fails(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise homecare_store.Conflict("version_conflict")
        return real(*args, **kwargs)

    monkeypatch.setattr(visit_batches, "apply_tx", second_fails)
    with pytest.raises(homecare_store.Conflict):
        _cancel(db, actor, absence["absence_id"])
    assert db.execute("SELECT count(*) FROM visits WHERE status='cancelled'").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM visit_batches WHERE kind='core.absence'").fetchone()[0] == 0


# ---------- batch routes, filters and undo ----------

def test_batch_routes_list_filter_plan_and_revert_with_their_error_codes(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 束")
    other = _patient(db, actor, "合成 別")
    inside = _visit(db, actor, patient, "2026-06-16")
    elsewhere = _visit(db, actor, other, "2026-06-17")
    absence = _absence(db, actor, patient, TODAY, "2026-06-30")
    cancel = _cancel(db, actor, absence["absence_id"])["record"]
    reassign = visit_batches.apply(db, REGISTRY, "core.reassign", [{
        "op": "update", "visit_id": elsewhere["visit_id"], "values": {"start_time": "09:00"},
        "expected_version": elsewhere["version"]}], actor=actor)["batch"]

    def ids(params):
        return [row["batch_id"] for row in _read(db, "visit-batches", params)["items"]]

    assert ids({}) == [reassign["batch_id"], cancel["batch_ids"][0]]
    assert ids({"absence": str(absence["absence_id"])}) == cancel["batch_ids"]
    assert ids({"visit": str(elsewhere["visit_id"])}) == [reassign["batch_id"]]
    assert ids({"date": "2026-06-16"}) == cancel["batch_ids"]
    assert ids({"kind": "core.reassign"}) == [reassign["batch_id"]]
    assert ids({"visit": str(inside["visit_id"]), "date": "2026-06-17"}) == []
    assert ids({"absence": "999"}) == []
    with pytest.raises(ValueError, match="bad_request"):
        _read(db, "visit-batches", {"absence": "x"})
    record = _read(db, "visit-batch", {"id": str(cancel["batch_ids"][0])})["record"]
    assert record["kind"] == "core.absence" and [row["visit_id"] for row in record["items"]] == [inside["visit_id"]]
    plan = _read(db, "visit-batch", {"id": str(cancel["batch_ids"][0]), "plan": "1"})
    assert [(row["visit_id"], row["revertible"]) for row in plan["items"]] == [(inside["visit_id"], True)]
    reverted = _write(db, "visit-batch.revert", {"actor": actor, "id": cancel["batch_ids"][0]})["record"]
    assert reverted["batch"]["status"] == "reverted" and _status(db, inside["visit_id"]) == "planned"
    with pytest.raises(homecare_store.Conflict, match="batch_already_reverted") as raised:
        _write(db, "visit-batch.revert", {"actor": actor, "id": cancel["batch_ids"][0]})
    assert homecare_api.error_body(raised.value) == {"error": "batch_already_reverted"}
    undo = _read(db, "visit-batches", {"kind": "core.revert"})["items"][0]
    with pytest.raises(homecare_store.Conflict, match="batch_revert_not_allowed") as raised:
        _write(db, "visit-batch.revert", {"actor": actor, "id": undo["batch_id"]})
    assert homecare_api.error_body(raised.value) == {"error": "batch_revert_not_allowed"}
    with pytest.raises(ValueError, match="not_found"):
        _read(db, "visit-batch", {"id": "999"})
    with pytest.raises(ValueError, match="actor_required"):
        _write(db, "visit-batch.revert", {"id": reassign["batch_id"]})
    assert homecare_api.error_body(homecare_store.Conflict("batch_nothing_to_revert")) == \
        {"error": "batch_nothing_to_revert"}


def test_a_partly_revertible_batch_stays_confirmed_and_a_second_revert_has_nothing_left(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 一部")
    first, second = _visit(db, actor, patient, "2026-06-16"), _visit(db, actor, patient, "2026-06-17")
    absence = _absence(db, actor, patient, TODAY, "2026-06-30")
    batch_id = _cancel(db, actor, absence["absence_id"])["record"]["batch_ids"][0]
    changed = db.execute("SELECT version FROM visits WHERE visit_id=?", (second["visit_id"],)).fetchone()[0]
    _write(db, "visit.update", {"actor": actor, "id": second["visit_id"], "values": {"note": "人が修正"},
                                "expected_version": changed})
    result = _write(db, "visit-batch.revert", {"actor": actor, "id": batch_id})["record"]
    assert [row["visit_id"] for row in result["reverted"]] == [first["visit_id"]]
    assert [(row["visit_id"], row["skip_reason"]) for row in result["skipped"]] == \
        [(second["visit_id"], "changed_after_batch")]
    assert result["batch"]["status"] == "confirmed" and result["batch"]["reverted_at"] is None
    assert _status(db, first["visit_id"]) == "planned" and _status(db, second["visit_id"]) == "cancelled"
    plan = _read(db, "visit-batch", {"id": str(batch_id), "plan": "1"})
    assert [row["skip_reason"] for row in plan["items"]] == ["changed_after_batch", "changed_after_batch"]
    events = db.execute("SELECT count(*) FROM audit_events WHERE kind='visit_batch.revert'").fetchone()[0]
    with pytest.raises(homecare_store.Conflict, match="batch_nothing_to_revert"):
        _write(db, "visit-batch.revert", {"actor": actor, "id": batch_id})
    assert db.execute("SELECT count(*) FROM visit_batches WHERE kind='core.revert'").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM audit_events WHERE kind='visit_batch.revert'").fetchone()[0] == events


def test_a_visit_whose_round_is_no_longer_planned_is_not_reverted(db):
    actor = _actor(db)
    facility = _write(db, "facility.create", {"actor": actor, "values": {"name": "見本ホーム"}})["record"]["facility_id"]
    patient = _patient(db, actor, "合成 巡回")
    _write(db, "residency.start", {"actor": actor, "values": {"patient_id": patient, "facility_id": facility,
                                                              "started_on": "2026-06-01"}})
    created = _write(db, "round.create", {"actor": actor, "values": {
        "facility_id": facility, "staff_id": actor, "round_date": "2026-06-16", "kind": KIND}})["record"]
    absence = _absence(db, actor, patient, TODAY, "2026-06-30")
    batch_id = _cancel(db, actor, absence["absence_id"])["record"]["batch_ids"][0]
    db.execute("UPDATE visit_rounds SET status='cancelled' WHERE round_id=?", (created["round_id"],))
    db.commit()
    plan = visit_batches.revert_plan(db, batch_id)
    assert [(row["revertible"], row["skip_reason"]) for row in plan["items"]] == [(False, "round_not_planned")]
    with pytest.raises(homecare_store.Conflict, match="batch_nothing_to_revert"):
        visit_batches.revert(db, REGISTRY, batch_id, actor=actor)
    assert visit_batches.batch(db, batch_id)["status"] == "confirmed"


def test_apply_checks_its_limit_visit_ids_and_request_keys(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 上限")
    visit = _visit(db, actor, patient, "2026-06-16")
    create = {"op": "create", "values": {"patient_id": patient, "kind": KIND, "visit_date": "2026-06-17"}}
    for operations in ([], [create] * 201, "x"):
        with pytest.raises(records.InvalidFields) as raised:
            visit_batches.apply(db, REGISTRY, "core.series", operations, actor=actor)
        assert raised.value.fields == ["operations"]
    for bad_id in (str(visit["visit_id"]), None, [visit["visit_id"]], True):
        with pytest.raises(records.InvalidFields) as raised:
            visit_batches.apply(db, REGISTRY, "core.reassign", [{"op": "update", "visit_id": bad_id,
                                                                 "values": {"note": "x"}, "expected_version": 1}],
                                actor=actor)
        assert raised.value.fields == ["operations"]
    for key in ("short", "k" * 121, 12345678):
        with pytest.raises(records.InvalidFields) as raised:
            visit_batches.apply(db, REGISTRY, "core.series", [create], actor=actor, request_key=key)
        assert raised.value.fields == ["request_key"]
    with pytest.raises(records.InvalidFields) as raised:
        visit_batches.apply(db, REGISTRY, "unknown.kind", [create], actor=actor)
    assert raised.value.fields == ["kind"]
    assert db.execute("SELECT count(*) FROM visit_batches").fetchone()[0] == 0
    ok = visit_batches.apply(db, REGISTRY, "core.series", [create], actor=actor, request_key="k" * 8)
    assert ok["reused"] is False and len(ok["visits"]) == 1


def test_batch_create_refuses_an_existing_round_id_and_keeps_no_partial_write(db):
    actor = _actor(db)
    facility = _write(db, "facility.create", {"actor": actor, "values": {"name": "見本ホーム"}})["record"]["facility_id"]
    resident = _patient(db, actor, "合成 入居")
    _write(db, "residency.start", {"actor": actor, "values": {"patient_id": resident, "facility_id": facility,
                                                              "started_on": "2026-01-01"}})
    round_id = _write(db, "round.create", {"actor": actor, "values": {"facility_id": facility, "round_date": TODAY,
                                                                      "kind": KIND}})["record"]["round_id"]
    patient = _patient(db, actor, "合成 ラウンド拒否")
    before = db.execute("SELECT count(*) FROM visits").fetchone()[0]
    with pytest.raises(records.InvalidFields) as raised:
        visit_batches.apply(db, REGISTRY, "core.series", [
            {"op": "create", "values": {"patient_id": patient, "kind": KIND, "visit_date": "2026-06-16"}},
            {"op": "create", "values": {"patient_id": patient, "kind": KIND, "visit_date": "2026-06-17",
                                        "round_id": round_id}}], actor=actor)
    assert raised.value.fields == ["operations"] and raised.value.batch_index == 2
    # The first visit was written before the second operation was refused; the transaction rolled both back.
    assert db.execute("SELECT count(*) FROM visits").fetchone()[0] == before
    assert db.execute("SELECT count(*) FROM visits WHERE patient_id=?", (patient,)).fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM visit_batches").fetchone()[0] == 0


# ---------- candidate import ----------

def _neighbours(db, actor):
    address = {"address": "合成県見本市1-2-3"}
    return [_patient(db, actor, name, residence=residence, **address)
            for name, residence in (("合成 一号", "見本ホーム 101"), ("合成 二号", "見本ホーム 102"),
                                    ("合成 別世帯", "合成マンション 3階"))]


def test_a_candidate_group_with_another_household_imports_only_the_checked_patients(db):
    actor = _actor(db)
    first, second, household = _neighbours(db, actor)
    group = _read(db, "facility-candidates", {})["items"][0]
    assert {row["patient_id"] for row in group["patients"]} == {first, second, household}
    assert group["residence_prefix"] == ""  # the other household's residence shares no common start
    answer = _write(db, "facility.import", {"actor": actor, "values": {
        "facility": {"name": "見本ホーム", "address": group["address"]}, "started_on": TODAY,
        "residents": [{"patient_id": first, "room_label": "101"}, {"patient_id": second, "room_label": "102"}]}})["record"]
    assert [row["patient_id"] for row in answer["residencies"]] == [first, second] and answer["unit"] is None
    assert facilities.candidates(db) == []  # the remaining household alone is not a group
    assert db.execute("SELECT count(*) FROM patient_residencies WHERE patient_id=?", (household,)).fetchone()[0] == 0
    event = db.execute("SELECT entity_id,after_json FROM audit_events WHERE kind='facility.import'").fetchall()
    assert len(event) == 1 and event[0][0] == answer["facility"]["facility_id"]
    assert '"patient_ids": [%d, %d]' % (first, second) in event[0][1]


def test_a_candidate_import_names_a_patient_placed_or_ended_since_the_list_was_read(db):
    actor = _actor(db)
    first, second, _household = _neighbours(db, actor)
    elsewhere = _write(db, "facility.create", {"actor": actor, "values": {"name": "合成施設"}})["record"]["facility_id"]
    _write(db, "residency.start", {"actor": actor, "values": {"patient_id": second, "facility_id": elsewhere,
                                                              "started_on": "2026-06-01"}})
    values = {"facility": {"name": "見本ホーム"}, "started_on": TODAY, "unit_name": "2階",
              "residents": [{"patient_id": first}, {"patient_id": second}]}
    with pytest.raises(homecare_store.Conflict, match="already_resident") as raised:
        _write(db, "facility.import", {"actor": actor, "values": values})
    assert homecare_api.error_body(raised.value) == {"error": "already_resident", "fields": [f"residents.{second}"]}
    current = records.get(db, "patient", first)
    records.update(db, "patient", first, {"status": "ended"}, expected_version=current["version"], actor=actor,
                   registry=REGISTRY)
    values["residents"] = [{"patient_id": first}]
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "facility.import", {"actor": actor, "values": values})
    assert raised.value.fields == [f"residents.{first}"]
    assert db.execute("SELECT count(*) FROM facilities").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM facility_units").fetchone()[0] == 0


def test_a_candidate_import_refuses_different_or_empty_addresses_without_any_write(db):
    actor = _actor(db)
    first = _patient(db, actor, "合成 一号", address="合成県見本市1-2-3")
    second = _patient(db, actor, "合成 二号", address="合成県見本市4-5-6")
    no_address = [_patient(db, actor, "合成 住所なし1"), _patient(db, actor, "合成 住所なし2")]
    for residents in ([first, second], no_address):
        with pytest.raises(records.InvalidFields) as raised:
            _write(db, "facility.import", {"actor": actor, "values": {
                "facility": {"name": "見本ホーム"}, "unit_name": "1階", "started_on": TODAY,
                "residents": [{"patient_id": patient} for patient in residents]}})
        assert raised.value.fields == ["residents"]
    for table in ("facilities", "facility_units", "patient_residencies"):
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM audit_events WHERE kind LIKE 'facility%' OR kind LIKE 'residency%'"
                      ).fetchone()[0] == 0

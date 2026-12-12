"""Facilities, units and dated residencies: the write path, the shared resident-on-day rule and the scope API."""
import sqlite3

import pytest

import homecare_api
import homecare_catalog
import homecare_facilities as facilities
import homecare_links as links
import homecare_records as records
import homecare_scope
import homecare_store
import homecare_visit_batches as visit_batches

REGISTRY = homecare_catalog.registry(["pharmacy"])
TODAY = "2026-06-15"


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def _actor(db):
    return records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                          actor=None, registry=REGISTRY)["staff_id"]


def _patient(db, actor, name):
    return records.create(db, "patient", {"name": name, "phone": "000-0000-0000"}, actor=actor,
                          registry=REGISTRY)["patient_id"]


def _write(db, op, body):
    return homecare_api.write(db, op, body, registry=REGISTRY, allowed=None, mcs_patients=list)


def _cancel(db, actor, absence_id):
    digest = homecare_api.read(db, "absence-visits", {"absence": str(absence_id)}, registry=REGISTRY,
                               mcs_patients=list)["digest"]
    return _write(db, "absence.cancel-visits", {"actor": actor, "id": absence_id, "expected_digest": digest})


def _place(db, actor):
    facility = _write(db, "facility.create", {"values": {"name": "合成施設"}, "actor": actor})["record"]
    unit = _write(db, "facility-unit.create", {"values": {"facility_id": facility["facility_id"], "name": "北棟"},
                                               "actor": actor})["record"]
    return facility["facility_id"], unit["unit_id"]


def _start(db, actor, patient, facility, started_on, unit=None):
    values = {"patient_id": patient, "facility_id": facility, "started_on": started_on}
    if unit is not None:
        values["unit_id"] = unit
    return _write(db, "residency.start", {"values": values, "actor": actor})["record"]


def test_a_duplicate_unit_name_is_an_input_error_not_a_storage_failure(db):
    actor = _actor(db)
    facility, _unit = _place(db, actor)
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "facility-unit.create", {"values": {"facility_id": facility, "name": "北棟"}, "actor": actor})
    assert raised.value.fields == ["name"]
    assert homecare_api.error_body(raised.value) == {"error": "invalid_fields", "fields": ["name"]}
    other = _write(db, "facility.create", {"values": {"name": "合成施設2"}, "actor": actor})["record"]
    assert _write(db, "facility-unit.create", {"values": {"facility_id": other["facility_id"], "name": "北棟"},
                                               "actor": actor})["record"]["name"] == "北棟"


def test_residency_write_path_validates_audits_and_keeps_one_residency_at_a_time(db):
    actor = _actor(db)
    facility, unit = _place(db, actor)
    elsewhere = _write(db, "facility.create", {"values": {"name": "合成施設2"}, "actor": actor})["record"]["facility_id"]
    patient = _patient(db, actor, "合成 入居")
    with pytest.raises(ValueError, match="actor_required"):
        _start(db, None, patient, facility, TODAY)
    for bad, fields in (({"started_on": "2026-02-31"}, ["started_on"]), ({"unit_id": "x"}, ["unit_id"]),
                        ({"note": "x" * 201}, ["note"]), ({"room": "1"}, ["values"])):
        values = {"patient_id": patient, "facility_id": facility, "started_on": TODAY, **bad}
        with pytest.raises(records.InvalidFields) as raised:
            _write(db, "residency.start", {"values": values, "actor": actor})
        assert raised.value.fields == fields
    with pytest.raises(records.InvalidFields, match="invalid_fields"):
        _start(db, actor, patient, elsewhere, TODAY, unit=unit)  # the unit belongs to another facility
    with pytest.raises(ValueError, match="not_found"):
        _start(db, actor, patient, 999, TODAY)
    stay = _start(db, actor, patient, facility, "2026-06-01", unit=unit)
    moved_room = _write(db, "residency.update", {"id": stay["residency_id"], "expected_version": 1,
                                                 "values": {"room_label": "101", "round_order": 3, "note": "家族同意済み"},
                                                 "actor": actor})["record"]
    assert moved_room["room_label"] == "101" and moved_room["round_order"] == 3 and moved_room["version"] == 2
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        _write(db, "residency.update", {"id": stay["residency_id"], "expected_version": 1,
                                        "values": {"room_label": "102"}, "actor": actor})
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "residency.update", {"id": stay["residency_id"], "expected_version": 2,
                                        "values": {"unit_id": 999}, "actor": actor})
    assert raised.value.fields == ["unit_id"]
    with pytest.raises(homecare_store.Conflict, match="already_resident"):
        _start(db, actor, patient, elsewhere, TODAY)
    with pytest.raises(records.InvalidFields):
        _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2026-05-31", "expected_version": 2, "actor": actor})
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2026-06-10", "expected_version": 1,
                                     "actor": actor})
    ended = _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2026-06-10", "expected_version": 2,
                                          "actor": actor})["record"]
    assert ended["ended_on"] == "2026-06-10"
    with pytest.raises(ValueError, match="not_found"):
        _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2026-06-11", "expected_version": 3,
                                     "actor": actor})
    with pytest.raises(homecare_store.Conflict, match="already_resident"):
        _start(db, actor, patient, elsewhere, "2026-06-10")  # still there on its last day
    moved = _start(db, actor, patient, elsewhere, "2026-06-11")
    assert moved["facility_id"] == elsewhere and moved["unit_id"] is None
    kinds = [row[0] for row in db.execute("SELECT kind FROM audit_events WHERE kind LIKE 'residency.%' ORDER BY event_id")]
    assert kinds == ["residency.start", "residency.update", "residency.end", "residency.start"]
    assert homecare_api.error_body(homecare_store.Conflict("already_resident")) == {"error": "already_resident"}


def test_a_closed_stays_start_day_is_checked_against_its_own_days_only(db):
    """Moving a closed stay's first day is refused only when its own [start, end] really overlaps another stay."""
    actor = _actor(db)
    facility, _unit = _place(db, actor)
    elsewhere = _write(db, "facility.create", {"values": {"name": "合成施設2"}, "actor": actor})["record"]["facility_id"]
    patient = _patient(db, actor, "合成 入居")
    first = _start(db, actor, patient, facility, "2026-03-01")
    _write(db, "residency.end", {"id": first["residency_id"], "ended_on": "2026-04-30", "expected_version": 1,
                                 "actor": actor})
    later = _start(db, actor, patient, elsewhere, "2026-05-01")  # still open
    moved = _write(db, "residency.update", {"id": first["residency_id"], "expected_version": 2,
                                            "values": {"started_on": "2026-02-01"}, "actor": actor})["record"]
    assert (moved["started_on"], moved["ended_on"], moved["version"]) == ("2026-02-01", "2026-04-30", 3)
    # The open stay's own start still may not reach back into the closed stay's days.
    with pytest.raises(homecare_store.Conflict, match="already_resident"):
        _write(db, "residency.update", {"id": later["residency_id"], "expected_version": 1,
                                        "values": {"started_on": "2026-04-30"}, "actor": actor})
    assert _write(db, "residency.update", {"id": later["residency_id"], "expected_version": 1,
                                           "values": {"started_on": "2026-05-02"}, "actor": actor})["record"]["version"] == 2
    # A closed stay moved past its own last day is an input error, not a conflict.
    with pytest.raises(records.InvalidFields):
        _write(db, "residency.update", {"id": first["residency_id"], "expected_version": 3,
                                        "values": {"started_on": "2026-05-01"}, "actor": actor})


def test_the_table_refuses_impossible_dates_and_two_open_residencies(db):
    actor = _actor(db)
    facility, _unit = _place(db, actor)
    patient = _patient(db, actor, "合成 入居")
    insert = "INSERT INTO patient_residencies(patient_id,facility_id,started_on,ended_on) VALUES(?,?,?,?)"
    for started, ended in (("2026-13-99", None), ("2026-02-31", None), ("2026-01-01", "2026-04-31")):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (patient, facility, started, ended))
    db.execute(insert, (patient, facility, "2026-01-01", None))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(insert, (patient, facility, "2026-03-01", None))


def test_scopes_and_counts_read_residency_on_the_day(db):
    actor = _actor(db)
    facility, unit = _place(db, actor)
    current = _patient(db, actor, "合成 現在")
    leaving = _patient(db, actor, "合成 月末退去")
    arriving = _patient(db, actor, "合成 来月入居")
    left = _patient(db, actor, "合成 退去済み")
    home = _patient(db, actor, "合成 個人宅")
    _start(db, actor, current, facility, "2026-01-01", unit=unit)
    stay = _start(db, actor, leaving, facility, "2026-01-01")
    _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2026-06-30", "expected_version": 1,
                                 "actor": actor})
    _start(db, actor, arriving, facility, "2026-07-01")
    old = _start(db, actor, left, facility, "2026-01-01")
    _write(db, "residency.end", {"id": old["residency_id"], "ended_on": "2026-05-31", "expected_version": 1,
                                 "actor": actor})
    resolve = lambda scope: homecare_scope.scope_patients(db, scope, today=TODAY)  # noqa: E731
    assert resolve(f"facility:{facility}") == {current, leaving}
    assert resolve(f"unit:{unit}") == {current}
    assert resolve("home") == {arriving, left, home}
    assert homecare_scope.scope_patients(db, f"facility:{facility}", today="2026-07-01") == {current, arriving}
    listed = facilities.list_facilities(db, today=TODAY)[0]
    assert listed["residents"] == 2
    # The list shows who lives there or is about to, not who has already left.
    assert {row["patient_id"] for row in listed["residencies"]} == {current, leaving, arriving}


def test_scope_api_resolves_mine_for_the_named_actor_and_names_a_bad_scope(db):
    actor = _actor(db)
    mine = _patient(db, actor, "合成 受持")
    other = _patient(db, actor, "合成 他")
    links.link(db, mine, 11, actor=actor, reason="合成")
    links.link(db, other, 12, actor=actor, reason="合成")
    db.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by) VALUES(?,?,?,0,?)",
               (mine, actor, "pharmacy.primary_pharmacist", actor))

    def read(params):
        return homecare_api.read(db, "scope", params, registry=REGISTRY,
                                 mcs_patients=lambda: [{"project_id": 11}, {"project_id": 12}])

    answer = read({"scope": "mine", "actor": str(actor)})
    assert answer["projects"] == [11] and answer["patients"] == [mine]
    with pytest.raises(ValueError, match="actor_required") as raised:
        read({"scope": "mine"})
    assert homecare_api.error_body(raised.value) == {"error": "actor_required"}
    with pytest.raises(ValueError, match="bad_scope") as raised:
        read({"scope": "ward:1"})
    assert homecare_api.error_body(raised.value) == {"error": "bad_scope"}


def test_facility_register_contacts_and_room_order_are_recorded(db):
    actor = _actor(db)
    created = _write(db, "facility.create", {"values": {
        "name": "合成施設", "kind_code": "paid_home", "specified": "yes", "postal_code": "1234567", "address": "合成町1-1",
        "visit_cycle": "毎週火曜", "note": "午前に訪問診療"}, "actor": actor})["record"]
    assert created["kind_code"] == "paid_home" and created["specified"] == "yes" and created["version"] == 1
    changed = _write(db, "facility.update", {"id": created["facility_id"], "expected_version": 1,
                                             "values": {"visit_cycle": "月曜・木曜"}, "actor": actor})["record"]
    assert changed["visit_cycle"] == "月曜・木曜" and changed["version"] == 2
    unit = _write(db, "facility-unit.create", {"values": {"facility_id": created["facility_id"], "name": "2階",
                                                          "sort_order": 2}, "actor": actor})["record"]
    assert unit["sort_order"] == 2
    contact = _write(db, "facility-contact.create", {"values": {
        "facility_id": created["facility_id"], "role": "看護師", "phone": "000-0000-0000",
        "time_band": "平日昼"}, "actor": actor})["record"]
    assert contact["name"] == "" and contact["active"] == 1
    patient = _patient(db, actor, "合成 入居")
    stay = _start(db, actor, patient, created["facility_id"], TODAY, unit=unit["unit_id"])
    assert stay["room_label"] == "" and stay["round_order"] is None
    listed = homecare_api.read(db, "facilities", {}, registry=REGISTRY, mcs_patients=list)["items"][0]
    assert listed["address"] == "合成町1-1" and listed["contacts"][0]["role"] == "看護師"
    assert listed["units"][0]["sort_order"] == 2
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "facility.create", {"values": {"name": "合成施設2", "postal_code": "123"}, "actor": actor})
    assert raised.value.fields == ["postal_code"]


def test_a_unit_round_writes_checked_visits_for_multiple_residents_in_one_transaction(db):
    actor = _actor(db)
    facility, unit = _place(db, actor)
    first = _patient(db, actor, "合成 一")
    second = _patient(db, actor, "合成 二")
    outside = _patient(db, actor, "合成 個人宅")
    for patient, room, order in ((first, "201", 1), (second, "202", 2)):
        _write(db, "residency.start", {"values": {"patient_id": patient, "facility_id": facility, "unit_id": unit,
                                                  "started_on": "2026-06-01", "room_label": room,
                                                  "round_order": order}, "actor": actor})
    absent = _patient(db, actor, "合成 入院")
    _write(db, "residency.start", {"values": {"patient_id": absent, "facility_id": facility, "unit_id": unit,
                                              "started_on": "2026-06-01"}, "actor": actor})
    _write(db, "absence.start", {"values": {"patient_id": absent, "kind": "hospital", "started_on": TODAY},
                                 "actor": actor})
    created = _write(db, "round.create", {"values": {"facility_id": facility, "unit_id": unit, "staff_id": actor,
                                                     "round_date": TODAY, "start_time": "10:00",
                                                     "kind": "pharmacy.home_visit", "note": "訪問診療日"},
                                          "actor": actor})["record"]
    assert created["facility_id"] == facility and len(created["visits"]) == 2
    assert {row["patient_id"] for row in created["visits"]} == {first, second}
    assert all(row["round_id"] == created["round_id"] and row["kind"] == "pharmacy.home_visit"
               for row in created["visits"])
    assert db.execute("SELECT count(*) FROM audit_events WHERE kind='visit.create'").fetchone()[0] == 2
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "visit.create", {"values": {"patient_id": first, "kind": "pharmacy.home_visit", "visit_date": TODAY,
                                               "round_id": created["round_id"]}, "actor": actor})
    assert raised.value.fields == ["values"]
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "round.create", {"values": {"facility_id": facility, "unit_id": unit, "round_date": TODAY,
                                               "kind": "pharmacy.home_visit", "patient_ids": [outside]},
                                    "actor": actor})
    assert raised.value.fields == [f"patient:{outside}", "patient_ids"]
    rounds = homecare_api.read(db, "rounds", {"date": TODAY, "facility": str(facility)},
                               registry=REGISTRY, mcs_patients=list)["items"]
    assert len(rounds) == 1 and [row["room_label"] for row in rounds[0]["visits"]] == ["201", "202"]


def test_absence_periods_are_recorded_once_and_shown_on_that_days_visits(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 入院")
    started = _write(db, "absence.start", {"values": {"patient_id": patient, "kind": "hospital",
                                                      "started_on": TODAY, "note": "合成病院"}, "actor": actor})["record"]
    assert started["ended_on"] is None
    with pytest.raises(homecare_store.Conflict, match="already_absent"):
        _write(db, "absence.start", {"values": {"patient_id": patient, "kind": "overnight", "started_on": TODAY},
                                     "actor": actor})
    assert homecare_api.error_body(homecare_store.Conflict("already_absent")) == {"error": "already_absent"}
    visit = _write(db, "visit.create", {"values": {"patient_id": patient, "staff_id": actor,
                                                   "kind": "pharmacy.home_visit", "visit_date": TODAY},
                                        "actor": actor})["record"]
    day = homecare_api.read(db, "visits", {"date": TODAY}, registry=REGISTRY, mcs_patients=list)["items"]
    assert next(row for row in day if row["visit_id"] == visit["visit_id"])["absence_kind"] == "hospital"
    ended = _write(db, "absence.end", {"id": started["absence_id"], "ended_on": "2026-06-20", "expected_version": 1,
                                       "actor": actor})["record"]
    assert ended["ended_on"] == "2026-06-20" and ended["version"] == 2
    detail = homecare_api.read(db, "patient", {"patient": str(patient)}, registry=REGISTRY, mcs_patients=list)
    assert detail["absences"][0]["kind"] == "hospital"
    kinds = [row[0] for row in db.execute("SELECT kind FROM audit_events WHERE kind LIKE 'absence.%' ORDER BY event_id")]
    assert kinds == ["absence.start", "absence.end"]


def test_a_round_is_completed_or_cancelled_with_its_child_visits_in_one_transaction(db):
    actor = _actor(db)
    facility, unit = _place(db, actor)
    patient = _patient(db, actor, "合成 巡回")
    _write(db, "residency.start", {"values": {"patient_id": patient, "facility_id": facility, "unit_id": unit,
                                              "started_on": "2026-06-01"}, "actor": actor})
    values = {"facility_id": facility, "unit_id": unit, "staff_id": actor, "round_date": TODAY,
              "kind": "pharmacy.home_visit"}
    round_id = _write(db, "round.create", {"values": values, "actor": actor})["record"]["round_id"]
    done = _write(db, "round.complete", {"id": round_id, "expected_version": 1, "actor": actor})["record"]
    assert done["status"] == "done" and done["version"] == 2
    assert db.execute("SELECT count(*) FROM visits WHERE round_id=? AND status='done'", (round_id,)).fetchone()[0] == 1
    with pytest.raises(ValueError, match="round_not_planned"):
        _write(db, "round.cancel", {"id": round_id, "expected_version": 2, "actor": actor})
    other = _write(db, "round.create", {"values": {**values, "start_time": "14:00"}, "actor": actor})["record"]
    cancelled = _write(db, "round.cancel", {"id": other["round_id"], "expected_version": 1, "actor": actor})["record"]
    assert cancelled["status"] == "cancelled"
    assert db.execute("SELECT count(*) FROM visits WHERE round_id=? AND status='cancelled'",
                      (other["round_id"],)).fetchone()[0] == 1
    assert homecare_api.error_body(ValueError("round_not_planned")) == {"error": "round_not_planned"}


def test_transaction_inner_writes_fail_before_writing_outside_a_transaction(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 内側")
    calls = [
        lambda: records.create_tx(db, "patient", {"name": "合成 外"}, actor=actor, registry=REGISTRY),
        lambda: homecare_visits.create_tx(db, REGISTRY, {"patient_id": patient, "kind": "pharmacy.home_visit",
                                                         "visit_date": TODAY}, actor=actor),
        lambda: homecare_links.link_tx(db, patient, 11, actor=actor),
    ]
    import homecare_visits
    import homecare_links
    for call in calls:
        with pytest.raises(RuntimeError, match="outside transaction"):
            call()
    assert db.execute("SELECT count(*) FROM visits").fetchone()[0] == 0


def test_same_address_candidates_can_be_reviewed_and_imported_as_one_facility(db):
    actor = _actor(db)
    values = {"address": "東京都合成区1-2-3", "phone": "000-0000-0000"}
    first = records.create(db, "patient", {**values, "name": "合成 一号", "residence": "光の苑 101"},
                           actor=actor, registry=REGISTRY)["patient_id"]
    second = records.create(db, "patient", {**values, "name": "合成 二号", "residence": "光の苑 102"},
                            actor=actor, registry=REGISTRY)["patient_id"]
    items = homecare_api.read(db, "facility-candidates", {}, registry=REGISTRY, mcs_patients=list)["items"]
    assert len(items) == 1 and items[0]["residence_prefix"] == "光の苑"
    assert {row["room_label"] for row in items[0]["patients"]} == {"101", "102"}
    answer = _write(db, "facility.import", {"actor": actor, "values": {
        "facility": {"name": "光の苑", "address": "東京都合成区1-2-3"},
        "unit_name": "2階", "started_on": TODAY,
        "residents": [{"patient_id": first, "room_label": "101", "round_order": 1},
                      {"patient_id": second, "room_label": "102", "round_order": 2}]}})["record"]
    assert answer["facility"]["name"] == "光の苑" and answer["unit"]["name"] == "2階"
    assert len(answer["residencies"]) == 2
    assert facilities.candidates(db) == []
    actions = [row[0] for row in db.execute("SELECT kind FROM audit_events ORDER BY event_id")]
    assert actions.count("residency.start") == 2


def test_candidate_import_refuses_residents_at_different_addresses_without_partial_writes(db):
    actor = _actor(db)
    first = records.create(db, "patient", {"name": "合成 一号", "address": "東京都合成区1-2-3", "phone": "000-0000-0000"},
                           actor=actor, registry=REGISTRY)["patient_id"]
    second = records.create(db, "patient", {"name": "合成 二号", "address": "東京都合成区4-5-6", "phone": "000-0000-0000"},
                            actor=actor, registry=REGISTRY)["patient_id"]
    with pytest.raises(records.InvalidFields):
        _write(db, "facility.import", {"actor": actor, "values": {
            "facility": {"name": "合成施設"}, "started_on": TODAY,
            "residents": [{"patient_id": first}, {"patient_id": second}]}})
    assert db.execute("SELECT count(*) FROM facilities").fetchone()[0] == 0


def test_absence_cancels_only_planned_visits_inside_its_period(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 休止")
    inside = _write(db, "visit.create", {"actor": actor, "values": {"patient_id": patient, "kind": "pharmacy.home_visit",
                                                                    "visit_date": "2026-06-16"}})["record"]
    outside = _write(db, "visit.create", {"actor": actor, "values": {"patient_id": patient, "kind": "pharmacy.home_visit",
                                                                     "visit_date": "2026-06-20"}})["record"]
    absence = _write(db, "absence.start", {"actor": actor, "values": {"patient_id": patient, "kind": "hospital",
                                                                      "started_on": "2026-06-15"}})["record"]
    _write(db, "absence.end", {"actor": actor, "id": absence["absence_id"], "ended_on": "2026-06-18", "expected_version": 1})
    result = _cancel(db, actor, absence["absence_id"])["record"]
    assert [row["visit_id"] for row in result["visits"]] == [inside["visit_id"]]
    statuses = {row["visit_id"]: row["status"] for row in db.execute("SELECT visit_id,status FROM visits")}
    assert statuses == {inside["visit_id"]: "cancelled", outside["visit_id"]: "planned"}
    assert db.execute("SELECT count(*) FROM visit_batches WHERE kind='core.absence'").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM visit_batch_items").fetchone()[0] == 1
    again = _cancel(db, actor, absence["absence_id"])["record"]
    assert again["visits"] == []
    assert db.execute("SELECT version FROM visits WHERE visit_id=?", (inside["visit_id"],)).fetchone()[0] == 2
    assert db.execute("SELECT count(*) FROM visit_batches").fetchone()[0] == 1


def test_a_visit_batch_is_atomic_idempotent_and_reversible(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 束")
    operations = [{"op": "create", "values": {"patient_id": patient, "kind": "pharmacy.home_visit",
                                              "visit_date": "2026-06-16", "start_time": "10:00"}}]
    first = visit_batches.apply(db, REGISTRY, "core.series", operations, actor=actor, request_key="series-test-key")
    second = visit_batches.apply(db, REGISTRY, "core.series", operations, actor=actor, request_key="series-test-key")
    assert second["reused"] is True and second["batch"]["batch_id"] == first["batch"]["batch_id"]
    assert db.execute("SELECT count(*) FROM visits").fetchone()[0] == 1

    reverted = visit_batches.revert(db, REGISTRY, first["batch"]["batch_id"], actor=actor)
    assert reverted["batch"]["status"] == "reverted" and not reverted["skipped"]
    assert db.execute("SELECT status FROM visits").fetchone()[0] == "cancelled"
    assert db.execute("SELECT count(*) FROM visit_batches WHERE kind='core.revert'").fetchone()[0] == 1
    with pytest.raises(homecare_store.Conflict, match="batch_already_reverted"):
        visit_batches.revert(db, REGISTRY, first["batch"]["batch_id"], actor=actor)


def test_a_visit_batch_revert_restores_updated_values_and_skips_later_changes(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 戻し")
    created = _write(db, "visit.create", {"actor": actor, "values": {"patient_id": patient, "kind": "pharmacy.home_visit",
                                                                     "visit_date": "2026-06-16", "start_time": "10:00"}})["record"]
    applied = visit_batches.apply(db, REGISTRY, "core.reassign",
                                  [{"op": "update", "visit_id": created["visit_id"], "values": {"start_time": "11:00"},
                                    "expected_version": created["version"]}], actor=actor)
    assert db.execute("SELECT start_time FROM visits").fetchone()[0] == "11:00"
    reverted = visit_batches.revert(db, REGISTRY, applied["batch"]["batch_id"], actor=actor)
    assert not reverted["skipped"] and db.execute("SELECT start_time FROM visits").fetchone()[0] == "10:00"

    second = visit_batches.apply(db, REGISTRY, "core.reassign",
                                 [{"op": "update", "visit_id": created["visit_id"], "values": {"start_time": "12:00"},
                                   "expected_version": reverted["reverted"][0]["version"]}], actor=actor)
    _write(db, "visit.update", {"actor": actor, "id": created["visit_id"], "values": {"note": "人が修正"},
                                "expected_version": second["visits"][0]["version"]})
    plan = visit_batches.revert_plan(db, second["batch"]["batch_id"])
    assert [row["skip_reason"] for row in plan["items"]] == ["changed_after_batch"]
    with pytest.raises(homecare_store.Conflict, match="batch_nothing_to_revert"):
        visit_batches.revert(db, REGISTRY, second["batch"]["batch_id"], actor=actor)
    assert db.execute("SELECT start_time FROM visits").fetchone()[0] == "12:00"


def test_a_failed_visit_batch_leaves_no_partial_visit_or_batch(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 失敗")
    operations = [
        {"op": "create", "values": {"patient_id": patient, "kind": "pharmacy.home_visit", "visit_date": "2026-06-16"}},
        {"op": "create", "values": {"patient_id": patient, "kind": "unknown.kind", "visit_date": "2026-06-16"}}]
    with pytest.raises(records.InvalidFields) as raised:
        visit_batches.apply(db, REGISTRY, "core.series", operations, actor=actor)
    assert db.execute("SELECT count(*) FROM visits").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM visit_batches").fetchone()[0] == 0
    assert homecare_api.error_body(raised.value)["batch_index"] == 2


def test_current_residency_is_exposed_for_the_visit_day_and_patient_sheet(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 入居")
    facility, unit = _place(db, actor)
    stay = _start(db, actor, patient, facility, "2020-01-01", unit=unit)
    _write(db, "residency.update", {"id": stay["residency_id"], "expected_version": 1,
                                    "values": {"room_label": "101"}, "actor": actor})
    _write(db, "visit.create", {"actor": actor, "values": {"patient_id": patient, "kind": "pharmacy.home_visit",
                                                           "visit_date": TODAY}})

    expected = {"facility_name": "合成施設", "unit_name": "北棟", "room_label": "101", "label": "合成施設 / 北棟 / 101"}
    day = homecare_api.read(db, "visits", {"date": TODAY}, registry=REGISTRY, mcs_patients=list)["items"][0]
    assert expected.items() <= day["current_residency"].items()
    person = homecare_api.read(db, "patient", {"patient": str(patient)}, registry=REGISTRY, mcs_patients=list)["patient"]
    assert expected.items() <= person["current_residency"].items()
    sheet = homecare_api.read(db, "sheet", {"patient": str(patient)}, registry=REGISTRY, mcs_patients=list)["patient"]
    assert expected.items() <= sheet["current_residency"].items()

    assert facilities.residencies_on(db, [patient], "2020-01-01")[patient]["room_label"] == "101"
    _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2020-01-02", "expected_version": 2,
                                 "actor": actor})
    assert facilities.residencies_on(db, [patient], "2020-01-02")[patient]["room_label"] == "101"
    assert facilities.residencies_on(db, [patient], "2020-01-03") == {}


def test_each_visit_in_a_patient_list_shows_the_residency_of_its_own_day(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 退去")
    facility, unit = _place(db, actor)
    stay = _start(db, actor, patient, facility, "2020-01-01", unit=unit)
    _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2020-01-31", "expected_version": 1,
                                 "actor": actor})
    for day in ("2020-01-15", "2020-02-15"):
        _write(db, "visit.create", {"actor": actor, "values": {"patient_id": patient, "kind": "pharmacy.home_visit",
                                                               "visit_date": day}})
    items = homecare_api.read(db, "visits", {"patient": str(patient)}, registry=REGISTRY, mcs_patients=list)["items"]
    by_day = {row["visit_date"]: row["current_residency"] for row in items}
    assert by_day["2020-01-15"]["facility_name"] == "合成施設" and by_day["2020-02-15"] is None


def test_a_stay_starting_the_day_another_ends_is_the_one_shown(db):
    actor = _actor(db)
    patient = _patient(db, actor, "合成 転居")
    first, _ = _place(db, actor)
    second = _write(db, "facility.create", {"values": {"name": "合成第二施設"}, "actor": actor})["record"]["facility_id"]
    # 同じ日に終わる入居と始まる入居（取り込みなどで書かれた行）: 新しく始まる方を出す
    db.execute("INSERT INTO patient_residencies(patient_id,facility_id,started_on,ended_on) VALUES(?,?,?,?)",
               (patient, second, "2020-01-10", None))
    db.execute("INSERT INTO patient_residencies(patient_id,facility_id,started_on,ended_on) VALUES(?,?,?,?)",
               (patient, first, "2020-01-01", "2020-01-10"))
    db.commit()
    assert facilities.residencies_on(db, [patient], "2020-01-10")[patient]["facility_id"] == second
    assert facilities.residencies_on(db, [patient], "2020-01-09")[patient]["facility_id"] == first


def test_facility_kind_choices_are_enforced(db):
    actor = _actor(db)
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "facility.create", {"values": {"name": "合成施設", "kind_code": "hotel"}, "actor": actor})
    assert raised.value.fields == ["kind_code"]
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "facility.create", {"values": {"name": "合成施設", "kind": "有料老人ホーム"}, "actor": actor})
    assert raised.value.fields == ["kind"]
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "facility.create", {"values": {"name": "合成施設", "kind_code": "group_home", "kind": "合成の注"},
                                       "actor": actor})
    assert raised.value.fields == ["kind"]
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "facility.create", {"values": {"name": "合成施設", "kind_code": "group_home", "specified": "yes"},
                                       "actor": actor})
    assert raised.value.fields == ["specified"]
    with pytest.raises(records.InvalidFields) as raised:
        _write(db, "facility.create", {"values": {"name": "合成施設", "kind_code": "paid_home", "specified": "sometimes"},
                                       "actor": actor})
    assert raised.value.fields == ["specified"]
    other = _write(db, "facility.create", {"values": {"name": "合成施設", "kind_code": "other", "kind": "合成の共同住居"},
                                           "actor": actor})["record"]
    assert other["kind"] == "合成の共同住居" and other["specified"] == ""
    blank = _write(db, "facility.create", {"values": {"name": "合成施設2"}, "actor": actor})["record"]
    assert blank["kind_code"] == "" and blank["kind"] == ""


def test_meta_lists_the_facility_kind_choices(db):
    meta = homecare_api.read(db, "meta", {}, registry=REGISTRY, mcs_patients=list)
    assert meta["facility_kinds"]["group_home"] == "認知症対応型グループホーム"
    assert meta["facility_kinds"]["other"] == "その他"
    assert meta["specified_labels"] == {"yes": "あり", "no": "なし", "unknown": "不明"}
    assert meta["specified_kinds"] == ["paid_home", "serviced_housing"]


def test_the_facility_kind_columns_arrive_on_a_ledger_at_0014_and_keep_its_rows(tmp_path):
    import shutil

    import homecare_modules
    partial = tmp_path / "core-0014"
    partial.mkdir()
    for source in sorted(homecare_modules.CORE.migrations.glob("*.sql"))[:14]:
        shutil.copy(source, partial / source.name)
    path = tmp_path / "homecare.db"
    old = homecare_store.connect(path, [homecare_modules.Module("core", "共通", partial)])
    for name, kind in (("完全一致施設", "有料老人ホーム"), ("不一致施設", "老人ホーム（合成）")):
        old.execute("INSERT INTO facilities(name,kind,active,created_at,updated_at) VALUES(?,?,1,0,0)", (name, kind))
    old.execute("INSERT INTO facilities(name,kind,active,created_at,updated_at) VALUES('無登録施設','',1,0,0)")
    old.close()
    db = homecare_store.connect(path, REGISTRY.modules)
    try:
        names = [row["name"] for row in db.execute("SELECT * FROM facilities ORDER BY facility_id")]
        assert names == ["完全一致施設", "不一致施設", "無登録施設"]
        found = {row["name"]: row for row in db.execute("SELECT * FROM facilities")}
        assert found["完全一致施設"]["kind_code"] == "paid_home" and found["完全一致施設"]["kind"] == ""
        assert found["不一致施設"]["kind_code"] == "other" and found["不一致施設"]["kind"] == "老人ホーム（合成）"
        assert found["無登録施設"]["kind_code"] == "" and found["無登録施設"]["specified"] == ""
    finally:
        db.close()


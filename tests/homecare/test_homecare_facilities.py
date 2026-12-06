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
    with pytest.raises(homecare_store.Conflict, match="already_resident"):
        _start(db, actor, patient, elsewhere, TODAY)
    with pytest.raises(records.InvalidFields):
        _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2026-05-31", "actor": actor})
    ended = _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2026-06-10", "actor": actor})["record"]
    assert ended["ended_on"] == "2026-06-10"
    with pytest.raises(ValueError, match="not_found"):
        _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2026-06-11", "actor": actor})
    with pytest.raises(homecare_store.Conflict, match="already_resident"):
        _start(db, actor, patient, elsewhere, "2026-06-10")  # still there on its last day
    moved = _start(db, actor, patient, elsewhere, "2026-06-11")
    assert moved["facility_id"] == elsewhere and moved["unit_id"] is None
    kinds = [row[0] for row in db.execute("SELECT kind FROM audit_events WHERE kind LIKE 'residency.%' ORDER BY event_id")]
    assert kinds == ["residency.start", "residency.end", "residency.start"]
    assert homecare_api.error_body(homecare_store.Conflict("already_resident")) == {"error": "already_resident"}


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
    _write(db, "residency.end", {"id": stay["residency_id"], "ended_on": "2026-06-30", "actor": actor})
    _start(db, actor, arriving, facility, "2026-07-01")
    old = _start(db, actor, left, facility, "2026-01-01")
    _write(db, "residency.end", {"id": old["residency_id"], "ended_on": "2026-05-31", "actor": actor})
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

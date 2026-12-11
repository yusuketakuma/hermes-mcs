"""Conditions and allergies: registered names with their sources, the primary mark, checked-and-none markers."""
import shutil

import pytest

import homecare_api
import homecare_catalog
import homecare_conditions as conditions
import homecare_modules
import homecare_records as records
import homecare_store

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def _actor(db):
    return records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                          actor=None, registry=REGISTRY)["staff_id"]


def _patient(db, actor):
    return records.create(db, "patient", {"name": "合成 花子", "phone": "000"}, actor=actor, registry=REGISTRY)["patient_id"]


def test_conditions_are_registered_edited_primary_and_ended(db):
    actor = _actor(db)
    patient = _patient(db, actor)
    first = conditions.create_condition(db, patient, {"name": "合成型糖尿病", "source": "prescription",
                                                      "confirmed_on": "2026-01-10", "started_on": "2025-12-01"}, actor=actor)
    second = conditions.create_condition(db, patient, {"name": "合成性高血圧", "source": "doctor_document"}, actor=actor)
    rows = conditions.for_patient(db, patient)
    assert [row["name"] for row in rows] == ["合成型糖尿病", "合成性高血圧"]
    # the same name is refused once per patient
    with pytest.raises(records.InvalidFields) as error:
        conditions.create_condition(db, patient, {"name": "合成型糖尿病", "source": "other"}, actor=actor)
    assert error.value.fields == ["name"]
    # the source is always required and ends cannot precede starts
    for values, fields in (({"name": "x"}, ["source"]),
                           ({"name": "x", "source": "other", "started_on": "2026-01-01", "ended_on": "2025-12-31"}, ["ended_on"])):
        with pytest.raises(records.InvalidFields) as error:
            conditions.create_condition(db, patient, values, actor=actor)
        assert fields[0] in error.value.fields
    # exactly one primary, switched in one write
    conditions.set_primary(db, patient, first["condition_id"], actor=actor)
    assert conditions.primary(db, patient)["name"] == "合成型糖尿病"
    conditions.set_primary(db, patient, second["condition_id"], actor=actor)
    assert conditions.primary(db, patient)["name"] == "合成性高血圧"
    assert sum(1 for row in conditions.for_patient(db, patient) if row["primary_flag"]) == 1
    conditions.set_primary(db, patient, None, actor=actor)
    assert conditions.primary(db, patient) is None
    # ending makes history and drops the primary mark; the row is never deleted
    conditions.set_primary(db, patient, first["condition_id"], actor=actor)
    fresh = {row["condition_id"]: row for row in conditions.for_patient(db, patient)}
    ended = conditions.end_condition(db, first["condition_id"], "2026-03-31",
                                     expected_version=fresh[first["condition_id"]]["version"], actor=actor)
    assert ended["ended_on"] == "2026-03-31" and ended["primary_flag"] == 0
    assert conditions.primary(db, patient) is None
    rows = conditions.for_patient(db, patient)
    assert len(rows) == 2 and rows[-1]["ended_on"] == "2026-03-31"
    with pytest.raises(ValueError, match="not_found"):
        conditions.end_condition(db, first["condition_id"], "2026-04-01", expected_version=ended["version"], actor=actor)
    # edits carry the version
    fresh = {row["condition_id"]: row for row in conditions.for_patient(db, patient)}
    changed = conditions.update_condition(db, second["condition_id"], {"note": "合成メモ"},
                                          expected_version=fresh[second["condition_id"]]["version"], actor=actor)
    assert changed["note"] == "合成メモ"
    with pytest.raises(homecare_store.Conflict):
        conditions.update_condition(db, second["condition_id"], {"note": "x"}, expected_version=1, actor=actor)
    assert db.execute("SELECT count(*) FROM audit_events WHERE kind LIKE 'condition.%'").fetchone()[0] >= 5


def test_allergies_and_the_checked_none_markers(db):
    actor = _actor(db)
    patient = _patient(db, actor)
    # checking none is recorded per kind with its day
    conditions.record_none(db, patient, "allergy", "2026-01-15", actor=actor)
    state = conditions.allergies_for_patient(db, patient)
    assert state["items"] == [] and state["none"]["allergy"]["confirmed_on"] == "2026-01-15"
    assert "side_effect" not in state["none"]
    with pytest.raises(records.InvalidFields):
        conditions.record_none(db, patient, "unknown", "2026-01-15", actor=actor)
    with pytest.raises(records.InvalidFields):
        conditions.record_none(db, patient, "allergy", "not-a-date", actor=actor)
    # registering a row supersedes the none marker of its kind in one write
    row = conditions.create_allergy(db, patient, {"kind": "allergy", "cause": "合成ペニシリン", "symptom": "発疹",
                                                  "source": "patient_family", "confirmed_on": "2026-02-01"}, actor=actor)
    state = conditions.allergies_for_patient(db, patient)
    assert len(state["items"]) == 1 and "allergy" not in state["none"]
    # while rows of a kind exist, checking none is refused
    with pytest.raises(ValueError, match="allergy_rows_exist"):
        conditions.record_none(db, patient, "allergy", "2026-02-02", actor=actor)
    conditions.record_none(db, patient, "side_effect", "2026-02-02", actor=actor)  # the other kind is unaffected
    # edits keep the kind; ending keeps the row as a record
    changed = conditions.update_allergy(db, row["allergy_id"], {"symptom": "蕁麻疹"}, expected_version=1, actor=actor)
    assert changed["symptom"] == "蕁麻疹"
    with pytest.raises(records.InvalidFields):
        conditions.update_allergy(db, row["allergy_id"], {"kind": "side_effect"}, expected_version=2, actor=actor)
    for values, fields in (({"cause": "x"}, ["kind"]),
                           ({"kind": "allergy", "cause": "x"}, ["source"]),
                           ({"kind": "allergy", "cause": "x", "source": "other", "symptom": "y" * 201}, ["symptom"])):
        with pytest.raises(records.InvalidFields) as error:
            conditions.create_allergy(db, patient, values, actor=actor)
        assert fields[0] in error.value.fields
    ended = conditions.end_allergy(db, row["allergy_id"], expected_version=2, actor=actor)
    assert ended["active"] == 0
    assert conditions.allergies_for_patient(db, patient)["items"] == []
    assert db.execute("SELECT count(*) FROM audit_events WHERE kind LIKE 'allergy.%'").fetchone()[0] >= 4


def test_reads_reach_the_patient_the_sheet_and_the_visit_cards(db):
    actor = _actor(db)
    patient = _patient(db, actor)
    conditions.create_condition(db, patient, {"name": "合成型糖尿病", "source": "prescription"}, actor=actor)
    row = conditions.for_patient(db, patient)[0]
    conditions.set_primary(db, patient, row["condition_id"], actor=actor)
    conditions.create_allergy(db, patient, {"kind": "allergy", "cause": "合成ペニシリン", "source": "prescription"}, actor=actor)
    conditions.record_none(db, patient, "side_effect", "2026-01-15", actor=actor)
    homecare_api.write(db, "visit.create", {"actor": actor, "values": {
        "patient_id": patient, "kind": "pharmacy.home_visit", "visit_date": "2026-06-15"}}, registry=REGISTRY,
        allowed=None, mcs_patients=list)
    read = homecare_api.read(db, "patient", {"patient": str(patient)}, registry=REGISTRY, mcs_patients=list)
    assert read["patient"]["conditions"][0]["name"] == "合成型糖尿病"
    assert read["patient"]["allergies"]["items"][0]["cause"] == "合成ペニシリン"
    assert read["patient"]["allergies"]["none"]["side_effect"]["confirmed_on"] == "2026-01-15"
    day = homecare_api.read(db, "visits", {"date": "2026-06-15"}, registry=REGISTRY, mcs_patients=list)["items"][0]
    assert day["primary_condition"] == "合成型糖尿病"
    assert day["allergies"]["items"][0]["cause"] == "合成ペニシリン"
    sheet = homecare_api.read(db, "sheet", {"patient": str(patient)}, registry=REGISTRY, mcs_patients=list)
    assert sheet["patient"]["conditions"][0]["primary_flag"] == 1
    assert sheet["patient"]["allergies"]["items"]


def test_the_tables_arrive_on_a_ledger_at_0016_and_the_inner_writes_need_a_transaction(db, tmp_path):
    actor = _actor(db)
    patient = _patient(db, actor)
    with pytest.raises(RuntimeError):
        conditions.create_condition_tx(db, patient, {"name": "x", "source": "other"}, actor=actor)
    with pytest.raises(RuntimeError):
        conditions.create_allergy_tx(db, patient, {"kind": "allergy", "cause": "x", "source": "other"}, actor=actor)
    db.close()
    # a ledger that stopped at core-0016 gains the three tables empty and keeps opening
    partial = tmp_path / "core-0016"
    partial.mkdir()
    for source in sorted(homecare_modules.CORE.migrations.glob("*.sql"))[:16]:
        shutil.copy(source, partial / source.name)
    path = tmp_path / "legacy.db"
    old = homecare_store.connect(path, [homecare_modules.Module("core", "共通", partial)])
    old.execute("INSERT INTO staff(name,active,version,created_at,updated_at) VALUES('合成 職員',1,1,0,0)")
    old.execute("INSERT INTO patients(name,phone,status,version,created_at,updated_at) VALUES('合成 花子','000','active',1,0,0)")
    old.close()
    connection = homecare_store.connect(path, REGISTRY.modules)
    try:
        for table in ("patient_conditions", "patient_allergies", "patient_allergy_none"):
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert conditions.for_patient(connection, 1) == []
        assert conditions.allergies_for_patient(connection, 1) == {"items": [], "none": {}}
    finally:
        connection.close()


def test_an_edit_that_sets_ended_on_also_drops_the_primary_mark(db):
    actor = _actor(db)
    patient = _patient(db, actor)
    row = conditions.create_condition(db, patient, {"name": "合成症候群", "source": "other"}, actor=actor)
    conditions.set_primary(db, patient, row["condition_id"], actor=actor)
    version = conditions.primary(db, patient)["version"]
    kept = conditions.update_condition(db, row["condition_id"], {"note": "合成メモ"}, expected_version=version, actor=actor)
    assert kept["primary_flag"] == 1
    ended = conditions.update_condition(db, row["condition_id"], {"ended_on": "2026-03-31"},
                                        expected_version=kept["version"], actor=actor)
    assert ended["ended_on"] == "2026-03-31" and ended["primary_flag"] == 0
    assert conditions.primary(db, patient) is None

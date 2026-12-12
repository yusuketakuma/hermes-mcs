"""Key persons: several per patient in contact order, with the preferred-contact invariant and the migration."""
import shutil

import pytest

import homecare_api
import homecare_catalog
import homecare_keypersons as keypersons
import homecare_modules
import homecare_outputs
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


def _patient(db, actor, **extra):
    return records.create(db, "patient", {"name": "合成 花子", "phone": "000-0000-0000", **extra},
                          actor=actor, registry=REGISTRY)["patient_id"]


def test_several_key_persons_are_registered_ordered_edited_and_deactivated(db):
    actor = _actor(db)
    patient = _patient(db, actor)
    first = keypersons.create(db, patient, {"name": "合成 一夫", "relation": "夫", "phone": "111",
                                            "roles": ["urgent", "cohabiting"], "note": "夜は不可"}, actor=actor)
    second = keypersons.create(db, patient, {"name": "合成 花子娘", "relation": "長女", "phone": "222"}, actor=actor)
    assert (first["contact_order"], second["contact_order"]) == (1, 2)
    rows = keypersons.for_patient(db, patient)
    assert [row["name"] for row in rows] == ["合成 一夫", "合成 花子娘"]
    assert rows[0]["roles"] == ["cohabiting", "urgent"]
    # edits carry the shown version and keep the audit trail
    changed = keypersons.update(db, second["keyperson_id"], {"phone": "333", "roles": ["payment"]},
                                expected_version=1, actor=actor)
    assert changed["phone"] == "333" and changed["version"] == 2
    assert db.execute("SELECT count(*) FROM audit_events WHERE kind LIKE 'keyperson.%'").fetchone()[0] == 3
    # reorder swaps the contact order in one write
    keypersons.reorder(db, patient, [second["keyperson_id"], first["keyperson_id"]], actor=actor)
    assert [row["keyperson_id"] for row in keypersons.active_ordered(db, patient)] == \
        [second["keyperson_id"], first["keyperson_id"]]
    with pytest.raises(records.InvalidFields):
        keypersons.reorder(db, patient, [second["keyperson_id"]], actor=actor)
    # deactivation keeps the row but drops it from the active order (reorder bumped the versions)
    current = keypersons.for_patient(db, second["patient_id"] if "patient_id" in second else patient)
    version = {row["keyperson_id"]: row["version"] for row in current}[second["keyperson_id"]]
    keypersons.deactivate(db, second["keyperson_id"], expected_version=version, actor=actor)
    rows = keypersons.for_patient(db, patient)
    assert [row["active"] for row in rows] == [1, 0]
    assert [row["keyperson_id"] for row in keypersons.active_ordered(db, patient)] == [first["keyperson_id"]]


def test_the_cap_and_input_checks(db):
    actor = _actor(db)
    patient = _patient(db, actor)
    for index in range(10):
        keypersons.create(db, patient, {"name": f"合成 {index}"}, actor=actor)
    with pytest.raises(ValueError, match="too_many_keypersons"):
        keypersons.create(db, patient, {"name": "合成 11人目"}, actor=actor)
    for values, fields in (({"relation": "夫"}, ["name"]),
                           ({"name": "合成", "phone": "abc"}, ["phone"]),
                           ({"name": "合成", "roles": ["unknown"]}, ["roles"]),
                           ({"name": "合成", "roles": "urgent"}, ["roles"]),
                           ({"name": "合成", "unknown": 1}, ["values"])):
        with pytest.raises(records.InvalidFields) as error:
            keypersons.create(db, patient, values, actor=actor)
        assert error.value.fields == fields


def test_the_preferred_contact_invariant_is_kept_on_every_write(db):
    actor = _actor(db)
    patient = _patient(db, actor, preferred_contact="keyperson",
                       keypersons=[{"name": "合成 一夫", "relation": "夫", "phone": "111"}])
    first, = keypersons.active_ordered(db, patient)
    # the last reachable first person cannot be deactivated, edited phoneless or reordered behind a phoneless row
    with pytest.raises(ValueError, match="keyperson_required"):
        keypersons.deactivate(db, first["keyperson_id"], expected_version=1, actor=actor)
    with pytest.raises(ValueError, match="keyperson_required"):
        keypersons.update(db, first["keyperson_id"], {"phone": ""}, expected_version=1, actor=actor)
    phoneless = keypersons.create(db, patient, {"name": "合成 電話なし"}, actor=actor)
    with pytest.raises(ValueError, match="keyperson_required"):
        keypersons.reorder(db, patient, [phoneless["keyperson_id"], first["keyperson_id"]], actor=actor)
    # a second person with a phone makes reordering and deactivation safe
    keypersons.update(db, phoneless["keyperson_id"], {"phone": "222"}, expected_version=1, actor=actor)
    keypersons.deactivate(db, first["keyperson_id"], expected_version=1, actor=actor)
    assert [row["keyperson_id"] for row in keypersons.active_ordered(db, patient)] == [phoneless["keyperson_id"]]
    # switching away from keyperson releases the invariant; switching back without a reachable first person is refused
    row = records.get(db, "patient", patient)
    records.update(db, "patient", patient, {"preferred_contact": "patient", "phone": "000-0000-0000"},
                   expected_version=row["version"], actor=actor, registry=REGISTRY)
    keypersons.deactivate(db, phoneless["keyperson_id"], expected_version=2, actor=actor)
    row = records.get(db, "patient", patient)
    with pytest.raises(records.InvalidFields) as error:
        records.update(db, "patient", patient, {"preferred_contact": "keyperson"},
                       expected_version=row["version"], actor=actor, registry=REGISTRY)
    assert error.value.fields == ["preferred_contact"]


def test_a_keyperson_preferred_patient_is_created_with_rows_in_one_transaction(db):
    actor = _actor(db)
    # without rows the creation is refused and nothing is stored
    with pytest.raises(records.InvalidFields) as error:
        _patient(db, actor, preferred_contact="keyperson")
    assert error.value.fields == ["preferred_contact"]
    assert db.execute("SELECT count(*) FROM patients").fetchone()[0] == 0
    # a bad row fails the whole creation: no patient, no key person
    with pytest.raises(records.InvalidFields):
        _patient(db, actor, preferred_contact="keyperson",
                 keypersons=[{"name": "合成 一夫", "phone": "111"}, {"relation": "名前なし"}])
    assert db.execute("SELECT count(*) FROM patients").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM patient_keypersons").fetchone()[0] == 0
    patient = _patient(db, actor, preferred_contact="keyperson",
                       keypersons=[{"name": "合成 一夫", "relation": "夫", "phone": "111"},
                                   {"name": "合成 長女", "relation": "長女", "phone": "222"}])
    rows = keypersons.active_ordered(db, patient)
    assert [row["name"] for row in rows] == ["合成 一夫", "合成 長女"]
    assert [row["contact_order"] for row in rows] == [1, 2]


def test_the_first_key_person_reaches_the_patient_read_the_sheet_and_the_contact_report(db):
    actor = _actor(db)
    patient = _patient(db, actor, preferred_contact="keyperson",
                       keypersons=[{"name": "合成 一夫", "relation": "夫", "phone": "111"},
                                   {"name": "合成 長女", "relation": "長女", "phone": "222"}])
    read = homecare_api.read(db, "patient", {"patient": str(patient)}, registry=REGISTRY, mcs_patients=list)
    assert [row["name"] for row in read["patient"]["keypersons"]] == ["合成 一夫", "合成 長女"]
    assert "keyperson_name" not in read["patient"]  # the legacy columns are not read anymore
    sheet = homecare_api.read(db, "sheet", {"patient": str(patient)}, registry=REGISTRY, mcs_patients=list)
    assert sheet["patient"]["keypersons"][0]["phone"] == "111"
    homecare_api.write(db, "visit.create", {"actor": actor, "values": {
        "patient_id": patient, "kind": "pharmacy.home_visit", "visit_date": "2026-06-15"}}, registry=REGISTRY,
        allowed=None, mcs_patients=list)
    rows = homecare_outputs._daily_rows(db, REGISTRY, {"date": "2026-06-15", "staff_id": None})
    assert rows[0]["contact"][-1] == "合成 一夫 111"  # the contact report shows the first person only


def test_the_legacy_columns_become_the_first_row_and_stay_unread(tmp_path):
    partial = tmp_path / "core-0014"
    partial.mkdir()
    for source in sorted(homecare_modules.CORE.migrations.glob("*.sql"))[:14]:
        shutil.copy(source, partial / source.name)
    path = tmp_path / "homecare.db"
    old = homecare_store.connect(path, [homecare_modules.Module("core", "共通", partial)])
    old.execute("INSERT INTO staff(name,active,version,created_at,updated_at) VALUES('合成 職員',1,1,0,0)")
    old.execute("INSERT INTO patients(name,phone,keyperson_name,keyperson_relation,keyperson_phone,status,version,created_at,updated_at) "
                "VALUES('合成 花子','000','合成 一夫','夫','111','active',1,0,0)")
    old.execute("INSERT INTO patients(name,phone,status,version,created_at,updated_at) VALUES('合成 次郎','000','active',1,0,0)")
    old.close()
    db = homecare_store.connect(path, REGISTRY.modules)
    try:
        rows = keypersons.for_patient(db, 1)
        assert len(rows) == 1
        assert (rows[0]["name"], rows[0]["relation"], rows[0]["phone"], rows[0]["contact_order"]) == ("合成 一夫", "夫", "111", 1)
        assert keypersons.for_patient(db, 2) == []
        read = records.get(db, "patient", 1)
        assert "keyperson_name" not in read
        # the patient row keeps its register fields
        assert read["name"] == "合成 花子"
    finally:
        db.close()


def test_inner_writes_fail_outside_a_transaction(db):
    actor = _actor(db)
    patient = _patient(db, actor)
    with pytest.raises(RuntimeError):
        keypersons.create_tx(db, patient, {"name": "合成"}, actor=actor)
    assert db.execute("SELECT count(*) FROM patient_keypersons").fetchone()[0] == 0


def test_reorder_takes_only_integer_ids_of_this_patient(db):
    actor = _actor(db)
    patient = _patient(db, actor)
    other = _patient(db, actor, kana="ゴウセイ")
    first = keypersons.create(db, patient, {"name": "合成 一夫", "relation": "夫", "phone": "111"}, actor=actor)
    stranger = keypersons.create(db, other, {"name": "合成 他人", "relation": "夫", "phone": "333"}, actor=actor)
    assert first["keyperson_id"] == 1
    for ids in ([True], ["1"], [1, "x"], [1.0], [stranger["keyperson_id"]], [1, 1]):
        with pytest.raises(records.InvalidFields) as error:
            keypersons.reorder(db, patient, ids, actor=actor)
        assert error.value.fields == ["keypersons"]

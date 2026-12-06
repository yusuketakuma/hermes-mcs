"""Synthetic-only links between ledger patients and MCS rooms: patient rooms, facility group rooms and their reads."""
import dataclasses
import shutil
from types import SimpleNamespace

import pytest

import homecare_api
import homecare_catalog
import homecare_links as links
import homecare_mcs_context
import homecare_modules
import homecare_records as records
import homecare_store

REGISTRY = homecare_catalog.registry(["pharmacy"])
ROOMS = [{"project_id": 11, "patient_name": "合成 花子", "project_type": "patient"},
         {"project_id": 13, "patient_name": "見本ホーム", "project_type": "group"},
         {"project_id": 14, "patient_name": "合成 花子", "project_type": "group"}]


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def _staff(db):
    return records.create(db, "staff", {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]},
                          actor=None, registry=REGISTRY)["staff_id"]


def _patient(db, actor, name="合成 花子", kana="ゴウセイ ハナコ"):
    return records.create(db, "patient", {"name": name, "kana": kana, "phone": "000-0000-0000"}, actor=actor, registry=REGISTRY)["patient_id"]


def _read(db, route, **params):
    return homecare_api.read(db, route, params, registry=REGISTRY, mcs_patients=lambda: ROOMS)


def test_an_ended_link_is_not_current_anywhere(db):
    me = _staff(db)
    one = _patient(db, me)
    links.link(db, one, 11, actor=me)
    links.unlink(db, one, 11, actor=me, reason="合成の取り違え")
    assert links.current_rows(db) == [] and links.link_of(db, one) is None and links.patient_of(db, 11) is None
    assert _read(db, "linked", project="11") == {"kind": "patient_room", "patient": None, "patients": []}
    assert _read(db, "patient", patient=str(one))["mcs"] == {"project_id": None, "patient_name": None, "kind": None}
    assert homecare_mcs_context.projects(db, [11], on_date="2026-10-01") == {}


def test_mcs_context_route_reads_places_for_display_without_storing_them(db):
    me = _staff(db)
    one = _patient(db, me)
    links.link(db, one, 11, actor=me)
    answer = _read(db, "mcs-context", projects="11,13,bad")
    assert answer["projects"][11]["kind"] == "patient_room"
    scoped = homecare_api.read(db, "mcs-context", {"projects": "11,12"}, registry=REGISTRY,
                               mcs_patients=lambda: [{"project_id": 12}], followup_items=lambda ids: ())
    assert scoped["projects"] == {}
    assert answer["projects"][11]["residents"] == [
        {"patient_id": one, "name": "合成 花子", "facility_name": None, "unit_name": None,
         "room_label": "", "absence_kind": None}]
    assert 13 not in answer["projects"]


def test_a_one_resident_group_room_never_names_that_resident(db):
    me = _staff(db)
    one = _patient(db, me)
    homecare_api.write(db, "link", {"patient": one, "project": 13, "actor": me},
                       registry=REGISTRY, allowed=None, mcs_patients=lambda: ROOMS)
    assert links.patients_of(db, 13) == [one] and links.patient_of(db, 13) is None
    linked = _read(db, "linked", project="13")
    assert linked["kind"] == "facility_group" and linked["patient"] is None
    assert [row["patient_id"] for row in linked["patients"]] == [one]


def test_unlinking_one_group_member_keeps_the_others_and_the_kind_in_history(db):
    me = _staff(db)
    one, two = _patient(db, me), _patient(db, me, name="合成 太郎", kana="ゴウセイ タロウ")
    for patient in (one, two):
        links.link(db, patient, 13, actor=me, kind="facility_group")
    links.unlink(db, one, 13, actor=me, reason="合成の退去")
    assert links.residents_of(db, 13) == [two] and links.link_of(db, one) is None
    assert [(row["action"], row["kind"]) for row in links.history(db, one)] == [
        ("unlink", "facility_group"), ("link", "facility_group")]
    links.link(db, one, 11, actor=me)
    assert links.patient_of(db, 11) == one


def test_sheet_and_patient_say_a_group_link_is_shared_and_never_suggest_group_rooms(db):
    me = _staff(db)
    one, two = _patient(db, me), _patient(db, me, name="合成 太郎", kana="ゴウセイ タロウ")
    # 14 is a group room whose name happens to match: it is not a suggestion for one person.
    assert [row["project_id"] for row in _read(db, "patient", patient=str(one))["candidates"]] == [11]
    for patient in (one, two):
        links.link(db, patient, 13, actor=me, kind="facility_group")
    shared = {"project_id": 13, "patient_name": "見本ホーム", "kind": "facility_group", "residents": 2}
    assert _read(db, "patient", patient=str(one))["mcs"] == shared
    sheet = homecare_api.sheet(db, one, registry=REGISTRY, mcs_patients=lambda: ROOMS, today="2026-10-01")
    assert sheet["mcs"] == {**shared, "since": None}


def test_the_sheet_skips_a_module_without_a_sheet_part(db):
    me = _staff(db)
    one = _patient(db, me)
    partial = homecare_modules.Module("nursing", "訪問看護", api=SimpleNamespace(read=None, write=None))
    registry = homecare_modules.Registry([partial])
    sheet = homecare_api.sheet(db, one, registry=registry, mcs_patients=lambda: [], today="2026-10-01")
    assert sheet["modules"] == {}


def test_links_made_before_link_kinds_become_patient_rooms(tmp_path):
    path, folder = tmp_path / "homecare.db", tmp_path / "migrations-0011"
    folder.mkdir()
    for source in sorted(homecare_modules.CORE.migrations.glob("00*.sql"))[:11]:
        shutil.copy(source, folder / source.name)
    old = homecare_store.connect(path, [dataclasses.replace(homecare_modules.CORE, migrations=folder)])
    me = _staff(old)
    one, two = _patient(old, me), _patient(old, me, name="合成 太郎", kana="ゴウセイ タロウ")
    old.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,reason,actor_staff_id,at) VALUES"
                f"({one},11,'link','',{me},1),({two},12,'link','',{me},2),({two},12,'unlink','合成',{me},3)")
    old.close()
    db = homecare_store.connect(path, REGISTRY.modules)
    try:
        assert links.current_rows(db) == [{"patient_id": one, "project_id": 11, "action": "link", "kind": "patient_room"}]
        assert links.patient_of(db, 11) == one and links.link_of(db, two) is None
        assert {row["kind"] for row in links.history(db, two)} == {"patient_room"}
    finally:
        db.close()

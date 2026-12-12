"""Synthetic-only home-care core: modules, migrations, validation, versions, care team, links, audit and writes."""
import ast
from datetime import date, timedelta
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import time
import urllib.request
from urllib.parse import parse_qs, urlsplit

import pytest

import homecare_api
import homecare_catalog
import homecare_facilities as facilities
import homecare_links as links
import homecare_rounds as rounds
import homecare_schedule as schedule
import homecare_modules
import homecare_outputs
import homecare_records as records
import homecare_route as route
import homecare_store
import homecare_team as team
import homecare_visits as visits
import pharmacy_prescriptions as prescriptions
import local_chat_homecare as hc
import mcs_local_chat as chat

import homecare_testkit

REGISTRY = homecare_testkit.REGISTRY
first_staff = homecare_testkit.first_staff
staff = homecare_testkit.staff
patient = homecare_testkit.patient


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


def test_modules_declare_only_their_own_namespace_and_unknown_modules_are_refused():
    with pytest.raises(ValueError, match="namespace"):
        homecare_modules.Module("nursing", "訪問看護", qualifications={"pharmacy.pharmacist": "薬剤師"})
    with pytest.raises(ValueError, match="unknown_module"):
        homecare_catalog.registry(["pharmacy", "unknown"])
    assert [module.name for module in REGISTRY.modules] == ["core", "pharmacy"]
    assert REGISTRY.describe()["roles"]["pharmacy.primary_pharmacist"]["requires"] == ["pharmacy.pharmacist"]


def test_module_contract_carries_feature_declaration_slots_without_core_changes(db):
    nursing = homecare_modules.Module(
        "nursing", "訪問看護",
        outlook_kinds={"nursing.order_expiry": "指示書の期限"},
        api=SimpleNamespace(read=lambda db, route, params: {"items": []}, write=lambda db, op, body, *, actor: {}),
        notices={"nursing.order_expiry": "指示書の期限"},
        schedule_checks={"nursing.visit_frequency": "訪問回数"},
        importers={"nursing.claims": "請求データ"},
        suggesters={"nursing.schedule": "予定の候補"},
        drafters={"nursing.report": "報告の下書き"},
        outputs={"nursing.daily": "日の一覧"},
        event_kinds={"nursing.office_work": "所内業務"},
        system_actors={"nursing.import": homecare_modules.SystemActor("取込", ("visit.",))})
    registry = homecare_modules.Registry([nursing])
    described = registry.describe()
    assert described["outlook_kinds"] == {"nursing.order_expiry": "指示書の期限"}
    assert described["notices"] == {"nursing.order_expiry": "指示書の期限"}
    assert described["event_kinds"] == {"nursing.office_work": "所内業務", **{code: label for code, label in homecare_modules.CORE.event_kinds.items()}}
    assert registry.system_actor("nursing.import", "visit.create") == "取込"
    actor = first_staff(db)["staff_id"]
    row = patient(db, actor)
    sheet = homecare_api.sheet(db, row["patient_id"], registry=registry, mcs_patients=list)
    assert sheet["modules"] == {}  # sheet/outlook/tasks may be omitted until a feature issue implements them
    with pytest.raises(ValueError, match="namespace"):
        homecare_modules.Module("nursing", "訪問看護", notices={"core.notice": "coreの符号"})
    with pytest.raises(ValueError, match="namespace"):
        homecare_modules.Module("nursing", "訪問看護", outlook_kinds={"pharmacy.next_prescription": "次回処方"})


def test_system_audit_names_a_declared_actor_and_never_a_staff_member(db):
    with homecare_store.transaction(db):
        homecare_store.system_audit(db, REGISTRY, "core.import", "import.batch", 1, None,
                                    {"state": "held"}, source={"file": "合成.csv"})
    row = db.execute("SELECT actor_staff_id,system_code,source_json,after_json FROM audit_events").fetchone()
    assert row["actor_staff_id"] is None and row["system_code"] == "core.import"
    assert json.loads(row["source_json"]) == {"file": "合成.csv"}
    assert json.loads(row["after_json"]) == {"state": "held"}
    with pytest.raises(ValueError, match="unknown_system_actor"):
        homecare_store.system_audit(db, REGISTRY, "core.unknown", "import.batch", 1, None, {})


def test_enabled_modules_have_one_configured_source():
    import mcs_config
    cfg = {"mcs_login_id": "u", "notify_target": "local",
           "remote_access": {"tailnet_host": "mac.example.ts.net"},
           "homecare": {"modules": ["pharmacy"]}}
    assert not [error for error in mcs_config.validate_config(cfg)[0] if error.startswith("homecare")]
    assert homecare_catalog.configured(cfg) == ("pharmacy",)
    argv = chat.resident_argv(cfg, "/合成/root")
    assert argv.count("--homecare-module") == 1 and "pharmacy" in argv
    # A config that names no modules (every install before this setting existed) is pharmacy only, not an error.
    for unset in ({}, {"homecare": {}}, {"homecare": None}, None):
        assert homecare_catalog.configured(unset) == ("pharmacy",)
    plain = {key: value for key, value in cfg.items() if key != "homecare"}
    assert chat.resident_argv(plain, "/合成/root").count("--homecare-module") == 1
    for modules in ([], ["pharmacy", "pharmacy"], ["unknown"], "pharmacy"):
        bad = {**cfg, "homecare": {"modules": modules}}
        assert any(error.startswith("homecare") for error in mcs_config.validate_config(bad)[0])
        if modules == ["unknown"]:
            with pytest.raises(ValueError, match="unknown_module"):
                homecare_catalog.configured(bad)


def test_modules_import_only_the_core():
    """The catalog is the one place that meets the modules; the core never imports one."""
    base = Path(homecare_catalog.__file__).parent
    modules = {path.stem for path in base.glob("*/*.py")}
    core = {path.stem for path in (base / "core").glob("*.py")}
    for path in base.glob("*/*.py"):
        tree = ast.parse(path.read_text())
        names = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names] + [
            node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module]
        imported = {name.split(".")[0] for name in names} & modules  # function-level imports included
        owner = path.parent.name
        allowed = core if owner == "core" else core | {p.stem for p in path.parent.glob("*.py")}
        assert imported <= allowed, (path.name, imported - allowed)


def test_database_is_private_migrated_per_module_and_reopenable(tmp_path):
    path = tmp_path / "private" / "homecare.db"
    homecare_store.connect(path, REGISTRY.modules).close()
    assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
    again = homecare_store.connect(path, REGISTRY.modules)
    assert [tuple(row) for row in again.execute("SELECT module, number FROM schema_migrations")] == [
        ("core", 1), ("core", 2), ("core", 3), ("core", 4), ("core", 5), ("core", 6), ("core", 7), ("core", 8), ("core", 9), ("core", 10), ("core", 11), ("core", 12), ("core", 13), ("core", 14), ("core", 15), ("core", 16), ("core", 17), ("core", 18), ("core", 19), ("core", 20), ("core", 21), ("core", 22), ("core", 23), ("core", 24), ("core", 25), ("core", 26), ("core", 27), ("core", 28), ("core", 29), ("core", 30), ("core", 31), ("core", 32), ("core", 33), ("core", 34),
        ("pharmacy", 1), ("pharmacy", 2), ("pharmacy", 3), ("pharmacy", 4), ("pharmacy", 5), ("pharmacy", 6), ("pharmacy", 7), ("pharmacy", 8), ("pharmacy", 9), ("pharmacy", 10), ("pharmacy", 11), ("pharmacy", 12), ("pharmacy", 13)]
    again.close()


def test_opening_a_migrated_ledger_does_not_wait_for_a_writer(tmp_path):
    path = tmp_path / "homecare.db"
    writer = homecare_store.connect(path, REGISTRY.modules)
    writer.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        homecare_store.connect(path, REGISTRY.modules).close()
        assert time.monotonic() - started < 5
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_applied_migration_must_not_change_and_newer_database_is_refused(tmp_path):
    path = tmp_path / "homecare.db"
    homecare_store.connect(path, REGISTRY.modules).close()
    edited = tmp_path / "edited"
    edited.mkdir()
    for number, name, sql in homecare_store.migrations(homecare_modules.CORE.migrations):
        (edited / name).write_text(sql + ("\n-- edited\n" if number == 1 else ""))
    with pytest.raises(RuntimeError, match="changed"):
        homecare_store.connect(path, [homecare_modules.Module("core", "共通", edited)])
    with pytest.raises(RuntimeError, match="newer"):
        homecare_store.connect(path, [homecare_modules.Module("core", "共通", tmp_path / "none")])


def test_migrations_must_be_numbered_without_gaps(tmp_path):
    for name in ("0001_a.sql", "0003_c.sql"):
        (tmp_path / name).write_text("SELECT 1;\n")
    with pytest.raises(RuntimeError, match="gaps"):
        homecare_store.migrations(tmp_path)


def test_scope_api_intersects_homecare_resolution_with_the_launch_scope(db):
    actor = first_staff(db)["staff_id"]
    row = patient(db, actor)
    links.link(db, row["patient_id"], 11, actor=actor, reason="合成")
    def available():
        return [{"project_id": 11}, {"project_id": 12}]
    answer = homecare_api.read(db, "scope", {"scope": "all"}, registry=REGISTRY, mcs_patients=available)
    assert answer["projects"] == [11, 12] and answer["patients"] == [row["patient_id"]]
    assert answer["unlinked"] == 0 and answer["unlinked_mcs"] == 1
    one = homecare_api.read(db, "scope", {"scope": f"person:{row['patient_id']}"}, registry=REGISTRY,
                            mcs_patients=available)
    assert one["projects"] == [11] and one["patients"] == [row["patient_id"]]


def test_facilities_and_units_are_recorded(db):
    actor = first_staff(db)["staff_id"]
    facility = homecare_api.write(db, "facility.create", {"values": {"name": "合成施設"}, "actor": actor},
                                  registry=REGISTRY, allowed=None, mcs_patients=list)["record"]
    unit = homecare_api.write(db, "facility-unit.create", {"values": {"facility_id": facility["facility_id"], "name": "北棟"}, "actor": actor},
                              registry=REGISTRY, allowed=None, mcs_patients=list)["record"]
    rows = homecare_api.read(db, "facilities", {}, registry=REGISTRY, mcs_patients=list)["items"]
    assert rows[0]["name"] == "合成施設" and rows[0]["units"][0]["unit_id"] == unit["unit_id"]
    with pytest.raises(ValueError, match="invalid_fields"):
        homecare_api.write(db, "facility.create", {"values": {"name": ""}, "actor": actor},
                           registry=REGISTRY, allowed=None, mcs_patients=list)


def test_followup_item_marks_are_separate_human_state(db):
    import homecare_followups
    actor = first_staff(db)["staff_id"]
    item_id, hidden = "0123456789abcdef0123456789abcdef", "f" * 32
    asked = []

    def in_scope(ids):
        asked.append(list(ids))
        return {item: 11 for item in ids if item == item_id}

    marked = homecare_api.write(db, "followup.mark", {"item": item_id, "action": "confirmed", "actor": actor}, registry=REGISTRY,
                                allowed=None, mcs_patients=list, followup_items=in_scope)["mark"]
    assert marked["item_id"] == item_id and marked["actor_staff_id"] == actor
    rows = homecare_api.read(db, "followup-marks", {"items": f"{hidden},{item_id}"}, registry=REGISTRY,
                             mcs_patients=list, followup_items=in_scope)["items"]
    assert [(row["item_id"], row["action"], row["actor_staff_id"], row["actor_name"]) for row in rows] == [
        (item_id, "confirmed", actor, "合成 薬剤師")]
    assert asked == [[item_id], [hidden, item_id]]
    assert db.execute("SELECT kind,entity_id,after_json FROM audit_events WHERE kind='followup_item.mark'").fetchone()[0] == \
        "followup_item.mark"
    with pytest.raises(ValueError, match="bad_request"):
        homecare_followups.mark(db, item_id, "closed", actor=actor, known_items=in_scope)


def test_followup_marks_stay_inside_the_callers_mcs_scope(db):
    actor = first_staff(db)["staff_id"]
    item_id = "0123456789abcdef0123456789abcdef"

    def mark(**scope):
        return homecare_api.write(db, "followup.mark", {"item": item_id, "action": "confirmed", "actor": actor},
                                  registry=REGISTRY, allowed=None, mcs_patients=list, **scope)

    # An item that does not exist, or whose patient is outside the scope, is refused the same way and leaves no row.
    for scope in ({}, {"followup_items": lambda ids: {}}):
        with pytest.raises(ValueError, match="not_found") as raised:
            mark(**scope)
        assert homecare_api.error_body(raised.value) == {"error": "not_found"}
    assert db.execute("SELECT count(*) FROM followup_item_marks").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM audit_events WHERE kind='followup_item.mark'").fetchone()[0] == 0
    mark(followup_items=lambda ids: {item: 11 for item in ids})
    # A mark written while the patient was in scope is not returned once the scope no longer holds the item.
    for scope in ({}, {"followup_items": lambda ids: {}}):
        assert homecare_api.read(db, "followup-marks", {"items": item_id}, registry=REGISTRY, mcs_patients=list,
                                 **scope) == {"items": []}
    assert len(homecare_api.read(db, "followup-marks", {"items": item_id}, registry=REGISTRY, mcs_patients=list,
                                 followup_items=lambda ids: {item: 11 for item in ids})["items"]) == 1


def test_only_the_first_staff_member_needs_no_actor_and_becomes_administrator(db):
    me = first_staff(db, tailscale_login="Synthetic@Example.invalid")
    assert me["tailscale_login"] == "synthetic@example.invalid" and me["admin"] == 1
    assert me["qualifications"] == ["pharmacy.pharmacist"]
    with pytest.raises(ValueError, match="actor_required"):
        staff(db, None)
    clerk = staff(db, me["staff_id"])
    assert clerk["admin"] == 0
    with pytest.raises(ValueError, match="admin_required"):
        staff(db, clerk["staff_id"], name="合成 三人目")
    with pytest.raises(ValueError, match="actor_required"):
        patient(db, None)
    patient(db, clerk["staff_id"])
    events = db.execute("SELECT actor_staff_id, kind FROM audit_events ORDER BY event_id").fetchall()
    assert [tuple(row) for row in events] == [(me["staff_id"], "staff.create"), (me["staff_id"], "staff.create"),
                                             (clerk["staff_id"], "patient.create")]


@pytest.mark.parametrize("codes", [["nursing.nurse"], ["core.clerk", "core.clerk"], "core.clerk", [1]])
def test_staff_need_known_distinct_qualifications(db, codes):
    with pytest.raises(records.InvalidFields) as error:
        first_staff(db, qualifications=codes)
    assert error.value.fields == ["qualifications"]


def test_qualifications_of_a_disabled_module_survive_an_update(tmp_path):
    path = tmp_path / "homecare.db"
    db = homecare_store.connect(path, REGISTRY.modules)
    me = first_staff(db)
    core_only = homecare_modules.Registry([])
    after = records.update(db, "staff", me["staff_id"], {"kana": "ゴウセイ"}, expected_version=1,
                           actor=me["staff_id"], registry=core_only)
    assert after["qualifications"] == ["pharmacy.pharmacist"]
    db.close()


@pytest.mark.parametrize("values, fields", [
    ({"name": " "}, ["name"]),
    ({"phone": "abc"}, ["phone"]),
    ({"postal_code": "1234"}, ["postal_code"]),
    ({"birth_date": "2026/01/01"}, ["birth_date"]),
    ({"birth_date": "2026-02-31"}, ["birth_date"]),
    ({"preferred_contact": "keyperson"}, ["preferred_contact"]),
    ({"preferred_contact": "facility"}, ["contact_phone"]),
    ({"phone": "", "preferred_contact": "patient"}, ["phone"]),
    ({"phone": "-", "preferred_contact": "patient"}, ["phone"]),
    ({"status": "deleted"}, ["status"]),
    ({"primary_pharmacist_id": 1}, ["values"]),  # an unknown key is never echoed
    ({"address": "あ" * 201}, ["address"])])
def test_patient_fields_are_validated_by_name(db, values, fields):
    me = first_staff(db)
    with pytest.raises(records.InvalidFields) as error:
        patient(db, me["staff_id"], **values)
    assert error.value.fields == fields
    assert db.execute("SELECT count(*) FROM patients").fetchone()[0] == 0


def test_dates_must_name_a_real_day():
    assert records.calendar_date("2028-02-29") and not records.calendar_date("2026-02-29")
    assert not any(map(records.calendar_date, ("2026-04-31", "20260101", "2026-1-01", None, 20260101)))


def test_update_checks_version_merges_fields_and_audits(db):
    me = first_staff(db)
    row = patient(db, me["staff_id"])
    after = records.update(db, "patient", row["patient_id"], {"caution_note": "合成の注意"},
                           expected_version=1, actor=me["staff_id"], registry=REGISTRY)
    assert after["version"] == 2 and after["phone"] == row["phone"] and after["caution_note"] == "合成の注意"
    with pytest.raises(homecare_store.Conflict, match="version_conflict"):
        records.update(db, "patient", row["patient_id"], {"caution_note": "古い入力"}, expected_version=1,
                       actor=me["staff_id"], registry=REGISTRY)
    stored = db.execute("SELECT before_json, after_json FROM audit_events WHERE kind='patient.update'").fetchall()
    assert len(stored) == 1 and json.loads(stored[0]["before_json"])["version"] == 1
    assert records.get(db, "patient", row["patient_id"])["caution_note"] == "合成の注意"


def test_a_handover_seen_on_an_old_screen_is_refused_even_when_the_same_person_holds_the_role_again(db):
    me = first_staff(db)
    other = staff(db, me["staff_id"], name="合成 薬剤師二", codes=("pharmacy.pharmacist",))
    third = staff(db, me["staff_id"], name="合成 薬剤師三", codes=("pharmacy.pharmacist",))
    row, role = patient(db, me["staff_id"]), "pharmacy.primary_pharmacist"
    first = team.assign(db, REGISTRY, row["patient_id"], me["staff_id"], role, expected_assignments=[],
                        actor=me["staff_id"])
    second = team.assign(db, REGISTRY, row["patient_id"], other["staff_id"], role, expected_assignments=[first],
                         actor=me["staff_id"])
    again = team.assign(db, REGISTRY, row["patient_id"], me["staff_id"], role, expected_assignments=[second],
                        actor=me["staff_id"])
    with pytest.raises(homecare_store.Conflict, match="team_changed"):  # the old screen still shows the first A
        team.assign(db, REGISTRY, row["patient_id"], third["staff_id"], role, expected_assignments=[first],
                    actor=me["staff_id"])
    assert [member["assignment_id"] for member in team.current(db, row["patient_id"])] == [again]


@pytest.mark.parametrize("change", [{"active": False}, {"admin": False}, {"tailscale_login": "two@example.invalid"},
                                    {"tailscale_login": None}])
def test_staff_cannot_lock_themselves_out_and_logins_are_unique(db, change):
    me = first_staff(db, tailscale_login="one@example.invalid")
    with pytest.raises(records.InvalidFields) as error:
        records.update(db, "staff", me["staff_id"], change, expected_version=1, actor=me["staff_id"], registry=REGISTRY)
    assert error.value.fields == list(change)
    with pytest.raises(records.InvalidFields) as error:
        staff(db, me["staff_id"], tailscale_login="ONE@example.invalid")
    assert error.value.fields == ["tailscale_login"]


def test_a_lone_administrator_adds_a_first_login_then_reaches_resident_mode(db):
    me = first_staff(db)
    assert me["tailscale_login"] is None
    saved = records.update(db, "staff", me["staff_id"], {"tailscale_login": "Admin@example.invalid"},
                           expected_version=1, actor=me["staff_id"], registry=REGISTRY)
    assert saved["tailscale_login"] == "admin@example.invalid"
    assert records.staff_for_login(db, "admin@example.invalid")["staff_id"] == me["staff_id"]


def test_care_team_roles_need_the_declared_qualification_and_hand_over(db):
    me = first_staff(db)
    other = staff(db, me["staff_id"], name="合成 薬剤師二", codes=("pharmacy.pharmacist",))
    clerk = staff(db, me["staff_id"])
    row = patient(db, me["staff_id"])
    role = "pharmacy.primary_pharmacist"
    with pytest.raises(ValueError, match="not_qualified"):
        team.assign(db, REGISTRY, row["patient_id"], clerk["staff_id"], role, expected_assignments=[], actor=me["staff_id"])
    with pytest.raises(ValueError, match="role_not_allowed"):
        team.assign(db, REGISTRY, row["patient_id"], me["staff_id"], "nursing.primary_nurse", expected_assignments=[],
                    actor=me["staff_id"])
    team.assign(db, REGISTRY, row["patient_id"], me["staff_id"], role, expected_assignments=[], actor=me["staff_id"])
    with pytest.raises(homecare_store.Conflict, match="already_assigned"):
        team.assign(db, REGISTRY, row["patient_id"], me["staff_id"], role, expected_assignments=[], actor=me["staff_id"])
    with pytest.raises(homecare_store.Conflict, match="team_changed"):
        # The client still shows the role as empty, so it must not silently end the current holder.
        team.assign(db, REGISTRY, row["patient_id"], other["staff_id"], role, expected_assignments=[], actor=clerk["staff_id"])
    mine = [member["assignment_id"] for member in team.current(db, row["patient_id"])]
    team.assign(db, REGISTRY, row["patient_id"], other["staff_id"], role, expected_assignments=mine,
                actor=clerk["staff_id"])
    assert [member["staff_id"] for member in team.current(db, row["patient_id"])] == [other["staff_id"]]
    ended = db.execute("SELECT ended_by FROM care_team WHERE staff_id=?", (me["staff_id"],)).fetchone()
    assert ended["ended_by"] == clerk["staff_id"]
    team.end(db, REGISTRY, team.current(db, row["patient_id"])[0]["assignment_id"], actor=me["staff_id"])
    assert team.current(db, row["patient_id"]) == []
    kinds = [r["kind"] for r in db.execute("SELECT kind FROM audit_events WHERE kind LIKE 'care_team.%' ORDER BY rowid")]
    assert kinds == ["care_team.assign", "care_team.end", "care_team.assign", "care_team.end"]


@pytest.mark.parametrize("change", [{"active": False}, {"qualifications": ["core.clerk"]}])
def test_staff_holding_a_role_must_hand_it_over_before_leaving_or_losing_its_qualification(db, change):
    me = first_staff(db)
    other = staff(db, me["staff_id"], name="合成 薬剤師二", codes=("pharmacy.pharmacist",))
    row = patient(db, me["staff_id"])
    team.assign(db, REGISTRY, row["patient_id"], other["staff_id"], "pharmacy.primary_pharmacist",
                expected_assignments=[], actor=me["staff_id"])
    with pytest.raises(ValueError, match="still_assigned"):
        records.update(db, "staff", other["staff_id"], change, expected_version=1, actor=me["staff_id"],
                       registry=REGISTRY)
    assert records.get(db, "staff", other["staff_id"])["version"] == 1
    team.end(db, REGISTRY, team.current(db, row["patient_id"])[0]["assignment_id"], actor=me["staff_id"])
    records.update(db, "staff", other["staff_id"], change, expected_version=1, actor=me["staff_id"],
                   registry=REGISTRY)


def test_an_existing_file_that_is_not_a_homecare_database_is_left_untouched(tmp_path):
    snapshot = tmp_path / "snapshot.db"
    with sqlite3.connect(snapshot) as other:
        other.execute("CREATE TABLE patients(project_id INTEGER)")
    other.close()
    before = snapshot.read_bytes()
    alias = tmp_path / "alias.db"
    alias.symlink_to(snapshot)
    for path in (snapshot, alias):
        with pytest.raises(RuntimeError, match="not a homecare database"):
            homecare_store.connect(path, REGISTRY.modules)
    assert snapshot.read_bytes() == before and not (tmp_path / "snapshot.db-wal").exists()
    # Another tool's migration table, and one shaped like ours but without the core's first migration.
    for name, tables in (("other", ["CREATE TABLE schema_migrations(version TEXT)"]),
                         ("shaped", ["CREATE TABLE schema_migrations(module TEXT, number INTEGER, name TEXT, "
                                     "sha256 TEXT, applied_at REAL, PRIMARY KEY(module, number))",
                                     "CREATE TABLE orders(order_id INTEGER)"])):
        lookalike = tmp_path / f"{name}.db"
        with sqlite3.connect(lookalike) as other:
            for statement in tables:
                other.execute(statement)
        other.close()
        before = lookalike.read_bytes()
        with pytest.raises(RuntimeError, match="not a homecare database"):
            homecare_store.connect(lookalike, REGISTRY.modules)
        assert lookalike.read_bytes() == before
        with sqlite3.connect(f"{lookalike.as_uri()}?mode=ro", uri=True) as other:
            assert other.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        other.close()


def test_patient_rooms_are_one_to_one_and_facility_groups_hold_many_residents(db):
    me = first_staff(db)
    one, two = patient(db, me["staff_id"]), patient(db, me["staff_id"], name="合成 太郎")
    three = patient(db, me["staff_id"], name="合成 次郎")
    mcs = [{"project_id": 11, "patient_name": "合成　花子"}, {"project_id": 12, "patient_name": "合成 花"}]
    assert [row["project_id"] for row in links.candidates(db, one["patient_id"], mcs)] == [11]
    links.link(db, one["patient_id"], 11, actor=me["staff_id"])
    assert links.project_of(db, one["patient_id"]) == 11 and links.patient_of(db, 11) == one["patient_id"]
    with pytest.raises(homecare_store.Conflict, match="already_linked"):
        links.link(db, two["patient_id"], 11, actor=me["staff_id"])
    with pytest.raises(homecare_store.Conflict, match="already_linked"):
        links.link(db, two["patient_id"], 11, actor=me["staff_id"], kind="facility_group")
    with pytest.raises(homecare_store.Conflict, match="already_linked"):
        links.link(db, one["patient_id"], 12, actor=me["staff_id"])
    links.link(db, two["patient_id"], 13, actor=me["staff_id"], kind="facility_group")
    links.link(db, three["patient_id"], 13, actor=me["staff_id"], kind="facility_group")
    assert links.residents_of(db, 13) == [two["patient_id"], three["patient_id"]]
    assert links.patient_of(db, 13) is None
    with pytest.raises(homecare_store.Conflict, match="already_linked"):
        links.link(db, patient(db, me["staff_id"], name="合成 花子2")["patient_id"], 13,
                   actor=me["staff_id"], kind="patient_room")
    with pytest.raises(homecare_store.Conflict, match="not_linked"):
        links.unlink(db, two["patient_id"], 11, actor=me["staff_id"])
    links.unlink(db, one["patient_id"], 11, actor=me["staff_id"], reason="合成の取り違え")
    assert links.project_of(db, one["patient_id"]) is None
    links.link(db, one["patient_id"], 11, actor=me["staff_id"])
    assert [row["action"] for row in links.history(db, one["patient_id"])] == ["link", "unlink", "link"]  # newest first
    for statement in ("UPDATE patient_mcs_links SET project_id=99", "DELETE FROM patient_mcs_links",
                      "UPDATE audit_events SET kind='x'", "DELETE FROM audit_events"):
        with pytest.raises(sqlite3.IntegrityError, match="append_only"):
            db.execute(statement)


def test_bulk_link_audit_subject_reads_the_ui_project_key():
    import local_chat_homecare as hc
    body = {"rows": [{"patient": 1, "project": 11}, {"patient": 2, "project": "12"}]}
    assert hc.mcs_subject("POST", "link.bulk", None, body, None) == (None, [11, 12])


def test_mcs_context_audit_subject_reads_the_returned_project_keys():
    import local_chat_homecare as hc
    result = {"projects": {"11": {"kind": "patient_room"}, 12: {"kind": "facility_group"}, "bad": {}}}
    assert hc.mcs_subject("GET", "mcs-context", None, None, result) == (None, [11, 12])


def test_bulk_link_audit_records_every_row_room_not_the_top_level_project(server, tmp_path, monkeypatch):
    import access_log

    server.tailnet_host = TAILNET
    server.access_log_dir = tmp_path
    cookie, me = enroll_session(server)
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    one = patient(db, me["staff_id"])
    two = patient(db, me["staff_id"], name="合成 太郎", kana="ゴウセイ タロウ")
    db.close()
    monkeypatch.setattr(hc, "mcs_patients", lambda snapshot, allowed: [
        {"project_id": 11, "patient_name": "合成 花子"}, {"project_id": 12, "patient_name": "合成 太郎"}])
    server.allowed = {11, 12}
    body = {"project": 1, "reason": "導入時の確認", "rows": [
        {"patient": one["patient_id"], "project": 11}, {"patient": two["patient_id"], "project": 12}]}
    status, data = resident_request(server, "POST", "/api/hc/link.bulk", body, cookie=cookie)
    assert status == 200, data
    entries = list(access_log.read(tmp_path))
    assert [(entry["kind"], entry["patients"], entry["outcome"]) for entry in entries] == [
        ("homecare.link.bulk", [11, 12], "submit")]


def test_bulk_link_candidates_exclude_group_suggestions_but_explicit_group_links_succeed(db):
    me = first_staff(db)
    one = patient(db, me["staff_id"])
    two = patient(db, me["staff_id"], name="合成 太郎", kana="ゴウセイ タロウ")
    rows = [
        {"project_id": 11, "patient_name": "合成 花子", "project_type": "patient"},
        {"project_id": 12, "patient_name": "合成 花子", "project_type": "patient"},
        {"project_id": 13, "patient_name": "施設 合成", "project_type": "group"},
        {"project_id": 14, "patient_name": "ごうせい はなこ", "project_type": "patient"}]
    scope = lambda: rows  # noqa: E731
    read = homecare_api.read(db, "link-candidates", {}, registry=REGISTRY, mcs_patients=scope)
    assert [row["project_id"] for row in read["rooms"]] == [11, 12, 14]
    first = next(row for row in read["patients"] if row["patient_id"] == one["patient_id"])
    assert [row["project_id"] for row in first["candidates"]] == [11, 12, 14]
    result = homecare_api.write(db, "link.bulk", {
        "actor": me["staff_id"], "reason": "導入時の確認", "rows": [
            {"patient": one["patient_id"], "project": 11},
            {"patient": two["patient_id"], "project": 11},
            {"patient": two["patient_id"], "project": 13}]},
        registry=REGISTRY, allowed=None, mcs_patients=scope)
    assert result["linked"] == 2
    assert [(row["ok"], row["error"] if not row["ok"] else None) for row in result["results"]] == [
        (True, None), (False, "already_linked"), (True, None)]
    assert links.project_of(db, one["patient_id"]) == 11
    assert links.residents_of(db, 13) == [two["patient_id"]]
    assert links.history(db, one["patient_id"])[0]["reason"] == "導入時の確認"
    three = patient(db, me["staff_id"], name="合成 次郎")
    homecare_api.write(db, "link", {"patient": three["patient_id"], "project": 13, "actor": me["staff_id"]},
                       registry=REGISTRY, allowed=None, mcs_patients=scope)
    assert links.residents_of(db, 13) == [two["patient_id"], three["patient_id"]]
    linked = homecare_api.read(db, "linked", {"project": 13}, registry=REGISTRY, mcs_patients=scope)
    assert linked["patient"] is None and [row["patient_id"] for row in linked["patients"]] == [
        two["patient_id"], three["patient_id"]]
    read = homecare_api.read(db, "link-candidates", {}, registry=REGISTRY, mcs_patients=scope)
    assert [row["project_id"] for row in read["rooms"]] == [12, 14]
    assert all(row["patient_id"] != one["patient_id"] for row in read["patients"])


def test_api_scopes_links_and_returns_browser_safe_errors(db):
    me = first_staff(db)
    row = patient(db, me["staff_id"])
    scope = lambda: [{"project_id": 11, "patient_name": "合成 花子"}]  # noqa: E731
    for project, allowed in ((99, {11}), (12, None)):  # outside the launch scope; not in the snapshot
        with pytest.raises(ValueError, match="project_not_allowed"):
            homecare_api.write(db, "link", {"patient": row["patient_id"], "project": project, "actor": me["staff_id"]},
                               registry=REGISTRY, allowed=allowed, mcs_patients=scope)
    homecare_api.write(db, "link", {"patient": row["patient_id"], "project": 11, "actor": me["staff_id"]},
                       registry=REGISTRY, allowed={11}, mcs_patients=scope)
    homecare_api.write(db, "team.assign", {"patient": row["patient_id"], "staff": me["staff_id"],
                                           "role": "pharmacy.primary_pharmacist", "assignments": [],
                                           "actor": me["staff_id"]},
                       registry=REGISTRY, allowed={11}, mcs_patients=scope)
    assert homecare_api.read(db, "linked", {"project": "11"}, registry=REGISTRY,
                             mcs_patients=scope)["patient"]["patient_id"] == row["patient_id"]
    with pytest.raises(ValueError, match="project_not_allowed"):
        homecare_api.read(db, "linked", {"project": "11"}, registry=REGISTRY, mcs_patients=lambda: [])
    read = homecare_api.read(db, "patient", {"patient": str(row["patient_id"])}, registry=REGISTRY, mcs_patients=scope)
    assert read["mcs"] == {"project_id": 11, "patient_name": "合成 花子", "kind": "patient_room"} and read["candidates"] == []
    assert [member["role"] for member in read["team"]] == ["pharmacy.primary_pharmacist"]
    outside = homecare_api.read(db, "patient", {"patient": str(row["patient_id"])}, registry=REGISTRY,
                                mcs_patients=lambda: [])
    assert outside["mcs"] == {"project_id": 11, "patient_name": None, "kind": "patient_room"}
    assert homecare_api.read(db, "patients", {"q": "ハナコ"}, registry=REGISTRY,
                             mcs_patients=scope)["items"][0]["project_id"] == 11
    meta = homecare_api.read(db, "meta", {}, registry=REGISTRY, mcs_patients=scope)
    assert meta == {**REGISTRY.describe(), "facility_kinds": dict(facilities.FACILITY_KINDS),
                    "specified_labels": dict(facilities.SPECIFIED_LABELS),
                    "specified_kinds": list(facilities.SPECIFIED_KINDS)}
    assert homecare_api.error_body(records.InvalidFields(["phone"])) == {"error": "invalid_fields", "fields": ["phone"]}
    assert homecare_api.error_body(ValueError("/private/path")) == {"error": "bad_request"}
    # A key the form does not know is reported as the whole input, so request text is never echoed.
    with pytest.raises(records.InvalidFields) as error:
        records.create(db, "patient", {"name": "合成", "phone": "000-0000-0000", "合成の秘密": 1}, actor=me["staff_id"], registry=REGISTRY)
    assert error.value.fields == ["values"]
    assert not db.in_transaction  # each read is one snapshot that ends with the read
    for bad in ("0", "-1", "1.5", True, None):
        with pytest.raises(ValueError, match="bad_request"):
            homecare_api.read(db, "patient", {"patient": bad}, registry=REGISTRY, mcs_patients=scope)


def post(server, body, headers=None, op="staff.create"):
    obj = chat.ChatHandler.__new__(chat.ChatHandler)
    obj.server = server
    obj.path = "/synthetic-capability/api/hc/" + op
    obj.headers = Message()
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    for name, value in (headers if headers is not None else without(None, length=len(data))):
        obj.headers[name] = value
    obj.rfile = BytesIO(data)
    results = []
    obj._send = lambda *args: results.append(args)
    obj.do_POST()
    return results[0]


@pytest.fixture
def server(tmp_path):
    path = tmp_path / "homecare.db"
    homecare_store.connect(path, REGISTRY.modules).close()
    return SimpleNamespace(server_port=8765, token="synthetic-capability", csrf="synthetic-csrf", snapshot="unused",
                           allowed={1}, homecare=path, homecare_registry=REGISTRY, route_settings=None,
                           tailnet_host=None, cmd_int=None, denials=chat.DenialRecords())


BODY = {"values": {"name": "合成 薬剤師", "qualifications": ["pharmacy.pharmacist"]}, "actor": None}


def without(name, replacement=None, length=None):
    rows = [("Host", "127.0.0.1:8765"), ("Origin", "http://127.0.0.1:8765"), ("Sec-Fetch-Site", "same-origin"),
            ("Content-Type", "application/json"), ("Content-Length", str(length or len(json.dumps(BODY).encode()))),
            ("X-MCS-CSRF", "synthetic-csrf")]
    return [(key, replacement if key == name else value) for key, value in rows
            if key != name or replacement is not None]


@pytest.mark.parametrize("headers, status", [
    (without("Origin"), 403), (without("Origin", "http://evil.invalid"), 403),
    (without("Sec-Fetch-Site", "same-site"), 403), (without("Sec-Fetch-Site", "none"), 403),
    (without("X-MCS-CSRF"), 403), (without("X-MCS-CSRF", "guess"), 403),
    (without("Content-Type", "text/plain"), 403), (without("Content-Length"), 411)])
def test_writes_need_same_origin_csrf_json_and_length(server, headers, status):
    assert post(server, BODY, headers)[0] == status
    assert homecare_store.connect(server.homecare, REGISTRY.modules).execute(
        "SELECT count(*) FROM staff").fetchone()[0] == 0


def test_write_route_saves_and_maps_errors(server):
    status, data, _mime = post(server, BODY)
    assert status == 200 and json.loads(data)["record"]["name"] == "合成 薬剤師"
    status, data, _mime = post(server, {"values": {"name": "", "qualifications": ["core.clerk"]}, "actor": 1})
    assert status == 400 and json.loads(data) == {"error": "invalid_fields", "fields": ["name"]}
    assert post(server, b"{not json")[0] == 400
    assert post(server, b"x" * (chat.MAX_BODY + 1), without("Content-Length", str(chat.MAX_BODY + 1)))[0] == 413

    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    row = patient(db, 1)
    db.close()
    for bad_time in (False, "10:00\n", "１０:００"):
        status, data, _mime = post(server, {"actor": 1, "values": visit_values(row["patient_id"], start_time=bad_time)},
                                   op="visit.create")
        assert status == 400 and json.loads(data) == {"error": "invalid_fields", "fields": ["start_time"]}
    status, data, _mime = post(server, {"actor": 1, "values": visit_values(row["patient_id"], start_time="")},
                               op="visit.create")
    assert status == 200 and json.loads(data)["record"]["start_time"] is None
    status, data, _mime = post(server, {"actor": 1, "values": visit_values(row["patient_id"], start_time="10:00")},
                               op="visit.create")
    assert status == 200 and json.loads(data)["record"]["start_time"] == "10:00"


def test_write_without_homecare_database_is_refused(server):
    server.homecare = None
    status, data, _mime = post(server, BODY)
    assert status == 400 and json.loads(data) == {"error": "bad_request"}


TAILNET = "synthetic-mac.example-tail.ts.net"


def enroll_session(server, login="nurse@example.invalid", name="合成 薬剤師"):
    """A redeemed staff session created straight in the ledger; returns ``(cookie_token, staff)``."""
    import homecare_sessions
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    try:
        row = db.execute("SELECT staff_id FROM staff WHERE tailscale_login=?", (login,)).fetchone()
        if row is None:
            token = homecare_sessions.issue_enrollment(db, first_admin=True)
            session, staff = homecare_sessions.redeem(db, token, login, registry=REGISTRY, name=name)
        else:
            token = homecare_sessions.issue_enrollment(db, staff_id=row[0])
            session, staff = homecare_sessions.redeem(db, token, login, registry=REGISTRY)
    finally:
        db.close()
    return session, staff


def resident_request(server, method, path, body=None, login="nurse@example.invalid", headers=None, serve_peer=True,
                     cookie=None):
    obj = chat.ChatHandler.__new__(chat.ChatHandler)
    obj.server, obj.path, obj.headers, obj.serve_peer = server, path, Message(), serve_peer
    data = b"" if body is None else json.dumps(body).encode()
    rows = headers if headers is not None else [
        ("Host", TAILNET), ("Origin", "https://" + TAILNET), ("Sec-Fetch-Site", "same-origin"),
        ("Content-Type", "application/json"), ("Content-Length", str(len(data))), ("X-MCS-CSRF", "synthetic-csrf")]
    if cookie is not None:
        rows = rows + [("Cookie", f"{hc.SESSION_COOKIE}={cookie}")]
    for name, value in rows + ([(chat.IDENTITY, login)] if login else []):
        obj.headers[name] = value
    obj.rfile = BytesIO(data)
    results = []
    obj._send = lambda *args: results.append(args)
    obj.wfile = BytesIO()
    obj.send_response = lambda status: results.append((status,))
    obj.send_header = lambda *a: None
    obj.end_headers = lambda: None
    obj.do_POST() if method == "POST" else obj.do_GET()
    if results and len(results[0]) == 1:
        return results[0][0], obj.wfile.getvalue()
    return results[0][0], (results[0][1:] or (b"",))[0]


def test_enrollment_sets_a_host_bound_session_cookie_and_older_cookies_still_sign_in(server):
    server.tailnet_host = TAILNET
    import homecare_sessions
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    token = homecare_sessions.issue_enrollment(db, first_admin=True)
    db.close()
    sent = []
    handler = SimpleNamespace(server=server, login="nurse@example.invalid", _send=lambda *args: sent.append(args),
                              _error=lambda *args: sent.append(args), _denied=lambda *args: None)
    hc.enroll(handler, {"token": token, "name": "合成 薬剤師"})
    (status, payload, mime, headers), = sent
    assert status == 200 and mime == "application/json" and json.loads(payload)["ok"] is True
    (name, cookie), = headers
    session = cookie.split(";")[0].partition("=")[2]
    # __Host- binds the cookie to this exact host over HTTPS: a sibling tailnet host cannot plant one.
    assert name == "Set-Cookie" and cookie == f"__Host-mcs_staff_session={session}; HttpOnly; Secure; SameSite=Strict; Path=/"
    assert json.loads(resident_request(server, "GET", "/api/session", cookie=session)[1])["user"]["name"] == "合成 薬剤師"
    # A session issued under the earlier name keeps working, and a planted earlier name never wins over the bound one.
    legacy = [("Host", TAILNET), ("Cookie", f"{hc.LEGACY_SESSION_COOKIE}={session}")]
    assert json.loads(resident_request(server, "GET", "/api/session", headers=legacy)[1])["user"]["name"] == "合成 薬剤師"
    assert hc.session_cookie(f"{hc.LEGACY_SESSION_COOKIE}=planted; {hc.SESSION_COOKIE}=bound") == "bound"
    assert hc.session_cookie(f"{hc.SESSION_COOKIE}=first; {hc.SESSION_COOKIE}=second") == "first"
    assert hc.session_cookie("") is None and hc.session_cookie("other=1") is None


def test_the_sender_adds_answer_specific_headers_to_the_fixed_ones():
    obj = chat.ChatHandler.__new__(chat.ChatHandler)
    sent = []
    obj.send_response, obj.send_header, obj.end_headers = sent.append, lambda *row: sent.append(row), lambda: None
    obj.wfile = BytesIO()
    chat.ChatHandler._send(obj, 200, b"{}", "application/json", (("Set-Cookie", "synthetic=1"),))
    assert ("Set-Cookie", "synthetic=1") in sent and ("Cache-Control", "no-store") in sent
    assert any(row[0] == "Content-Security-Policy" for row in sent[1:])


def test_resident_mode_knows_each_request_by_its_tailscale_login(server):
    server.tailnet_host = TAILNET
    assert resident_request(server, "GET", "/", login=None)[0] == 403  # no login: serve did not identify anyone
    assert resident_request(server, "GET", "/", serve_peer=False)[0] == 403  # direct Unix-socket client, not serve
    # A Tailscale login alone — even a staff member's — never opens anything without a session cookie.
    assert resident_request(server, "GET", "/")[1] == chat.UNREGISTERED
    assert resident_request(server, "GET", "/api/patients")[1] == chat.UNREGISTERED
    for path in ("/api/hc/staff", "/api/hc/patients", "/api/hc/days?from=2026-11-24", "/app.js"):
        assert resident_request(server, "GET", path)[0] == 403
    # Pre-authentication the session answer carries neither CSRF nor any record.
    status, data = resident_request(server, "GET", "/api/session")
    assert status == 200 and json.loads(data) == {"authenticated": False, "resident": True}
    # The enrollment page is the one unauthenticated surface besides the redemption itself.
    assert resident_request(server, "GET", "/enroll")[0] == 200
    # Redemption through the HTTP path sets the cookie and registers the first administrator.
    import homecare_sessions
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    token = homecare_sessions.issue_enrollment(db, first_admin=True)
    db.close()
    assert resident_request(server, "POST", "/api/hc/enroll", {"token": "wrong"}, )[0] == 403
    status, data = resident_request(server, "POST", "/api/hc/enroll", {"token": token, "name": "合成 薬剤師"})
    assert status == 200 and json.loads(data)["ok"] is True
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    first = db.execute("SELECT staff_id, tailscale_login, admin FROM staff").fetchone()
    sessions = db.execute("SELECT session_hash FROM staff_sessions").fetchall()
    db.close()
    assert first["tailscale_login"] == "nurse@example.invalid" and first["admin"] == 1 and len(sessions) == 1
    # A live session authenticates exactly its registered login, case-insensitively compared by Tailscale already.
    import homecare_sessions as hs
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    cookie = hs.create_session(db, first["staff_id"], "nurse@example.invalid")
    db.commit()
    db.close()
    session = json.loads(resident_request(server, "GET", "/api/session", cookie=cookie)[1])
    assert session["user"] == {"staff_id": first["staff_id"], "name": "合成 薬剤師"}
    # The right login with no cookie, or the cookie under another login, is refused alike.
    assert resident_request(server, "GET", "/")[1] == chat.UNREGISTERED
    assert resident_request(server, "GET", "/", login="stranger@example.invalid", cookie=cookie)[1] == chat.UNREGISTERED
    assert resident_request(server, "POST", "/api/hc/staff.create", BODY,
                            login="stranger@example.invalid", cookie=cookie)[0] == 403
    # The actor is the authenticated staff member, not the one the body names.
    status, data = resident_request(server, "POST", "/api/hc/patient.create", {
        "values": {"name": "合成 花子", "phone": "000-0000-0000"}, "actor": 12345}, cookie=cookie)
    assert status == 200, data
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    assert db.execute("SELECT actor_staff_id FROM audit_events WHERE kind='patient.create'").fetchone()[0] == first["staff_id"]
    db.close()


@pytest.mark.parametrize("headers, path, status", [
    ([("Host", "evil.invalid")], "/", 403),
    ([("Host", TAILNET), ("Host", TAILNET)], "/", 403),
    ([("Host", TAILNET), ("Origin", "http://127.0.0.1:8765")], "/", 403),
    ([("Host", TAILNET), (chat.IDENTITY, "nurse@example.invalid")], "/", 403),  # two logins on one request
    ([("Host", TAILNET)], "/synthetic-capability/", 403),  # no capability URL here; nothing for a non-staff login
    ([("Host", "127.0.0.1:8765")], "/", 403)])
def test_resident_mode_checks_host_origin_and_one_login(server, headers, path, status):
    server.tailnet_host = TAILNET
    assert resident_request(server, "GET", path, headers=headers)[0] == status


@pytest.mark.parametrize("kwargs", [{"homecare": None}, {"socket": None}, {"host": "mac.local"},
                                    {"access_log_dir": None}])
def test_resident_mode_needs_a_ledger_a_private_socket_a_tailnet_name_and_an_access_log(tmp_path, kwargs):
    with pytest.raises(ValueError, match="resident mode"):
        chat.ChatServer("unused", None, 0, homecare=kwargs.get("homecare", tmp_path / "homecare.db"),
                        tailnet_host=kwargs.get("host", TAILNET), access_log_dir=kwargs.get("access_log_dir", tmp_path),
                        socket_path=kwargs.get("socket", tmp_path / "local-chat.sock"))


def test_resident_mcs_reads_are_recorded_before_they_are_answered(server, tmp_path, monkeypatch):
    import access_log

    answers = {"patients": {"items": [{"project_id": 1}, {"project_id": 7}]}, "timeline": {"items": []},
               "drugs": {"items": []}}

    def response(snapshot, allowed, route, query, homecare_path=None):
        if "project=2" in query:
            raise ValueError("project_not_allowed")
        return answers[route]

    monkeypatch.setattr(chat, "response", response)
    server.access_log_dir = tmp_path
    # On this computer only (capability URL) nobody is identified, so nothing is recorded.
    local = [("Host", "127.0.0.1:8765")]
    assert resident_request(server, "GET", "/synthetic-capability/api/patients", login=None, headers=local)[0] == 200
    assert list(access_log.read(tmp_path)) == []
    server.tailnet_host = TAILNET
    cookie, _staff = enroll_session(server)
    assert resident_request(server, "GET", "/api/patients?q=%E5%90%88%E6%88%90", login="Nurse@Example.invalid",
                            cookie=cookie)[0] == 200
    assert resident_request(server, "GET", "/api/timeline?project=1", cookie=cookie)[0] == 200
    assert resident_request(server, "GET", "/api/timeline?project=2", cookie=cookie) == (
        400, b'{"error": "project_not_allowed"}')
    assert resident_request(server, "GET", "/api/drugs?q=x", cookie=cookie)[0] == 200  # the catalogue holds no patient record
    assert resident_request(server, "GET", "/api/hc/patients", cookie=cookie)[0] == 200  # ledger reads are not MCS reads
    seen = [{key: entry[key] for key in ("via", "actor", "op", "kind", "project_id", "patients", "outcome", "query")}
            for entry in access_log.read(tmp_path)]
    who = {"via": "local_chat", "actor": "tailscale:nurse@example.invalid", "op": "view"}
    assert seen == [
        {**who, "kind": "patients", "project_id": None, "patients": [1, 7], "outcome": "ok", "query": True},
        {**who, "kind": "timeline", "project_id": 1, "patients": [1], "outcome": "ok", "query": False},
        {**who, "kind": "timeline", "project_id": 2, "patients": [2], "outcome": "project_not_allowed", "query": False}]
    assert "合成" not in "".join(path.read_text() for path in (tmp_path / "access_log").glob("*.jsonl"))
    assert access_log.verify(tmp_path)["ok"] is True
    # A read that cannot be recorded is withheld; the refusal of another room still answers as a refusal.
    (tmp_path / "access_log").chmod(0o755)
    assert resident_request(server, "GET", "/api/timeline?project=1", cookie=cookie) == (
        503, b'{"error": "access_log_unavailable"}')
    assert resident_request(server, "GET", "/api/timeline?project=2", cookie=cookie)[0] == 400
    assert access_log.failure(tmp_path) is not None


def test_resident_homecare_mcs_references_are_recorded_before_answers(server, tmp_path, monkeypatch):
    import access_log

    server.tailnet_host = TAILNET
    server.access_log_dir = tmp_path
    cookie, me = enroll_session(server)
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    target = patient(db, me["staff_id"])
    db.close()
    monkeypatch.setattr(hc, "mcs_patients",
                        lambda snapshot, allowed: [{"project_id": 1, "patient_name": "合成 花子"}])

    status, data = resident_request(server, "GET", f"/api/hc/patient?patient={target['patient_id']}", cookie=cookie)
    assert status == 200 and json.loads(data)["candidates"] == [{"project_id": 1, "patient_name": "合成 花子"}]
    status, data = resident_request(server, "POST", "/api/hc/link",
                                    {"patient": target["patient_id"], "project": 1, "reason": "合成確認"}, cookie=cookie)
    assert status == 200, data
    for path in (f"/api/hc/sheet?patient={target['patient_id']}", "/api/hc/linked?project=1"):
        status, data = resident_request(server, "GET", path, cookie=cookie)
        assert status == 200, data

    entries = list(access_log.read(tmp_path))
    seen = [(entry["op"], entry["kind"], entry["project_id"], entry["patients"], entry["outcome"]) for entry in entries]
    assert seen == [("view", "homecare.patient", 1, [1], "ok"),
                    ("command", "homecare.link", 1, [1], "submit"),
                    ("view", "homecare.sheet", 1, [1], "ok"),
                    ("view", "homecare.linked", 1, [1], "ok")]
    assert access_log.verify(tmp_path)["ok"] is True

    (tmp_path / "access_log").chmod(0o755)
    status, data = resident_request(server, "GET", f"/api/hc/sheet?patient={target['patient_id']}", cookie=cookie)
    assert status == 503 and json.loads(data)["error"] == "access_log_unavailable"


def test_resident_scope_reads_are_recorded_and_belong_to_the_signed_in_member(server, tmp_path, monkeypatch):
    import access_log

    server.tailnet_host = TAILNET
    server.access_log_dir = tmp_path
    cookie, me = enroll_session(server)
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    other = staff(db, me["staff_id"], name="合成 別の薬剤師", codes=("pharmacy.pharmacist",))
    mine, theirs = patient(db, me["staff_id"]), patient(db, me["staff_id"], name="合成 太郎", kana="ゴウセイ タロウ")
    for row, member, project in ((mine, me, 11), (theirs, other, 12)):
        links.link(db, row["patient_id"], project, actor=me["staff_id"], reason="合成確認")
        db.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by) VALUES(?,?,?,0,?)",
                   (row["patient_id"], member["staff_id"], "pharmacy.primary_pharmacist", me["staff_id"]))
    db.commit()
    db.close()
    monkeypatch.setattr(hc, "mcs_patients", lambda snapshot, allowed: [{"project_id": 11}, {"project_id": 12}])

    # The page cannot read another member's patients by naming them: the session decides whose "mine" it is.
    for query in ("scope=mine", f"scope=mine&actor={other['staff_id']}"):
        status, data = resident_request(server, "GET", "/api/hc/scope?" + query, cookie=cookie)
        assert status == 200 and json.loads(data)["projects"] == [11], data
    seen = [(entry["op"], entry["kind"], entry["project_id"], entry["patients"], entry["outcome"])
            for entry in access_log.read(tmp_path)]
    assert seen == [("view", "homecare.scope", None, [11], "ok")] * 2

    (tmp_path / "access_log").chmod(0o755)
    status, data = resident_request(server, "GET", "/api/hc/scope?scope=mine", cookie=cookie)
    assert status == 503 and json.loads(data)["error"] == "access_log_unavailable"


def test_homecare_access_audit_uses_the_ledger_id_parser_and_covers_out_of_scope_links(server, tmp_path, monkeypatch):
    import access_log

    server.tailnet_host = TAILNET
    server.access_log_dir = tmp_path
    cookie, me = enroll_session(server)
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    target = patient(db, me["staff_id"])
    links.link(db, target["patient_id"], 1, actor=me["staff_id"], reason="合成確認")
    links.unlink(db, target["patient_id"], 1, actor=me["staff_id"], reason="合成修正")
    links.link(db, target["patient_id"], 2, actor=me["staff_id"], reason="合成確認")
    db.close()
    # The linked room has left the current snapshot scope: no name is returned, but its id is.
    monkeypatch.setattr(hc, "mcs_patients", lambda snapshot, allowed: [])
    status, data = resident_request(server, "GET", f"/api/hc/patient?patient={target['patient_id']}", cookie=cookie)
    assert status == 200 and json.loads(data)["mcs"] == {"project_id": 2, "patient_name": None, "kind": "patient_room"}
    entries = list(access_log.read(tmp_path))
    assert [(entry["kind"], entry["project_id"], entry["patients"]) for entry in entries] == [
        ("homecare.patient", None, [1, 2])]

    status, data = resident_request(server, "GET", "/api/hc/patients", cookie=cookie)
    assert status == 200
    entries = list(access_log.read(tmp_path))
    assert [(entry["kind"], entry["patients"]) for entry in entries] == [
        ("homecare.patient", [1, 2]), ("homecare.patients", [2])]

    (tmp_path / "access_log").chmod(0o755)
    status, data = resident_request(server, "GET", "/api/hc/patients", cookie=cookie)
    assert status == 503 and json.loads(data)["error"] == "access_log_unavailable"
    (tmp_path / "access_log").chmod(0o700)

    # A past link is still MCS linkage even when no current link or candidate remains.
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    links.unlink(db, target["patient_id"], 2, actor=me["staff_id"], reason="合成修正")
    db.close()
    status, data = resident_request(server, "GET", f"/api/hc/patient?patient={target['patient_id']}", cookie=cookie)
    assert status == 200 and json.loads(data)["mcs"] == {"project_id": None, "patient_name": None, "kind": None}
    entries = list(access_log.read(tmp_path))
    assert [(entry["kind"], entry["project_id"], entry["patients"]) for entry in entries[-2:]] == [
        ("homecare.patients", None, [2]), ("homecare.patient", None, [1, 2])]


def test_homecare_link_audit_uses_the_ledger_id_parser_and_never_marks_rejection_success(server, tmp_path, monkeypatch):
    import access_log

    server.tailnet_host = TAILNET
    server.access_log_dir = tmp_path
    cookie, me = enroll_session(server)
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    target = patient(db, me["staff_id"])
    db.close()
    monkeypatch.setattr(hc, "mcs_patients",
                        lambda snapshot, allowed: [{"project_id": 1, "patient_name": "合成 花子"}])
    status, data = resident_request(server, "POST", "/api/hc/link",
                                    {"patient": target["patient_id"], "project": "1", "reason": "合成確認"}, cookie=cookie)
    assert status == 200, data
    entries = list(access_log.read(tmp_path))
    assert [(entry["kind"], entry["project_id"], entry["outcome"]) for entry in entries] == [
        ("homecare.link", 1, "submit")]
    status, data = resident_request(server, "POST", "/api/hc/unlink",
                                    {"patient": target["patient_id"], "project": "1", "reason": "合成修正"}, cookie=cookie)
    assert status == 200 and json.loads(data) == {"ok": True}
    entries = list(access_log.read(tmp_path))
    assert [(entry["kind"], entry["project_id"], entry["outcome"]) for entry in entries] == [
        ("homecare.link", 1, "submit"), ("homecare.unlink", 1, "submit")]

    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    links.link(db, target["patient_id"], 1, actor=me["staff_id"], reason="合成確認")
    db.close()
    (tmp_path / "access_log").chmod(0o755)
    status, data = resident_request(server, "POST", "/api/hc/unlink",
                                    {"patient": target["patient_id"], "project": "1", "reason": "合成修正"}, cookie=cookie)
    assert status == 503 and json.loads(data)["error"] == "access_log_unavailable"
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    assert links.project_of(db, target["patient_id"]) == 1
    db.close()
    (tmp_path / "access_log").chmod(0o700)

    # A room outside the snapshot is rejected; the access record remains a submission,
    # never a successful application.
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    second = patient(db, me["staff_id"], name="合成 次郎")
    db.close()
    server.allowed = None
    status, data = resident_request(server, "POST", "/api/hc/link",
                                    {"patient": second["patient_id"], "project": 2, "reason": "合成確認"}, cookie=cookie)
    assert status == 400 and json.loads(data)["error"] == "project_not_allowed"
    entries = list(access_log.read(tmp_path))
    assert [(entry["project_id"], entry["outcome"]) for entry in entries] == [
        (1, "submit"), (1, "submit"), (2, "submit"), (2, "rejected")]


def test_register_script_is_served_and_never_builds_html():
    assert chat.FILES["homecare.js"][0] == "homecare.js"
    js = (chat.ASSETS / "homecare.js").read_text()
    assert "innerHTML" not in js and "localStorage" not in js and "sessionStorage" not in js
    # the staff session is an HttpOnly cookie: it must ride same-origin requests (and only those)
    kit = (chat.ASSETS / "ui_kit.js").read_text()
    assert '"X-MCS-CSRF"' in kit and 'credentials: "same-origin"' in kit and 'credentials: "omit"' not in kit + js
    assert "csrfPost(" in js
    # the binary upload is the one place raw fetch is allowed, and it must carry the same two protections
    assert js.count("fetch(") == 1 and "X-MCS-CSRF" in js and 'credentials: "same-origin"' in js
    assert "pharmacist" not in js, "the core screen must read occupation codes from api/hc/meta"
    module_js = (chat.ASSETS / chat.FILES["pharmacy.js"][0]).read_text()
    assert "innerHTML" not in module_js and "fetch(" not in module_js, "module screens post through the core's hcPost"
    assert "pharmacy.js" in (chat.ASSETS / "index.html").read_text()


def visit_values(patient_id, **values):
    return {"patient_id": patient_id, "kind": "pharmacy.home_visit", "visit_date": "2026-11-24", **values}


def test_visits_are_validated_versioned_and_audited(db):
    me = first_staff(db)
    row = patient(db, me["staff_id"])
    for bad, fields in (({"kind": "nursing.visit"}, ["kind"]), ({"visit_date": "2026-13-01"}, ["visit_date"]),
                        ({"visit_date": "2026-02-30"}, ["visit_date"]),
                        ({"start_time": "25:00"}, ["start_time"]), ({"start_time": "10:00\n"}, ["start_time"]),
                        ({"start_time": "１０:００"}, ["start_time"]), ({"start_time": False}, ["start_time"]),
                        ({"status": "done"}, ["staff_id"]),
                        ({"patient_id": 999}, ["patient_id"]), ({"extra": 1}, ["values"]),
                        ({"kind": None}, ["kind"]), ({"kind": ["pharmacy.home_visit"]}, ["kind"]),
                        ({"kind": {"pharmacy.home_visit": 1}}, ["kind"])):
        with pytest.raises(records.InvalidFields) as error:
            visits.create(db, REGISTRY, visit_values(row["patient_id"]) | bad, actor=me["staff_id"])
        assert error.value.fields == fields
    later = visits.create(db, REGISTRY, visit_values(row["patient_id"], start_time="14:00"), actor=me["staff_id"])
    early = visits.create(db, REGISTRY, visit_values(row["patient_id"], start_time="09:30", staff_id=me["staff_id"]),
                          actor=me["staff_id"])
    assert [item["visit_id"] for item in visits.for_day(db, "2026-11-24")] == [early["visit_id"], later["visit_id"]]
    done = visits.update(db, REGISTRY, early["visit_id"], {"status": "done", "note": "合成の記録"},
                         expected_version=1, actor=me["staff_id"])
    assert done["status"] == "done" and done["version"] == 2 and done["staff_name"] == "合成 薬剤師"
    with pytest.raises(homecare_store.Conflict):
        visits.update(db, REGISTRY, early["visit_id"], {"note": "x"}, expected_version=1, actor=me["staff_id"])
    # A kind whose module was since disabled stays valid while it is left unchanged.
    kept = visits.update(db, homecare_modules.Registry([]), later["visit_id"], {"note": "合成"},
                         expected_version=1, actor=me["staff_id"])
    assert kept["kind"] == "pharmacy.home_visit"
    with pytest.raises(records.InvalidFields):
        visits.update(db, REGISTRY, early["visit_id"], {"patient_id": 2}, expected_version=2, actor=me["staff_id"])
    with pytest.raises(ValueError, match="actor_required"):
        visits.create(db, REGISTRY, visit_values(row["patient_id"]), actor=None)
    kinds = [r["kind"] for r in db.execute("SELECT kind FROM audit_events WHERE kind LIKE 'visit.%'")]
    assert kinds == ["visit.create", "visit.create", "visit.update", "visit.update"]


def test_days_count_a_week_of_visits_by_status_in_one_read(db, monkeypatch):
    me = first_staff(db)
    row = patient(db, me["staff_id"])
    for day, status in (("2026-11-30", "planned"), ("2026-11-30", "planned"), ("2026-11-30", "cancelled"),
                        ("2026-12-01", "done"), ("2026-12-06", "planned"), ("2026-12-07", "planned"),
                        ("2026-11-29", "planned")):  # the last two fall outside the week
        visits.create(db, REGISTRY, visit_values(row["patient_id"], visit_date=day, status=status,
                                                 staff_id=me["staff_id"]), actor=me["staff_id"])
    queries = []
    db.set_trace_callback(queries.append)
    week = homecare_api.read(db, "days", {"from": "2026-11-30"}, registry=REGISTRY, mcs_patients=lambda: [])
    db.set_trace_callback(None)
    assert len([q for q in queries if q.lstrip().upper().startswith("SELECT")]) == 1  # one grouped query
    zero = {"planned": 0, "done": 0, "cancelled": 0}
    assert week == {"days": [
        {"date": "2026-11-30", **zero, "planned": 2, "cancelled": 1}, {"date": "2026-12-01", **zero, "done": 1},
        *({"date": f"2026-12-0{n}", **zero} for n in range(2, 6)), {"date": "2026-12-06", **zero, "planned": 1}]}
    for bad in ({}, {"from": "2026-02-30"}, {"from": "2026/11/30"}, {"from": ["2026-11-30"]},
                {"from": "9999-12-30"}):  # a week running past the last representable day
        with pytest.raises(ValueError, match="bad_request"):
            homecare_api.read(db, "days", bad, registry=REGISTRY, mcs_patients=lambda: [])


def test_patient_list_shows_each_patients_next_planned_visit_from_today(db, monkeypatch):
    me = first_staff(db)
    busy, idle, lapsed = (patient(db, me["staff_id"], name=name, kana=kana)
                          for name, kana in (("合成 一郎", "ア"), ("合成 二郎", "イ"), ("合成 三郎", "ウ")))
    plan = lambda row, day, **extra: visits.create(  # noqa: E731
        db, REGISTRY, visit_values(row["patient_id"], visit_date=day, **extra), actor=me["staff_id"])
    plan(busy, "2026-11-25", start_time="09:00")
    plan(busy, "2026-11-24")                        # untimed comes after a timed visit on the same day
    plan(busy, "2026-11-24", start_time="15:00")
    plan(busy, "2026-11-24", start_time="11:00", status="cancelled")
    plan(busy, "2026-11-20", start_time="08:00")    # overdue: not a next visit
    plan(lapsed, "2026-11-23", status="done", staff_id=me["staff_id"])
    plan(lapsed, "2026-11-22")
    monkeypatch.setattr(visits, "site_today", lambda: "2026-11-24")
    queries = []
    db.set_trace_callback(queries.append)
    rows = homecare_api.read(db, "patients", {}, registry=REGISTRY, mcs_patients=lambda: [])["items"]
    db.set_trace_callback(None)
    assert {row["patient_id"]: row["next_visit"] for row in rows} == {
        busy["patient_id"]: {"visit_date": "2026-11-24", "start_time": "15:00"},
        idle["patient_id"]: None, lapsed["patient_id"]: None}
    assert len([q for q in queries if "FROM visits" in q]) == 1  # one query for every patient


def test_api_lists_patients_not_participating_in_mcs(db):
    me = first_staff(db)
    linked_row = patient(db, me["staff_id"], name="合成 連携済み")
    unlinked_row = patient(db, me["staff_id"], name="合成 未連携")
    scope = lambda: [{"project_id": 11, "patient_name": "合成 連携済み"}]  # noqa: E731
    homecare_api.write(db, "link", {"patient": linked_row["patient_id"], "project": 11, "actor": me["staff_id"]},
                       registry=REGISTRY, allowed={11}, mcs_patients=scope)
    rows = homecare_api.read(db, "patients", {"link": "unlinked"}, registry=REGISTRY, mcs_patients=scope)["items"]
    ids = {row["patient_id"] for row in rows}
    assert unlinked_row["patient_id"] in ids and linked_row["patient_id"] not in ids
    assert all(row["project_id"] is None for row in rows)


def test_a_days_visits_carry_the_patients_caution_note(db):
    me = first_staff(db)
    row = patient(db, me["staff_id"], caution_note="合成の注意")
    visits.create(db, REGISTRY, visit_values(row["patient_id"]), actor=me["staff_id"])
    items = homecare_api.read(db, "visits", {"date": "2026-11-24"}, registry=REGISTRY, mcs_patients=lambda: [])
    assert [item["caution_note"] for item in items["items"]] == ["合成の注意"]


def test_a_done_visit_by_staff_who_since_left_can_still_be_corrected(db):
    me = first_staff(db)
    left = staff(db, me["staff_id"], name="合成 退職者", codes=("pharmacy.pharmacist",))
    row = patient(db, me["staff_id"])
    made = visits.create(db, REGISTRY, visit_values(row["patient_id"], staff_id=left["staff_id"], status="done"),
                         actor=me["staff_id"])
    records.update(db, "staff", left["staff_id"], {"active": False}, expected_version=1, actor=me["staff_id"],
                   registry=REGISTRY)
    fixed = visits.update(db, REGISTRY, made["visit_id"], {"note": "合成の訂正"}, expected_version=1,
                          actor=me["staff_id"])
    assert fixed["staff_id"] == left["staff_id"] and fixed["note"] == "合成の訂正"
    other = visits.create(db, REGISTRY, visit_values(row["patient_id"]), actor=me["staff_id"])
    with pytest.raises(records.InvalidFields) as error:  # a new choice of staff must still be active
        visits.update(db, REGISTRY, other["visit_id"], {"staff_id": left["staff_id"]}, expected_version=1,
                      actor=me["staff_id"])
    assert error.value.fields == ["staff_id"]


def test_visit_create_tx_rejects_non_integer_round_ids_before_the_round_lookup(db):
    me = first_staff(db)
    row = patient(db, me["staff_id"])
    for bad_round in ([1], {"x": 1}, "1", True):
        with pytest.raises(records.InvalidFields) as error:
            with homecare_store.transaction(db):
                visits.create_tx(db, REGISTRY, visit_values(row["patient_id"], round_id=bad_round), actor=me["staff_id"])
        assert error.value.fields == ["round_id"]


def test_only_pharmacists_record_a_home_visit_as_done_while_clerks_plan_deliver_and_enter_prescriptions(db):
    me = first_staff(db)
    clerk = staff(db, me["staff_id"])
    row = patient(db, me["staff_id"])
    planned = visits.create(db, REGISTRY, visit_values(row["patient_id"], staff_id=me["staff_id"]), actor=clerk["staff_id"])
    for actor, staff_id in ((clerk, me), (me, clerk)):  # the writer and the visitor both need the qualification
        with pytest.raises(ValueError, match="visit_not_qualified"):
            visits.update(db, REGISTRY, planned["visit_id"], {"status": "done", "staff_id": staff_id["staff_id"]},
                          expected_version=1, actor=actor["staff_id"])
    done = visits.update(db, REGISTRY, planned["visit_id"], {"status": "done"}, expected_version=1, actor=me["staff_id"])
    with pytest.raises(ValueError, match="visit_not_qualified"):  # a clerk does not rewrite the clinical record
        visits.update(db, REGISTRY, done["visit_id"], {"note": "合成"}, expected_version=2, actor=clerk["staff_id"])
    with pytest.raises(ValueError, match="visit_not_qualified"):  # nor cancels a visit that took place
        visits.update(db, REGISTRY, done["visit_id"], {"status": "cancelled"}, expected_version=2,
                      actor=clerk["staff_id"])
    delivered = visits.create(db, REGISTRY, visit_values(row["patient_id"], kind="pharmacy.delivery", status="done",
                                                         staff_id=clerk["staff_id"]), actor=clerk["staff_id"])
    assert delivered["status"] == "done"
    rx = prescriptions.create(db, {"patient_id": row["patient_id"], "issued_on": "2026-11-20",
                                   "lines": [{"drug_name": "合成錠A"}]}, actor=clerk["staff_id"])
    assert rx["lines"][0]["drug_name"] == "合成錠A"
    assert REGISTRY.describe()["done_requires"]["pharmacy.home_visit"] == ["pharmacy.pharmacist"]
    assert "pharmacy.delivery" not in REGISTRY.describe()["done_requires"]
    assert REGISTRY.describe()["visit_kinds"]["pharmacy.emergency_visit"] == "緊急の訪問"


def test_staff_without_qualifications_can_be_registered_but_never_complete_or_hold_a_clinical_role(db):
    me = first_staff(db, qualifications=[])  # the first administrator, as the enrollment link creates it
    assert me["qualifications"] == [] and me["admin"] == 1
    helper = staff(db, me["staff_id"], name="合成 補助", codes=())
    assert helper["qualifications"] == []
    pharmacist = staff(db, me["staff_id"], name="合成 薬剤師二", codes=("pharmacy.pharmacist",))
    row = patient(db, me["staff_id"])
    planned = visits.create(db, REGISTRY, visit_values(row["patient_id"], staff_id=pharmacist["staff_id"]),
                            actor=me["staff_id"])
    for actor, visitor in ((me, pharmacist), (pharmacist, helper)):  # neither the writer nor the visitor is exempt
        with pytest.raises(ValueError, match="visit_not_qualified"):
            visits.update(db, REGISTRY, planned["visit_id"], {"status": "done", "staff_id": visitor["staff_id"]},
                          expected_version=1, actor=actor["staff_id"])
    for member in (me, helper):
        with pytest.raises(ValueError, match="not_qualified"):
            team.assign(db, REGISTRY, row["patient_id"], member["staff_id"], "pharmacy.primary_pharmacist",
                        expected_assignments=[], actor=me["staff_id"])
    assert db.execute("SELECT count(*) FROM care_team").fetchone()[0] == 0
    done = visits.update(db, REGISTRY, planned["visit_id"], {"status": "done"}, expected_version=1,
                         actor=pharmacist["staff_id"])
    assert done["status"] == "done"


def test_prescriptions_keep_lines_in_order_with_an_optional_master_code(db):
    me = first_staff(db)
    row = patient(db, me["staff_id"])
    values = {"patient_id": row["patient_id"], "issued_on": "2026-11-20", "institution": "合成クリニック",
              "lines": [{"drug_name": "合成錠A", "code_system": "mhlw_medicine", "drug_code": "1234567F1020",
                         "dose": "1錠", "usage": "朝食後", "days": 14}, {"drug_name": "合成散B"}]}
    for line, field in (({"drug_name": ""}, "lines.1.drug_name"), ({"drug_name": "x", "drug_code": "1"},
                        "lines.1.drug_code"), ({"drug_name": "x", "days": 0}, "lines.1.days"),
                        ({"drug_name": "x", "code_system": "yj\n", "drug_code": "1149019F1020"}, "lines.1.drug_code"),
                        ({"drug_name": "x", "code_system": "yj", "drug_code": "1149019F1020\n"}, "lines.1.drug_code"),
                        ({"drug_name": "x", "code_system": " yj", "drug_code": "1149019F1020"}, "lines.1.drug_code"),
                        ({"drug_name": "x", "code_system": "yj", "drug_code": "A" * 20 + "\n"}, "lines.1.drug_code"),
                        ({"drug_name": "x", "started_on": "2026-02-31"}, "lines.1.started_on")):
        with pytest.raises(records.InvalidFields) as error:
            prescriptions.create(db, values | {"lines": [line]}, actor=me["staff_id"])
        assert error.value.fields == [field]
    with pytest.raises(records.InvalidFields) as error:
        prescriptions.create(db, values | {"lines": []}, actor=me["staff_id"])
    assert error.value.fields == ["lines"]
    created = prescriptions.create(db, values, actor=me["staff_id"])
    assert [line["drug_name"] for line in created["lines"]] == ["合成錠A", "合成散B"]
    assert created["lines"][0]["started_on"] is None and created["lines"][0]["ended_on"] is None
    period = prescriptions.create(db, values | {"issued_on": "2026-11-21", "lines": [
        {"drug_name": "合成錠A", "started_on": "2026-11-21", "ended_on": "2026-12-04"}]}, actor=me["staff_id"])
    assert period["lines"][0]["started_on"] == "2026-11-21" and period["lines"][0]["ended_on"] == "2026-12-04"
    with pytest.raises(records.InvalidFields) as error:
        prescriptions.create(db, values | {"lines": [{"drug_name": "x", "started_on": "2026-12-04",
                                                      "ended_on": "2026-11-21"}]}, actor=me["staff_id"])
    assert error.value.fields == ["lines.1.ended_on", "lines.1.started_on"]
    updated = prescriptions.update(db, created["prescription_id"], {"lines": [{"drug_name": "合成散B"}]},
                                   expected_version=1, actor=me["staff_id"])
    assert updated["version"] == 2 and [line["drug_name"] for line in updated["lines"]] == ["合成散B"]
    assert [item["prescription_id"] for item in prescriptions.for_patient(db, row["patient_id"])] == [
        period["prescription_id"], created["prescription_id"]]


def test_visit_sheet_and_module_routes_go_through_the_core_api(db):
    me = first_staff(db)
    row = patient(db, me["staff_id"])
    links.link(db, row["patient_id"], 11, actor=me["staff_id"])
    scope = lambda: [{"project_id": 11, "patient_name": "合成 花子"}]  # noqa: E731
    write = lambda op, body: homecare_api.write(db, op, {"actor": me["staff_id"], **body}, registry=REGISTRY,  # noqa: E731
                                                allowed=None, mcs_patients=scope)
    write("visit.create", {"values": visit_values(row["patient_id"], visit_date="2026-11-30")})
    write("visit.create", {"values": visit_values(row["patient_id"], visit_date="2026-11-10")})  # overdue plan
    for day in range(1, 61):  # many later plans must not push the latest done visit out of the sheet
        write("visit.create", {"values": visit_values(row["patient_id"], visit_date=f"2027-{1 + day // 28:02d}-"
                                                                            f"{1 + day % 28:02d}")})
    done = write("visit.create", {"values": visit_values(row["patient_id"], visit_date="2026-11-01",
                                                         staff_id=me["staff_id"], status="done")})
    write("pharmacy/prescription.create", {"values": {"patient_id": row["patient_id"], "issued_on": "2026-11-20",
                                                      "lines": [{"drug_name": "合成錠A"}]}})
    assert homecare_api.read(db, "sheet", {"patient": str(row["patient_id"])}, registry=REGISTRY,
                             mcs_patients=scope)["patient"]["patient_id"] == row["patient_id"]
    sheet = homecare_api.sheet(db, row["patient_id"], registry=REGISTRY, mcs_patients=scope, today="2026-11-20")
    assert [item["visit_date"] for item in sheet["next_visits"]] == ["2026-11-30", "2027-01-02", "2027-01-03"]
    assert sheet["recent_visits"][0]["visit_id"] == done["record"]["visit_id"]
    assert sheet["modules"]["pharmacy"]["prescriptions"][0]["lines"][0]["drug_name"] == "合成錠A"
    # 2026-11-01 with no start time: from the start of that day in Japan.
    assert sheet["mcs"] == {"project_id": 11, "patient_name": "合成 花子", "since": 1793458800, "kind": "patient_room"}
    outside = homecare_api.read(db, "sheet", {"patient": str(row["patient_id"])}, registry=REGISTRY,
                                mcs_patients=lambda: [])
    assert outside["mcs"] == {"project_id": None, "patient_name": None, "since": None, "kind": None}
    listed = homecare_api.read(db, "pharmacy/prescriptions", {"patient": str(row["patient_id"])},
                               registry=REGISTRY, mcs_patients=scope)
    assert len(listed["items"]) == 1 and listed["more"] is False
    first = homecare_api.read(db, "visits", {"patient": str(row["patient_id"])}, registry=REGISTRY, mcs_patients=scope)
    assert len(first["items"]) == 50 and first["more"] is True
    rest = homecare_api.read(db, "visits", {"patient": str(row["patient_id"]), "offset": "50"}, registry=REGISTRY,
                             mcs_patients=scope)
    # The next page carries on where the first stopped: no gap, no repeat, however long the history.
    assert len(rest["items"]) == 13 and rest["more"] is False
    assert {v["visit_id"] for v in first["items"]}.isdisjoint(v["visit_id"] for v in rest["items"])
    assert homecare_api.read(db, "visits", {"patient": str(row["patient_id"]), "offset": "5000"}, registry=REGISTRY,
                             mcs_patients=scope) == {"items": [], "more": False}
    for offset in ("-1", "x", "1.5"):
        with pytest.raises(ValueError, match="bad_request"):
            homecare_api.read(db, "visits", {"patient": str(row["patient_id"]), "offset": offset}, registry=REGISTRY,
                              mcs_patients=scope)
    for path in ("nursing/visits", "core/visits", "pharmacy/unknown"):
        with pytest.raises(ValueError, match="bad_request"):
            homecare_api.read(db, path, {"patient": "1"}, registry=REGISTRY, mcs_patients=scope)


class FakeServices:
    """Stands in for the GSI address search and openrouteservice; records what would have been sent."""

    def __init__(self, places):
        self.places, self.sent = places, []

    def __call__(self, request):
        self.sent.append(request)
        if request.full_url.startswith(route.GEOCODE_URL):
            address = parse_qs(urlsplit(request.full_url).query)["q"][0]
            return [{"geometry": {"coordinates": point}} for point in self.places.get(address, [])]
        body = json.loads(request.data)
        depart = body["vehicles"][0]["time_window"][0]
        # Ten minutes between stops; a window that closes before the first possible arrival cannot be met.
        # An early arrival waits for the window to open, as openrouteservice reports with waiting_time.
        jobs = [job for job in reversed(body["jobs"]) if job.get("time_windows", [[0, 10**6]])[0][1] >= depart + 600]
        if not jobs:
            return {"routes": [], "unassigned": [{"id": job["id"]} for job in body["jobs"]]}
        return {"routes": [{"steps": [{"type": "start"}] + [
            {"type": "job", "id": job["id"], "arrival": depart + 600 * n, "duration": 300 * n,
             "waiting_time": max(0, job.get("time_windows", [[0]])[0][0] - depart - 600 * n)}
            for n, job in enumerate(jobs, 1)] + [{"type": "end"}]}]}


def test_route_sends_addresses_only_caches_locations_and_lists_unlocated_visits(db, tmp_path):
    me = first_staff(db)
    settings_path = tmp_path / "route.json"
    settings_path.write_text(json.dumps({"openrouteservice_key": "synthetic-key-0000", "origin_address": "合成市1-1",
                                         "depart_time": "09:00"}))
    settings_path.chmod(0o644)
    with pytest.raises(SystemExit, match="chmod 600"):
        route.RouteSettings(settings_path)
    settings_path.chmod(0o600)
    settings = route.RouteSettings(settings_path)
    one = patient(db, me["staff_id"], name="合成 一郎", address="合成市2-2", caution_note="秘密のメモ")
    two = patient(db, me["staff_id"], name="合成 二郎", address="合成市3-3")
    none = patient(db, me["staff_id"], name="合成 三郎")
    early = patient(db, me["staff_id"], name="合成 四郎", address="合成市4-4")
    vague = patient(db, me["staff_id"], name="合成 五郎", address="合成区")
    ids = [visits.create(db, REGISTRY, visit_values(row["patient_id"], **extra), actor=me["staff_id"])["visit_id"]
           for row, extra in ((one, {"start_time": "10:00"}), (two, {}), (none, {}), (early, {"start_time": "08:00"}),
                              (vague, {}))]
    fake = FakeServices({"合成市1-1": [[139.7, 35.6]], "合成市2-2": [[139.71, 35.61]], "合成市3-3": [[139.72, 35.62]],
                         "合成市4-4": [[139.73, 35.63]], "合成区": [[139.74, 35.64], [135.5, 34.7]]})
    with pytest.raises(ValueError, match="route_unavailable"):
        route.plan(db, None, "2026-11-24", actor=me["staff_id"], fetch=fake)
    assert db.execute("SELECT COUNT(*) FROM audit_events WHERE kind='route.plan'").fetchone()[0] == 0
    result = route.plan(db, settings, "2026-11-24", actor=me["staff_id"], fetch=fake)
    # Sending addresses out leaves a record of who asked, for which day and how many visits — and nothing else.
    asked = db.execute("SELECT actor_staff_id, entity_id, before_json, after_json FROM audit_events "
                       "WHERE kind='route.plan'").fetchall()
    assert [tuple(row) for row in asked] == [
        (me["staff_id"], me["staff_id"], None, json.dumps({"date": "2026-11-24", "visits": 5}, sort_keys=True))]
    assert [stop["visit_id"] for stop in result["stops"]] == [ids[1], ids[0]]
    assert [stop["arrival"] for stop in result["stops"]] == ["09:10", "09:45"]  # waits for the 10:00 window
    # No address, or an address matching places far apart, is never guessed; an 08:00 booking cannot be met.
    assert result["unlocated"] == [ids[2], ids[4]] and result["unscheduled"] == [ids[3]]
    optimised = json.loads([r for r in fake.sent if r.full_url == route.OPTIMIZE_URL][0].data)
    assert [job["id"] for job in optimised["jobs"]] == [1, 2, 3]  # positions, not ledger visit IDs
    assert [job.get("time_windows") for job in optimised["jobs"]] == [  # the day's order: 08:00, 10:00, untimed
        [[7 * 3600 + 45 * 60, 8 * 3600 + 15 * 60]], [[9 * 3600 + 45 * 60, 10 * 3600 + 15 * 60]], None]
    # The day's rows carry the caution note for the screen; the route still sends only addresses out.
    assert "秘密のメモ" in [row["caution_note"] for row in visits.for_day(db, "2026-11-24")]
    sent = " ".join(r.full_url + (r.data or b"").decode() for r in fake.sent)
    assert "合成 一郎" not in sent and "秘密のメモ" not in sent and str(one["patient_id"]) not in sent.split("q=")[0]
    assert {(r.full_url.startswith(route.GEOCODE_URL), r.get_header("Authorization")) for r in fake.sent} == {
        (True, None), (False, "synthetic-key-0000")}  # the key goes to openrouteservice only, never to GSI
    geocoded = [r for r in fake.sent if r.full_url.startswith(route.GEOCODE_URL)]
    route.plan(db, settings, "2026-11-24", actor=me["staff_id"], fetch=fake)
    again = [r for r in fake.sent if r.full_url.startswith(route.GEOCODE_URL)]
    assert len(again) - len(geocoded) == 2  # the origin and the still-ambiguous address; found places are reused
    # A day whose every visit misses its window is a plan with no stops, not a failure.
    late = FakeServices({**fake.places})
    late_settings = tmp_path / "late.json"
    late_settings.write_text(json.dumps({"openrouteservice_key": "synthetic-key-0000", "origin_address": "合成市1-1",
                                         "depart_time": "12:00"}))
    late_settings.chmod(0o600)
    visits.update(db, REGISTRY, ids[1], {"start_time": "10:00"}, expected_version=1, actor=me["staff_id"])
    nothing = route.plan(db, route.RouteSettings(late_settings), "2026-11-24", actor=me["staff_id"], fetch=late)
    assert nothing["stops"] == [] and nothing["unscheduled"] == [ids[3], ids[0], ids[1]]
    failing = lambda request: (_ for _ in ()).throw(OSError("offline"))  # noqa: E731
    with pytest.raises(ValueError, match="route_failed"):
        route.plan(db, settings, "2026-11-24", actor=me["staff_id"], fetch=failing)


def test_route_groups_one_facility_round_into_one_stop_and_looks_up_the_building_once(db, tmp_path):
    me = first_staff(db)
    settings_path = tmp_path / "route.json"
    settings_path.write_text(json.dumps({"openrouteservice_key": "synthetic-key-0000", "origin_address": "合成市1-1",
                                         "depart_time": "09:00"}))
    settings_path.chmod(0o600)
    facility = facilities.create_facility(db, {"name": "合成施設", "address": "合成市9-9"}, actor=me["staff_id"])
    unit = facilities.create_unit(db, {"facility_id": facility["facility_id"], "name": "北棟"}, actor=me["staff_id"])
    residents = [patient(db, me["staff_id"], name="合成 一郎"), patient(db, me["staff_id"], name="合成 二郎")]
    for row in residents:
        facilities.start_residency(db, {"patient_id": row["patient_id"], "facility_id": facility["facility_id"],
                                        "unit_id": unit["unit_id"], "started_on": "2026-01-01"}, actor=me["staff_id"])
    made = rounds.create(db, REGISTRY, {"facility_id": facility["facility_id"], "unit_id": unit["unit_id"],
                                        "staff_id": me["staff_id"], "round_date": "2026-11-24",
                                        "start_time": "10:00", "kind": "pharmacy.home_visit"}, actor=me["staff_id"])
    fake = FakeServices({"合成市1-1": [[139.7, 35.6]], "合成市9-9": [[139.79, 35.69]]})
    result = route.plan(db, route.RouteSettings(settings_path), "2026-11-24", actor=me["staff_id"], fetch=fake)
    assert len(result["stops"]) == 1 and result["stops"][0]["visits"] == 2
    assert result["stops"][0]["patient_name"] == "合成施設"
    assert result["stops"][0]["visit_ids"] == [row["visit_id"] for row in made["visits"]]
    optimised = json.loads([r for r in fake.sent if r.full_url == route.OPTIMIZE_URL][0].data)
    assert len(optimised["jobs"]) == 1 and optimised["jobs"][0]["service"] == route.SERVICE_SECONDS * 2
    searches = [r.full_url for r in fake.sent if r.full_url.startswith(route.GEOCODE_URL)]
    assert sum("q=" in url and parse_qs(urlsplit(url).query)["q"] == ["合成市9-9"] for url in searches) == 1
    assert db.execute("SELECT count(*) FROM facility_locations WHERE facility_id=?",
                      (facility["facility_id"],)).fetchone()[0] == 1


def test_route_rejects_null_duplicate_and_malformed_route_replies(db, tmp_path):
    me = first_staff(db)
    path = tmp_path / "route.json"
    path.write_text(json.dumps({"openrouteservice_key": "synthetic-key-0000", "origin_address": "合成市1-1"}))
    path.chmod(0o600)
    row = patient(db, me["staff_id"], address="合成市2-2")
    visit = visits.create(db, REGISTRY, visit_values(row["patient_id"], start_time="10:00"), actor=me["staff_id"])
    settings = route.RouteSettings(path)

    def fetch(reply):
        def send(request):
            if request.full_url.startswith(route.GEOCODE_URL):
                return [{"geometry": {"coordinates": [139.7, 35.6]}}]
            return reply
        return send

    for reply in ({"routes": None}, {"routes": [{}, {}]},
                  {"routes": [{"steps": [{"type": "job", "id": 1, "arrival": 34200, "waiting_time": 1800},
                                           {"type": "job", "id": 1, "arrival": 34200, "waiting_time": 1800}]}]},
                  {"routes": [{"steps": [{"type": "job", "id": 1, "arrival": "34200"}]}]},
                  {"routes": [{"steps": [{"type": "job", "id": 1, "arrival": 34200, "waiting_time": -1}]}]},
                  {"routes": [{"steps": [{"type": "job", "id": 1, "arrival": -7140}]}]},
                  {"routes": [{"steps": [{"type": "job", "id": 1, "arrival": 93600}]}]},
                  {"routes": [{"steps": [{"type": "job", "id": 1, "arrival": 45000}]}]}):
        with pytest.raises(ValueError, match="route_failed"):
            route.plan(db, settings, "2026-11-24", actor=me["staff_id"], fetch=fetch(reply))

    empty = route.plan(db, settings, "2026-11-24", actor=me["staff_id"], fetch=fetch({"routes": []}))
    assert empty["stops"] == [] and empty["unscheduled"] == [visit["visit_id"]]
    ordered = route.plan(db, settings, "2026-11-24", actor=me["staff_id"], fetch=fetch(
        {"routes": [{"steps": [{"type": "start"}, {"type": "job", "id": 1, "arrival": 34200, "waiting_time": 1800, "duration": 300},
                               {"type": "end"}]}]}))
    assert [stop["visit_id"] for stop in ordered["stops"]] == [visit["visit_id"]]


def test_route_transport_refuses_other_hosts():
    with pytest.raises(ValueError, match="route_failed"):
        route._fetch(urllib.request.Request("https://example.invalid/"))


def test_route_settings_must_be_a_json_object(tmp_path):
    path = tmp_path / "route.json"
    for text in ("[]", "not json"):
        path.write_text(text)
        path.chmod(0o600)
        with pytest.raises(SystemExit, match="JSON object"):
            route.RouteSettings(path)


@pytest.mark.parametrize("reply, expected", [
    ([], None),  # no match: unlocated
    ([{"geometry": {"coordinates": [139.7, 35.6]}}], (139.7, 35.6)),
    ([{"geometry": {"coordinates": [10.0, 50.0]}}], None),  # outside Japan
    # Each result lies within 300 m of the first, but the outer two are about 400 m apart.
    ([{"geometry": {"coordinates": [139.7, 35.6]}}, {"geometry": {"coordinates": [139.7022, 35.6]}},
      {"geometry": {"coordinates": [139.6978, 35.6]}}], None),
])
def test_geocode_keeps_unmatched_and_ambiguous_addresses_unlocated(reply, expected):
    assert route.geocode("合成市1-1", fetch=lambda request: reply) == expected


@pytest.mark.parametrize("reply", [{"unexpected": 1}, [{"geometry": {}}], [{"geometry": {"coordinates": ["a", 1]}}]])
def test_geocode_reports_an_unusable_reply_as_a_failure(reply):
    with pytest.raises(ValueError, match="route_failed"):
        route.geocode("合成市1-1", fetch=lambda request: reply)


def test_route_fails_on_malformed_steps_and_keeps_the_day_bounded(db, tmp_path):
    me = first_staff(db)
    path = tmp_path / "route.json"
    path.write_text(json.dumps({"openrouteservice_key": "synthetic-key-0000", "origin_address": "合成市1-1"}))
    path.chmod(0o600)
    row = patient(db, me["staff_id"], address="合成市2-2")
    visits.create(db, REGISTRY, visit_values(row["patient_id"], start_time="23:55"), actor=me["staff_id"])
    sent = []

    def services(steps):
        def fetch(request):
            if request.full_url.startswith(route.GEOCODE_URL):
                return [{"geometry": {"coordinates": [139.7, 35.6]}}]
            sent.append(json.loads(request.data))
            return {"routes": [{"steps": steps}]}
        return fetch

    settings = route.RouteSettings(path)
    for steps in ({"type": "job"}, ["job"]):
        with pytest.raises(ValueError, match="route_failed"):
            route.plan(db, settings, "2026-11-24", actor=me["staff_id"], fetch=services(steps))
    assert sent[0]["vehicles"][0]["time_window"] == [9 * 3600, 86400]
    assert sent[0]["jobs"][0]["time_windows"] == [[23 * 3600 + 40 * 60, 86400]]
    # A failed search is not cached as a place: the next plan asks again.
    with pytest.raises(ValueError, match="route_failed"):
        route.plan(db, settings, "2026-11-24", actor=me["staff_id"],
                   fetch=lambda request: (_ for _ in ()).throw(OSError("offline")))
    assert db.execute("SELECT COUNT(*) FROM patient_locations").fetchone()[0] == 1  # the earlier success only


def test_an_existing_ledger_moves_to_resident_mode_after_its_administrator_adds_a_login(server):
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    me = first_staff(db)  # registered in ordinary mode, with no Tailscale login yet
    server.tailnet_host = TAILNET
    # Switched too soon: nobody is staff by login, and the register is not empty, so nothing answers.
    assert resident_request(server, "GET", "/", login="admin@example.invalid") == (403, chat.UNREGISTERED)
    assert resident_request(server, "POST", "/api/hc/staff.create", BODY, login="admin@example.invalid")[0] == 403
    # Recovery: back in ordinary mode the administrator adds their own login, then resident mode admits them.
    db.close()
    server.tailnet_host = None
    status, data, _mime = post(server, {"id": me["staff_id"], "expected_version": 1, "actor": me["staff_id"],
                                        "values": {"tailscale_login": "admin@example.invalid"}}, op="staff.update")
    assert status == 200 and json.loads(data)["record"]["tailscale_login"] == "admin@example.invalid"
    server.tailnet_host = TAILNET
    # Even with the login registered, the header alone opens nothing: an enrollment is issued for
    # the staff member and redeemed into a session, and only that session authenticates.
    assert resident_request(server, "GET", "/", login="admin@example.invalid") == (403, chat.UNREGISTERED)
    import homecare_sessions
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    ticket = homecare_sessions.issue_enrollment(db, staff_id=me["staff_id"])
    db.close()
    status, data = resident_request(server, "POST", "/api/hc/enroll", {"token": ticket}, login="admin@example.invalid")
    assert status == 200, data
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    cookie = homecare_sessions.create_session(db, me["staff_id"], "admin@example.invalid")
    db.commit()
    db.close()
    session = json.loads(resident_request(server, "GET", "/api/session", login="admin@example.invalid", cookie=cookie)[1])
    assert session["user"] == {"staff_id": me["staff_id"], "name": me["name"]}


def _stamp_snapshot(path):
    """A minimal published snapshot: one full post of patient 1, observed without any own stamp."""
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE messages (message_id INTEGER PRIMARY KEY, project_id INTEGER, "
               "content_hash TEXT, body_state TEXT)")
    db.execute("CREATE TABLE patients (project_id INTEGER PRIMARY KEY, is_archived INTEGER)")
    db.execute("CREATE TABLE message_metadata (message_id INTEGER, source TEXT, content TEXT, "
               "checked_at REAL, last_error TEXT)")
    db.execute("INSERT INTO messages VALUES (100, 1, ?, 'full')", ("ab" * 32,))
    db.execute("INSERT INTO patients VALUES (1, 0)")
    observed = json.dumps({"reactions": {"value": [{"type": "viewed", "count": 2, "self_reacted": False}],
                                         "observed_at": 1700000000.0}})
    db.execute("INSERT INTO message_metadata VALUES (100, 'capture', ?, 1700000000.0, NULL)", (observed,))
    db.commit()
    db.close()


def test_resident_stamp_endpoint_queues_only_server_verified_operations(server, tmp_path, monkeypatch):
    import mcs_util
    snapshot = tmp_path / "ledger-snapshot.db"
    _stamp_snapshot(snapshot)
    intake = tmp_path / "cmd_int"
    intake.mkdir()
    server.snapshot = snapshot
    server.cmd_int = intake
    server.allowed = None
    server.access_log_dir = tmp_path
    server.tailnet_host = TAILNET
    cookie, staff = enroll_session(server)
    cfg = {"mcs_account_user_id": 77, "stamps": {"enabled": True, "operators": [f"homecare:{staff['staff_id']}"]}}
    conf = tmp_path / "config.json"
    conf.write_text(json.dumps(cfg))
    monkeypatch.setattr(mcs_util, "CONF_PATH", conf)
    body = {"project_id": 1, "message_id": 100, "op": "add", "reaction_type": "accepted", "reason": "確認しました"}
    # No session, bad CSRF, or an operator outside stamps.operators never queues anything.
    assert resident_request(server, "POST", "/api/hc/stamp", body)[0] == 403
    bad_csrf = [("Host", TAILNET), ("Origin", "https://" + TAILNET), ("Sec-Fetch-Site", "same-origin"),
                ("Content-Type", "application/json"), ("Content-Length", str(len(json.dumps(body).encode()))),
                ("X-MCS-CSRF", "wrong")]
    assert resident_request(server, "POST", "/api/hc/stamp", body, cookie=cookie, headers=bad_csrf)[0] == 403
    cfg["stamps"]["operators"] = ["homecare:999"]
    conf.write_text(json.dumps(cfg))
    assert resident_request(server, "POST", "/api/hc/stamp", body, cookie=cookie)[0] == 403
    cfg["stamps"]["operators"] = [f"homecare:{staff['staff_id']}"]
    conf.write_text(json.dumps(cfg))
    # Extra browser-supplied fields — the actor above all — are refused, never trusted.
    assert resident_request(server, "POST", "/api/hc/stamp", {**body, "actor": "homecare:1"},
                            cookie=cookie)[0] == 400
    assert resident_request(server, "POST", "/api/hc/stamp", {**body, "project_id": 2}, cookie=cookie)[0] == 400
    assert resident_request(server, "POST", "/api/hc/stamp", {**body, "reason": "  "}, cookie=cookie)[0] == 400
    for oversized in ({**body, "project_id": 2**63}, {**body, "message_id": 2**63}):
        assert resident_request(server, "POST", "/api/hc/stamp", oversized, cookie=cookie)[0] == 400
    # A valid operation queues exactly one validated local command in the explicit intake.
    status, data = resident_request(server, "POST", "/api/hc/stamp", body, cookie=cookie)
    assert status == 200, data
    answer = json.loads(data)
    assert answer["outcome"] == "queued"  # never "sent" — the wire result is the ledger's receipt
    published = list(intake.iterdir())
    assert len(published) == 1
    req = json.loads(published[0].read_text())
    assert req["cmd"] == "ops.mcs_reaction_local" and req["actor"] == f"homecare:{staff['staff_id']}"
    assert req["mcs_user_id"] == 77 and req["source_hash"] == "ab" * 32
    assert req["expected_own"] == {"type": None, "observed_at": 1700000000.0}
    assert req["reaction_type"] == "accepted" and req["reason"] == "確認しました"
    assert published[0].name == req["command_id"] + ".json"
    import access_log
    entries = [entry for entry in access_log.read(tmp_path) if entry.get("op") == "stamp"]
    assert len(entries) == 1 and entries[0]["outcome"] == "submit"
    # A cancel against no observed own stamp never reaches the intake.
    cancel = {"project_id": 1, "message_id": 100, "op": "cancel", "reason": "取消"}
    assert resident_request(server, "POST", "/api/hc/stamp", cancel, cookie=cookie)[0] == 400
    # An unwritable intake answers unavailable rather than pretending.
    server.cmd_int = tmp_path / "missing"
    assert resident_request(server, "POST", "/api/hc/stamp", body, cookie=cookie)[0] == 503
    server.cmd_int = intake
    import notify_spool
    publish_file = notify_spool.publish_file
    monkeypatch.setattr(notify_spool, "publish_file",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("synthetic")))
    assert resident_request(server, "POST", "/api/hc/stamp", body, cookie=cookie)[0] == 503
    monkeypatch.setattr(notify_spool, "publish_file", publish_file)
    entries = [entry for entry in access_log.read(tmp_path) if entry.get("op") == "stamp"]
    assert [entry["outcome"] for entry in entries[-2:]] == ["submit", "enqueue_failed"]
    # An operation whose submission cannot be recorded is never published.
    before = set(intake.iterdir())
    monkeypatch.setattr(access_log, "record", lambda *a, **k: (_ for _ in ()).throw(OSError("synthetic")))
    status, data = resident_request(server, "POST", "/api/hc/stamp", body, cookie=cookie)
    assert status == 503 and json.loads(data)["error"] == "access_log_unavailable"
    assert set(intake.iterdir()) == before


def test_resident_stamp_reports_unreadable_provider_settings(server, tmp_path, monkeypatch):
    """A config write in progress is a temporary 503, not a dropped connection or a permission denial."""
    import mcs_util
    snapshot = tmp_path / "ledger-snapshot.db"
    _stamp_snapshot(snapshot)
    intake = tmp_path / "cmd_int"
    intake.mkdir()
    server.snapshot = snapshot
    server.cmd_int = intake
    server.access_log_dir = tmp_path
    server.tailnet_host = TAILNET
    cookie, staff = enroll_session(server)
    monkeypatch.setattr(mcs_util, "load_config",
                        lambda *a, **k: (_ for _ in ()).throw(mcs_util.ProviderSettingsUnreadable("synthetic")))
    body = {"project_id": 1, "message_id": 100, "op": "add", "reaction_type": "accepted", "reason": "確認しました"}
    status, data = resident_request(server, "POST", "/api/hc/stamp", body, cookie=cookie)
    assert status == 503 and json.loads(data)["error"] == "config_unreadable"
    assert list(intake.iterdir()) == []


def test_resident_stamp_status_reads_only_the_published_receipt(server, tmp_path):
    import uuid
    server.tailnet_host = TAILNET
    intake = tmp_path / "cmd_int"
    intake.mkdir()
    results = tmp_path / "cmd_results"
    results.mkdir()
    server.cmd_int = intake
    cookie, _staff = enroll_session(server)
    command_id = str(uuid.uuid4())
    # nothing published yet: the operation still waits for its drain
    status, data = resident_request(server, "GET", f"/api/hc/stamp-status?id={command_id}", cookie=cookie)
    assert status == 200 and json.loads(data)["state"] == "queued"
    for outcome, expected in (("confirmed", "confirmed"), ("rejected", "rejected"), ("unknown", "unknown"),
                              ("queued", "queued")):
        (results / (command_id + ".json")).write_text(json.dumps({"stamp_state": outcome, "error": "x"}))
        status, data = resident_request(server, "GET", f"/api/hc/stamp-status?id={command_id}", cookie=cookie)
        assert json.loads(data)["state"] == expected
    (results / (command_id + ".json")).write_text(json.dumps(
        {"outcome": "rejected", "error": "stamp_not_allowed"}))
    status, data = resident_request(server, "GET", f"/api/hc/stamp-status?id={command_id}", cookie=cookie)
    assert json.loads(data) == {"state": "rejected", "error": "stamp_not_allowed"}
    (results / (command_id + ".json")).write_text(json.dumps(
        {"outcome": "applied", "stamp_state": "rejected", "stamp_error": "stamp_own_changed"}))
    status, data = resident_request(server, "GET", f"/api/hc/stamp-status?id={command_id}", cookie=cookie)
    assert json.loads(data) == {"state": "rejected", "error": "stamp_own_changed"}
    # a malformed id never reaches the filesystem, and there is no path traversal
    assert resident_request(server, "GET", "/api/hc/stamp-status?id=../secret", cookie=cookie)[0] == 400
    assert resident_request(server, "GET", f"/api/hc/stamp-status?id={command_id}", cookie=None)[0] == 403


def test_resident_startup_can_enroll_before_the_first_snapshot(tmp_path, monkeypatch):
    """The resident server may start for enrollment while every MCS read still fails closed."""
    created = {}

    class FakeServer:
        def __init__(self, snapshot, allowed, *args, **kwargs):
            created["snapshot"] = snapshot
            created["kwargs"] = kwargs
            self.tailnet_host = kwargs.get("tailnet_host")
            self.url = "https://example.invalid/"
            self.socket_path = kwargs.get("socket_path")

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def serve_forever(self):
            pass

    monkeypatch.setattr(chat, "ChatServer", FakeServer)
    missing = tmp_path / "missing-snapshot.db"
    socket_path = tmp_path / "local-chat.sock"
    chat.main([
        "--snapshot", str(missing), "--all-patients",
        "--homecare-db", str(tmp_path / "homecare.db"),
        "--socket", str(socket_path), "--tailnet-host", "mac-mini.example-tailnet.ts.net",
        "--access-log-dir", str(tmp_path)])
    assert created["snapshot"] == missing
    assert created["kwargs"]["tailnet_host"] == "mac-mini.example-tailnet.ts.net"

def test_unpublished_snapshot_reads_fail_closed_as_unavailable(tmp_path):
    """A present but unpublished snapshot is a 503, not a request-shape error."""
    unpublished = tmp_path / "unpublished.db"
    sqlite3.connect(unpublished).close()
    handler = chat.ChatHandler.__new__(chat.ChatHandler)
    handler.server = SimpleNamespace(snapshot=unpublished, allowed=None, homecare=None)
    sent = []
    handler._send = lambda *args: sent.append(args)
    handler._mcs("patients", "")
    assert sent[0][0] == 503
    assert sent[0][1] == b'{"error": "snapshot_unavailable"}'



def test_scope_resolver_maps_people_facilities_units_and_home(db):
    import homecare_scope
    me = first_staff(db)
    clerk = staff(db, me["staff_id"])
    mine = patient(db, clerk["staff_id"], name="合成 受持")
    home = patient(db, clerk["staff_id"], name="合成 個人宅")
    resident = patient(db, clerk["staff_id"], name="合成 入居")
    ending = patient(db, clerk["staff_id"], name="合成 入居終了予定")
    future = patient(db, clerk["staff_id"], name="合成 入居予定")
    today = date.fromisoformat(visits.site_today())
    yesterday = (today - timedelta(days=1)).isoformat()
    tomorrow = (today + timedelta(days=1)).isoformat()
    now = time.time()
    with db:
        db.execute("INSERT INTO facilities(facility_id,name,created_at,updated_at) VALUES(1,'合成施設',?,?)", (now, now))
        db.execute("INSERT INTO facility_units(unit_id,facility_id,name,created_at,updated_at) VALUES(2,1,'合成ユニット',?,?)", (now, now))
        db.execute("INSERT INTO patient_residencies(patient_id,facility_id,unit_id,started_on) VALUES(?,1,2,'2026-01-01')",
                   (resident["patient_id"],))
        db.execute("INSERT INTO patient_residencies(patient_id,facility_id,unit_id,started_on,ended_on) VALUES(?,1,2,?,?)",
                   (ending["patient_id"], yesterday, tomorrow))
        db.execute("INSERT INTO patient_residencies(patient_id,facility_id,unit_id,started_on) VALUES(?,1,2,?)",
                   (future["patient_id"], tomorrow))
        db.execute("INSERT INTO care_team(patient_id,staff_id,role,started_at,started_by) VALUES(?,?,?,?,?)",
                   (mine["patient_id"], clerk["staff_id"], "core.clerk", now, clerk["staff_id"]))
        db.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,?,?,?)",
                   (mine["patient_id"], 101, "link", clerk["staff_id"], now))
        db.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,?,?,?)",
                   (resident["patient_id"], 103, "link", clerk["staff_id"], now))
    mine_scope = homecare_scope.scope_projects(db, "mine", actor=clerk["staff_id"], mcs_projects={101, 102, 103})
    assert mine_scope["projects"] == frozenset({101}) and mine_scope["patients"] == frozenset({mine["patient_id"]})
    unit = homecare_scope.scope_projects(db, "unit:2", mcs_projects={101, 103})
    assert unit["projects"] == frozenset({103}) and unit["unlinked"] == 1
    facility = homecare_scope.scope_projects(db, "facility:1", mcs_projects={103})
    assert facility["patients"] == frozenset({resident["patient_id"], ending["patient_id"]})
    import homecare_facilities
    assert homecare_facilities.list_facilities(db)[0]["residents"] == 2
    home_scope = homecare_scope.scope_projects(db, "home", mcs_projects={101, 102, 103})
    assert home_scope["patients"] == frozenset({mine["patient_id"], home["patient_id"], future["patient_id"]})
    assert home_scope["projects"] == frozenset({101})
    assert home_scope["unlinked"] == 2 and home_scope["unlinked_mcs"] == 1
    with pytest.raises(ValueError, match="actor_required"):
        homecare_scope.scope_projects(db, "mine")
    with pytest.raises(ValueError, match="bad_scope"):
        homecare_scope.scope_projects(db, "ward:1")


def test_scope_resolver_handles_six_hundred_patients_without_in_expansion(db):
    import homecare_scope
    me = first_staff(db)
    clerk = staff(db, me["staff_id"])
    now = time.time()
    with db:
        for number in range(600):
            pid = patient(db, clerk["staff_id"], name=f"合成 {number}")["patient_id"]
            db.execute("INSERT INTO patient_mcs_links(patient_id,project_id,action,actor_staff_id,at) VALUES(?,?,?,?,?)",
                       (pid, 1000 + number, "link", clerk["staff_id"], now))
    resolved = homecare_scope.scope_projects(db, "all", mcs_projects=range(1000, 1600))
    assert len(resolved["projects"]) == 600 and len(resolved["patients"]) == 600


def test_staff_events_share_the_day_and_block_visit_times_as_warnings(db):
    me = first_staff(db)
    actor = me["staff_id"]
    leave = schedule.create(db, REGISTRY, {"staff_id": actor, "kind": "core.leave", "event_date": "2026-06-15",
                                           "all_day": True, "title": "合成の休み"}, actor=actor)
    meeting = schedule.create(db, REGISTRY, {"staff_id": actor, "kind": "core.meeting", "event_date": "2026-06-16",
                                             "start_time": "10:00", "end_time": "11:00", "title": "合成会議"}, actor=actor)
    day = schedule.for_day(db, "2026-06-16")
    assert [row["title"] for row in day["events"]] == [meeting["title"]]
    target = patient(db, actor)
    answer = homecare_api.write(db, "visit.create", {"actor": actor, "values": {
        "patient_id": target["patient_id"], "staff_id": actor, "kind": "pharmacy.home_visit",
        "visit_date": "2026-06-16", "start_time": "10:30"}}, registry=REGISTRY, allowed=None, mcs_patients=list)
    assert answer["warnings"] == [{"code": "staff_unavailable", "event_id": meeting["event_id"],
                                   "kind": "core.meeting", "label": "会議", "title": "合成会議"}]
    answer = homecare_api.write(db, "visit.create", {"actor": actor, "values": {
        "patient_id": target["patient_id"], "staff_id": actor, "kind": "pharmacy.home_visit",
        "visit_date": "2026-06-15", "start_time": "10:30"}}, registry=REGISTRY, allowed=None, mcs_patients=list)
    assert answer["warnings"][0]["event_id"] == leave["event_id"]
    changed = schedule.update(db, REGISTRY, meeting["event_id"], {"title": "合成の定期会議"},
                              expected_version=meeting["version"], actor=actor)
    assert changed["title"] == "合成の定期会議" and changed["version"] == meeting["version"] + 1
    with pytest.raises(homecare_store.Conflict):
        schedule.update(db, REGISTRY, meeting["event_id"], {"title": "古い画面"}, expected_version=meeting["version"], actor=actor)


def test_core_event_kinds_work_without_an_occupation_module(tmp_path):
    registry = homecare_modules.Registry([])
    connection = homecare_store.connect(tmp_path / "homecare.db", registry.modules)
    me = records.create(connection, "staff", {"name": "合成 事務", "qualifications": ["core.clerk"]},
                        actor=None, registry=registry)
    made = schedule.create(connection, registry, {"staff_id": me["staff_id"], "kind": "core.training",
                                                  "event_date": "2026-06-15", "start_time": "13:00", "end_time": "14:00",
                                                  "title": "合成研修"}, actor=me["staff_id"])
    assert made["kind"] == "core.training" and "pharmacy.counter_shift" not in registry.event_kinds
    connection.close()


def test_daily_visit_output_is_audited_csv_safe_and_print_returns_rows_for_the_page(db):
    me = first_staff(db)
    actor = me["staff_id"]
    row = patient(db, actor, name="=合成 花子", address="東京都合成区1-2-3")
    visits.create(db, REGISTRY, {"patient_id": row["patient_id"], "staff_id": actor, "kind": "pharmacy.home_visit",
                                 "visit_date": "2026-06-15", "start_time": "10:00"}, actor=actor)
    answer = homecare_api.write(db, "output", {"actor": actor, "report": "daily-visits", "format": "csv",
                                               "fieldset": "address", "scope": {"date": "2026-06-15"}},
                                registry=REGISTRY, allowed=None, mcs_patients=list)
    assert answer.mime == "text/csv; charset=utf-8" and answer.headers[0][0] == "Content-Disposition"
    text = answer.data.decode("utf-8-sig")
    assert "'=合成 花子" in text and "東京都合成区1-2-3" in text
    facility = facilities.create_facility(db, {"name": "合成施設"}, actor=actor)
    unit = facilities.create_unit(db, {"facility_id": facility["facility_id"], "name": "北棟"}, actor=actor)
    facilities.start_residency(db, {"patient_id": row["patient_id"], "facility_id": facility["facility_id"],
                                    "unit_id": unit["unit_id"], "started_on": "2026-06-01", "room_label": "101"}, actor=actor)
    answer = homecare_api.write(db, "output", {"actor": actor, "report": "daily-visits", "format": "csv",
                                               "scope": {"date": "2026-06-15"}}, registry=REGISTRY, allowed=None,
                                mcs_patients=list)
    assert "合成施設 / 北棟 / 101" in answer.data.decode("utf-8-sig")
    logged = db.execute("SELECT report,format,fieldset,row_count,scope_json FROM output_events").fetchone()
    assert tuple(logged[:4]) == ("daily-visits", "csv", "address", 1)
    assert json.loads(logged[4]) == {"date": "2026-06-15", "staff_id": None}

    printed = homecare_api.write(db, "output", {"actor": actor, "report": "daily-visits", "format": "print",
                                                "fieldset": "standard", "scope": {"date": "2026-06-15"}},
                                 registry=REGISTRY, allowed=None, mcs_patients=list)
    assert printed == {"title": "その日の訪問の一覧", "date": "2026-06-15", "columns": list(homecare_outputs.FIELDSETS["standard"]),
                       "rows": [["10:00", "=合成 花子", "定期の訪問", "予定", "合成 薬剤師", "合成施設 / 北棟 / 101"]], "count": 1}
    assert db.execute("SELECT count(*) FROM output_events").fetchone()[0] == 3


def test_output_rendering_failure_leaves_no_output_record(db):
    me = first_staff(db)
    actor = me["staff_id"]
    row = patient(db, actor, name="合成😀花子")
    visits.create(db, REGISTRY, {"patient_id": row["patient_id"], "kind": "pharmacy.home_visit",
                                 "visit_date": "2026-06-15"}, actor=actor)
    with pytest.raises(ValueError, match="output_unencodable"):
        homecare_api.write(db, "output", {"actor": actor, "report": "daily-visits", "format": "csv",
                                          "encoding": "cp932", "scope": {"date": "2026-06-15"}},
                           registry=REGISTRY, allowed=None, mcs_patients=list)
    assert db.execute("SELECT count(*) FROM output_events").fetchone()[0] == 0


def test_output_route_returns_csv_bytes_with_a_download_header(server):
    db = homecare_store.connect(server.homecare, REGISTRY.modules)
    me = first_staff(db)
    row = patient(db, me["staff_id"])
    visits.create(db, REGISTRY, {"patient_id": row["patient_id"], "kind": "pharmacy.home_visit",
                                 "visit_date": "2026-06-15"}, actor=me["staff_id"])
    db.close()
    status, data, mime, headers = post(server, {"actor": me["staff_id"], "report": "daily-visits", "format": "csv",
                                                "scope": {"date": "2026-06-15"}}, op="output")
    assert status == 200 and mime.startswith("text/csv") and data.startswith(b"\xef\xbb\xbf")
    assert any(name == "Content-Disposition" and "daily-visits-2026-06-15.csv" in value for name, value in headers)

"""Synthetic-only module list, its start-up checks, the system audit allow-list and the inner write guards."""
from pathlib import Path
import re
import shutil
from types import SimpleNamespace

import pytest

import homecare_api
import homecare_catalog
import homecare_modules
import homecare_records as records
import homecare_store
import homecare_team as team
import mcs_config
import mcs_local_chat as chat
import mcs_util
import pharmacy_prescriptions as prescriptions
import remote_access_setup as remote

REGISTRY = homecare_catalog.registry(["pharmacy"])
HOST = "mac.example.ts.net"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def db(tmp_path):
    connection = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield connection
    connection.close()


@pytest.fixture
def nursing(monkeypatch):
    """A second, synthetic module so the order of a multi-module list can be seen."""
    monkeypatch.setitem(homecare_catalog.AVAILABLE, "nursing", homecare_modules.Module("nursing", "合成職種"))


def first_staff(db):
    return records.create(db, "staff", {"name": "合成 太郎", "qualifications": ["pharmacy.pharmacist"]},
                          actor=None, registry=REGISTRY)


def patient(db, actor):
    return records.create(db, "patient", {"name": "合成 花子", "kana": "ゴウセイ ハナコ", "phone": "000-0000-0000"},
                          actor=actor, registry=REGISTRY)


# --- the module list: one check, one source -------------------------------------------------------------------

@pytest.mark.parametrize("modules", [["unknown"], ["pharmacy", "unknown"], [], ["pharmacy", "pharmacy"], "pharmacy",
                                     [""], [1]])
def test_the_configuration_check_and_the_start_refuse_the_same_lists(modules):
    cfg = {"homecare": {"modules": modules}}
    errors = [error for error in mcs_config.validate_config(cfg)[0] if error.startswith("homecare")]
    assert len(errors) == 1
    with pytest.raises(ValueError, match="unknown_module|homecare_modules_invalid"):
        homecare_catalog.configured(cfg)
    if modules in (["unknown"], ["pharmacy", "unknown"]):
        assert "unknown" in errors[0] and "unknown" in homecare_catalog.refusal(cfg)


def test_a_multi_module_list_keeps_its_order_in_the_resident_arguments(nursing):
    cfg = {"remote_access": {"tailnet_host": HOST}, "homecare": {"modules": ["nursing", "pharmacy"]}}
    assert mcs_config.validate_config({**cfg, "mcs_login_id": "u", "notify_target": "local"})[0] == []
    argv = chat.resident_argv(cfg, "/合成/root")
    assert [argv[i + 1] for i, arg in enumerate(argv) if arg == "--homecare-module"] == ["nursing", "pharmacy"]
    assert [module.name for module in homecare_catalog.registry(homecare_catalog.configured(cfg)).modules] == \
        ["core", "nursing", "pharmacy"]


def test_the_resident_start_names_a_bad_module_instead_of_blaming_remote_access(monkeypatch):
    cfg = {"remote_access": {"tailnet_host": HOST}, "homecare": {"modules": ["合成不明"]}}
    monkeypatch.setattr(mcs_util, "load_config_checked", lambda *a, **k: cfg)
    with pytest.raises(SystemExit) as stopped:
        chat.main(["--resident"])
    assert "合成不明" in str(stopped.value.code) and "remote_access" not in str(stopped.value.code)
    monkeypatch.setattr(mcs_util, "load_config_checked", lambda *a, **k: {"homecare": {"modules": ["pharmacy"]}})
    with pytest.raises(SystemExit, match="remote_access is not configured"):
        chat.main(["--resident"])


def test_a_manual_start_uses_the_configured_list_and_the_flag_only_overrides_it(monkeypatch, nursing, tmp_path):
    started = []

    class Server:
        def __init__(self, *args, **kwargs):
            started.append(kwargs["modules"])
            raise ValueError("synthetic stop")

    monkeypatch.setattr(chat, "View", lambda path: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(chat, "ChatServer", Server)
    monkeypatch.setattr(mcs_util, "load_config_checked", lambda *a, **k: {"homecare": {"modules": ["nursing"]}})
    plain = ["--snapshot", str(tmp_path / "snapshot.db"), "--all-patients"]
    argv = plain + ["--homecare-db", str(tmp_path / "homecare.db")]
    for extra in ([], ["--homecare-module", "pharmacy"]):
        with pytest.raises(SystemExit):
            chat.main(argv + extra)
    assert started == [("nursing",), ["pharmacy"]]
    monkeypatch.setattr(mcs_util, "load_config_checked", lambda *a, **k: {"homecare": {"modules": ["合成不明"]}})
    with pytest.raises(SystemExit, match="合成不明"):
        chat.main(argv)
    monkeypatch.setattr(mcs_util, "load_config_checked", lambda *a, **k: None)
    with pytest.raises(SystemExit, match="config.json を読めない"):
        chat.main(argv)
    assert len(started) == 2
    # Without a home-care ledger no module is used, so the same unusable config does not stop the chat viewer.
    with pytest.raises(SystemExit):
        chat.main(plain)
    assert started[2:] == [None]


def _enroll_ledger(tmp_path, monkeypatch, cfg):
    ledger = tmp_path / "data" / "homecare.db"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    homecare_store.connect(ledger, REGISTRY.modules).close()
    monkeypatch.setattr(homecare_store, "default_path", lambda root: ledger)
    monkeypatch.setattr(mcs_util, "load_config_checked", lambda *a, **k: cfg)
    return SimpleNamespace(first_admin=True, staff_id=None)


def test_enrollment_uses_the_configured_list(tmp_path, monkeypatch, capsys):
    args = _enroll_ledger(tmp_path, monkeypatch, {"remote_access": {"tailnet_host": HOST},
                                                  "homecare": {"modules": ["pharmacy"]}})
    assert remote.enroll_command(args) == 0
    assert f"https://{HOST}/enroll?t=" in capsys.readouterr().out


@pytest.mark.parametrize("cfg, message", [({"homecare": {"modules": ["合成不明"]}}, "合成不明"),
                                          ({"homecare": {"modules": []}}, "homecare.modules"),
                                          (None, "config.json を読めない")])
def test_enrollment_stops_on_a_bad_or_unreadable_list(tmp_path, monkeypatch, capsys, cfg, message):
    args = _enroll_ledger(tmp_path, monkeypatch, cfg)
    assert remote.enroll_command(args) == 1
    out = capsys.readouterr().out
    assert message in out and "enroll?t=" not in out


# --- audit: one actor per row, system actors only for their declared kinds ---------------------------------------

def test_the_system_audit_writes_only_the_kinds_its_actor_declares(db):
    with homecare_store.transaction(db):
        homecare_store.system_audit(db, REGISTRY, "core.import", "import.batch", 1, None, {"state": "held"})
    for system, kind in (("core.import", "visit.create"), ("core.import", "importer"),
                         ("core.suggestions", "import.batch"), ("core.unknown", "import.batch"), ("core.import", None)):
        with pytest.raises(ValueError, match="unknown_system_actor"), homecare_store.transaction(db):
            homecare_store.system_audit(db, REGISTRY, system, kind, 1, None, {})
    assert [tuple(row) for row in db.execute("SELECT system_code,kind FROM audit_events")] == \
        [("core.import", "import.batch")]
    with pytest.raises(ValueError, match="may write nothing"):
        homecare_modules.Module("nursing", "合成職種", system_actors={"nursing.job": homecare_modules.SystemActor("合成", ())})


def test_a_staff_audit_row_never_carries_a_system_code(db):
    me = first_staff(db)
    for actor in ("core.import", None, True, 1.0):
        with pytest.raises(ValueError, match="actor_required"), homecare_store.transaction(db):
            homecare_store.audit(db, actor, "patient.update", 1, None, {})
    before = db.execute("SELECT count(*) FROM audit_events").fetchone()[0]
    with pytest.raises(ValueError, match="actor_required"):
        homecare_api.write(db, "patient.create", {"actor": "core.import", "values": {"name": "合成 花子"}},
                           registry=REGISTRY, allowed=None, mcs_patients=set())
    assert db.execute("SELECT count(*) FROM audit_events").fetchone()[0] == before
    assert db.execute("SELECT count(*) FROM audit_events WHERE system_code IS NOT NULL").fetchone()[0] == 0
    assert db.execute("SELECT actor_staff_id FROM audit_events").fetchone()[0] == me["staff_id"]


def test_the_system_audit_columns_arrive_on_a_ledger_at_0006_and_keep_its_rows(tmp_path):
    partial = tmp_path / "core-0006"
    partial.mkdir()
    for source in sorted(homecare_modules.CORE.migrations.glob("*.sql"))[:6]:
        shutil.copy(source, partial / source.name)
    path = tmp_path / "homecare.db"
    old = homecare_store.connect(path, [homecare_modules.Module("core", "共通", partial)])
    assert "system_code" not in {row[1] for row in old.execute("PRAGMA table_info(audit_events)")}
    old.execute("INSERT INTO staff(name,admin,active,version,created_at,updated_at) VALUES('合成 太郎',1,1,1,0,0)")
    old.execute("INSERT INTO audit_events(at,actor_staff_id,kind,entity_id,before_json,after_json) "
                "VALUES(1,1,'staff.create',1,NULL,'{}')")
    old.close()
    db = homecare_store.connect(path, REGISTRY.modules)
    try:
        assert [tuple(row) for row in db.execute(
            "SELECT actor_staff_id,kind,system_code,source_json FROM audit_events")] == [(1, "staff.create", None, None)]
        assert db.execute("SELECT 1 FROM schema_migrations WHERE module='core' AND number=7").fetchone() is not None
    finally:
        db.close()
    # The older code (core up to 0006) then refuses the ledger instead of writing to it.
    with pytest.raises(RuntimeError, match="newer"):
        homecare_store.connect(path, [homecare_modules.Module("core", "共通", partial)])


# --- inner (_tx) functions make the input checks themselves -------------------------------------------------------

def test_inner_record_functions_check_their_input(db):
    me = first_staff(db)
    row = patient(db, me["staff_id"])
    with homecare_store.transaction(db):
        for bad in (None, ["name"], "合成"):
            with pytest.raises(records.InvalidFields):
                records.create_tx(db, "patient", bad, actor=me["staff_id"], registry=REGISTRY)
            with pytest.raises(records.InvalidFields):
                records.update_tx(db, "patient", row["patient_id"], bad, expected_version=1, actor=me["staff_id"],
                                  registry=REGISTRY)
        for version in (True, "1", 1.0, None):
            with pytest.raises(records.InvalidFields):
                records.update_tx(db, "patient", row["patient_id"], {"note": "合成"}, expected_version=version,
                                  actor=me["staff_id"], registry=REGISTRY)
        created = records.create_tx(db, "patient", {"name": "合成 次郎", "phone": "000-0000-0000"}, actor=me["staff_id"], registry=REGISTRY)
        updated = records.update_tx(db, "patient", created["patient_id"], {"name": "合成 三郎"}, expected_version=1,
                                    actor=me["staff_id"], registry=REGISTRY)
    assert updated["name"] == "合成 三郎" and updated["version"] == 2
    with pytest.raises(RuntimeError, match="outside transaction"):
        records.create_tx(db, "patient", {"name": "合成"}, actor=me["staff_id"], registry=REGISTRY)


def test_inner_prescription_functions_check_their_input_and_keep_the_patient(db):
    me = first_staff(db)
    one, other = patient(db, me["staff_id"]), patient(db, me["staff_id"])
    values = {"patient_id": one["patient_id"], "issued_on": "2026-11-20", "lines": [{"drug_name": "合成錠A"}]}
    with homecare_store.transaction(db):
        with pytest.raises(records.InvalidFields):
            prescriptions.create_tx(db, ["合成"], actor=me["staff_id"])
        rx = prescriptions.create_tx(db, values, actor=me["staff_id"])
        for bad, version in (({"patient_id": other["patient_id"]}, 1), ({"note": "合成"}, True),
                             ({"note": "合成"}, "1"), ("合成", 1)):
            with pytest.raises(records.InvalidFields):
                prescriptions.update_tx(db, rx["prescription_id"], bad, expected_version=version, actor=me["staff_id"])
        kept = prescriptions.update_tx(db, rx["prescription_id"], {"note": "合成"}, expected_version=1,
                                       actor=me["staff_id"])
    assert kept["patient_id"] == one["patient_id"] and kept["note"] == "合成" and kept["version"] == 2


def test_inner_team_functions_check_their_input(db):
    me = first_staff(db)
    row, role = patient(db, me["staff_id"]), "pharmacy.primary_pharmacist"
    with homecare_store.transaction(db):
        for bad_role, seen in ((role, None), (role, (1,)), (role, ["1"]), (role, [True]), (["x"], [])):
            with pytest.raises(ValueError, match="bad_request"):
                team.assign_tx(db, REGISTRY, row["patient_id"], me["staff_id"], bad_role,
                               expected_assignments=seen, actor=me["staff_id"])
        assignment = team.assign_tx(db, REGISTRY, row["patient_id"], me["staff_id"], role,
                                    expected_assignments=[], actor=me["staff_id"])
        with pytest.raises(ValueError, match="actor_required"):
            team.end_tx(db, REGISTRY, assignment, actor="core.import")
        team.end_tx(db, REGISTRY, assignment, actor=me["staff_id"])
    assert team.current(db, row["patient_id"]) == []


# --- core screen text and names do not name a profession (#620) ---------------------------------------------------

_PROFESSION = re.compile(r"薬剤師|薬局")


def test_core_screen_text_and_names_do_not_name_a_profession():
    script = (ROOT / "mcs/views/local_chat/homecare.js").read_text(encoding="utf-8")
    strings = re.findall(r'"((?:[^"\\\n]|\\.)*)"', script)
    assert [text for text in strings if _PROFESSION.search(text)] == []
    api = (ROOT / "mcs/homecare/core/homecare_api.py").read_text(encoding="utf-8")
    routes = re.findall(r'(?:op|route) == "([^"]+)"', api)
    assert routes and [name for name in routes if "pharm" in name] == []
    tables = [name for sql in homecare_modules.CORE.migrations.glob("*.sql")
              for name in re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)", sql.read_text(encoding="utf-8"))]
    assert tables and [name for name in tables if "pharm" in name] == []

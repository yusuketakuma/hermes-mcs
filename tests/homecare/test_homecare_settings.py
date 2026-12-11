"""System settings: schema-declared keys, atomic multi-key writes, versions, rights and audit — synthetic only."""
import json

import pytest

import homecare_catalog
import homecare_modules
import homecare_records
import homecare_settings
import homecare_store

REGISTRY = homecare_catalog.registry(["pharmacy"])


@pytest.fixture
def db(tmp_path):
    conn = homecare_store.connect(tmp_path / "homecare.db", REGISTRY.modules)
    yield conn
    conn.close()


@pytest.fixture
def staff(db):
    admin = homecare_records.create(db, "staff", {"name": "管理者", "admin": True}, actor=None, registry=REGISTRY)["staff_id"]
    plain = homecare_records.create(db, "staff", {"name": "一般"}, actor=admin, registry=REGISTRY)["staff_id"]
    return admin, plain


def _update(db, actor, changes, *, reason="運用の決定", admin=True, resident=True):
    with homecare_store.transaction(db):
        return homecare_settings.update_tx(db, REGISTRY, actor, changes, reason=reason, admin=admin, resident=resident)


def test_defaults_merge_and_versions(db, staff):
    admin, _ = staff
    snap = homecare_settings.read(db, REGISTRY)
    assert snap["settings"]["core.tasks.default_due_days"]["value"] == 7
    assert snap["settings"]["core.tasks.default_due_days"]["version"] == 0
    out = _update(db, admin, [{"key": "core.tasks.default_due_days", "value": 14, "expected_version": 0}])
    assert out["updated"] == [{"key": "core.tasks.default_due_days", "version": 1}]
    snap = homecare_settings.read(db, REGISTRY)
    assert snap["settings"]["core.tasks.default_due_days"]["value"] == 14
    assert homecare_settings.value(db, REGISTRY, "core.tasks.default_due_days") == 14


def test_multi_key_update_is_atomic(db, staff):
    admin, _ = staff
    with pytest.raises(ValueError, match="version_conflict"):
        _update(db, admin, [
            {"key": "core.tasks.default_due_days", "value": 14, "expected_version": 0},
            {"key": "core.schedule.generation_horizon_days", "value": 60, "expected_version": 9}])
    assert homecare_settings.value(db, REGISTRY, "core.tasks.default_due_days") == 7  # nothing written


def test_unknown_and_disabled_module_keys_are_refused_and_values_kept(db, staff):
    admin, _ = staff
    with pytest.raises(ValueError, match="unknown_setting"):
        _update(db, admin, [{"key": "core.nothing.real", "value": 1, "expected_version": 0}])
    core_only = homecare_modules.Registry([])  # pharmacy disabled
    with pytest.raises(ValueError, match="module_disabled"):
        with homecare_store.transaction(db):
            homecare_settings.update_tx(db, core_only, admin,
                                        [{"key": "pharmacy.report.footer_note", "value": "x", "expected_version": 0}],
                                        reason="r", admin=True, resident=True)
    # a stored pharmacy value survives the module being disabled
    _update(db, admin, [{"key": "pharmacy.report.footer_note", "value": "固定文言", "expected_version": 0}])
    row = db.execute("SELECT value_json FROM homecare_settings WHERE key='pharmacy.report.footer_note'").fetchone()
    assert json.loads(row["value_json"]) == "固定文言"
    assert homecare_settings.read(db, core_only)["settings"] == {} or \
        "pharmacy.report.footer_note" not in homecare_settings.read(db, core_only)["settings"]


def test_type_range_and_enum_validation(db, staff):
    admin, _ = staff
    for change in ({"key": "core.tasks.default_due_days", "value": "14", "expected_version": 0},
                   {"key": "core.tasks.default_due_days", "value": 0, "expected_version": 0},
                   {"key": "core.security.normal_mode_write_level", "value": "everything", "expected_version": 0},
                   {"key": "pharmacy.delivery.default_confirmation_required", "value": 1, "expected_version": 0}):
        with pytest.raises(ValueError, match="invalid_fields"):
            _update(db, admin, [change])


def test_security_sensitive_settings_need_admin_and_resident(db, staff):
    admin, plain = staff
    key = "core.security.normal_mode_write_level"
    with pytest.raises(ValueError, match="admin_required"):
        _update(db, plain, [{"key": key, "value": "read_only", "expected_version": 0}], admin=False)
    with pytest.raises(ValueError, match="resident_required"):
        _update(db, admin, [{"key": key, "value": "read_only", "expected_version": 0}], resident=False)
    out = _update(db, admin, [{"key": key, "value": "read_only", "expected_version": 0}])
    assert out["updated"][0]["version"] == 1


def test_reason_is_required_and_audit_keeps_before_after(db, staff):
    admin, _ = staff
    with pytest.raises(ValueError, match="reason_required"):
        _update(db, admin, [{"key": "core.tasks.default_due_days", "value": 3, "expected_version": 0}], reason=" ")
    _update(db, admin, [{"key": "core.tasks.default_due_days", "value": 3, "expected_version": 0}], reason="試験の理由")
    row = db.execute("SELECT before_json,after_json FROM audit_events WHERE kind='settings.update'").fetchone()
    before, after = json.loads(row["before_json"]), json.loads(row["after_json"])
    assert before["value"] == 7 and after["value"] == 3 and after["reason"] == "試験の理由"

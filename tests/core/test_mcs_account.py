"""The canonical MCS execution-account binding (pharmacy-shared account)."""
import mcs_account
import mcs_config


def _cfg(**kw):
    base = {"mcs_login_id": "login", "notify_target": "target"}
    base.update(kw)
    return base


def test_canonical_only_binds():
    assert mcs_account.resolve_account(_cfg(mcs_account_user_id=42)) == (42, "bound")
    assert mcs_account.account_user_id(_cfg(mcs_account_user_id=42)) == 42


def test_legacy_alias_still_binds_with_migration_guide():
    cfg = _cfg(stamps={"account_user_id": 7})
    assert mcs_account.resolve_account(cfg) == (7, "legacy_alias")
    errors, warnings = mcs_config.validate_config(cfg)
    assert not [e for e in errors if "account" in e]
    assert any("mcs_account_user_id" in w for w in warnings)


def test_matching_duplicate_binds_with_dedupe_guide():
    cfg = _cfg(mcs_account_user_id=7, stamps={"account_user_id": 7})
    assert mcs_account.resolve_account(cfg) == (7, "bound_duplicate")
    errors, warnings = mcs_config.validate_config(cfg)
    assert not errors
    assert any("重複" in w for w in warnings)


def test_conflict_is_an_error_and_binds_nothing():
    cfg = _cfg(mcs_account_user_id=7, stamps={"account_user_id": 8})
    assert mcs_account.resolve_account(cfg) == (None, "alias_conflict")
    assert mcs_account.account_user_id(cfg) is None
    errors, _warnings = mcs_config.validate_config(cfg)
    assert any("mcs_account_user_id" in e for e in errors)


def test_unbound_stamps_enabled_is_an_error():
    errors, _w = mcs_config.validate_config(
        _cfg(stamps={"enabled": True, "operator": "slack:T1:U1"}))
    assert any("mcs_account_user_id" in e for e in errors)


def test_bound_stamps_enabled_validates():
    errors, _w = mcs_config.validate_config(
        _cfg(mcs_account_user_id=5, stamps={"enabled": True, "operator": "slack:T1:U1"}))
    assert not errors


def test_legacy_alias_stamps_enabled_still_validates():
    errors, _w = mcs_config.validate_config(
        _cfg(stamps={"enabled": True, "operator": "slack:T1:U1", "account_user_id": 5}))
    assert not errors

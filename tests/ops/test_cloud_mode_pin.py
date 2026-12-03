"""An omitted cloud_llm.mode is written as the value it resolves to, through the settings writer."""
import hashlib
import json
import stat

import pytest

import cloud_policy
import mcs_util
import provider_settings
import semantic_jev
import update_migrations
from setup_config_snapshot import _init_pin_cloud_mode

BASE = {"mcs_login_id": "synthetic-login", "notify_target": "synthetic-target"}
KEYS = {"anthropic": "MCS_ANTHROPIC_API_KEY", "openai": "MCS_OPENAI_API_KEY"}


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(mcs_util, "CONF_PATH", str(tmp_path / "config.json"))
    for name in KEYS.values():
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _write(root, cfg, *, keys=(), env_mode=0o600):
    path = root / "config.json"
    path.write_text(json.dumps(cfg))
    path.chmod(0o600)
    if keys:
        env = root / ".env"
        env.write_text("".join(f"{KEYS[name]}=synthetic-{name}\n" for name in keys))
        env.chmod(env_mode)
    return path


def _decision(path, keys):
    return cloud_policy.resolve_selection(json.loads(path.read_text()), str(path.parent),
                                          available_providers=tuple(keys))


def _backups(root):
    return sorted(root.glob("config.json" + update_migrations.CLOUD_MODE_BACKUP_SUFFIX + "*"))


@pytest.mark.parametrize("keys, block, written", [
    (("anthropic",), {}, {"mode": "on", "project_ids": None}),
    (("anthropic",), {"project_ids": [7]}, {"mode": "on", "project_ids": [7]}),
    (("openai",), {"provider": "openai"}, {"provider": "openai", "mode": "on", "project_ids": None}),
])
def test_omitted_mode_is_written_without_changing_the_decision(root, keys, block, written):
    path = _write(root, {**BASE, "cloud_llm": block}, keys=keys)
    original = path.read_bytes()
    before = _decision(path, keys)
    assert update_migrations.pin_cloud_mode(root) == "written"
    assert json.loads(path.read_text())["cloud_llm"] == {**written, "cost_limit_required": True}
    assert _decision(path, keys) == before
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    [backup] = _backups(root)
    assert backup.read_bytes() == original and stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert update_migrations.pin_cloud_mode(root) == "unchanged"
    assert len(_backups(root)) == 1


@pytest.mark.parametrize("block, keys, env_mode", [
    ({"mode": "off"}, ("anthropic",), 0o600),
    # an omitted off stays omitted: an explicit off would retire cloud-owned units locally
    ({}, (), 0o600),
    ({"project_ids": [7]}, (), 0o600),
    # without any spending cap the omitted mode stays off; an explicit on would send uncapped
    ({"daily_cost_limit_usd": None, "monthly_cost_limit_usd": None}, ("anthropic",), 0o600),
    # a key that cannot be read is not the same as no key
    ({}, ("anthropic",), 0o644),
])
def test_explicit_or_unsafe_configs_are_left_alone(root, block, keys, env_mode):
    path = _write(root, {**BASE, "cloud_llm": block}, keys=keys, env_mode=env_mode)
    original = path.read_bytes()
    assert update_migrations.pin_cloud_mode(root) == "unchanged"
    assert path.read_bytes() == original and not _backups(root)


def _split_install(root):
    common = {**BASE, "cloud_llm": {"provider": "auto", "provider_order": ["anthropic", "openai"]},
              "semantic": {"mode": "off"}}
    path = _write(root, common, keys=("openai",))
    directory = root / "data" / "provider_settings"
    directory.mkdir(parents=True, mode=0o700)
    providers = {"anthropic": {"model": cloud_policy.PROVIDERS["anthropic"], "budget": {
        "daily_cost_limit_usd": 1, "monthly_cost_limit_usd": 1}},
        "openai": {"model": cloud_policy.PROVIDERS["openai"], "budget": {
            "daily_cost_limit_usd": 2, "monthly_cost_limit_usd": 3}},
        "jev": {"model": semantic_jev.JEV_MODEL, "daily_request_budget": 0, "until": None}}
    hashes = {}
    for name, value in providers.items():
        raw = json.dumps(value).encode()
        (directory / (name + ".json")).write_bytes(raw)
        (directory / (name + ".json")).chmod(0o600)
        hashes[name] = hashlib.sha256(raw).hexdigest()
    authority = root / "data" / ".provider-settings-authority.json"
    authority.write_text(json.dumps({"version": 2, "state": "committed", "files": hashes,
        "common_policy_sha256": provider_settings.common_policy_digest(common)}))
    authority.chmod(0o600)
    return path, authority


def test_split_install_keeps_its_authority_record(root):
    path, _authority = _split_install(root)
    before = cloud_policy.resolve_selection(mcs_util.load_config(str(path)), str(root),
                                            available_providers=("openai",))

    assert update_migrations.pin_cloud_mode(root) == "written"

    loaded = mcs_util.load_config(str(path))
    assert loaded["cloud_llm"]["mode"] == "on" and loaded["cloud_llm"]["project_ids"] is None
    assert loaded["cloud_llm"]["cost_limit_required"] is True
    owners = {model: name for name, model in cloud_policy.PROVIDERS.items()}
    state = provider_settings.read(root, model_owners=owners, jev_model=semantic_jev.JEV_MODEL)
    assert state["mode"] == "split" and state["common"]["cloud_llm"]["mode"] == "on"
    assert cloud_policy.resolve_selection(loaded, str(root), available_providers=("openai",)) == before
    assert len(_backups(root)) == 1


def test_init_writes_on_only_when_the_facility_review_lets_it_send(root, monkeypatch):
    import external_transfer
    without = dict(BASE)
    _init_pin_cloud_mode(without, ("missing", None), str(root))
    assert "cloud_llm" not in without
    monkeypatch.setenv("MCS_ANTHROPIC_API_KEY", "synthetic-pending")
    # a new config starts with a pending review, which holds the key's on
    cfg = dict(BASE)
    _init_pin_cloud_mode(cfg, ("missing", None), str(root))
    assert "cloud_llm" not in cfg
    external_transfer.require(str(root))
    external_transfer.acknowledge(by="synthetic-admin", reason="synthetic review", services=["anthropic"],
                                  confirm_human=True, root=str(root), command_id="synthetic")
    _init_pin_cloud_mode(cfg, ("missing", None), str(root))
    assert cfg["cloud_llm"] == {"mode": "on", "project_ids": None, "cost_limit_required": True}
    kept = {**BASE, "cloud_llm": {"mode": "shadow", "project_ids": [3]}}
    _init_pin_cloud_mode(kept, ("missing", None), str(root))
    assert kept["cloud_llm"] == {"mode": "shadow", "project_ids": [3]}
    # an existing config is left to the update migration
    existing = dict(BASE)
    _init_pin_cloud_mode(existing, ("legacy", None), str(root))
    assert "cloud_llm" not in existing


def test_update_defers_while_a_slack_setup_is_in_progress(root, monkeypatch):
    import slack_channel_setup
    path = _write(root, {**BASE, "cloud_llm": {}}, keys=("anthropic",))
    original = path.read_bytes()
    monkeypatch.setattr(slack_channel_setup, "read", lambda _root: {"state": "blocked"})
    assert update_migrations.pin_cloud_mode(root) == "deferred"
    assert path.read_bytes() == original and not _backups(root)
    converged = {"state": "applied", "flags_ready": True, "plan": {"surfaces": {"text": True, "card": False}}}
    monkeypatch.setattr(slack_channel_setup, "read", lambda _root: converged)
    assert update_migrations.pin_cloud_mode(root) == "written"


def test_post_merge_step_never_fails_the_update(root, monkeypatch, capsys):
    import update_runtime_migration
    monkeypatch.setattr(update_runtime_migration, "HOME", str(root))
    path = _write(root, {**BASE}, keys=("anthropic",))
    update_runtime_migration._pin_cloud_mode()
    assert json.loads(path.read_text())["cloud_llm"] == {"mode": "on", "project_ids": None,
                                                         "cost_limit_required": True}

    def unreadable():
        raise mcs_util.ProviderSettingsUnreadable("synthetic")
    import config_edit
    monkeypatch.setattr(config_edit, "read_strict", unreadable)
    update_runtime_migration._pin_cloud_mode()
    assert "cloud_llm.mode の書き足し" in capsys.readouterr().err


def test_a_failed_copy_aside_saves_nothing(root, monkeypatch):
    import safe_io
    path, authority = _split_install(root)
    files = {p: p.read_bytes() for p in (path, authority)}

    def full_disk(*_args):
        raise OSError("synthetic no space")
    monkeypatch.setattr(safe_io, "publish_new_bytes", full_disk)
    with pytest.raises(update_migrations.MigrationError):
        update_migrations.pin_cloud_mode(root)
    assert {p: p.read_bytes() for p in files} == files
    assert "mode" not in mcs_util.load_config(str(path))["cloud_llm"]
    owners = {model: name for name, model in cloud_policy.PROVIDERS.items()}
    assert provider_settings.read(root, model_owners=owners, jev_model=semantic_jev.JEV_MODEL)["mode"] == "split"


def test_removing_both_caps_after_the_pin_stops_sending_as_before(root):
    import config_edit
    import environment_diagnostics
    path = _write(root, {**BASE, "cloud_llm": {}}, keys=("anthropic",))
    assert update_migrations.pin_cloud_mode(root) == "written"
    uncapped = {"cloud_llm.daily_cost_limit_usd": None, "cloud_llm.monthly_cost_limit_usd": None}
    # the budget command keeps an explicit null; the save itself is not refused
    assert config_edit.apply(uncapped, dict(uncapped), origin="cloud_llm_budget")[1] == []
    pinned = json.loads(path.read_text())
    implicit = {**BASE, "cloud_llm": {"daily_cost_limit_usd": None, "monthly_cost_limit_usd": None}}
    before, after = (cloud_policy.resolve_selection(cfg, str(root), available_providers=("anthropic",))
                     for cfg in (implicit, pinned))
    assert before[0]["mode"] == "off" and before[1] == [cloud_policy.COST_LIMIT_REQUIRED]
    assert after == before
    assert any("cost_limit_required" in warning
               for warning in environment_diagnostics.cloud_setting_warnings(pinned, root))
    # the operator's own uncapped on: deleting the field restores it, as before the pin
    assert config_edit.apply({"cloud_llm.cost_limit_required": None}, origin="settings")[1] == []
    own = cloud_policy.resolve_selection(json.loads(path.read_text()), str(root),
                                         available_providers=("anthropic",))
    assert own[0]["mode"] == "on" and own[1] == []


def test_a_pending_facility_review_leaves_the_mode_unwritten(root, monkeypatch):
    import external_transfer
    path = _write(root, {**BASE, "cloud_llm": {}}, keys=("anthropic",))
    external_transfer.require(str(root))
    assert _decision(path, ("anthropic",))[2] == "anthropic"
    original = path.read_bytes()
    assert update_migrations.pin_cloud_mode(root) == "unchanged"
    assert path.read_bytes() == original and not _backups(root)

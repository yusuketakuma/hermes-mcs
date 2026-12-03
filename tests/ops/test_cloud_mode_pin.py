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
    ((), {}, {"mode": "off"}),
    ((), {"project_ids": [7]}, {"mode": "off", "project_ids": [7]}),
])
def test_omitted_mode_is_written_without_changing_the_decision(root, keys, block, written):
    path = _write(root, {**BASE, "cloud_llm": block}, keys=keys)
    original = path.read_bytes()
    before = _decision(path, keys)
    assert update_migrations.pin_cloud_mode(root) == "written"
    assert json.loads(path.read_text())["cloud_llm"] == written
    assert _decision(path, keys) == before
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    [backup] = _backups(root)
    assert backup.read_bytes() == original and stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert update_migrations.pin_cloud_mode(root) == "unchanged"
    assert len(_backups(root)) == 1


@pytest.mark.parametrize("block, keys, env_mode", [
    ({"mode": "off"}, ("anthropic",), 0o600),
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


def test_split_install_keeps_its_authority_record(root):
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
    before = cloud_policy.resolve_selection(mcs_util.load_config(str(path)), str(root),
                                            available_providers=("openai",))

    assert update_migrations.pin_cloud_mode(root) == "written"

    loaded = mcs_util.load_config(str(path))
    assert loaded["cloud_llm"]["mode"] == "on" and loaded["cloud_llm"]["project_ids"] is None
    owners = {model: name for name, model in cloud_policy.PROVIDERS.items()}
    state = provider_settings.read(root, model_owners=owners, jev_model=semantic_jev.JEV_MODEL)
    assert state["mode"] == "split" and state["common"]["cloud_llm"]["mode"] == "on"
    assert cloud_policy.resolve_selection(loaded, str(root), available_providers=("openai",)) == before
    assert len(_backups(root)) == 1


@pytest.mark.parametrize("pending, written", [
    (False, {"mode": "off"}),
    (True, {"mode": "on", "project_ids": None}),
])
def test_init_writes_the_mode_the_saved_keys_resolve_to(root, monkeypatch, pending, written):
    if pending:
        monkeypatch.setenv("MCS_ANTHROPIC_API_KEY", "synthetic-pending")
    cfg = dict(BASE)
    _init_pin_cloud_mode(cfg, ("missing", None), str(root))
    assert cfg["cloud_llm"] == written
    kept = {**BASE, "cloud_llm": {"mode": "shadow", "project_ids": [3]}}
    _init_pin_cloud_mode(kept, ("missing", None), str(root))
    assert kept["cloud_llm"] == {"mode": "shadow", "project_ids": [3]}
    # an existing config is left to the update migration
    existing = dict(BASE)
    _init_pin_cloud_mode(existing, ("legacy", None), str(root))
    assert "cloud_llm" not in existing


def test_update_defers_while_a_slack_setup_is_pending(root, monkeypatch):
    import slack_channel_setup
    path = _write(root, {**BASE, "cloud_llm": {}}, keys=("anthropic",))
    original = path.read_bytes()
    monkeypatch.setattr(slack_channel_setup, "read", lambda _root: {"state": "blocked"})
    assert update_migrations.pin_cloud_mode(root) == "deferred"
    assert path.read_bytes() == original and not _backups(root)

"""Receipted operational settings changes: validation, deferred publication and replay."""
import json
import uuid

import pytest

from ledger import Ledger
import mcs_requests
import mcs_util
import settings_ops


@pytest.fixture
def conf(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "mcs_login_id": "synthetic-login",
        "notify_target": "slack:C11111111",
        "notify": {"card_thread": True},
    }))
    monkeypatch.setattr(mcs_util, "CONF_PATH", str(path))
    return path


def _req(cfg, changes, **extra):
    req = {
        "version": 1,
        "cmd": settings_ops.CMD,
        "command_id": str(uuid.uuid4()),
        "actor": "synthetic-human",
        "human_confirmed": True,
        "project_id": None,
        "reason": "synthetic approval",
        "changes": changes,
        "expected_config_hash": settings_ops.approval_hash({"mode": "legacy", "config": cfg}, cfg, None),
    }
    req.update(extra)
    return req


def test_settings_apply_receipt_records_reason_and_is_idempotent(conf, tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    cfg = json.loads(conf.read_text())
    req = _req(cfg, {"notify.card_thread": False})

    first = mcs_requests.apply_command(db, req)
    second = mcs_requests.apply_command(db, req)
    saved = json.loads(conf.read_text())
    stored = json.loads(db.db.execute(
        "SELECT receipt_json FROM command_receipts WHERE command_id=?",
        (req["command_id"],)).fetchone()[0])

    assert first == second
    assert first["outcome"] == "applied"
    assert first["reason"] == stored["reason"] == "synthetic approval"
    assert saved["notify"]["card_thread"] is False
    assert stored["settings_apply"]["keys"] == ["notify.card_thread"]
    db.close()


def test_interrupted_publication_is_finished_by_same_command_replay(conf, tmp_path, monkeypatch):
    db = Ledger(str(tmp_path / "ledger.db"))
    cfg = json.loads(conf.read_text())
    req = _req(cfg, {"notify.card_thread": False})
    real_publish = settings_ops._publish

    def fail_once(before, after, changes, command_id, model_provider=None):
        raise RuntimeError("synthetic stop after commit")
    monkeypatch.setattr(settings_ops, "_publish", fail_once)
    with pytest.raises(RuntimeError, match="synthetic stop"):
        mcs_requests.apply_command(db, req)
    assert json.loads(conf.read_text())["notify"]["card_thread"] is True

    monkeypatch.setattr(settings_ops, "_publish", real_publish)
    replayed = mcs_requests.apply_command(db, req)
    assert replayed["outcome"] == "applied"
    assert json.loads(conf.read_text())["notify"]["card_thread"] is False
    db.close()


def test_secret_like_or_runtime_keys_are_not_accepted(conf, tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    cfg = json.loads(conf.read_text())
    for changes in ({"slack.token": "synthetic-secret"}, {"runtime_mode": "standalone"}):
        req = _req(cfg, changes)
        receipt = mcs_requests.apply_command(db, req)
        assert receipt["outcome"] == "rejected"
        assert receipt["error"] in {"settings_key_forbidden", "bad_request"}
    assert "token" not in json.loads(conf.read_text()).get("slack", {})
    db.close()


def test_heartbeat_url_is_not_accepted_into_settings_receipts():
    assert settings_ops.validate_changes(
        {"health.heartbeat_url": "https://monitor.example/synthetic-secret"}) == "settings_key_forbidden"
    assert settings_ops.validate_changes(
        {"health": {"heartbeat_url": "https://monitor.example/synthetic-secret"}}) == "settings_key_forbidden"


def test_stale_expected_config_is_rejected_without_writing(conf, tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    cfg = json.loads(conf.read_text())
    req = _req(cfg, {"notify.card_thread": False})
    cfg["notify"]["card_thread"] = True
    cfg["notify_max_age_h"] = 48
    conf.write_text(json.dumps(cfg))
    receipt = mcs_requests.apply_command(db, req)
    assert receipt["outcome"] == "rejected"
    assert receipt["error"] == "settings_changed"
    assert json.loads(conf.read_text())["notify"]["card_thread"] is True
    db.close()



def test_overlapping_block_and_member_changes_are_rejected():
    assert settings_ops.validate_changes({"notify": {"card_thread": True}, "notify.card_thread": False}) is None
    assert list(settings_ops.ordered_changes({"notify.card_thread": False, "notify": {"card_thread": True}})) == ["notify", "notify.card_thread"]


def test_provider_owned_overlap_is_rejected():
    assert settings_ops.validate_changes({"semantic": {}, "semantic.daily_request_budget": 1}) == "settings_key_overlap"



def test_model_unset_replay_refuses_changed_auto_provider(monkeypatch):
    persistent = {"mode": "split", "common": {}, "providers": {}}
    meta = ("root", {}, {"common": {}, "providers": {}}, "openai")
    monkeypatch.setattr(settings_ops, "read_current", lambda: (persistent, {}, meta))
    with pytest.raises(ValueError, match="settings_changed"):
        settings_ops._publish(persistent, "0" * 64, {"cloud_llm.model": None},
                              "11111111-1111-4111-8111-111111111111", "anthropic")


def test_approval_hash_tracks_external_provider_selection(monkeypatch):
    import cloud_policy
    cfg = {"mcs_login_id": "synthetic-login", "notify_target": "slack:C11111111"}
    state = {"mode": "legacy", "config": cfg}
    selected = {"provider": "anthropic", "mode": "on", "model": "claude"}
    monkeypatch.setattr(cloud_policy, "resolve_selection",
                        lambda cfg, root: (selected, [], None))
    first = settings_ops.approval_hash(state, cfg, None)
    selected["provider"] = "openai"
    second = settings_ops.approval_hash(state, cfg, None)
    assert first != second


@pytest.mark.parametrize("changes", [
    {"notify.slack": {"bot_token": "synthetic-secret"}},
    {"notify": {"slack": {"app_token": "synthetic-secret"}}},
    {"cloud_llm": {"api_key": "synthetic-secret"}},
    {"notify": {"lineworks": {"accounts": [{"client_secret": "synthetic-secret"}]}}},
    # A dotted key must not pose as the data-keyed user_names path.
    {"notify": {"lineworks.user_names": {"client_secret": "synthetic-secret"}}},
    # A list in place of user_names does not inherit its data-keyed treatment.
    {"notify.lineworks": {"user_names": [{"bot_token": "synthetic-secret"}]}},
])
def test_secret_keys_nested_in_values_are_rejected(conf, tmp_path, changes):
    db = Ledger(str(tmp_path / "ledger.db"))
    receipt = mcs_requests.apply_command(db, _req(json.loads(conf.read_text()), changes))
    stored = db.db.execute("SELECT receipt_json FROM command_receipts").fetchone()[0]
    db.close()
    assert receipt["outcome"] == "rejected"
    assert receipt["error"] == "settings_key_forbidden"
    assert "synthetic-secret" not in stored
    assert "synthetic-secret" not in conf.read_text()


def test_route_epoch_route_ids_are_data_not_setting_keys():
    epochs = {"token-renewal": 2, "secretary": 3}
    assert settings_ops.validate_changes({"notify": {"route_epochs": epochs}}) is None
    assert settings_ops.validate_changes({"notify.route_epochs": epochs}) is None
    assert settings_ops.validate_changes(
        {"notify": {"route_epochs": {"team": {"bot_token": "x"}}}}) == "settings_key_forbidden"


def test_lineworks_user_ids_are_data_not_setting_keys():
    names = {"secretary@example.jp": "合成 秘書", "token-desk@example.jp": "合成 窓口"}
    assert settings_ops.validate_changes({"notify": {"lineworks": {"user_names": names}}}) is None
    assert settings_ops.validate_changes({"notify.lineworks": {"user_names": names}}) is None
    # A secret-like setting key next to (or inside) the data map is still refused.
    assert settings_ops.validate_changes(
        {"notify.lineworks": {"user_names": names, "client_secret": "x"}}) == "settings_key_forbidden"
    assert settings_ops.validate_changes(
        {"notify.lineworks": {"user_names": {"u1": {"bot_token": "x"}}}}) == "settings_key_forbidden"


def test_settings_reason_limit_matches_the_cli_contract(conf, tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    cfg = json.loads(conf.read_text())
    receipt = mcs_requests.apply_command(db, _req(cfg, {"notify.card_thread": False}, reason="x" * 201))
    db.close()
    assert receipt["outcome"] == "rejected"
    assert json.loads(conf.read_text())["notify"]["card_thread"] is True


def test_superseded_approval_retry_is_not_reported_as_saved(conf, tmp_path, monkeypatch):
    db = Ledger(str(tmp_path / "ledger.db"))
    cfg = json.loads(conf.read_text())
    first = _req(cfg, {"notify.card_thread": False})
    real_publish = settings_ops._publish

    def busy(before, after, changes, command_id, model_provider=None):
        raise ValueError("config_busy")
    monkeypatch.setattr(settings_ops, "_publish", busy)
    with pytest.raises(ValueError, match="config_busy"):
        mcs_requests.apply_command(db, first)
    monkeypatch.setattr(settings_ops, "_publish", real_publish)
    second = _req(cfg, {"notify_max_age_h": 48})
    assert mcs_requests.apply_command(db, second)["outcome"] == "applied"

    with pytest.raises(ValueError, match="settings_changed"):
        mcs_requests.apply_command(db, first)
    saved = json.loads(conf.read_text())
    db.close()
    assert saved["notify"]["card_thread"] is True
    assert saved["notify_max_age_h"] == 48

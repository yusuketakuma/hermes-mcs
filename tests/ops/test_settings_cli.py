"""Unified settings command: change collection, guarded apply and machine-readable plan."""
import json
from types import SimpleNamespace

import pytest

import mcs_util
import settings_cli


@pytest.fixture
def conf(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "mcs_login_id": "synthetic-login",
        "notify_target": "slack:C11111111",
        "notify": {"interactive": "slack", "route_epoch": 4,
                   "slack": {"profile": "synthetic", "application_id": "A1",
                             "team_id": "T1", "channel_id": "C11111111",
                             "allowed_user_ids": ["U1"], "project_ids_auto": True}},
        "install_args": ["--with-tailscale"],
        "remote_access": {},
    }))
    monkeypatch.setattr(mcs_util, "CONF_PATH", str(path))
    monkeypatch.setattr(mcs_util, "HOME", str(tmp_path))
    monkeypatch.setattr(settings_cli, "sync_services", lambda: 0)
    monkeypatch.setattr(settings_cli, "restart_connections", lambda cfg: None)
    monkeypatch.setattr(settings_cli, "sync_hermes_card_scope", lambda cfg, previous=None: True)
    def fake_receipt(req):
        if req["changes"]:
            saved, errors = settings_cli.config_edit.apply(
                req["changes"], origin="settings", command_id=req["command_id"])
        else:
            errors = []
        return {"command_id": req["command_id"], "outcome": "rejected" if errors else "applied",
                "error": "settings_invalid" if errors else None}
    monkeypatch.setattr(settings_cli, "record_settings_approval", fake_receipt)
    return path


def _args(**values):
    base = dict(notify_card=None, notify_text=None, notify_system=None,
                preview_privacy=None, card_thread=None, semantic_mode=None,
                ocr=None, ocr_executable=None, local_llm_url=None,
                local_llm_model=None, local_llm_admission=None,
                runtime_mode=None, set=None, local_screen=None,
                digest_compact=None, digest_skip_quiet=None,
                morning_brief=None, morning_brief_suppress_digest=None,
                confirm_human=True, reason="synthetic approval", command_id=None,
                actor="synthetic-human", expected_config_hash=None)
    base.update(values)
    return SimpleNamespace(**base)


def test_target_change_increments_route_epoch_atomically(conf):
    args = _args(notify_text="discord:123456789012345678")
    assert settings_cli.apply_settings(args) == 0
    saved = json.loads(conf.read_text())
    assert saved["notify_target"] == "discord:123456789012345678"
    assert saved["notify"]["route_epoch"] == 5


def test_notify_off_is_saved_instead_of_removing_required_target(conf):
    args = _args(notify_text="off", notify_system="off")
    assert settings_cli.apply_settings(args) == 0
    saved = json.loads(conf.read_text())
    assert saved["notify_target"] == "off"
    assert saved["notify_system_target"] == "off"


def test_unchanged_target_does_not_create_route_noise(conf):
    args = _args(notify_text="slack:C11111111")
    assert settings_cli.apply_settings(args) == 0
    assert json.loads(conf.read_text())["notify"]["route_epoch"] == 4


def test_invalid_destination_is_rejected_before_write(conf):
    args = _args(notify_text="teams:bad")
    assert settings_cli.apply_settings(args) == 2
    assert json.loads(conf.read_text())["notify_target"] == "slack:C11111111"


def test_apply_requires_human_reason(conf):
    args = _args(notify_card="off", confirm_human=False)
    assert settings_cli.apply_settings(args) == 2
    assert json.loads(conf.read_text())["notify"]["interactive"] == "slack"


def test_ocr_enable_requires_executable(conf):
    args = _args(ocr="on")
    assert settings_cli.apply_settings(args) == 2
    assert "attachment_ocr" not in json.loads(conf.read_text())


def test_plan_is_machine_readable_and_notes_installer_capability(conf, capsys):
    args = _args(ocr="on", ocr_executable="/opt/synthetic/bin/ocr")
    assert settings_cli.plan(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["route"] == "apply"
    assert report["changes"]["attachment_ocr.enabled"] is True
    assert any("yomitoku" in note for note in report["notes"])


def test_set_accepts_json_and_preserves_null_removal_semantics(conf):
    args = _args(set=["notify.card_thread=false", "notify_max_age_h=24"])
    assert settings_cli.apply_settings(args) == 0
    saved = json.loads(conf.read_text())
    assert saved["notify"]["card_thread"] is False
    assert saved["notify_max_age_h"] == 24


def test_morning_delivery_flags_can_be_changed_and_listed(conf, capsys):
    args = _args(digest_compact="off", digest_skip_quiet="off",
                 morning_brief="off", morning_brief_suppress_digest="off")
    assert settings_cli.apply_settings(args) == 0
    saved = json.loads(conf.read_text())
    assert saved["daily_digest"]["compact_with_periodic"] is False
    assert saved["daily_digest"]["skip_when_quiet"] is False
    assert saved["periodic_summary"]["morning_brief"] is False
    assert saved["periodic_summary"]["morning_brief_suppress_digest"] is False
    assert settings_cli.main(["list"]) == 0
    out = capsys.readouterr().out
    for key in ("daily_digest.compact_with_periodic", "daily_digest.skip_when_quiet",
                "periodic_summary.morning_brief", "periodic_summary.morning_brief_suppress_digest"):
        assert f"  {key}: off（設定）" in out
    assert "mcs settings plan --digest-compact off" in out


def test_morning_delivery_line_names_the_actual_fallback(conf, capsys):
    cfg = json.loads(conf.read_text())
    cfg["daily_digest"] = {"enabled": True}
    cfg["periodic_summary"] = {"enabled": True, "target": "slack:C22222222"}
    conf.write_text(json.dumps(cfg))
    assert settings_cli.morning_delivery(cfg) == "まとめ配信に合流（日次サマリーは抑止）"
    cfg["periodic_summary"]["morning_brief_suppress_digest"] = False
    assert settings_cli.morning_delivery(cfg) == "まとめ配信と日次サマリー"
    cfg["periodic_summary"]["target"] = cfg["notify_target"]  # destination separation leaves no chat brief
    assert settings_cli.morning_delivery(cfg) == "日次サマリーを単独で送信"
    cfg["daily_digest"]["enabled"] = False
    assert settings_cli.morning_delivery(cfg) == "なし"


def test_list_never_prints_secret_file_contents(conf, capsys):
    data = conf.parent / "data"
    data.mkdir()
    secret = data / "slack-credentials.json"
    secret.write_text('{"bot_token":"xox' + 'b-SYNTHETIC_PRIVATE_MARKER","app_token":"xapp-SYNTHETIC_PRIVATE_MARKER"}')
    secret.chmod(0o600)
    assert settings_cli.main(["list", "--json"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["credentials_present"]["slack"] is True
    assert "SYNTHETIC_PRIVATE_MARKER" not in out


def test_scope_option_preserves_whole_notify_and_applies_card_switch(conf):
    args = _args(notify_card="slack", slack_channel="C22222222", slack_users="U1,U2",
                 slack_projects="101,102")
    assert settings_cli.apply_settings(args) == 0
    saved = json.loads(conf.read_text())["notify"]
    assert saved["interactive"] == "slack"
    assert saved["slack"]["channel_id"] == "C22222222"
    assert saved["slack"]["allowed_user_ids"] == ["U1", "U2"]
    assert saved["slack"]["project_ids"] == [101, 102]
    assert saved["slack"]["project_ids_auto"] is False
    assert saved["team_id" if False else "slack"]["team_id"] == "T1"


def test_deep_generic_set_is_rejected_instead_of_writing_dotted_key(conf):
    args = _args(set=['notify.slack.channel_id="C99999999"'])
    assert settings_cli.apply_settings(args) == 2
    saved = json.loads(conf.read_text())["notify"]
    assert saved["slack"]["channel_id"] == "C11111111"
    assert "slack.channel_id" not in saved


def test_top_level_cli_routes_settings_command(monkeypatch):
    import mcs_cli
    calls = []
    monkeypatch.setenv("MCS_LIFECYCLE_PINNED", "1")
    monkeypatch.setattr(settings_cli, "main", lambda argv: calls.append(argv) or 0)
    assert mcs_cli.main(["settings", "list", "--json"]) == 0
    assert calls == [["list", "--json"]]


def test_scope_channel_change_also_increments_route_epoch(conf):
    args = _args(slack_channel="C33333333")
    assert settings_cli.apply_settings(args) == 0
    saved = json.loads(conf.read_text())["notify"]
    assert saved["slack"]["channel_id"] == "C33333333"
    assert saved["route_epoch"] == 5


def test_card_switch_increments_route_epoch(conf):
    args = _args(notify_card="off")
    assert settings_cli.apply_settings(args) == 0
    assert json.loads(conf.read_text())["notify"]["route_epoch"] == 5


def test_same_scope_value_does_not_increment_route_epoch(conf):
    args = _args(slack_channel="C11111111", slack_users="U1")
    assert settings_cli.apply_settings(args) == 0
    assert json.loads(conf.read_text())["notify"]["route_epoch"] == 4


def test_runtime_mode_switch_is_refused_before_config_write(conf):
    args = _args(runtime_mode="standalone")
    assert settings_cli.apply_settings(args) == 2
    assert "runtime_mode" not in json.loads(conf.read_text())


def test_hermes_lineworks_requires_adapter_service(conf, monkeypatch):
    monkeypatch.setattr(settings_cli.Path, "home", lambda: conf.parent)
    args = _args(notify_card="lineworks")
    assert settings_cli.apply_settings(args) == 1
    assert json.loads(conf.read_text())["notify"]["interactive"] == "slack"


def test_hermes_sync_preserves_legacy_user_allowlist_when_absent(monkeypatch):
    import service_management
    calls = []
    monkeypatch.setattr(service_management, "hermes_cli",
                        lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0))
    cfg = {"runtime_mode": "hermes", "notify": {"interactive": "slack", "slack": {
        "profile": "synthetic", "application_id": "A1", "team_id": "T1", "channel_id": "C1"}}}
    assert settings_cli.sync_hermes_card_scope(cfg) is True
    keys = {call[4] for call in calls}
    assert not any(key.endswith("slack_allowed_user_ids") for key in keys)
    assert any(key.endswith("slack_channel_id") for key in keys)


def test_hermes_sync_disables_project_auto_and_moves_discord_chat(monkeypatch):
    import service_management
    calls = []
    monkeypatch.setattr(service_management, "hermes_cli",
                        lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0))
    cfg = {"runtime_mode": "hermes", "notify": {"interactive": "discord", "discord": {
        "profile": "synthetic", "application_id": "1", "guild_id": "2", "channel_id": "3",
        "allowed_user_ids": ["4"], "project_ids": [101], "project_ids_auto": False}}}
    assert settings_cli.sync_hermes_card_scope(cfg) is True
    written = {call[4].rsplit(".", 1)[-1]: call[5] for call in calls}
    assert written["project_ids_auto"] == "false"
    assert written["allowed_chat_ids"] == '["3"]'
    assert written["allowed_user_ids"] == '["4"]'


def test_runtime_mode_null_cannot_bypass_switch_guard(conf):
    args = _args(set=["runtime_mode=null"])
    assert settings_cli.apply_settings(args) == 2
    assert "runtime_mode" not in json.loads(conf.read_text())


def test_linux_lineworks_service_file_satisfies_switch_gate(conf, monkeypatch):
    monkeypatch.setattr(settings_cli.Path, "home", lambda: conf.parent)
    unit = conf.parent / ".config/systemd/user/hermes-mcs-lineworks.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\n")
    seen = {}
    def fake_apply(changes, **kwargs):
        seen["changes"] = changes
        return json.loads(conf.read_text()), []
    monkeypatch.setattr(settings_cli.config_edit, "apply", fake_apply)
    args = _args(notify_card="lineworks")
    assert settings_cli.apply_settings(args) == 0
    assert seen["changes"]["notify.interactive"] == "lineworks"


def test_hermes_sync_preserves_legacy_discord_chat_list_without_channel_move(monkeypatch):
    import service_management
    calls = []
    monkeypatch.setattr(service_management, "hermes_cli",
                        lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0))
    cfg = {"runtime_mode": "hermes", "notify": {"interactive": "discord", "discord": {
        "profile": "synthetic", "application_id": "1", "guild_id": "2", "channel_id": "3",
        "allowed_user_ids": ["4"], "project_ids_auto": True}}}
    assert settings_cli.sync_hermes_card_scope(cfg, cfg) is True
    keys = {call[4].rsplit(".", 1)[-1] for call in calls}
    assert "allowed_chat_ids" not in keys


def test_discord_profile_change_moves_default_chat_allowlist(monkeypatch):
    import service_management
    calls = []
    monkeypatch.setattr(service_management, "hermes_cli",
                        lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0))
    before = {"runtime_mode": "hermes", "notify": {"interactive": "discord", "discord": {
        "profile": "old", "application_id": "1", "guild_id": "2", "channel_id": "3",
        "allowed_user_ids": ["4"], "project_ids_auto": True}}}
    after = json.loads(json.dumps(before))
    after["notify"]["discord"]["profile"] = "new"
    assert settings_cli.sync_hermes_card_scope(after, before) is True
    written = {call[4].rsplit(".", 1)[-1]: call[5] for call in calls}
    assert written["allowed_chat_ids"] == '["3"]'


def test_same_command_id_can_finish_local_screen_after_config_was_saved(conf, monkeypatch):
    cfg = json.loads(conf.read_text())
    cfg["notify_target"] = "discord:123456789012345678"
    cfg["notify"]["route_epoch"] = 5
    conf.write_text(json.dumps(cfg))
    import settings_ops
    command_id = "11111111-1111-4111-8111-111111111111"
    receipt = {"cmd": settings_ops.CMD, "outcome": "applied", "command_id": command_id,
               "settings_apply": {"local_screen": True, "changes": {"notify_target": "discord:123456789012345678"}, "after": settings_ops.state_hash({"mode": "legacy", "config": cfg})}}
    monkeypatch.setattr(settings_cli, "record_settings_approval",
                        lambda req: {"outcome": "rejected", "error": "command_id_conflict"})
    monkeypatch.setattr(settings_ops, "stored_receipt", lambda value: receipt if value == command_id else None)
    import mcs_setup
    monkeypatch.setattr(mcs_setup, "main", lambda argv: 0)
    restarted = []
    monkeypatch.setattr(settings_cli, "restart_connections", lambda cfg: restarted.append(cfg))
    args = _args(notify_text="discord:123456789012345678", local_screen="on", command_id=command_id)
    assert settings_cli.apply_settings(args) == 0
    assert restarted


def test_apply_does_not_rehash_config_after_collecting_changes(conf, monkeypatch):
    import settings_ops
    def forbidden():
        raise AssertionError("settings were hashed after change collection")
    monkeypatch.setattr(settings_ops, "current_config_hash", forbidden)
    args = _args(notify_text="discord:123456789012345678")
    assert settings_cli.apply_settings(args) == 0


def test_plan_hash_is_accepted_by_apply(conf, capsys):
    plan_args = _args(notify_text="discord:123456789012345678")
    assert settings_cli.plan(plan_args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["apply_args"] == ["--expected-config-hash", report["expected_config_hash"]]
    args = _args(notify_text="discord:123456789012345678",
                 expected_config_hash=report["expected_config_hash"])
    assert settings_cli.apply_settings(args) == 0
    assert json.loads(conf.read_text())["notify_target"] == "discord:123456789012345678"


def test_apply_stops_when_plan_hash_is_stale(conf, monkeypatch, capsys):
    called = []
    monkeypatch.setattr(settings_cli, "record_settings_approval", lambda req: called.append(req))
    args = _args(notify_text="discord:123456789012345678", expected_config_hash="0" * 64)
    assert settings_cli.apply_settings(args) == 3
    assert "planを確認した後に設定が変わった" in capsys.readouterr().out
    assert not called
    assert json.loads(conf.read_text())["notify_target"] == "slack:C11111111"


def test_config_conflict_gets_japanese_retry_guidance(conf, monkeypatch, capsys):
    import config_edit
    def conflict(req):
        raise config_edit.ConfigConflict("config_busy")
    monkeypatch.setattr(settings_cli, "record_settings_approval", conflict)
    args = _args(notify_text="discord:123456789012345678")
    assert settings_cli.apply_settings(args) == 3
    out = capsys.readouterr().out
    assert "ほかの設定保存処理と競合" in out and "再試行" in out
    assert "Traceback" not in out


def test_explicit_command_retry_bypasses_stale_plan_precheck(conf, monkeypatch):
    called = []
    def approved(req):
        called.append(req)
        return {"command_id": req["command_id"], "outcome": "applied"}
    monkeypatch.setattr(settings_cli, "record_settings_approval", approved)
    args = _args(notify_text="discord:123456789012345678", expected_config_hash="0" * 64,
                 command_id="11111111-1111-4111-8111-111111111111")
    assert settings_cli.apply_settings(args) == 0
    assert called and called[0]["expected_config_hash"] == "0" * 64


def test_config_changed_conflict_requires_new_command_id(conf, monkeypatch, capsys):
    import config_edit
    def conflict(req):
        raise config_edit.ConfigConflict("config_changed")
    monkeypatch.setattr(settings_cli, "record_settings_approval", conflict)
    args = _args(notify_text="discord:123456789012345678")
    assert settings_cli.apply_settings(args) == 3
    out = capsys.readouterr().out
    assert "新しい command_id" in out
    assert "同じ command_id" not in out


def test_plan_rejects_a_token_nested_in_a_section_value(conf, capsys):
    args = _args(set=['notify.slack={"bot_token":"xox' + 'b-SYNTHETIC-PRIVATE-MARKER"}'])
    assert settings_cli.plan(args) == 2
    out = capsys.readouterr().out
    assert "SYNTHETIC-PRIVATE-MARKER" not in out
    assert json.loads(out)["changed"] is False


def test_plan_does_not_offer_apply_for_a_runtime_mode_switch(conf, capsys):
    assert settings_cli.plan(_args(runtime_mode="standalone")) == 2
    assert "route" not in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("values", [
    {"preview_privacy": "full"},
    {"card_thread": "off"},
    {"semantic_mode": "auto"},
    {"set": ["notify.interactive=\"slack\""]},
])
def test_options_equal_to_the_current_value_are_not_changes(conf, monkeypatch, capsys, values):
    called = []
    monkeypatch.setattr(settings_cli, "record_settings_approval", lambda req: called.append(req))
    assert settings_cli.apply_settings(_args(**values)) == 0
    assert "変更はありません" in capsys.readouterr().out
    assert not called


def test_scope_change_keeps_lineworks_user_ids_that_look_like_secret_names(conf):
    cfg = json.loads(conf.read_text())
    cfg["notify"]["lineworks"] = {
        "profile": "synthetic", "application_id": "123", "team_id": "456", "channel_id": "room1",
        "allowed_user_ids": ["secretary@example.jp"], "project_ids_auto": True,
        "user_names": {"secretary@example.jp": "合成 秘書"}}
    conf.write_text(json.dumps(cfg))
    assert settings_cli.apply_settings(_args(slack_channel="C22222222")) == 0
    saved = json.loads(conf.read_text())["notify"]
    assert saved["slack"]["channel_id"] == "C22222222"
    assert saved["lineworks"]["user_names"] == {"secretary@example.jp": "合成 秘書"}


@pytest.mark.parametrize("setting, item", [
    ('notify.lineworks={"user_names":{"u1":{"client_secret":"SYNTHETIC-PRIVATE-MARKER"}}}',
     "notify.lineworks.user_names.u1.client_secret"),
    ('notify={"lineworks.user_names":{"client_secret":"SYNTHETIC-PRIVATE-MARKER"}}',
     "notify.lineworks.user_names.client_secret"),
    ('notify.lineworks={"user_names":[{"bot_token":"SYNTHETIC-PRIVATE-MARKER"}]}',
     "notify.lineworks.user_names.bot_token"),
    ('health.heartbeat_url="https://monitor.example/SYNTHETIC-PRIVATE-MARKER"',
     "health.heartbeat_url"),
    ('health={"heartbeat_url":"https://monitor.example/SYNTHETIC-PRIVATE-MARKER"}',
     "health.heartbeat_url"),
])
def test_forbidden_setting_message_names_the_item_without_its_value(conf, capsys, setting, item):
    before = conf.read_text()
    assert settings_cli.apply_settings(_args(set=[setting])) != 0
    out = capsys.readouterr()
    assert item in out.out + out.err
    assert conf.read_text() == before
    assert "SYNTHETIC-PRIVATE-MARKER" not in out.out + out.err


def test_card_thread_on_is_saved_when_the_key_is_absent(conf, capsys):
    # The notification runtime treats a missing notify.card_thread as off.
    assert "card_thread" not in json.loads(conf.read_text())["notify"]
    assert settings_cli.apply_settings(_args(card_thread="on")) == 0
    assert json.loads(conf.read_text())["notify"]["card_thread"] is True
    assert settings_cli.state(json.loads(conf.read_text()))["notification"]["card_thread"] is True


def test_state_reports_an_absent_card_thread_as_off(conf):
    assert settings_cli.state(json.loads(conf.read_text()))["notification"]["card_thread"] is False


def test_doctor_accepts_standalone_tokens_from_private_env(conf, capsys):
    cfg = json.loads(conf.read_text())
    cfg["runtime_mode"] = "standalone"
    conf.write_text(json.dumps(cfg))
    env = conf.parent / ".env"
    env.write_text("SLACK_BOT_TOKEN=xox" "b-synthetic\nSLACK_APP_TOKEN=xapp-synthetic\n")
    env.chmod(0o600)
    settings_cli.doctor(SimpleNamespace())
    report = json.loads(capsys.readouterr().out)
    assert report["state"]["credentials_present"]["slack"] is True
    assert not any(problem.startswith("slack:") for problem in report["problems"])


def _cloud(cfg, root, keys=()):
    import provider_registry
    env = root / ".env"
    env.write_text("".join(f"{provider_registry.PROVIDER_MODULES[name].KEY_ENV}=synthetic-key\n" for name in keys))
    env.chmod(0o600)
    return settings_cli.state(cfg, root=root)["cloud"]


def test_omitted_cloud_mode_shows_the_value_the_runtime_resolves(conf):
    cfg = json.loads(conf.read_text())
    with_key = _cloud(cfg, conf.parent, ("anthropic",))
    assert with_key["mode"] == {"value": "on", "source": "default"}
    assert with_key["project_ids"] == {"value": "all", "source": "default"}
    assert with_key["provider"] == {"value": "anthropic", "source": "default"}
    assert _cloud(cfg, conf.parent)["mode"] == {"value": "off", "source": "default"}


def test_explicit_all_patient_scope_matches_the_omitted_on(conf):
    import cloud_policy
    implicit = json.loads(conf.read_text())
    explicit = {**implicit, "cloud_llm": {"mode": "on", "project_ids": None}}
    shown = _cloud(explicit, conf.parent, ("anthropic",))
    assert shown["mode"] == {"value": "on", "source": "config"}
    assert shown["project_ids"] == {"value": "all", "source": "config"}
    decided = [cloud_policy.resolve_selection(c, str(conf.parent), available_providers=("anthropic",))
               for c in (implicit, explicit)]
    assert decided[0] == decided[1]
    assert cloud_policy.scope_generation(decided[0][0]) == cloud_policy.scope_generation(decided[1][0])


def test_cloud_fields_report_config_or_default_without_patient_ids(conf):
    cfg = {**json.loads(conf.read_text()),
           "cloud_llm": {"mode": "on", "project_ids": [101, 102], "max_concurrency": 2,
                         "daily_cost_limit_usd": 10}}
    shown = _cloud(cfg, conf.parent, ("anthropic",))
    assert shown["project_ids"] == {"value": 2, "source": "config"}
    assert shown["max_concurrency"] == {"value": 2, "source": "config"}
    assert shown["daily_cost_limit_usd"] == {"value": 10, "source": "config"}
    assert shown["monthly_cost_limit_usd"]["source"] == "default"
    assert "101" not in json.dumps(shown)


def test_semantic_mode_is_never_reported_as_auto(conf):
    semantic = settings_cli.state(json.loads(conf.read_text()), root=conf.parent)["semantic"]
    assert semantic["mode"] == {"value": "assist", "source": "default"}


def test_local_ai_shows_effective_values_and_their_source(conf, monkeypatch):
    monkeypatch.delenv("MCS_LLM_ADMISSION", raising=False)
    monkeypatch.setenv("MCS_DISK_GUARD_MB", "256")
    cfg = {**json.loads(conf.read_text()),
           "local_llm": {"url": "http://127.0.0.1:9090/v1/chat/completions", "admission": True}}
    ai = settings_cli.state(cfg, root=conf.parent)["local_ai"]
    assert ai["address"] == {"value": "127.0.0.1:9090", "source": "config"}
    assert ai["model"]["source"] == "default" and ai["model"]["value"]
    assert ai["admission"] == {"value": True, "source": "config"}
    assert ai["disk_guard_mb"] == {"value": 256.0, "source": "env"}


def test_list_guides_an_omitted_cloud_mode_and_reports_runtime_stop(conf, capsys):
    assert settings_cli.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "cloud_llm.mode が設定に書かれていない" in out
    assert "実行時の停止: 台帳を読み取れないため確認できません" in out
    assert "auto" not in out
    assert settings_cli.main(["list", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["cloud_runtime"] == {"stop": "unknown"}
    assert report["cloud"]["mode"]["source"] == "default"


@pytest.mark.parametrize("block, review, reason", [
    ({}, True, "provider_not_approved"),
    ({"daily_cost_limit_usd": None, "monthly_cost_limit_usd": None}, False, "cost_limit_required"),
])
def test_list_without_a_key_names_what_would_still_keep_it_off(conf, capsys, block, review, reason):
    import external_transfer
    conf.write_text(json.dumps({**json.loads(conf.read_text()), "cloud_llm": block}))
    if review:
        external_transfer.require(str(conf.parent))
    cloud, out = _listed(capsys)
    assert cloud["mode"] == {"value": "off", "source": "default"}
    assert cloud["decision"] == {"mode": "off", "stops": ["key:env_file_missing", reason]}
    assert "キーを使えるようにすると" not in out


# The cloud lines of `list` against the runtime's own decision: each case builds a synthetic
# installation and asks extract_llm_provider / cloud_policy what a unit in scope would do.
_PID = 101


def _key(root, provider="anthropic"):
    import provider_registry
    env = root / ".env"
    lines = env.read_text().splitlines() if env.exists() else []
    lines.append(f"{provider_registry.PROVIDER_MODULES[provider].KEY_ENV}=synthetic-key")
    env.write_text("\n".join(lines) + "\n")
    env.chmod(0o600)


def _with_cloud(conf, block):
    cfg = {**json.loads(conf.read_text()), "cloud_llm": block}
    conf.write_text(json.dumps(cfg))
    return cfg


def _listed(capsys):
    assert settings_cli.main(["list", "--json"]) == 0
    cloud = json.loads(capsys.readouterr().out)["cloud"]
    assert settings_cli.main(["list"]) == 0
    return cloud, capsys.readouterr().out


@pytest.fixture
def decide(conf, monkeypatch):
    """(mode, off code) of a unit of patient `_PID` on the patient-context route."""
    import cloud_inference
    import extract_llm_provider
    monkeypatch.setattr(extract_llm_provider, "HOME", str(conf.parent))
    monkeypatch.setattr(cloud_inference, "HOME", str(conf.parent))
    return lambda cfg: extract_llm_provider.cloud_route_mode(None, cfg, "patient_context", _PID)


@pytest.mark.parametrize("block, keyed, review", [
    ({"mode": "on", "project_ids": [_PID]}, False, None),
    ({"mode": "shadow", "project_ids": [_PID]}, False, None),
    ({"mode": "on", "project_ids": [_PID]}, True, None),
    ({"mode": "off"}, True, None),
    ({}, False, None),
    ({}, True, None),
    ({}, True, "pending"),
    ({}, True, "unreadable"),
    ({"mode": "on", "project_ids": [_PID]}, True, "pending"),
])
def test_list_shows_the_mode_and_stop_the_runtime_decides(conf, capsys, decide, block, keyed, review):
    import external_transfer
    cfg = _with_cloud(conf, block)
    if keyed:
        _key(conf.parent)
    if review:
        external_transfer.require(str(conf.parent))
    if review == "unreadable":
        (conf.parent / external_transfer.FILE_NAME).write_text("{broken")
    mode, off = decide(cfg)
    cloud, _ = _listed(capsys)
    assert cloud["decision"]["mode"] == mode
    shown = [stop.removeprefix("key:") for stop in cloud["decision"]["stops"]]
    assert (off in shown) if off else shown == []


def test_explicit_on_without_a_key_is_off_with_the_key_problem(conf, capsys, decide):
    cfg = _with_cloud(conf, {"mode": "on", "project_ids": [_PID]})
    assert decide(cfg) == ("off", "env_file_missing")
    cloud, out = _listed(capsys)
    assert cloud["mode"] == {"value": "on", "source": "config"}
    assert cloud["decision"] == {"mode": "off", "stops": ["key:env_file_missing"]}
    assert "env_file_missing" in out


def test_a_removed_cost_cap_is_named_while_the_review_is_pending(conf, capsys, decide):
    import cloud_policy
    import external_transfer
    cfg = _with_cloud(conf, {"daily_cost_limit_usd": None, "monthly_cost_limit_usd": None})
    _key(conf.parent)
    external_transfer.require(str(conf.parent))
    cloud, _ = _listed(capsys)
    assert cloud["decision"]["stops"] == ["provider_not_approved", "cost_limit_required"]
    external_transfer.acknowledge(by="synthetic", reason="synthetic review", services=["anthropic"],
                                  confirm_human=True, root=str(conf.parent))
    # with the review recorded, the runtime stops on exactly the cap the list already named
    assert cloud_policy.resolve_selection(cfg, str(conf.parent))[1] == [cloud_policy.COST_LIMIT_REQUIRED]
    assert decide(cfg)[0] == "off"
    cloud, _ = _listed(capsys)
    assert cloud["decision"]["stops"] == ["cost_limit_required"]


def test_a_review_without_the_provider_is_named_even_without_a_key(conf, capsys, decide):
    import external_transfer
    import provider_registry
    cfg = _with_cloud(conf, {})
    external_transfer.require(str(conf.parent))
    external_transfer.acknowledge(by="synthetic", reason="synthetic review", services=["openai"],
                                  confirm_human=True, root=str(conf.parent))
    cloud, out = _listed(capsys)
    assert cloud["decision"]["stops"] == ["key:env_file_missing", "provider_not_approved"]
    label = provider_registry.display_name(cloud["provider"]["value"])
    assert external_transfer.hold_message(label, external_transfer.status(str(conf.parent))) in out
    assert "キーを使えるようにすると" not in out
    _key(conf.parent, cloud["provider"]["value"])
    # registering the key the list named leaves exactly the review stop it also named
    assert decide(cfg) == ("off", "provider_not_approved")


def test_an_unreadable_review_record_uses_the_review_wording(conf, capsys):
    import external_transfer
    _with_cloud(conf, {})
    _key(conf.parent)
    external_transfer.require(str(conf.parent))
    (conf.parent / external_transfer.FILE_NAME).unlink()
    cloud, out = _listed(capsys)
    assert cloud["decision"]["stops"] == ["transfer_review_unreadable"]
    assert external_transfer.hold_message("Anthropic", external_transfer.UNREADABLE) in out


def test_a_past_until_is_named_as_the_runtime_window_stop(conf, capsys, decide):
    import cloud_policy
    cfg = _with_cloud(conf, {"mode": "on", "project_ids": [_PID], "until": "2020-01-01T00:00:00+09:00"})
    _key(conf.parent)
    assert decide(cfg) == ("on", None)
    settings = cloud_policy.resolve_selection(cfg, str(conf.parent))[0]
    cloud, out = _listed(capsys)
    assert cloud["decision"] == {"mode": "on", "stops": [cloud_policy.setting_block_reason(settings)]}
    assert "expired" in out


def test_the_key_hint_appears_only_when_the_key_is_the_sole_stop(conf, capsys, decide):
    cfg = _with_cloud(conf, {})
    cloud, out = _listed(capsys)
    assert cloud["decision"]["stops"] == ["key:env_file_missing"]
    assert "キーを使えるようにすると on になります" in out
    assert "--set 'cloud_llm.mode=\"off\"'" in out
    _key(conf.parent)
    assert decide(cfg) == ("on", None)
    cloud, out = _listed(capsys)
    assert cloud["decision"] == {"mode": "on", "stops": []}
    assert "キーを使えるようにすると" not in out


def test_list_shows_every_cloud_setting_without_patient_ids(conf, capsys):
    import cloud_policy
    cfg = _with_cloud(conf, {
        "mode": "on", "project_ids": [_PID, 102], "exclude_project_ids": [903],
        "daily_request_budget": 50, "usd_jpy": 150, "window_start": "2026-12-01T00:00:00+09:00",
        "window_budget_usd": 20, "provider_budgets": {"anthropic": {"daily_cost_limit_usd": 5,
                                                                    "monthly_cost_limit_usd": 50}}})
    _key(conf.parent)
    settings, errors, _ = cloud_policy.resolve_selection(cfg, str(conf.parent))
    assert errors == []
    cloud, out = _listed(capsys)
    counted = {"project_ids": 2, "exclude_project_ids": 1}
    for key, value in settings.items():
        assert cloud[key] == {"value": counted.get(key, value),
                              "source": "config" if key in cfg["cloud_llm"] else "default"}
    assert "903" not in json.dumps(cloud) and "903" not in out
    assert all(f"  {settings_cli._CLOUD_LABELS.get(key, key)}: " in out for key in settings)


def test_a_config_error_that_leaves_the_resolved_mode_on_is_shown_off(conf, capsys, decide):
    import openai_client
    # an OpenAI model while only the Anthropic key exists: the selection keeps "on", the scope check closes it
    cfg = _with_cloud(conf, {"model": sorted(openai_client.CONFIG_MODELS)[0]})
    _key(conf.parent)
    assert decide(cfg) == ("off", "scope")
    cloud, out = _listed(capsys)
    assert cloud["decision"] == {"mode": "off", "stops": ["config_invalid"]}
    assert "実際の動作: off" in out and "cloud_llm_model_invalid" in out


def test_list_shows_no_operational_target_for_a_slack_summary_without_one(conf, capsys):
    cfg = {**json.loads(conf.read_text()), "notify_target": "discord:123456789012345678",
           "periodic_summary": {"enabled": True, "target": "slack:C12345678"}}
    cfg.pop("notify_system_target", None)
    conf.write_text(json.dumps(cfg))
    assert settings_cli.main(["list"]) == 0
    assert "運用通知の送信先: なし" in capsys.readouterr().out


def test_list_prints_the_jev_config_errors(conf, capsys):
    import semantic_policy
    cfg = {**json.loads(conf.read_text()), "semantic": {"mode": 5}}
    conf.write_text(json.dumps(cfg))
    errors = semantic_policy.runtime_config(cfg, root=str(conf.parent))[1]
    assert errors
    assert settings_cli.main(["list"]) == 0
    out = capsys.readouterr().out
    assert all(error in out for error in errors)

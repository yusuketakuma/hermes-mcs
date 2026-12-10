"""cloud-llm budget writes shared cloud cost caps into config.json (synthetic only)."""
import hashlib
import argparse
import json
from types import SimpleNamespace

import pytest

import cloud_budget_cli
import cloud_cli as cli
import cloud_provider_cli
import cloud_policy
import config_edit
import mcs_util
import provider_settings
import semantic_jev


@pytest.fixture
def conf(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"mcs_login_id": "synthetic-login", "notify_target": "synthetic-target",
                               "notify": {"synthetic": True}, "cloud_llm": {"mode": "on", "project_ids": [1]}}))
    monkeypatch.setattr(mcs_util, "CONF_PATH", str(path))
    return path


def _run(**kw):
    return cloud_budget_cli.budget_command(SimpleNamespace(daily_usd=kw.get("daily"), monthly_usd=kw.get("monthly")))


def test_provider_selection_and_split_preserve_total_and_existing_settings(conf, capsys):
    args = SimpleNamespace(provider="auto", priority="anthropic,openai", anthropic_daily_usd="20",
        anthropic_monthly_usd="60", openai_daily_usd="5", openai_monthly_usd="15")
    assert cloud_provider_cli.providers_command(args) == 0
    cfg = json.loads(conf.read_text())
    assert cfg["notify"] == {"synthetic": True}
    assert cfg["cloud_llm"]["provider_budgets"]["openai"] == {"daily_cost_limit_usd": 5, "monthly_cost_limit_usd": 15}
    shown = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert shown["daily_cost_limit_usd"] == 40 and shown["monthly_cost_limit_usd"] == 360
    args.provider = "openai"
    assert cloud_provider_cli.providers_command(args) == 0
    shown = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert shown["provider"] == "openai" and shown["model"] == "gpt-6-luna"


def test_provider_split_over_total_or_partial_caps_never_saves(conf):
    before = conf.read_bytes()
    assert cloud_provider_cli.providers_command(SimpleNamespace(provider="auto", openai_daily_usd="81", openai_monthly_usd="15")) == 1
    assert conf.read_bytes() == before
    assert cloud_provider_cli.providers_command(SimpleNamespace(provider="openai", openai_daily_usd="5")) == 1
    assert conf.read_bytes() == before


def test_sets_and_clears_daily_and_monthly_caps_keeping_other_settings(conf, capsys):
    assert _run(daily="1.5", monthly="30") == 0
    saved = json.loads(conf.read_text())
    assert saved["cloud_llm"] == {"mode": "on", "project_ids": [1],
                                  "daily_cost_limit_usd": 1.5, "monthly_cost_limit_usd": 30.0}
    assert saved["notify"] == {"synthetic": True} and (conf.stat().st_mode & 0o777) == 0o600
    assert _run(daily="none") == 0
    assert json.loads(conf.read_text())["cloud_llm"]["daily_cost_limit_usd"] is None
    shown = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert shown["daily_cost_limit_usd"] is None and shown["monthly_cost_limit_usd"] == 30.0


@pytest.mark.parametrize("option,key,other", [
    ("daily", "daily_cost_limit_usd", "monthly"),
    ("monthly", "monthly_cost_limit_usd", "daily"),
])
@pytest.mark.parametrize("clear", ["none", "off", "null"])
def test_explicit_cap_removal_survives_later_edits_and_reads(conf, capsys, option, key, other, clear):
    assert _run(**{option: clear}) == 0
    assert key in json.loads(conf.read_text())["cloud_llm"]
    assert json.loads(conf.read_text())["cloud_llm"][key] is None
    assert _run(**{other: "2"}) == 0
    saved = conf.read_bytes()
    assert _run() == 0 and conf.read_bytes() == saved
    assert json.loads(capsys.readouterr().out.splitlines()[-1])[key] is None


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "abc"])
def test_invalid_amounts_are_refused_without_writing(conf, value):
    before = conf.read_text()
    assert _run(daily=value) == 1 and conf.read_text() == before


@pytest.mark.parametrize("content", [None, "not json", "[]"])
def test_a_missing_or_unreadable_config_is_never_overwritten(conf, content):
    if content is None:
        conf.unlink()
    else:
        conf.write_text(content)
    assert _run(monthly="10") == 1
    assert (not conf.exists()) if content is None else conf.read_text() == content


def test_show_only_does_not_write_and_reports_effective_defaults(conf, capsys):
    before = conf.stat().st_mtime_ns
    assert _run() == 0 and conf.stat().st_mtime_ns == before
    shown = json.loads(capsys.readouterr().out)
    assert (shown["daily_cost_limit_usd"], shown["monthly_cost_limit_usd"]) == (40, 360)
    assert json.loads(conf.read_text())["cloud_llm"] == {"mode": "on", "project_ids": [1]}


def test_budget_edit_preserves_explicit_off_scope_and_zero_cap(conf):
    cfg = json.loads(conf.read_text())
    cfg["cloud_llm"] = {"mode": "off", "project_ids": [1], "exclude_project_ids": [2],
                        "daily_request_budget": 0, "daily_cost_limit_usd": 0}
    conf.write_text(json.dumps(cfg))
    assert _run(monthly="3") == 0
    assert json.loads(conf.read_text())["cloud_llm"] == {**cfg["cloud_llm"], "monthly_cost_limit_usd": 3.0}


@pytest.mark.parametrize("block", [{"daily_cost_limit_usd": "5"}, {"monthly_cost_limit_usd": -1},
                                    {"unexpected_field": "SYNTHETIC_PRIVATE_MARKER"}])
def test_show_refuses_invalid_budget_instead_of_reporting_unlimited(conf, capsys, block):
    cfg = json.loads(conf.read_text())
    cfg["cloud_llm"].update(block)
    conf.write_text(json.dumps(cfg))
    before = conf.read_bytes()
    assert _run() == 1 and conf.read_bytes() == before
    shown = capsys.readouterr().out
    assert '"daily_cost_limit_usd": null' not in shown
    assert "SYNTHETIC_PRIVATE_MARKER" not in shown


def test_budget_change_cannot_save_other_invalid_sections(conf, capsys):
    cfg = json.loads(conf.read_text())
    cfg["local_llm"] = {"admission": "SYNTHETIC_PRIVATE_MARKER"}
    conf.write_text(json.dumps(cfg))
    before = conf.read_bytes()
    assert _run(daily="2") == 1
    assert conf.read_bytes() == before
    assert "SYNTHETIC_PRIVATE_MARKER" not in capsys.readouterr().out


@pytest.mark.parametrize("block", [None, 5, [], [["mode", "on"]]])
def test_budget_refuses_nonobject_section_without_coercion(conf, block):
    cfg = json.loads(conf.read_text())
    cfg["cloud_llm"] = block
    conf.write_text(json.dumps(cfg))
    before = conf.read_bytes()
    assert _run(daily="2") == 1 and conf.read_bytes() == before


@pytest.mark.parametrize("action", ["budget_show", "budget_write", "provider_show", "provider_write"])
def test_unreadable_split_is_not_shown_or_written(conf, monkeypatch, capsys, action):
    before = conf.read_bytes()
    data = conf.parent / "data"
    data.mkdir()
    pending = data / ".provider-settings-pending.json"
    pending.write_text('{"synthetic-private-canary": true}')
    pending.chmod(0o600)
    monkeypatch.setattr(config_edit, "apply", lambda *args, **kwargs: pytest.fail("split must not reach writer"))
    monkeypatch.setattr(config_edit, "read_strict", lambda *args, **kwargs: pytest.fail("raw read is not authoritative"))
    if action == "budget_show":
        result = _run()
    elif action == "budget_write":
        result = _run(daily="2")
    else:
        result = cloud_provider_cli.providers_command(SimpleNamespace(provider="openai" if action == "provider_write" else None))
    captured = capsys.readouterr()
    assert result != 0 and conf.read_bytes() == before and pending.exists()
    assert "synthetic-private-canary" not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err


def test_split_appearing_during_legacy_budget_edit_blocks_atomic_write(conf, monkeypatch):
    before = conf.read_bytes()
    snapshot = config_edit._snapshot
    calls = [0]
    def activate(*args, **kwargs):
        result = snapshot(*args, **kwargs)
        calls[0] += 1
        if calls[0] == 3:
            data = conf.parent / "data"
            data.mkdir(exist_ok=True)
            marker = data / ".provider-settings-pending.json"
            marker.write_text('{}')
            marker.chmod(0o600)
        return result
    monkeypatch.setattr(config_edit, "_snapshot", activate)
    assert _run(daily="2") != 0
    assert conf.read_bytes() == before
    assert calls[0] == 3
    assert (conf.parent / "data" / ".provider-settings-pending.json").exists()


@pytest.fixture
def verified_split(conf, monkeypatch):
    common = json.loads(conf.read_text())
    data = conf.parent / "data"
    data.mkdir(mode=0o700)
    directory = data / "provider_settings"
    directory.mkdir(mode=0o700)
    providers = {"anthropic": {"model": cloud_policy.PROVIDERS["anthropic"], "budget": {
                     "daily_cost_limit_usd": 1, "monthly_cost_limit_usd": 10}},
                 "openai": {"model": cloud_policy.PROVIDERS["openai"], "budget": {
                     "daily_cost_limit_usd": 0, "monthly_cost_limit_usd": 0}},
                 "jev": {"model": semantic_jev.JEV_MODEL, "daily_request_budget": 0, "until": None}}
    hashes = {}
    for name, value in providers.items():
        path = directory / (name + ".json")
        raw = json.dumps(value).encode()
        path.write_bytes(raw)
        path.chmod(0o600)
        hashes[name] = hashlib.sha256(raw).hexdigest()
    authority = data / ".provider-settings-authority.json"
    authority.write_text(json.dumps({"version": 2, "state": "committed", "files": hashes,
        "common_policy_sha256": provider_settings.common_policy_digest(common)}))
    authority.chmod(0o600)
    key = conf.parent / ".env"
    key.write_text("SYNTHETIC_KEY=synthetic-secret-canary\n")
    key.chmod(0o600)
    monkeypatch.setattr(cloud_policy, "provider_key", lambda name, root=None: "synthetic" if name == "openai" else None)
    return conf, providers, directory, authority, key


def _verified_state(conf):
    owners = {model: name for name, model in cloud_policy.PROVIDERS.items()}
    return provider_settings.read(conf.parent, model_owners=owners, jev_model=semantic_jev.JEV_MODEL)


def test_valid_split_cli_edits_preserve_unedited_providers_jev_and_key(verified_split, capsys):
    conf, providers, _, _, key = verified_split
    key_before = key.read_bytes()
    assert cloud_provider_cli.providers_command(SimpleNamespace(provider=None)) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["provider_budgets"]["openai"]["daily_cost_limit_usd"] == 0
    assert shown["provider"] == "openai"
    assert _run(daily="2") == 0
    state = _verified_state(conf)
    assert state["common"]["cloud_llm"]["daily_cost_limit_usd"] == 2
    assert state["providers"] == providers and key.read_bytes() == key_before
    assert cloud_provider_cli.providers_command(SimpleNamespace(provider="openai", openai_daily_usd="1")) == 0
    state = _verified_state(conf)
    assert state["common"]["cloud_llm"]["provider"] == "openai"
    assert state["providers"]["anthropic"] == providers["anthropic"]
    assert state["providers"]["openai"]["model"] == providers["openai"]["model"]
    assert state["providers"]["openai"]["budget"] == {"daily_cost_limit_usd": 1, "monthly_cost_limit_usd": 0}
    assert state["providers"]["jev"] == providers["jev"] and key.read_bytes() == key_before


def test_split_priority_and_model_removal_preserve_pins(verified_split):
    conf, providers, _, _, _ = verified_split
    assert cloud_provider_cli.providers_command(SimpleNamespace(provider="auto", priority="openai,anthropic")) == 0
    state = _verified_state(conf)
    assert state["common"]["cloud_llm"]["provider_order"] == ["openai", "anthropic"]
    assert state["providers"] == providers


def test_split_provider_cli_expected_detects_concurrent_change(verified_split, monkeypatch):
    conf, providers, directory, authority, key = verified_split
    original = config_edit.apply
    previous = {path: path.read_bytes() for path in [*directory.iterdir(), key]}
    def concurrent(changes, defaults=None, *, expected=None, origin):
        common = json.loads(conf.read_text())
        common["cloud_llm"]["mode"] = "off"
        conf.write_text(json.dumps(common))
        proof = json.loads(authority.read_text())
        proof["common_policy_sha256"] = provider_settings.common_policy_digest(common)
        authority.write_text(json.dumps(proof))
        return original(changes, defaults, expected=expected, origin=origin)
    monkeypatch.setattr(config_edit, "apply", concurrent)
    assert cloud_provider_cli.providers_command(SimpleNamespace(provider="openai")) != 0
    state = _verified_state(conf)
    assert state["common"]["cloud_llm"]["mode"] == "off" and state["providers"] == providers
    assert all(path.read_bytes() == raw for path, raw in previous.items())


def test_the_reextract_reopening_needs_a_period_budget_and_can_be_ended(conf, capsys):
    def run(**kw):
        return cloud_budget_cli.budget_command(SimpleNamespace(daily_usd=None, monthly_usd=None, **kw))
    before = conf.read_bytes()
    assert run(reextract_backlog_until="2999-01-01") == 1          # no period budget: nothing saved
    assert conf.read_bytes() == before
    assert run(period_usd="60", reextract_backlog_until="2999-01-01") == 0
    saved = json.loads(conf.read_text())["cloud_llm"]
    assert saved["window_budget_usd"] == 60.0 and saved["reextract_backlog_until"] == "2999-01-01T23:59:59+09:00"
    shown = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert shown["reextract_backlog_until"] == "2999-01-01T23:59:59+09:00" and shown["saved"] is True
    assert cloud_policy.reextract_backlog_window(json.loads(conf.read_text()))
    assert run(period_usd="none") == 1                              # the cap cannot go while the reopening stays
    assert json.loads(conf.read_text())["cloud_llm"]["window_budget_usd"] == 60.0
    assert run(reextract_backlog_until="none") == 0
    assert "reextract_backlog_until" not in json.loads(conf.read_text())["cloud_llm"]
    assert not cloud_policy.reextract_backlog_window(json.loads(conf.read_text()))


def test_daily_monthly_caps_allow_both_windows_after_explicit_period_removal(conf, capsys):
    cfg = json.loads(conf.read_text())
    cfg["cloud_llm"].update(provider="anthropic", daily_cost_limit_usd=30, monthly_cost_limit_usd=300,
        provider_budgets={name: {"daily_cost_limit_usd": 15, "monthly_cost_limit_usd": 150}
                          for name in ("anthropic", "openai")})
    conf.write_text(json.dumps(cfg))

    def run(**options):
        return cloud_budget_cli.budget_command(SimpleNamespace(**options))

    assert run(period_usd="60", reextract_backlog_until="2999-01-01",
               semantic_backlog_until="2999-01-01") == 0
    assert run(period_usd="none") == 0
    saved = json.loads(conf.read_text())["cloud_llm"]
    assert "window_budget_usd" not in saved and "window_start" not in saved
    assert saved["provider_budgets"] == cfg["cloud_llm"]["provider_budgets"]
    shown = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert shown["semantic_backlog_until"] == shown["reextract_backlog_until"]
    assert shown["provider_budgets"] == saved["provider_budgets"]
    before = conf.read_bytes()
    assert run(daily_usd="none") == 1 and conf.read_bytes() == before
    assert run(semantic_backlog_until="none") == 0
    ended = json.loads(conf.read_text())
    assert "semantic_backlog_until" in ended["cloud_llm"]
    assert ended["cloud_llm"]["semantic_backlog_until"] is None
    assert cloud_policy.semantic_planned(ended)
    assert not cloud_policy.semantic_backlog_window(ended)
    assert run(monthly_usd="300") == 0
    assert json.loads(conf.read_text())["cloud_llm"]["semantic_backlog_until"] is None


@pytest.mark.parametrize("route", ["reextract", "semantic_backlog"])
def test_backlog_setting_blockers_do_not_claim_live_key_or_accounting_status(monkeypatch, route):
    key = "semantic_backlog_until" if route == "semantic_backlog" else "reextract_backlog_until"
    cfg = {"cloud_llm": {"mode": "on", "project_ids": [1], "provider": "anthropic",
        "window_start": "2026-11-01T00:00:00+09:00", "window_budget_usd": 60,
        key: "2999-01-01T00:00:00+09:00"}}
    monkeypatch.setattr(cloud_policy, "provider_key", lambda *a: pytest.fail("not a key observation"))
    settings = cloud_policy.cloud_config(cfg)[0]
    assert cloud_budget_cli._backlog_setting_blockers(settings, route) == []
    settings.update(mode="off", routes=[], project_ids=[])
    assert cloud_budget_cli._backlog_setting_blockers(settings, route) == [
        "cloud_mode_not_on", "route_missing", "project_scope_empty"]
    settings[key] = "2000-01-01T00:00:00+09:00"
    assert "window_ended" in cloud_budget_cli._backlog_setting_blockers(settings, route)


def test_profile_cli_preserves_legacy_alias_and_other_purposes(conf, capsys):
    cfg = json.loads(conf.read_text())
    cfg["cloud_llm"].update(provider="openai", profiles={"backlog": "sol-medium"})
    conf.write_text(json.dumps(cfg))
    assert cloud_provider_cli.providers_command(SimpleNamespace(openai_patient_context_profile="sol-high")) == 0
    saved = json.loads(conf.read_text())["cloud_llm"]
    assert saved["profiles"] == {"backlog": "sol-medium", "patient_context": "sol-high"}
    assert saved["provider_profiles"]["openai"] == saved["profiles"]
    assert json.loads(capsys.readouterr().out)["profile_changes"] == {
        "openai": {"patient_context": "sol-high"}}


def test_split_profile_cli_updates_both_providers_without_changing_selection_or_keys(verified_split, capsys):
    conf, _, _, _, key = verified_split
    before = _verified_state(conf)
    key_before = key.read_bytes()
    assert cloud_provider_cli.providers_command(SimpleNamespace(openai_patient_context_profile="sol-high",
        anthropic_backlog_profile="haiku-medium")) == 0
    after = _verified_state(conf)
    assert after["providers"]["openai"]["profiles"]["patient_context"] == "sol-high"
    assert after["providers"]["anthropic"]["profiles"]["backlog"] == "haiku-medium"
    assert after["common"] == before["common"]
    assert json.loads(capsys.readouterr().out)["provider"] == "openai"
    assert "profiles" not in after["common"]["cloud_llm"]
    assert "provider_profiles" not in after["common"]["cloud_llm"]
    assert key.read_bytes() == key_before


def test_invalid_provider_profile_is_refused_before_saving(conf):
    before = conf.read_bytes()
    assert cloud_provider_cli.providers_command(SimpleNamespace(openai_patient_context_profile="haiku-medium")) == 1
    assert conf.read_bytes() == before


def test_profile_parser_aliases_and_finite_values():
    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers())
    for option in ("--patient-context-profile", "--openai-patient-context-profile"):
        args = parser.parse_args(["cloud-llm", "providers", option, "sol-high"])
        assert args.openai_patient_context_profile == "sol-high"
    args = parser.parse_args(["cloud-llm", "providers", "--anthropic-backlog-profile", "haiku-medium"])
    assert args.anthropic_backlog_profile == "haiku-medium"
    with pytest.raises(SystemExit):
        parser.parse_args(["cloud-llm", "providers", "--patient-context-profile", "unknown-profile"])


def _records(conf):
    return provider_settings.change_records(conf.parent, 10)["records"]


def test_split_saves_record_their_origin_and_changed_limits(verified_split, capsys):
    conf, providers, _, _, _ = verified_split
    assert cloud_provider_cli.providers_command(SimpleNamespace(provider=None, openai_daily_usd="0.5")) == 0
    shown = json.loads(capsys.readouterr().out)
    record, = _records(conf)
    assert record["origin"] == "cloud_llm_providers" and record["command_id"] is None
    assert record["changed"] == ["cloud_llm.provider_budgets.openai.daily_cost_limit_usd"]
    assert record["limits"]["before"]["cloud_llm.provider_budgets.openai.daily_cost_limit_usd"] == 0
    assert record["limits"]["after"]["cloud_llm.provider_budgets.openai.daily_cost_limit_usd"] == 0.5
    assert shown["limits_match_record"] is True
    assert shown["last_limit_change"]["origin"] == "cloud_llm_providers"
    assert _run(daily="5", monthly="none") == 0
    shown = json.loads(capsys.readouterr().out)
    record = _records(conf)[0]
    assert record["origin"] == "cloud_llm_budget"
    assert record["changed"] == ["cloud_llm.daily_cost_limit_usd", "cloud_llm.monthly_cost_limit_usd"]
    before, after = record["limits"]["before"], record["limits"]["after"]
    # Never set before (the default applies) versus explicitly removed (no cap).
    assert (before["cloud_llm.monthly_cost_limit_usd"], after["cloud_llm.monthly_cost_limit_usd"]) == ("absent", None)
    assert (before["cloud_llm.daily_cost_limit_usd"], after["cloud_llm.daily_cost_limit_usd"]) == ("absent", 5)
    assert after["semantic.until"] is None and after["semantic.daily_request_budget"] == 0
    assert shown["last_limit_change"] == {"state": "changed", "saved_at": record["saved_at"],
        "origin": "cloud_llm_budget", "command_id": None, "operation": record["operation"],
        "changes": {"cloud_llm.daily_cost_limit_usd": {"before": "absent", "after": 5},
                    "cloud_llm.monthly_cost_limit_usd": {"before": "absent", "after": None}}}
    assert cloud_budget_cli.budget_command(SimpleNamespace(until="2026-12-31")) == 0
    capsys.readouterr()
    record = _records(conf)[0]
    assert record["changed"] == ["cloud_llm.until"]
    assert record["limits"]["after"]["cloud_llm.until"] == "2026-12-31T23:59:59+09:00"
    assert len(_records(conf)) == 3


def test_limit_record_states_distinguish_no_record_from_no_change(conf, verified_split, capsys):
    assert _run() == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["last_limit_change"]["state"] == "no_record" and shown["limits_match_record"] is None
    assert cloud_provider_cli.providers_command(SimpleNamespace(provider="openai")) == 0
    shown = json.loads(capsys.readouterr().out)
    assert _records(conf)[0]["changed"] == []
    assert shown["last_limit_change"]["state"] == "unchanged" and shown["limits_match_record"] is True


def test_legacy_config_reports_that_it_keeps_no_records(conf, capsys):
    assert _run(daily="3") == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["last_limit_change"]["state"] == "legacy" and shown["limits_match_record"] is None
    assert not list(conf.parent.glob("data/.provider-settings-stage-*"))


def test_settings_matching_no_recorded_save_are_reported_without_claiming_a_cause(verified_split, capsys):
    conf, _, _, authority, _ = verified_split
    assert _run(daily="2") == 0
    capsys.readouterr()
    common = json.loads(conf.read_text())
    common["cloud_llm"]["daily_cost_limit_usd"] = 1.5
    conf.write_text(json.dumps(common))
    proof = json.loads(authority.read_text())
    proof["common_policy_sha256"] = provider_settings.common_policy_digest(common)
    authority.write_text(json.dumps(proof))
    assert _run() == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["daily_cost_limit_usd"] == 1.5 and shown["limits_match_record"] is False
    assert shown["limits_differing_from_record"] == ["cloud_llm.daily_cost_limit_usd"]
    # A missing record is not proof of an unrecorded change: the note names possible causes only.
    assert "考えられます" in shown["limits_record_note"] and "記録を残さない保存" in shown["limits_record_note"]
    assert _run(monthly="50") == 0 and _run(monthly="60") == 0
    capsys.readouterr()
    assert cloud_budget_cli.budget_command(SimpleNamespace(history=5)) == 0
    shown = json.loads(capsys.readouterr().out)
    newest, middle, oldest = shown["limit_history"]["records"]
    assert newest["changes"] == {"cloud_llm.monthly_cost_limit_usd": {"before": 50, "after": 60}}
    assert middle["changes"] == {"cloud_llm.monthly_cost_limit_usd": {"before": "absent", "after": 50}}
    assert oldest["changes"] == {"cloud_llm.daily_cost_limit_usd": {"before": "absent", "after": 2}}
    # Chained by hashes: only the newest save started from a state another record saved.
    assert [entry["previous_record_found"] for entry in (newest, middle, oldest)] == [True, False, False]
    assert (shown["limit_history"]["unrecorded_saves"], shown["limit_history"]["rejected_records"]) == (0, 0)
    assert shown["limits_match_record"] is True and "limits_record_note" not in shown


def test_a_reverted_change_is_not_taken_for_the_save_before_it(verified_split, capsys):
    conf = verified_split[0]
    assert _run(daily="5") == 0
    for record in conf.parent.glob("data/.provider-settings-stage-*/change.json"):
        record.unlink()                      # 5 USD was saved before records existed
    # 10 then back to 5: the later save restores the state the save to 10 started from.
    assert _run(daily="10") == 0 and _run(daily="5") == 0
    capsys.readouterr()
    assert cloud_budget_cli.budget_command(SimpleNamespace(history=3)) == 0
    shown = json.loads(capsys.readouterr().out)
    back, up = shown["limit_history"]["records"]
    assert back["changes"]["cloud_llm.daily_cost_limit_usd"] == {"before": 10, "after": 5}
    assert up["changes"]["cloud_llm.daily_cost_limit_usd"] == {"before": 5, "after": 10}
    assert [entry["previous_record_found"] for entry in (back, up)] == [True, False]
    assert shown["last_limit_change"]["changes"] == back["changes"]


def test_only_rejected_records_are_unavailable_not_absent(verified_split, monkeypatch, capsys):
    assert _run(daily="2") == 0
    capsys.readouterr()
    original = provider_settings.change_records
    def rejected(root, limit):
        return {**original(root, limit), "records": [], "rejected_records": 1}
    monkeypatch.setattr(provider_settings, "change_records", rejected)
    assert _run() == 0
    assert json.loads(capsys.readouterr().out)["last_limit_change"]["state"] == "unavailable"


def test_a_save_in_progress_is_not_compared(verified_split, monkeypatch, capsys):
    conf, _, _, _, _ = verified_split
    assert _run(daily="2") == 0
    capsys.readouterr()
    pending = conf.parent / "data" / ".provider-settings-pending.json"
    original = provider_settings.change_records
    def publishing(root, limit):
        pending.write_text("{}")
        pending.chmod(0o600)
        try:
            return original(root, limit)
        finally:
            pending.unlink()
    monkeypatch.setattr(provider_settings, "change_records", publishing)
    assert _run() == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["limits_match_record"] is None and "保存中" in shown["limits_record_note"]
    assert shown["last_limit_change"]["state"] == "changed"


@pytest.mark.parametrize("history", [0, 101, "5"])
def test_history_count_is_bounded(verified_split, capsys, history):
    assert cloud_budget_cli.budget_command(SimpleNamespace(history=history)) == 1
    assert "--history" in capsys.readouterr().out


def test_parser_reads_history_count():
    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers())
    assert parser.parse_args(["cloud-llm", "budget", "--history", "3"]).history == 3


def test_change_records_hold_no_secret_or_settings_text(verified_split, capsys):
    conf, _, _, _, key = verified_split
    assert _run(daily="2") == 0
    assert cloud_provider_cli.providers_command(SimpleNamespace(provider="openai", anthropic_monthly_usd="20")) == 0
    assert cloud_budget_cli.budget_command(SimpleNamespace(until="2026-12-31")) == 0
    capsys.readouterr()
    canary = key.read_text().split("=", 1)[1].strip().encode()
    staged = [path for path in conf.parent.glob("data/.provider-settings-stage-*/**/*") if path.is_file()]
    assert staged and all(canary not in path.read_bytes() for path in staged)
    records = [path for path in staged if path.name == provider_settings.CHANGE_RECORD]
    assert len(records) == 3
    for path in records:
        raw = path.read_bytes()
        assert b"synthetic-login" not in raw and b"synthetic-target" not in raw and b"mode" not in raw

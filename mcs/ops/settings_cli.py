"""Inspect and change MCS operational settings through one terminal command."""
from __future__ import annotations

import json
from pathlib import Path
import uuid

import config_edit
import install_options_contract
import mcs_util
from cli_args import JapaneseArgumentParser
from mcs_config import remote_access, validate_config

CARD_CHOICES = ("off", "slack", "discord", "lineworks")
_MISSING = object()
# What the notification runtime does when a notify key is absent (it reads card_thread with `is True`).
NOTIFY_ABSENT = {"interactive": "off", "preview_privacy": "full", "card_thread": False}


def _json_default(value):
    return "<unserializable>"


def _read_config():
    try:
        return config_edit.read_strict(), None
    except FileNotFoundError:
        return None, "config_missing"
    except (OSError, ValueError, TypeError, RecursionError):
        return None, "config_unreadable"


def _standalone_credentials(root, transport):
    """Whether the standalone connector can load its tokens (private JSON first, then .env)."""
    from mcs_standalone.config import load_credentials
    try:
        load_credentials(root, transport)
    except (OSError, ValueError):
        return False
    return True


def _credential_state(root):
    return {
        "slack": _standalone_credentials(root, "slack"),
        "discord": _standalone_credentials(root, "discord"),
        "lineworks": (Path(root) / "data" / "lineworks-credentials.json").is_file(),
    }


def _capabilities(cfg):
    args = cfg.get("install_args") if isinstance(cfg, dict) else None
    args = sorted(set(args)) if install_options_contract.valid(args) else []
    return {
        "tailscale": "selected" if "--with-tailscale" in args else "not_selected",
        "yomitoku": "selected" if "--with-yomitoku" in args else "not_selected",
        "local_ai": "disabled_by_installer" if "--no-llm" in args else "installer_enabled",
        "plugin": "disabled_by_installer" if "--no-plugin" in args else "installer_enabled",
        "services": "installer_managed",
        "recovery": "disabled_by_installer" if "--no-recovery" in args else "installer_enabled",
        "raw_install_args": args,
    }


SOURCE_LABELS = {"config": "設定", "default": "既定", "env": "環境変数"}
# shown as a count, never the patient IDs themselves
_PATIENT_SCOPES = ("project_ids", "exclude_project_ids")


def _sourced(value, source):
    return {"value": value, "source": source}


def _config_source(block, key):
    return "config" if key in block else "default"


def _cloud_state(cfg, root):
    """Every cloud_llm setting with its source, and the runtime's decision from cloud_policy.send_stops."""
    import cloud_policy
    block = cfg.get("cloud_llm") if isinstance(cfg.get("cloud_llm"), dict) else {}
    settings, errors, mode, stops = cloud_policy.send_stops(cfg, root)
    fields = {key: _sourced(("all" if value is None else len(value)) if key in _PATIENT_SCOPES else value,
                            _config_source(block, key))
              for key, value in settings.items()}
    return {**fields, "decision": {"mode": mode, "stops": stops}, "config_errors": sorted(set(errors))}


def _semantic_state(cfg, root):
    import semantic_policy
    block = cfg.get("semantic") if isinstance(cfg.get("semantic"), dict) else {}
    settings, errors = semantic_policy.runtime_config(cfg, root=root)
    cause = semantic_policy.off_cause(cfg, key_present=semantic_policy.runtime_key_present(cfg, root), root=root)
    return {"mode": _sourced(settings["mode"], _config_source(block, "mode")), "held": settings["jev_held"],
            "judge": _sourced(settings["judge"], _config_source(block, "judge")),
            "off_cause": cause, "config_errors": sorted(set(errors))}


def _local_ai_state(cfg):
    import llm_availability
    import local_llm
    from urllib.parse import urlsplit
    block = cfg.get("local_llm") if isinstance(cfg.get("local_llm"), dict) else {}
    endpoint, model = local_llm.resolve(cfg)
    try:
        parts = urlsplit(endpoint)
        address = f"{parts.hostname}:{parts.port}" if parts.hostname and parts.port else parts.hostname
    except ValueError:
        address = None

    def given(key):
        value = block.get(key)
        return "config" if isinstance(value, str) and value.strip() else "default"
    admission, admission_source = local_llm.admission_setting(cfg)
    guard, guard_source = llm_availability.disk_floor_setting(cfg)
    return {"address": _sourced(address, given("url")), "model": _sourced(model, given("model")),
            "admission": _sourced(admission, admission_source),
            "disk_guard_mb": _sourced(guard, guard_source)}


def _default_true(block, key):
    return _sourced(block.get(key, True), _config_source(block, key))


def morning_delivery(cfg) -> str:
    """The chat form the next morning delivery takes, in one short operator-facing phrase."""
    import notify_digest
    import summary_schedule
    digest_on = notify_digest.settings(cfg) is not None
    summary = summary_schedule.settings(cfg)
    brief = bool(summary and summary.get("morning_brief") is True and summary_schedule.target(cfg) is not None)
    if brief and digest_on:
        return ("まとめ配信に合流（日次サマリーは抑止）"
                if summary.get("morning_brief_suppress_digest") is True else "まとめ配信と日次サマリー")
    if brief:
        return "まとめ配信"
    if digest_on:
        return "日次サマリーを単独で送信"
    return "なし"


def _root():
    return str(Path(mcs_util.HOME).expanduser())


def state(cfg, *, root=None):
    root = _root() if root is None else str(root)
    notify = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
    remote = cfg.get("remote_access") if isinstance(cfg.get("remote_access"), dict) else {}
    ocr = cfg.get("attachment_ocr") if isinstance(cfg.get("attachment_ocr"), dict) else {}
    digest = cfg.get("daily_digest") if isinstance(cfg.get("daily_digest"), dict) else {}
    summary = cfg.get("periodic_summary") if isinstance(cfg.get("periodic_summary"), dict) else {}
    capabilities = _capabilities(cfg)
    return {
        "runtime_mode": cfg.get("runtime_mode", "hermes"),
        "morning_delivery": morning_delivery(cfg),
        "daily_digest": {
            "compact_with_periodic": _default_true(digest, "compact_with_periodic"),
            "skip_when_quiet": _default_true(digest, "skip_when_quiet"),
        },
        "periodic_summary": {
            "morning_brief": _default_true(summary, "morning_brief"),
            "morning_brief_suppress_digest": _default_true(summary, "morning_brief_suppress_digest"),
        },
        "notification": {
            "card": notify.get("interactive", NOTIFY_ABSENT["interactive"]),
            "patient_target": cfg.get("notify_target"),
            "system_target": cfg.get("notify_system_target"),
            "route_epoch": notify.get("route_epoch", 1),
            "preview_privacy": notify.get("preview_privacy", NOTIFY_ABSENT["preview_privacy"]),
            "card_thread": notify.get("card_thread", NOTIFY_ABSENT["card_thread"]),
            "scopes": {name: "configured" if isinstance(notify.get(name), dict) else "not_configured"
                       for name in ("slack", "discord", "lineworks")},
        },
        "local_screen": {
            "enabled": bool(remote_access(cfg)),
            "tailnet_host": remote.get("tailnet_host"),
            "tailscale_capability": capabilities["tailscale"],
        },
        "local_ai": {**_local_ai_state(cfg), "installer": capabilities["local_ai"]},
        "ocr": {
            "enabled": ocr.get("enabled", False),
            "executable_configured": bool(ocr.get("executable")),
            "engine_capability": capabilities["yomitoku"],
        },
        "semantic": _semantic_state(cfg, root),
        "cloud": _cloud_state(cfg, root),
        "credentials_present": _credential_state(root),
        "install_capabilities": capabilities,
    }


_CLOUD_LABELS = {"mode": "mode", "project_ids": "対象患者", "exclude_project_ids": "除外する患者",
                 "routes": "処理経路", "provider": "利用先", "provider_order": "優先順位", "model": "モデル",
                 "max_concurrency": "同時送信数", "daily_request_budget": "1日の送信数の上限",
                 "daily_cost_limit_usd": "日次の費用上限(USD)", "monthly_cost_limit_usd": "月次の費用上限(USD)",
                 "provider_budgets": "利用先ごとの費用上限(USD)", "usd_jpy": "円換算のレート",
                 "until": "利用期限", "window_start": "期間予算の開始", "window_budget_usd": "期間予算(USD)",
                 "reextract_backlog_until": "保存済み投稿の再抽出の期限",
                 "semantic_backlog_until": "保存済み投稿の意味解析の期限",
                 "profiles": "用途ごとのモデル設定", "provider_profiles": "利用先・用途ごとのモデル設定"}
_STOP_TEXT = {None: "なし", "paused": "手動で停止中（cloud-llm resume で再開）",
              "unknown": "台帳を読み取れないため確認できません",
              "pricing_unverified": "料金表の確認期限切れのため停止中"}


def _shown(item, key=None):
    value = item["value"]
    if key in _PATIENT_SCOPES:
        text = "全患者" if value == "all" else f"{value}件"
    elif value is None:
        text = "なし"
    elif isinstance(value, bool):
        text = "on" if value else "off"
    elif isinstance(value, list):
        text = ", ".join(str(v) for v in value) or "なし"
    elif isinstance(value, dict):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True) if value else "なし"
    else:
        text = str(value)
    return f"{text}（{SOURCE_LABELS[item['source']]}）"


def _cloud_runtime(current):
    """Runtime stops kept apart from settings: read from the ledger with the CLI's bounded reader."""
    import cloud_cli
    return {"stop": cloud_cli.stop_reason(current["cloud"]["model"]["value"])}


def _print_cloud(cloud, runtime, root):
    import cloud_policy
    import environment_diagnostics
    import provider_registry
    print("外部AI（Anthropic・OpenAI）:")
    for key, item in cloud.items():
        if key not in ("decision", "config_errors"):
            print(f"  {_CLOUD_LABELS.get(key, key)}: {_shown(item, key)}")
    provider = provider_registry.display_name(cloud["provider"]["value"], "外部AI")
    stops = cloud["decision"]["stops"]
    print(f"  実際の動作: {cloud['decision']['mode']}")
    for stop in stops:
        print("  " + environment_diagnostics.cloud_stop_message(stop, provider, root))
    blocking = cloud_policy.blocking_errors(cloud["config_errors"])
    if blocking:
        print("  設定の誤り: " + ", ".join(blocking))
    stop = runtime["stop"]
    print("  実行時の停止: " + _STOP_TEXT.get(stop, f"送信を一時停止中（{stop}）"))
    mode = cloud["mode"]
    if len(stops) == 1 and stops[0].startswith("key:"):
        # the decision names the key alone, so a usable key is all that is missing
        target = mode["value"] if mode["source"] == "config" else "on"
        print(f"  {provider}のキーを使えるようにすると {target} になります。")
    if mode["source"] == "default":
        print("  案内: cloud_llm.mode が設定に書かれていないため、APIキーと施設の確認から決めています。"
              "mode を明示するには mcs settings plan / apply の --set で書きます"
              "（止めたままにする例: --set 'cloud_llm.mode=\"off\"'）。")


def _print_semantic(semantic, root):
    import external_transfer
    print("意味チェック:")
    print(f"  mode: {_shown(semantic['mode'])}")
    print(f"  judge: {_shown(semantic.get('judge'))}")
    if semantic["config_errors"]:
        print("  設定の誤り: " + ", ".join(semantic["config_errors"]))
    if semantic["held"]:
        print("  " + external_transfer.hold_message("Jev", external_transfer.status(root)))


def _print_list(cfg, as_json):
    root = _root()
    current = state(cfg, root=root)
    runtime = _cloud_runtime(current)
    if as_json:
        print(json.dumps({**current, "cloud_runtime": runtime}, ensure_ascii=False, indent=2,
                         sort_keys=True, default=_json_default))
        return
    ntf = current["notification"]
    print("通知:")
    print(f"  カード通知: {ntf['card']}")
    import notify_sender
    system_target = notify_sender.target(cfg, 'run_failed')
    print(f"  患者通知の送信先: {ntf['patient_target'] or 'なし'}")
    print(f"  運用通知の送信先: {system_target or 'なし'}")
    print(f"  通知プレビュー: {ntf['preview_privacy']}")
    print("  接続設定: " + ", ".join(f"{k}={v}" for k, v in ntf["scopes"].items()))
    print(f"  朝の配信: {current['morning_delivery']}")
    print("  daily_digest.compact_with_periodic: " + _shown(current["daily_digest"]["compact_with_periodic"]))
    print("  daily_digest.skip_when_quiet: " + _shown(current["daily_digest"]["skip_when_quiet"]))
    print("  periodic_summary.morning_brief: " + _shown(current["periodic_summary"]["morning_brief"]))
    print("  periodic_summary.morning_brief_suppress_digest: "
          + _shown(current["periodic_summary"]["morning_brief_suppress_digest"]))
    print("  無効化は mcs settings plan --digest-compact off などの朝の配信オプションで確認し、apply で保存します。")
    local = current["local_screen"]
    print("ローカル常駐画面:")
    print(f"  利用: {'on' if local['enabled'] else 'off'}")
    print(f"  Tailscale capability: {local['tailscale_capability']}")
    ai = current["local_ai"]
    print("ローカルAI:")
    print(f"  接続先: {_shown(ai['address'])}")
    print(f"  モデル: {_shown(ai['model'])}")
    print(f"  受付の共通管理(admission): {_shown(ai['admission'])}")
    print(f"  ディスク残量の下限(MB): {_shown(ai['disk_guard_mb'])}")
    print(f"  installer: {ai['installer']}")
    print("OCR:")
    print(f"  利用: {'on' if current['ocr']['enabled'] else 'off'} / engine: {current['ocr']['engine_capability']}")
    _print_semantic(current["semantic"], root)
    _print_cloud(current["cloud"], runtime, root)
    print("認証情報は内容を表示せず、登録の有無だけを確認しています。")


def _on_off(value, name):
    result = {"on": True, "off": False, "true": True, "false": False}.get(str(value).lower())
    if result is None:
        raise ValueError(f"{name} は on/off で指定してください")
    return result


def _json_value(text):
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError(f"--set の値はJSONです: {text[:80]}") from None


def _target(value):
    if value in ("", "none"):
        return None
    if value == "off":
        return value
    if value == "local":
        return value
    transport, sep, channel = value.partition(":")
    if not sep or transport not in ("slack", "discord", "lineworks") or not channel:
        raise ValueError("通知先は slack:<ID>・discord:<ID>・lineworks:<ID>・off で指定してください")
    return value


def _current(cfg, dotted, default=_MISSING):
    section, sep, key = dotted.partition(".")
    if not sep:
        return cfg.get(section, default)
    block = cfg.get(section)
    return block.get(key, default) if isinstance(block, dict) else default


def _put(changes, cfg, dotted, value, default=_MISSING):
    """Record ``dotted`` only when it differs from the saved value; ``None`` means removal."""
    current = _current(cfg, dotted, default)
    if (current is _MISSING and value is None) or current == value:
        return False
    changes[dotted] = value
    return True


def _csv(value, name, *, integer=False):
    items = [item.strip() for item in value.split(",") if item.strip()]
    if not items:
        raise ValueError(f"{name} には1件以上をカンマ区切りで指定してください")
    if integer:
        try:
            return [int(item) for item in items]
        except ValueError:
            raise ValueError(f"{name} は整数をカンマ区切りで指定してください") from None
    return items


def _scope_changes(cfg, changes, effects, transport, args):
    values = {
        "channel_id": getattr(args, transport + "_channel", None),
        "application_id": getattr(args, transport + "_application", None),
        "profile": getattr(args, transport + "_profile", None),
    }
    tenant = "guild_id" if transport == "discord" else "team_id"
    values[tenant] = getattr(args, transport + ("_guild" if transport == "discord" else "_team"), None)
    users = getattr(args, transport + "_users", None)
    projects = getattr(args, transport + "_projects", None)
    if users is not None:
        values["allowed_user_ids"] = _csv(users, f"--{transport}-users")
    if projects is not None:
        values["project_ids"] = _csv(projects, f"--{transport}-projects", integer=True)
        values["project_ids_auto"] = False
    values = {key: value for key, value in values.items() if value is not None}
    if not values:
        return
    current_notify = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
    current_scope = current_notify.get(transport) if isinstance(current_notify.get(transport), dict) else {}
    values = {key: value for key, value in values.items() if current_scope.get(key) != value}
    if not values:
        return
    base = changes.get("notify") if isinstance(changes.get("notify"), dict) else cfg.get("notify")
    notify = base if isinstance(base, dict) else {}
    scope = notify.get(transport)
    if not isinstance(scope, dict):
        raise ValueError(f"notify.{transport} の接続設定がまだありません。先に mcs setup init で接続設定を作成してください")
    updated_notify = dict(notify)
    updated_notify[transport] = {**scope, **values}
    if changes.get("notify.interactive") is not None:
        updated_notify["interactive"] = changes.pop("notify.interactive")
    if changes.get("notify.preview_privacy") is not None:
        updated_notify["preview_privacy"] = changes.pop("notify.preview_privacy")
    if changes.get("notify.card_thread") is not None:
        updated_notify["card_thread"] = changes.pop("notify.card_thread")
    if changes.get("notify.route_epoch") is not None:
        updated_notify["route_epoch"] = changes.pop("notify.route_epoch")
    changes["notify"] = updated_notify
    effects.extend(["notification_cards", "notification_worker", "route_epoch"])


def _validate(changes):
    """Refuse the ledger's forbidden keys before any value is printed or recorded."""
    import settings_ops
    error = settings_ops.validate_changes(changes)
    if error == "settings_key_forbidden":
        raise ValueError(f"{settings_ops.forbidden_setting(changes)} は認証情報か実行方式の項目のため、"
                         "mcs settings では保存できません。値は表示・保存していません")
    if error:
        raise ValueError(error)


def collect_changes(args, cfg):
    changes = {}
    effects = []
    if args.notify_card is not None \
            and args.notify_card != (cfg.get("notify") or {}).get("interactive", NOTIFY_ABSENT["interactive"]):
        changes["notify.interactive"] = args.notify_card
        effects.extend(["route_epoch", "notification_worker"])
    if args.notify_text is not None:
        new = _target(args.notify_text)
        if new != cfg.get("notify_target"):
            changes["notify_target"] = new
            effects.extend(["route_epoch", "notification_worker"])
    if args.notify_system is not None:
        new = _target(args.notify_system)
        if new != cfg.get("notify_system_target"):
            changes["notify_system_target"] = new
            effects.extend(["route_epoch", "notification_worker"])
    if args.preview_privacy is not None \
            and _put(changes, cfg, "notify.preview_privacy", args.preview_privacy,
                    NOTIFY_ABSENT["preview_privacy"]):
        effects.append("notification_cards")
    if args.card_thread is not None \
            and _put(changes, cfg, "notify.card_thread", _on_off(args.card_thread, "--card-thread"),
                    NOTIFY_ABSENT["card_thread"]):
        effects.append("notification_cards")
    if args.semantic_mode is not None and _put(
            changes, cfg, "semantic.mode", None if args.semantic_mode == "auto" else args.semantic_mode):
        effects.append("external_ai")
    if args.ocr is not None:
        enabled = _on_off(args.ocr, "--ocr")
        changes["attachment_ocr.enabled"] = enabled
        if args.ocr_executable:
            changes["attachment_ocr.executable"] = args.ocr_executable
        elif enabled and not (cfg.get("attachment_ocr") or {}).get("executable"):
            raise ValueError("OCRをonにするには --ocr-executable を指定するか、既存の実行ファイル設定が必要です")
        effects.append("ocr")
    elif args.ocr_executable:
        changes["attachment_ocr.executable"] = args.ocr_executable
        effects.append("ocr")
    if args.local_llm_url is not None:
        changes["local_llm.url"] = args.local_llm_url or None
        effects.append("local_ai")
    if args.local_llm_model is not None:
        changes["local_llm.model"] = args.local_llm_model or None
        effects.append("local_ai")
    if args.local_llm_admission is not None:
        changes["local_llm.admission"] = _on_off(args.local_llm_admission, "--local-llm-admission")
        effects.append("local_ai")
    for attr, key, option in (
            ("digest_compact", "daily_digest.compact_with_periodic", "--digest-compact"),
            ("digest_skip_quiet", "daily_digest.skip_when_quiet", "--digest-skip-quiet"),
            ("morning_brief", "periodic_summary.morning_brief", "--morning-brief"),
            ("morning_brief_suppress_digest", "periodic_summary.morning_brief_suppress_digest",
             "--morning-brief-suppress-digest")):
        raw = getattr(args, attr, None)
        if raw is not None and _put(changes, cfg, key, _on_off(raw, option), True):
            effects.append("config")
    if args.runtime_mode is not None:
        raise ValueError("実行方式の切替はinstall.sh --mode と常駐サービス移行が必要なため、mcs settings では保存しません。"
                         "先に導入環境を切り替えてから設定してください")
    for transport in ("slack", "discord", "lineworks"):
        _scope_changes(cfg, changes, effects, transport, args)
    for item in args.set or []:
        key, sep, raw = item.partition("=")
        if not sep or not key:
            raise ValueError("--set は KEY=JSON の形式で指定してください")
        if key.count(".") > 1:
            raise ValueError("--set は SECTION.KEY までです。通知接続範囲は --slack-channel などの専用オプションを使ってください")
        value = _json_value(raw)
        _validate({key: value})
        if not _put(changes, cfg, key, value):
            continue
        effects.append("config")
        if key == "notify.interactive" \
                and value != (cfg.get("notify") or {}).get("interactive", NOTIFY_ABSENT["interactive"]):
            effects.extend(["route_epoch", "notification_worker", "notification_cards"])
        elif key.startswith("notify.") or key == "notify":
            effects.extend(["notification_worker", "notification_cards"])
    if "route_epoch" in effects:
        epoch = ((cfg.get("notify") or {}).get("route_epoch") or 1) + 1
        changes["notify.route_epoch"] = epoch
    _validate(changes)
    return changes, sorted(set(effects))


def _capability_notes(cfg, changes):
    notes = []
    caps = _capabilities(cfg)
    if changes.get("attachment_ocr.enabled") is True and caps["yomitoku"] != "selected":
        notes.append("OCR engine はinstall capabilityとして未選択です。--with-yomitoku 相当の導入が必要です")
    if changes.get("local_llm.url") is not None and caps["local_ai"] == "disabled_by_installer":
        notes.append("ローカルAIサーバーはinstallerで省略されています。--no-llm を外す再導入計画が必要です")
    return notes


def _settings_snapshot():
    """Read persistent settings and their execution view as one approval base."""
    import settings_ops
    persistent, cfg, _meta = settings_ops.read_current()
    return persistent, cfg, settings_ops.approval_hash(persistent, cfg, _meta)


def plan(args):
    try:
        _persistent, cfg, expected_hash = _settings_snapshot()
    except (OSError, ValueError, TypeError, RecursionError, mcs_util.ProviderSettingsUnreadable) as exc:
        print(json.dumps({"error": mcs_util.safe_error_code(exc), "changed": False}, ensure_ascii=False))
        return 1
    try:
        changes, effects = collect_changes(args, cfg)
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "changed": False}, ensure_ascii=False))
        return 2
    before = state(cfg)
    notes = _capability_notes(cfg, changes)
    if args.local_screen is not None:
        action = _on_off(args.local_screen, "--local-screen")
        effects.append("local_screen_on" if action else "local_screen_off")
        if action and before["local_screen"]["tailscale_capability"] != "selected":
            notes.append("Tailscaleはinstall capabilityとして未選択です。導入にはinstall.sh --with-tailscale 相当が必要です")
    report = {
        "route": "apply" if changes or args.local_screen is not None else "noop",
        "changes": changes,
        "effects": sorted(set(effects)),
        "notes": notes,
        "current": before,
        "requires_human_confirmation": bool(changes or args.local_screen is not None),
        "expected_config_hash": expected_hash,
        "apply_args": ["--expected-config-hash", expected_hash],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, default=_json_default))
    return 0 if report["route"] == "apply" or not notes else 1


def sync_hermes_card_scope(cfg, previous=None):
    """Copy the saved card scope into the process-held Hermes plugin settings."""
    if cfg.get("runtime_mode", "hermes") != "hermes":
        return True
    notify = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
    transport = notify.get("interactive")
    if transport not in ("slack", "discord"):
        return True
    scope = notify.get(transport)
    if not isinstance(scope, dict):
        return False
    import mcs_util
    import service_management
    import setup_integration
    exe = mcs_util.hermes_exe(cfg)
    profile = scope.get("profile")
    if not isinstance(profile, str) or not profile.strip():
        return False
    prefix = "slack_" if transport == "slack" else ""
    values = {
        prefix + "profile": scope.get("profile"),
        prefix + "application_id": scope.get("application_id"),
        prefix + ("team_id" if transport == "slack" else "guild_id"): scope.get("team_id" if transport == "slack" else "guild_id"),
        prefix + "channel_id": scope.get("channel_id"),
    }
    users_key = "slack_allowed_user_ids" if transport == "slack" else "allowed_user_ids"
    # Legacy Hermes settings can be the only copy of the operator lists.
    # Never replace those with an empty/absent config value; write them only
    # when the MCS config explicitly carries the new intended list.
    if isinstance(scope.get("allowed_user_ids"), list):
        values[users_key] = json.dumps(scope["allowed_user_ids"], ensure_ascii=False)
    if isinstance(scope.get("project_ids"), list):
        values["project_ids"] = json.dumps(scope["project_ids"], ensure_ascii=False)
    if type(scope.get("project_ids_auto")) is bool:
        values["project_ids_auto"] = json.dumps(scope["project_ids_auto"])
    if transport == "discord":
        chats = scope.get("allowed_chat_ids")
        previous_notify = previous.get("notify") if isinstance(previous, dict) and isinstance(previous.get("notify"), dict) else {}
        previous_scope = previous_notify.get("discord") if isinstance(previous_notify.get("discord"), dict) else {}
        channel_changed = scope.get("channel_id") != previous_scope.get("channel_id")
        profile_changed = scope.get("profile") != previous_scope.get("profile")
        if not isinstance(chats, list) and (channel_changed or profile_changed) and isinstance(scope.get("channel_id"), str):
            chats = [scope["channel_id"]]
        if isinstance(chats, list):
            values["allowed_chat_ids"] = json.dumps(chats, ensure_ascii=False)
    ok = True
    for key, value in values.items():
        if value is None:
            continue
        result = service_management.hermes_cli(
            exe, profile, "config", "set",
            setup_integration.PLUGIN_SETTINGS + "." + key, str(value))
        ok = bool(result and result.returncode == 0) and ok
    return ok


def sync_services():
    """Converge the owned runtime services after a settings save."""
    import mcs_setup
    return mcs_setup.main(["services"])


def restart_connections(cfg):
    """Restart only the interactive connector side whose config is process-held."""
    from update_services import restart_services
    restart_services(cfg, True)


def _human_ok(args):
    import settings_ops
    if args.confirm_human is True and isinstance(args.reason, str) and args.reason.strip() \
            and len(args.reason) <= settings_ops.REASON_MAX:
        return True
    print(f"設定の変更には --confirm-human と{settings_ops.REASON_MAX}字以内の --reason が必要です。"
          "先に mcs settings plan で内容を確認してください。")
    return False



def record_settings_approval(req):
    """Send one operational-settings approval through the command receipt ledger."""
    import mcs_requests
    return mcs_requests.apply_local_operation(req)

def apply_settings(args):
    import settings_ops
    try:
        persistent, cfg, current_hash = _settings_snapshot()
    except config_edit.ConfigConflict as exc:
        print("ほかの設定保存処理と競合したため変更していません。"
              f"少し待って再試行してください。理由={mcs_util.safe_error_code(exc)}")
        return 3
    except (OSError, ValueError, TypeError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        print("設定ファイルを読み取れないため変更していません。mcs doctor で確認してください。")
        return 1
    expected_hash = current_hash
    if getattr(args, "expected_config_hash", None) is not None:
        if not mcs_util.valid_hash(args.expected_config_hash):
            print("--expected-config-hash は mcs settings plan が出した64桁の値を指定してください。")
            return 2
        if args.expected_config_hash != current_hash and not args.command_id:
            print("planを確認した後に設定が変わったため適用していません。"
                  "mcs settings plan を実行し直して内容を確認してください。")
            return 3
        expected_hash = args.expected_config_hash
    try:
        changes, effects = collect_changes(args, cfg)
    except ValueError as exc:
        print(f"指定内容に誤りがあります: {exc}")
        return 2
    local_screen = None if args.local_screen is None else _on_off(args.local_screen, "--local-screen")
    if not changes and local_screen is None and not args.command_id:
        print("変更はありません。")
        return 0
    if not _human_ok(args):
        return 2
    notify_after = changes.get("notify") if isinstance(changes.get("notify"), dict) else cfg.get("notify", {})
    interactive_after = changes.get("notify.interactive", notify_after.get("interactive"))
    if interactive_after == "lineworks" and cfg.get("runtime_mode", "hermes") != "standalone":
        import service_contract
        home = Path.home()
        service_files = (
            home / "Library/LaunchAgents" / f"{service_contract.LINEWORKS_LABEL}.plist",
            home / ".config/systemd/user" / service_contract.LINEWORKS_UNIT,
        )
        if not any(path.is_file() for path in service_files):
            print("LINE WORKSアダプターの常駐設定がないため切替を保存していません。"
                  "lineworks_adapter service で常駐設定を登録してから再実行してください。")
            return 1
    command_id = args.command_id or str(uuid.uuid4())
    req = {"version": 1, "cmd": settings_ops.CMD, "command_id": command_id,
           "actor": args.actor, "human_confirmed": True, "project_id": None,
           "reason": args.reason.strip(), "changes": changes,
           "expected_config_hash": expected_hash}
    if local_screen is not None:
        req["local_screen"] = local_screen
    try:
        receipt = record_settings_approval(req)
    except config_edit.ConfigConflict as exc:
        reason = exc.args[0] if len(exc.args) == 1 else ""
        if reason in ("config_busy", "config_lock_changed"):
            print("ほかの設定保存処理と競合したため変更を確定していません。"
                  f"少し待って同じ command_id={command_id} で再試行してください。理由={mcs_util.safe_error_code(exc)}")
        else:
            print("ほかの設定保存で設定が変わったため変更を確定していません。"
                  "mcs settings plan からやり直し、新しい command_id で適用してください。"
                  f"理由={mcs_util.safe_error_code(exc)}")
        return 3
    except ValueError as exc:
        if str(exc) == "settings_changed":
            print("承認後に別の設定変更が入ったため、この承認内容は再開できません。"
                  "mcs settings plan からやり直してください。")
            return 3
        print("承認記録または設定保存を完了できなかったため変更を確定していません。"
              f"command_id={command_id}、理由={mcs_util.safe_error_code(exc)}")
        return 1
    except (OSError, RecursionError, mcs_util.ProviderSettingsUnreadable) as exc:
        print("承認記録または設定保存を完了できなかったため変更を確定していません。"
              f"command_id={command_id}、理由={mcs_util.safe_error_code(exc)}")
        return 1
    receipt_error = None
    if receipt is None:
        print("ほかの設定保存処理が終わってから再試行してください。")
        return 3
    if receipt is not None and receipt.get("outcome") != "applied":
        receipt_error = receipt.get("error")
        receipt = None
    effect_changes = changes
    retry_previous = None
    if receipt is None:
        current, current_error = _read_config()
        kept = settings_ops.stored_receipt(command_id)
        if not changes and not current_error and settings_ops.completed_receipt(kept, current, local_screen):
            receipt = kept
            receipt_info = kept.get("settings_apply") or {}
            effect_changes = receipt_info.get("changes") or {}
            scope = receipt_info.get("before_card_scope")
            if isinstance(scope, dict) and scope.get("transport") in ("slack", "discord"):
                retry_previous = {"notify": {scope["transport"]: {
                    "profile": scope.get("profile"), "channel_id": scope.get("channel_id")}}}
        else:
            if receipt_error == "settings_changed":
                print("planを確認した後に設定が変わったため適用していません。"
                      "mcs settings plan を実行し直して内容を確認してください。")
                return 3
            print("承認記録または設定保存を完了できなかったため変更を確定していません。"
                  f"command_id={command_id}" + (f"、理由={receipt_error}" if receipt_error else ""))
            return 1
    saved = cfg
    if changes:
        saved, read_error = _read_config()
        if read_error:
            print("承認記録は作成しましたが、保存後の設定を確認できません。"
                  f"同じ command_id={command_id} で再試行する前に mcs doctor を実行してください。")
            return 1
        print("設定を保存しました。")
    if any(key in ("notify", "notify_target", "notify_system_target") or key.startswith("notify.")
           for key in effect_changes):
        if not sync_hermes_card_scope(saved, retry_previous or cfg):
            print("設定は保存しましたが、Hermesのカード権限・接続範囲へ反映できませんでした。"
                  "mcs setup init で接続設定を確認してください。")
            return 1
    if local_screen is not None:
        import mcs_setup
        rc = mcs_setup.main(["remote"] + (["--off"] if not local_screen else []))
        if rc:
            print("ローカル常駐画面の切替は完了していません。表示された対処を確認してください。")
            return rc
    if effect_changes:
        rc = sync_services()
        if rc:
            print("設定は保存しましたが、常駐サービスへの反映を完了できませんでした。"
                  "mcs setup services を再実行してください。")
            return rc
    if effect_changes and (any(effect in effects for effect in ("notification_worker", "notification_cards"))
                           or any(key in ("notify", "notify_target", "notify_system_target") or key.startswith("notify.") for key in effect_changes)):
        restart_connections(saved)
    print("反映しました。mcs settings doctor で設定と稼働状態を確認してください。")
    return 0


def doctor(args):
    cfg, error = _read_config()
    if error:
        print(json.dumps({"ok": False, "problems": [error]}, ensure_ascii=False))
        return 1
    problems = []
    warnings = []
    errors, config_warnings = validate_config(cfg)
    problems.extend(errors)
    warnings.extend(config_warnings)
    current = state(cfg)
    ntf = current["notification"]
    card = ntf["card"]
    if card in ("slack", "discord", "lineworks") and ntf["scopes"].get(card) != "configured":
        problems.append(f"notify.{card}: カード通知に必要な接続設定がありません")
    if card in ("slack", "discord") and not current["credentials_present"].get(card) \
            and current["runtime_mode"] == "standalone":
        problems.append(f"{card}: standalone接続の認証情報が登録されていません")
    if card == "lineworks" and not current["credentials_present"]["lineworks"]:
        warnings.append("lineworks: 認証情報ファイルを確認できません。adapter initが必要な場合があります")
    if current["local_screen"]["enabled"] and current["local_screen"]["tailscale_capability"] != "selected":
        problems.append("local_screen: 有効ですがTailscaleはinstall capabilityとして選択されていません")
    if current["ocr"]["enabled"] and current["ocr"]["engine_capability"] != "selected":
        warnings.append("ocr: 有効ですがYomitokuはinstall capabilityとして選択されていません")
    report = {"ok": not problems, "problems": problems, "warnings": warnings,
              "state": current}
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, default=_json_default))
    return 0 if not problems else 1


def edit(args):
    print("対話式の設定変更は現在、通知カード・通知先・ローカル常駐画面の基本項目に対応しています。")
    print("詳細な変更は mcs settings plan / apply と --set KEY=JSON を使ってください。")
    print("まず現在値を表示します。")
    cfg, error = _read_config()
    if error:
        print("設定ファイルを読み取れません。mcs doctor で確認してください。")
        return 1
    _print_list(cfg, False)
    print("\n次のコマンド例をAIエージェントまたは担当者へそのまま渡せます:")
    print("  mcs settings plan --notify-card slack --notify-text slack:<チャンネルID> --local-screen on")
    return 0


def _add_change_args(p):
    p.add_argument("--notify-card", choices=CARD_CHOICES)
    p.add_argument("--notify-text")
    p.add_argument("--notify-system")
    p.add_argument("--preview-privacy", choices=("full", "initial", "minimal"))
    p.add_argument("--card-thread", choices=("on", "off"))
    p.add_argument("--local-screen", choices=("on", "off"))
    p.add_argument("--semantic-mode", choices=("auto", "off", "shadow", "assist", "enforce"))
    p.add_argument("--ocr", choices=("on", "off"))
    p.add_argument("--ocr-executable")
    p.add_argument("--local-llm-url")
    p.add_argument("--local-llm-model")
    p.add_argument("--local-llm-admission", choices=("on", "off"))
    p.add_argument("--digest-compact", choices=("on", "off"), help="まとめ配信利用時の日次サマリー重複整理")
    p.add_argument("--digest-skip-quiet", choices=("on", "off"), help="静かな朝の日次サマリー省略")
    p.add_argument("--morning-brief", choices=("on", "off"), help="朝のまとめ配信への要対応同梱")
    p.add_argument("--morning-brief-suppress-digest", choices=("on", "off"), help="同梱成功日の単独日次サマリー抑止")
    p.add_argument("--runtime-mode", choices=("hermes", "standalone"))
    for transport in ("slack", "discord", "lineworks"):
        p.add_argument(f"--{transport}-channel")
        p.add_argument(f"--{transport}-application")
        p.add_argument(f"--{transport}-profile")
        p.add_argument(f"--{transport}-users", help="操作を許可するユーザーID（カンマ区切り）")
        p.add_argument(f"--{transport}-projects", help="対象project ID（カンマ区切り）")
    p.add_argument("--slack-team")
    p.add_argument("--discord-guild")
    p.add_argument("--lineworks-team")
    p.add_argument("--set", action="append", metavar="KEY=JSON")


def main(argv=None):
    ap = JapaneseArgumentParser(prog="mcs settings", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list", help="現在の設定を表示します")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=lambda args: _list_command(args))
    p = sub.add_parser("doctor", help="設定と稼働状態の差分を診断します")
    p.set_defaults(fn=doctor)
    for name, fn, help_text in (("plan", plan, "変更せずに適用内容をJSONで確認します"),
                                ("apply", apply_settings, "確認済みの設定変更を保存し反映します")):
        p = sub.add_parser(name, help=help_text)
        _add_change_args(p)
        p.add_argument("--confirm-human", action="store_true")
        p.add_argument("--reason")
        p.add_argument("--command-id")
        p.add_argument("--actor", default="local-human")
        if name == "apply":
            p.add_argument("--expected-config-hash", help="mcs settings plan が出力した設定hash")
        p.set_defaults(fn=fn)
    p = sub.add_parser("edit", help="対話式の設定変更案内を表示します")
    p.set_defaults(fn=edit)
    args = ap.parse_args(argv)
    return args.fn(args)


def _list_command(args):
    cfg, error = _read_config()
    if error:
        print("設定ファイルを読み取れません。mcs doctor で確認してください。")
        return 1
    _print_list(cfg, args.json)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""外部AIの利用先・優先順位・API別上限・用途別モデル設定の表示と設定、および対話での選択。"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import cloud_budget_cli
import cloud_policy as policy
import cloud_profile_contract
import mcs_util
import provider_registry


def providers_command(args, *, origin="cloud_llm_providers"):
    """Configure provider selection and separate caps while retaining the combined limits."""
    import config_edit
    try:
        changes = {}
        provider = getattr(args, "provider", None)
        if provider is not None:
            changes["cloud_llm.provider"] = provider
            changes["cloud_llm.model"] = None
        order = getattr(args, "priority", None)
        if order is not None:
            changes["cloud_llm.provider_order"] = order.split(",")
            changes["cloud_llm.model"] = None
        cfg = cloud_budget_cli._settings_for_edit()
        if not isinstance(cfg, dict):
            raise ValueError("config_unreadable")
        settings, errors = policy.cloud_config(cfg)
        if errors:
            raise ValueError
        budgets = {name: dict(caps) for name, caps in settings["provider_budgets"].items()}
        for name in policy.PROVIDERS:
            daily, monthly = (getattr(args, name + suffix, None) for suffix in ("_daily_usd", "_monthly_usd"))
            if daily is not None or monthly is not None:
                caps = budgets.get(name, {})
                for text, key in ((daily, "daily_cost_limit_usd"), (monthly, "monthly_cost_limit_usd")):
                    if text is not None:
                        value = cloud_budget_cli._budget_value(text)
                        if value is None:
                            raise ValueError
                        caps[key] = value
                budgets[name] = caps
                changes["cloud_llm.provider_budgets"] = budgets
        block = cfg.get("cloud_llm", {})
        profile_maps = {name: dict(mapping) for name, mapping in block.get("provider_profiles", {}).items()}
        legacy = provider_registry.LEGACY_PROFILES_PROVIDER
        if "profiles" in block:
            profile_maps.setdefault(legacy, {}).update(block["profiles"])
        profile_changes = {}
        for name, module in provider_registry.PROVIDER_MODULES.items():
            for purpose in sorted(module.PROFILE_PURPOSES):
                value = getattr(args, f"{name}_{purpose}_profile", None)
                if value is None:
                    continue
                if type(value) is not str or value not in module.PROFILE_DEFINITIONS:
                    raise ValueError("provider_profile_invalid")
                profile_maps.setdefault(name, {})[purpose] = value
                profile_changes.setdefault(name, {})[purpose] = value
        if profile_changes:
            changes["cloud_llm.provider_profiles"] = profile_maps
            if "profiles" in block and legacy in profile_changes:
                changes["cloud_llm.profiles"] = profile_maps[legacy]
        if changes:
            callback_args = {key: getattr(args, key) for key in ("admission", "on_saved")
                             if getattr(args, key, None) is not None}
            cfg, errors = config_edit.apply(changes, expected=cfg, origin=origin, **callback_args)
            if errors:
                raise ValueError
        settings, errors = policy.resolve_settings(cfg)
        if errors:
            raise ValueError
    except config_edit.ConfigSaveUnverified:
        print("AI利用先の保存結果を確認できません。現在の設定を確認してください。")
        return 1
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        if getattr(args, "on_saved", None) is not None:
            print("AI利用先の保存結果を確認できません。現在の設定を確認してください。")
        else:
            print("AI利用先を保存できません。利用先・優先順位・API別の日額/月額と合計上限を確認してください。")
        return 1
    profiles = {}
    for route, purpose in (("reextract", "backlog"), ("patient_context", "patient_context"),
                           ("reextract", "quality_repair")):
        selection, profile_errors = cloud_profile_contract.profile_for_settings(cfg, settings, route=route, purpose=purpose)
        if profile_errors:
            print("AI利用先: 用途別のモデル設定を確認できません。")
            return 1
        profiles[purpose] = {"model": selection["model"], "effort": selection["effort"]}
    print(json.dumps({"saved": bool(changes), "provider": settings["provider"], "model": settings["model"],
        "profiles": profiles, "profile_changes": profile_changes,
        "provider_order": settings["provider_order"], "provider_budgets": settings["provider_budgets"],
        "daily_cost_limit_usd": settings["daily_cost_limit_usd"], "monthly_cost_limit_usd": settings["monthly_cost_limit_usd"],
        "keys": {name: bool(policy.provider_key(name)) for name in policy.PROVIDERS},
        **cloud_budget_cli._limit_audit(cfg)}, ensure_ascii=False))
    return 0


def provider_dialog(root, *, admission=None, on_saved=None):
    """Offer fixed providers or key-availability priority with explicit per-provider budgets."""
    import api_key_setup
    if not api_key_setup.is_terminal() or Path(root).resolve() != Path(mcs_util.HOME).resolve():
        return 2
    try:
        print("AI利用先: 1) Anthropicのみ  2) OpenAIのみ  3) Anthropic優先  4) OpenAI優先  0) 戻る")
        print("優先モードは登録済みの最優先APIを使います。上限・エラー時は停止し、送信結果が不明な処理を別APIへ再送しません。")
        choice = input("選択 [0]: ").strip() or "0"
        if choice == "0":
            return 0
        if choice not in ("1", "2", "3", "4"):
            return 1
        cfg = cloud_budget_cli._settings_for_edit()
        settings, errors = policy.cloud_config(cfg)
        if errors:
            raise ValueError("config_unreadable")
        values = {}
        print("空欄では現在のAPI別上限を維持します。新たに設定する場合は日額と月額の両方を入力してください。")
        for name, module in provider_registry.PROVIDER_MODULES.items():
            label = module.DISPLAY_NAME
            caps = settings["provider_budgets"].get(name, {})
            for suffix, period, key in (("_daily_usd", "1日", "daily_cost_limit_usd"),
                                        ("_monthly_usd", "1か月", "monthly_cost_limit_usd")):
                current = caps.get(key, "未設定")
                answer = input(f"{label} {period}の上限 USD [現在: {current}]: ").strip()
                if answer:
                    values[name + suffix] = answer
        print(f"合計上限は1日 {settings['daily_cost_limit_usd']} USD、1か月 "
              f"{settings['monthly_cost_limit_usd']} USDです。API別上限の合計がこれを超える設定は保存しません。")
        if input("保存する場合は 1 を入力 [0]: ").strip() != "1":
            return 0
        if admission is not None:
            values["admission"] = admission
        if on_saved is not None:
            values["on_saved"] = on_saved
        return providers_command(SimpleNamespace(provider={"1": "anthropic", "2": "openai", "3": "auto", "4": "auto"}[choice],
            priority="openai,anthropic" if choice == "4" else "anthropic,openai", **values), origin="provider_dialog")
    except (EOFError, KeyboardInterrupt):
        return 130
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        print("AI利用先: 現在の設定を確認できないため変更しません。")
        return 1

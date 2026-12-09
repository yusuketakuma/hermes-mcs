"""同じ保存先の旧導入記録を版に応じて安全に引き継ぐ。"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import install_options


class MigrationError(ValueError):
    """The migration cannot be proven safe or its publication is uncertain."""


def plan(config_path, legacy_path):
    base = install_options.inspect(config_path, legacy_path)
    central, legacy, _ = install_options._records(config_path, legacy_path)
    if install_options.inspect(config_path, legacy_path) != base:
        raise MigrationError('settings_changed')
    return central is None and legacy is not None, base, legacy


def apply(config_path, legacy_path, expected_base, before_publication):
    """Copy a verified legacy selection once; leave unrelated data in place."""
    try:
        needed, base, legacy = plan(config_path, legacy_path)
        if base != expected_base:
            raise MigrationError('settings_changed')
        if not needed:
            return False
        before_publication()
        if install_options.save(config_path, legacy_path, None, base):
            raise MigrationError('settings_publication_unverified')
        if install_options.selection(config_path, legacy_path) != legacy:
            raise MigrationError('settings_publication_unverified')
        return True
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        if isinstance(exc, MigrationError):
            raise
        raise MigrationError('settings_unverified') from None


def migrate_provider_settings(root, *, before_publication=None, allow_legacy_retire=False, before_effect=None):
    """Consolidate legacy or split provider settings after the updater has quiesced writers."""
    try:
        import config_edit
        import cloud_policy
        import provider_settings
        import semantic_jev

        owners = {model: name for name, model in cloud_policy.PROVIDERS.items()}
        options = {"model_owners": owners, "jev_model": semantic_jev.JEV_MODEL}
        before = provider_settings.read(root, **options)
        if before.get("layout") == "single":
            if provider_settings.read(root, **options) != before:
                raise MigrationError("provider_settings_changed")
            # A hard stop can happen after the one-file commit but before the
            # verified legacy options record is retired. Only an exact value
            # match is evidence of that interrupted transition; a different or
            # unreadable reappearance is stale data and stays untouched.
            config = Path(root) / "config.json"
            legacy = Path(root) / "data" / "install_options.json"
            central, embedded = install_options._central(config)
            try:
                recorded, legacy_digest = install_options._legacy(legacy)
            except (OSError, ValueError, TypeError, RecursionError):
                recorded, legacy_digest = None, None
            if allow_legacy_retire and embedded and recorded is not None and central == recorded:
                if before_publication is not None:
                    before_publication()
                with config_edit._edit_lock(config):
                    if provider_settings.read(root, **options) != before:
                        raise MigrationError("provider_settings_changed")
                    if before_effect is not None:
                        before_effect()
                    install_options.retire_legacy(legacy, legacy_digest)
                return True
            return False
        if before["mode"] not in ("legacy_unverified", "split"):
            raise MigrationError("provider_settings_unverified")
        raw = before["common"]
        settings, errors = cloud_policy.resolve_settings(raw, str(root))
        if cloud_policy.blocking_errors(errors):
            raise MigrationError("provider_settings_invalid")
        common, providers = ((raw, before["providers"]) if before["mode"] == "split" else
                             provider_settings.split_legacy(raw, owners, jev_model=semantic_jev.JEV_MODEL))
        if before_publication is not None:
            before_publication()
        config = Path(root) / "config.json"
        legacy = Path(root) / "data" / "install_options.json"
        with config_edit._edit_lock(config) as lock_fd:
            if install_options.settings_migration_receipt.pending(legacy.parent):
                raise MigrationError("settings_migration_pending")
            central, recorded, legacy_digest = install_options._records(config, legacy)
            if recorded is not None and recorded != central:
                # The pre-merge receipt must prove the old choice made it to config first.
                raise MigrationError("settings_migration_unverified")
            if before_effect is not None:
                before_effect()
            saved = provider_settings.consolidate_locked(root, before["snapshot"],
                selected_provider=settings["provider"], lock_fd=lock_fd, **options)
            if recorded is not None:
                install_options.retire_legacy(legacy, legacy_digest)
        checked = provider_settings.read(root, **options)
        if (saved != checked or checked.get("layout") != "single" or checked["common"] != common
                or checked["providers"] != providers):
            raise MigrationError("provider_settings_readback_unverified")
        return True
    except MigrationError:
        raise
    except (OSError, ValueError, TypeError, KeyError, RecursionError, ImportError):
        raise MigrationError("provider_settings_unverified") from None


_OLD_CLOUD_TOTAL_BUDGETS = {"daily_cost_limit_usd": (80, 40), "monthly_cost_limit_usd": (350, 360)}
_OLD_CLOUD_PROVIDER_BUDGETS = {"daily_cost_limit_usd": (40, 20), "monthly_cost_limit_usd": (175, 180)}


def _exact_budget(value, old):
    return type(value) in (int, float) and value == old


def migrate_cloud_budget_defaults(root):
    """Move exact pre-v1.4.2 default cloud budgets when the complete result stays valid."""
    try:
        import cloud_policy
        import provider_settings
        import semantic_jev

        owners = {model: name for name, model in cloud_policy.PROVIDERS.items()}
        options = {"model_owners": owners, "jev_model": semantic_jev.JEV_MODEL}
        before = provider_settings.read(root, **options)
        if before.get("layout") != "single":
            return False
        common = deepcopy(before["common"])
        providers = deepcopy(before["providers"])
        changed = False
        cloud = common.get("cloud_llm")
        if isinstance(cloud, dict):
            for key, (old, new) in _OLD_CLOUD_TOTAL_BUDGETS.items():
                if _exact_budget(cloud.get(key), old):
                    cloud[key] = new
                    changed = True
        for name in provider_settings.CLOUD_PROVIDERS:
            budget = providers[name].get("budget")
            if not isinstance(budget, dict):
                continue
            for key, (old, new) in _OLD_CLOUD_PROVIDER_BUDGETS.items():
                if _exact_budget(budget.get(key), old):
                    budget[key] = new
                    changed = True
        if not changed:
            return False
        settings, _ = cloud_policy.resolve_settings(common, str(root))
        selected_provider = settings["provider"]
        view = provider_settings.execution_view(
            common, providers, selected_provider=selected_provider, **options)
        validate = (provider_settings._validate_bootstrap if before.get("configuration_state") == "bootstrap"
                    else provider_settings._validate_standard)
        if validate(view):
            return False
        after = provider_settings._commit(
            root, before["snapshot"], common, providers, selected_provider=selected_provider,
            model_owners=owners, jev_model=semantic_jev.JEV_MODEL, lock_fd=None,
            config_limit=provider_settings.CONFIG_MAX_BYTES, validate=validate,
            configuration_state=before.get("configuration_state"), origin="update_migration")
        if after["common"] != common or after["providers"] != providers:
            raise MigrationError("cloud_budget_defaults_readback_unverified")
        return True
    except MigrationError:
        raise
    except (OSError, ValueError, TypeError, KeyError, RecursionError, ImportError, OverflowError):
        raise MigrationError("cloud_budget_defaults_unverified") from None

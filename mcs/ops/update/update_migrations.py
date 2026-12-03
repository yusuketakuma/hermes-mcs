"""同じ保存先の旧導入記録を版に応じて安全に引き継ぐ。"""
from __future__ import annotations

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


CLOUD_MODE_BACKUP_SUFFIX = ".pre-cloud-mode-"


def pin_cloud_mode(root):
    """Write an omitted cloud_llm.mode that sends now as on, through the settings writer.

    The writer validates the whole config, saves it atomically under the edit lock and, in a
    split installation, commits the provider settings and their authority record together.
    The saved file is first copied aside (owner-only) beside config.json. Returns a fixed
    code: "written", "unchanged" (already explicit, or not sending now: no key, a held
    facility review, no spending cap), "deferred" (a Slack setup is in progress),
    "invalid" (the config does not validate) or "conflict"; any other failure raises
    MigrationError and saves nothing."""
    import time

    import cloud_policy
    import config_edit
    import external_transfer
    import safe_io

    import slack_channel_setup

    try:
        if not slack_channel_setup.settled(str(root)):
            # a Slack setup in progress is bound to this config's hash; leave it for the next update
            return "deferred"
        cfg = config_edit.read_strict()
        fields = cloud_policy.explicit_mode(cfg, cloud_policy.key_states(str(root)),
                                            lambda: external_transfer.status(str(root)))
        if not fields:
            return "unchanged"

        def keep_copy(path, raw_before, _stamp):
            stamp = time.strftime("%Y%m%dT%H%M%S")
            safe_io.publish_new_bytes(f"{path}{CLOUD_MODE_BACKUP_SUFFIX}{stamp}", raw_before)

        _saved, errors = config_edit.apply(
            {}, {"cloud_llm." + key: value for key, value in fields.items()},
            expected=cfg, admission=keep_copy, origin="update_migration")
        return "invalid" if errors else "written"
    except config_edit.ConfigConflict:
        return "conflict"
    except (OSError, ValueError, TypeError, RecursionError) as error:
        raise MigrationError("cloud_mode_unverified") from error

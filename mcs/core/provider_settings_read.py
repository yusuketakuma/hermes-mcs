"""Read-only provider-settings probes, verified views and change-record audit reads."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Literal, TypedDict
import re
import stat
import sys

from mcs_util import CONFIG_MAX_BYTES, _provider_artifact_present, _weak_warned

from provider_settings_model import ALIAS_CONFIG_MAX_BYTES, CHANGE_RECORD, CHANGE_RECORDS_MAX, CLOUD_PROVIDERS, PROVIDERS, SINGLE_FILE_AUTHORITY_VERSION, _CHANGE_RECORD_MAX_BYTES, _CLOUD_KEYS, _FILES, _JEV_KEYS, _STAGE_NAME, _authority_state, _budget, _checked_record, _config_limit, _jev_values, _json_bytes, _owner, _profiles, _state_ok, common_policy_digest
from provider_settings_files import _RootHandle, _config_presence, _directory, _directory_anchor, _document, _identity, _must_be_absent, _provider_namespace, _read_file, _verify_lock


def probe(root):
    """Observe fixed settings state without creating files or enabling a mode."""
    root = Path(root)
    if not root.is_absolute():
        raise ValueError("provider_root_invalid")
    try:
        root_handle = _RootHandle(root)
    except FileNotFoundError:
        return {"state": "root_missing", "config_present": False}
    root_fd = root_handle.fd
    data_fd = settings_fd = None
    try:
        root_identity = _owned_root_anchor(root_fd)
        config = _config_presence(root_fd)
        try:
            data_fd = _directory(root_fd, "data")
        except FileNotFoundError:
            pass
        state = "legacy_unverified" if config is not None else "uninitialized_or_legacy_unverified"
        if data_fd is not None:
            data_identity = _directory_anchor(os.fstat(data_fd))
            data_namespace = _provider_namespace(data_fd)
            try:
                settings_fd = _directory(data_fd, "provider_settings", private=True)
            except FileNotFoundError:
                pass
            settings_identity = _identity(os.fstat(settings_fd)) if settings_fd is not None else None
            _, pending = _read_file(data_fd, ".provider-settings-pending.json")
            _, authority = _read_file(data_fd, ".provider-settings-authority.json")
            if pending is not None:
                state = "pending"
            elif authority is not None or settings_fd is not None or _provider_artifact_present(data_fd):
                state = "requires_checked_read"
            if (_read_file(data_fd, ".provider-settings-pending.json")[1] != pending
                    or _read_file(data_fd, ".provider-settings-authority.json")[1] != authority
                    or _provider_namespace(data_fd) != data_namespace
                    or _directory_anchor(os.fstat(data_fd)) != data_identity
                    or _directory_anchor(os.stat("data", dir_fd=root_fd, follow_symlinks=False)) != data_identity):
                raise ValueError("provider_settings_changed")
            if settings_fd is None:
                _must_be_absent(data_fd, "provider_settings")
            elif (_identity(os.fstat(settings_fd)) != settings_identity
                    or _identity(os.stat("provider_settings", dir_fd=data_fd, follow_symlinks=False)) != settings_identity):
                raise ValueError("provider_settings_changed")
        else:
            _must_be_absent(root_fd, "data")
        root_handle.check()
        if _config_presence(root_fd) != config or _directory_anchor(os.fstat(root_fd)) != root_identity:
            raise ValueError("provider_settings_changed")
        return {"state": state, "config_present": config is not None}
    finally:
        if settings_fd is not None:
            os.close(settings_fd)
        if data_fd is not None:
            os.close(data_fd)
        root_handle.close()

class VerifiedCommonUnavailable(TypedDict):
    """Common snapshot retained when only provider files are unavailable."""

    mode: Literal["provider_unavailable"]
    common: dict
    providers: None
    snapshot: dict

def read(root, *, model_owners=None, jev_model=None, config_limit=CONFIG_MAX_BYTES):
    """Read a stable private settings snapshot without changing its storage format."""
    return _read(root, model_owners=model_owners, jev_model=jev_model, config_limit=config_limit,
                 allow_unavailable=False)

def read_with_verified_common(root, *, model_owners=None, jev_model=None,
                              config_limit=CONFIG_MAX_BYTES) -> dict | VerifiedCommonUnavailable:
    """Return checked common on isolated provider failure, never on a snapshot conflict.

    Common is checked against the authority policy and snapshot, not validated
    against the complete application schema; callers must still validate its use.
    """
    return _read(root, model_owners=model_owners, jev_model=jev_model, config_limit=config_limit,
                 allow_unavailable=True)

def _owned_root_anchor(root_fd):
    """The held root's stable identity after proving the current user owns it unshared."""
    root_info = os.fstat(root_fd)
    if root_info.st_uid != os.getuid() or root_info.st_mode & 0o022:
        raise ValueError("provider_directory_invalid")
    return _directory_anchor(root_info)

def _read_common(root_fd, data_fd, config_limit):
    """The common config document; a failure during a writer's publication reports it as pending."""
    try:
        common_raw, common_snapshot = _read_file(root_fd, "config.json", private=False, limit=config_limit)
        common = _document(common_raw)
    except (OSError, ValueError):
        # A writer may have moved the common path after the first check.
        if data_fd is not None and _read_file(data_fd, ".provider-settings-pending.json")[1] is not None:
            raise ValueError("provider_settings_pending") from None
        raise
    return common, common_snapshot

def _read_provider_values(settings_fd, snapshots, *, allow_unavailable):
    """Each provider file's bytes; with ``allow_unavailable`` an invalid file keeps only its stable identity."""
    values = {}
    invalid_files = {}
    for name in PROVIDERS:
        observed = None
        if allow_unavailable and settings_fd is not None:
            try:
                observed = _identity(os.stat(name + ".json", dir_fd=settings_fd, follow_symlinks=False))
            except FileNotFoundError:
                pass
        try:
            values[name], snapshots[name] = (_read_file(settings_fd, name + ".json")
                                             if settings_fd is not None else (None, None))
        except ValueError as exc:
            if not allow_unavailable or str(exc) != "provider_file_invalid" or settings_fd is None:
                raise
            # Record a stable path identity without consuming an invalid file.
            info = os.stat(name + ".json", dir_fd=settings_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or _identity(info) != observed:
                raise ValueError("provider_settings_changed") from None
            invalid_files[name] = observed
            values[name], snapshots[name] = None, None
        else:
            if allow_unavailable and settings_fd is not None and (
                    snapshots[name]["identity"] if snapshots[name] is not None else None) != observed:
                raise ValueError("provider_settings_changed")
    return values, invalid_files

def _checked_authority(authority_raw, common, values, snapshots, invalid_files):
    """The committed authority record and the provider bytes it covers.

    A single-file layout takes the provider documents out of ``common``.
    """
    authority = _document(authority_raw)
    single = authority.get("version") == SINGLE_FILE_AUTHORITY_VERSION
    if single:
        if any(snapshots[name] is not None for name in PROVIDERS) or invalid_files:
            raise ValueError("provider_config_ambiguous")
        embedded = common.pop("provider_settings", None)
        if not isinstance(embedded, dict) or embedded.keys() != set(PROVIDERS):
            raise ValueError("provider_config_invalid")
        values = {name: _json_bytes(embedded[name]) for name in PROVIDERS}
    hashes = authority.get("files")
    policy_hash = authority.get("common_policy_sha256")
    required_authority = {"version", "state", "files", "common_policy_sha256"}
    if (set(authority) not in (required_authority, required_authority | {"configuration_state"})
            or "configuration_state" in authority and authority["configuration_state"] != "bootstrap"
            or type(authority["version"]) is not int or authority["version"] not in (2, SINGLE_FILE_AUTHORITY_VERSION)
            or authority["state"] != "committed" or not isinstance(policy_hash, str)
            or re.fullmatch(r"[0-9a-f]{64}", policy_hash) is None
            or policy_hash != common_policy_digest(common)
            or not isinstance(hashes, dict) or set(hashes) != set(PROVIDERS)
            or any(not isinstance(hashes[key], str)
                   or re.fullmatch(r"[0-9a-f]{64}", hashes[key]) is None for key in PROVIDERS)):
        raise ValueError("provider_authority_invalid")
    return authority, single, values

def _provider_documents(values, *, model_owners, jev_model, allow_unavailable):
    """Validated provider documents, or None when ``allow_unavailable`` accepts an invalid one."""
    try:
        providers = {name: _document(values[name]) for name in PROVIDERS}
        if any(providers[name].keys() - (_JEV_KEYS if name == "jev" else _CLOUD_KEYS)
               for name in PROVIDERS):
            raise ValueError("provider_config_invalid")
        for name in CLOUD_PROVIDERS:
            if "model" in providers[name] and model_owners is None and allow_unavailable:
                raise ValueError("provider_validation_context_missing")
            if "model" in providers[name] and _owner(providers[name]["model"], model_owners) != name:
                raise ValueError("provider_model_invalid")
            if "budget" in providers[name]:
                _budget(providers[name]["budget"])
            if "profiles" in providers[name]:
                _profiles(providers[name]["profiles"], name)
        if "model" in providers["jev"] and jev_model is None and allow_unavailable:
            raise ValueError("provider_validation_context_missing")
        _jev_values(providers["jev"], jev_model)
    except ValueError as exc:
        if not allow_unavailable or str(exc) == "provider_validation_context_missing":
            raise
        return None
    return providers

def _common_holds_provider_keys(cloud, semantic):
    """Whether common still carries keys that the provider documents own."""
    return (isinstance(cloud, dict) and ("model" in cloud or "profiles" in cloud or "provider_profiles" in cloud
            or "provider_budgets" in cloud and cloud["provider_budgets"] != {})
            or isinstance(semantic, dict) and bool(semantic.keys() & _JEV_KEYS))

def _authority_mode(authority, common, values, invalid_files, *, separate_files, single,
                    model_owners, jev_model, allow_unavailable):
    """The read mode and provider documents under a committed authority record."""
    hashes = authority["files"]
    provider_error = bool(invalid_files) or any(
        values[key] is None or hashes[key] != hashlib.sha256(values[key]).hexdigest()
        for key in PROVIDERS)
    if provider_error and not allow_unavailable:
        raise ValueError("provider_authority_invalid")
    providers = None
    if not provider_error:
        providers = _provider_documents(values, model_owners=model_owners, jev_model=jev_model,
                                        allow_unavailable=allow_unavailable)
        provider_error = providers is None
    cloud, semantic = common.get("cloud_llm"), common.get("semantic")
    if provider_error:
        # Without trusted provider documents, reject every possible overlap.
        if (not separate_files and not single or not isinstance(cloud, (dict, type(None)))
                or not isinstance(semantic, (dict, type(None)))
                or _common_holds_provider_keys(cloud, semantic)):
            raise ValueError("provider_config_ambiguous")
        return "provider_unavailable", None
    if _common_holds_provider_keys(cloud, semantic):
        raise ValueError("provider_config_ambiguous")
    return "split", providers

def _recheck_provider_files(data_fd, settings_fd, authority_snapshot, snapshots, invalid_files):
    """Prove the authority, pending record and provider files did not change during the read."""
    if (_read_file(data_fd, ".provider-settings-authority.json")[1] != authority_snapshot
            or _read_file(data_fd, ".provider-settings-pending.json")[1] is not None):
        raise ValueError("provider_settings_changed")
    if settings_fd is not None:
        for name in PROVIDERS:
            if name in invalid_files:
                if _identity(os.stat(name + ".json", dir_fd=settings_fd, follow_symlinks=False)) != invalid_files[name]:
                    raise ValueError("provider_settings_changed")
            elif _read_file(settings_fd, name + ".json")[1] != snapshots[name]:
                raise ValueError("provider_settings_changed")

def _recheck_directories(root_handle, data_fd, settings_fd, *, config_limit, common_snapshot, root_identity,
                         data_identity, data_namespace, settings_identity):
    """Prove the common config and every directory on the read path are unchanged."""
    root_fd = root_handle.fd
    root_handle.check()
    if (_read_file(root_fd, "config.json", private=False, limit=config_limit)[1] != common_snapshot
            or _directory_anchor(os.fstat(root_fd)) != root_identity):
        raise ValueError("provider_settings_changed")
    if data_fd is None:
        _must_be_absent(root_fd, "data")
    elif settings_fd is None:
        _must_be_absent(data_fd, "provider_settings")
    if data_fd is not None and (
            data_identity != _directory_anchor(os.fstat(data_fd))
            or data_identity != _directory_anchor(os.stat("data", dir_fd=root_fd, follow_symlinks=False))
            or _provider_namespace(data_fd) != data_namespace):
        raise ValueError("provider_settings_changed")
    if settings_fd is not None and (settings_identity != _identity(os.fstat(settings_fd))
            or settings_identity != _identity(os.stat("provider_settings", dir_fd=data_fd, follow_symlinks=False))):
        raise ValueError("provider_settings_changed")

def _warn_weak_config(root, common_snapshot):
    """Warn once per path when config.json is writable by others or owned by another user."""
    identity = common_snapshot["identity"]
    path = str(root / "config.json")
    if (identity[2] & 0o022 or identity[3] != os.getuid()) and path not in _weak_warned:
        _weak_warned.add(path)
        print("mcs: local_file_permissions_weak (config.json)", file=sys.stderr)

def _read(root, *, model_owners, jev_model, config_limit, allow_unavailable):
    config_limit = _config_limit(config_limit)
    root = Path(root)
    root_handle = _RootHandle(root)
    root_fd = root_handle.fd
    data_fd = settings_fd = None
    try:
        root_identity = _owned_root_anchor(root_fd)
        try:
            data_fd = _directory(root_fd, "data")
        except FileNotFoundError:
            data_fd = None
        pending_snapshot = None
        if data_fd is not None:
            _, pending_snapshot = _read_file(data_fd, ".provider-settings-pending.json")
            if pending_snapshot is not None:
                raise ValueError("provider_settings_pending")
        common, common_snapshot = _read_common(root_fd, data_fd, config_limit)
        snapshots = {"config": common_snapshot, **{name: None for name in PROVIDERS}}
        providers = {name: {} for name in PROVIDERS}
        if data_fd is not None:
            try:
                settings_fd = _directory(data_fd, "provider_settings", private=True)
            except FileNotFoundError:
                settings_fd = None
        data_identity = _directory_anchor(os.fstat(data_fd)) if data_fd is not None else None
        data_namespace = _provider_namespace(data_fd) if data_fd is not None else None
        settings_identity = _identity(os.fstat(settings_fd)) if settings_fd is not None else None
        mode = "legacy_unverified"
        single = False
        authority_snapshot = None
        configuration_state = None
        if data_fd is not None:
            if _read_file(data_fd, ".provider-settings-pending.json")[1] is not None:
                raise ValueError("provider_settings_pending")
            authority_raw, authority_snapshot = _read_file(data_fd, ".provider-settings-authority.json")
            values, invalid_files = _read_provider_values(settings_fd, snapshots, allow_unavailable=allow_unavailable)
            if authority_raw is None:
                if settings_fd is not None or invalid_files or any(value is not None for value in values.values()) \
                        or _provider_artifact_present(data_fd):
                    raise ValueError("provider_authority_missing")
            else:
                authority, single, values = _checked_authority(authority_raw, common, values, snapshots, invalid_files)
                configuration_state = authority.get("configuration_state")
                mode, providers = _authority_mode(
                    authority, common, values, invalid_files, separate_files=settings_fd is not None, single=single,
                    model_owners=model_owners, jev_model=jev_model, allow_unavailable=allow_unavailable)
            _recheck_provider_files(data_fd, settings_fd, authority_snapshot, snapshots, invalid_files)
        _recheck_directories(root_handle, data_fd, settings_fd, config_limit=config_limit,
                             common_snapshot=common_snapshot, root_identity=root_identity,
                             data_identity=data_identity, data_namespace=data_namespace,
                             settings_identity=settings_identity)
        if not single and "provider_settings" in common:
            raise ValueError("provider_authority_missing" if authority_snapshot is None else "provider_config_ambiguous")
        _warn_weak_config(root, common_snapshot)
        root_handle.check()
        return {"mode": mode, "common": common, "providers": providers,
                **({"layout": "single"} if single else {}),
                **({"configuration_state": configuration_state} if configuration_state is not None else {}),
                "snapshot": {"files": snapshots, "authority": authority_snapshot,
                             "pending": pending_snapshot, "root": root_identity,
                             "data": data_identity, "provider_settings": settings_identity,
                             **({"root_link": root_handle.link} if root_handle.link is not None else {})}}
    finally:
        if settings_fd is not None:
            os.close(settings_fd)
        if data_fd is not None:
            os.close(data_fd)
        root_handle.close()

def committed_pending(root, lock_fd) -> str:
    """Operation of a pending record whose files all reached their "after" state.

    A power loss or SIGKILL after the last file and the authority were
    published, but before the pending record was unlinked, leaves every reader
    held (GA-provider-settings-writer-1). Only that exact state is accepted:
    each file's hash equals pending["after"] and the authority is the committed
    v2 or single-file (v3) record for those files; v3 also needs the stage's
    CHANGE_RECORD for this operation. Anything else raises and stays held for a
    person. Read-only; retire_staged_originals deletes the single format's
    staged originals once the human finalize has committed."""
    import re
    root = Path(root)
    handle = _RootHandle(root)
    data_fd = settings_fd = None
    try:
        _verify_lock(root, lock_fd, root_fd=handle.fd)
        data_fd = _directory(handle.fd, "data")
        raw, _ = _read_file(data_fd, ".provider-settings-pending.json")
        if raw is None:
            raise ValueError("provider_pending_missing")
        pending = _document(raw)
        after = pending.get("after")
        if (pending.get("version") != 1 or not isinstance(after, dict) or set(after) != set(_FILES)
                or not isinstance(pending.get("operation"), str)
                or re.fullmatch(r"[0-9a-f]{32}", pending["operation"]) is None):
            raise ValueError("provider_pending_invalid")
        authority_raw, authority_snapshot = _read_file(data_fd, ".provider-settings-authority.json")
        authority = _document(authority_raw)
        config, config_snapshot = _read_file(handle.fd, "config.json", private=False, limit=ALIAS_CONFIG_MAX_BYTES)
        if config_snapshot is None or config_snapshot["sha256"] != after["config"]:
            raise ValueError("provider_pending_not_committed")
        if authority.get("version") == SINGLE_FILE_AUTHORITY_VERSION:
            common = _document(config)
            providers = common.pop("provider_settings", None)
            if (not isinstance(providers, dict) or providers.keys() != set(PROVIDERS)
                    or common_policy_digest(common) != authority.get("common_policy_sha256")):
                raise ValueError("provider_pending_not_committed")
            try:
                settings_fd = _directory(data_fd, "provider_settings", private=True)
            except FileNotFoundError:
                pass
            for name in PROVIDERS:
                if settings_fd is not None:
                    _must_be_absent(settings_fd, name + ".json")
                if hashlib.sha256(_json_bytes(providers[name])).hexdigest() != after[name]:
                    raise ValueError("provider_pending_not_committed")
        else:
            settings_fd = _directory(data_fd, "provider_settings", private=True)
            for name in PROVIDERS:
                _, snapshot = _read_file(settings_fd, name + ".json")
                if snapshot is None or snapshot["sha256"] != after[name]:
                    raise ValueError("provider_pending_not_committed")
        if (authority.get("version") not in (2, SINGLE_FILE_AUTHORITY_VERSION) or authority.get("state") != "committed"
                or authority.get("files") != {name: after[name] for name in PROVIDERS}):
            raise ValueError("provider_pending_not_committed")
        if (_read_file(data_fd, ".provider-settings-pending.json")[0] != raw
                or _read_file(data_fd, ".provider-settings-authority.json")[1] != authority_snapshot
                or _read_file(handle.fd, "config.json", private=False, limit=ALIAS_CONFIG_MAX_BYTES)[1] != config_snapshot):
            raise ValueError("provider_snapshot_changed")
        handle.check()
        if authority.get("version") == SINGLE_FILE_AUTHORITY_VERSION:
            operation = pending["operation"]
            stage_fd = _directory(data_fd, ".provider-settings-stage-" + operation, private=True)
            try:
                raw_record, _ = _read_file(stage_fd, CHANGE_RECORD, limit=_CHANGE_RECORD_MAX_BYTES)
                if raw_record is None:
                    raise ValueError("provider_pending_not_committed")
                record = _checked_record(_document(raw_record), operation)
                if (record["files"] != {"before": pending.get("before"), "after": after}
                        or record["authority"]["after"] != _authority_state(authority)):
                    raise ValueError("provider_pending_not_committed")
            finally:
                os.close(stage_fd)
        return pending["operation"]
    finally:
        if settings_fd is not None:
            os.close(settings_fd)
        if data_fd is not None:
            os.close(data_fd)
        handle.close()

def change_records(root, limit) -> dict:
    """The change records of the newest ``limit`` saves of a split installation, read without changing anything.

    Only the ``limit`` stage directories with the latest modification times are
    opened; ``more`` says whether older ones exist. A stage directory without a
    record (a save before records existed, a held or later finalized pending
    save) is counted, as is a record that is a link, too large, not private or
    malformed; neither is returned. ``current`` is the authority's state, which
    a record's ``authority.after`` equals when that save produced the current
    settings. The reader takes no lock: while a save is publishing
    (``save_in_progress``) its record can already be written while the authority
    is still the old one (a rollback then removes the record), so a caller must
    not compare the two then."""
    if type(limit) is not int or not 1 <= limit <= CHANGE_RECORDS_MAX:
        raise ValueError("provider_record_limit_invalid")
    root = Path(root)
    if not root.is_absolute():
        raise ValueError("provider_root_invalid")
    handle = _RootHandle(root)
    data_fd = None
    records, unrecorded, rejected = [], 0, 0
    try:
        data_fd = _directory(handle.fd, "data")
        pending = _read_file(data_fd, ".provider-settings-pending.json")[1] is not None
        try:
            authority = _document(_read_file(data_fd, ".provider-settings-authority.json")[0])
            current = _authority_state(authority)
            if not _state_ok(current):
                current = None
        except (ValueError, KeyError, TypeError):
            current = None
        stages = []
        with os.scandir(data_fd) as entries:
            for index, entry in enumerate(entries):
                if index >= 100000:
                    raise ValueError("provider_artifact_scan_limit")
                match = _STAGE_NAME.fullmatch(entry.name)
                if match is None:
                    continue
                try:
                    changed = os.stat(entry.name, dir_fd=data_fd, follow_symlinks=False).st_mtime_ns
                except FileNotFoundError:
                    continue
                stages.append((changed, entry.name, match.group(1)))
        stages.sort(reverse=True)
        for modified, name, operation in stages[:limit]:
            try:
                stage_fd = _directory(data_fd, name, private=True)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                rejected += 1
                continue
            try:
                raw, _ = _read_file(stage_fd, CHANGE_RECORD, limit=_CHANGE_RECORD_MAX_BYTES)
                if raw is None:
                    unrecorded += 1
                else:
                    records.append((modified, _checked_record(_document(raw), operation)))
            except (OSError, ValueError, RecursionError, ArithmeticError):
                rejected += 1
            finally:
                os.close(stage_fd)
        handle.check()
    finally:
        if data_fd is not None:
            os.close(data_fd)
        handle.close()
    # Newest first by the stage's modification time; the save time breaks ties.
    records.sort(key=lambda item: (item[0], item[1]["saved_at"]), reverse=True)
    return {"records": [record for _, record in records], "current": current, "save_in_progress": pending, "more": len(stages) > limit,
            "unrecorded_saves": unrecorded, "rejected_records": rejected}

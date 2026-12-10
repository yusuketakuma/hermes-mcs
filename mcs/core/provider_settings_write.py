"""Atomic provider-settings publication, migration bootstrap and staged-original cleanup."""
from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager, nullcontext
import hashlib
import os
from pathlib import Path
import sys
import uuid

from mcs_util import CONFIG_MAX_BYTES, canonical

from provider_settings_model import CHANGE_RECORD, CLOUD_PROVIDERS, PROVIDERS, SINGLE_FILE_AUTHORITY_VERSION, _CHANGE_RECORD_MAX_BYTES, _FILES, _INDEPENDENT_ROOTS, _authority_state, _change_record, _config_limit, _json_bytes, _source_limits, _split_limits, common_policy_digest, execution_view, require_origin, split_legacy
from provider_settings_files import _RootHandle, _directory, _directory_anchor, _document, _drop_staged_originals, _edit_lock_at, _identity, _must_be_absent, _read_file, _replace, _verify_lock, _write_new
from provider_settings_read import read


@contextmanager
def retire_staged_originals(root, lock_fd, operation):
    """Around a human finalize: on a clean exit (after its receipt committed) delete
    the single format's staged originals whose independent backups verify.

    Entered while the pending record is still live, under the held edit lock. A
    failed finalize keeps the originals; a cleanup failure after the commit only
    leaves them beside their backups, so it is not raised."""
    root = Path(root)
    handle = _RootHandle(root)
    try:
        _verify_lock(root, lock_fd, root_fd=handle.fd)
        data_fd = _directory(handle.fd, "data")
        try:
            pending = _document(_read_file(data_fd, ".provider-settings-pending.json")[0])
            single = _document(_read_file(data_fd, ".provider-settings-authority.json")[0]).get(
                "version") == SINGLE_FILE_AUTHORITY_VERSION
        finally:
            os.close(data_fd)
    finally:
        handle.close()
    if pending.get("operation") != operation:
        raise ValueError("provider_snapshot_changed")
    yield
    if not single:
        return
    try:
        handle = _RootHandle(root)
        try:
            _verify_lock(root, lock_fd, root_fd=handle.fd)
            data_fd = _directory(handle.fd, "data")
            try:
                stage_fd = _directory(data_fd, ".provider-settings-stage-" + operation, private=True)
                try:
                    _drop_staged_originals(data_fd, stage_fd, operation,
                                           {**pending["before"], "authority": pending["authority_before"]}, set())
                finally:
                    os.close(stage_fd)
            finally:
                os.close(data_fd)
        finally:
            handle.close()
    except (OSError, ValueError, TypeError, KeyError):
        pass

def commit(root, expected_snapshot, common, providers, *, selected_provider, model_owners, jev_model=None,
           config_limit=CONFIG_MAX_BYTES, origin="unattributed", command_id=None):
    """Commit after taking the normal config editor lock."""
    return _commit(root, expected_snapshot, common, providers, selected_provider=selected_provider,
                   model_owners=model_owners, jev_model=jev_model, lock_fd=None, config_limit=config_limit,
                   validate=_validate_standard, origin=origin, command_id=command_id)

def commit_locked(root, expected_snapshot, common, providers, *, selected_provider, model_owners,
                  lock_fd, jev_model=None, config_limit=CONFIG_MAX_BYTES, origin="unattributed", command_id=None):
    """Commit using a borrowed editor lock descriptor without closing it."""
    return _commit(root, expected_snapshot, common, providers, selected_provider=selected_provider,
                   model_owners=model_owners, jev_model=jev_model, lock_fd=lock_fd, config_limit=config_limit,
                   validate=_validate_standard, origin=origin, command_id=command_id)

def _validate_standard(config):
    from mcs_config import validate_config
    return validate_config(config)[0]

def _validate_bootstrap(config):
    from mcs_config import CONFIG_RULES, validate_config
    permitted = {f"必須の設定項目がありません: {key}" for key, (required, _) in CONFIG_RULES.items()
                 if required and key not in config}
    return [error for error in validate_config(config)[0] if error not in permitted]

def _bootstrap_common_valid(common):
    from mcs_config import CONFIG_RULES

    # The installer owns the first local-model choice as part of the fresh
    # machine bootstrap; other known settings still mean the machine is not fresh.
    allowed = {"runtime_mode", "recovery_python", "install_args", "local_llm"}
    known = set(CONFIG_RULES) | _INDEPENDENT_ROOTS
    return (isinstance(common, dict) and all(isinstance(key, str) for key in common)
            and not common.keys() & (known - allowed))

def _initial_budgets():
    from cloud_policy import (DEFAULT_DAILY_COST_LIMIT_USD, DEFAULT_MONTHLY_COST_LIMIT_USD,
                              DEFAULT_PROVIDER_DAILY_COST_LIMIT_USD, DEFAULT_PROVIDER_MONTHLY_COST_LIMIT_USD)
    total = {"daily_cost_limit_usd": DEFAULT_DAILY_COST_LIMIT_USD,
             "monthly_cost_limit_usd": DEFAULT_MONTHLY_COST_LIMIT_USD}
    providers = {name: {"budget": {"daily_cost_limit_usd": DEFAULT_PROVIDER_DAILY_COST_LIMIT_USD,
                                  "monthly_cost_limit_usd": DEFAULT_PROVIDER_MONTHLY_COST_LIMIT_USD}}
                 for name in CLOUD_PROVIDERS}
    return total, {**providers, "jev": {}}

def bootstrap_settings_valid(state):
    """Accept the installer's untouched settings, including a migrated older empty bootstrap."""
    common, providers = state["common"], state["providers"]
    if providers == {name: {} for name in PROVIDERS}:
        return _bootstrap_common_valid(common)
    total, initial = _initial_budgets()
    return (state.get("layout") == "single" and providers == initial and common.get("cloud_llm") == total
            and _bootstrap_common_valid({k: v for k, v in common.items() if k != "cloud_llm"}))

def bootstrap_single_locked(root, expected_snapshot, common, *, model_owners, lock_fd, jev_model=None):
    """Create a single settings file for a separately verified fresh installation."""
    return bootstrap_locked(root, expected_snapshot, common, model_owners=model_owners, lock_fd=lock_fd,
                            jev_model=jev_model, single=True)

def consolidate_locked(root, expected_snapshot, *, model_owners, selected_provider, lock_fd, jev_model=None):
    """Move all providers into the installation config using the updater's reviewed snapshot."""
    root = Path(root)
    _verify_lock(root, lock_fd)
    before = read(root, model_owners=model_owners, jev_model=jev_model)
    if before["snapshot"] != expected_snapshot:
        raise ValueError("provider_snapshot_changed")
    if before.get("layout") == "single":
        return before
    common, providers = before["common"], before["providers"]
    if before["mode"] == "legacy_unverified":
        common, providers = split_legacy(common, model_owners, jev_model=jev_model)
    bootstrap = before.get("configuration_state") == "bootstrap"
    return _commit(root, expected_snapshot, common, providers, selected_provider=selected_provider,
                   model_owners=model_owners, jev_model=jev_model, lock_fd=lock_fd, single=True,
                   config_limit=CONFIG_MAX_BYTES, validate=_validate_bootstrap if bootstrap else _validate_standard,
                   configuration_state=before.get("configuration_state"), origin="update_migration")

def bootstrap_locked(root, expected_snapshot, common, *, model_owners, lock_fd, jev_model=None, single=False):
    """Publish the initial provider settings for a separately verified fresh installation.

    The split format publishes empty settings; the single format seeds the
    initial cloud budgets (_initial_budgets)."""
    if not _bootstrap_common_valid(common):
        raise ValueError("provider_bootstrap_invalid")
    common = deepcopy(common)
    root = Path(root)
    _verify_lock(root, lock_fd)
    before = read(root, model_owners=model_owners, jev_model=jev_model)
    if (before["mode"] != "legacy_unverified" or canonical(before["common"]) != canonical(common)
            or before["snapshot"] != expected_snapshot):
        raise ValueError("provider_bootstrap_unverified")
    providers = {name: {} for name in PROVIDERS}
    if single:
        common["cloud_llm"], providers = _initial_budgets()
    return _commit(root, expected_snapshot, common, providers, selected_provider=CLOUD_PROVIDERS[0],
                   model_owners=model_owners, jev_model=jev_model, lock_fd=lock_fd,
                   config_limit=CONFIG_MAX_BYTES, validate=_validate_bootstrap, configuration_state="bootstrap",
                   origin="install_bootstrap", single=single)

def bootstrap_runtime_locked(root, expected_snapshot, changes, *, model_owners, lock_fd, jev_model=None):
    """Edit only runtime choices in an authority-verified unconfigured bootstrap."""
    if not isinstance(changes, dict) or changes.keys() - {"runtime_mode", "recovery_python"}:
        raise ValueError("provider_bootstrap_invalid")
    root = Path(root)
    _verify_lock(root, lock_fd)
    before = read(root, model_owners=model_owners, jev_model=jev_model)
    if (before["mode"] != "split" or before.get("configuration_state") != "bootstrap"
            or not bootstrap_settings_valid(before)):
        raise ValueError("provider_bootstrap_unverified")
    common = deepcopy(before["common"])
    common.update(deepcopy(changes))
    return _commit(root, expected_snapshot, common, before["providers"], selected_provider=CLOUD_PROVIDERS[0],
                   model_owners=model_owners, jev_model=jev_model, lock_fd=lock_fd,
                   config_limit=CONFIG_MAX_BYTES, validate=_validate_bootstrap, configuration_state="bootstrap",
                   require_completed_bootstrap=True, origin="install_runtime")

# Snapshot parts a save requires unchanged; the root is compared by its stable
# directory anchor because the lock file can alter its link count on APFS.
_PROTECTED_SNAPSHOT_KEYS = ("files", "authority", "pending", "data", "provider_settings", "root_link")

def _protected_snapshot_changed(actual, expected):
    """Whether a protected part of ``actual`` differs from the expected snapshot."""
    return (any(actual.get(key) != expected.get(key) for key in _PROTECTED_SNAPSHOT_KEYS)
            or actual["root"][:4] != expected.get("root", ())[:4])

def _bootstrap_markers_absent(data_fd):
    """A completed bootstrap leaves neither the fresh nor the complete marker."""
    for name in (".provider-bootstrap-fresh.json", ".provider-bootstrap-complete.json"):
        _must_be_absent(data_fd, name)

class _SettingsPublication:
    """One save under the held editor lock: capture, stage, publish, and roll back an interrupted save."""

    def __init__(self, root, held_fd, actual, new_bytes, *, single, config_limit, require_completed_bootstrap):
        self.root = root
        self.held_fd = held_fd
        self.actual = actual
        self.new_bytes = new_bytes
        self.single = single
        self.config_limit = config_limit
        self.require_completed_bootstrap = require_completed_bootstrap
        self.data_fd = self.settings_fd = self.stage_fd = None
        # Set while a rollback must restore the originals after an I/O failure or interrupt.
        self.armed = False
        self.root_handle = _RootHandle(root)
        self.root_fd = self.root_handle.fd

    def close(self):
        if self.stage_fd is not None:
            os.close(self.stage_fd)
        if self.settings_fd is not None:
            os.close(self.settings_fd)
        if self.data_fd is not None:
            os.close(self.data_fd)
        self.root_handle.close()

    def _limit(self, key):
        return self.config_limit if key == "config" else CONFIG_MAX_BYTES

    def capture(self):
        """Read the verified original bytes, proving each matches the locked snapshot."""
        actual, root_fd = self.actual, self.root_fd
        self.root_handle.check()
        if (self.root_handle.identity[:4] != actual["root"][:4]
                or self.root_handle.link != actual.get("root_link")):
            raise ValueError("provider_snapshot_changed")
        _verify_lock(self.root, self.held_fd, root_fd=root_fd)
        self.data_fd = _directory(root_fd, "data")
        if actual["data"] is None or _directory_anchor(os.fstat(self.data_fd)) != actual["data"]:
            raise ValueError("provider_snapshot_changed")
        self.root_anchor = _directory_anchor(os.fstat(root_fd))
        self.data_anchor = _directory_anchor(os.fstat(self.data_fd))
        old = self.old = {}
        old["config"], config_snapshot = _read_file(root_fd, "config.json", private=False, limit=self.config_limit)
        if config_snapshot != actual["files"]["config"]:
            raise ValueError("provider_snapshot_changed")
        if actual["provider_settings"] is not None:
            self.settings_fd = _directory(self.data_fd, "provider_settings", private=True)
            if _identity(os.fstat(self.settings_fd)) != actual["provider_settings"]:
                raise ValueError("provider_snapshot_changed")
        for name in PROVIDERS:
            old[name], found = (_read_file(self.settings_fd, name + ".json") if self.settings_fd is not None
                                else (None, None))
            if found != actual["files"][name]:
                raise ValueError("provider_snapshot_changed")
        self.old_authority, self.authority_snapshot = _read_file(self.data_fd, ".provider-settings-authority.json")
        if self.authority_snapshot != actual["authority"]:
            raise ValueError("provider_snapshot_changed")
        if self.require_completed_bootstrap:
            _bootstrap_markers_absent(self.data_fd)

    def plan(self, common, providers, current, *, model_owners, jev_model, origin, command_id):
        """Name the operation and build its pending record and CHANGE_RECORD before any write."""
        actual = self.actual
        self.operation = operation = uuid.uuid4().hex
        self.pending = pending = {
            "version": 1, "operation": operation,
            "before": {name: actual["files"][name]["sha256"] if actual["files"][name] else None for name in _FILES},
            "after": {name: hashlib.sha256(self.new_bytes[name]).hexdigest() for name in _FILES},
            "authority_before": self.authority_snapshot["sha256"] if self.authority_snapshot else None}
        # Built before anything is written, so only the write itself can fail late.
        self.record_raw = _change_record(
            operation, pending,
            (_authority_state(_document(self.old_authority)) if self.old_authority is not None else None,
             {"files": {name: pending["after"][name] for name in PROVIDERS},
              "common_policy_sha256": common_policy_digest(common)}),
            (_source_limits(current, model_owners, jev_model),
             _split_limits(common, providers)), origin, command_id)
        self.stage_name = ".provider-settings-stage-" + operation
        self.pending_snapshot = self.authority_raw = None
        self.created_settings = False
        self.pruned = set()

    def rollback(self, error):
        """Restore the verified pre-commit files after an I/O failure or interrupt under the held lock.

        Any doubt keeps pending for a person.
        """
        # Another party created a name proven absent: hold every artifact as evidence.
        if isinstance(error, FileExistsError):
            return
        root_fd, data_fd, operation, stage_name = self.root_fd, self.data_fd, self.operation, self.stage_name
        try:
            # No receipt means nothing was published yet, or the commit already
            # completed its unlink; never revert a committed state.
            pending_now = _read_file(data_fd, ".provider-settings-pending.json")[1]
            if pending_now is None:
                return
            if self.pending_snapshot is not None and pending_now != self.pending_snapshot:
                raise ValueError("provider_snapshot_changed")
            self.root_handle.check()
            _verify_lock(self.root, self.held_fd, root_fd=root_fd)
            settings_fd, stage_fd = self.settings_fd, self.stage_fd
            if (_directory_anchor(os.stat("data", dir_fd=root_fd, follow_symlinks=False)) != self.data_anchor
                    or any(fd is not None and _directory_anchor(os.stat(name, dir_fd=data_fd, follow_symlinks=False))
                           != _directory_anchor(os.fstat(fd))
                           for fd, name in ((settings_fd, "provider_settings"), (stage_fd, stage_name)))):
                raise ValueError("provider_snapshot_changed")
            single, old, config_limit = self.single, self.old, self.config_limit
            targets = [(root_fd, "config.json", "config", old["config"], self.new_bytes["config"], False, config_limit),
                       *((settings_fd, key + ".json", key, old[key], None if single else self.new_bytes[key], True,
                          CONFIG_MAX_BYTES)
                         for key in PROVIDERS),
                       (data_fd, ".provider-settings-authority.json", "authority", self.old_authority,
                        self.authority_raw, True, CONFIG_MAX_BYTES)]
            if stage_fd is not None:
                with os.scandir(stage_fd) as entries:
                    temporaries = [entry.name for entry in entries if entry.name.startswith("new-")]
                for name in temporaries:
                    os.unlink(name, dir_fd=stage_fd)
            for parent, name, moved_name, before, after, private, limit in reversed(targets):
                if parent is None:
                    continue
                current = _read_file(parent, name, private=private, limit=limit)[0]
                saved = (_read_file(stage_fd, moved_name, private=private, limit=limit)[0]
                         if stage_fd is not None else None)
                if saved is None and current == before:
                    continue
                if saved is None and moved_name in self.pruned:
                    # The original was retired only after its independent backup was verified.
                    saved, _ = _read_file(data_fd, ".provider-settings-backup-" + operation + "-"
                                          + moved_name + ".bin", limit=limit)
                    if saved != before or saved is None:
                        raise ValueError("provider_backup_invalid")
                    _write_new(stage_fd, moved_name, saved, limit=limit)
                if (stage_fd is None or saved != before or after is None and not (single and moved_name in PROVIDERS)
                        or current not in ((None, after) if saved is not None else (after,))):
                    raise ValueError("provider_snapshot_changed")
                if current is not None:
                    discarded = "rollback-" + moved_name
                    os.rename(name, discarded, src_dir_fd=parent, dst_dir_fd=stage_fd)
                    if _read_file(stage_fd, discarded, private=private, limit=limit)[0] != after:
                        raise ValueError("provider_snapshot_changed")
                    os.unlink(discarded, dir_fd=stage_fd)
                if saved is not None:
                    # link never overwrites a late writer's file.
                    os.link(moved_name, name, src_dir_fd=stage_fd, dst_dir_fd=parent, follow_symlinks=False)
                    os.unlink(moved_name, dir_fd=stage_fd)
                os.fsync(stage_fd)
                os.fsync(parent)
            for parent, name, _, before, _, private, limit in targets:
                if parent is not None and _read_file(parent, name, private=private, limit=limit)[0] != before:
                    raise ValueError("provider_snapshot_changed")
            # Backups are this operation's duplicates of the originals verified in place above.
            for name in (*_FILES, "authority"):
                try:
                    os.unlink(".provider-settings-backup-" + operation + "-" + name + ".bin", dir_fd=data_fd)
                except FileNotFoundError:
                    pass
            if stage_fd is not None:
                # This operation's own record; a rolled-back save leaves no trace.
                try:
                    os.unlink(CHANGE_RECORD, dir_fd=stage_fd)
                except FileNotFoundError:
                    pass
            try:
                os.rmdir(stage_name, dir_fd=data_fd)
            except FileNotFoundError:
                pass
            if self.created_settings:
                os.rmdir("provider_settings", dir_fd=data_fd)
            os.fsync(data_fd)
            if (self.pending_snapshot is not None
                    and _read_file(data_fd, ".provider-settings-pending.json")[1] != self.pending_snapshot):
                raise ValueError("provider_snapshot_changed")
            os.unlink(".provider-settings-pending.json", dir_fd=data_fd)
            os.fsync(data_fd)
        except BaseException as failure:
            # Keep pending and the remaining evidence; the caller re-raises the
            # original failure, so leave a person the cause of the following hold.
            print("mcs: 設定の保存に失敗した後、保存前の状態へ戻せませんでした。保存中の記録を残したため、"
                  "以降の処理は保留されます。担当者に確認してください"
                  f"（provider_settings_rollback_failed: {type(failure).__name__}）", file=sys.stderr)

    def stage(self):
        """Write the pending record and verified backups, then create the stage directory."""
        data_fd, operation, actual = self.data_fd, self.operation, self.actual
        self.pending_snapshot = _write_new(data_fd, ".provider-settings-pending.json", _json_bytes(self.pending))
        for name, raw in {**self.old, "authority": self.old_authority}.items():
            if raw is None:
                continue
            backup = _write_new(data_fd, ".provider-settings-backup-" + operation + "-" + name + ".bin", raw,
                                limit=self._limit(name))
            original = self.authority_snapshot if name == "authority" else actual["files"][name]
            if backup["sha256"] != original["sha256"] or backup["identity"][:2] == original["identity"][:2]:
                raise ValueError("provider_backup_invalid")
        if self.settings_fd is None and not self.single:
            os.mkdir("provider_settings", 0o700, dir_fd=data_fd)
            self.created_settings = True
            os.fsync(data_fd)
            self.settings_fd = _directory(data_fd, "provider_settings", private=True)
        os.mkdir(self.stage_name, 0o700, dir_fd=data_fd)
        os.fsync(data_fd)
        self.stage_fd = _directory(data_fd, self.stage_name, private=True)
        self.settings_anchor = _directory_anchor(os.fstat(self.settings_fd)) if self.settings_fd is not None else None
        self.stage_anchor = _directory_anchor(os.fstat(self.stage_fd))
        self.expected = dict(actual["files"])
        self.moved = []

    def _published_keys(self):
        return _FILES if self.settings_fd is not None else ("config",)

    def _location(self, key):
        return (self.root_fd, "config.json") if key == "config" else (self.settings_fd, key + ".json")

    def check(self):
        """Prove the lock, directories, records and every published or moved file are as this save left them."""
        data_fd, settings_fd = self.data_fd, self.settings_fd
        self.root_handle.check()
        _verify_lock(self.root, self.held_fd, root_fd=self.root_fd)
        if self.require_completed_bootstrap:
            _bootstrap_markers_absent(data_fd)
        if (_directory_anchor(os.fstat(self.root_fd)) != self.root_anchor
                or _directory_anchor(os.stat("data", dir_fd=self.root_fd, follow_symlinks=False)) != self.data_anchor
                or settings_fd is not None and _directory_anchor(os.stat(
                    "provider_settings", dir_fd=data_fd, follow_symlinks=False)) != self.settings_anchor
                or _directory_anchor(os.stat(self.stage_name, dir_fd=data_fd, follow_symlinks=False)) != self.stage_anchor
                or _read_file(data_fd, ".provider-settings-pending.json")[1] != self.pending_snapshot
                or _read_file(data_fd, ".provider-settings-authority.json")[1] != self.authority_snapshot):
            raise ValueError("provider_snapshot_changed")
        if settings_fd is None:
            _must_be_absent(data_fd, "provider_settings")
        for key in self._published_keys():
            parent, name = self._location(key)
            if _read_file(parent, name, private=key != "config", limit=self._limit(key))[1] != self.expected[key]:
                raise ValueError("provider_snapshot_changed")
        for moved_name, snapshot, private in self.moved:
            if _read_file(self.stage_fd, moved_name, private=private, limit=self._limit(moved_name))[1] != snapshot:
                raise ValueError("provider_snapshot_changed")

    def publish(self, common, configuration_state):
        """Replace each file, write the change record, replace the authority, then remove pending.

        The record (fixed at plan time) lands before the authority, so a process
        death at any later point leaves a state committed_pending accepts."""
        data_fd, single, pending = self.data_fd, self.single, self.pending
        for key in self._published_keys():
            self.check()
            parent, name = self._location(key)
            content = None if single and key != "config" else self.new_bytes[key]
            self.expected[key] = _replace(parent, name, content, self.stage_fd, self.expected[key], key, self.moved,
                                          key != "config", self._limit(key))
        self.check()
        # Written while pending still holds readers; see _commit for its failures.
        _write_new(self.stage_fd, CHANGE_RECORD, self.record_raw, limit=_CHANGE_RECORD_MAX_BYTES)
        self.check()
        authority = {"version": SINGLE_FILE_AUTHORITY_VERSION if single else 2, "state": "committed",
                     "common_policy_sha256": common_policy_digest(common),
                     "files": {name: pending["after"][name] for name in PROVIDERS}}
        if configuration_state is not None:
            authority["configuration_state"] = configuration_state
        self.authority_raw = _json_bytes(authority)
        self.authority_snapshot = _replace(data_fd, ".provider-settings-authority.json", self.authority_raw,
                                           self.stage_fd, self.authority_snapshot, "authority", self.moved, True,
                                           CONFIG_MAX_BYTES)
        self.check()
        if single:
            _drop_staged_originals(data_fd, self.stage_fd, self.operation,
                                   {**pending["before"], "authority": pending["authority_before"]}, self.pruned)
            self.moved.clear()
            self.check()
        os.unlink(".provider-settings-pending.json", dir_fd=data_fd)
        self.armed = False
        os.fsync(data_fd)

    def confirm(self, final, configuration_state):
        """Accept the read-back only when it shows exactly this save."""
        self.root_handle.check()
        if self.require_completed_bootstrap:
            _bootstrap_markers_absent(self.data_fd)
        actual = self.actual
        if (final["mode"] != "split" or final["snapshot"]["files"] != self.expected
                or (final.get("layout") == "single") != self.single
                or final.get("configuration_state") != configuration_state
                or final["snapshot"].get("root_link") != actual.get("root_link")
                or final["snapshot"]["root"][:4] != actual["root"][:4]):
            raise ValueError("provider_readback_failed")
        return final

def _commit(root, expected_snapshot, common, providers, *, selected_provider, model_owners, jev_model, lock_fd,
            config_limit, validate, configuration_state=None, require_completed_bootstrap=False,
            origin="unattributed", command_id=None, single=False):
    """Commit private settings with durable pending evidence and independent backups.

    Initial migration requires the updater's verified quiescence before new
    services start. Later edits require the verified split snapshot and editor
    lock; pending and readback fence the cooperating readers during publication.

    A rollback after a failure restores the bytes, but rename and link change
    the restored files' ctime, so callers must re-read before retrying; a stale
    snapshot or identity proof is refused as a change.

    The stage's CHANGE_RECORD is written after the files and before the
    authority (the single format then retires the staged originals):
    ``origin``, ``command_id``, the authority states and the operating limits
    before (from the verified old bytes) and after, built before the first
    write. Its exclusive create is handled like the other writes: an OSError or
    interrupt rolls the save back and removes the record with the stage; a
    name that already exists, a read-back mismatch, or a changed snapshot in
    the following check keeps pending and every artifact for a person.
    """
    if configuration_state not in (None, "bootstrap"):
        raise ValueError("provider_configuration_state_invalid")
    require_origin(origin, command_id)
    config_limit = _config_limit(config_limit)
    effective = execution_view(common, providers, selected_provider=selected_provider,
                               model_owners=model_owners, jev_model=jev_model)
    errors = validate(effective)
    if errors:
        raise ValueError("provider_config_invalid")
    new_bytes = {"config": _json_bytes(common, limit=config_limit),
                 **{name: _json_bytes(providers[name]) for name in PROVIDERS}}
    root = Path(root)
    if lock_fd is not None:
        _verify_lock(root, lock_fd)
    before_lock = read(root, model_owners=model_owners, jev_model=jev_model, config_limit=config_limit)["snapshot"]
    if (not isinstance(expected_snapshot, dict)
            or (before_lock != expected_snapshot if lock_fd is None else
                _protected_snapshot_changed(before_lock, expected_snapshot))):
        raise ValueError("provider_snapshot_changed")
    with _edit_lock_at(root, expected_snapshot) if lock_fd is None else nullcontext(lock_fd) as held_fd:
        current = read(root, model_owners=model_owners, jev_model=jev_model, config_limit=config_limit)
        actual = current["snapshot"]
        # The lock file can alter directory link counts on APFS; the stable
        # directory identity and the complete protected snapshots must match.
        if _protected_snapshot_changed(actual, expected_snapshot):
            raise ValueError("provider_snapshot_changed")
        single = single or current.get("layout") == "single"
        if single:
            if "provider_settings" in common:
                raise ValueError("provider_config_ambiguous")
            new_bytes["config"] = _json_bytes({**common, "provider_settings": providers}, limit=config_limit)
        publication = _SettingsPublication(root, held_fd, actual, new_bytes, single=single, config_limit=config_limit,
                                           require_completed_bootstrap=require_completed_bootstrap)
        try:
            publication.capture()
            publication.plan(common, providers, current, model_owners=model_owners, jev_model=jev_model,
                             origin=origin, command_id=command_id)
            publication.armed = True
            publication.stage()
            publication.publish(common, configuration_state)
            final = read(root, model_owners=model_owners, jev_model=jev_model, config_limit=config_limit)
            return publication.confirm(final, configuration_state)
        except (OSError, KeyboardInterrupt) as error:
            if publication.armed:
                publication.rollback(error)
            raise
        finally:
            publication.close()

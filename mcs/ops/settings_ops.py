"""Receipted human approval and deferred publication for operational settings changes."""
from __future__ import annotations

from contextlib import contextmanager
import json
import re

import mcs_util
from mcs_util import canonical, payload_hash, valid_hash, valid_text

CMD = "ops.settings_apply"
MAX_CHANGES_BYTES = 16384
_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)?")
_BLOCKED_EXACT = {"runtime_mode", "install_args", "recovery_python"}
_BLOCKED_PARTS = ("token", "secret", "password", "credential")


def _jsonable(value) -> bool:
    try:
        canonical(value)
    except (TypeError, ValueError, RecursionError):
        return False
    return True


def validate_changes(changes) -> str | None:
    if not isinstance(changes, dict):
        return "bad_settings_changes"
    try:
        raw = canonical(changes)
    except (TypeError, ValueError, RecursionError):
        return "bad_settings_changes"
    if len(raw) > MAX_CHANGES_BYTES:
        return "settings_changes_too_large"
    keys = set(changes)
    for key in keys:
        section = key.split(".", 1)[0]
        if "." in key and section in keys and section in {"semantic", "cloud_llm"}:
            return "settings_key_overlap"
    for key, value in changes.items():
        if not isinstance(key, str) or not _KEY.fullmatch(key):
            return "bad_settings_key"
        lowered = key.lower()
        if lowered in _BLOCKED_EXACT or any(part in lowered for part in _BLOCKED_PARTS):
            return "settings_key_forbidden"
        if not _jsonable(value):
            return "bad_settings_value"
    return None


def validate_operation(req: dict, base: set) -> str | None:
    if req.get("project_id") is not None:
        return "bad_project_id"
    if req.keys() - (set(base) | {"reason", "changes", "local_screen", "expected_config_hash"}):
        return "unknown_field"
    if not valid_text(req.get("reason"), 2000):
        return "bad_reason"
    if not valid_hash(req.get("expected_config_hash")):
        return "bad_expected_config_hash"
    error = validate_changes(req.get("changes"))
    if error:
        return error
    if not req.get("changes") and type(req.get("local_screen")) is not bool:
        return "settings_change_required"
    if "local_screen" in req and type(req["local_screen"]) is not bool:
        return "bad_local_screen"
    return None


def ordered_changes(changes: dict) -> dict:
    """Apply whole sections before their members so replay cannot depend on input order."""
    return {key: changes[key] for key in sorted(changes, key=lambda item: ("." in item, item))}


def edit_copy(cfg: dict, changes: dict) -> dict:
    trial = json.loads(json.dumps(cfg))
    for dotted, value in ordered_changes(changes).items():
        if "." not in dotted:
            if value is None:
                trial.pop(dotted, None)
            else:
                trial[dotted] = value
            continue
        section, key = dotted.split(".", 1)
        block = trial.get(section, {})
        if not isinstance(block, dict):
            raise ValueError("config_section_invalid")
        block = dict(block)
        if value is None:
            block.pop(key, None)
        else:
            block[key] = value
        trial[section] = block
    return trial


def config_hash(cfg: dict) -> str:
    return payload_hash(cfg)


def _publish(before_cfg: dict, after_hash: str, changes: dict, command_id: str) -> None:
    """Save ``changes`` only over the approved base; an already published result is done."""
    import config_edit
    cfg = config_edit.read_strict()
    current_hash = config_hash(cfg)
    if current_hash == after_hash and not ({"cloud_llm.profiles", "cloud_llm.provider_profiles"} & set(changes)):
        return
    if current_hash != config_hash(before_cfg):
        raise ValueError("settings_changed")
    _, errors = config_edit.apply(ordered_changes(changes), expected=cfg, origin="settings", command_id=command_id)
    if errors:
        raise ValueError("settings_config_invalid")


@contextmanager
def _published_after_commit(before_cfg: dict, after_hash: str, changes: dict, command_id: str):
    """Publish only once the receipt has committed; replay can finish an interrupted publish."""
    yield
    _publish(before_cfg, after_hash, changes, command_id)


def validated_view(cfg: dict, changes: dict) -> dict:
    """Build the post-edit validation view, including split provider reselection."""
    trial = edit_copy(cfg, changes)
    if not mcs_util._provider_config_active(mcs_util.CONF_PATH):
        return trial
    import cloud_policy
    import config_edit
    import provider_settings
    import semantic_jev
    root, owners, state, selected, _current = config_edit._split_read()
    common, providers = config_edit._split_changes(
        state, trial, set(changes), selected, owners)
    selection, selection_errors = cloud_policy.resolve_settings(common, str(root))
    if cloud_policy.blocking_errors(selection_errors):
        raise ValueError("settings_invalid")
    selected_after = selection["provider"]
    requested_model = trial.get("cloud_llm", {}).get("model")
    if "cloud_llm.model" in changes and requested_model is not None \
            and provider_settings._owner(requested_model, owners) != selected_after:
        raise ValueError("settings_invalid")
    return provider_settings.execution_view(
        common, providers, selected_provider=selected_after,
        model_owners=owners, jev_model=semantic_jev.JEV_MODEL)


def apply_tx(db, req: dict, filesystem_changes) -> tuple[str | None, dict]:
    """Commit the approval receipt first; the validated config follows the COMMIT."""
    import config_edit
    from mcs_config import validate_config
    if filesystem_changes is None:
        raise RuntimeError("settings_transaction_required")
    try:
        cfg = config_edit.read_strict()
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        return "config_unreadable", {}
    if config_hash(cfg) != req["expected_config_hash"]:
        return "settings_changed", {}
    changes = req["changes"]
    try:
        trial = validated_view(cfg, changes)
    except (ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        return "settings_invalid", {}
    if changes and validate_config(trial)[0]:
        return "settings_invalid", {}
    after_hash = config_hash(trial)
    if changes:
        filesystem_changes.enter_context(
            _published_after_commit(cfg, after_hash, changes, req["command_id"]))
    return None, {
        "cmd": CMD,
        "reason": req["reason"],
        "settings_apply": {
            "changes": changes,
            "keys": sorted(changes),
            "local_screen": req.get("local_screen"),
            "before": config_hash(cfg),
            "after": after_hash,
        },
    }


def _newest(db):
    row = db.execute(
        "SELECT receipt_json FROM command_receipts WHERE outcome='applied' "
        "AND json_extract(receipt_json,'$.cmd')=? ORDER BY rowid DESC LIMIT 1",
        (CMD,)).fetchone()
    return json.loads(row[0]) if row is not None else None


def stored_receipt(command_id: str):
    """Read an already committed settings receipt without taking the writer lock."""
    from contextlib import closing
    import sqlite3
    import locked_command
    from ledger import LedgerReader
    try:
        path = locked_command.ledger_path()
        if not path.is_file():
            return None
        with closing(LedgerReader(str(path))) as reader:
            row = reader.db.execute(
                "SELECT receipt_json FROM command_receipts WHERE command_id=?",
                (command_id,)).fetchone()
    except (OSError, ValueError, RecursionError, sqlite3.Error):
        return None
    return json.loads(row[0]) if row is not None else None


def completed_receipt(receipt, cfg: dict, local_screen) -> bool:
    """Whether ``receipt`` is the applied approval whose exact config result is already present."""
    if not isinstance(receipt, dict) or receipt.get("cmd") != CMD or receipt.get("outcome") != "applied":
        return False
    info = receipt.get("settings_apply")
    return isinstance(info, dict) and info.get("local_screen") == local_screen \
        and valid_hash(info.get("after")) and config_hash(cfg) == info["after"]


def replay_tx(db, receipt: dict, filesystem_changes) -> None:
    """Finish the newest approved config write that did not reach config.json."""
    import config_edit
    if receipt.get("outcome") != "applied" or receipt.get("cmd") != CMD:
        return
    newest = _newest(getattr(db, "db", db))
    if newest != receipt:
        return
    info = receipt.get("settings_apply")
    if not isinstance(info, dict) or validate_changes(info.get("changes")) is not None:
        return
    if not (valid_hash(info.get("before")) and valid_hash(info.get("after"))):
        return
    try:
        cfg = config_edit.read_strict()
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        raise ValueError("config_unreadable") from None
    current = config_hash(cfg)
    if current == info["after"]:
        return
    if current != info["before"]:
        raise ValueError("settings_changed")
    filesystem_changes.enter_context(
        _published_after_commit(cfg, info["after"], info["changes"], receipt["command_id"]))

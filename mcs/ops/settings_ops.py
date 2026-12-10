"""Receipted human approval and deferred publication for operational settings changes."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re

import mcs_util
from mcs_config import DATA_KEYED_OBJECTS
from mcs_util import canonical, payload_hash, valid_hash, valid_text

CMD = "ops.settings_apply"
MAX_CHANGES_BYTES = 16384
REASON_MAX = 200
_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)?")
_BLOCKED_EXACT = {"runtime_mode", "install_args", "recovery_python", "health.heartbeat_url"}
_BLOCKED_PARTS = ("token", "secret", "password", "credential", "api_key")


def _forbidden_key(key) -> bool:
    lowered = str(key).lower()
    return lowered in _BLOCKED_EXACT or any(part in lowered for part in _BLOCKED_PARTS)


# Data-keyed objects as structural paths, so a key that itself contains "." cannot pose as one.
_DATA_KEYED_PATHS = frozenset(tuple(path.split(".")) for path in DATA_KEYED_OBJECTS)


def _forbidden_under(path: tuple, value, keys_are_data: bool = False) -> tuple | None:
    """The path of the first secret or runtime setting key inside ``value``.

    Only the direct keys of a schema data-keyed object (IDs such as LINE WORKS user ids) are data,
    not setting names; anything nested below them, and every list item, is judged as usual.
    """
    if isinstance(value, dict):
        for key, item in value.items():
            child = (*path, str(key))
            if (not keys_are_data
                    and (_forbidden_key(key) or ".".join(child).lower() in _BLOCKED_EXACT)):
                return child
            found = _forbidden_under(child, item, child in _DATA_KEYED_PATHS)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _forbidden_under(path, item)
            if found:
                return found
    return None


def _forbidden_entry(key, value) -> str | None:
    """The dotted path of the first forbidden key in one ``changes`` entry (its key may be dotted)."""
    if _forbidden_key(key):
        return str(key)
    path = tuple(str(key).split("."))
    found = _forbidden_under(path, value, path in _DATA_KEYED_PATHS)
    return ".".join(found) if found else None


def forbidden_setting(changes: dict) -> str | None:
    """The dotted path of the first secret or runtime setting key in ``changes``, if any."""
    return next((found for found in (_forbidden_entry(k, v) for k, v in changes.items()) if found), None)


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
        if _forbidden_entry(key, value):
            return "settings_key_forbidden"
        if not _jsonable(value):
            return "bad_settings_value"
    return None


def validate_operation(req: dict, base: set) -> str | None:
    if req.get("project_id") is not None:
        return "bad_project_id"
    if req.keys() - (set(base) | {"reason", "changes", "local_screen", "expected_config_hash"}):
        return "unknown_field"
    if not valid_text(req.get("reason"), REASON_MAX):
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


def read_current() -> tuple[dict, dict, tuple | None]:
    """Read one consistent persistent settings state and its execution view."""
    import config_edit
    if mcs_util._provider_config_active(mcs_util.CONF_PATH):
        root, owners, state, selected, view = config_edit._split_read()
        persistent = {"mode": "split", "common": state["common"], "providers": state["providers"]}
        return persistent, view, (root, owners, state, selected)
    view = config_edit.read_strict()
    return {"mode": "legacy", "config": view}, view, None


def state_hash(state: dict) -> str:
    return payload_hash(state)


def current_config_hash() -> str:
    state, _view, _meta = read_current()
    return state_hash(state)


def selection_fingerprint(cfg: dict, meta) -> dict:
    """Non-secret provider selection facts that can change outside config.json."""
    import cloud_policy
    root = meta[0] if meta is not None else Path(mcs_util.CONF_PATH).absolute().parent
    try:
        selection, errors, held = cloud_policy.resolve_selection(cfg, str(root))
    except (OSError, ValueError, TypeError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        return {"selection_unverified": True}
    return {
        "provider": selection.get("provider"),
        "mode": selection.get("mode"),
        "model": selection.get("model"),
        "held": held,
        "errors": sorted(str(error) for error in errors),
    }


def approval_hash(state: dict, cfg: dict, meta) -> str:
    """Hash the approval base, including external facts that choose the cloud provider."""
    return payload_hash({"settings": state, "selection": selection_fingerprint(cfg, meta)})


def _publish(before_cfg: dict, after_hash: str, changes: dict, command_id: str,
             model_provider=None) -> None:
    """Save ``changes`` only over the approved base; an already published result is done."""
    import config_edit
    persistent, cfg, meta = read_current()
    if model_provider is not None and (meta is None or meta[3] != model_provider):
        raise ValueError("settings_changed")
    current_hash = state_hash(persistent)
    if current_hash == after_hash:
        return
    if current_hash != state_hash(before_cfg):
        raise ValueError("settings_changed")
    _, errors = config_edit.apply(ordered_changes(changes), expected=cfg, origin="settings", command_id=command_id)
    if errors:
        raise ValueError("settings_config_invalid")
    published, _view, _meta = read_current()
    if state_hash(published) != after_hash:
        raise ValueError("config_save_unverified")


@contextmanager
def _published_after_commit(before_cfg: dict, after_hash: str, changes: dict, command_id: str,
                            model_provider=None):
    """Publish only once the receipt has committed; replay can finish an interrupted publish."""
    yield
    _publish(before_cfg, after_hash, changes, command_id, model_provider)


def validated_state_and_view(cfg: dict, changes: dict, meta) -> tuple[dict, dict]:
    """Build the post-edit persistent state and validation view."""
    trial = edit_copy(cfg, changes)
    if meta is None:
        return {"mode": "legacy", "config": trial}, trial
    import cloud_policy
    import config_edit
    import provider_settings
    import semantic_jev
    root, owners, state, selected = meta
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
    view = provider_settings.execution_view(
        common, providers, selected_provider=selected_after,
        model_owners=owners, jev_model=semantic_jev.JEV_MODEL)
    return {"mode": "split", "common": common, "providers": providers}, view

def apply_tx(db, req: dict, filesystem_changes) -> tuple[str | None, dict]:
    """Commit the approval receipt first; the validated config follows the COMMIT."""
    from mcs_config import validate_config
    if filesystem_changes is None:
        raise RuntimeError("settings_transaction_required")
    try:
        persistent, cfg, meta = read_current()
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        return "config_unreadable", {}
    if approval_hash(persistent, cfg, meta) != req["expected_config_hash"]:
        return "settings_changed", {}
    changes = req["changes"]
    try:
        after_state, trial = validated_state_and_view(cfg, changes, meta)
    except (ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        return "settings_invalid", {}
    if changes and validate_config(trial)[0]:
        return "settings_invalid", {}
    after_hash = state_hash(after_state)
    model_provider = None
    if meta is not None and changes.get("cloud_llm.model", object()) is None \
            and "cloud_llm.model" in changes and not ({"cloud_llm.provider", "cloud_llm.provider_order"} & set(changes)):
        model_provider = meta[3]
    before_card_scope = None
    if meta is None or changes:
        before_notify = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
        after_notify = trial.get("notify") if isinstance(trial.get("notify"), dict) else {}
        transport = after_notify.get("interactive")
        scope = before_notify.get(transport) if isinstance(before_notify.get(transport), dict) else {}
        before_card_scope = {"transport": transport,
                             "profile": scope.get("profile"),
                             "channel_id": scope.get("channel_id")}
    if changes:
        filesystem_changes.enter_context(
            _published_after_commit(persistent, after_hash, changes, req["command_id"], model_provider))
    return None, {
        "cmd": CMD,
        "reason": req["reason"],
        "settings_apply": {
            "changes": changes,
            "keys": sorted(changes),
            "local_screen": req.get("local_screen"),
            "before": state_hash(persistent),
            "after": after_hash,
            "model_unset_provider": model_provider,
            "before_card_scope": before_card_scope,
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
    if not (isinstance(info, dict) and info.get("local_screen") == local_screen and valid_hash(info.get("after"))):
        return False
    try:
        return current_config_hash() == info["after"]
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        return False


def replay_tx(db, receipt: dict, filesystem_changes) -> None:
    """Finish the newest approved config write that did not reach config.json."""
    if receipt.get("outcome") != "applied" or receipt.get("cmd") != CMD:
        return
    info = receipt.get("settings_apply")
    if not isinstance(info, dict) or validate_changes(info.get("changes")) is not None:
        return
    if not (valid_hash(info.get("before")) and valid_hash(info.get("after"))):
        return
    try:
        persistent, cfg, _meta = read_current()
    except (OSError, ValueError, RecursionError, mcs_util.ProviderSettingsUnreadable):
        raise ValueError("config_unreadable") from None
    current = state_hash(persistent)
    if current == info["after"]:
        return
    # A later approval superseded this one; its result is not what config.json holds.
    if current != info["before"] or _newest(getattr(db, "db", db)) != receipt:
        raise ValueError("settings_changed")
    filesystem_changes.enter_context(
        _published_after_commit(persistent, info["after"], info["changes"], receipt["command_id"],
                                   info.get("model_unset_provider")))

"""Provider-specific configuration shapes, validation and change-record documents."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import uuid

from mcs_util import CONFIG_MAX_BYTES, canonical, until_epoch


SINGLE_FILE_AUTHORITY_VERSION = 3

PROVIDERS = ("anthropic", "openai", "jev")

# The cloud providers' files; provider_registry.CLOUD_PROVIDERS lists the same names.
CLOUD_PROVIDERS = PROVIDERS[:2]

# The provider whose profiles the older ``cloud_llm.profiles`` key holds.
LEGACY_PROFILES_PROVIDER = "openai"

_JEV_KEYS = frozenset({"model", "daily_request_budget", "until", "attempt_timeout_seconds",
                       "max_attempts_per_try", "max_questions_per_request"})

_CLOUD_KEYS = frozenset({"model", "budget", "profiles"})

_FILES = ("config", *PROVIDERS)

ALIAS_CONFIG_MAX_BYTES = 8 * 1024 * 1024

_INDEPENDENT_ROOTS = frozenset({"drug_map", "sdc", "install_args"})

def _config_limit(value):
    if type(value) is not int or value not in (CONFIG_MAX_BYTES, ALIAS_CONFIG_MAX_BYTES):
        raise ValueError("provider_config_limit_invalid")
    return value

def common_policy_digest(common):
    """Bind all common roots except those owned by independent writers."""
    if not isinstance(common, dict):
        raise ValueError("provider_config_invalid")
    return hashlib.sha256(canonical({key: value for key, value in common.items()
                                    if key not in _INDEPENDENT_ROOTS})).hexdigest()

def _budget(value):
    fields = {"daily_cost_limit_usd", "monthly_cost_limit_usd"}
    if (not isinstance(value, dict) or set(value) != fields
            or any(type(v) not in (int, float) or not 0 <= v <= 1e15 or not math.isfinite(v)
                   for v in value.values())):
        raise ValueError("provider_budgets_invalid")

# Jev model ids an earlier release fixed. Before a model could be chosen, a
# stored Jev ``model`` could only equal the fixed id, so one of these names the
# code default ``jev_model``, never itself; it is not offered as a choice.
JEV_RETIRED_PINS = frozenset({"jev-1.13.0"})

# A chosen Jev model is one fixed version id; an alias such as "latest" never is (AT-064).
_JEV_MODEL_ID = re.compile(r"jev-(\d{1,4})\.(\d{1,4})\.(\d{1,4})")

def jev_model_version(model) -> tuple[int, int, int] | None:
    """The (major, minor, patch) of a fixed Jev model id, or None for anything else."""
    match = _JEV_MODEL_ID.fullmatch(model) if isinstance(model, str) else None
    return tuple(int(part) for part in match.groups()) if match else None

def effective_jev_model(pin, jev_model) -> str | None:
    """The Jev model a stored ``model`` selects over the code default ``jev_model``, or None when invalid.

    Absent, the default itself or a retired pin selects the default; another
    fixed version id selects that version."""
    if not isinstance(jev_model, str) or pin is not None and not isinstance(pin, str):
        return None
    if pin is None or pin == jev_model or pin in JEV_RETIRED_PINS:
        return jev_model
    return pin if jev_model_version(pin) is not None else None

def jev_model_pin_ok(pin, jev_model) -> bool:
    """Whether a stored Jev ``model`` is valid: the default, a retired pin or a fixed version id."""
    return pin is not None and effective_jev_model(pin, jev_model) is not None

def _jev_values(value, jev_model):
    # Deferred: provider_settings is imported by the upgrade reconciliation
    # launcher, whose reconstructed tree does not put llm/transport on the path.
    from llm_retry import CLOUD_MAX_ATTEMPTS
    if "model" in value and not jev_model_pin_ok(value["model"], jev_model):
        raise ValueError("provider_model_invalid")
    for key, low, high in (("daily_request_budget", 0, 100000), ("max_attempts_per_try", 1, CLOUD_MAX_ATTEMPTS),
                           ("max_questions_per_request", 1, 48)):
        if key in value and (type(value[key]) is not int or not low <= value[key] <= high):
            raise ValueError("provider_config_invalid")
    if "attempt_timeout_seconds" in value:
        number = value["attempt_timeout_seconds"]
        if type(number) not in (int, float) or not 1 <= number <= 60 or not math.isfinite(number):
            raise ValueError("provider_config_invalid")
    if value.get("until") is not None:
        try:
            until_epoch(value["until"])
        except (TypeError, ValueError, OverflowError):
            raise ValueError("provider_config_invalid") from None

def _profiles(value, provider=LEGACY_PROFILES_PROVIDER):
    """Purpose profiles of one provider, from that provider's finite definitions."""
    import provider_registry
    module = provider_registry.provider_module(provider)
    if module is None:
        raise ValueError("provider_profiles_invalid")
    if (not isinstance(value, dict) or value.keys() - module.PROFILE_PURPOSES
            or any(not isinstance(role, str) or not isinstance(profile, str)
                   or profile not in module.PROFILE_DEFINITIONS for role, profile in value.items())):
        raise ValueError("provider_profiles_invalid")

def _owner(model, model_owners):
    if not isinstance(model, str) or not isinstance(model_owners, dict):
        raise ValueError("provider_model_invalid")
    name = model_owners.get(model)
    if name is None:
        # Another configurable model belongs to the provider that owns its default model.
        import provider_registry
        name = next((owner for owner, module in provider_registry.PROVIDER_MODULES.items()
                     if model in module.CONFIG_MODELS and model_owners.get(module.MODEL) == owner), None)
    if name not in CLOUD_PROVIDERS:
        raise ValueError("provider_model_invalid")
    return name

def split_legacy(raw, model_owners, *, jev_model=None):
    """Separate explicit legacy values without adding normalized defaults."""
    if not isinstance(raw, dict):
        raise ValueError("provider_config_invalid")
    common = deepcopy(raw)
    providers = {name: {} for name in PROVIDERS}
    cloud = common.get("cloud_llm")
    if isinstance(cloud, dict):
        if "model" in cloud:
            model = cloud.pop("model")
            providers[_owner(model, model_owners)]["model"] = model
        if "profiles" in cloud:
            profiles = cloud.pop("profiles")
            _profiles(profiles)
            providers[LEGACY_PROFILES_PROVIDER]["profiles"] = deepcopy(profiles)
        if "provider_profiles" in cloud:
            by_provider = cloud.pop("provider_profiles")
            if not isinstance(by_provider, dict) or by_provider.keys() - set(CLOUD_PROVIDERS):
                raise ValueError("provider_profiles_invalid")
            for name, profiles in by_provider.items():
                _profiles(profiles, name)
                if "profiles" in providers[name] and providers[name]["profiles"] != profiles:
                    raise ValueError("provider_config_ambiguous")
                providers[name]["profiles"] = deepcopy(profiles)
        if "provider_budgets" in cloud:
            budgets = cloud["provider_budgets"]
            if not isinstance(budgets, dict) or budgets.keys() - set(CLOUD_PROVIDERS):
                raise ValueError("provider_budgets_invalid")
            if budgets:
                for name, budget in budgets.items():
                    _budget(budget)
                    providers[name]["budget"] = deepcopy(budget)
                del cloud["provider_budgets"]
    semantic = common.get("semantic")
    if isinstance(semantic, dict):
        for key in _JEV_KEYS:
            if key in semantic:
                providers["jev"][key] = semantic.pop(key)
    _jev_values(providers["jev"], jev_model)
    return common, providers

def compose(common, providers, *, selected_provider, model_owners, jev_model=None):
    """Rebuild the legacy-shaped view using an already selected provider."""
    if (not isinstance(common, dict) or not isinstance(providers, dict)
            or set(providers) != set(PROVIDERS) or selected_provider not in CLOUD_PROVIDERS):
        raise ValueError("provider_config_invalid")
    result = deepcopy(common)
    for name in PROVIDERS:
        value = providers[name]
        allowed = _JEV_KEYS if name == "jev" else _CLOUD_KEYS
        if not isinstance(value, dict) or value.keys() - allowed:
            raise ValueError("provider_config_invalid")
        if name != "jev" and "model" in value and _owner(value["model"], model_owners) != name:
            raise ValueError("provider_model_invalid")
        if name != "jev" and "budget" in value:
            _budget(value["budget"])
        if "profiles" in value:
            if name == "jev":
                raise ValueError("provider_profiles_invalid")
            _profiles(value["profiles"], name)
        if name == "jev":
            _jev_values(value, jev_model)
    cloud_values = any(providers[name] for name in CLOUD_PROVIDERS)
    if cloud_values:
        cloud = result.setdefault("cloud_llm", {})
        if (not isinstance(cloud, dict) or "model" in cloud or "profiles" in cloud
                or "provider_profiles" in cloud
                or "provider_budgets" in cloud and cloud["provider_budgets"] != {}):
            raise ValueError("provider_config_ambiguous")
        model = providers[selected_provider].get("model")
        if model is not None:
            cloud["model"] = model
        if "profiles" in providers[selected_provider]:
            # "profiles" keeps its older meaning; other providers' purpose profiles are opt-in.
            profiles = deepcopy(providers[selected_provider]["profiles"])
            if selected_provider == LEGACY_PROFILES_PROVIDER:
                cloud["profiles"] = profiles
            else:
                cloud["provider_profiles"] = {selected_provider: profiles}
        budgets = {name: deepcopy(providers[name]["budget"]) for name in CLOUD_PROVIDERS
                   if "budget" in providers[name]}
        if budgets:
            cloud["provider_budgets"] = budgets
    semantic = result.get("semantic")
    if isinstance(semantic, dict) and semantic.keys() & _JEV_KEYS:
        raise ValueError("provider_config_ambiguous")
    if providers["jev"]:
        semantic = result.setdefault("semantic", {})
        if not isinstance(semantic, dict):
            raise ValueError("provider_config_ambiguous")
        semantic.update(deepcopy(providers["jev"]))
    return result

def execution_view(common, providers, *, selected_provider, model_owners, jev_model=None):
    """Build the validation and runtime view for the selected provider."""
    result = compose(common, providers, selected_provider=selected_provider,
                     model_owners=model_owners, jev_model=jev_model)
    cloud = result.get("cloud_llm")
    if not isinstance(cloud, dict) or cloud.get("provider", "auto") != "auto" or "model" not in cloud:
        return result
    order = cloud.get("provider_order", list(CLOUD_PROVIDERS))
    if (not isinstance(order, list) or not order
            or any(not isinstance(name, str) or name not in CLOUD_PROVIDERS for name in order)
            or len(set(order)) != len(order)):
        return result
    if selected_provider in order and selected_provider != order[0]:
        if _owner(cloud["model"], model_owners) != selected_provider:
            raise ValueError("provider_model_invalid")
        # Preserve an explicit model belonging to the selected provider.
    return result

def _json_bytes(value, *, limit=CONFIG_MAX_BYTES):
    raw = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    if len(raw) > limit:
        raise ValueError("provider_file_too_large")
    return raw

# Each save of a split installation leaves CHANGE_RECORD in its own stage
# directory: which entry point saved and how the operating limits changed. The
# record holds only fixed codes, hashes, times and numbers, never settings text.
SETTINGS_ORIGINS = frozenset({
    "unattributed", "cloud_llm_budget", "cloud_llm_providers", "provider_dialog", "settings",
    "remote_access", "jev_model", "setup_init", "setup_slack_channels", "setup_fact_source",
    "setup_features", "setup_browser", "update_migration", "install_bootstrap", "install_runtime"})

CHANGE_RECORD = "change.json"

CHANGE_RECORDS_MAX = 1000

_CHANGE_RECORD_MAX_BYTES = 64 * 1024

_CHANGE_RECORD_KEYS = frozenset({"version", "operation", "saved_at", "origin", "command_id",
                                 "files", "authority", "limits", "changed"})

_STAGE_NAME = re.compile(r"\.provider-settings-stage-([0-9a-f]{32})")

_SAVED_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}\+00:00")

_SHA256 = re.compile(r"[0-9a-f]{64}")

_BUDGET_FIELDS = ("daily_cost_limit_usd", "monthly_cost_limit_usd")

_JEV_LIMITS = ("daily_request_budget", "until")

# Larger integers are not limits any validator accepts, and floats lose them.
_LIMIT_INT_MAX = 2 ** 53

# "absent" falls back to the code default; an explicit null means no limit.
ABSENT, INVALID = "absent", "invalid"

_MISSING, _MALFORMED = object(), object()

def require_origin(origin, command_id=None):
    """Refuse an entry point code outside SETTINGS_ORIGINS or a command id that is not a canonical UUID."""
    try:
        valid_command = command_id is None or isinstance(command_id, str) and str(uuid.UUID(command_id)) == command_id
    except ValueError:
        valid_command = False
    if type(origin) is not str or origin not in SETTINGS_ORIGINS or not valid_command:
        raise ValueError("provider_settings_origin_invalid")

def _cloud_limit_keys():
    # Imported on use: the run-window and spending keys belong to semantic_runtime,
    # whose import reads and creates nothing, so a fresh install can load it too.
    from semantic_runtime import CLOUD_OPERATING_LIMITS
    return tuple(key for key in CLOUD_OPERATING_LIMITS if key != "provider_budgets")

def _member(section, key):
    if section is _MISSING:
        return _MISSING
    return section.get(key, _MISSING) if isinstance(section, dict) else _MALFORMED

def _number(value):
    return (type(value) is int and -_LIMIT_INT_MAX <= value <= _LIMIT_INT_MAX
            or type(value) is float and math.isfinite(value))

def _limit_value(value):
    if value is _MISSING:
        return ABSENT
    if value is None or _number(value):
        return value
    if isinstance(value, str):
        # An end time until_epoch accepts is kept in its canonical ISO form, never as typed:
        # the record carries no settings text, and every accepted separator stays comparable.
        try:
            until_epoch(value)
            # The same Z rule as until_epoch: updater helpers on Python 3.10 reject Z.
            return datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value).isoformat()
        except (TypeError, ValueError, OverflowError):
            return INVALID
    return INVALID

def _limits(cloud, budgets, jev):
    result = {"cloud_llm." + key: _limit_value(_member(cloud, key)) for key in _cloud_limit_keys()}
    for name in CLOUD_PROVIDERS:
        budget = _member(budgets, name)
        for field in _BUDGET_FIELDS:
            result[f"cloud_llm.provider_budgets.{name}.{field}"] = _limit_value(_member(budget, field))
    for key in _JEV_LIMITS:
        result["semantic." + key] = _limit_value(_member(jev, key))
    return result

def _split_limits(common, providers):
    return _limits(common.get("cloud_llm", _MISSING),
                   {name: providers[name]["budget"] for name in CLOUD_PROVIDERS if "budget" in providers[name]},
                   providers["jev"])

def view_limits(view):
    """Operating limits of a legacy-shaped settings view, keyed as in change records."""
    if not isinstance(view, dict):
        raise ValueError("provider_config_invalid")
    cloud = view.get("cloud_llm", _MISSING)
    return _limits(cloud, _member(cloud, "provider_budgets"), view.get("semantic", _MISSING))

def _source_limits(current, model_owners, jev_model):
    common, providers = current["common"], current["providers"]
    if current["mode"] == "legacy_unverified":
        common, providers = split_legacy(common, model_owners, jev_model=jev_model)
    return _split_limits(common, providers)

def _authority_state(authority):
    """The provider hashes and common-policy digest an authority binds, which chain the records."""
    return {"files": {name: authority["files"][name] for name in PROVIDERS},
            "common_policy_sha256": authority["common_policy_sha256"]}

def _change_record(operation, pending, authority, limits, origin, command_id):
    before, after = limits
    return _json_bytes({
        "version": 1, "operation": operation,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "origin": origin, "command_id": command_id,
        "files": {"before": dict(pending["before"]), "after": dict(pending["after"])},
        "authority": {"before": authority[0], "after": authority[1]},
        "limits": {"before": before, "after": after},
        "changed": sorted(key for key in after if before.get(key, ABSENT) != after[key])},
        limit=_CHANGE_RECORD_MAX_BYTES)

def _stored_limit_ok(value):
    return value is None or _number(value) or isinstance(value, str) and (
        value in (ABSENT, INVALID) or _limit_value(value) == value)

def _hashes_ok(side, keys):
    return (isinstance(side, dict) and side.keys() == set(keys)
            and all(value is None or isinstance(value, str) and _SHA256.fullmatch(value) is not None
                    for value in side.values()))

def _state_ok(state):
    return (isinstance(state, dict) and state.keys() == {"files", "common_policy_sha256"}
            and _hashes_ok(state["files"], PROVIDERS) and None not in state["files"].values()
            and isinstance(state["common_policy_sha256"], str)
            and _SHA256.fullmatch(state["common_policy_sha256"]) is not None)

def _checked_record(record, operation):
    files, authority, limits = record.get("files"), record.get("authority"), record.get("limits")
    if (record.keys() != _CHANGE_RECORD_KEYS or type(record["version"]) is not int or record["version"] != 1
            or record["operation"] != operation or not isinstance(record["saved_at"], str)
            or _SAVED_AT.fullmatch(record["saved_at"]) is None
            or not isinstance(files, dict) or files.keys() != {"before", "after"}
            or not all(_hashes_ok(side, _FILES) for side in files.values())
            or not isinstance(authority, dict) or authority.keys() != {"before", "after"}
            or not _state_ok(authority["after"])
            or authority["before"] is not None and not _state_ok(authority["before"])
            or not isinstance(limits, dict) or limits.keys() != {"before", "after"}
            or any(not isinstance(side, dict) or any(not isinstance(key, str) or not _stored_limit_ok(value)
                                                     for key, value in side.items()) for side in limits.values())
            or limits["before"].keys() != limits["after"].keys()
            or record["changed"] != sorted(key for key in limits["after"]
                                           if limits["before"][key] != limits["after"][key])):
        raise ValueError("provider_record_invalid")
    require_origin(record["origin"], record["command_id"])
    return record

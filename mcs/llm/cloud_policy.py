"""Validate cloud scope and reserve bounded provider costs on the ledger owner thread."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import math
import os
import time
from collections.abc import Mapping
from types import MappingProxyType
import uuid

import anthropic_client
from anthropic_client import AnthropicError, MODEL
from anthropic_client import MAX_TOKENS as MAX_TOKENS, validate_usage as validate_usage
import openai_client  # noqa: F401  existing callers read cloud_policy.openai_client
import provider_registry

from cloud_usage_accounting import (
    PRICE_VERSION as PRICE_VERSION,
    PRICE_CHECKED_ON as PRICE_CHECKED_ON,
    PRICE_VALID_UNTIL as PRICE_VALID_UNTIL,
    PRICE_SOURCES as PRICE_SOURCES,
    INPUT_RESERVATION_BOUND as INPUT_RESERVATION_BOUND,
    INPUT_RESERVATION_MARGIN as INPUT_RESERVATION_MARGIN,
    PRICES as PRICES,
    LONG_INPUT_THRESHOLD as LONG_INPUT_THRESHOLD,
    JST as JST,
    KINDS as KINDS,
    ROUTES as ROUTES,
    OPENAI_PRICE_VERSION as OPENAI_PRICE_VERSION,
    OPENAI_PRICE_CHECKED_ON as OPENAI_PRICE_CHECKED_ON,
    OPENAI_PRICE_VALID_UNTIL as OPENAI_PRICE_VALID_UNTIL,
    OPENAI_PRICE_SOURCES as OPENAI_PRICE_SOURCES,
    PROVIDERS as PROVIDERS,
    PRICE_DEFINITIONS as PRICE_DEFINITIONS,
    model_provider as model_provider,
    _CURRENT_PRICE as _CURRENT_PRICE,
    _price_definition as _price_definition,
    _BINDING_KEYS as _BINDING_KEYS,
    _decimal as _decimal,
    pricing_valid as pricing_valid,
    current_price_version as current_price_version,
    price_info as price_info,
    _texts as _texts,
    input_bound as input_bound,
    _reservation_cost as _reservation_cost,
    max_cost as max_cost,
    usage_cost as usage_cost,
    _unbilled as _unbilled,
    _periods as _periods,
    CARRYOVER_KIND as CARRYOVER_KIND,
    carryover_entries as carryover_entries,
    carryover_marker as carryover_marker,
    _loads as _loads,
    _accounting_meta as _accounting_meta,
    _accounting_snapshot as _accounting_snapshot,
    _validate_accounting_timestamps as _validate_accounting_timestamps,
    _binding as _binding,
    _receipt_binding as _receipt_binding,
    _reserve_valid as _reserve_valid,
    PROFILE_MAX_TOKENS as PROFILE_MAX_TOKENS,
    PURPOSE_MAX_TOKENS as PURPOSE_MAX_TOKENS,
    profile_contract_valid as profile_contract_valid,
    _stored_reservation as _stored_reservation,
    _matching_rows_many as _matching_rows_many,
    _matching_rows as _matching_rows,
    _matching_bound_rows as _matching_bound_rows,
    reservation_evidence as reservation_evidence,
    _receipt_meta as _receipt_meta,
    _reservation_evidence as _reservation_evidence,
    reservation_evidence_batch as reservation_evidence_batch,
    _reservation_evidence_batch_snapshot as _reservation_evidence_batch_snapshot,
    _is_openai_model as _is_openai_model,
    _confirmed_openai_quota as _confirmed_openai_quota,
    _confirmed_openai_rate_diagnostic as _confirmed_openai_rate_diagnostic,
    _is_anthropic_model as _is_anthropic_model,
    _confirmed_anthropic_spend_limit as _confirmed_anthropic_spend_limit,
    _confirmed_anthropic_usage_limit as _confirmed_anthropic_usage_limit,
    _confirmed_anthropic_payment as _confirmed_anthropic_payment,
    result_evidence_error as result_evidence_error,
    _settled as _settled,
)
from cloud_history_scope import (
    capture_history_tx as capture_history_tx,
    _history_sources as _history_sources,
    _history_document as _history_document,
    _history_scope as _history_scope,
    history_target_ready as history_target_ready,
    history_thread_ready as history_thread_ready,
    history_thread_allowed as history_thread_allowed,
    _history_thread_allowed as _history_thread_allowed,
    history_thread_snapshot as history_thread_snapshot,
    history_scope_target_sql as history_scope_target_sql,
    history_selection_check as history_selection_check,
)
from mcs_util import (private_env_problem, private_env_value, payload_hash, strict_json,
                      until_epoch)
from cloud_circuit import ACCOUNT_STOPS
from cloud_send_admission import PROVIDER_FAILOVER
import cloud_request_guard
import cloud_usage_record
import cloud_usage_tally

# Compatibility aliases: immutable versioned definitions live with providers.
# Conservative bound covering decimal/binary interpretations of the public 1M label.
# This is a reservation bound, not an advertised accepted input capacity.
# A byte-pair token never covers less than one UTF-8 byte, so a request's text
# bytes plus the framing tokens bound its billable input; a reservation at the
# 1M ceiling would hold ~$0.53 per attempt against a daily/monthly cap.
DEFAULT_DAILY_COST_LIMIT_USD = 40
DEFAULT_MONTHLY_COST_LIMIT_USD = 360
DEFAULT_PROVIDER_DAILY_COST_LIMIT_USD = 20
DEFAULT_PROVIDER_MONTHLY_COST_LIMIT_USD = 180


def cloud_config(cfg, *, key_present=False, require_cost_limit=True):
    """Normalize the optional cloud block, failing closed on every config error."""
    out = {"mode": "off", "routes": list(ROUTES), "project_ids": [],
           "exclude_project_ids": [], "model": MODEL, "daily_request_budget": None,
           "provider": "auto", "provider_order": list(provider_registry.CLOUD_PROVIDERS), "provider_budgets": {},
           "max_concurrency": 4, "daily_cost_limit_usd": DEFAULT_DAILY_COST_LIMIT_USD,
           "monthly_cost_limit_usd": DEFAULT_MONTHLY_COST_LIMIT_USD,
           "usd_jpy": None, "until": None,
           "window_start": None, "window_budget_usd": None, "reextract_backlog_until": None,
           "semantic_backlog_until": None}
    errors = []
    # an absent block means "unset"; an explicit null is a config error, not an omission
    block = cfg.get("cloud_llm", {}) if isinstance(cfg, dict) else {}
    if not isinstance(block, dict):
        return out, ["config: cloud_llm_not_object"]
    if block.keys() - out.keys() - {"profiles", "provider_profiles"}:
        errors.append("config: cloud_llm_unknown_field")
    mode = block.get("mode", "on" if key_present is True else "off")
    if mode not in ("off", "dry_run", "shadow", "on"):
        errors.append("config: cloud_llm_mode_invalid")
    else:
        out["mode"] = mode
    if key_present is True and "mode" not in block and "project_ids" not in block:
        out["project_ids"] = None
    if "mode" in block and mode != "off" and "project_ids" not in block:
        errors.append("config: cloud_llm_project_scope_required")
    from mcs_config import project_scope
    for key in ("project_ids", "exclude_project_ids"):
        if key not in block:
            continue
        try:
            out[key] = project_scope(block[key])
            if key == "exclude_project_ids" and out[key] is None:
                raise ValueError
        except ValueError:
            errors.append(f"config: cloud_llm_{key}_invalid")
            out[key] = []
    provider = block.get("provider", "auto")
    if provider not in (*PROVIDERS, "auto"):
        errors.append("config: cloud_llm_provider_invalid")
        provider = provider_registry.DEFAULT_PROVIDER
    else:
        out["provider"] = provider
    order = block.get("provider_order", out["provider_order"])
    if (not isinstance(order, list) or not order or len(order) != len(set(str(v) for v in order))
            or any(not isinstance(v, str) or v not in PROVIDERS for v in order)):
        errors.append("config: cloud_llm_provider_order_invalid")
    else:
        out["provider_order"] = list(order)
    out["model"] = PROVIDERS.get(provider, PROVIDERS[out["provider_order"][0]])
    if "model" in block:
        candidate = block["model"]
        allowed = {model for module in provider_registry.PROVIDER_MODULES.values() for model in module.CONFIG_MODELS}
        try:
            owner = _price_definition(candidate)["provider"] if candidate in allowed else None
        except (AnthropicError, TypeError):
            owner = None
        if owner is None or provider != "auto" and owner != provider or provider == "auto" and owner not in out["provider_order"]:
            errors.append("config: cloud_llm_model_invalid")
        else:
            out["model"] = candidate
    legacy = provider_registry.LEGACY_PROFILES_PROVIDER
    if "profiles" in block:
        profiles = block["profiles"]
        if (not _profile_map_valid(provider_registry.PROVIDER_MODULES[legacy], profiles)
                or provider not in (legacy, "auto")):
            errors.append("config: cloud_llm_profiles_invalid")
        else:
            out["profiles"] = dict(profiles)
    if "provider_profiles" in block:
        value = block["provider_profiles"]
        if (not isinstance(value, dict) or value.keys() - provider_registry.PROVIDER_MODULES.keys()
                or any(not _profile_map_valid(provider_registry.PROVIDER_MODULES[name], mapping)
                       for name, mapping in value.items())
                or legacy in value and "profiles" in block and value[legacy] != block["profiles"]):
            # The older "profiles" may repeat its provider's provider_profiles entry, never contradict it.
            errors.append("config: cloud_llm_profiles_invalid")
        else:
            out["provider_profiles"] = {name: dict(mapping) for name, mapping in value.items()}
    routes = block.get("routes", list(ROUTES))
    if (not isinstance(routes, list)
            or any(not isinstance(r, str) or r not in ROUTES for r in routes)):
        errors.append("config: cloud_llm_routes_invalid")
    else:
        out["routes"] = sorted(set(routes))
    for key, low, high in (("daily_request_budget", 0, 100000), ("max_concurrency", 1, 32)):
        value = block.get(key, out[key])
        if key == "daily_request_budget" and value is None:
            continue
        if type(value) is not int or not low <= value <= high:
            errors.append(f"config: cloud_llm_{key}_invalid")
        else:
            out[key] = value
    for key in ("daily_cost_limit_usd", "monthly_cost_limit_usd", "usd_jpy"):
        value = block.get(key, out[key])
        if value is None:
            # Explicit null removes this cap; an omitted key follows the default.
            out[key] = None
            continue
        try:
            if type(value) not in (int, float) or (key == "usd_jpy" and value <= 0):
                raise ValueError
            _decimal(value)
            out[key] = value
        except (ValueError, OverflowError):
            errors.append(f"config: cloud_llm_{key}_invalid")
    if block.get("until") is not None:
        try:
            until_epoch(block["until"])
            out["until"] = block["until"]
        except (ValueError, OverflowError):
            errors.append("config: cloud_llm_until_invalid")
    # A period budget caps all spending from window_start, across days and months.
    if block.get("window_start") is not None or block.get("window_budget_usd") is not None:
        start, amount = block.get("window_start"), block.get("window_budget_usd")
        try:
            if type(amount) not in (int, float) or amount < 0:
                raise ValueError
            _decimal(amount)
            begin = until_epoch(start)
            if out["until"] is not None and until_epoch(out["until"]) <= begin:
                raise ValueError
            out["window_start"], out["window_budget_usd"] = start, amount
        except (ValueError, OverflowError):
            errors.append("config: cloud_llm_window_invalid")
    # A retained period remains binding; removing it requires daily/monthly caps.
    for route in ("reextract", "semantic"):
        key = route + "_backlog_until"
        if block.get(key) is None:
            continue
        try:
            until_epoch(block[key])
            out[key] = block[key]
        except (ValueError, OverflowError):
            errors.append(f"config: cloud_llm_{route}_backlog_invalid")
    # A key alone may enable sending, but never without a spending cap.
    budgets = block.get("provider_budgets", {})
    cap_keys = ("daily_cost_limit_usd", "monthly_cost_limit_usd")
    try:
        if not isinstance(budgets, dict) or budgets.keys() - PROVIDERS.keys():
            raise ValueError
        for name, caps in budgets.items():
            if not isinstance(caps, dict) or set(caps) != set(cap_keys):
                raise ValueError
            if any(type(caps[k]) not in (int, float) for k in cap_keys):
                raise ValueError
            for k in cap_keys:
                _decimal(caps[k])
        for key in cap_keys:
            if out[key] is not None and sum((_decimal(v[key]) for v in budgets.values()), Decimal(0)) > _decimal(out[key]):
                raise ValueError
        out["provider_budgets"] = {name: dict(caps) for name, caps in budgets.items()}
    except (ValueError, OverflowError):
        errors.append("config: cloud_llm_provider_budgets_invalid")
    for route in ("reextract", "semantic"):
        key = route + "_backlog_until"
        if out[key] is not None and out["window_budget_usd"] is None and not _backlog_caps_configured(out):
            errors.append(f"config: cloud_llm_{route}_backlog_invalid")
            out[key] = None
    if (require_cost_limit and key_present is True and "mode" not in block and out["project_ids"] != []
            and out["daily_cost_limit_usd"] is None and out["monthly_cost_limit_usd"] is None
            and out["window_budget_usd"] is None):
        errors.append(COST_LIMIT_REQUIRED)
    if errors:
        out["mode"] = "off"
    return out, errors


COST_LIMIT_REQUIRED = "config: cloud_llm_cost_limit_required"


def blocking_errors(errors):
    """Config errors other than the missing spending cap, which only keeps sending off."""
    return [error for error in errors if error != COST_LIMIT_REQUIRED]


# A period budget sums cloud_usage rows since window_start, and maintenance prunes
# them after CLOUD_USAGE_KEEP_S (62 days); one day short of that keeps every counted row.
WINDOW_HISTORY_S = 61 * 86400


def setting_block_reason(settings, *, now=None):
    """A stop decided by normalized settings alone: outside the configured run window,
    or a period older than the usage history its budget is counted from."""
    now = time.time() if now is None else now
    until, start = settings.get("until"), settings.get("window_start")
    if until is not None and now >= until_epoch(until):
        return "expired"
    if start is not None and now < until_epoch(start):
        return "not_started"
    if (start is not None and settings.get("window_budget_usd") is not None
            and now - until_epoch(start) > WINDOW_HISTORY_S):
        return "window_history_unverified"
    return None


def _cfg(cfg):
    return cloud_config(cfg)[0] if "cloud_llm" in cfg else cloud_config({"cloud_llm": cfg})[0]


def config_generation(cfg):
    return payload_hash(_cfg(cfg))


def scope_generation(cfg, pin=None):
    """The settings that decide whether a unit may use the cloud at all; caps,
    rate and currency changes must not discard an in-flight paid result.

    A unit pinned to a contract (:func:`route_contract`) carries that contract
    in place of the provider choice (provider, provider_order, default model),
    so reordering providers never changes its scope or its saved answers' binding."""
    c = _cfg(cfg)
    if pin is None:
        return payload_hash({k: c[k] for k in ("mode", "routes", "project_ids", "exclude_project_ids", "model", "provider", "provider_order")})
    return payload_hash({**{k: c[k] for k in ("mode", "routes", "project_ids", "exclude_project_ids")},
                         "contract": {name: dict(contract) for name, contract in pin.items()}})


# The original contract's output limit, used when a selection carries none.
ORIGINAL_MAX_TOKENS = 1600


def selection_max_tokens(selection):
    """Return the selection's output limit, or the original contract's when it has none."""
    return selection["max_tokens"] if selection["max_tokens"] is not None else ORIGINAL_MAX_TOKENS


def api_key(root=None):
    """Read only this MCS installation's dotenv, never process or Hermes keys."""
    return private_env_value(anthropic_client.KEY_ENV, root)


def provider_key(provider, root=None):
    module = provider_registry.provider_module(provider)
    if module is None:
        return None
    # api_key stays the default provider's reader; existing callers and tests replace it.
    return api_key(root) if provider == provider_registry.DEFAULT_PROVIDER else private_env_value(module.KEY_ENV, root)


def resolve_settings(cfg, root=None, *, available_providers=None):
    """Choose a configured provider by key availability and facility approval; never retry a paid unit elsewhere."""
    return resolve_selection(cfg, root, available_providers=available_providers)[:2]


def resolve_selection(cfg, root=None, *, available_providers=None, pinned=None):
    """:func:`select_settings` on this installation's keys and review record."""
    if available_providers is not None and (
            type(available_providers) is not tuple
            or any(type(name) is not str or name not in PROVIDERS for name in available_providers)
            or len(set(available_providers)) != len(available_providers)):
        raise ValueError("cloud_provider_observation_invalid")
    def key_present(name):
        return (bool(provider_key(name, root)) if available_providers is None
                else name in available_providers)
    import external_transfer
    return select_settings(cfg, key_present, lambda: external_transfer.status(root), pinned=pinned)


def select_settings(cfg, key_present, transfer_status, *, pinned=None):
    """Pick the provider and mode from a key-presence check and the facility review.

    Returns ``(settings, errors, held)``. ``key_present(name)`` may read a key
    file; it is asked at most once per provider. ``transfer_status()`` returns
    :func:`external_transfer.status` and is read only when the cloud could be
    on. While a review record exists, a provider the facility has not
    approved never sends, whether the mode is omitted or explicit: its mode
    resolves to ``off`` and ``held`` names it. ``auto`` prefers the first
    provider in ``provider_order`` with both a key and approval and otherwise
    keeps the key-only pick. Without a record (installations from before the
    review) the review allows every provider, so nothing changes there; an
    explicit ``off`` always stays off. A changed review can therefore change
    the auto provider and the scope generation. ``pinned`` judges that
    provider in place of the configured or automatic choice
    (:func:`resolve_contract` decides whether the configuration offers it)."""
    import external_transfer
    c, errors = cloud_config(cfg)
    block = cfg.get("cloud_llm") if isinstance(cfg, dict) else None
    explicit = isinstance(block, dict) and "mode" in block
    seen, review = {}, []

    def keyed(name):
        if name not in seen:
            seen[name] = bool(key_present(name))
        return seen[name]

    def allowed(name):
        if not review:
            review.append(transfer_status())
        return external_transfer.service_allowed(review[0], name)
    automatic = not explicit and not errors
    wanted = automatic or explicit and c["mode"] != "off"
    provider = c["provider"] if pinned is None else pinned
    if provider == "auto":
        order = c["provider_order"]
        provider = None
        if wanted:
            provider = next((name for name in order if keyed(name) and allowed(name)), None)
        if provider is None:
            provider = next((name for name in order if keyed(name)), order[0])
    held = None
    if automatic:
        on = keyed(provider) and allowed(provider)
        c, errors = cloud_config(cfg, key_present=on)
        held = provider if keyed(provider) and not on else None
    elif wanted and not allowed(provider):
        c["mode"], held = "off", provider
    c["provider"] = provider
    if isinstance(block, dict) and "model" in block:
        try:
            if _price_definition(c["model"])["provider"] != provider:
                errors.append("config: cloud_llm_model_invalid")
        except AnthropicError:
            errors.append("config: cloud_llm_model_invalid")
    else:
        c["model"] = PROVIDERS[provider]
    return c, errors, held


def _profile_map_valid(module, mapping):
    return (isinstance(mapping, dict) and not mapping.keys() - module.PROFILE_PURPOSES
            and all(isinstance(role, str) and isinstance(value, str) and value in module.PROFILE_DEFINITIONS
                    for role, value in mapping.items()))


def selected_key(root=None, cfg=None):
    if cfg is None:
        from mcs_util import load_config
        cfg = load_config()
    settings, _ = resolve_settings(cfg, root)
    return provider_key(settings["provider"], root)


def selected_key_problem(root, cfg):
    """None when the selected provider's key is usable, else the fixed reason it is not."""
    settings, _ = resolve_settings(cfg, root)
    return private_env_problem(provider_registry.PROVIDER_MODULES[settings["provider"]].KEY_ENV, root)


def key_stop(cfg, root=None):
    """None while the selected provider's key is usable, else ``"key:<problem>"``.

    A key that the second read finds usable was a temporary read failure: ``env_file_unreadable``."""
    if selected_key(root, cfg):
        return None
    return "key:" + (selected_key_problem(root, cfg) or "env_file_unreadable")


def send_stops(cfg, root=None, *, now=None):
    """``(settings, errors, mode, stops)``: :func:`resolve_selection`, the mode a unit in scope runs
    under (as ``extract_llm_provider._cloud_route_state`` decides it) and every check that keeps
    the selection from new sends. Read only.

    Each check is judged on its own, so a stop another one hides is still named: the review while
    no key exists, a removed spending cap while the review is pending. ``stops`` holds, in order,
    ``config_invalid``, ``mode_off``, ``key:<problem>``, ``provider_not_approved`` or
    ``transfer_review_unreadable``, ``cost_limit_required`` and :func:`setting_block_reason`'s code."""
    import external_transfer
    settings, errors, _held = resolve_selection(cfg, root)
    block = cfg.get("cloud_llm") if isinstance(cfg, dict) else None
    explicit = block.get("mode") if isinstance(block, dict) and "mode" in block else None
    stops = ["config_invalid"] if blocking_errors(errors) else []
    if explicit == "off":
        return settings, errors, "off", stops + ["mode_off"]
    sends = explicit is None or explicit in ("on", "shadow")
    key = key_stop(cfg, root) if sends else None
    stops += [key] if key else []
    review = external_transfer.status(root)
    if not external_transfer.service_allowed(review, settings["provider"]):
        stops.append("transfer_review_unreadable" if review["state"] == "unreadable" else "provider_not_approved")
    if explicit is None and COST_LIMIT_REQUIRED in cloud_config(cfg, key_present=True)[1]:
        stops.append("cost_limit_required")
    window = setting_block_reason(settings, now=now) if sends else None
    stops += [window] if window else []
    # in_scope reads the resolved settings again, and the key follows it, as _cloud_route_state orders them
    mode = _cfg(settings)["mode"]
    return settings, errors, "off" if key and mode in ("on", "shadow") else mode, stops


# The send-block codes refusal_code names more precisely; every other code is already final.
REFINED_CODES = frozenset({"pricing_unverified", "window_history_unverified", "scope"}) | ACCOUNT_STOPS


def refusal_code(cfg, code, *, model, root=None, settings=None, route=None, project_id=None, ledger=None):
    """Name a send-block code the way the stop-reason classifier tells definitive from transient.

    ``cfg`` is the raw configuration (an explicit ``mode`` and the facility review are read
    from it); ``settings``, when given, are the resolved settings the code was judged under.
    An expired price table, an aged period, an explicit mode off and a provider the facility
    review has not approved are definitive. An unverifiable price or period history, a
    computed off (the key problem, else ``unknown``) and an unreadable review record are not.
    With ``route`` and ``project_id``, a scope stop that a second reading finds open and in
    scope was a key or review read that has since recovered: ``env_file_unreadable``.
    With ``route`` and ``ledger``, an account stop of ``model``'s provider that another provider
    takes over now (``provider: auto``) is a wait for that provider: ``provider_failover``.
    Every other code is returned as it is."""
    try:
        if code in ACCOUNT_STOPS:
            if ledger is None or route is None:
                return code
            import cloud_profile_contract
            purpose = "patient_context" if route == "patient_context" else "backlog"
            moved = cloud_profile_contract.failover_available(
                cfg, model_provider(model), route=route, purpose=purpose, root=root, ledger=ledger)
            return PROVIDER_FAILOVER if moved else code
        if code == "pricing_unverified":
            return "price_expired" if not pricing_valid(model=model) else code
        if code == "window_history_unverified":
            aged = setting_block_reason(_cfg(cfg) if settings is None else settings) == code
            return "window_history_aged" if aged else "window_history_pruned"
        if code == "scope":
            resolved, _, held = resolve_selection(cfg, root)
            if held is not None:
                import external_transfer
                unreadable = external_transfer.status(root).get("state") == "unreadable"
                return "transfer_review_unreadable" if unreadable else "provider_not_approved"
            block = cfg.get("cloud_llm") if isinstance(cfg, dict) else None
            if isinstance(block, dict) and block.get("mode") == "off" and not cfg.get("provider_unavailable"):
                return "mode_off"
            if resolved["mode"] == "off":
                # computed off: a mode left out with no usable key, or a configuration error
                return selected_key_problem(root, cfg) or "unknown"
            if route is not None and eligible(resolved, route, project_id):
                return "env_file_unreadable"
    except Exception:
        return {"window_history_unverified": "window_history_pruned", "scope": "unknown"}.get(code, code)
    return code


def send_route(route):
    """Routes still permitted to create new cloud requests."""
    return route == "patient_context"


# Set by the pool for its stored-message backlog workers only.
BACKLOG_WORKER_ENV = "MCS_REEXTRACT_BACKLOG_WORKER"


def _backlog_caps_configured(settings):
    """Require both aggregate and selected-provider daily/monthly spending caps."""
    providers = (settings["provider_order"] if settings["provider"] == "auto"
                 else [settings["provider"]])
    return (all(settings[key] is not None for key in ("daily_cost_limit_usd", "monthly_cost_limit_usd"))
            and all(name in settings["provider_budgets"] for name in providers))


def reextract_backlog_window(cfg, *, now=None):
    """The owner's bounded reopening of stored-message sends under spending caps."""
    return _backlog_window(cfg, "reextract_backlog_until", now)


def semantic_backlog_window(cfg, *, now=None):
    """The owner's separate bounded reopening of semantic backlog sends."""
    return _backlog_window(cfg, "semantic_backlog_until", now)


def _backlog_window(cfg, key, now):
    c, errors = cloud_config(cfg if "cloud_llm" in cfg else {"cloud_llm": cfg})
    until = c[key]
    return (not errors and until is not None
            and (time.time() if now is None else now) < until_epoch(until))


def semantic_planned(cfg):
    """Name the semantic cloud contract from raw config, retaining explicit null."""
    c, errors = cloud_config(cfg)
    block = cfg.get("cloud_llm") if isinstance(cfg, dict) else None
    # Explicit null stops sends but retains the declared paid-answer contract.
    return not errors and "semantic_backlog" in c["routes"] and (
        send_route("semantic_backlog") or isinstance(block, dict) and "semantic_backlog_until" in block)


def reextract_planned(cfg):
    """Whether stored-message re-extraction goes to the cloud at all, for
    spawning workers and estimates; route_open decides each send. Card display
    follows send_route alone, because the window opens in one process only.
    A route list without reextract keeps it closed, window or not."""
    return "reextract" in _cfg(cfg)["routes"] and (send_route("reextract") or reextract_backlog_window(cfg))


def route_open(route, cfg):
    """send_route, plus stored-message sends inside the bounded window. Only the
    backlog worker process may make them: its selection is the receipted
    history scope, so resident and tick passes stay local."""
    window = {"reextract": reextract_backlog_window, "semantic_backlog": semantic_backlog_window}.get(route)
    return send_route(route) or (window is not None and os.environ.get(BACKLOG_WORKER_ENV) == "1"
                               and window(cfg))


def semantic_summary_route_open(cfg):
    """Whether the bounded semantic window permits a summary-stage send.

    Unlike facts extraction, summary generation is phase-bound in the
    reservation owner, so non-worker backlog passes may use the same window
    without widening extraction or realtime traffic."""
    return send_route("semantic_backlog") or semantic_backlog_window(cfg)


def route_open_for_owner(route, cfg, owner=None):
    """Route permission for one owner-bound request."""
    return (route_open(route, cfg)
            or (route == "semantic_backlog" and isinstance(owner, dict)
                and owner.get("semantic_phase") == "summary"
                and semantic_summary_route_open(cfg)))


def eligible(cfg, route, project_id):
    """Allow new cloud inference only for an open route within its scope."""
    return route_open(route, cfg) and in_scope(cfg, route, project_id)


def in_scope(cfg, route, project_id):
    """Keep historical response scope independent of permission for a new send."""
    c = _cfg(cfg)
    return (c["mode"] != "off" and route in c["routes"]
            and type(project_id) is int and project_id > 0
            and (c["project_ids"] is None or project_id in c["project_ids"])
            and project_id not in c["exclude_project_ids"])


def scope_revoked(cfg, route, project_id):
    """An existing unit's scope retires only on what the config declares:
    explicit off/dry_run, or a verifiable route/project exclusion. A
    computed 'off' — mode omitted, key unreadable — proves nothing about
    an existing reservation, so unverifiable config never revokes."""
    block = cfg.get("cloud_llm") if isinstance(cfg, dict) else None
    if not isinstance(block, dict) or cfg.get("provider_unavailable"):
        return False
    c, errors = cloud_config(cfg)
    if errors:
        return False
    if block.get("mode") in ("off", "dry_run"):
        return True
    if route not in c["routes"]:
        return True
    if type(project_id) is not int or project_id <= 0:
        # A malformed project can prove no exclusion — stay unverifiable.
        return False
    return ("project_ids" in block and c["project_ids"] is not None
            and project_id not in c["project_ids"]) \
        or ("exclude_project_ids" in block and project_id in c["exclude_project_ids"])


def _circuit_on_pricing_error(ledger, error, model, since):
    """Hold the circuit for an unverifiable price or accounting; an expired price table only refuses.

    ``since`` is the instant the attempt began: a price table that was not valid then (a day
    change between the pre-check and the reservation) is a refusal, not an accounting fault."""
    if error.kind == "pricing_unverified" and pricing_valid(since, model=model) and pricing_valid(model=model):
        cloud_usage_record._circuit_result(ledger, error)


def block_reason(ledger, cfg, route, project_id, *, model=None, owner=None):
    if not route_open_for_owner(route, cfg, owner) or not in_scope(cfg, route, project_id):
        return "scope"
    return global_block_reason(ledger, model=_cfg(cfg)["model"] if model is None else model)


def stopped(ledger) -> bool:
    """Whether the standing `cloud-llm stop` switch is set (paid cloud and Jev sends)."""
    row = ledger.db.execute("SELECT content FROM artifacts WHERE kind='cloud_control' "
                            "AND project_id IS NULL AND message_id IS NULL "
                            "ORDER BY artifact_id DESC LIMIT 1").fetchone()
    return row is not None and row["content"] != "running"


def global_block_reason(ledger, *, model=MODEL):
    """Return a fixed global stop/pricing code without evaluating patient scope."""
    if stopped(ledger):
        return "paused"
    from cloud_circuit import circuit_open, _circuit_state, provider_stop_reason
    if circuit_open(ledger, kind="cloud_circuit"):
        return _circuit_state(ledger, kind="cloud_circuit").get("failure_class") or "circuit_open"
    provider = model_provider(model)
    reason = provider_stop_reason(ledger, provider) if provider is not None else None
    if reason:
        return reason
    if not pricing_valid(model=model):
        return "pricing_unverified"
    return None


PRUNE_MARK_KIND = "cloud_usage_pruned_before"


def window_history_pruned(ledger, cfg):
    """True when maintenance has already deleted usage rows from inside the period
    (judged by its durable cutoff, not the clock), or that mark is unreadable."""
    marks = [row[0] for row in ledger.db.execute(
        "SELECT content FROM artifacts WHERE kind=?", (PRUNE_MARK_KIND,))]
    try:
        cutoffs = [float(mark) for mark in marks]
    except (TypeError, ValueError):
        return True
    if len(cutoffs) > 1 or not all(math.isfinite(cutoff) for cutoff in cutoffs):
        return True   # maintenance stops advancing duplicates, so they cannot vouch for the period
    return bool(cutoffs) and until_epoch(_cfg(cfg)["window_start"]) < cutoffs[0]


def window_spend(ledger, cfg):
    """Spending reserved or settled since window_start (unsettled at their maximum), or None."""
    c = _cfg(cfg)
    if c["window_budget_usd"] is None:
        return None
    tally = cloud_usage_tally._window_tally(ledger, until_epoch(c["window_start"]))
    if tally.invalid:
        raise AnthropicError("pricing_unverified", "window_tally_invalid")
    return tally.total


def budget_block_reason(ledger, cfg, *, max_tokens=ORIGINAL_MAX_TOKENS, input_bound=INPUT_RESERVATION_MARGIN, selection=None):
    """Read the exact current JST reservation totals without spending or changing state.
    ``input_bound`` is the next request's reserved input (the margin alone for a
    pre-check without a request)."""
    c = _cfg(cfg)
    try:
        selected_model = cloud_request_guard._selection_model(c, selection, max_tokens)
    except (AnthropicError, TypeError, ValueError):
        return "profile_invalid"
    reason = setting_block_reason(c)
    if reason:
        return reason
    if not pricing_valid(model=selected_model):
        return "pricing_unverified"
    try:
        now = time.time()
        tally = cloud_usage_tally._tally(ledger, now)
    except (AnthropicError, ValueError, InvalidOperation):
        return "pricing_unverified"
    if tally.invalid:
        return "pricing_unverified"
    day = _periods(now)[0]
    today = tally.days.get(day, [0, Decimal(0)])
    if c["daily_request_budget"] is not None and today[0] >= c["daily_request_budget"]:
        return "daily_cap"
    cost = max_cost(max_tokens, input_bound=input_bound, model=selected_model)
    if c["daily_cost_limit_usd"] is not None and today[1] + cost > _decimal(c["daily_cost_limit_usd"]):
        return "daily_cost_cap"
    limit = c["monthly_cost_limit_usd"]
    if limit is not None and tally.total + cost > _decimal(limit):
        return "monthly_cap"
    provider = _price_definition(selected_model)["provider"]
    caps = c["provider_budgets"].get(provider)
    if c["provider_budgets"] and caps is None:
        return "provider_budget_missing"
    if caps is not None:
        if tally.provider_days.get((provider, day), Decimal(0)) + cost > _decimal(caps["daily_cost_limit_usd"]):
            return "provider_daily_cap"
        if tally.provider_totals.get(provider, Decimal(0)) + cost > _decimal(caps["monthly_cost_limit_usd"]):
            return "provider_monthly_cap"
    if c["window_budget_usd"] is not None:
        if window_history_pruned(ledger, c):
            return "window_history_unverified"
        try:
            spent = window_spend(ledger, c)
        except (AnthropicError, ValueError, InvalidOperation):
            return "pricing_unverified"
        if spent + cost > _decimal(c["window_budget_usd"]):
            return "window_cap"
    return None


def stop(ledger):
    ledger.artifact_add("cloud_control", "paused")


RESTORE_PAUSE = "database_restored"


def pause_for_restore(db, restored_at, cfg, now=None) -> bool:
    """Stop new cloud sends once for one database restore, inside the caller's transaction.

    The replaced database lost every reservation, result and saved answer made
    after its backup, and the repeat-request guard and the spending caps read
    nothing else: a paid request could be sent and billed again. Resuming is
    the existing human-confirmed operation. Only an installation with no
    reservation, no cloud block and no provider key has nothing to protect."""
    if type(restored_at) not in (int, float) or not math.isfinite(restored_at):
        raise ValueError("restore_time_invalid")
    restore = repr(float(restored_at))      # text: the lookup must not depend on float round-trips
    if db.execute("SELECT 1 FROM artifacts WHERE kind='cloud_control' AND CASE WHEN json_valid(meta) "
                  "THEN json_extract(meta,'$.restore') END=? LIMIT 1", (restore,)).fetchone():
        return False       # already paused for this restore; a later human resume stands
    if (isinstance(cfg, dict) and "cloud_llm" not in cfg and resolve_settings(cfg)[0]["mode"] == "off"
            and not db.execute("SELECT 1 FROM artifacts WHERE kind=? LIMIT 1", (KINDS[0],)).fetchone()):
        return False
    db.execute("INSERT INTO artifacts(kind,content,model,meta,created_at) VALUES(?,?,?,?,?)",
               ("cloud_control", "paused", "",
                json.dumps({"reason": RESTORE_PAUSE, "restore": restore}),
                time.time() if now is None else now))
    return True


def restore_paused(db) -> bool:
    """Whether the standing stop is the automatic one a database restore left."""
    row = db.execute("SELECT content,meta FROM artifacts WHERE kind='cloud_control' "
                     "AND project_id IS NULL AND message_id IS NULL "
                     "ORDER BY artifact_id DESC LIMIT 1").fetchone()
    if row is None or row[0] != "paused":
        return False
    try:
        meta = strict_json(row[1])
    except (ValueError, TypeError, RecursionError):
        return False
    return isinstance(meta, dict) and meta.get("reason") == RESTORE_PAUSE


def resume(ledger):
    if ledger.db.in_transaction:
        raise RuntimeError("cloud_circuit_transaction_active")
    from cloud_circuit import reset_cloud_circuits_tx
    ledger.db.execute("BEGIN IMMEDIATE")
    with ledger.db:
        reset_cloud_circuits_tx(ledger.db, PROVIDERS, time.time())
    ledger.artifact_add("cloud_control", "running")


def request_send_block_reason(ledger, cfg, body, *, route, project_id, unit_key,
                              message_id=None, owner=None, selection=None, input_binding=None,
                              answer_current=None):
    """Check the same input's prior sends before deciding a fresh send is blocked.

    ``answer_current`` judges whether a prior confirmed answer is still current
    (cloud_request_guard._answer_stale)."""
    started = time.time()
    c = _cfg(cfg)
    candidate = cloud_request_guard._request_identity(c, body, route=route, project_id=project_id, unit_key=unit_key,
        message_id=message_id, owner=owner, selection=selection, input_binding=input_binding)
    try:
        with _accounting_snapshot(ledger.db):
            cloud_request_guard._guard_repeated_request(ledger, candidate, current_body=body,
                                                        answer_current=answer_current)
            # An orphan result cannot prove this is a fresh request. Validate the
            # existing accounting snapshot even when a circuit would short-circuit caps.
            if cloud_usage_tally._tally(ledger).invalid:
                raise cloud_request_guard._classified(AnthropicError("pricing_unverified", "cloud_unit_unresolved"),
                                  "receipt_inconsistent")
            return (block_reason(ledger, c, route, project_id, model=candidate['model'], owner=owner)
                    or setting_block_reason(c)
                    or budget_block_reason(ledger, c, max_tokens=candidate['max_tokens'],
                                           input_bound=input_bound(body), selection=selection))
    except AnthropicError as error:
        if error.kind == 'pricing_unverified' and not ledger.db.in_transaction:
            try:
                _circuit_on_pricing_error(ledger, error, candidate['model'], started)
            except Exception:
                # Failure to record the circuit must never turn an accounting
                # refusal into a fresh/local input or replace its fixed category.
                pass
        raise


def usage_reserver(ledger, cfg, *, route, project_id, unit_key, message_id=None, owner=None,
                   on_reserved_tx=None, selection=None, input_binding=None, answer_current=None):
    """Bind one unit's accounting; callers supply the same guard before and after this hook."""
    from semantic_runtime import reserve_artifact
    c = _cfg(cfg)
    if selection is not None:
        if not isinstance(selection, Mapping):
            raise AnthropicError("contract_error", "cloud_profile_invalid")
        selection = MappingProxyType(dict(selection))
    if on_reserved_tx is not None and not callable(on_reserved_tx):
        raise ValueError("cloud_reservation_hook_invalid")

    def reserve(body, timeout):
        meta = cloud_request_guard._request_identity(c, body, route=route, project_id=project_id, unit_key=unit_key,
            message_id=message_id, owner=owner, selection=selection, input_binding=input_binding)
        if ledger.db.in_transaction:
            raise AnthropicError("budget_exceeded", "owner_transaction_active")
        bound, tokens, model = input_bound(body), meta['max_tokens'], meta['model']
        # one clock read: the maximum and the recorded table must come from the same JST day
        now = time.time()
        try:
            maximum = max_cost(tokens, input_bound=bound, model=model, now=now)
        except AnthropicError as error:
            _circuit_on_pricing_error(ledger, error, model, now)
            raise
        meta.update(reservation_id=uuid.uuid4().hex,
                    price_version=_price_definition(model, now=now)["price_version"],
                    max_cost_usd=str(maximum), input_bound=bound,
                    input_chars=sum(len(text) for text in _texts(body)), timeout_seconds=float(timeout))

        def check():
            cloud_request_guard._guard_repeated_request(ledger, meta, current_body=body,
                                                        answer_current=answer_current)
            reason = block_reason(ledger, c, route, project_id, model=model, owner=owner)
            if reason:
                raise AnthropicError(reason if reason == "pricing_unverified" else "budget_exceeded", reason)
            reason = budget_block_reason(ledger, c, max_tokens=tokens, input_bound=bound, selection=selection)
            if reason:
                raise AnthropicError("pricing_unverified" if reason == "pricing_unverified" else "budget_exceeded", reason)

        def write():
            artifact_id = ledger.artifact_add_tx(KINDS[0], "{}", project_id=project_id, message_id=message_id,
                                                  model=model, meta=meta)
            if on_reserved_tx is not None:
                from copy import deepcopy
                row = ledger.db.execute("SELECT kind,project_id,message_id,model,content,meta FROM artifacts "
                                        "WHERE artifact_id=?", (artifact_id,)).fetchone()
                if row is None:
                    raise RuntimeError("cloud_reservation_hook_invalid")
                original = tuple(row)
                before = ledger.db.total_changes
                writes = on_reserved_tx(ledger, deepcopy(meta), artifact_id)
                row = ledger.db.execute("SELECT kind,project_id,message_id,model,content,meta FROM artifacts "
                                        "WHERE artifact_id=?", (artifact_id,)).fetchone()
                if (not ledger.db.in_transaction or type(writes) is not int or writes <= 0
                        or ledger.db.total_changes - before != writes or row is None or tuple(row) != original):
                    raise RuntimeError("cloud_reservation_hook_invalid")
            return meta
        try:
            return reserve_artifact(ledger, check, write)
        except AnthropicError as error:
            _circuit_on_pricing_error(ledger, error, model, now)
            raise
    return reserve


# Loaded with this module so a long-running process holds the contract code it started with.
import cloud_profile_contract  # noqa: E402,F401

"""クラウド推論の用途別プロファイルと、作業単位が固定する契約を設定から解決する。"""
from __future__ import annotations

from collections.abc import Mapping
import os
from types import MappingProxyType
from typing import NamedTuple

import cloud_policy
from cloud_circuit import ACCOUNT_STOPS
import provider_registry
from cloud_usage_accounting import PROVIDERS, PURPOSE_MAX_TOKENS, _price_definition, price_info


def resolve_profile(cfg, *, route, purpose, root=None, ledger=None, ordered=False):
    """Resolve one explicit use to a bounded, immutable provider selection.

    Ordered selection keeps an unpinned request on its selected provider.
    Its selection remains available for history matching while sends are
    blocked. Already pinned QC requests use resolve_contract independently.
    Under ``provider: auto`` a provider stopped for its account or key
    (:data:`cloud_circuit.ACCOUNT_STOPS`) yields to the next provider in
    ``provider_order`` whose own contract is usable now; that selection is
    sent under its provider's pinned contract (:func:`route_contract`)."""
    settings, errors = cloud_policy.resolve_settings(cfg, root)
    if errors:
        return None, errors
    if not ordered:
        return profile_for_settings(cfg, settings, route=route, purpose=purpose)
    selection, errors = profile_for_settings(cfg, settings, route=route, purpose=purpose)
    if errors or selection is None or ledger is None:
        return selection, errors
    reason = (cloud_policy.global_block_reason(ledger, model=selection["model"])
              or cloud_policy.budget_block_reason(
                  ledger, settings, max_tokens=cloud_policy.selection_max_tokens(selection),
                  selection=selection))
    if reason in ACCOUNT_STOPS:
        alternate = _failover_selection(cfg, selection["provider"], route=route, purpose=purpose,
                                        root=root, ledger=ledger)
        if alternate is not None:
            return alternate, []
    return selection, [reason] if reason else []


def resolve_runtime_profile(cfg, *, route, purpose, root=None, ledger=None, fallback_on_ordered_block=False):
    """Resolve a running unit's profile with the ordered read's plain fallback.

    The ordered read keeps new work on one provider and may fail over an
    account-stopped provider. When it cannot produce a selection — or, with
    ``fallback_on_ordered_block``, produces one already carrying a block
    reason — the plain read decides whether the profile itself is still
    valid without budget state. Returns ``(selection, errors)`` from the
    read the caller must use. Unless fallback is requested, a usable ordered
    selection reports no errors: its block reason is a waiting state the
    existing callers judge in the send path, not a profile failure."""
    selection, errors = resolve_profile(cfg, route=route, purpose=purpose, root=root,
                                        ledger=ledger, ordered=True)
    if selection is not None and not fallback_on_ordered_block:
        return selection, []
    if selection is not None and not errors:
        return selection, errors
    fallback, fallback_errors = resolve_profile(cfg, route=route, purpose=purpose, root=root)
    if fallback is not None:
        return fallback, fallback_errors
    return None, fallback_errors or errors


# Only a provider's own account or key stop (ACCOUNT_STOPS), latched or suspected for a while,
# moves new work to another provider: caps, cooldowns, prices and the owner's stop switch hold
# every provider alike.


def failover_available(cfg, stopped, *, route, purpose, root, ledger) -> bool:
    """Whether another provider than ``stopped`` would take a new unit of this route over now."""
    return _failover_selection(cfg, stopped, route=route, purpose=purpose, root=root, ledger=ledger) is not None


def _failover_selection(cfg, stopped, *, route, purpose, root, ledger):
    """The first other provider in ``provider_order`` whose contract may send now, or None.

    Only ``provider: auto`` fails over; an explicitly named provider stays pinned. Key,
    facility review, mode, stops and caps are judged by :func:`resolve_contract` alone."""
    configured = cloud_policy.cloud_config(cfg)[0]
    if configured["provider"] != "auto":
        return None
    for name in configured["provider_order"]:
        if name == stopped:
            continue
        pin = route_contract(cfg, {"provider": name}, route=route, purpose=purpose, root=root)
        if pin is None:
            continue
        state = resolve_contract(cfg, pin, route=route, purpose=purpose, root=root, ledger=ledger, wait=False)
        if state.state == "usable":
            return state.selection
    return None


def profile_for_settings(cfg, settings, *, route, purpose, provider=None):
    """Resolve a profile from a provider already selected by the caller."""
    valid_purposes = {"reextract": {"backlog", "quality_repair"},
                      "semantic_backlog": {"backlog", "quality_repair"},
                      "patient_context": {"patient_context", "quality_repair"}}
    if (not isinstance(route, str) or not isinstance(purpose, str)
            or route not in valid_purposes or purpose not in valid_purposes[route]):
        return None, ["config: cloud_profile_purpose_invalid"]
    provider = provider or settings["provider"]
    block = cfg.get("cloud_llm") if isinstance(cfg, dict) else None
    block = block if isinstance(block, dict) else {}
    by_provider = block.get("provider_profiles", {})
    if not isinstance(by_provider, dict):
        return None, ["config: cloud_llm_profiles_invalid"]
    module = provider_registry.provider_module(provider)
    if module is None:
        return None, ["config: cloud_llm_provider_invalid"]
    # An unset provider or purpose takes the provider's own default.
    chosen = by_provider.get(provider, {})
    if provider == provider_registry.LEGACY_PROFILES_PROVIDER and "profiles" in block:
        if provider in by_provider and by_provider[provider] != block["profiles"]:
            return None, ["config: cloud_llm_profiles_invalid"]
        chosen = block["profiles"]
    selected = module.select_profile(purpose, chosen, block.get("model")) if cloud_policy._profile_map_valid(module, chosen) else None
    if selected is None:
        return None, ["config: cloud_llm_profiles_invalid"]
    profile, model, effort = selected
    limit = PURPOSE_MAX_TOKENS[purpose]
    return MappingProxyType({"provider": provider, "model": model, "effort": effort,
        "max_tokens": limit, "price_version": _price_definition(model)["price_version"],
        "profile": profile}), []


_ROUTE_PURPOSES = (("reextract", ("backlog", "quality_repair")),
                   ("semantic_backlog", ("backlog", "quality_repair")),
                   ("patient_context", ("patient_context", "quality_repair")))


# A selection's fields that decide what its requests send and to whom; the price
# table version is not one of them (a new table re-prices the same request).
CONTRACT_FIELDS = ("provider", "model", "effort", "profile", "max_tokens")


def selection_contract(selection):
    """The contract fields of one selection."""
    return {key: selection[key] for key in CONTRACT_FIELDS}


def configured_contract(cfg, *, route):
    """What the configuration sends ``route`` -> [[provider, {purpose: contract}], ...], or None.

    Every provider the configuration may send to, in preference order, with each
    purpose's contract (:func:`selection_contract`). Read from the configuration
    alone: the mode, the keys and the facility review decide whether and to which
    listed provider a unit sends, never what it sends. None while the cloud block
    is invalid or the route is unknown."""
    purposes = dict(_ROUTE_PURPOSES).get(route)
    settings, errors = cloud_policy.cloud_config(cfg)
    if purposes is None or errors:
        return None
    block = cfg.get("cloud_llm") if isinstance(cfg, dict) else None
    providers = settings["provider_order"] if settings["provider"] == "auto" else [settings["provider"]]
    if isinstance(block, dict) and "model" in block:
        # An explicit model is sent only by its own provider (cloud_policy.select_settings).
        providers = [name for name in providers if name == cloud_policy.model_provider(settings["model"])]
    contract = []
    for provider in providers:
        pin = {}
        for purpose in purposes:
            selection, errors = profile_for_settings(cfg, settings, route=route, purpose=purpose, provider=provider)
            if errors or selection is None:
                return None
            pin[purpose] = selection_contract(selection)
        contract.append([provider, pin])
    return contract


def _contract_config(cfg, provider, root=None, *, wait=True):
    """``cfg`` as the pinned ``provider`` reads it -> configuration, or None while unverified.

    The runtime view of split provider settings carries only the automatically
    selected provider's model and profiles, so a contract is always judged
    against its own provider's validated settings, read here; sending and
    ending an attempt therefore share one reading. A single config.json
    already holds every provider's settings. The empty fallback of an
    unreadable configuration and a view the loader synthesized after a
    provider read failed (``provider_unavailable``) are never used."""
    if not isinstance(cfg, dict) or not cfg or cfg.get("provider_unavailable"):
        return None   # the unreadable-config fallback ({}) or a synthesized view
    import mcs_util
    path = os.path.join(root if root is not None else mcs_util.HOME, "config.json")
    try:
        if not mcs_util._provider_config_active(path):
            return cfg
    except mcs_util.ProviderSettingsUnreadable:
        return None
    return mcs_util.load_config_checked(path, provider=provider, wait=wait)


def route_contract(cfg, selection, *, route, purpose, root=None):
    """The contract a unit pins when it starts on ``selection``'s provider -> {purpose: contract}, or None.

    Every purpose of the route (the selection's and its quality repair) takes
    that provider's own current profile (:func:`_contract_config`), so the
    unit and its repairs resume sending exactly what their paid answers
    belong to; the caller sends under :func:`resolve_contract`'s selection."""
    purposes = dict(_ROUTE_PURPOSES).get(route, ())
    provider = selection.get("provider") if isinstance(selection, Mapping) else None
    if purpose not in purposes or not isinstance(provider, str) or provider not in PROVIDERS:
        return None
    cfg = _contract_config(cfg, provider, root)
    if cfg is None:
        return None
    settings, errors, _held = cloud_policy.resolve_selection(cfg, root, pinned=provider)
    if errors:
        return None
    pin = {}
    for name in purposes:
        chosen = profile_for_settings(cfg, settings, route=route, purpose=name, provider=provider)[0]
        if chosen is None:
            return None
        pin[name] = selection_contract(chosen)
    return pin


class ContractState(NamedTuple):
    """One pinned contract judged against the live configuration (:func:`resolve_contract`)."""
    state: str                  # "usable", "waiting" or "gone"
    reason: str | None
    selection: Mapping | None   # the pinned provider's live profile for the purpose
    settings: dict | None       # the pinned provider's settings
    key: str | None             # the pinned provider's key


def resolve_contract(cfg, pin, *, route, purpose, root=None, ledger=None, wait=True):
    """Whether a pinned contract may send now under ``cfg``, the facility review and the stop state.

    ``pin`` comes from :func:`route_contract`. ``usable``: send under the
    returned selection (the pinned provider's live profile, equal in every
    contract field), that provider's settings and its key. ``waiting``: the
    contract is still offered but nothing may send now -- the configuration,
    the review record or the key file is unverified (unreadable, a synthesized
    fallback view, or a review still pending), the mode is not ``on``, or
    (with ``ledger``) the run window, a stop, an open circuit, an unverified
    price or a spending cap holds it. ``gone``: a readable configuration,
    review or key file no longer offers it (another provider is named, it
    left ``provider_order``, the recorded review leaves it out, its key is
    absent, or one of its profiles changed). Profiles are always the pinned
    provider's own (:func:`_contract_config`). Which provider is preferred
    decides nothing here: a contract never moves to another provider or model.
    Without ``wait`` a provider-settings update in progress reads as
    unverified (``waiting``) at once instead of being waited out."""
    purposes = dict(_ROUTE_PURPOSES).get(route, ())
    provider = None
    if (purpose in purposes and isinstance(pin, Mapping) and set(pin) == set(purposes)
            and all(isinstance(pin[name], Mapping) and set(pin[name]) == set(CONTRACT_FIELDS)
                    for name in purposes)):
        named = [pin[name]["provider"] for name in purposes]
        # A malformed provider value (a list, an object, a number) is an invalid contract, never an error.
        if all(isinstance(name, str) for name in named) and len(set(named)) == 1:
            provider = named[0]
    if provider not in PROVIDERS:
        return ContractState("gone", "contract_invalid", None, None, None)
    view = _contract_config(cfg, provider, root, wait=wait)
    cfg = cfg if view is None else view
    # The configuration's own errors, without choosing an unpinned provider: which
    # provider ``auto`` would prefer now (and whether its model fits) is not this contract's.
    _general, errors = cloud_policy.cloud_config(cfg)
    settings, pinned_errors, _held = cloud_policy.resolve_selection(cfg, root, pinned=provider)
    key = cloud_policy.provider_key(provider, root)

    def judged(state, reason, selection=None):
        return ContractState(state, reason, selection, settings, key)
    if view is None:
        return judged("waiting", "config_unavailable")
    if errors:
        return judged("waiting", "config_unverified")
    configured = cloud_policy.cloud_config(cfg)[0]
    if (configured["provider"] not in ("auto", provider)
            or configured["provider"] == "auto" and provider not in configured["provider_order"]):
        return judged("gone", "provider_not_offered")
    # A missing cap only holds sending; every withdrawal below still ends the contract first.
    cap_missing = bool(pinned_errors) and all(error == cloud_policy.COST_LIMIT_REQUIRED for error in pinned_errors)
    if pinned_errors and not cap_missing:
        return judged("gone", "contract_invalid")
    if not key:
        import cloud_request_guard
        problem = cloud_policy.private_env_problem(provider_registry.PROVIDER_MODULES[provider].KEY_ENV, root)
        absent = problem in cloud_request_guard.TERMINAL_KEY_LOSS_CODES
        return judged("gone" if absent else "waiting", problem if absent else "key_unverified")
    import external_transfer
    review = external_transfer.status(root)
    if not external_transfer.service_allowed(review, provider):
        # Only a recorded review that leaves the provider out withdraws it.
        withdrawn = review.get("state") == "acknowledged"
        return judged("gone" if withdrawn else "waiting",
                      "provider_not_approved" if withdrawn else "provider_review_unverified")
    selection = None
    for name in purposes:
        chosen, problems = profile_for_settings(cfg, settings, route=route, purpose=name, provider=provider)
        if problems or chosen is None or selection_contract(chosen) != dict(pin[name]):
            return judged("gone", "contract_changed")
        if name == purpose:
            selection = chosen
    if cap_missing:
        return judged("waiting", "cost_limit_required", selection)
    if settings["mode"] != "on":
        return judged("waiting", "mode_off", selection)
    if ledger is not None:
        reason = (cloud_policy.setting_block_reason(settings)
                  or cloud_policy.global_block_reason(ledger, model=selection["model"])
                  or cloud_policy.budget_block_reason(
                      ledger, settings, max_tokens=cloud_policy.selection_max_tokens(selection),
                      selection=selection))
        if reason:
            return judged("waiting", reason, selection)
    return judged("usable", None, selection)


def selection_settings(cfg, settings, selection, *, route, purpose, root=None):
    """The settings ``selection`` is judged and sent under: ``settings`` for the configured
    provider, else the stand-in provider's own while its contract is usable
    (:func:`resolve_contract`, as the send checks it), or None."""
    if selection is None or selection["provider"] == settings["provider"]:
        return settings
    pin = route_contract(cfg, selection, route=route, purpose=purpose, root=root)
    if pin is None:
        return None
    state = resolve_contract(cfg, pin, route=route, purpose=purpose, root=root, wait=False)
    return state.settings if state.state == "usable" else None


def request_contract(provider, model, effort):
    """The reuse key ({backend, model, prompt}) of one request shape, or None for an unknown shape."""
    module = provider_registry.provider_module(provider)
    if module is None or (model, effort) not in module.VALID_MODEL_EFFORTS:
        return None
    return module.provider_contract(model, effort)


def answer_current(cfg, contract, *, route, purpose, root=None):
    """Whether a paid answer bought under ``contract`` (:func:`request_contract`) is current:
    the configuration still gives its provider that model and effort for this use.

    -> True, False, or None while the configuration is unverified (unreadable, a synthesized
    fallback view, a provider-settings update in progress, or invalid). Which provider takes
    new work, the order, a stop and whether the provider is still offered decide nothing: an
    answer is bought again only after its own provider's profile changed."""
    provider = contract.get("backend") if isinstance(contract, Mapping) else None
    if provider not in PROVIDERS:
        return None
    view = _contract_config(cfg, provider, root, wait=False)
    if view is None:
        return None
    configured, errors = cloud_policy.cloud_config(view)
    if errors:
        return None
    chosen, errors = profile_for_settings(view, configured, route=route, purpose=purpose, provider=provider)
    if errors or chosen is None:
        return None
    return request_contract(provider, chosen["model"], chosen["effort"]) == dict(contract)


def serving_provider(cfg, ledger, root=None):
    """The provider new work goes to while the configured one is stopped (:func:`resolve_profile`), or None."""
    settings, errors = cloud_policy.resolve_settings(cfg, root)
    if errors:
        return None
    selection, errors = resolve_profile(cfg, route="reextract", purpose="backlog", root=root,
                                        ledger=ledger, ordered=True)
    if errors or selection is None or selection["provider"] == settings["provider"]:
        return None
    return selection["provider"]


def configured_models(cfg, settings):
    """Every model this configuration can send to: the default and each route purpose's profile."""
    models = {settings["model"]}
    for route, purposes in _ROUTE_PURPOSES:
        for purpose in purposes:
            selection, errors = profile_for_settings(cfg, settings, route=route, purpose=purpose)
            if selection is not None and not errors:
                models.add(selection["model"])
    return sorted(models)


def earliest_price_info(cfg, settings, now=None):
    """price_info of the configured model whose table runs out first (an expired one first)."""
    infos = [{**price_info(model, now), "price_model": model} for model in configured_models(cfg, settings)]
    return min(infos, key=lambda info: (info["price_valid"], info["price_valid_until"], info["price_model"]))

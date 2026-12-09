"""Jev への新しい要求を、設定の期限・日次上限・記録済みのスキップ理由に照らして許可するか確かめる。"""
from __future__ import annotations

import math
import os
import time

from cloud_circuit import _CIRCUIT_FAILURE_CLASSES, _circuit_state, circuit_open


def _daily_cap_check(ledger, limit: int, retryable: bool = False, *, config_path=None):
    """Refuse a reservation once today's durable count reaches `limit`."""
    from semantic_jev import JevError
    from semantic_store import jev_usage_today
    try:
        used = jev_usage_today(ledger)
    except ValueError:
        raise JevError("budget_exceeded", "semantic_usage_invalid", retryable=retryable) from None
    if used >= limit:
        raise JevError("budget_exceeded", "daily_cap", retryable=retryable)
    _jev_window_check(retryable, config_path=config_path)


def _jev_window_check(retryable: bool = False, *, config_path=None):
    """Refuse a new Jev request after semantic.until in that installation's live config.

    Checked with each attempt's reservation (the step right before it is
    sent), or at the attempt itself for callers that do not reserve."""
    from semantic_jev import JevError
    import mcs_util
    path = mcs_util.CONF_PATH if config_path is None else str(config_path)
    absolute_path = os.path.abspath(path)
    try:
        # Explicit config paths can name another MCS root. Never inspect the
        # current installation when the caller bound this request elsewhere.
        observed = None
        if os.path.basename(absolute_path) == "config.json":
            import provider_settings
            root = os.path.dirname(absolute_path)
            observed = provider_settings.probe(root)
            if observed["state"] == "pending":
                raise ValueError("provider_settings_pending")
        if observed is not None and observed["state"] == "requires_checked_read":
            import cloud_policy
            import semantic_jev
            owners = {model: name for name, model in cloud_policy.PROVIDERS.items()}
            state = provider_settings.read(root, model_owners=owners, jev_model=semantic_jev.JEV_MODEL)
            if state["mode"] != "split":
                raise ValueError("provider_settings_unverified")
            until = state["providers"]["jev"].get("until")
        else:
            if not os.path.lexists(path):
                if observed is not None and provider_settings.probe(root) != observed:
                    raise ValueError("provider_settings_changed")
                return
            cfg = mcs_util.load_config_checked(path)
            if observed is not None and provider_settings.probe(root) != observed:
                raise ValueError("provider_settings_changed")
            block = cfg.get("semantic") if isinstance(cfg, dict) else None
            if cfg is None or (block is not None and not isinstance(block, dict)):
                raise ValueError("semantic_config_unreadable")
            until = (block or {}).get("until")
    except (OSError, ValueError, TypeError, RecursionError):
        raise JevError("budget_exceeded", "semantic_config_unreadable", retryable=retryable) from None
    if until is None:
        return
    try:
        ended = time.time() >= mcs_util.until_epoch(until)
    except (ValueError, OverflowError):
        raise JevError("budget_exceeded", "semantic_until_invalid", retryable=retryable) from None
    if ended:
        raise JevError("budget_exceeded", "semantic_until_expired", retryable=retryable)


# Skips that clear with the quota day or the Jev circuit rather than settings.
JEV_WAIT_SKIPS = ("daily_budget", "backlog_reserved", "circuit_open")


def jev_preflight_skip(ledger, scfg, *, lane, has_client=None, key_present=None, usage_today=None):
    """The skip a Jev-backed job receives before it starts, or None while a request fits.

    This is the drain's preflight order: circuit, review hold, client availability,
    key presence, then the lane's remaining daily budget. ``has_client`` and
    ``key_present`` let a caller with an injected client reproduce that client's
    state; without a client they answer what the drain would construct."""
    from semantic_jev import REVIEW_HELD, api_key
    from semantic_policy import BACKLOG_BUDGET_RESERVE
    if usage_today is None:
        from semantic_store import jev_usage_today as usage_today
    if circuit_open(ledger):
        return "circuit_open"
    if scfg["jev_held"]:
        return REVIEW_HELD
    if has_client is None:
        has_client = scfg["daily_request_budget"] > 0
    if not has_client:
        return "disabled"
    if key_present is None:
        key_present = bool(api_key())
    if not key_present:
        return "not_configured"
    lane_cap = scfg["daily_request_budget"]
    if lane == "backlog":
        lane_cap -= math.ceil(lane_cap * BACKLOG_BUDGET_RESERVE)
    if lane_cap - usage_today(ledger) <= 0:
        return "backlog_reserved" if lane == "backlog" else "daily_budget"
    return None


def verify_jev_skip(ledger, skip_reason, scfg, *, lane=None, cfg_path=None) -> None:
    """Confirm a job's recorded Jev skip still holds before it is written.

    Raises ValueError("semantic_skip_reason_stale") when the reason no longer
    holds (Jev became available), and JevError, ValueError or sqlite3.Error
    when it cannot be verified; callers treat both as "do not write"."""
    from semantic_jev import REVIEW_HELD, api_key
    from semantic_policy import BACKLOG_BUDGET_RESERVE
    from semantic_store import jev_usage_today
    _jev_window_check(config_path=cfg_path)
    used = jev_usage_today(ledger)
    cap = scfg["daily_request_budget"]
    if lane == "backlog":
        cap -= math.ceil(cap * BACKLOG_BUDGET_RESERVE)
    if ((skip_reason in ("daily_budget", "backlog_reserved") and used < cap)
            or (skip_reason == "disabled" and scfg["daily_request_budget"] > 0)
            or (skip_reason == "not_configured" and api_key())
            or (skip_reason == REVIEW_HELD and not _live_jev_held(scfg, cfg_path))
            or (skip_reason == "circuit_open" and (not circuit_open(ledger)
                or _circuit_state(ledger)["failure_class"] not in _CIRCUIT_FAILURE_CLASSES))):
        raise ValueError("semantic_skip_reason_stale")


def _live_jev_held(scfg, cfg_path) -> bool:
    """The facility review hold on Jev as the live config resolves it now."""
    if cfg_path is None:
        return scfg.get("jev_held") is True
    from mcs_util import load_config
    from semantic_policy import runtime_config
    return runtime_config(load_config(cfg_path))[0].get("jev_held") is True

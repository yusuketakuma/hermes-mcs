"""Canonical MCS execution-account binding: one pharmacy-shared account.

``mcs_account_user_id`` (positive int, top-level config) is the single
source of truth for the MCS account that collects and writes. The legacy
``stamps.account_user_id`` is read as a compatibility alias only — never
written by runtime code. A conflict between the two is a configuration
error that stops collection and stamp sending rather than guessing.
"""
from mcs_util import positive


def _positive_id(value) -> int | None:
    return value if positive(value) else None


def resolve_account(cfg) -> tuple:
    """(user_id | None, status) for the configured execution account.

    status is one of:
    - ``bound``           — canonical mcs_account_user_id only
    - ``bound_duplicate`` — both keys set to the same id (guide dedupe)
    - ``legacy_alias``    — only stamps.account_user_id (migrate guide)
    - ``alias_conflict``  — both set but different: configuration error
    - ``unbound``         — neither set
    """
    if not isinstance(cfg, dict):
        return None, "unbound"
    canonical = _positive_id(cfg.get("mcs_account_user_id"))
    stamps = cfg.get("stamps")
    legacy = _positive_id(stamps.get("account_user_id")) if isinstance(stamps, dict) else None
    if canonical is not None and legacy is not None:
        if canonical == legacy:
            return canonical, "bound_duplicate"
        return None, "alias_conflict"
    if canonical is not None:
        return canonical, "bound"
    if legacy is not None:
        return legacy, "legacy_alias"
    return None, "unbound"


def account_user_id(cfg) -> int | None:
    """The resolved execution account id, or None when unbound/conflicted."""
    user_id, status = resolve_account(cfg)
    return user_id if status in ("bound", "bound_duplicate", "legacy_alias") else None


def config_problem(cfg) -> str | None:
    """A fixed configuration error code, or None when the binding is usable."""
    _uid, status = resolve_account(cfg)
    if status == "alias_conflict":
        return "mcs_account_user_id_conflict"
    return None


def binding_warning(cfg) -> str | None:
    """A fixed migration-guide code for setups that work but should be updated."""
    _uid, status = resolve_account(cfg)
    if status == "legacy_alias":
        return "mcs_account_user_id_legacy_alias"
    if status == "bound_duplicate":
        return "mcs_account_user_id_duplicate"
    if status == "unbound":
        return "mcs_account_user_id_unbound"
    return None


def session_account_ok(adapter, cfg) -> bool | None:
    """Verify the live session against the configured execution account.

    True when the direct /users/self id matches (or nothing is bound),
    False on a proven mismatch or a conflicted binding, None when the
    account cannot be proven either way (endpoint failure or no direct
    id — writes fail their own proof in that state)."""
    user_id, status = resolve_account(cfg)
    if status == "alias_conflict":
        return False
    if user_id is None:
        return True
    try:
        from self_identity import normalize_sender_id
        profile = adapter.self_profile()
    except Exception:
        return None
    direct = normalize_sender_id(profile.get("sender_id"))
    if direct is None:
        return None
    return direct == user_id

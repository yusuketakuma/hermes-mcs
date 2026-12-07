"""Route-set membership for one transport application."""
from __future__ import annotations

TENANT_KEY = {"discord": "guild_id", "slack": "team_id", "lineworks": "team_id"}
SCOPE_KEYS = ("transport", "profile", "application_id", "channel_id")


def _text(value) -> str:
    return "" if value is None else str(value)


def base_scope(settings: dict, transport: str) -> dict:
    scope = {"transport": transport,
             "profile": settings.get("profile"),
             "application_id": settings.get("application_id"),
             "channel_id": settings.get("channel_id")}
    tenant = TENANT_KEY.get(transport)
    if tenant and settings.get(tenant):
        scope[tenant] = settings.get(tenant)
    return scope


def same_binding(route: dict, settings: dict, transport: str) -> bool:
    if not isinstance(route, dict) or route.get("transport") != transport:
        return False
    for key in ("profile", "application_id"):
        if _text(route.get(key)) != _text(settings.get(key)):
            return False
    tenant = TENANT_KEY.get(transport)
    return not tenant or _text(route.get(tenant)) == _text(settings.get(tenant))


def route_scope(route: dict, transport: str) -> dict | None:
    if not isinstance(route, dict) or not isinstance(route.get("channel_id"), str) \
            or not route["channel_id"].strip():
        return None
    scope = base_scope(route, transport)
    return scope if all(scope.get(key) not in (None, "") for key in SCOPE_KEYS) else None


def scopes(settings: dict, transport: str) -> tuple[dict, ...]:
    """Configured channel scopes for one bound app, with the legacy single
    scope as fallback when no route list was propagated."""
    base = base_scope(settings, transport)
    if "routes" not in settings:
        return (base,)
    entries = settings.get("routes")
    if not isinstance(entries, list):
        return ()
    found = []
    seen = set()
    for route in entries:
        if not same_binding(route, settings, transport):
            continue
        scope = route_scope(route, transport)
        if scope is None or scope["channel_id"] in seen:
            continue
        seen.add(scope["channel_id"])
        found.append(scope)
    return tuple(found)


def owns(settings: dict, transport: str, delivery: dict) -> bool:
    if not isinstance(delivery, dict):
        return False
    for scope in scopes(settings, transport):
        keys = (set(SCOPE_KEYS) - {"transport"}) | set(scope) | {TENANT_KEY.get(transport)}
        keys.discard(None)
        keys.discard("transport")
        if all(_text(delivery.get(key)) == _text(scope.get(key)) for key in keys):
            return True
    return False


def channel_ids(settings: dict, transport: str) -> frozenset[str]:
    return frozenset(scope["channel_id"] for scope in scopes(settings, transport)
                     if isinstance(scope.get("channel_id"), str))


def attach(settings: dict, transport: str, entries, *, default_epoch=None, route_epochs=None) -> bool:
    """Attach the bound app's route list and per-channel generations to settings.

    False means a published route list existed but no complete route belonged
    to this app, so callers keep the route list closed rather than widening it.
    """
    if not isinstance(entries, list):
        return False
    matched = []
    epochs = {}
    for route in entries:
        if not same_binding(route, settings, transport) or route_scope(route, transport) is None:
            continue
        item = dict(route)
        matched.append(item)
        channel = item.get("channel_id")
        route_id = item.get("route_id")
        epoch = default_epoch if route_id == "default" else \
            (route_epochs.get(route_id) if isinstance(route_epochs, dict) else None)
        if type(epoch) is int and epoch > 0 and isinstance(channel, str):
            epochs[channel] = epoch
    settings["routes"] = matched
    settings["route_epochs_by_channel"] = epochs
    return bool(matched)


def epoch_for_channel(settings: dict, channel_id: str):
    epochs = settings.get("route_epochs_by_channel")
    if isinstance(epochs, dict):
        return epochs.get(channel_id)
    return settings.get("route_epoch")

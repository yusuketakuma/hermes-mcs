"""Read notification scope and configuration on a borrowed connection."""
from __future__ import annotations

import json
from mcs_util import positive
from notify_outbox_contract import INTERACTIVE_KINDS  # noqa: F401

TRANSPORT_VERSIONS = {"discord": 1, "slack": 2, "lineworks": 3}
SUPPORTED_TRANSPORTS = tuple(TRANSPORT_VERSIONS)
RESTORE_BEYOND_JOURNAL_HORIZON = "restore_beyond_journal_horizon"
RESTORE_UNRESOLVABLE_PART_REASONS = (
    "restore_group_spec_unverified",
    "restore_group_surface_missing",
    "restore_group_surface_unresolvable",
)

def scope_fields(transport: str) -> tuple[str, ...]:
    return ("profile", "application_id",
            "guild_id" if transport == "discord" else "team_id", "channel_id")


def stored_scope(row) -> dict[str, str | None]:
    transport = row["transport"]
    scope = {k: row[k] for k in scope_fields(transport)}
    if transport in ("slack", "lineworks"):
        scope["transport"] = transport
    return scope


def scope_keys_allowed(scope) -> bool:
    """True when scope carries only the keys stored_scope can emit for its
    transport — that transport's scope fields plus transport itself for
    slack/lineworks. Request fields like result/remote_id are never scope keys."""
    if not isinstance(scope, dict):
        return False
    transport = scope.get("transport", "discord")
    if transport not in SUPPORTED_TRANSPORTS:
        return False
    allowed = set(scope_fields(transport))
    if transport in ("slack", "lineworks"):
        allowed.add("transport")
    return scope.keys() <= allowed


def scope_matches(card, origin) -> bool:
    origin = origin or {}
    transport = card["transport"]
    if transport not in SUPPORTED_TRANSPORTS \
            or transport != origin.get("transport", "discord"):
        return False
    if transport in ("slack", "lineworks") and "guild_id" in origin:
        return False
    if transport in ("slack", "lineworks"):
        return all(card[k] and card[k] == origin.get(k)
                   for k in scope_fields(transport))
    return all(not card[k] or card[k] == origin.get(k)
               for k in scope_fields(transport))


def card_row(db, card_id: int):
    """Read a card dict or None; borrow db without transaction or connection changes."""
    r = db.execute("SELECT * FROM notification_cards WHERE card_id=?",
                   (card_id,)).fetchone()
    return dict(r) if r is not None else None


def render_row(db, delivery_id):
    """Read the sealed render row on borrowed db; None means unknown delivery.

    Never mutate db or own its transaction/connection lifetime."""
    return db.execute(
        "SELECT * FROM notification_renders WHERE delivery_id=?",
        (delivery_id,)).fetchone()


def latest_signals(db, keys: list, project_id=None) -> dict:
    """Read key -> artifact/content from the newest signal row on borrowed db.

    Missing or invalid latest rows stay absent; older states never revive.
    """
    from signal_store import signal_content
    out = {}
    for k in keys:
        if not isinstance(k, str) or not k:
            continue
        row = db.execute(
            """SELECT artifact_id, project_id, content FROM artifacts
               WHERE kind='signal_v1' AND json_valid(meta)
                 AND json_extract(meta,'$.key')=?
               ORDER BY artifact_id DESC LIMIT 1""", (k,)).fetchone()
        if row is None:
            continue
        # The newest row is authoritative even when unreadable: do not
        # revive an older open signal after a malformed terminal transition.
        content = signal_content(row["content"], row["project_id"])
        if (content is not None
                and (project_id is None or content["project_id"] == project_id)):
            out[k] = {"artifact_id": row["artifact_id"],
                      "content": content}
    return out


def card_projects(db, render, card) -> list:
    """Read positive patient IDs from stored render/coverage, never operator input.

    Borrow db; an empty result proves no patient scope and never means unrestricted.
    """
    projects = set()
    if card is not None and positive(card["project_id"]):
        projects.add(card["project_id"])
    if render["card_id"] is not None:
        for r in db.execute(
                "SELECT coverage FROM notification_intent_cards "
                "WHERE card_id=?", (render["card_id"],)).fetchall():
            try:
                cov = json.loads(r["coverage"] or "[]")
            except (json.JSONDecodeError, TypeError):
                continue
            if card is not None and card["kind"] in ("signal", "digest"):
                sigs = latest_signals(db, [k for k in cov
                                          if type(k) is str])
                projects.update(
                    s["content"].get("project_id") for s in sigs.values())
    return sorted(p for p in projects if positive(p))


def notify_cfg(cfg: dict) -> dict:
    n = (cfg or {}).get("notify")
    return n if isinstance(n, dict) else {}


def interactive_enabled(cfg: dict) -> bool:
    return notify_cfg(cfg).get("interactive") in SUPPORTED_TRANSPORTS


def signals_notify(cfg: dict) -> bool:
    signals = (cfg or {}).get("signals")
    return isinstance(signals, dict) and signals.get("notify") is True


def active_transport(cfg) -> str:
    transport = notify_cfg(cfg).get("interactive")
    return transport if transport in SUPPORTED_TRANSPORTS else "discord"


def route_epoch(cfg: dict, route_id: str = "default") -> int:
    if route_id == "default":
        v = notify_cfg(cfg).get("route_epoch", 1)
        return v if type(v) is int and v > 0 else 1
    epochs = notify_cfg(cfg).get("route_epochs")
    if isinstance(epochs, dict):
        v = epochs.get(route_id)
        if type(v) is int and v > 0:
            return v
    return 1


def valid_route_id(route_id) -> bool:
    return isinstance(route_id, str) and bool(route_id.strip()) and len(route_id.strip()) <= 100 \
        and not any(ord(char) < 32 for char in route_id)


def route_scope(route: dict | None) -> dict | None:
    """The legacy delivery-scope shape of one canonical route."""
    if route is None:
        return None
    transport = route["transport"]
    out = {k: route[k] for k in scope_fields(transport)}
    if transport in ("slack", "lineworks"):
        out["transport"] = transport
    return out


def canonical_route(route_id, transport: str, values: dict) -> dict | None:
    """One delivery route, or None when its destination is partial or contradictory."""
    if not valid_route_id(route_id) or transport not in SUPPORTED_TRANSPORTS \
            or not isinstance(values, dict):
        return None
    out = {"route_id": route_id.strip(), "transport": transport}
    for key in scope_fields(transport):
        value = values.get(key)
        if not isinstance(value, str) or not value.strip():
            return None
        out[key] = value.strip()
    if transport in ("slack", "lineworks") and "guild_id" in values:
        return None
    return out


def default_route(cfg: dict) -> dict | None:
    """The configured legacy destination as canonical route ``default``."""
    transport = active_transport(cfg)
    return canonical_route("default", transport, notify_cfg(cfg).get(transport))


def routes(cfg: dict) -> tuple[dict, ...]:
    """Canonical delivery routes, with the legacy destination first as ``default``.

    Extra routes come from ``notify.routes``. Invalid extra entries are ignored
    here because configuration validation is the boundary that reports them;
    the legacy default keeps its exact delivery behavior either way.
    """
    found = []
    default = default_route(cfg)
    if default is not None:
        found.append(default)
    seen = {route["route_id"] for route in found}
    entries = notify_cfg(cfg).get("routes", [])
    if not isinstance(entries, list):
        return tuple(found)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        route_id = entry.get("route_id")
        if not isinstance(route_id, str) or route_id.strip() in seen:
            continue
        route = canonical_route(route_id, entry.get("transport"), entry)
        if route is not None:
            found.append(route)
            seen.add(route["route_id"])
    return tuple(found)


def route_by_id(cfg: dict, route_id) -> dict | None:
    """The configured canonical route with this exact id, or None."""
    if not isinstance(route_id, str):
        return None
    wanted = route_id.strip()
    return next((route for route in routes(cfg) if route["route_id"] == wanted), None)


def delivery_scope(cfg: dict) -> dict | None:
    """The notification destination the runner addresses — all four fields
    required; a partial scope is a config error, never a fallback."""
    return route_scope(default_route(cfg))


def retired_transports(cfg) -> tuple[str, ...]:
    """Transports no longer selected by notify.interactive: their
    unsettled rows stay recorded (never auto-settled — a granted send
    may be remote) but no longer count as live delivery work. Without a
    config (None) nothing is treated as retired."""
    if cfg is None or not interactive_enabled(cfg):
        return ()
    active = active_transport(cfg)
    return tuple(t for t in SUPPORTED_TRANSPORTS if t != active)


# Compatibility for a running gateway that still holds v1.3.3 code and lazily
# imports these names from their old home (added in v1.3.4); new code imports
# the owning module directly. Remove in v1.4.0.
_MOVED = {
    **dict.fromkeys((
        "OUTBOX_PENDING_WHERE", "PENDING_ATTENTION_S", "RESEAT_REASONS",
        "_delivery_completion", "_delivery_latency", "_incomplete_part_rows",
        "_pending_reason", "active_incomplete_part_rows", "health_cards",
        "incomplete_parts_health", "layout_migration_counts", "pending_breakdown",
        "unresolved_length_deliveries"), "notify_delivery_health"),
    **dict.fromkeys((
        "ATTACHMENT_IDENTITY_WITNESS_SQL", "BODY_COVERAGE_WITNESS_SQL", "_LENGTH_ERRORS",
        "_attachment_identity_witness_proofs", "_body_render_identity",
        "_body_witness_proofs", "body_coverage_witness"), "notify_body_coverage"),
}


def __getattr__(name):
    module = _MOVED.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib
    return getattr(importlib.import_module(module), name)


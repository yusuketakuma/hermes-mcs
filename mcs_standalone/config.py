"""Validate standalone scopes and explicitly supplied private credentials."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat

import mcs_util
import safe_io

from mcs_runtime import mode
from mcs_config import validate_notify, validate_standalone_scope
import summary_schedule
import notify_scope
import chat_destination

TOKENS = {"discord": ("DISCORD_BOT_TOKEN",), "slack": ("SLACK_BOT_TOKEN",)}
SOCKET_TOKEN = "SLACK_APP_TOKEN"


class ConfigError(ValueError):
    """A fixed local error code, safe to report before connecting."""


def load(root):
    try:
        path = Path(root).expanduser().resolve() / "config.json"
        limit = mcs_util.CONFIG_MAX_BYTES
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with safe_io.fdopen_owned(fd, "rb") as stream:
            st = os.fstat(stream.fileno())
            # one fd for the checks and the read: no stat/read swap window
            if (not stat.S_ISREG(st.st_mode) or st.st_mode & 0o022
                    or st.st_size > limit):
                raise ValueError
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError
        cfg = mcs_util.parse_config(raw)
        if not isinstance(cfg, dict):
            raise ValueError
    except (OSError, ValueError, TypeError, RecursionError, UnicodeError):
        raise ConfigError("standalone_configuration_invalid") from None
    try:
        selected = mode(cfg)
    except ValueError:
        raise ConfigError("standalone_configuration_invalid") from None
    if selected != "standalone":
        raise ConfigError("runtime_mode_not_standalone")
    notify = cfg.get("notify", {})
    if (not isinstance(notify, dict) or validate_notify(notify)
            or validate_standalone_scope(cfg)):
        raise ConfigError("standalone_configuration_invalid")
    for target in text_targets(cfg):
        if target and target not in ("local", "off") and not str(target).startswith("lineworks:"):
            channel(cfg, target)
    return cfg


def text_targets(cfg) -> list:
    """Every destination the operator configured for text sends: patient, system and まとめ配信."""
    return [cfg.get("notify_target"), cfg.get("notify_system_target"), summary_schedule.target(cfg)]


def interactive(cfg):
    value = (cfg.get("notify") or {}).get("interactive")
    return value if value in TOKENS else None


def channel(cfg, target):
    configured = {v.strip() for v in text_targets(cfg) if isinstance(v, str)}
    if not isinstance(target, str) or target.strip() not in configured:
        raise ConfigError("destination_not_configured")
    transport, _, channel_id = target.strip().partition(":")
    if (transport not in TOKENS or not channel_id
            or transport == "discord" and not channel_id.isdecimal()
            or transport == "slack" and not re.fullmatch(r"[CGD][A-Z0-9]{8,}", channel_id)):
        raise ConfigError("destination_invalid")
    return transport, channel_id


def transports(root):
    cfg = load(root)
    notify = cfg.get("notify", {})
    found = set()
    active = notify.get("interactive") if isinstance(notify, dict) else None
    if active in {"slack", "discord", "lineworks"}:
        found.add(active)
    for target in text_targets(cfg):
        if isinstance(target, str) and target and target not in ("local", "off"):
            transport, separator, _ = target.partition(":")
            if not separator or transport not in {"slack", "discord", "lineworks"}:
                raise ValueError("standalone_destination_invalid")
            found.add(transport)
    return tuple(sorted(found))


def connector_settings(root, transport, *, require_interactive=True, target=None):
    if transport not in TOKENS:
        raise ValueError("standalone_transport_invalid")
    root = Path(root).expanduser().resolve()
    cfg = load(root)
    notify = cfg.get("notify")
    if not isinstance(notify, dict) or validate_notify({**notify, "interactive": transport}):
        raise ValueError("standalone_scope_invalid")
    if require_interactive and notify.get("interactive") != transport:
        raise ValueError("standalone_interactive_not_selected")
    scope = notify.get(transport)
    if not isinstance(scope, dict):
        raise ValueError("standalone_scope_invalid")
    users = scope.get("allowed_user_ids", [])
    projects = scope.get("project_ids", [])
    automatic = scope.get("project_ids_auto", False)
    roles = scope.get("allowed_role_ids", [])
    if (not isinstance(users, list)
            or not all(isinstance(v, str) and v.strip() == v and v and "\x00" not in v for v in users)
            or not isinstance(projects, list)
            or not all(type(v) is int and 0 < v < 2**63 for v in projects)
            or type(automatic) is not bool
            or not isinstance(roles, list)
            or not all(isinstance(v, str) and v.isdecimal() and int(v) > 0 for v in roles)
            or (require_interactive and (not users or not (projects or automatic)))):
        raise ValueError("standalone_grants_invalid")
    if transport == "discord" and scope["guild_id"] in roles:
        raise ValueError("standalone_everyone_role_forbidden")
    channel_id = scope["channel_id"]
    if target is not None and target != f"{transport}:{channel_id}":
        try:
            selected, channel_id = channel(cfg, target)
        except ConfigError:
            raise ValueError(f"{transport}_destination_not_configured") from None
        if selected != transport:
            raise ValueError("standalone_destination_invalid")
    tenant = "guild_id" if transport == "discord" else "team_id"
    route_entries = [dict(route) for route in notify_scope.routes(cfg)
                     if route["transport"] == transport
                     and all(str(route.get(key) or "") == str(scope.get(key) or "")
                             for key in ("profile", "application_id", tenant))]
    route_epochs = {route["channel_id"]: notify_scope.route_epoch(cfg, route["route_id"])
                    for route in route_entries}
    route_channels = frozenset(route_epochs)
    patient_targets = {chat_destination.target_identity(value)
                       for value in (cfg.get("notify_target"),
                                     summary_schedule.configured_target(cfg))}
    target_key = chat_destination.target_identity(target)
    patient_bearing = (target is None or target_key in patient_targets
                       or target_key != chat_destination.target_identity(
                           cfg.get("notify_system_target")))
    return {**scope, "runtime_mode": "standalone", "transport": transport,
            "patient_bearing": patient_bearing,
            "channel_id": channel_id,
            "routes": route_entries, "route_epochs_by_channel": route_epochs,
            "data_root": str(root / "data"), "route_epoch": notify.get("route_epoch", 1),
            "snapshot": str(root / "data/snapshots/ledger-snapshot.db"),
            "inbox": str(root / "data/cmd"),
            "allowed_chat_ids": (frozenset(scope["allowed_chat_ids"]) if scope.get("allowed_chat_ids") else frozenset([scope["channel_id"]]) | route_channels),
            "allowed_user_ids": frozenset(users), "allowed_role_ids": frozenset(roles),
            "project_ids": frozenset(projects), "project_ids_auto": automatic}


def credentials_path(root, transport):
    if transport not in {"slack", "discord"}:
        raise ValueError("standalone_transport_invalid")
    return Path(root).expanduser().resolve() / "data" / f"{transport}-credentials.json"


def validate_credentials(value, transport):
    fields = {"bot_token", "app_token"} if transport == "slack" else {"bot_token"}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("standalone_credentials_invalid")
    for key in fields:
        secret = value[key]
        if (not isinstance(secret, str) or not 10 <= len(secret) <= 4096
                or not secret.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in secret)):
            raise ValueError("standalone_credentials_invalid")
    if transport == "slack" and (not value["bot_token"].startswith("xoxb-")
                                  or not value["app_token"].startswith("xapp-")):
        raise ValueError("standalone_credentials_invalid")
    return value




def _env_tokens(root, transport, *, socket=False):
    try:
        raw = safe_io.read_private_bytes(Path(root).expanduser().resolve() / ".env", 65536)
    except FileNotFoundError:
        raise ConfigError("credentials_missing") from None
    except (OSError, ValueError):
        raise ConfigError("env_file_permissions") from None
    try:
        values = {}
        for line in raw.decode("utf-8").splitlines():
            key, sep, value = line.partition("=")
            if not sep or key in values:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = json.loads(value) if value[0] == '"' else value[1:-1]
            values[key] = value
        keys = TOKENS[transport] + ((SOCKET_TOKEN,) if socket and transport == "slack" else ())
        out = {key: values.get(key) for key in keys}
        if not all(out.values()):
            raise ConfigError("credentials_missing")
        if not all(isinstance(v, str) and 1 <= len(v) <= 4096 and v.isascii()
                   and all(32 < ord(c) < 127 for c in v) for v in out.values()):
            raise ValueError
        if transport == "slack" and (not out["SLACK_BOT_TOKEN"].startswith("xoxb-")
                or not out.get(SOCKET_TOKEN, "xapp-").startswith("xapp-")):
            raise ValueError
        return out
    except ConfigError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ConfigError("credentials_invalid") from None


def tokens(root, transport, *, socket=False):
    path = credentials_path(root, transport)
    if not os.path.lexists(path):
        return _env_tokens(root, transport, socket=socket)
    value = load_credentials(root, transport)
    out = {TOKENS[transport][0]: value["bot_token"]}
    if socket and transport == "slack":
        out[SOCKET_TOKEN] = value["app_token"]
    return out


def load_credentials(root, transport):
    path = credentials_path(root, transport)
    if not os.path.lexists(path):
        values = _env_tokens(root, transport, socket=transport == "slack")
        mapped = {"bot_token": values[TOKENS[transport][0]]}
        if transport == "slack":
            mapped["app_token"] = values[SOCKET_TOKEN]
        return validate_credentials(mapped, transport)
    try:
        raw = safe_io.read_private_bytes(path)
        return validate_credentials(json.loads(raw.decode("utf-8")), transport)
    except (OSError, ValueError, TypeError, RecursionError, UnicodeError):
        raise ConfigError("standalone_credentials_invalid") from None

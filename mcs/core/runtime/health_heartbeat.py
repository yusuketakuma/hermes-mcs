"""Resolve and send the configured external liveness heartbeat."""
from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
import re
import time
from urllib.parse import urlsplit

import bounded_http

HEARTBEAT_TIMEOUT_S = 5.0
MAX_HEARTBEAT_URL_BYTES = 2048
HEARTBEAT_FAILURE_REASONS = frozenset({
    "timeout", "connection_refused", "transport", "redirect_refused",
    "http_status", "invalid_config"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_HEX = frozenset("0123456789abcdefABCDEF")
_URL_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    "-._~:/?@!$&'()*+,;=%[]")


def _hostname_valid(host: str) -> bool:
    """RFC host name or IP literal, without implementation-specific URL leniency."""
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if len(host) > 253:
        return False
    if host.endswith("."):
        host = host[:-1]
    return bool(host) and all(_HOST_LABEL.fullmatch(label) for label in host.split("."))


def _percent_encoding_valid(value: str) -> bool:
    position = 0
    while (position := value.find("%", position)) != -1:
        if (position + 2 >= len(value)
                or value[position + 1] not in _HEX
                or value[position + 2] not in _HEX):
            return False
        position += 3
    return True


@dataclass(frozen=True, repr=False)
class HeartbeatTarget:
    """One explicitly configured heartbeat endpoint; method and timeout stay fixed."""
    url: str
    method: str = field(default="GET", init=False)
    timeout_s: float = field(default=HEARTBEAT_TIMEOUT_S, init=False)

    def __repr__(self) -> str:
        return "HeartbeatTarget(<redacted>)"


def heartbeat_url_problem(value) -> str | None:
    """Fixed validation failure for health.heartbeat_url, or None when valid."""
    if not isinstance(value, str):
        return "not_string"
    if not value or value != value.strip():
        return "blank_or_padded"
    try:
        value.encode("ascii")
    except UnicodeEncodeError:
        return "non_ascii"
    if len(value.encode("ascii")) > MAX_HEARTBEAT_URL_BYTES:
        return "too_long"
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return "whitespace_or_control"
    if "#" in value:
        return "fragment_not_allowed"
    if any(char not in _URL_CHARS for char in value):
        return "invalid_url_character"
    try:
        parts = urlsplit(value)
        parts.port  # raises for a non-numeric or out-of-range port
    except ValueError:
        return "bad_syntax"
    if parts.scheme not in ("http", "https"):
        return "scheme_not_allowed"
    if parts.port is not None and not 1 <= parts.port <= 65535:
        return "bad_syntax"
    if not parts.hostname:
        return "host_missing"
    if not _hostname_valid(parts.hostname):
        return "host_invalid"
    if not _percent_encoding_valid(value):
        return "bad_percent_escape"
    if parts.username is not None or parts.password is not None:
        return "credentials_not_allowed"
    if parts.scheme == "http" and parts.hostname not in _LOOPBACK_HOSTS:
        return "http_not_loopback"
    return None


def configured_target(cfg) -> HeartbeatTarget | None:
    """The single interpretation point for the heartbeat destination.

    The interim URL setting and a future central-monitoring destination must
    both resolve here, so collection code never grows its own endpoint rules.
    None means intentionally disabled; an invalid configured value raises a
    fixed-code ValueError without copying the URL into the exception.
    """
    if not isinstance(cfg, dict) or not isinstance(cfg.get("health"), dict):
        return None
    if "heartbeat_url" not in cfg["health"] or cfg["health"]["heartbeat_url"] is None:
        return None
    value = cfg["health"]["heartbeat_url"]
    problem = heartbeat_url_problem(value)
    if problem is not None:
        raise ValueError("heartbeat_url_" + problem)
    return HeartbeatTarget(value)


def _failure(reason: str) -> dict:
    return {"state": "failed", "reason": reason, "at": time.time()}


def send_heartbeat(target: HeartbeatTarget, *, deadline: float | None = None) -> dict:
    """Send one bodyless GET and return URL-free outcome evidence.

    The exact configured URL is the transport allowlist entry. No patient
    data, counts, host name, or local path is added to the request or result.
    Redirects are refusals even though the bounded worker does not follow them.
    """
    if target.method != "GET" or heartbeat_url_problem(target.url) is not None:
        return _failure("invalid_config")
    try:
        status, _headers, _body = bounded_http.bounded_http_request(
            target.url, target.method, None, target.timeout_s,
            api_key=None, deadline=deadline,
            allowed_endpoints=(target.url,), allow_unauthenticated=True)
    except TimeoutError:
        return _failure("timeout")
    except ConnectionRefusedError:
        return _failure("connection_refused")
    except (OSError, TypeError, ValueError, RecursionError):
        return _failure("transport")
    except Exception:  # a heartbeat exception must never stop collection
        return _failure("transport")
    if 200 <= status < 300:
        return {"state": "sent", "at": time.time()}
    if 300 <= status < 400:
        return _failure("redirect_refused")
    return _failure("http_status")


def send_configured_heartbeat(cfg, *, deadline: float | None = None) -> dict | None:
    """Send the configured heartbeat, or None when no destination is set."""
    try:
        target = configured_target(cfg)
    except ValueError:
        return _failure("invalid_config")
    if target is None:
        return None
    return send_heartbeat(target, deadline=deadline)

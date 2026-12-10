"""Slack render/state directories beside the shared MCS command inbox."""
from __future__ import annotations

from adapters.common import paths


def notify_dirs(root: str) -> dict[str, str]:
    return paths.transport_notify_dirs(root, "slack")


def ensure_dirs(root: str) -> dict[str, str]:
    return paths.ensure_dirs(root, notify_dirs(root))

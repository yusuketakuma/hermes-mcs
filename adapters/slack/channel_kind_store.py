"""Persist Slack channel-kind observations without message or channel content."""
from __future__ import annotations

import json
import os
import time

from adapters.common.paths import atomic_write

FILE_NAME = "channel_kinds.json"
KINDS = {"public", "private", "dm", "external_shared", "unverified"}


def write_channel_kinds(root, kinds) -> None:
    """Overwrite the kind snapshot for opaque Slack channel IDs under the data root."""
    if not isinstance(root, str) or not root.strip() or "\x00" in root:
        return
    now = time.time()
    channels = {}
    for channel_id, kind in sorted((kinds or {}).items()):
        if isinstance(channel_id, str) and channel_id and kind in KINDS:
            channels[channel_id] = {"kind": kind, "observed_at": now}
    state = os.path.join(root, "slack_state")
    os.makedirs(state, mode=0o700, exist_ok=True)
    raw = json.dumps({"version": 1, "updated_at": now, "channels": channels},
                     ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    atomic_write(os.path.join(state, FILE_NAME), raw, mode=0o600)

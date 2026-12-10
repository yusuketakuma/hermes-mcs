"""Canonical notification spool layout owned by the runner side."""
from __future__ import annotations

import os

# transport -> its render/state dirs under the MCS data root
TRANSPORT_SUBDIRS = {"discord": ("discord_render", "discord_state"),
                     "slack": ("slack_render", "slack_state"),
                     "lineworks": ("lineworks_render", "lineworks_state")}
SHARED_SUBDIRS = {"flags": "flags", "cmd_int": "cmd_int",
                  "cmd_results": "cmd_results"}


def transport_notify_dirs(root: str, transport: str) -> dict[str, str]:
    render, state = TRANSPORT_SUBDIRS[transport]
    return {"render": os.path.join(root, render),
            "state": os.path.join(root, state),
            **{key: os.path.join(root, name) for key, name in SHARED_SUBDIRS.items()}}


def runner_notify_dirs(root: str) -> dict[str, str]:
    """Every runner-owned notification spool dir in the runner's canonical key order."""
    out = {}
    for transport in ("discord", "slack", "lineworks"):
        render, state = TRANSPORT_SUBDIRS[transport]
        out[render] = os.path.join(root, render)
        out[state] = os.path.join(root, state)
    for name in (*SHARED_SUBDIRS.values(), "restore_specs"):
        out[name] = os.path.join(root, name)
    return out

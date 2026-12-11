"""Shared filesystem plumbing for the card worker.

Directory layout under the configured MCS data root, the runner's
filename sanitize rule for cmd_results, and the DB-free view of
runner-published flags — never trusting a path that does not sit
under the configured data root.
"""
from __future__ import annotations

import fcntl
import os
import hashlib
import tempfile
from contextlib import nullcontext, suppress
from pathlib import Path

# transport -> its render/state dirs under the MCS data root. Keep this table in
# sync with mcs/notify/notify_spool_layout.py; neither side may import the other.
TRANSPORT_SUBDIRS = {"discord": ("discord_render", "discord_state"),
                     "slack": ("slack_render", "slack_state"),
                     "lineworks": ("lineworks_render", "lineworks_state")}
SHARED_SUBDIRS = {"flags": "flags", "cmd_int": "cmd_int",
                  "cmd_results": "cmd_results"}

# short key -> on-disk dir under the MCS data root
SUBDIRS = {"render": TRANSPORT_SUBDIRS["discord"][0],
           "state": TRANSPORT_SUBDIRS["discord"][1], **SHARED_SUBDIRS}


def data_root(settings: dict) -> str:
    """The configured MCS data dir holding the five worker dirs."""
    root = settings.get("data_root")
    if not isinstance(root, str) or not root.strip() or "\x00" in root:
        raise ValueError("data_root")
    return root


def transport_notify_dirs(root: str, transport: str) -> dict[str, str]:
    render, state = TRANSPORT_SUBDIRS[transport]
    return {"render": os.path.join(root, render),
            "state": os.path.join(root, state),
            **{key: os.path.join(root, name) for key, name in SHARED_SUBDIRS.items()}}


def notify_dirs(root: str) -> dict[str, str]:
    return transport_notify_dirs(root, "discord")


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


def ensure_dirs(root: str, dirs: dict[str, str] | None = None
                ) -> dict[str, str]:
    """Create the worker-owned state dir; the runner-owned ones must
    already exist. ``dirs`` lets a transport pass its own layout."""
    out = notify_dirs(root) if dirs is None else dirs
    os.makedirs(out["state"], mode=0o700, exist_ok=True)
    for key in ("render", "cmd_int", "cmd_results", "flags"):
        # runner-owned dirs must already exist; a missing dir means the
        # deployment is not provisioned — surface it, never create a
        # host-like path by accident
        if not os.path.isdir(out[key]):
            raise FileNotFoundError(out[key])
    return out


def safe_name(command_id) -> str:
    """cmd_results filenames follow the runner's sanitize rule."""
    return ("".join(c if c.isalnum() or c in "._-" else "_"
                    for c in str(command_id))[:120] or "unknown")


def fsync_file(fd: int) -> None:
    """Flush one file's data and metadata to stable storage.

    macOS's fsync does not force the drive's own flush; F_FULLFSYNC does.
    Platforms without it, or a filesystem rejecting the fcntl, keep fsync."""
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(fd, full)
            return
        except OSError:
            pass
    os.fsync(fd)


def fsync_dir(d: str) -> None:
    """Make a directory's entries (a new or renamed name) durable."""
    dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def atomic_write(path: str, raw: bytes, tmp_prefix: str = ".atomic-",
                 mode: int | None = None, dir_fsync: bool = True) -> str:
    """tmp -> fsync -> [chmod] -> os.replace -> [dir fsync]: readers see
    the whole old file or the whole new one, and a mid-write crash
    leaves no torn file (the tmp file is unlinked on failure).
    Returns ``path``."""
    # Core stays unloaded while importing adapters or plugins. Resolve its stdlib-only
    # owned-FD handoff before acquiring a temporary descriptor.
    from . import mcs_api
    mcs_api.bootstrap()
    from safe_io import fdopen_owned

    fd, tmp = tempfile.mkstemp(prefix=tmp_prefix, suffix=".tmp",
                               dir=os.path.dirname(path))
    try:
        with fdopen_owned(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
        if dir_fsync:
            fsync_dir(os.path.dirname(path))
    except OSError:
        with suppress(OSError):
            os.unlink(tmp)
        raise
    return path


def publish_exclusive(path, raw: bytes, *, tmp_prefix: str,
                      guard=nullcontext) -> None:
    """Publish a private file at a new ``path`` that is never overwritten:
    tmp -> fsync -> (inside ``guard()``) os.link -> dir fsync. ``guard`` lets
    the caller recheck its preconditions, or hold its own lock, around the
    link. Unlike ``atomic_write`` and ``safe_io.publish_new_bytes``, a failed
    staging unlink propagates: a leftover secret copy must fail the caller."""
    from . import mcs_api
    mcs_api.bootstrap()
    from safe_io import fdopen_owned

    parent = str(Path(path).parent)
    fd, temporary = tempfile.mkstemp(prefix=tmp_prefix, dir=parent)
    try:
        with fdopen_owned(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        with guard():
            os.link(temporary, path)
            fsync_dir(parent)
    finally:
        os.unlink(temporary)


def read_result(results_dir: str, command_id: str) -> dict | None:
    path = os.path.join(results_dir, safe_name(command_id) + ".json")
    try:
        with open(path, "rb") as handle:
            if os.fstat(handle.fileno()).st_size > 64 * 1024:
                return None
            import json
            data = json.loads(handle.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except (OSError, ValueError, RecursionError):
        return None


def read_flags(root: str) -> dict:
    """Read effective flags and hold immediately when a restore marker appears."""
    import json
    path = os.path.join(root, "flags", "notify.json")
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read().decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    # A restore writes its durable marker before it can publish flags.
    # Previously granted cards and dependent parts must see that hold too.
    if restore_marker_present(root):
        data["restore_pending"] = True
    # Unreleased restore holds ride beside the flags file so the
    # pre-send check can freeze one delivery without touching its
    # spec — the spec stays as reconcile evidence.
    try:
        with open(os.path.join(root, "flags", "restore_holds.json"),
                  "rb") as handle:
            held = json.loads(handle.read().decode("utf-8"))
        if isinstance(held, dict) \
                and isinstance(held.get("held_delivery_ids"), list):
            data["held_delivery_ids"] = held["held_delivery_ids"]
        else:
            data["restore_holds_unreadable"] = True
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError):
        # an unreadable hold list cannot name its frozen deliveries —
        # the pre-send check must fail closed rather than guess
        data["restore_holds_unreadable"] = True
    return data


def _route_scope_matches(route: dict, scope: dict, transport: str) -> bool:
    for key in ("profile", "application_id", "channel_id"):
        if str(route.get(key) or "") != str(scope.get(key) or ""):
            return False
    tenant = "guild_id" if transport == "discord" else "team_id"
    return str(route.get(tenant) or "") == str(scope.get(tenant) or "")


def route_open(flags: dict, transport: str, epoch=None, *,
               check_epoch: bool = True, int_epoch: bool = False,
               default_transport: str | None = None, scope: dict | None = None) -> bool:
    """Whether effective flags still route interactive cards to transport.

    The transports differ only in the options: Discord treats a missing
    transport as its own, Slack/Discord actions skip the epoch check when
    no route_epoch is configured, and the delivery worker also requires an
    int epoch on the flags. A runner that publishes ``routes`` scopes the
    same check to the exact route when the caller supplies its delivery
    scope; older flags keep the single-route comparison byte-compatible.
    """
    if flags.get("interactive") is not True or flags.get("restore_pending"):
        return False
    if "routes" in flags:
        entries = flags.get("routes")
        if not isinstance(entries, list):
            return False
        epochs = flags.get("route_epochs")
        matching = 0
        epoch_matches = False
        for route in entries:
            if not isinstance(route, dict) or route.get("transport") != transport:
                continue
            if scope is not None and not _route_scope_matches(route, scope, transport):
                continue
            matching += 1
            if not check_epoch:
                return True
            route_epoch = epochs.get(route.get("route_id")) if isinstance(epochs, dict) else None
            if route_epoch is None and route.get("route_id") == "default":
                route_epoch = flags.get("route_epoch")
            if (not int_epoch or type(route_epoch) is int) and route_epoch == epoch:
                epoch_matches = True
        # A destination duplicated under two route ids cannot be tied back to
        # one generation on the rollback-compatible wire format; fail closed.
        return matching == 1 and epoch_matches
    flag_epoch = flags.get("route_epoch")
    return (flags.get("transport", default_transport) == transport
            and (not check_epoch
                 or ((not int_epoch or type(flag_epoch) is int)
                     and flag_epoch == epoch)))


def restore_marker_present(root: str) -> bool:
    """True when ``restore_pending.json`` exists or cannot be ruled out
    (fail closed: any lstat error other than absence counts as present)."""
    try:
        os.lstat(os.path.join(root, "restore_pending.json"))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def read_verified_attachment(path: str | None, part: dict,
                             root: str | None = None) -> bytes | None:
    """Return the sealed bytes once, bounded by the collector's 64 MiB
    limit. With ``root`` (the MCS data root, ``settings["data_root"]``)
    the file must resolve — symlinks followed — inside
    ``<root>/attachments``, the dir the standalone senders confine to."""
    size = part.get("bytes")
    if (not path or not part.get("sha256") or type(size) is not int
            or not 0 <= size <= 64 * 1024 * 1024):
        return None
    try:
        real = Path(path).resolve(strict=True)
        if root is not None and not real.is_relative_to(
                Path(root).expanduser().resolve() / "attachments"):
            return None
        with open(real, "rb") as stream:
            if os.fstat(stream.fileno()).st_size != size:
                return None
            blob = stream.read(size + 1)
    except (OSError, ValueError):
        return None
    if len(blob) != size or hashlib.sha256(blob).hexdigest() != part["sha256"]:
        return None
    return blob

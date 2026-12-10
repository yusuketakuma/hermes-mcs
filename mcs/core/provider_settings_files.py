"""Verified filesystem primitives for provider-specific configuration."""
from __future__ import annotations

import fcntl
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
import uuid

from mcs_util import CONFIG_MAX_BYTES, strict_json
from safe_io import create_exclusive, fdopen_owned

from provider_settings_model import ALIAS_CONFIG_MAX_BYTES


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)

class _RootHandle:
    def __init__(self, path):
        self.path = Path(os.path.abspath(path))
        self.parent_fd = self.fd = None
        try:
            self.parent_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            parent = os.fstat(self.parent_fd)
            self.parent_identity = _directory_anchor(parent)
            named = os.stat(self.path.name, dir_fd=self.parent_fd, follow_symlinks=False)
            self.link = None
            if stat.S_ISLNK(named.st_mode):
                if (named.st_uid != os.getuid() or parent.st_uid != os.getuid()
                        or parent.st_mode & 0o022):
                    raise ValueError("provider_directory_invalid")
                self.link = {"identity": _identity(named),
                             "text": os.readlink(self.path.name, dir_fd=self.parent_fd)}
            elif not stat.S_ISDIR(named.st_mode):
                raise ValueError("provider_directory_invalid")
            flags = os.O_RDONLY | os.O_DIRECTORY
            if self.link is None:
                flags |= os.O_NOFOLLOW
            try:
                self.fd = os.open(self.path.name, flags, dir_fd=self.parent_fd)
            except FileNotFoundError:
                raise ValueError("provider_directory_invalid") from None
            info = os.fstat(self.fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError("provider_directory_invalid")
            self.identity = _identity(info)
            self.check()
        except BaseException:
            self.close()
            raise

    def check(self):
        parent = os.fstat(self.parent_fd)
        named_parent = os.stat(self.path.parent)
        named = os.stat(self.path.name, dir_fd=self.parent_fd, follow_symlinks=False)
        target = os.stat(self.path.name, dir_fd=self.parent_fd)
        held = os.fstat(self.fd)
        if (_directory_anchor(parent) != self.parent_identity
                or _directory_anchor(named_parent) != self.parent_identity
                or _directory_anchor(held) != self.identity[:4]
                or _directory_anchor(target) != self.identity[:4]):
            raise ValueError("provider_snapshot_changed")
        if self.link is None:
            if _directory_anchor(named) != self.identity[:4]:
                raise ValueError("provider_snapshot_changed")
        elif (_identity(named) != self.link["identity"]
              or os.readlink(self.path.name, dir_fd=self.parent_fd) != self.link["text"]
              or _identity(os.stat(self.path.name, dir_fd=self.parent_fd, follow_symlinks=False))
              != self.link["identity"]):
            raise ValueError("provider_snapshot_changed")
        if (_directory_anchor(os.stat(self.path.name, dir_fd=self.parent_fd)) != self.identity[:4]
                or _directory_anchor(os.stat(self.path.parent)) != self.parent_identity):
            raise ValueError("provider_snapshot_changed")

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if self.parent_fd is not None:
            os.close(self.parent_fd)
            self.parent_fd = None

def _directory(parent, name, *, private=False):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    info = os.fstat(fd)
    if (info.st_uid != os.getuid() or info.st_mode & 0o022
            or private and stat.S_IMODE(info.st_mode) != 0o700):
        os.close(fd)
        raise ValueError("provider_directory_invalid")
    return fd

def _read_file(parent, name, *, private=True, limit=CONFIG_MAX_BYTES):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return None, None
    with fdopen_owned(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode)
                or private and (before.st_uid != os.getuid()
                    or stat.S_IMODE(before.st_mode) != 0o600 or before.st_nlink != 1)
                or before.st_size > limit):
            raise ValueError("provider_file_invalid")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        path_info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if len(raw) > limit or _identity(before) != _identity(after) or _identity(after) != _identity(path_info):
            raise ValueError("provider_file_changed")
        return raw, {"identity": _identity(after), "sha256": hashlib.sha256(raw).hexdigest()}

def _document(raw):
    if raw is None:
        raise ValueError("provider_file_missing")
    try:
        value = strict_json(raw.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError("provider_json_invalid") from None
    if not isinstance(value, dict):
        raise ValueError("provider_json_invalid")
    return value

def _must_be_absent(parent, name):
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError("provider_settings_changed")

def _config_presence(root_fd):
    try:
        info = os.stat("config.json", dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("provider_file_invalid")
    return _identity(info)

_PROVIDER_NAMESPACE = frozenset({
    ".provider-settings-authority.json", ".provider-settings-pending.json",
    "provider_settings"})

def _provider_namespace(data_fd):
    """data/ entries that can change the provider-settings decision — runtime
    churn of unrelated entries never invalidates a read."""
    names = set()
    with os.scandir(data_fd) as entries:
        for index, entry in enumerate(entries):
            if index >= 100000:
                raise ValueError("provider_artifact_scan_limit")
            name = entry.name
            if name in _PROVIDER_NAMESPACE or name.startswith(
                    (".provider-settings-backup-", ".provider-settings-stage-")):
                names.add(name)
    return frozenset(names)

def _write_new(parent, name, raw, *, limit=CONFIG_MAX_BYTES):
    fd = create_exclusive(name, 0o600, dir_fd=parent)
    with fdopen_owned(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    os.fsync(parent)
    actual, snapshot = _read_file(parent, name, limit=limit)
    if actual != raw:
        raise ValueError("provider_readback_failed")
    return snapshot

def _replace(parent, name, raw, stage_fd, expected, moved_name, moved, private, limit):
    if raw is not None:
        temporary = "new-" + uuid.uuid4().hex
        _write_new(stage_fd, temporary, raw, limit=limit)
    if expected is not None:
        os.rename(name, moved_name, src_dir_fd=parent, dst_dir_fd=stage_fd)
        os.fsync(parent)
        os.fsync(stage_fd)
        _, captured = _read_file(stage_fd, moved_name, private=private, limit=limit)
        # Rename can update ctime. The inode, other attributes and bytes must
        # still match the snapshot, so an intervening writer is retained and held.
        if (captured is None or captured["identity"][:7] != expected["identity"][:7]
                or captured["sha256"] != expected["sha256"]):
            raise ValueError("provider_snapshot_changed")
        moved.append((moved_name, captured, private))
    if raw is None:
        _must_be_absent(parent, name)
        return None
    # A late old writer may create the destination after the rename. Never
    # overwrite it; the pending receipt keeps all new readers held.
    os.link(temporary, name, src_dir_fd=stage_fd, dst_dir_fd=parent, follow_symlinks=False)
    os.unlink(temporary, dir_fd=stage_fd)
    os.fsync(stage_fd)
    os.fsync(parent)
    actual, snapshot = _read_file(parent, name, limit=limit)
    if actual != raw:
        raise ValueError("provider_readback_failed")
    return snapshot

def _directory_anchor(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid)

def _verify_lock(root, lock_fd, *, root_fd=None):
    if type(lock_fd) is not int or lock_fd < 0:
        raise ValueError("provider_lock_invalid")
    info = os.fstat(lock_fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size):
        raise ValueError("provider_lock_invalid")
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    name = "config.json.edit.lock" if root_fd is not None else str(root / "config.json") + ".edit.lock"
    if _identity(info) != _identity(os.stat(name, dir_fd=root_fd, follow_symlinks=False)):
        raise ValueError("provider_lock_invalid")

def _drop_staged_originals(data_fd, stage_fd, operation, hashes, pruned):
    """After publication, retain the independent recovery copy and the change record."""
    for name, digest in hashes.items():
        if digest is None:
            continue
        limit = ALIAS_CONFIG_MAX_BYTES if name == "config" else CONFIG_MAX_BYTES
        _, backup = _read_file(data_fd, ".provider-settings-backup-" + operation + "-" + name + ".bin",
                               limit=limit)
        _, original = _read_file(stage_fd, name, private=name != "config", limit=limit)
        if backup is None or backup["sha256"] != digest or original is not None and original["sha256"] != digest:
            raise ValueError("provider_backup_invalid")
        if original is not None:
            pruned.add(name)
            os.unlink(name, dir_fd=stage_fd)
    os.fsync(stage_fd)

@contextmanager
def _edit_lock_at(root, expected):
    from config_edit import ConfigConflict

    handle = _RootHandle(root)
    fd = None
    try:
        if (handle.identity[:4] != expected.get("root", ())[:4]
                or handle.link != expected.get("root_link")):
            raise ValueError("provider_snapshot_changed")
        handle.check()
        fd = os.open("config.json.edit.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=handle.fd)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size):
            raise ValueError("config_lock_invalid")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ConfigConflict("config_busy") from None
        handle.check()
        if _identity(os.stat("config.json.edit.lock", dir_fd=handle.fd, follow_symlinks=False)) != _identity(info):
            raise ConfigConflict("config_lock_changed")
        yield fd
    finally:
        if fd is not None:
            os.close(fd)
        handle.close()

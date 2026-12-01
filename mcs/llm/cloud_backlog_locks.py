"""クラウド backlog が使うロックファイルを、本人所有の私有ファイルとしてだけ開いて排他的に取る。"""
from __future__ import annotations

import fcntl
import os
import stat


def _open_lock_file(path):
    """Open one trusted lock leaf: a private regular file of this user, never a link."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise ValueError("cloud_lock_untrusted")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _lock(path):
    fd = _open_lock_file(path)
    held = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        held = True
        return fd
    finally:
        if not held:
            os.close(fd)

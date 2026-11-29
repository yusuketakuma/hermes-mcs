"""Read-only hash and generation evidence for static snapshot files."""
from __future__ import annotations

import hashlib
import os
import stat
import time
from pathlib import Path
from typing import TypedDict

from mcs_util import has_sqlite_sidecars, payload_hash, valid_uuid
from safe_io import fdopen_owned


class SnapshotBinding(TypedDict):
    generation_digest: str
    generated_at: float


def hash_file(path: str | Path, *, deadline: float | None = None,
              clock=time.monotonic) -> str:
    """Hash an explicit regular file, refusing symlinks and live sidecars.

    With ``deadline`` the hash is refused once the monotonic clock passes it
    (checked per 1 MiB read; one blocking read itself cannot be interrupted).
    """
    path = Path(path)
    if has_sqlite_sidecars(path):
        raise ValueError("static_snapshot_required")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with fdopen_owned(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("regular_file_required")
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1_048_576), b""):
            if deadline is not None and clock() >= deadline:
                raise ValueError("time_budget_exceeded")
            digest.update(chunk)
        return digest.hexdigest()


def snapshot_binding(db) -> SnapshotBinding | None:
    """Digest the published generation id; None when the snapshot has no valid one."""
    columns = {r[1] for r in db.execute("PRAGMA table_info(snapshot_meta)")}
    if not {"singleton", "generation_id", "generated_at"} <= columns:
        return None
    row = db.execute("SELECT generation_id,generated_at FROM snapshot_meta "
                     "WHERE singleton=1").fetchone()
    if row and valid_uuid(row[0]) and type(row[1]) in (int, float) and 0 <= row[1] < 1e12:
        return {"generation_digest": payload_hash(row[0]), "generated_at": row[1]}
    return None

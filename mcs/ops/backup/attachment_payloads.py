"""Collect existing attachment payload files referenced by a static ledger copy."""
from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import stat

import backup_evidence
import held_restore
from mcs_util import file_sha256

MAX_ATTACHMENT_PAYLOADS = 10000


def _invalid(missing: bool = False) -> backup_evidence.BackupError:
    return backup_evidence.BackupError(
        "backup_attachment_payload_missing" if missing else "backup_attachment_payload_invalid")


def _validated_path(row) -> Path:
    attachment_id, local_path, size, sha256 = row
    if (type(attachment_id) is not int or attachment_id < 1
            or not isinstance(local_path, str) or not isinstance(size, int)
            or isinstance(size, bool) or size <= 0
            or not isinstance(sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", sha256) is None):
        raise _invalid()
    path = Path(local_path)
    try:
        parent_mode = path.parent.stat().st_mode
        st = path.lstat()
    except FileNotFoundError:
        raise _invalid(missing=True) from None
    except OSError:
        raise _invalid() from None
    if (not path.is_absolute() or path.resolve() != path
            or path.name != str(attachment_id)
            or path.parent.name != "attachments" or path.parent.parent.name != "data"
            or not stat.S_ISDIR(parent_mode) or stat.S_IMODE(parent_mode) != 0o700
            or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
            or st.st_size != size):
        raise _invalid()
    backup_evidence.require_private_directory(path.parent)
    return path


def collect_attachment_payloads(ledger_copy: Path, work: Path, *,
                                remaining_bytes: int) -> tuple[list[dict], list[Path]]:
    """Copy every current downloaded payload into ``work`` with hash/stability proof.

    The snapshot DB is already a frozen copy. Rows in other states have no retained
    current payload by definition. A row marked downloaded must still identify the
    current storage shape ``.../data/attachments/<attachment_id>`` and its recorded
    byte size/hash; otherwise the backup fails rather than silently dropping data.
    """
    try:
        with sqlite3.connect(ledger_copy.resolve().as_uri() + "?mode=ro&immutable=1",
                             uri=True) as db:
            rows = db.execute(
                "SELECT attachment_id,local_path,bytes,sha256 FROM attachments "
                "WHERE state='downloaded' ORDER BY attachment_id").fetchall()
    except (OSError, sqlite3.DatabaseError):
        raise _invalid() from None
    if len(rows) > MAX_ATTACHMENT_PAYLOADS:
        raise _invalid()
    target_dir = work / "attachments"
    if rows:
        target_dir.mkdir(mode=0o700)
    members: list[dict] = []
    copies: list[Path] = []
    used = 0
    seen = set()
    for row in rows:
        attachment_id, _local_path, size, sha256 = row
        if attachment_id in seen or used + size > remaining_bytes:
            raise _invalid()
        seen.add(attachment_id)
        source = _validated_path(row)
        before_hash, before = backup_evidence._inspection_hash(source, size)
        if before_hash != sha256 or before.st_size != size:
            raise _invalid()
        target = target_dir / str(attachment_id)
        held_restore.copy_private(source, target, size)
        copied_hash = file_sha256(target)
        after_hash, after = backup_evidence._inspection_hash(source, size)
        if (copied_hash != sha256 or after_hash != sha256
                or backup_evidence._inspection_signature(before)
                != backup_evidence._inspection_signature(after)):
            raise backup_evidence.BackupError("backup_source_changed")
        members.append({"role": "attachment", "attachment_id": attachment_id,
                        "file": f"attachments/{attachment_id}",
                        "sha256": sha256, "size": size})
        copies.append(target)
        used += size
    return members, copies

"""Durable handoff from backup evidence to the operational notification outbox."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import stat

from safe_io import atomic_write, read_json_nofollow

KIND = "backup_receipt"
HANDOFF_DIR = "backup_receipt_notices"
MAX_HANDOFF_BYTES = 4096
MAX_HANDOFFS_PER_FLUSH = 32
_BUNDLE_RE = re.compile(r"snapshot-[0-9a-f]{32}\.mcsb")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_POLICY_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")


def payload_from_receipt(receipt) -> dict | None:
    """Redact a backup receipt to the fixed operational facts allowed off-device."""
    if not isinstance(receipt, dict):
        return None
    bundle = receipt.get("bundle")
    sha256 = receipt.get("sha256")
    created_at = receipt.get("created_at")
    policy_id = receipt.get("policy_id")
    basename = Path(bundle).name if isinstance(bundle, str) else ""
    if (_BUNDLE_RE.fullmatch(basename) is None
            or not isinstance(sha256, str) or _SHA256_RE.fullmatch(sha256) is None
            or type(created_at) not in (int, float) or not math.isfinite(created_at)
            or created_at < 0
            or not isinstance(policy_id, str) or _POLICY_RE.fullmatch(policy_id) is None):
        return None
    return {
        "v": 1,
        "notice_id": "backup-receipt-" + sha256,
        "bundle": basename,
        "sha256": sha256,
        "created_at": created_at,
        "policy_id": policy_id,
    }


def valid_payload(payload) -> bool:
    """Whether an outbox payload still has exactly the safe receipt shape."""
    if not isinstance(payload, dict):
        return False
    expected = payload_from_receipt({
        "bundle": payload.get("bundle"), "sha256": payload.get("sha256"),
        "created_at": payload.get("created_at"), "policy_id": payload.get("policy_id")})
    return (expected is not None and payload == expected)


def write_receipt_handoff(state_dir: str, receipt) -> dict:
    """Persist one redacted per-save receipt for the notification owner.

    The backup CLI writes only this local durable handoff. It neither opens the
    live ledger nor talks to a notification service.
    """
    payload = payload_from_receipt(receipt)
    if payload is None:
        raise ValueError("backup_receipt_invalid")
    folder = Path(state_dir) / HANDOFF_DIR
    folder.mkdir(mode=0o700, exist_ok=True)
    st = folder.lstat()
    if not stat.S_ISDIR(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o700:
        raise ValueError("backup_receipt_handoff_not_private")
    atomic_write(str(folder / (payload["sha256"] + ".json")),
                 lambda stream: json.dump(payload, stream, sort_keys=True, allow_nan=False),
                 mode=0o600, makedirs=False)
    return payload


def _enqueue_payload(ledger, payload: dict) -> bool:
    def seen() -> bool:
        return ledger.db.execute(
            "SELECT 1 FROM notify_outbox WHERE kind=? "
            "AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.notice_id')=? END LIMIT 1",
            (KIND, payload["notice_id"])).fetchone() is not None

    if seen():
        return False
    with ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        if seen():
            return False
        ledger.outbox_add_tx(KIND, None, payload)
    return True


def _read_handoff(path: Path):
    try:
        payload = read_json_nofollow(path, MAX_HANDOFF_BYTES)
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None
    return payload if valid_payload(payload) else None


def enqueue_receipt_handoffs(ledger, data_root: str) -> int:
    """Idempotently move durable per-save receipt handoffs into notify_outbox."""
    folder = Path(data_root) / HANDOFF_DIR
    try:
        st = folder.lstat()
    except OSError:
        return 0
    if not stat.S_ISDIR(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o700:
        return 0
    try:
        with os.scandir(folder) as entries:
            names = sorted(entry.name for entry in entries
                           if entry.is_file(follow_symlinks=False)
                           and re.fullmatch(r"[0-9a-f]{64}\.json", entry.name))
    except OSError:
        return 0
    enqueued = 0
    valid_seen = 0
    for name in names:
        if valid_seen >= MAX_HANDOFFS_PER_FLUSH:
            break
        path = folder / name
        payload = _read_handoff(path)
        if payload is None:
            continue
        valid_seen += 1
        if _enqueue_payload(ledger, payload):
            enqueued += 1
        try:
            path.unlink()
        except OSError:
            continue
    return enqueued

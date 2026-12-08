"""Policy-opt-in generation thinning for the encrypted removable medium."""
from __future__ import annotations

import datetime
import os
from pathlib import Path
import re
import stat
import time

import backup_evidence
from mcs_util import file_sha256

_NAME = r"snapshot-[0-9a-f]{32}\.mcsb"


def _tiers(timestamp: float):
    date = datetime.date.fromtimestamp(timestamp)
    iso = date.isocalendar()
    return date.toordinal(), (iso.year, iso.week), (date.year, date.month)


def select_retained_generations(items: list[tuple[str, float]], *,
                                daily: int, weekly: int, monthly: int) -> set[str]:
    """Newest generation per retained day, ISO week and month, by explicit counts."""
    retained = set()
    seen = {"daily": set(), "weekly": set(), "monthly": set()}
    counts = {"daily": daily, "weekly": weekly, "monthly": monthly}
    for name, timestamp in sorted(items, key=lambda item: item[1], reverse=True):
        day, week, month = _tiers(timestamp)
        keep = False
        for kind, marker in (("daily", day), ("weekly", week), ("monthly", month)):
            if marker not in seen[kind] and len(seen[kind]) < counts[kind]:
                seen[kind].add(marker)
                keep = True
        if keep:
            retained.add(name)
    return retained


def _inventory(destination: Path) -> list[str]:
    backup_evidence.require_private_directory(destination)
    names = []
    with os.scandir(destination) as entries:
        for count, entry in enumerate(entries, 1):
            if count > 10000:
                raise backup_evidence.BackupError("backup_medium_inspection_limit")
            if re.fullmatch(_NAME, entry.name) is None:
                continue
            st = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                raise backup_evidence.BackupError("backup_medium_inventory_type_invalid")
            names.append(entry.name)
    return names


def _proof_time(proof, path: Path) -> float | None:
    """Validated receipt/proof creation time; mutable media mtimes are never evidence."""
    if (not isinstance(proof, dict)
            or set(proof) != {"sha256", "created_at", "verified_at", "format_version"}
            or not isinstance(proof.get("sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", proof["sha256"]) is None
            or not backup_evidence.finite_number(proof.get("created_at"))
            or proof["created_at"] <= 0
            or not backup_evidence.finite_number(proof.get("verified_at"))
            or proof["verified_at"] <= 0
            or proof.get("format_version") not in (1, 3)
            or not path.exists() or file_sha256(path) != proof["sha256"]):
        return None
    return proof["created_at"]


def prune_ssd_generations(records, policy, state) -> dict:
    """Delete only non-retained generations after every retained one has proof.

    The opt-in never uses cloud lifecycle state and never touches the latest
    receipt. If any retained generation lacks a verification record matching its
    current bytes, nothing is deleted. The caller owns backup_evidence.record_lock.
    """
    settings = policy.ssd_prune
    if settings is None or settings.enabled is not True:
        return {"status": "disabled", "deleted": 0}
    settings.validate()
    destination = Path(policy.destination)
    names = _inventory(destination)
    proofs = state.get("generation_receipts")
    if not isinstance(proofs, dict):
        proofs = {}
    items = []
    unverified = False
    # Every bundle-shaped file must have a strict matching proof before any
    # deletion decision. An unproven file is neither a new generation nor a
    # deletion candidate; it stops the opt-in prune closed.
    for name in names:
        created_at = _proof_time(proofs.get(name), destination / name)
        if created_at is None:
            unverified = True
            break
        items.append((name, created_at))
    if unverified:
        result = {"status": "unverified", "deleted": 0,
                  "error": "backup_prune_unverified_generation"}
        records.write("backup_state.json", {
            **backup_evidence.read_state(records, policy),
            "last_ssd_prune_at": time.time(),
            "last_ssd_prune_status": "unverified",
            "last_ssd_prune_error": "backup_prune_unverified_generation"})
        return result
    retained = select_retained_generations(
        items, daily=settings.daily, weekly=settings.weekly, monthly=settings.monthly)
    receipt = state.get("receipt")
    if isinstance(receipt, dict) and isinstance(receipt.get("bundle"), str):
        retained.add(Path(receipt["bundle"]).name)
    deleted = []
    errors = []
    for name, _created_at in items:
        if name in retained:
            continue
        try:
            (destination / name).unlink()
            deleted.append(name)
        except OSError:
            errors.append(name)
            break
    latest = backup_evidence.read_state(records, policy)
    generation_receipts = dict(latest.get("generation_receipts")
                               if isinstance(latest.get("generation_receipts"), dict) else {})
    for name in deleted:
        generation_receipts.pop(name, None)
    status = "partial_failed" if errors else "ok"
    update = {**latest, "generation_receipts": generation_receipts,
              "last_ssd_prune_at": time.time(),
              "last_ssd_prune_status": status,
              "last_ssd_prune_deleted_count": len(deleted)}
    if errors:
        update["last_ssd_prune_error"] = "backup_io_or_policy_failed"
    else:
        update.pop("last_ssd_prune_error", None)
    records.write("backup_state.json", update)
    if errors:
        raise backup_evidence.BackupError("backup_io_or_policy_failed")
    return {"status": "ok", "deleted": len(deleted)}

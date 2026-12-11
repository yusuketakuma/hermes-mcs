#!/usr/bin/env python3
"""Human consent for adopting a new-terminal backup, with all delivery held.

plan -> approve -> resume are separate process-safe steps. The local account
is the trust boundary, as for command_receipts: this is not authentication
against a compromised operator account. Approval never means clinical
verification, journal reconciliation, notification replay or service start.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from typing import NotRequired, TypedDict
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _mcs_path  # noqa: E402,F401
import backup_evidence
from stats_math import finite_number  # noqa: E402
from mcs_util import valid_text  # noqa: E402
from mcs_requests import MAX_COMMAND_BYTES, parse_command  # noqa: E402
from mcs_util import canonical, payload_hash, valid_uuid  # noqa: E402
from mcs_util import reject_constant, unique_pairs  # noqa: E402
from mcs_util import valid_hash  # noqa: E402
from safe_io import create_exclusive, fdopen_owned  # noqa: E402

PURPOSE = "ops.backup_restore_resume"
APPROVAL = "backup_restore_approval.json"
RESUMED = "backup_restore_resume.json"
BLOCKED = "backup_restore_blocked.json"
MARKER = "restore_pending.json"
# bundle_members.json is backup evidence, not a generic command receipt.
# It carries the encrypted v3 inner manifest plus its format binding.
MAX_MEMBER_EVIDENCE_BYTES = 2 * 1024 * 1024 + 4096


class Binding(TypedDict):
    purpose: str
    destination: str
    destination_identity: dict[str, int]
    database_identity: dict[str, int]
    source_sha256: str
    plain_sha256: str
    report_sha256: str
    report_identity: dict[str, int]
    marker_sha256: str
    marker_identity: dict[str, int]
    members_sha256: str | None
    homecare_identity: NotRequired[dict[str, int]]


class Plan(TypedDict):
    binding: Binding
    plan_sha256: str


class ApprovalResult(TypedDict):
    receipt_sha256: str
    command_id: str


class ResumeResult(TypedDict):
    writers_resumed: bool
    delivery_policy: str
    command_id: str


class RestoreConsentError(ValueError):
    """A fail-closed reason token without private paths or database contents."""


def _identity(st):
    return {"device": st.st_dev, "inode": st.st_ino}


def _stamp(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


@contextmanager
def _directory(destination: str, *, lock=False):
    path = Path(destination)
    backup_evidence.require_private_directory(path)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    lock_fd = None
    try:
        if lock:
            lock_fd = os.open("run.lock", os.O_WRONLY | os.O_CREAT
                              | os.O_NOFOLLOW | os.O_NONBLOCK,
                              0o600, dir_fd=fd)
            _private_file(os.fstat(lock_fd))
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _same_directory(path, fd)
        yield path, fd
        _same_directory(path, fd)
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        os.close(fd)


def _same_directory(path, fd):
    backup_evidence.require_private_directory(path)
    if _identity(path.stat()) != _identity(os.fstat(fd)):
        raise RestoreConsentError("restore_destination_replaced")


def _private_file(st, *, allow_hardlinks=False):
    if (not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600
            or st.st_uid != os.getuid()
            or (st.st_nlink != 1 and not allow_hardlinks)):
        raise RestoreConsentError("restore_private_file_required")


def _read(fd, name, *, database=False, include_size=False, allow_hardlinks=False):
    opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=fd)
    with fdopen_owned(opened, "rb") as stream:
        before = os.fstat(stream.fileno())
        _private_file(before, allow_hardlinks=allow_hardlinks)
        digest = hashlib.sha256()
        raw = b""
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
            if not database:
                raw += chunk
                if len(raw) > 65536:
                    raise RestoreConsentError("restore_record_too_large")
        after = os.fstat(stream.fileno())
        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (_stamp(before) != _stamp(after) or _stamp(current) != _stamp(after)):
            raise RestoreConsentError("restore_file_changed")
    result = (None if database else parse_command(raw),
              digest.hexdigest(), _identity(after))
    return (*result, after.st_size) if include_size else result


class _MemberMissing(FileNotFoundError):
    """Internal control flow for an authenticated member absent after pruning."""


def _private_directory(st):
    if (not stat.S_ISDIR(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o700
            or st.st_uid != os.getuid()):
        raise RestoreConsentError("restore_metadata_mismatch")


def _member_file(fd, name, *, allow_hardlinks=False):
    member_fd = fd
    close_fd = False
    try:
        leaf = name
        if name.startswith("attachments/"):
            leaf = name.split("/", 1)[1]
            if not leaf.isdigit() or str(int(leaf)) != leaf:
                raise RestoreConsentError("restore_metadata_mismatch")
            try:
                member_fd = os.open("attachments", os.O_RDONLY | os.O_DIRECTORY
                                    | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                raise _MemberMissing(name) from None
            close_fd = True
            _private_directory(os.fstat(member_fd))
        elif "/" in name or name in ("", ".", ".."):
            raise RestoreConsentError("restore_metadata_mismatch")
        return _read(member_fd, leaf, database=True, include_size=True,
                     allow_hardlinks=allow_hardlinks)
    except FileNotFoundError:
        raise _MemberMissing(name) from None
    except OSError:
        raise RestoreConsentError("restore_database_hash_mismatch") from None
    finally:
        if close_fd:
            os.close(member_fd)


def _member_present(fd, name):
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        raise RestoreConsentError("restore_metadata_mismatch") from None
    return True


def _attachment_entries(fd):
    try:
        directory_fd = os.open("attachments", os.O_RDONLY | os.O_DIRECTORY
                               | os.O_NOFOLLOW, dir_fd=fd)
    except FileNotFoundError:
        return set()
    except OSError:
        raise RestoreConsentError("restore_metadata_mismatch") from None
    try:
        _private_directory(os.fstat(directory_fd))
        names = set(os.listdir(directory_fd))
        for name in names:
            if not name.isdigit() or str(int(name)) != name:
                raise RestoreConsentError("restore_metadata_mismatch")
            _private_file(os.stat(name, dir_fd=directory_fd, follow_symlinks=False))
        return names
    finally:
        os.close(directory_fd)


def _read_member_evidence(fd, name):
    """Read bounded canonical backup-member evidence without command-receipt limits."""
    opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=fd)
    with fdopen_owned(opened, "rb") as stream:
        before = os.fstat(stream.fileno())
        _private_file(before)
        digest = hashlib.sha256()
        raw = b""
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
            raw += chunk
            if len(raw) > MAX_MEMBER_EVIDENCE_BYTES:
                raise RestoreConsentError("restore_record_too_large")
        after = os.fstat(stream.fileno())
        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (_stamp(before) != _stamp(after) or _stamp(current) != _stamp(after)):
            raise RestoreConsentError("restore_file_changed")
    try:
        evidence = json.loads(raw, object_pairs_hook=unique_pairs,
                              parse_constant=reject_constant)
    except (ValueError, TypeError, RecursionError):
        raise RestoreConsentError("restore_metadata_mismatch") from None
    if canonical(evidence) != raw:
        raise RestoreConsentError("restore_metadata_mismatch")
    return evidence, digest.hexdigest(), _identity(after)


def _validate_member_evidence(
        path, fd, report: dict, *, static: bool) -> tuple[str | None, dict[str, int] | None]:
    """Bind every non-ledger grouped member into the consent decision.

    v3 evidence is the decrypted inner-manifest shape. Format v1 restores do
    not carry grouped evidence.
    """
    try:
        os.stat("bundle_members.json", dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        if report.get("backup_format") == 3:
            raise RestoreConsentError("restore_metadata_mismatch") from None
        return None, None
    evidence, members_hash, _members_identity = _read_member_evidence(fd, "bundle_members.json")
    if (not isinstance(evidence, dict)
            or set(evidence) != {"v", "backup_format", "group", "members"}
            or evidence.get("v") != 1
            or evidence.get("backup_format") != 3
            or report.get("backup_format") != 3):
        raise RestoreConsentError("restore_metadata_mismatch")
    group = evidence.get("group")
    members = evidence.get("members")
    if not isinstance(group, dict) or not isinstance(members, list) or len(members) > 10002:
        raise RestoreConsentError("restore_metadata_mismatch")
    if (set(group) != {"kind", "generation", "pairing",
                       "attachment_payloads_included", "attachment_payload_scope",
                       "homecare_files_included", "homecare_files_status"}
            or group["attachment_payloads_included"] is not True
            or group["attachment_payload_scope"] != "downloaded_current_payloads"
            or group["homecare_files_included"] is not False
            or group["homecare_files_status"] != "unsupported_format_absent"):
        raise RestoreConsentError("restore_metadata_mismatch")
    if group["kind"] == "local_daily_generation":
        if (not isinstance(group["generation"], str) or len(group["generation"]) != 8
                or group["pairing"] != "same_generation_date"):
            raise RestoreConsentError("restore_metadata_mismatch")
        database_roles = ["ledger", "homecare"]
    elif group["kind"] == "explicit_snapshot":
        if group["generation"] is not None or group["pairing"] != "none":
            raise RestoreConsentError("restore_metadata_mismatch")
        database_roles = ["ledger"]
    else:
        raise RestoreConsentError("restore_metadata_mismatch")
    if len(members) < len(database_roles):
        raise RestoreConsentError("restore_metadata_mismatch")
    seen_files = set()
    seen_attachments = set()
    ledger_count = 0
    homecare_identity = None
    for index, member in enumerate(members):
        if not isinstance(member, dict):
            raise RestoreConsentError("restore_metadata_mismatch")
        role = member.get("role")
        filename = member.get("file")
        if index < len(database_roles):
            expected_role = database_roles[index]
            expected_keys = {"role", "file", "sha256", "size", "inventory"}
            if (role != expected_role or filename != expected_role + ".db"
                    or set(member) != expected_keys):
                raise RestoreConsentError("restore_metadata_mismatch")
        elif role == "attachment":
            attachment_id = member.get("attachment_id")
            if (set(member) != {"role", "attachment_id", "file", "sha256", "size"}
                    or type(attachment_id) is not int or attachment_id < 1
                    or attachment_id in seen_attachments
                    or filename != f"attachments/{attachment_id}"):
                raise RestoreConsentError("restore_metadata_mismatch")
            seen_attachments.add(attachment_id)
        else:
            raise RestoreConsentError("restore_metadata_mismatch")
        if (not isinstance(filename, str) or filename in seen_files
                or not valid_hash(member.get("sha256"))
                or type(member.get("size")) is not int or member["size"] <= 0):
            raise RestoreConsentError("restore_metadata_mismatch")
        seen_files.add(filename)
        if role == "ledger":
            ledger_count += 1
            if member["sha256"] != report["plain_sha256"]:
                raise RestoreConsentError("restore_metadata_mismatch")
        if role == "homecare":
            try:
                homecare_st = os.stat(filename, dir_fd=fd, follow_symlinks=False)
                _private_file(homecare_st)
            except (FileNotFoundError, RestoreConsentError):
                if not static:
                    raise RestoreConsentError("restore_member_identity_mismatch") from None
            else:
                homecare_identity = _identity(homecare_st)
        if not static:
            # After consent consumption the databases are live and attachment
            # payloads remain subject to normal retention pruning. Database bytes
            # are intentionally not rehashed, and an absent attachment may have
            # been pruned. An existing attachment is still authenticated member
            # content: prune deletion is the only accepted post-resume exception.
            if role == "attachment":
                try:
                    _unused, digest, _member_identity, member_size = _member_file(
                        fd, filename, allow_hardlinks=True)
                except _MemberMissing:
                    continue
                if digest != member["sha256"] or member_size != member["size"]:
                    raise RestoreConsentError("restore_database_hash_mismatch")
            continue
        if role in ("ledger", "homecare"):
            for suffix in ("-wal", "-shm", "-journal"):
                try:
                    os.stat(filename + suffix, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise RestoreConsentError("restore_static_database_required")
        try:
            _unused, digest, _member_identity, member_size = _member_file(fd, filename)
        except _MemberMissing:
            raise RestoreConsentError("restore_database_hash_mismatch") from None
        if digest != member["sha256"] or member_size != member["size"]:
            raise RestoreConsentError("restore_database_hash_mismatch")
        if static and role == "ledger":
            if not backup_evidence.inventory_matches(
                    path / filename, member["inventory"]):
                raise RestoreConsentError("restore_inventory_mismatch")
        elif static and role == "homecare":
            if not backup_evidence.homecare_inventory_matches(
                    path / filename, member["inventory"]):
                raise RestoreConsentError("restore_inventory_mismatch")
    if ledger_count != 1 or "ledger.db" not in seen_files:
        raise RestoreConsentError("restore_metadata_mismatch")
    if any(role == "homecare" for role in database_roles) and "homecare.db" not in seen_files:
        raise RestoreConsentError("restore_metadata_mismatch")
    if static and "homecare" not in database_roles and _member_present(fd, "homecare.db"):
        raise RestoreConsentError("restore_metadata_mismatch")
    if static and _attachment_entries(fd) != {str(item) for item in seen_attachments}:
        raise RestoreConsentError("restore_metadata_mismatch")
    return members_hash, homecare_identity


def _expired_override_ok(value) -> bool:
    """Strict redacted shape of the age/loss boundary written for an approved old generation."""
    if not isinstance(value, dict) or set(value) != {
            "created_at", "last_successful_run", "preview_at",
            "created_age_seconds", "source_age_seconds", "max_rpo_seconds",
            "data_after_last_successful_run_not_in_bundle", "possible_missing_range"}:
        return False
    missing = value["possible_missing_range"]
    def finite_or_none(item):
        return item is None or (type(item) in (int, float) and finite_number(item))
    return (type(value["created_at"]) in (int, float)
            and finite_number(value["created_at"]) and value["created_at"] > 0
            and finite_or_none(value["last_successful_run"])
            and type(value["preview_at"]) in (int, float)
            and finite_number(value["preview_at"]) and value["preview_at"] > 0
            and finite_or_none(value["created_age_seconds"])
            and finite_or_none(value["source_age_seconds"])
            and type(value["max_rpo_seconds"]) is int and value["max_rpo_seconds"] > 0
            and value["data_after_last_successful_run_not_in_bundle"] is True
            and isinstance(missing, dict) and set(missing) == {
                "after_last_successful_run", "through_preview_at"}
            and missing["after_last_successful_run"] is True
            and missing["through_preview_at"] == value["preview_at"])


def _binding(path, fd, source_sha256, *, static=True) -> Binding:
    if not valid_hash(source_sha256):
        raise RestoreConsentError("restore_source_sha256_required")
    report, report_hash, report_identity = _read(fd, "restore.json")
    marker, marker_hash, marker_identity = _read(fd, MARKER)
    legacy_keys = {"v", "sha256", "plain_sha256", "verified_at", "inventory",
                   "restore_pending", "attachment_payloads_included"}
    extended_keys = legacy_keys | {"backup_format"}
    expired_keys = extended_keys | {"expired_generation_override"}
    if not isinstance(report, dict) or set(report) not in (legacy_keys, extended_keys, expired_keys):
        raise RestoreConsentError("restore_metadata_mismatch")
    if set(report) == legacy_keys:
        format_ok = type(report["v"]) is int and report["v"] == 1
    else:
        format_ok = (type(report["v"]) is int and report["v"] == 2
                     and report.get("backup_format") in (1, 3))
    if "expired_generation_override" in report and not _expired_override_ok(
            report["expired_generation_override"]):
        raise RestoreConsentError("restore_metadata_mismatch")
    # literal on purpose: the consent gate spells out held_restore.report's keys
    if (not format_ok
            or report["sha256"] != source_sha256
            or not valid_hash(report["plain_sha256"])
            or report["restore_pending"] is not True
            or type(report["attachment_payloads_included"]) is not bool
            or type(report["verified_at"]) not in (int, float)
            or not finite_number(report["verified_at"])
            or report["verified_at"] <= 0
            or not isinstance(marker, dict) or set(marker) != {
                "v", "phase", "backup_path", "by", "at", "report_id"}
            or type(marker.get("v")) is not int or marker["v"] != 1
            or type(marker["at"]) not in (int, float)
            or not finite_number(marker["at"]) or marker["at"] <= 0
            or marker.get("by") != "mcs_backup_restore"
            or marker.get("phase") != "awaiting_consent"
            or marker.get("backup_path") is not None
            or marker.get("report_id") != source_sha256):
        raise RestoreConsentError("restore_metadata_mismatch")
    if static:
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                os.stat("ledger.db" + suffix, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise RestoreConsentError("restore_static_database_required")
        _, digest, db_identity = _read(fd, "ledger.db", database=True)
        if digest != report["plain_sha256"]:
            raise RestoreConsentError("restore_database_hash_mismatch")
        if not backup_evidence.inventory_matches(
                path / "ledger.db", report["inventory"]):
            raise RestoreConsentError("restore_inventory_mismatch")
    else:
        st = os.stat("ledger.db", dir_fd=fd, follow_symlinks=False)
        _private_file(st)
        db_identity = _identity(st)
    members_hash, homecare_identity = _validate_member_evidence(
        path, fd, report, static=static)
    if static and report.get("backup_format", 1) != 3 and (
            _member_present(fd, "homecare.db") or _member_present(fd, "attachments")):
        raise RestoreConsentError("restore_metadata_mismatch")
    if report.get("backup_format") == 3 and report["attachment_payloads_included"] is not True:
        raise RestoreConsentError("restore_metadata_mismatch")
    if report.get("backup_format") == 1 and report["attachment_payloads_included"] is not False:
        raise RestoreConsentError("restore_metadata_mismatch")
    _same_directory(path, fd)
    binding = {
        "purpose": PURPOSE, "destination": str(path),
        "destination_identity": _identity(os.fstat(fd)),
        "database_identity": db_identity,
        "source_sha256": source_sha256,
        "plain_sha256": report["plain_sha256"],
        "report_sha256": report_hash, "report_identity": report_identity,
        "marker_sha256": marker_hash, "marker_identity": marker_identity,
        "members_sha256": members_hash,
    }
    if homecare_identity is not None:
        binding["homecare_identity"] = homecare_identity
    return binding


def _compatible_binding(current, approved) -> bool:
    """Compare bindings across the pre-member-evidence receipt shape.

    Receipts approved before grouped-member evidence existed have no
    members_sha256 key. The current binding represents that same ledger-only
    state as members_sha256=None; a restore that actually has member evidence
    still compares its non-None hash exactly.
    """
    if isinstance(approved, dict) and "members_sha256" not in approved:
        approved = {**approved, "members_sha256": None}
    return current == approved


def plan(destination: str, *, source_sha256: str) -> Plan:
    """Read the exact static restoration to be reviewed, without writing it."""
    with _directory(destination) as (path, fd):
        binding = _binding(path, fd, source_sha256)
        return {"binding": binding, "plan_sha256": payload_hash(binding)}


def _human(confirm_human, actor, reason, custody_ref, delivery_policy):
    if (confirm_human is not True or not valid_text(actor, 120)
            or not valid_text(reason, 2000) or not valid_text(custody_ref, 1000)
            or delivery_policy != "hold_all"):
        raise RestoreConsentError("restore_explicit_human_policy_required")


def _publish(fd, name, value):
    # Fsynced bytes -> exclusive link -> directory fsync. Neither a partial
    # receipt nor an overwrite is visible; use the already pinned directory.
    temporary = ".backup-consent-" + uuid.uuid4().hex
    opened = create_exclusive(temporary, 0o600, dir_fd=fd)
    try:
        with fdopen_owned(opened, "wb") as stream:
            stream.write(canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd,
                follow_symlinks=False)
    finally:
        os.unlink(temporary, dir_fd=fd)
    os.fsync(fd)


def approve(destination: str, *, source_sha256: str, plan_sha256: str,
            confirm_human: bool, actor: str, reason: str, custody_ref: str,
            delivery_policy: str) -> ApprovalResult:
    """Commit a dedicated human receipt; do not release even the writer hold."""
    _human(confirm_human, actor, reason, custody_ref, delivery_policy)
    with _directory(destination, lock=True) as (path, fd):
        binding = _binding(path, fd, source_sha256)
        if payload_hash(binding) != plan_sha256:
            raise RestoreConsentError("restore_plan_changed")
        command_id = str(uuid.uuid4())
        receipt = {
            "version": 1, "cmd": PURPOSE, "command_id": command_id,
            "human_confirmed": True, "actor": actor, "reason": reason,
            "custody_ref": custody_ref, "delivery_policy": delivery_policy,
            "binding": binding, "plan_sha256": plan_sha256,
            "outcome": "applied",
        }
        # _read() refuses anything parse_command() would; never publish an
        # unreadable receipt that would also block any later approval.
        if len(canonical(receipt)) > MAX_COMMAND_BYTES:
            raise RestoreConsentError("restore_receipt_too_large")
        try:
            _publish(fd, APPROVAL, receipt)
        except FileExistsError:
            # a receipt already stands (even one left by a changed-during-approval
            # run): never replace or remove it here, just say so
            try:
                os.lstat(APPROVAL, dir_fd=fd)       # the pinned directory, as _publish
            except FileNotFoundError:
                exists = False
            else:
                exists = True
            if not exists:
                raise                               # some other name collided: unchanged
            raise RestoreConsentError("restore_approval_exists") from None
        if _binding(path, fd, source_sha256) != binding:
            raise RestoreConsentError("restore_changed_during_approval")
        return {"receipt_sha256": payload_hash(receipt),
                "command_id": command_id}


def _receipt(fd, receipt_sha256):
    receipt, digest, _ = _read(fd, APPROVAL)
    if (not valid_hash(receipt_sha256) or digest != receipt_sha256
            or not isinstance(receipt, dict) or set(receipt) != {
                "version", "cmd", "command_id", "human_confirmed", "actor",
                "reason", "custody_ref", "delivery_policy", "binding",
                "plan_sha256", "outcome"}
            or type(receipt["version"]) is not int or receipt["version"] != 1
            or receipt["cmd"] != PURPOSE or receipt["outcome"] != "applied"
            or not valid_uuid(receipt["command_id"])
            or payload_hash(receipt["binding"]) != receipt["plan_sha256"]):
        raise RestoreConsentError("restore_bound_receipt_required")
    _human(receipt["human_confirmed"], receipt["actor"], receipt["reason"],
           receipt["custody_ref"], receipt["delivery_policy"])
    return receipt


def resume(destination: str, *, receipt_sha256: str, confirm_human: bool,
           actor: str, reason: str) -> ResumeResult:
    """Validate a separately pinned receipt and permit writers, never delivery."""
    with _directory(destination, lock=True) as (path, fd):
        if os.path.lexists(path / BLOCKED):
            raise RestoreConsentError("restore_resume_blocked")
        receipt = _receipt(fd, receipt_sha256)
        _human(confirm_human, actor, reason, receipt["custody_ref"],
               receipt["delivery_policy"])
        if actor != receipt["actor"] or reason != receipt["reason"]:
            raise RestoreConsentError("restore_human_receipt_mismatch")
        activation = {"v": 1, "purpose": PURPOSE,
                      "receipt_sha256": receipt_sha256,
                      "plan_sha256": receipt["plan_sha256"]}
        if os.path.lexists(path / RESUMED):
            # A repeated resume of the same decision is idempotent. A crash
            # between the BLOCKED publish and its unlink leaves the marker
            # behind — the entry check above refuses every later resume with
            # restore_resume_blocked before this point, so the owner clears
            # the marker after review.
            if _read(fd, RESUMED)[0] != activation:
                raise RestoreConsentError("restore_already_resumed")
            if not _compatible_binding(
                    _binding(path, fd, receipt["binding"]["source_sha256"], static=False),
                    receipt["binding"]):
                raise RestoreConsentError("restore_receipt_stale")
            return {"writers_resumed": True, "delivery_policy": "hold_all",
                    "command_id": receipt["command_id"]}
        binding = _binding(path, fd, receipt["binding"]["source_sha256"])
        if not _compatible_binding(binding, receipt["binding"]):
            raise RestoreConsentError("restore_receipt_stale")
        # Persist the hold BEFORE publishing the grant. Only this exact bound
        # decision removes it; failures and crashes retain it for owner review.
        _publish(fd, BLOCKED, {"v": 1, "purpose": PURPOSE})
        _publish(fd, RESUMED, activation)
        if _binding(path, fd, binding["source_sha256"]) != binding:
            raise RestoreConsentError("restore_changed_during_resume")
        os.unlink(BLOCKED, dir_fd=fd)
        os.fsync(fd)
        return {"writers_resumed": True, "delivery_policy": "hold_all",
                "command_id": receipt["command_id"]}


def writers_resumed(destination: str) -> bool:
    """Validate persistent adoption while allowing subsequent normal DB writes.

    Initial bytes are checked under run.lock at consent consumption. Thereafter
    the inode, destination and original immutable evidence stay pinned; rehashing
    a live WAL database would revoke consent on its first legitimate write.
    """
    try:
        with _directory(destination) as (path, fd):
            if os.path.lexists(path / BLOCKED):
                return False
            activation, _, _ = _read(fd, RESUMED)
            if (not isinstance(activation, dict) or set(activation) != {
                    "v", "purpose", "receipt_sha256", "plan_sha256"}
                    or type(activation["v"]) is not int or activation["v"] != 1
                    or activation["purpose"] != PURPOSE):
                return False
            receipt = _receipt(fd, activation["receipt_sha256"])
            return (receipt["plan_sha256"] == activation["plan_sha256"]
                    and _compatible_binding(
                        _binding(path, fd, receipt["binding"]["source_sha256"], static=False),
                        receipt["binding"]))
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError,
            backup_evidence.BackupError, sqlite3.Error):
        return False


def main(argv: list[str] | None = None) -> int:
    """Explicit local CLI; no ambient destination, identity or custody policy."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    check = sub.add_parser("resumed", help="read-only: exit 0 only while an adopted backup has verifiably resumed writers")
    check.add_argument("--destination", required=True)
    for action in ("plan", "approve", "resume"):
        p = sub.add_parser(action)
        p.add_argument("--destination", required=True)
        if action != "resume":
            p.add_argument("--source-sha256", required=True)
        if action != "plan":
            p.add_argument("--confirm-human", action="store_true")
            p.add_argument("--actor", required=True)
            p.add_argument("--reason", required=True)
        if action == "approve":
            p.add_argument("--plan-sha256", required=True)
            p.add_argument("--custody-ref", required=True)
            p.add_argument("--delivery-policy", choices=("hold_all",), required=True)
        if action == "resume":
            p.add_argument("--receipt-sha256", required=True)
    args = vars(parser.parse_args(argv))
    action = args.pop("action")
    if action == "resumed":
        # The independent watchdog and gateway helper ask the checkout instead of
        # copying this proof (IA-099); writers_resumed already fails closed.
        resumed = writers_resumed(args["destination"])
        print(json.dumps({"ok": True, "writers_resumed": resumed}, sort_keys=True))
        return 0 if resumed else 1
    try:
        result = {"plan": plan, "approve": approve, "resume": resume}[action](**args)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError,
            backup_evidence.BackupError, sqlite3.Error) as exc:
        token = str(exc) if isinstance(exc, RestoreConsentError) else "restore_validation_failed"
        print(json.dumps({"ok": False, "error": token}))
        return 1
    print(json.dumps({"ok": True, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

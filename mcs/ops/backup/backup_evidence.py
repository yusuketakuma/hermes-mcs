"""Read backup policy, snapshot inventory and trusted local recovery evidence.

Owns private records and their lock, bounded readonly SQLite observations, and
readiness/status reports. Record locks are acquired by callers across the actual
backup action and evidence publication. This module never obtains keys, runs a
cipher, authenticates a bundle, restores data, starts services or sends anything.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import time
from typing import TypedDict

from ledger import SCHEMA_VERSION, valid_mcs_db
import homecare_catalog
import homecare_modules
import homecare_store
import local_backup
from ledger_static_contract import static_contract_ok
from maintenance_errors import MaintenanceError
from mcs_queries import REPLY_GAP
from stats_math import finite_number
from safe_io import atomic_write, fdopen_owned, fsync_dir
from mcs_util import has_sqlite_sidecars, strict_json

MAX_RECORD_BYTES = 65536
READ_CHUNK = 65536

class _InventoryFormat(TypedDict, total=False):
    v: int


class Inventory(_InventoryFormat):
    schema: int
    counts: dict[str, int | None]
    states: dict[str, dict[str, int] | None]
    metrics: dict[str, int | float | None]
    jobs: dict[str, dict[str, int]] | None
    last_successful_run: float | None


class HomecareInventory(TypedDict):
    migrations: dict[str, int]
    counts: dict[str, int | None]


HOMECARE_COUNT_TABLES = (
    "schema_migrations",
    "staff", "staff_qualifications", "patients", "care_team", "patient_mcs_links",
    "audit_events", "visits", "patient_absences", "patient_locations", "facilities",
    "pharmacy_prescriptions", "pharmacy_prescription_lines",
)



def bundle_ceiling(policy) -> int:
    """Largest encrypted bundle accepted for `policy`: 1% framing plus 1 MiB."""
    return policy.max_snapshot_bytes * 101 // 100 + 1048576



class BackupError(MaintenanceError):
    """A stable reason token, never OpenSSL stderr, key material or DB rows."""



FAILURE_CODES = frozenset({
    "backup_authentication_failed", "backup_bundle_size_or_type_invalid",
    "backup_cipher_failed", "backup_cipher_header_invalid",
    "backup_cipher_unavailable", "backup_copy_limit_exceeded",
    "backup_copy_size_or_type_invalid", "backup_destination_identity_changed",
    "backup_directory_not_private", "backup_drill_requires_new_local_directory",
    "backup_escrow_already_exists", "backup_explicit_snapshot_required",
    "backup_foreign_key_failed", "backup_format_invalid",
    "backup_human_escrow_required", "backup_escrow_attestation_invalid",
    "backup_inspection_budget_exhausted",
    "backup_inspection_budget_invalid", "backup_inspection_size_or_type_invalid",
    "backup_integrity_failed", "backup_invalid_database", "backup_invalid_metric",
    "backup_inventory_mismatch", "backup_io_or_policy_failed",
    "backup_key_already_exists", "backup_key_required", "backup_keychain_key_invalid",
    "backup_keychain_readback_failed", "backup_keychain_store_failed",
    "backup_keychain_unavailable", "backup_manifest_invalid",
    "backup_medium_inspection_limit", "backup_medium_inventory_type_invalid",
    "backup_no_valid_daily_snapshot", "backup_payload_invalid",
    "backup_plain_checksum_failed", "backup_plain_size_mismatch",
    "backup_policy_file_not_private_or_bounded", "backup_policy_required",
    "backup_readback_failed", "backup_receipt_mismatch", "backup_record_invalid",
    "backup_record_not_private_or_bounded",
    "backup_records_require_separate_trusted_directory",
    "backup_restore_destination_collision", "backup_restore_parent_changed",
    "backup_restore_requires_new_local_directory", "backup_retention_capacity",
    "backup_rpo_exceeded_or_unknown", "backup_scratch_must_be_separate",
    "backup_source_changed", "backup_source_requires_separate_directory",
    "backup_state_busy", "backup_state_identity_changed",
    "backup_state_lock_not_private", "backup_state_policy_mismatch",
    "backup_static_snapshot_required", "backup_truncated",
    "backup_trusted_receipt_required", "backup_periodic_state_unverified",
    "backup_periodic_capacity", "backup_periodic_hold",
    "backup_local_name_invalid", "backup_restore_copy_mismatch", "backup_restore_disk_low",
    "backup_homecare_schema_invalid", "backup_homecare_pair_required",
    "backup_homecare_generation_mismatch", "backup_group_size_exceeded",
    "backup_inner_manifest_too_large", "backup_attachment_payload_invalid", "backup_attachment_payload_missing",
    "backup_cloud_policy_required", "backup_cloud_credential_unavailable",
    "backup_cloud_redirect_refused", "backup_cloud_upload_failed",
    "backup_cloud_download_failed", "backup_cloud_size_mismatch",
    "backup_cloud_checksum_mismatch", "backup_cloud_object_lock_missing", "backup_cloud_object_lock_mode_invalid",
    "backup_cloud_object_lock_retention_short", "backup_cloud_bundle_changed",
    "backup_expired_generation_requires_human_approval",
    "backup_prune_unverified_generation", "backup_prune_policy_required",
})



@dataclass(frozen=True, slots=True)
class Records:
    """Pinned local record directory; never a backup-medium receipt fallback."""

    root: Path
    device: int
    inode: int

    def check(self) -> None:
        require_private_directory(self.root)
        st = self.root.stat()
        if (st.st_dev, st.st_ino) != (self.device, self.inode):
            raise BackupError("backup_state_identity_changed")

    def load(self, name: str):
        self.check()
        try:
            fd = os.open(self.root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with fdopen_owned(fd, "rb") as stream:
            st = os.fstat(stream.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                    or stat.S_IMODE(st.st_mode) != 0o600 or st.st_size > MAX_RECORD_BYTES):
                raise BackupError("backup_record_not_private_or_bounded")
            raw = stream.read(MAX_RECORD_BYTES + 1)
            if len(raw) > MAX_RECORD_BYTES:
                raise BackupError("backup_record_not_private_or_bounded")
            try:
                value = strict_json(raw)
            except (ValueError, RecursionError):
                raise BackupError("backup_record_invalid") from None
        if not isinstance(value, dict) or value.get("v") != 1:
            raise BackupError("backup_record_invalid")
        return value

    def write(self, name: str, value) -> None:
        self.check()
        rendered = json.dumps(value, sort_keys=True, allow_nan=False).encode("utf-8")
        if len(rendered) > MAX_RECORD_BYTES:
            raise BackupError("backup_record_invalid")
        atomic_write(str(self.root / name),
                     lambda stream: stream.write(rendered), mode=0o600,
                     binary=True)



def open_records(state_dir: str, policy: BackupPolicy | None = None) -> Records:
    root = Path(state_dir)
    require_private_directory(root)
    if policy is not None:
        medium = Path(policy.destination)
        if root.is_relative_to(medium) or medium.is_relative_to(root):
            raise BackupError("backup_records_require_separate_trusted_directory")
    st = root.stat()
    return Records(root, st.st_dev, st.st_ino)



@contextmanager
def record_lock(records: Records):
    """Own the lock FD; caller keeps this context across action and all records."""
    records.check()
    fd = os.open(records.root / ".backup-state.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with fdopen_owned(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or stat.S_IMODE(st.st_mode) != 0o600):
            raise BackupError("backup_state_lock_not_private")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("backup_state_busy") from None
        yield



def read_state(records: Records, policy: BackupPolicy):
    value = records.load("backup_state.json")
    if value is None:
        return {"v": 1, "policy_id": policy.policy_id}
    if value.get("policy_id") != policy.policy_id:
        raise BackupError("backup_state_policy_mismatch")
    return value



_BUNDLE_NAME = r"snapshot-[0-9a-f]{32}\.mcsb"
_GENERATION_RECEIPTS = "generation_receipts"
_CLOUD_OBJECTS = "cloud_objects"


def _valid_bundle_name(name) -> bool:
    return isinstance(name, str) and re.fullmatch(_BUNDLE_NAME, name) is not None


def valid_generation_proof(proof) -> bool:
    """Strict per-generation proof shape kept outside the small state record."""
    return (isinstance(proof, dict)
            and set(proof) == {"sha256", "created_at", "verified_at", "format_version"}
            and isinstance(proof.get("sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", proof["sha256"]) is not None
            and finite_number(proof.get("created_at")) and proof["created_at"] > 0
            and finite_number(proof.get("verified_at")) and proof["verified_at"] > 0
            and proof.get("format_version") in (1, 3))


def _evidence_directory(records: Records, dirname: str, *, create: bool) -> Path | None:
    records.check()
    root = records.root / dirname
    if not os.path.lexists(root):
        if not create:
            return None
        try:
            root.mkdir(mode=0o700)
        except FileExistsError:
            pass
        except OSError:
            raise BackupError("backup_record_invalid") from None
    require_private_directory(root)
    return root


def _read_evidence(records: Records, dirname: str, validator) -> dict:
    root = _evidence_directory(records, dirname, create=False)
    if root is None:
        return {}
    proofs = {}
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                match = re.fullmatch(r"(" + _BUNDLE_NAME + r")\.json", entry.name)
                if match is None:
                    raise BackupError("backup_record_invalid")
                try:
                    value = records.load(dirname + "/" + entry.name)
                except OSError:
                    raise BackupError("backup_record_invalid") from None
                if (not isinstance(value, dict) or set(value) != {"v", "proof"}
                        or value["v"] != 1 or not validator(value["proof"])):
                    raise BackupError("backup_record_invalid")
                bundle_name = match.group(1)
                proof = value["proof"]
                if dirname == _CLOUD_OBJECTS and proof.get("object") != bundle_name:
                    raise BackupError("backup_record_invalid")
                proofs[bundle_name] = proof
    except OSError:
        raise BackupError("backup_record_invalid") from None
    return proofs


def _write_evidence(records: Records, dirname: str, bundle_name: str, proof, validator) -> None:
    if not _valid_bundle_name(bundle_name) or not validator(proof):
        raise BackupError("backup_record_invalid")
    _evidence_directory(records, dirname, create=True)
    records.write(dirname + "/" + bundle_name + ".json", {"v": 1, "proof": proof})


def _delete_evidence(records: Records, dirname: str, bundle_name: str) -> None:
    if not _valid_bundle_name(bundle_name):
        raise BackupError("backup_record_invalid")
    root = _evidence_directory(records, dirname, create=False)
    if root is None:
        return
    try:
        os.unlink(root / (bundle_name + ".json"))
    except FileNotFoundError:
        return
    except OSError:
        raise BackupError("backup_record_invalid") from None
    fsync_dir(root)


def _legacy_evidence(state, key: str, validator) -> dict:
    legacy = state.get(key)
    if legacy is None:
        return {}
    if not isinstance(legacy, dict):
        raise BackupError("backup_record_invalid")
    proofs = {}
    for name, proof in legacy.items():
        if not _valid_bundle_name(name) or not validator(proof):
            raise BackupError("backup_record_invalid")
        proofs[name] = proof
    return proofs


def _valid_cloud_proof(proof) -> bool:
    if (not isinstance(proof, dict) or set(proof) != {
            "object", "sha256", "size", "uploaded_at",
            "object_lock_retain_until", "object_lock_mode"}):
        return False
    try:
        validate_cloud_success(proof)
    except BackupError:
        return False
    return True


def read_generation_proofs(records: Records, state) -> dict:
    proofs = _legacy_evidence(state, "generation_receipts", valid_generation_proof)
    proofs.update(_read_evidence(records, _GENERATION_RECEIPTS, valid_generation_proof))
    return proofs


def read_cloud_object_proofs(records: Records, state) -> dict:
    proofs = _legacy_evidence(state, "cloud_objects", _valid_cloud_proof)
    proofs.update(_read_evidence(records, _CLOUD_OBJECTS, _valid_cloud_proof))
    if any(proof["object"] != name for name, proof in proofs.items()):
        raise BackupError("backup_record_invalid")
    return proofs


def migrate_generation_receipts(records: Records, state) -> dict:
    """Move pre-shard embedded generation proofs into bounded per-generation records."""
    proofs = _legacy_evidence(state, "generation_receipts", valid_generation_proof)
    for name, proof in proofs.items():
        _write_evidence(records, _GENERATION_RECEIPTS, name, proof, valid_generation_proof)
    if "generation_receipts" not in state:
        return state
    update = dict(state)
    update.pop("generation_receipts", None)
    return update


def migrate_cloud_objects(records: Records, state) -> dict:
    """Move pre-shard embedded cloud proofs into bounded per-object records."""
    proofs = _legacy_evidence(state, "cloud_objects", _valid_cloud_proof)
    for name, proof in proofs.items():
        _write_evidence(records, _CLOUD_OBJECTS, name, proof, _valid_cloud_proof)
    if "cloud_objects" not in state:
        return state
    update = dict(state)
    update.pop("cloud_objects", None)
    return update


def write_generation_proof(records: Records, bundle_name: str, proof) -> None:
    _write_evidence(records, _GENERATION_RECEIPTS, bundle_name, proof, valid_generation_proof)


def delete_generation_proof(records: Records, bundle_name: str) -> None:
    _delete_evidence(records, _GENERATION_RECEIPTS, bundle_name)


def write_cloud_object_proof(records: Records, proof) -> None:
    if isinstance(proof, dict):
        bundle_name = proof.get("object")
    else:
        bundle_name = None
    _write_evidence(records, _CLOUD_OBJECTS, bundle_name, proof, _valid_cloud_proof)



def _tier_counts(timestamps: list[float]) -> dict[str, int]:
    """Distinct local day, ISO week and month represented by generation times."""
    days, weeks, months = set(), set(), set()
    import datetime as _datetime
    for value in timestamps:
        date = _datetime.date.fromtimestamp(value)
        iso = date.isocalendar()
        days.add(date.toordinal())
        weeks.add((iso.year, iso.week))
        months.add((date.year, date.month))
    return {"daily": len(days), "weekly": len(weeks), "monthly": len(months)}


def _method_report(times: list[float] | None, immutable_times: list[float],
                   policy: BackupPolicy, *, policy_evaluated: bool) -> dict:
    now = time.time()
    counts = _tier_counts(times) if times is not None else None
    required = ({"daily": policy.generation_retention.daily,
                 "weekly": policy.generation_retention.weekly,
                 "monthly": policy.generation_retention.monthly}
                if policy.generation_retention is not None else None)
    meets = None
    if required is not None and policy_evaluated and counts is not None:
        meets = all(counts[name] >= required[name] for name in ("daily", "weekly", "monthly"))
    return {"latest_at": max(times) if times else None,
            "generation_count": len(times) if times is not None else None,
            "immutable_count": sum(1 for value in immutable_times if value > now),
            "tier_counts": counts,
            "required_tier_counts": required if policy_evaluated else None,
            "meets_required_generations": meets,
            "policy_evaluated": policy_evaluated}


def _scan_generation_files(root: Path, pattern: str, *, limit: int = 10000) -> list[float] | None:
    try:
        require_private_directory(root)
        # one generation per rotation day: an interrupted compression leaves
        # both the plain copy and its .xz form, and the plain copy is the one
        # whose freshness the rotation itself reports
        by_day = {}
        with os.scandir(root) as entries:
            for count, entry in enumerate(entries, 1):
                if count > limit:
                    return None
                if re.fullmatch(pattern, entry.name) is None:
                    continue
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(st.st_mode):
                    key = entry.name.removesuffix(".xz")
                    if key not in by_day or not entry.name.endswith(".xz"):
                        by_day[key] = st.st_mtime
        return list(by_day.values())
    except (OSError, BackupError):
        return None


def _scan_generation_names(root: Path, pattern: str, *, limit: int = 10000) -> list[str] | None:
    try:
        require_private_directory(root)
        names = []
        with os.scandir(root) as entries:
            for count, entry in enumerate(entries, 1):
                if count > limit:
                    return None
                if re.fullmatch(pattern, entry.name) is None:
                    continue
                st = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(st.st_mode):
                    names.append(entry.name)
        return names
    except (OSError, BackupError):
        return None


def _proven_offsite_times(names: list[str] | None, proofs) -> tuple[list[float] | None, int | None]:
    """Generation evidence from strict local receipts plus file existence.

    This is a retention/inventory signal, not byte-level restorability proof;
    verify/drill remains the byte-level check and prune rehashes before deletion.
    """
    if names is None:
        return None, None
    if not isinstance(proofs, dict):
        proofs = {}
    times = []
    unproven = 0
    for name in names:
        proof = proofs.get(name)
        if not valid_generation_proof(proof):
            unproven += 1
            continue
        times.append(proof["created_at"])
    return times, unproven


def generation_methods(state_dir: str, policy: BackupPolicy, state) -> dict:
    """Redacted per-medium generation evidence without opening databases or network sockets."""
    records = open_records(state_dir, policy)
    # older daily generations are kept compressed; they still count as local generations
    local_times = _scan_generation_files(Path(state_dir) / "backups", r"ledger-[0-9]{8}\.db(\.xz)?")
    offsite_names = _scan_generation_names(
        Path(policy.destination), r"snapshot-[0-9a-f]{32}\.mcsb")
    generation_evidence_error = False
    try:
        generation_proofs = read_generation_proofs(records, state)
    except BackupError:
        generation_proofs = {}
        generation_evidence_error = True
    offsite_times, unproven_offsite = _proven_offsite_times(
        offsite_names, generation_proofs)
    now = time.time()
    cloud_times: list[float] = []
    cloud_lock_until: list[float] = []
    cloud_evidence_error = False
    try:
        objects = read_cloud_object_proofs(records, state)
    except BackupError:
        objects = {}
        cloud_evidence_error = True
    for value in objects.values():
        uploaded = value.get("uploaded_at")
        retain = value.get("object_lock_retain_until")
        if finite_number(uploaded) and 0 <= uploaded <= now:
            cloud_times.append(uploaded)
            if value.get("object_lock_mode") == "COMPLIANCE" and finite_number(retain):
                cloud_lock_until.append(retain)
    offsite_report = _method_report(offsite_times, [], policy, policy_evaluated=True)
    offsite_report["evidence_basis"] = "strict_receipt_created_at_and_file_existence_not_byte_revalidation"
    offsite_report["unproven_file_count"] = unproven_offsite
    offsite_report["evidence_error"] = generation_evidence_error
    methods = {
        "local": _method_report(local_times, [], policy, policy_evaluated=False),
        "offsite": offsite_report,
    }
    if policy.cloud is not None:
        cloud_report = _method_report(
            cloud_times, cloud_lock_until, policy, policy_evaluated=True)
        cloud_report["evidence_basis"] = "successful_upload_records_not_remote_listing"
        cloud_report["evidence_error"] = cloud_evidence_error
        methods["cloud"] = cloud_report
    return methods


def validate_cloud_success(result) -> dict:
    if (not isinstance(result, dict)
            or not isinstance(result.get("object"), str)
            or re.fullmatch(r"snapshot-[0-9a-f]{32}\.mcsb", result["object"]) is None
            or not isinstance(result.get("sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", result["sha256"]) is None
            or type(result.get("size")) is not int or result["size"] < 1
            or not finite_number(result.get("uploaded_at")) or result["uploaded_at"] <= 0
            or result.get("object_lock_mode") != "COMPLIANCE"
            or not finite_number(result.get("object_lock_retain_until"))
            or result["object_lock_retain_until"] <= result["uploaded_at"]):
        raise BackupError("backup_record_invalid")
    return {"object": result["object"], "sha256": result["sha256"], "size": result["size"],
            "uploaded_at": result["uploaded_at"],
            "object_lock_retain_until": result["object_lock_retain_until"],
            "object_lock_mode": result["object_lock_mode"]}


def record_cloud_success(records: Records, state, result) -> dict:
    """Record cloud success independently; never revise local offsite evidence."""
    proof = validate_cloud_success(result)
    state = migrate_cloud_objects(records, state)
    # As with local generations, unrelated corrupt historical cloud proof
    # shards must not erase evidence of an upload that has already succeeded.
    write_cloud_object_proof(records, proof)
    update = {**state,
              "last_cloud_upload_at": proof["uploaded_at"],
              "last_cloud_upload_status": "ok",
              "last_cloud_object": proof["object"]}
    update.pop("last_cloud_error", None)
    records.write("backup_state.json", update)
    return update


def record_cloud_failure(records: Records, state, exc: BaseException) -> dict:
    """Record cloud failure independently; never revoke a completed local backup."""
    update = {**state, "last_cloud_upload_attempt_at": time.time(),
              "last_cloud_upload_status": "failed",
              "last_cloud_error": failure_code(exc)}
    records.write("backup_state.json", update)
    return update


def status(state_dir: str, policy: BackupPolicy
           ) -> dict[str, str | int | float | bool | None]:
    """Read redacted local status without keys, SQLite, writes or service calls."""
    policy.validate()
    records = open_records(state_dir, policy)
    state = read_state(records, policy)
    out: dict[str, str | int | float | bool | None] = {
        "v": 1, "policy_id": policy.policy_id,
        "max_rpo_seconds": policy.max_rpo_seconds}
    for field in ("last_offsite_at", "last_offsite_attempt_at", "last_verify_at",
                  "last_drill_at", "last_escrow_drill_at", "last_restore_at",
                  "source_last_successful_run", "last_verified_source_at", "last_bundle_created_at"):
        value = state.get(field)
        if value is not None and (
                not finite_number(value) or value < 0):
            raise BackupError("backup_record_invalid")
        out[field] = value
    escrow = state.get("last_escrow_drill_record")
    proof = None
    if isinstance(escrow, str) and re.fullmatch(r"drills/[0-9a-f]{32}\.json", escrow):
        require_private_directory(records.root / "drills")
        proof = records.load(escrow)
    if not (proof and proof.get("policy_id") == policy.policy_id
            and proof.get("action") == "drill" and proof.get("key_source") == "key_fd"
            and proof.get("escrow_custody_confirmed") is True
            and proof.get("escrow_verified_at") == out["last_escrow_drill_at"]
            and isinstance(proof.get("escrow_reason_sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", proof["escrow_reason_sha256"])):
        out["last_escrow_drill_at"] = None
    source_at = out["source_last_successful_run"]
    age = time.time() - source_at if isinstance(source_at, (int, float)) \
        and not isinstance(source_at, bool) else None
    out["rpo_seconds"] = age
    out["within_rpo"] = (0 <= age <= policy.max_rpo_seconds) if age is not None else None
    offsite_at = out["last_bundle_created_at"]
    out["bundle_age_seconds"] = (time.time() - offsite_at
        if isinstance(offsite_at, (int, float)) else None)
    out["snapshot_data_lag_seconds"] = (offsite_at - source_at
        if isinstance(offsite_at, (int, float)) and isinstance(source_at, (int, float)) else None)
    out["last_verify_key_source"] = (state.get("last_verify_key_source")
        if state.get("last_verify_key_source") in ("keychain", "key_fd") else None)
    for field in ("last_cloud_upload_at", "last_cloud_upload_attempt_at"):
        value = state.get(field)
        if value is not None and (not finite_number(value) or value < 0):
            raise BackupError("backup_record_invalid")
        out[field] = value
    out["last_cloud_upload_status"] = (state.get("last_cloud_upload_status")
        if state.get("last_cloud_upload_status") in ("ok", "failed") else None)
    out["last_cloud_error"] = (state.get("last_cloud_error")
        if state.get("last_cloud_error") in FAILURE_CODES else None)
    out["last_ssd_prune_at"] = (state.get("last_ssd_prune_at")
        if finite_number(state.get("last_ssd_prune_at")) else None)
    out["last_ssd_prune_status"] = (state.get("last_ssd_prune_status")
        if state.get("last_ssd_prune_status") in ("ok", "unverified", "partial_failed") else None)
    deleted_count = state.get("last_ssd_prune_deleted_count")
    out["last_ssd_prune_deleted_count"] = (deleted_count
        if type(deleted_count) is int and deleted_count >= 0 else None)
    out["recovery_scope"] = "collect_only"
    out["expired_bundle_override_available"] = True
    out["methods"] = generation_methods(state_dir, policy, state)
    escrow_interval = policy.independent_escrow_interval_seconds
    if escrow_interval is not None:
        escrow_at = out["last_escrow_drill_at"]
        out["independent_escrow_interval_seconds"] = escrow_interval
        out["independent_escrow_overdue"] = (
            escrow_at is None or time.time() - escrow_at >= escrow_interval)
    out["last_action"] = state.get("last_action") if state.get("last_action") in (
        "offsite", "verify", "drill", "restore") else None
    # A later verify/drill success must not hide a failed offsite attempt.
    out["last_attempt_failed"] = "failed" in (
        state.get("last_action_status"), state.get("last_offsite_status"))
    # The offsite cause first: a later verify success must not hide it.
    cause = (state.get("last_offsite_error") if state.get("last_offsite_status") == "failed"
             else state.get("last_error") if state.get("last_action_status") == "failed"
             else None)
    out["last_failure_code"] = (cause if isinstance(cause, str) and cause in FAILURE_CODES
                                else None)
    if policy.periodic_drill is not None:
        out.update(periodic_drill_status(records, policy, state))
        attempt = state.get("periodic_drill_attempt")
        token = attempt.get("id") if isinstance(attempt, dict) else None
        out["periodic_attempt_id"] = token if (isinstance(token, str)
            and re.fullmatch(r"[0-9a-f]{32}", token)) else None
    return out



def record_failure(records: Records, state, action: str, exc: BaseException) -> None:
    """Persist only allowlisted failure tokens under the caller-held record lock."""
    now = time.time()
    code = failure_code(exc)
    failed = {"last_action": action, "last_action_status": "failed",
              "last_attempt_at": now, "last_error": code}
    if action == "offsite":
        failed.update(last_offsite_status="failed", last_offsite_attempt_at=now,
                      last_offsite_error=code)
    records.write("backup_state.json", {**state, **failed})


def failure_code(exc: BaseException) -> str:
    """The recorded cause: a known fixed code, else the generic token."""
    code = str(exc) if isinstance(exc, BackupError) else None
    return code if code in FAILURE_CODES else "backup_io_or_policy_failed"



def record_evidence_result(result) -> dict:
    """Bounded local-record form of a backup/verification result.

    Member hashes and authenticated member lists remain inside the encrypted
    bundle and the restore/drill destination's member evidence file. They are
    not duplicated into small state or drill records.
    """
    bounded = dict(result)
    bounded.pop("member_sha256", None)
    bounded.pop("members", None)
    return bounded


def record_success(records: Records, state, action: str, result, *,
                    key_source: str = "unknown", destination: str | None = None,
                    escrow_reason: str | None = None,
                    approval_reason: str | None = None,
                    max_steps: int | None = None, deadline: float | None = None) -> dict:
    if escrow_reason is not None and (action != "drill" or key_source != "key_fd"
            or not isinstance(escrow_reason, str) or not escrow_reason.strip()
            or len(escrow_reason) > 2000):
        raise BackupError("backup_escrow_attestation_invalid")
    if approval_reason is not None and (action not in ("verify", "drill", "restore")
            or not isinstance(approval_reason, str) or not approval_reason.strip()
            or len(approval_reason) > 2000):
        raise BackupError("backup_escrow_attestation_invalid")
    # Caller retains record_lock across the completed action and these writes.
    state = migrate_generation_receipts(records, state)
    state = migrate_cloud_objects(records, state)
    now = time.time()
    update = {**state, "last_action": action, "last_action_status": "ok",
              "last_attempt_at": now}
    update.pop("last_error", None)
    if approval_reason is not None:
        update["last_expired_generation_approval"] = {
            "at": now, "action": action,
            "reason_sha256": hashlib.sha256(approval_reason.encode()).hexdigest(),
            "receipt_sha256": result.get("sha256")}
    if action == "offsite":
        update.pop("last_offsite_error", None)
        name = Path(result["bundle"]).name
        proof = {"sha256": result["sha256"],
                 "created_at": result["created_at"], "verified_at": now,
                 "format_version": result.get("format_version", 1)}
        if _valid_bundle_name(name):
            # Recording the just-created generation must not reread unrelated
            # historical shards: one corrupt shard makes health/prune fail
            # closed, but it must not stop new backups from being preserved.
            write_generation_proof(records, name, proof)
        update.update(last_offsite_at=now,
                      last_offsite_status="ok", last_offsite_attempt_at=now,
                      receipt=record_evidence_result(result),
                      last_bundle_created_at=result["created_at"],
                      source_last_successful_run=result["last_successful_run"])
    else:
        update.update(last_verify_at=result["verified_at"],
                      last_verified_source_at=result["inventory"]["last_successful_run"],
                      last_verify_key_source=key_source)
        if action in ("drill", "restore"):
            folder = records.root / "drills"
            folder.mkdir(mode=0o700, exist_ok=True)
            require_private_directory(folder)
            name = "drills/" + os.urandom(16).hex() + ".json"
            records.write(name, {"v": 1, "action": action, "completed_at": now,
                                "policy_id": state["policy_id"], "key_source": key_source,
                                "recovery_scope": "collect_only", "delivery_policy": "hold_all",
                                "outbound_attempts": 0,
                                "escrow_custody_confirmed": escrow_reason is not None,
                                "escrow_verified_at": now if escrow_reason is not None else None,
                                "escrow_reason_sha256": (hashlib.sha256(escrow_reason.encode()).hexdigest()
                                    if escrow_reason is not None else None),
                                "expired_generation_approval": ({
                                    "reason_sha256": hashlib.sha256(approval_reason.encode()).hexdigest(),
                                    "receipt_sha256": result.get("sha256")}
                                    if approval_reason is not None else None),
                                "held_render_count": held_render_count(destination, **(
                                    {"max_steps": max_steps, "deadline": deadline}
                                    if max_steps is not None else {})),
                                "report": record_evidence_result(result)})
            if escrow_reason is not None:
                update["last_escrow_drill_at"] = now
                update["last_escrow_drill_record"] = name
            update["last_" + action + "_at"] = now
            update["last_" + action + "_record"] = name
    records.write("backup_state.json", update)
    return update



def held_render_count(destination: str | None, *, max_steps: int | None = None,
                      deadline: float | None = None) -> int | None:
    if destination is None:
        return None
    try:
        with _inventory_connection((Path(destination) / "ledger.db").resolve(), max_steps, deadline) as db:
            columns = {r[1] for r in db.execute("PRAGMA table_info(notification_renders)")}
            if "state" not in columns:
                return None
            part_columns = {r[1] for r in db.execute("PRAGMA table_info(notification_render_parts)")}
            pending_parts = ""
            if {'state', 'delivery_id'} <= part_columns:
                pending_parts = (" OR EXISTS(SELECT 1 FROM notification_render_parts p "
                                 "WHERE p.delivery_id=r.delivery_id "
                                 "AND p.state IN ('pending','unknown','held'))")
            return db.execute("SELECT COUNT(*) FROM notification_renders r "
                              "WHERE r.state!='cancelled' AND "
                              "(r.state IN ('queued','sending','unknown','held')" +
                              pending_parts + ")").fetchone()[0]
    except (sqlite3.Error, OSError, ValueError):
        return None



def require_private_directory(path: Path) -> None:
    st = path.lstat()
    if (not path.is_absolute() or path.resolve() != path
            or not stat.S_ISDIR(st.st_mode)
            or stat.S_IMODE(st.st_mode) != 0o700 or st.st_uid != os.getuid()):
        raise BackupError("backup_directory_not_private")



@dataclass(frozen=True, slots=True)
class PeriodicDrill:
    """Owner opt-in to one retained plaintext slot, including incomplete work."""

    interval_seconds: int
    max_steps: int
    max_seconds: float
    max_records: int
    retain_plaintext: bool
    source: str = "offsite"

    def validate(self):
        if (self.retain_plaintext is not True
                or self.source not in ("offsite", "cloud")
                or any(type(value) is not int or value < 1 for value in (
                    self.interval_seconds, self.max_steps, self.max_records))
                or not 100 <= self.max_steps <= 1_000_000_000
                or self.max_records > 1000
                or not finite_number(self.max_seconds) or not 0 < self.max_seconds <= 3600):
            raise BackupError("backup_policy_required")


@dataclass(frozen=True, slots=True)
class GenerationRetention:
    """Owner-explicit generation targets; absent means no judgement, never a default."""

    daily: int
    weekly: int
    monthly: int

    def validate(self):
        if any(type(value) is not int or value < 1 or value > 10000
               for value in (self.daily, self.weekly, self.monthly)):
            raise BackupError("backup_policy_required")


@dataclass(frozen=True, slots=True)
class SsdPrunePolicy:
    """Opt-in thinning of the encrypted removable medium after verified successes."""

    enabled: bool
    daily: int
    weekly: int
    monthly: int

    def validate(self):
        if (type(self.enabled) is not bool or any(
                type(value) is not int or value < 1 or value > 10000
                for value in (self.daily, self.weekly, self.monthly))):
            raise BackupError("backup_prune_policy_required")


@dataclass(frozen=True, slots=True)
class CloudPolicy:
    """Owner-explicit S3-compatible destination and separated credential names."""

    endpoint: str
    bucket: str
    region: str
    region_jurisdiction: str
    url_style: str
    write_access_key_env: str
    write_secret_key_env: str
    read_access_key_env: str
    read_secret_key_env: str
    timeout_seconds: int
    require_object_lock: bool
    min_retention_seconds: int


@dataclass(frozen=True, slots=True)
class BackupPolicy:
    """Explicit owner decisions; no destination or authorization defaults."""

    destination: str
    destination_device: int
    destination_inode: int
    scratch_dir: str
    policy_id: str
    key_custody_confirmed: bool
    allow_os_openssl: bool
    max_snapshots: int
    deletion: str
    max_rpo_seconds: int
    max_snapshot_bytes: int
    periodic_drill: PeriodicDrill | None = None
    generation_retention: GenerationRetention | None = None
    ssd_prune: SsdPrunePolicy | None = None
    cloud: CloudPolicy | None = None
    independent_escrow_interval_seconds: int | None = None

    def validate(self) -> None:
        if (not isinstance(self.policy_id, str)
                or re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.policy_id) is None
                or self.key_custody_confirmed is not True
                or self.allow_os_openssl is not True or self.deletion != "manual"
                or type(self.max_snapshots) is not int or self.max_snapshots < 1
                or type(self.max_rpo_seconds) is not int or self.max_rpo_seconds < 1
                or type(self.max_snapshot_bytes) is not int or self.max_snapshot_bytes < 1
                or not isinstance(self.destination, str)
                or not isinstance(self.scratch_dir, str)
                or type(self.destination_device) is not int
                or type(self.destination_inode) is not int):
            raise BackupError("backup_policy_required")
        if self.periodic_drill is not None:
            if not isinstance(self.periodic_drill, PeriodicDrill):
                raise BackupError("backup_policy_required")
            self.periodic_drill.validate()
        if self.generation_retention is not None:
            if not isinstance(self.generation_retention, GenerationRetention):
                raise BackupError("backup_policy_required")
            self.generation_retention.validate()
        if self.ssd_prune is not None:
            if not isinstance(self.ssd_prune, SsdPrunePolicy):
                raise BackupError("backup_prune_policy_required")
            self.ssd_prune.validate()
        if self.cloud is not None:
            if not isinstance(self.cloud, CloudPolicy):
                raise BackupError("backup_cloud_policy_required")
            import cloud_s3
            cloud_s3.validate_cloud_policy(self.cloud)
        if self.independent_escrow_interval_seconds is not None and (
                type(self.independent_escrow_interval_seconds) is not int
                or self.independent_escrow_interval_seconds < 1):
            raise BackupError("backup_policy_required")
        dest, scratch = Path(self.destination), Path(self.scratch_dir)
        for path in (dest, scratch):
            require_private_directory(path)
        if dest.is_relative_to(scratch) or scratch.is_relative_to(dest):
            raise BackupError("backup_scratch_must_be_separate")
        st = dest.stat()
        if (st.st_dev, st.st_ino) != (
                self.destination_device, self.destination_inode):
            raise BackupError("backup_destination_identity_changed")



def load_policy(path: str | Path, *, require_scheduled: bool = False) -> tuple[BackupPolicy | None, bool]:
    """Read a bounded private owner policy; callers separately validate the medium."""
    path = Path(path)
    require_private_directory(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with fdopen_owned(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if (not path.is_absolute() or not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600
                or st.st_size > MAX_RECORD_BYTES):
            raise BackupError("backup_policy_file_not_private_or_bounded")
        raw = handle.read(MAX_RECORD_BYTES + 1)
        if len(raw) > MAX_RECORD_BYTES:
            raise BackupError("backup_policy_file_not_private_or_bounded")
        document = strict_json(raw)
    if not isinstance(document, dict):
        raise BackupError("backup_policy_required")
    scheduled = document.pop("scheduled", False)
    if type(scheduled) is not bool:
        raise BackupError("backup_policy_required")
    if require_scheduled and not scheduled:
        return None, False
    periodic = document.get("periodic_drill")
    if periodic is not None:
        if not isinstance(periodic, dict):
            raise BackupError("backup_policy_required")
        document["periodic_drill"] = PeriodicDrill(**periodic)
        document["periodic_drill"].validate()
    retention = document.get("generation_retention")
    if retention is not None:
        if not isinstance(retention, dict):
            raise BackupError("backup_policy_required")
        document["generation_retention"] = GenerationRetention(**retention)
        document["generation_retention"].validate()
    prune = document.get("ssd_prune")
    if prune is not None:
        if not isinstance(prune, dict):
            raise BackupError("backup_prune_policy_required")
        document["ssd_prune"] = SsdPrunePolicy(**prune)
        document["ssd_prune"].validate()
    cloud = document.get("cloud")
    if cloud is not None:
        if not isinstance(cloud, dict):
            raise BackupError("backup_cloud_policy_required")
        try:
            document["cloud"] = CloudPolicy(**cloud)
        except TypeError:
            raise BackupError("backup_cloud_policy_required") from None
    return BackupPolicy(**document), scheduled



def periodic_drill_fingerprint(policy: BackupPolicy) -> str:
    """Bind periodic proof to the full owner policy, including the scratch slot."""
    document = asdict(policy)
    for key in ("generation_retention", "ssd_prune", "cloud", "independent_escrow_interval_seconds"):
        if document.get(key) is None:
            document.pop(key, None)
    return hashlib.sha256(json.dumps(document, sort_keys=True,
                                     allow_nan=False).encode()).hexdigest()


def periodic_drill_status(records: Records, policy: BackupPolicy, state) -> dict:
    """Decide due/blocked without opening a bundle or obtaining a key."""
    settings = policy.periodic_drill
    if settings is None:
        return {"periodic_drill_status": "disabled", "periodic_drill_due": False}
    settings.validate()
    fingerprint = periodic_drill_fingerprint(policy)
    attempt = state.get("periodic_drill_attempt")
    last = state.get("last_periodic_drill_at")
    now = time.time()
    result = {"periodic_drill_due": True, "periodic_drill_status": "due"}
    if not finite_number(now) or (last is not None and (
            not finite_number(last) or not 0 <= last <= now)):
        return {"periodic_drill_status": "unverified", "periodic_drill_due": None}
    if attempt is not None:
        if (not isinstance(attempt, dict) or attempt.get("policy_fingerprint") != fingerprint
                or not isinstance(attempt.get("id"), str)
                or re.fullmatch(r"[0-9a-f]{32}", attempt["id"]) is None
                or attempt.get("status") != "complete"
                or attempt.get("completed_at") != last or last is None):
            return {"periodic_drill_status": "unverified", "periodic_drill_due": None}
        name = attempt.get("record")
        if not isinstance(name, str) or re.fullmatch(r"drills/[0-9a-f]{32}\.json", name) is None:
            return {"periodic_drill_status": "unverified", "periodic_drill_due": None}
        require_private_directory(records.root / "drills")
        proof = records.load(name)
        report = proof.get("report") if proof is not None else None
        if (not proof or proof.get("action") != "drill" or proof.get("policy_id") != policy.policy_id
                or proof.get("completed_at") != last
                or not isinstance(report, dict) or report.get("sha256") != attempt.get("sha256")
                or report.get("restore_pending") is not True):
            return {"periodic_drill_status": "unverified", "periodic_drill_due": None}
        result["periodic_drill_due"] = now - last >= settings.interval_seconds
    elif last is not None:
        return {"periodic_drill_status": "unverified", "periodic_drill_due": None}
    if os.path.lexists(Path(policy.scratch_dir) / "periodic-drill"):
        result["periodic_drill_status"] = "occupied"
    elif not result["periodic_drill_due"]:
        result["periodic_drill_status"] = "not_due"
    return result


def review_periodic_drill(records: Records, policy: BackupPolicy, *, attempt_id: str,
                          reason: str) -> dict:
    """Record human review of one interrupted slot after its manual removal."""
    state = read_state(records, policy)
    attempt = state.get("periodic_drill_attempt")
    if (policy.periodic_drill is None or not isinstance(attempt_id, str)
            or re.fullmatch(r"[0-9a-f]{32}", attempt_id) is None
            or not isinstance(reason, str) or not reason.strip() or len(reason) > 2000
            or not isinstance(attempt, dict) or attempt.get("id") != attempt_id
            or attempt.get("status") not in ("started", "failed")
            or attempt.get("policy_fingerprint") != periodic_drill_fingerprint(policy)
            or os.path.lexists(Path(policy.scratch_dir) / "periodic-drill")):
        raise BackupError("backup_periodic_state_unverified")
    folder = records.root / "drills"
    folder.mkdir(mode=0o700, exist_ok=True)
    require_private_directory(folder)
    name = "drills/" + os.urandom(16).hex() + ".json"
    records.write(name, {"v": 1, "action": "periodic_review", "policy_id": policy.policy_id,
                        "at": time.time(), "human_confirmed": True, "attempt": attempt,
                        "reason_sha256": hashlib.sha256(reason.encode()).hexdigest()})
    records.write("backup_state.json", {**state,
        "periodic_drill_attempt": state.get("last_periodic_drill_success"),
        "last_periodic_review_record": name})
    return {"status": "reviewed", "attempt_id": attempt_id, "record": name}


def check_fresh(timestamp: float | None, policy: BackupPolicy) -> None:
    now = time.time()
    if (not finite_number(timestamp)
            or not 0 <= now - timestamp <= policy.max_rpo_seconds):
        raise BackupError("backup_rpo_exceeded_or_unknown")



class _InspectionBudgetExhausted(BackupError):
    """An incomplete readonly inspection, never a zero-count success."""



def _bounded_inventory_schema(db: sqlite3.Connection) -> None:
    """Validate the shared recovery contract on borrowed DB; never close or commit."""
    if not static_contract_ok(db, schema_version=SCHEMA_VERSION):
        raise BackupError("backup_invalid_database")



@contextmanager
def _inventory_connection(path: Path, max_steps: int | None, deadline: float | None,
                          schema_check=_bounded_inventory_schema):
    """Own and close one immutable readonly connection; never borrow or commit.

    A supplied budget covers schema validation and every query. Exhaustion is
    unknown evidence, never an observed zero; the progress handler is cleared.
    """
    with closing(sqlite3.connect(
            path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        remaining = max_steps
        exhausted = False

        def progress() -> int:
            nonlocal remaining, exhausted
            assert remaining is not None
            remaining -= 100
            exhausted = remaining < 0 or (
                deadline is not None and time.monotonic() >= deadline)
            return int(exhausted)

        if max_steps is not None:
            db.set_progress_handler(progress, 100)
        try:
            if max_steps is not None:
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("PRAGMA query_only=ON")
                db.execute("PRAGMA busy_timeout=0")
                if schema_check is not None:
                    schema_check(db)
            yield db
            if max_steps is not None and deadline is not None and time.monotonic() >= deadline:
                raise _InspectionBudgetExhausted("backup_inspection_budget_exhausted")
        except sqlite3.DatabaseError:
            if exhausted:
                raise _InspectionBudgetExhausted(
                    "backup_inspection_budget_exhausted") from None
            raise
        finally:
            if max_steps is not None:
                db.set_progress_handler(None, 0)



def inventory_snapshot(path: Path, *, version: int = 2, max_steps: int | None = None,
               deadline: float | None = None) -> Inventory:
    """Validate static SQLite and report allowlisted counts; default v2 sets saved format."""
    if type(version) is not int or version not in (1, 2):
        raise BackupError("backup_inventory_mismatch")
    if max_steps is None and not valid_mcs_db(str(path)):
        raise BackupError("backup_invalid_database")
    with _inventory_connection(path, max_steps, deadline) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise BackupError("backup_integrity_failed")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BackupError("backup_foreign_key_failed")
        tables = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        counts = {t: db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                  if t in tables else None for t in (
                      "patients", "messages", "attachments", "fetch_jobs",
                      "notify_outbox", "requests", "command_receipts")}
        latest = db.execute(
            "SELECT MAX(finished_at) FROM runs WHERE status='ok'").fetchone()[0]
        # Never copy state values verbatim: a corrupted/malicious row could
        # contain PHI in a nominal enum column. Unknown states are counted.
        states: dict[str, dict[str, int] | None] = {}
        for table, column, allowed in (
            ("patients", "fetch_state", ("pending", "ok", "failed")),
            ("messages", "body_state", ("unknown", "snippet", "full", "deleted")),
            ("fetch_jobs", "state", ("pending", "done", "failed")),
            ("attachments", "state",
             ("pending", "downloaded", "failed", "pruned", "withdrawn")),
            ("notify_outbox", "state", ("pending", "accepted", "failed")),
        ):
            if version == 2 and table == "patients":
                allowed = ("pending", "complete", "incomplete", "forbidden")
            elif version == 2 and table == "notify_outbox":
                allowed = ("pending", "accepted", "failed", "suppressed")
            columns = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
            if column not in columns:
                states[table] = None
                continue
            groups = dict.fromkeys((*allowed, "other"), 0)
            for value, count in db.execute(
                    f'SELECT "{column}",COUNT(*) FROM "{table}" GROUP BY "{column}"'):
                groups[value if value in allowed else "other"] += count
            states[table] = groups
        metrics: dict[str, int | float | None] = {}
        for name, table, required, query in (
            ("history_floor_unset", "patients", {"history_floor"},
             "SELECT COUNT(*) FROM patients WHERE history_floor IS NULL"),
            ("history_floor_end", "patients", {"history_floor"},
             "SELECT COUNT(*) FROM patients WHERE history_floor=-1"),
            ("history_floor_cutoff", "patients", {"history_floor"},
             "SELECT COUNT(*) FROM patients WHERE history_floor>0"),
            ("archived", "patients", {"is_archived"},
             "SELECT COUNT(*) FROM patients WHERE is_archived=1"),
            ("latest_message", "messages", {"posted_at_ts"},
             "SELECT MAX(posted_at_ts) FROM messages"),
            ("incomplete_reply_roots", "messages", {"body_state"},
             f"SELECT COUNT(*) FROM messages m WHERE {REPLY_GAP}"),
            ("coverage_lag_max", "patients", {"coverage_ts"},
             """SELECT MAX(MAX(0,COALESCE((SELECT MAX(posted_at_ts)
             FROM messages m WHERE m.project_id=p.project_id),0)
             -COALESCE(coverage_ts,0))) FROM patients p"""),
            ("held_notifications", "notify_outbox", {"state", "next_try"},
             "SELECT COUNT(*) FROM notify_outbox WHERE state='failed' AND next_try IS NULL"),
        ):
            columns = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
            value = db.execute(query).fetchone()[0] if required <= columns else None
            if value is not None and not finite_number(value):
                raise BackupError("backup_invalid_metric")
            metrics[name] = value
        jobs: dict[str, dict[str, int]] | None = None
        if "fetch_jobs" in tables:
            kinds = ("reply", "thread", "history", "reconcile", "semantic")
            if version == 2:
                kinds = ("reply", "thread", "history", "history_head", "reconcile", "discovery",
                         "semantic", "extract_qc", "semantic_sched", "extract_claim", "extract_stale_gc",
                         "intervention_source_reconcile", "patient_context_summary_quality_claim",
                         "semantic_intake_unstored_v1", "semantic_intake_unstored_epoch_v1",
                         "semantic_intake_unstored_root_v1", "semantic_intake_archive_v1")
            jobs = {k: dict.fromkeys(("pending", "done", "failed", "other"), 0)
                    for k in (*kinds, "other")}
            for kind, state, count in db.execute(
                    "SELECT kind,state,COUNT(*) FROM fetch_jobs GROUP BY kind,state"):
                jobs[kind if kind in kinds else "other"][
                    state if state in ("pending", "done", "failed") else "other"] += count
        result: Inventory = {"schema": db.execute("PRAGMA user_version").fetchone()[0],
                "counts": counts, "states": states, "metrics": metrics, "jobs": jobs,
                "last_successful_run": latest}
        if version == 2:
            result["v"] = 2
        return result


def homecare_inventory_snapshot(path: Path, *, max_steps: int | None = None,
                                deadline: float | None = None) -> HomecareInventory:
    """Validate a static home-care DB and report migrations and fixed redacted table counts."""
    with _inventory_connection(path, max_steps, deadline, schema_check=None) as db:
        if not local_backup.homecare_integrity_ok(db, full=True):
            raise BackupError("backup_integrity_failed")
        migrations = local_backup.homecare_migrations(db)
        known_modules = {"core", *homecare_catalog.AVAILABLE}
        if (migrations is None or any(
                module not in known_modules
                or re.fullmatch(r"[a-z][a-z0-9]{1,30}", module) is None
                or type(number) is not int or number < 1
                for module, number in migrations.items())):
            raise BackupError("backup_homecare_schema_invalid")
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        counts = {table: db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                  if table in tables else None for table in HOMECARE_COUNT_TABLES}
        rows = db.execute("SELECT module,number,name,sha256 FROM schema_migrations").fetchall()
        migration_sql = {"core": homecare_store.migrations(homecare_modules.CORE.migrations),
                         **{name: homecare_store.migrations(module.migrations)
                            for name, module in homecare_catalog.AVAILABLE.items()}}
        seen = set()
        for module, number, name, digest in rows:
            known = migration_sql.get(module, [])
            if (type(number) is not int or not 1 <= number <= len(known)
                    or (module, number) in seen):
                raise BackupError("backup_homecare_schema_invalid")
            seen.add((module, number))
            expected_name, sql = known[number - 1][1:]
            if (name, digest) != (expected_name, hashlib.sha256(sql.encode()).hexdigest()):
                raise BackupError("backup_homecare_schema_invalid")
        for module, highest in migrations.items():
            if {number for row_module, number in seen if row_module == module} != set(range(1, highest + 1)):
                raise BackupError("backup_homecare_schema_invalid")
        return {"migrations": migrations, "counts": counts}


def homecare_inventory_matches(path: Path, expected: HomecareInventory, *,
                               max_steps: int | None = None,
                               deadline: float | None = None) -> bool:
    """Compare the fixed redacted home-care inventory saved in the bundle."""
    if not isinstance(expected, dict) or set(expected) != {"migrations", "counts"}:
        return False
    return homecare_inventory_snapshot(
        path, max_steps=max_steps, deadline=deadline) == expected


def inventory_matches(path: Path, expected: Inventory, *, max_steps: int | None = None,
                      deadline: float | None = None) -> bool:
    """Compare every inventory field using only the saved inventory's format."""
    if not isinstance(expected, dict):
        return False
    version = expected.get("v")
    if "v" in expected and (type(version) is not int or version != 2):
        return False
    return inventory_snapshot(path, version=2 if "v" in expected else 1,
                              max_steps=max_steps, deadline=deadline) == expected



def first_snapshot_pending(directory: str, state) -> bool:
    """Whether scheduled offsite runs before the first daily snapshot exists.

    Until the first daily copy the directory is absent or holds no snapshot
    name; that is no offsite failure while no offsite has ever succeeded. A
    non-private directory, an invalid candidate, or a snapshot that
    disappears after a success still fails."""
    if state.get("last_offsite_at") is not None:
        return False
    root = Path(directory)
    try:
        require_private_directory(root)
    except FileNotFoundError:
        return root.is_absolute()
    return not any(re.fullmatch(r"ledger-[0-9]{8}\.db", path.name) for path in root.iterdir())


def latest_snapshot(directory: str) -> str:
    root = Path(directory)
    require_private_directory(root)
    for path in sorted(root.iterdir(), reverse=True):
        if (re.fullmatch(r"ledger-[0-9]{8}\.db", path.name)
                and not path.is_symlink()
                and not has_sqlite_sidecars(path)
                and valid_mcs_db(str(path))):
            return str(path)
    raise BackupError("backup_no_valid_daily_snapshot")



_LEDGER_DAILY = re.compile(r"ledger-(\d{8})\.db")
_HOMECARE_DAILY = re.compile(r"homecare-(\d{8})\.db")


def _daily_generation(path: Path, pattern) -> str | None:
    match = pattern.fullmatch(path.name)
    return match.group(1) if match is not None else None


def _homecare_presence_evidence(source: Path) -> bool:
    """Local evidence that this site uses home-care records; never proof of a pair."""
    try:
        if any(_HOMECARE_DAILY.fullmatch(path.name) for path in source.parent.iterdir()):
            return True
    except OSError:
        # Pair presence is unknown when the snapshot directory cannot be scanned.
        return True
    if source.parent.name in ("backups", "snapshots"):
        return os.path.lexists(source.parent.parent / "homecare.db")
    return False


def state_homecare_present(state_dir: str | Path | None) -> bool:
    """Whether the trusted scheduled data/records directory evidences home-care use."""
    return state_dir is not None and os.path.lexists(Path(state_dir) / "homecare.db")


def paired_homecare_snapshot(snapshot: str, explicit: str | None = None, *,
                             homecare_in_use: bool = False) -> str | None:
    """Resolve the explicitly paired same-day home-care backup, or fail closed.

    Only the generated daily names carry generation semantics. An arbitrary
    ledger file is never silently paired with an unrelated home-care copy.
    """
    source = Path(snapshot)
    ledger_day = _daily_generation(source, _LEDGER_DAILY)
    if explicit is not None:
        paired = Path(explicit)
        homecare_day = _daily_generation(paired, _HOMECARE_DAILY)
        if ledger_day is None or homecare_day != ledger_day:
            raise BackupError("backup_homecare_generation_mismatch")
        return str(paired)
    if ledger_day is not None:
        candidate = source.with_name(f"homecare-{ledger_day}.db")
        if os.path.lexists(candidate):
            return str(candidate)
    if homecare_in_use or _homecare_presence_evidence(source):
        raise BackupError("backup_homecare_pair_required")
    return None


class ReadinessPlan(TypedDict):
    v: int
    operation: str
    status: str
    exit_code: int
    actions_applied: bool
    inspection_status: str
    blockers: list[str]
    unknowns: list[str]
    facts: dict[str, int | float | bool | str | None | Inventory | HomecareInventory]
    human_decisions: list[str]



def _inspection_hash(path: Path, limit: int) -> tuple[str, os.stat_result]:
    """Hash a bounded regular input without following links or opening a FIFO."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with fdopen_owned(fd, "rb") as handle:
        before = os.fstat(handle.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_size > limit
                or before.st_size <= 0):
            raise BackupError("backup_inspection_size_or_type_invalid")
        digest = hashlib.sha256()
        remaining = limit
        while chunk := handle.read(min(READ_CHUNK, remaining + 1)):
            if len(chunk) > remaining:
                raise BackupError("backup_inspection_size_or_type_invalid")
            digest.update(chunk)
            remaining -= len(chunk)
        after = os.fstat(handle.fileno())
    if (_inspection_signature(before) != _inspection_signature(after)
            or _inspection_signature(after) != _inspection_signature(path.lstat())):
        raise BackupError("backup_source_changed")
    return digest.hexdigest(), after



def _inspection_signature(st: os.stat_result) -> tuple[int, ...]:
    """Exclude access time, which readonly inspection may legitimately advance."""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns,
            st.st_mode, st.st_uid)



def _snapshot_info(snapshot: str, policy: BackupPolicy, *,
                   max_steps: int, deadline: float) -> tuple[int, Inventory]:
    """Inspect one private static candidate using the existing SQLite inventory."""
    source = Path(snapshot)
    require_private_directory(source.parent)
    st = source.lstat()
    if (source.resolve() != source or not source.is_absolute()
            or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
            or stat.S_IMODE(st.st_mode) != 0o600
            or has_sqlite_sidecars(source)):
        raise BackupError("backup_static_snapshot_required")
    before_hash, before = _inspection_hash(source, policy.max_snapshot_bytes)
    inventory = inventory_snapshot(
        source, max_steps=max_steps, deadline=deadline)
    after_hash, after = _inspection_hash(source, policy.max_snapshot_bytes)
    if (before_hash != after_hash
            or _inspection_signature(before) != _inspection_signature(after)
            or has_sqlite_sidecars(source)):
        raise BackupError("backup_source_changed")
    check_fresh(inventory["last_successful_run"], policy)
    return after.st_size, inventory



def _homecare_snapshot_info(snapshot: str, policy: BackupPolicy, *,
                            max_steps: int, deadline: float) -> tuple[int, HomecareInventory]:
    """Inspect one private static home-care candidate using the static-copy fence."""
    source = Path(snapshot)
    require_private_directory(source.parent)
    st = source.lstat()
    if (source.resolve() != source or not source.is_absolute()
            or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
            or stat.S_IMODE(st.st_mode) != 0o600
            or has_sqlite_sidecars(source)):
        raise BackupError("backup_static_snapshot_required")
    before_hash, before = _inspection_hash(source, policy.max_snapshot_bytes)
    inventory = homecare_inventory_snapshot(
        source, max_steps=max_steps, deadline=deadline)
    after_hash, after = _inspection_hash(source, policy.max_snapshot_bytes)
    if (before_hash != after_hash
            or _inspection_signature(before) != _inspection_signature(after)
            or has_sqlite_sidecars(source)):
        raise BackupError("backup_source_changed")
    return after.st_size, inventory


def plan(policy_path: str | Path, *, snapshot: str | None = None,
         state_dir: str | None = None, destination: str | None = None,
         bundle: str | None = None, expected_sha256: str | None = None,
         homecare_snapshot: str | None = None,
         max_steps: int = 10_000_000, max_seconds: float = 5.0
         ) -> ReadinessPlan:
    """Read explicit readiness facts; no keys, locks, writes or authorization."""
    report: ReadinessPlan = {
        "v": 1, "operation": "restore" if destination is not None else "offsite",
        "status": "unknown", "exit_code": 2, "actions_applied": False,
        "inspection_status": "not_checked",
        "blockers": [], "unknowns": [], "facts": {},
        "human_decisions": [
            "confirm_physical_encryption_and_offsite_medium_independence",
            "confirm_scratch_not_cloud_synced_and_plaintext_cleanup",
            "confirm_separate_key_escrow_custody_and_recovery_access",
            "retain_trusted_receipt_separately_from_backup_medium",
            "approve_generation_pruning_policy_and_retention_counts",
            "choose_explicit_schedule_and_restore_drill_cadence",
            "complete_authenticated_drill_before_restore_consent",
        ]}
    facts = report["facts"]
    try:
        if (type(max_steps) is not int or not 100 <= max_steps <= 1_000_000_000
                or not finite_number(max_seconds) or max_seconds <= 0):
            raise BackupError("backup_inspection_budget_invalid")
        facts.update(sqlite_max_steps=max_steps, sqlite_max_seconds=max_seconds,
                     sqlite_progress_granularity=100,
                     source_inventory_complete=False)
        policy, scheduled = load_policy(policy_path)
        assert policy is not None
        policy.validate()
        medium, scratch = Path(policy.destination), Path(policy.scratch_dir)
        facts.update(
            scheduled=scheduled, medium_identity_matches=True,
            medium_private=True, scratch_private=True,
            policy_custody_confirmed=True, key_access_checked=False,
            medium_is_mount=medium.is_mount(),
            medium_and_scratch_same_device=medium.stat().st_dev == scratch.stat().st_dev,
            destination_free_bytes=shutil.disk_usage(medium).free,
            scratch_free_bytes=shutil.disk_usage(scratch).free,
            max_snapshot_bytes=policy.max_snapshot_bytes,
            max_snapshots=policy.max_snapshots, max_rpo_seconds=policy.max_rpo_seconds,
            # This is the decoder's input ceiling, not a compression prediction
            # or a proven peak scratch-space requirement.
            bundle_input_ceiling_bytes=bundle_ceiling(policy))
        count, stored_bytes = 0, 0
        with os.scandir(medium) as entries:
            for visited, entry in enumerate(entries, 1):
                if visited > MAX_RECORD_BYTES:
                    raise BackupError("backup_medium_inspection_limit")
                if not (entry.name.startswith("snapshot-") and entry.name.endswith(".mcsb")):
                    continue
                st = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode):
                    raise BackupError("backup_medium_inventory_type_invalid")
                count += 1
                stored_bytes += st.st_size
        facts.update(stored_snapshots=count, stored_bundle_bytes=stored_bytes,
                     remaining_snapshot_slots=max(0, policy.max_snapshots - count))
        if destination is None and count >= policy.max_snapshots:
            report["blockers"].append("backup_retention_capacity")
        roots = [medium, scratch]
        if state_dir is not None:
            records = open_records(state_dir, policy)
            roots.append(records.root)
            if records.root.is_relative_to(scratch) or scratch.is_relative_to(records.root):
                raise BackupError("backup_records_require_separate_trusted_directory")
            history = status(state_dir, policy)
            for field in ("last_offsite_at", "last_verify_at", "last_drill_at",
                          "last_restore_at", "within_rpo", "last_attempt_failed"):
                value = history[field]
                if value is None or isinstance(value, (int, float, bool)):
                    facts["history_" + field] = value
                else:
                    raise BackupError("backup_record_invalid")
            witness = records.load("key_escrow.json")
            facts["escrow_stored_witness"] = (
                witness is not None and witness.get("status") == "stored"
                and witness.get("escrow_displayed") is True)
        else:
            report["unknowns"].append("backup_trusted_records_not_inspected")
        if snapshot is not None:
            source = Path(snapshot)
            # The normal source lives in DATA/snapshots while trusted records
            # live in DATA. Only the medium/scratch need fully disjoint trees.
            for root in (medium, scratch):
                if source.parent.is_relative_to(root) or root.is_relative_to(source.parent):
                    raise BackupError("backup_source_requires_separate_directory")
            if state_dir is not None and (
                    source.parent == records.root or records.root.is_relative_to(source.parent)):
                raise BackupError("backup_source_requires_separate_directory")
            deadline = time.monotonic() + max_seconds
            size, inventory = _snapshot_info(
                snapshot, policy, max_steps=max_steps, deadline=deadline)
            source_at = inventory["last_successful_run"]
            assert source_at is not None  # _snapshot_info enforces _fresh.
            facts.update(source_bytes=size, source_inventory=inventory,
                         source_inventory_complete=True,
                         source_rpo_seconds=time.time() - source_at,
                         source_free_bytes=shutil.disk_usage(source.parent).free,
                         source_and_medium_same_device=source.stat().st_dev == medium.stat().st_dev,
                         attachment_payloads_included=True,
                         attachment_payload_scope="downloaded_current_payloads",
                         homecare_files_included=False,
                         homecare_files_status="unsupported_format_absent",
                         source_completeness_proven=False)
            paired = paired_homecare_snapshot(
                snapshot, explicit=homecare_snapshot,
                homecare_in_use=state_homecare_present(state_dir))
            plain_size = size
            if paired is not None:
                homecare_size, homecare_inventory = _homecare_snapshot_info(
                    paired, policy, max_steps=max_steps, deadline=deadline)
                facts.update(homecare_source_bytes=homecare_size,
                             homecare_inventory=homecare_inventory,
                             homecare_inventory_complete=True,
                             group_generation=_daily_generation(Path(paired), _HOMECARE_DAILY))
                plain_size += homecare_size
                if plain_size > policy.max_snapshot_bytes:
                    report["blockers"].append("backup_group_size_exceeded")
            report["inspection_status"] = "complete"
            # An offsite run retains at least a plain source copy in scratch.
            # Other intermediates/readback add space; no arbitrary multiplier.
            if destination is None and shutil.disk_usage(scratch).free < plain_size:
                report["blockers"].append("backup_scratch_below_plain_copy_lower_bound")
        elif destination is None:
            report["unknowns"].append("backup_explicit_snapshot_not_inspected")
        if destination is not None:
            target = Path(destination)
            if (not target.is_absolute() or target.resolve() != target
                    or os.path.lexists(target) or target.name in ("", ".", "..")):
                raise BackupError("backup_restore_requires_new_local_directory")
            require_private_directory(target.parent)
            for root in roots + ([Path(snapshot).parent] if snapshot is not None else []):
                if target.is_relative_to(root) or root.is_relative_to(target):
                    raise BackupError("backup_restore_destination_collision")
            facts.update(restore_destination_new=True, restore_parent_private=True,
                         restore_free_bytes=shutil.disk_usage(target.parent).free,
                         restore_consent_required=True)
            report["unknowns"].extend((
                "backup_authentication_decryption_and_restored_inventory_not_checked",
                "backup_bundle_rpo_not_authenticated"))
            if bundle is None or expected_sha256 is None:
                report["unknowns"].append("backup_bundle_or_trusted_receipt_not_inspected")
            else:
                if re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None:
                    raise BackupError("backup_trusted_receipt_required")
                path = Path(bundle)
                if not path.is_absolute() or path.resolve() != path:
                    raise BackupError("backup_bundle_size_or_type_invalid")
                digest, st = _inspection_hash(
                    path, bundle_ceiling(policy))
                if not hmac.compare_digest(digest, expected_sha256):
                    raise BackupError("backup_receipt_mismatch")
                facts.update(bundle_bytes=st.st_size, trusted_receipt_hash_matches=True)
        report["unknowns"].append("backup_peak_space_not_proven")
        policy.validate()
    except _InspectionBudgetExhausted:
        report["unknowns"].append("backup_inspection_budget_exhausted")
        report["inspection_status"] = "budget_exhausted"
    except BackupError as exc:
        report["blockers"].append(str(exc))
    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError):
        report["blockers"].append("backup_io_or_policy_failed")
    if report["blockers"]:
        report.update(status="blocked", exit_code=1)
    return report

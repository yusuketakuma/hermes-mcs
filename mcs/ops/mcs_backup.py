#!/usr/bin/env python3
"""Authenticated encrypted SQLite/attachment snapshots and isolated held restores.

Formats v1/v3: MAGIC | uint32be JSON length | canonical JSON | OpenSSL
Salted__ AES-256-CBC ciphertext (8-byte salt) | HMAC-SHA256. The MAC covers
EVERYTHING before the tag, including lengths, algorithms, metadata and the
salt deriving the IV. Encryption uses the hex encoding of a caller-supplied
32-byte random key as the OpenSSL stdin password, PBKDF2-SHA256/600000. The
independent MAC key uses PBKDF2-SHA256/600000 with a domain-separated random
32-byte salt. Format v1 is one gzip-compressed legacy ledger snapshot. Format
v3 is the only grouped format and the only format newly created here: one
gzip-compressed payload with fixed magic, an encrypted inner manifest, then
ledger.db, optional same-day homecare.db, and current downloaded
data/attachments/<id> payloads in manifest order. Authentication and a separately trusted full-file SHA256 receipt are
checked BEFORE decryption; a receipt obtained from the same untrusted medium
does not protect against replay. Credentials, config files, delivery journals
and data/homecare_files are not collected.

All paths and owner policy are explicit. Directories must already exist and
be private; destination device/inode pins reject absent/replaced mounts.
Retention is a capacity fence; SSD thinning only runs when explicitly opted in
and every retained generation has matching verification evidence. Scheduling
is explicit opt-in. Keychain uses a separate service; keygen requires a human
escrow action. Cloud upload/download only uses the owner-explicit S3-compatible
endpoint in policy, and failure is recorded independently of local success.
Drills only create a NEW directory under the approved local scratch directory
and leave awaiting_consent set; no live database can be replaced. Remove the
drill result manually under the owner's plaintext-retention policy.

Threat boundary: untrusted removable/remote storage, not a compromised local
account, kernel or OpenSSL. Local scratch must not be cloud-synced; its physical
encryption and crash-remnant cleanup belong to the owner (unlink is not secure
erasure). A lost key/receipt, deleted medium or dishonest local clock cannot
be repaired by this format. HMAC holders can forge snapshots.
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import replace
import gzip
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from typing import Callable, NotRequired, Protocol, TypedDict
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _mcs_path  # noqa: E402,F401
from safe_io import atomic_write, fsync_dir, publish_tmp
from mcs_util import file_sha256, has_sqlite_sidecars
from safe_io import fdopen_owned  # noqa: E402
import notify_spool
from lifecycle_io import store_keychain  # noqa: E402
import backup_evidence  # noqa: E402
import backup_receipt_notice  # noqa: E402
import held_restore  # noqa: E402
import attachment_payloads  # noqa: E402
import cloud_s3  # noqa: E402
import retention_prune  # noqa: E402

MAGIC = b"MCSBKP1\n"
ITERATIONS = 600000
OPENSSL = "/usr/bin/openssl"
CHUNK = 65536
MAX_HEADER = 65536
MAX_INNER_HEADER = 2 * 1024 * 1024
MAX_REASON = 2000  # keeps the escrow witness well under MAX_HEADER
SUITE = "aes-256-cbc+pbkdf2-sha256-600000+hmac-sha256"
GROUP_PAYLOAD_MAGIC_V3 = b"MCSBKP3P\n"
GROUP_KIND = "local_daily_generation"
ATTACHMENT_PAYLOAD_SCOPE = "downloaded_current_payloads"
HOMECARE_FILES_STATUS = "unsupported_format_absent"
GROUP_PAIRING = "same_generation_date"
KEYCHAIN_SERVICE = "mcs-backup"
SECURITY = "/usr/bin/security"


class _ManifestBase(TypedDict):
    v: int
    suite: str
    mac_salt: str
    created_at: float
    policy_id: str
    enc_sha256: str
    enc_size: int


class Manifest(_ManifestBase, total=False):
    plain_sha256: str
    plain_size: int
    inventory: backup_evidence.Inventory
    group: dict
    members: list[dict]


class Receipt(TypedDict):
    bundle: str
    sha256: str
    created_at: float
    policy_id: str
    last_successful_run: float | None
    format_version: NotRequired[int]
    group_generation: NotRequired[str]
    member_sha256: NotRequired[dict[str, str]]


class KeychainStore(Protocol):
    def __call__(self, account: str, pw: str, *, service: str) -> bool: ...


class KeygenResult(TypedDict):
    service: str
    account: str
    escrow_key_hex: str
    escrow_displayed: bool


def _keychain_read() -> bytes | None:
    """Only the dedicated service, fixed OS binary, no environment fallback."""
    try:
        result = subprocess.run(
            [SECURITY, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True, timeout=10,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):
        raise backup_evidence.BackupError("backup_keychain_unavailable") from None
    if result.returncode == 44:
        return None
    if result.returncode != 0:
        raise backup_evidence.BackupError("backup_keychain_unavailable")
    value = result.stdout.rstrip(b"\n")
    if re.fullmatch(rb"[0-9a-f]{64}", value) is None:
        raise backup_evidence.BackupError("backup_keychain_key_invalid")
    return bytes.fromhex(value.decode("ascii"))


def keygen(state_dir: str, *, show_escrow: bool, confirm_human: bool,
           reason: str, keychain_reader: Callable[[], bytes | None] = _keychain_read,
           keychain_store: KeychainStore = store_keychain) -> KeygenResult:
    """Generate once, with an exclusive redacted witness and explicit human escrow.

    An interrupted/failed attempt retains its pending witness for human review;
    retries cannot silently replace a possibly stored key. No key is recorded.
    """
    if (show_escrow is not True or confirm_human is not True
            or not isinstance(reason, str) or not reason.strip()
            or len(reason) > MAX_REASON):
        raise backup_evidence.BackupError("backup_human_escrow_required")
    records = backup_evidence.open_records(state_dir)
    with backup_evidence.record_lock(records):
        if records.load("key_escrow.json") is not None:
            raise backup_evidence.BackupError("backup_escrow_already_exists")
        if keychain_reader() is not None:
            raise backup_evidence.BackupError("backup_key_already_exists")
        key = os.urandom(32)
        # A new random account cannot update a prior account through the shared
        # credential-update API. The service-only probe refuses any old key.
        account = "key-" + os.urandom(16).hex()
        witness = {"v": 1, "service": KEYCHAIN_SERVICE, "account": account,
                   "created_at": time.time(), "status": "pending",
                   "escrow_displayed": False, "custody_confirmed": False,
                   "reason": reason}
        records.check()
        with (records.root / "key_escrow.json").open("xb") as stream:
            os.chmod(stream.name, 0o600)
            stream.write(_canonical(witness))
            stream.flush()
            os.fsync(stream.fileno())
        fsync_dir(records.root)
        if not keychain_store(account, key.hex(), service=KEYCHAIN_SERVICE):
            raise backup_evidence.BackupError("backup_keychain_store_failed")
        if not hmac.compare_digest(_key(keychain_reader), key):
            raise backup_evidence.BackupError("backup_keychain_readback_failed")
        records.write("key_escrow.json", {
            **witness, "status": "stored", "escrow_displayed": True})
        return {"service": KEYCHAIN_SERVICE, "account": account,
                "escrow_key_hex": key.hex(), "escrow_displayed": True}


def _key(provider: Callable[[], bytes | None]) -> bytes:
    key = provider()
    if not isinstance(key, bytes) or len(key) != 32:
        raise backup_evidence.BackupError("backup_key_required")
    return key


def _openssl(source: Path, target: Path, key: bytes, *, decrypt=False, deadline=None) -> None:
    """Real OS cipher; secret only via stdin, no inherited secrets/config."""
    def remaining(limit):
        if deadline is None:
            return limit
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise backup_evidence.BackupError("backup_inspection_budget_exhausted")
        return min(limit, budget)

    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
    try:
        help_result = subprocess.run(
            [OPENSSL, "enc", "-help"], capture_output=True, env=env, timeout=remaining(10))
        salt_args = (["-saltlen", "8"] if b"-saltlen" in
                     help_result.stdout + help_result.stderr else [])
        with target.open("xb") as out:
            os.chmod(target, 0o600)
            result = subprocess.run(
                [OPENSSL, "enc", "-aes-256-cbc", "-pbkdf2",
                 "-iter", str(ITERATIONS), "-md", "sha256", "-salt",
                 *salt_args, *(["-d"] if decrypt else []),
                 "-pass", "stdin", "-in", str(source)],
                input=key.hex().encode("ascii") + b"\n", stdout=out,
                stderr=subprocess.PIPE, env=env, timeout=remaining(120))
        if result.returncode:
            raise backup_evidence.BackupError("backup_cipher_failed")
    except (OSError, subprocess.TimeoutExpired):
        raise backup_evidence.BackupError("backup_cipher_unavailable") from None


def _mac_key(key: bytes, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256", key, b"MCS backup MAC v1\0" + salt, ITERATIONS, dklen=32)


def _canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("ascii")


def _static_snapshot(value: str, policy: backup_evidence.BackupPolicy) -> Path:
    """Require one bounded, static, regular SQLite snapshot path."""
    source = Path(value)
    try:
        st = source.stat()
    except OSError:
        raise backup_evidence.BackupError("backup_static_snapshot_required") from None
    if (not source.is_absolute() or source.is_symlink()
            or not stat.S_ISREG(st.st_mode)
            or st.st_size > policy.max_snapshot_bytes
            or has_sqlite_sidecars(source)):
        raise backup_evidence.BackupError("backup_static_snapshot_required")
    return source


def _copy_checked(source: Path, plain: Path) -> tuple[str, int]:
    """Freeze one static member and prove the source did not change while copying."""
    held_restore.copy_private(source, plain, source.stat().st_size)
    sha256 = file_sha256(plain)
    if file_sha256(source) != sha256:
        raise backup_evidence.BackupError("backup_source_changed")
    return sha256, plain.stat().st_size


def _gzip_payload(plains: list[Path], compressed: Path, *, grouped: bool,
                  inner_json: bytes | None = None) -> tuple[str, int]:
    """Write the deterministic plaintext manifest/member concatenation as gzip."""
    digest = hashlib.sha256()
    size = 0

    def emit(data: bytes) -> None:
        nonlocal size
        digest.update(data)
        size += len(data)
        gz.write(data)

    with compressed.open("xb") as dst:
        compressed.chmod(0o600)
        with gzip.GzipFile(filename="", mode="wb", fileobj=dst, mtime=0) as gz:
            if grouped:
                emit(GROUP_PAYLOAD_MAGIC_V3)
                if inner_json is not None:
                    emit(len(inner_json).to_bytes(4, "big"))
                    emit(inner_json)
            for plain in plains:
                with plain.open("rb") as src:
                    for chunk in iter(lambda: src.read(CHUNK), b""):
                        emit(chunk)
    return digest.hexdigest(), size


def _generation(path: Path, prefix: str) -> str:
    match = re.fullmatch(prefix + r"-(\d{8})\.db", path.name)
    if match is None:
        raise backup_evidence.BackupError("backup_homecare_generation_mismatch")
    return match.group(1)


def offsite(snapshot: str, policy: backup_evidence.BackupPolicy,
            passphrase_provider: Callable[[], bytes], *,
            homecare_snapshot: str | None = None,
            homecare_in_use: bool = False) -> Receipt:
    """Encrypt an explicit static ledger snapshot, paired with home-care when present."""
    policy.validate()
    key = _key(passphrase_provider)
    source = _static_snapshot(snapshot, policy)
    paired = backup_evidence.paired_homecare_snapshot(
        snapshot, explicit=homecare_snapshot, homecare_in_use=homecare_in_use)
    homecare_source = _static_snapshot(paired, policy) if paired is not None else None
    source_size = source.stat().st_size
    homecare_size = homecare_source.stat().st_size if homecare_source is not None else 0
    if source_size + homecare_size > policy.max_snapshot_bytes:
        raise backup_evidence.BackupError("backup_group_size_exceeded")
    dest = Path(policy.destination)
    if len(list(dest.glob("snapshot-*.mcsb"))) >= policy.max_snapshots:
        raise backup_evidence.BackupError("backup_retention_capacity")
    with tempfile.TemporaryDirectory(prefix="mcs-backup-", dir=policy.scratch_dir) as work:
        work = Path(work)
        plain = work / "ledger.db"
        plain_sha256, plain_size = _copy_checked(source, plain)
        inventory = backup_evidence.inventory_snapshot(plain)
        backup_evidence.check_fresh(inventory["last_successful_run"], policy)
        grouped = homecare_source is not None
        homecare_plain = None
        homecare_sha256 = None
        homecare_inventory = None
        if grouped:
            homecare_plain = work / "homecare.db"
            homecare_sha256, homecare_size = _copy_checked(homecare_source, homecare_plain)
            homecare_inventory = backup_evidence.homecare_inventory_snapshot(homecare_plain)
        attachment_members, attachment_copies = attachment_payloads.collect_attachment_payloads(
            plain, work, remaining_bytes=policy.max_snapshot_bytes - source_size - homecare_size)
        # v3 is the only new grouped format: its authenticated scope says exactly
        # which attachment payloads are present even when that set is empty.
        generation = None
        kind = "explicit_snapshot"
        pairing = "none"
        if grouped:
            generation = _generation(source, "ledger")
            if generation != _generation(homecare_source, "homecare"):
                raise backup_evidence.BackupError("backup_homecare_generation_mismatch")
            kind = GROUP_KIND
            pairing = GROUP_PAIRING
        db_members = [
            {"role": "ledger", "file": "ledger.db",
             "sha256": plain_sha256, "size": plain_size,
             "inventory": inventory},
        ]
        if grouped:
            db_members.append(
                {"role": "homecare", "file": "homecare.db",
                 "sha256": homecare_sha256, "size": homecare_size,
                 "inventory": homecare_inventory})
        group = {
            "kind": kind, "generation": generation,
            "pairing": pairing,
            "attachment_payloads_included": True,
            "attachment_payload_scope": ATTACHMENT_PAYLOAD_SCOPE,
            "homecare_files_included": False,
            "homecare_files_status": HOMECARE_FILES_STATUS,
        }
        members = [*db_members, *attachment_members]
        inner_json = _canonical({"v": 1, "group": group, "members": members})
        if len(inner_json) > MAX_INNER_HEADER:
            raise backup_evidence.BackupError("backup_inner_manifest_too_large")
        compressed_name = "payload.gz"
        compressed, encrypted = work / compressed_name, work / "cipher"
        plains = [plain] + ([homecare_plain] if grouped else []) + attachment_copies
        _gzip_payload(
            plains, compressed, grouped=True, inner_json=inner_json)
        _openssl(compressed, encrypted, key)
        salt = os.urandom(32)
        common = {
            "suite": SUITE, "mac_salt": salt.hex(),
            "created_at": time.time(), "policy_id": policy.policy_id,
            "enc_sha256": file_sha256(encrypted),
            "enc_size": encrypted.stat().st_size,
        }
        # The plaintext outer header is deliberately small and constant-shape:
        # patient counts, member names, hashes and attachment metadata are inside
        # the encrypted payload instead.
        manifest: Manifest = {"v": 3, **common}
        header = _canonical(manifest)
        prefix = MAGIC + len(header).to_bytes(4, "big") + header
        tag = hmac.new(_mac_key(key, salt), prefix, hashlib.sha256)
        # No plaintext ever enters the destination. One file is the commit
        # unit; no independently publishable unauthenticated manifest exists.
        fd, tmp = tempfile.mkstemp(prefix=".encrypted-", dir=dest)
        target = dest / ("snapshot-" + os.urandom(16).hex() + ".mcsb")
        try:
            with fdopen_owned(fd, "wb") as out, encrypted.open("rb") as src:
                out.write(prefix)
                for chunk in iter(lambda: src.read(CHUNK), b""):
                    tag.update(chunk)
                    out.write(chunk)
                out.write(tag.digest())
            expected = file_sha256(tmp)
            readback = work / "readback"
            readback.mkdir(mode=0o700)
            _decode(Path(tmp), expected, key, policy, readback)
            policy.validate()
            publish_tmp(tmp, str(target), mode=0o600)
            if file_sha256(target) != expected:
                raise backup_evidence.BackupError("backup_readback_failed")
            receipt: Receipt = {"bundle": str(target), "sha256": expected,
                    "created_at": manifest["created_at"],
                    "policy_id": policy.policy_id,
                    "last_successful_run": inventory["last_successful_run"]}
            receipt["format_version"] = 3
            if generation is not None:
                receipt["group_generation"] = generation
            receipt["member_sha256"] = {
                "ledger": plain_sha256,
                **({"homecare": homecare_sha256} if grouped else {}),
                **{f"attachment:{member['attachment_id']}": member["sha256"]
                   for member in attachment_members}}
            return receipt
        except (OSError, backup_evidence.BackupError):
            # publish_tmp can replace successfully then fail its dir fsync.
            # This invocation alone owns the random target, not older backups.
            target.unlink(missing_ok=True)
            raise
        finally:
            Path(tmp).unlink(missing_ok=True)

def _valid_hash(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _ledger_member(manifest: Manifest) -> dict:
    """The ledger member shape shared by v1 and grouped v3 manifests."""
    if manifest["v"] == 1:
        return {"role": "ledger", "file": "ledger.db", "sha256": manifest["plain_sha256"],
                "size": manifest.get("plain_size"), "inventory": manifest["inventory"]}
    return manifest["members"][0]


def _normalized_decode(decoded, manifest: Manifest) -> tuple[dict[str, Path], Manifest]:
    """Normalize v1's single ledger member and v3's grouped member map."""
    if isinstance(decoded, dict):
        return decoded, manifest
    return {"ledger": decoded}, {**manifest, "v": 1}


def _member_key(member: dict) -> str:
    if member["role"] == "attachment":
        return f"attachment/{member['attachment_id']}"
    return member["role"]


def _expired_generation_evidence(manifest: Manifest, policy: backup_evidence.BackupPolicy) -> dict:
    """Redacted age/loss boundary for an explicitly pinned expired generation."""
    ledger = _ledger_member(manifest)
    now = time.time()
    source_at = ledger["inventory"].get("last_successful_run")
    created_at = manifest.get("created_at")
    return {"created_at": created_at,
            "last_successful_run": source_at,
            "preview_at": now,
            "created_age_seconds": now - created_at if isinstance(created_at, (int, float)) else None,
            "source_age_seconds": now - source_at if isinstance(source_at, (int, float)) else None,
            "max_rpo_seconds": policy.max_rpo_seconds,
            "data_after_last_successful_run_not_in_bundle": True,
            "possible_missing_range": {
                "after_last_successful_run": True,
                "through_preview_at": now}}


def expired_generation_preview(bundle: str, expected_sha256: str,
                               policy: backup_evidence.BackupPolicy, key: bytes) -> dict:
    """Authenticate/decrypt into temporary scratch only, then show the loss boundary.

    Preview never creates nor publishes the requested drill/restore destination.
    """
    with tempfile.TemporaryDirectory(prefix="mcs-expired-preview-", dir=policy.scratch_dir) as work:
        decoded, manifest = _decode(
            Path(bundle), expected_sha256, key, policy, Path(work), allow_expired=True)
        _normalized_decode(decoded, manifest)
        return _expired_generation_evidence(manifest, policy)


def _validate_group(manifest: Manifest, policy: backup_evidence.BackupPolicy, *,
                    inner_size: int) -> list[dict]:
    """Validate the exact authenticated v3 grouped-member contract.

    v3 reaches here only after MAC verification and decryption, with
    ``group``/``members`` merged from the encrypted inner header.
    """
    try:
        if (manifest["v"] != 3
                or set(manifest) != {"v", "suite", "mac_salt", "created_at", "policy_id",
                                     "enc_sha256", "enc_size", "group", "members"}):
            raise backup_evidence.BackupError("backup_format_invalid")
        group = manifest["group"]
        members = manifest["members"]
        if not isinstance(group, dict) or not isinstance(members, list):
            raise backup_evidence.BackupError("backup_format_invalid")
        if (set(group) != {
                "kind", "generation", "pairing", "attachment_payloads_included",
                "attachment_payload_scope", "homecare_files_included",
                "homecare_files_status"}
                or group["attachment_payloads_included"] is not True
                or group["attachment_payload_scope"] != ATTACHMENT_PAYLOAD_SCOPE
                or group["homecare_files_included"] is not False
                or group["homecare_files_status"] != HOMECARE_FILES_STATUS):
            raise backup_evidence.BackupError("backup_format_invalid")
        if group["kind"] == GROUP_KIND:
            if (re.fullmatch(r"\d{8}", group["generation"] or "") is None
                    or group["pairing"] != GROUP_PAIRING):
                raise backup_evidence.BackupError("backup_format_invalid")
        elif group["kind"] == "explicit_snapshot":
            if group["generation"] is not None or group["pairing"] != "none":
                raise backup_evidence.BackupError("backup_format_invalid")
        else:
            raise backup_evidence.BackupError("backup_format_invalid")
        if (not members or len(members) > attachment_payloads.MAX_ATTACHMENT_PAYLOADS + 2
                or not isinstance(members[0], dict) or members[0].get("role") != "ledger"):
            raise backup_evidence.BackupError("backup_format_invalid")
        seen_attachments = set()
        database_roles = ["ledger"] + (["homecare"] if group["kind"] == GROUP_KIND else [])
        if len(members) < len(database_roles):
            raise backup_evidence.BackupError("backup_format_invalid")
        content_size = 0
        for index, member in enumerate(members):
            if not isinstance(member, dict):
                raise backup_evidence.BackupError("backup_format_invalid")
            if index < len(database_roles):
                role = database_roles[index]
                filename = role + ".db"
                if (set(member) != {"role", "file", "sha256", "size", "inventory"}
                        or member["role"] != role or member["file"] != filename
                        or not _valid_hash(member["sha256"])
                        or type(member["size"]) is not int or member["size"] <= 0
                        or not isinstance(member["inventory"], dict)):
                    raise backup_evidence.BackupError("backup_format_invalid")
            else:
                attachment_id = member.get("attachment_id")
                if (set(member) != {"role", "attachment_id", "file", "sha256", "size"}
                        or member["role"] != "attachment"
                        or type(attachment_id) is not int or attachment_id < 1
                        or attachment_id in seen_attachments
                        or member["file"] != f"attachments/{attachment_id}"
                        or not _valid_hash(member["sha256"])
                        or type(member["size"]) is not int or member["size"] <= 0):
                    raise backup_evidence.BackupError("backup_format_invalid")
                seen_attachments.add(attachment_id)
            content_size += member["size"]
        if (type(inner_size) is not int or not 0 < inner_size <= MAX_INNER_HEADER
                or content_size > policy.max_snapshot_bytes):
            raise backup_evidence.BackupError("backup_manifest_invalid")
    except (TypeError, KeyError, ValueError):
        raise backup_evidence.BackupError("backup_format_invalid") from None
    return members


def _merge_v3_inner(outer: Manifest, inner_json: bytes,
                    policy: backup_evidence.BackupPolicy) -> tuple[Manifest, list[dict]]:
    """Merge a decrypted inner manifest into the authenticated outer header.

    The outer header authenticates format/key/cipher metadata only. Member and
    inventory data become trusted input to restore logic only after the bundle
    MAC has passed, decryption has succeeded and this strict inner contract has
    been validated; no database or attachment is opened before this point.
    """
    try:
        inner = json.loads(inner_json)
        if (not isinstance(inner, dict) or set(inner) != {"v", "group", "members"}
                or inner["v"] != 1 or _canonical(inner) != inner_json):
            raise backup_evidence.BackupError("backup_format_invalid")
        merged: Manifest = {**outer, "group": inner["group"], "members": inner["members"]}
    except (ValueError, TypeError, KeyError, RecursionError):
        raise backup_evidence.BackupError("backup_format_invalid") from None
    return merged, _validate_group(merged, policy, inner_size=len(inner_json))


def _validate_v1_manifest(manifest: Manifest, policy: backup_evidence.BackupPolicy) -> None:
    if (set(manifest) != {"v", "suite", "mac_salt", "created_at", "policy_id",
                          "plain_sha256", "plain_size", "enc_sha256", "enc_size",
                          "inventory"}
            or not _valid_hash(manifest["plain_sha256"])
            or type(manifest["plain_size"]) is not int
            or not 0 < manifest["plain_size"] <= policy.max_snapshot_bytes
            or not isinstance(manifest["inventory"], dict)):
        raise backup_evidence.BackupError("backup_manifest_invalid")


def _decode(bundle: Path, expected_sha256: str, key: bytes,
            policy: backup_evidence.BackupPolicy, work: Path, *,
            max_steps: int | None = None, deadline: float | None = None,
            allow_expired: bool = False) -> tuple[Path | dict[str, Path], Manifest]:
    """Freeze untrusted input locally, authenticate it, then decrypt/validate."""
    if (not isinstance(expected_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None):
        raise backup_evidence.BackupError("backup_trusted_receipt_required")
    if deadline is not None and time.monotonic() >= deadline:
        raise backup_evidence.BackupError("backup_inspection_budget_exhausted")
    frozen = work / "authenticated.mcsb"
    if (bundle.is_symlink() or not stat.S_ISREG(bundle.stat().st_mode)
            or bundle.stat().st_size > backup_evidence.bundle_ceiling(policy)):
        raise backup_evidence.BackupError("backup_bundle_size_or_type_invalid")
    held_restore.copy_private(bundle, frozen, backup_evidence.bundle_ceiling(policy))
    if not hmac.compare_digest(file_sha256(frozen), expected_sha256):
        raise backup_evidence.BackupError("backup_receipt_mismatch")
    with frozen.open("rb") as src:
        prefix = src.read(12)
        size = int.from_bytes(prefix[8:], "big")
        if prefix[:8] != MAGIC or not 0 < size <= MAX_HEADER:
            raise backup_evidence.BackupError("backup_format_invalid")
        header = src.read(size)
        try:
            manifest: Manifest = json.loads(header)
            if (not isinstance(manifest, dict) or _canonical(manifest) != header
                    or manifest["v"] not in (1, 3) or manifest["suite"] != SUITE
                    or re.fullmatch(r"[0-9a-f]{64}", manifest["mac_salt"]) is None):
                raise backup_evidence.BackupError("backup_format_invalid")
            if (manifest["v"] == 3 and (
                    set(manifest) != {"v", "suite", "mac_salt", "created_at", "policy_id",
                                      "enc_sha256", "enc_size"}
                    or type(manifest["created_at"]) not in (int, float)
                    or not backup_evidence.finite_number(manifest["created_at"])
                    or manifest["created_at"] <= 0
                    or not isinstance(manifest["policy_id"], str)
                    or not _valid_hash(manifest["enc_sha256"]))):
                raise backup_evidence.BackupError("backup_format_invalid")
            salt = bytes.fromhex(manifest["mac_salt"])
            cipher_size = manifest["enc_size"]
            if (type(cipher_size) is not int or cipher_size < 32
                    or (cipher_size - 16) % 16
                    or frozen.stat().st_size != 12 + size + cipher_size + 32):
                raise backup_evidence.BackupError("backup_format_invalid")
        except (ValueError, TypeError, KeyError, RecursionError):
            raise backup_evidence.BackupError("backup_format_invalid") from None
        tag = hmac.new(_mac_key(key, salt), prefix + header, hashlib.sha256)
        encrypted = work / "cipher"
        with encrypted.open("xb") as dst:
            encrypted.chmod(0o600)
            remaining = cipher_size
            while remaining:
                chunk = src.read(min(CHUNK, remaining))
                if not chunk:
                    raise backup_evidence.BackupError("backup_truncated")
                remaining -= len(chunk)
                tag.update(chunk)
                dst.write(chunk)
        if not hmac.compare_digest(tag.digest(), src.read(32)):
            raise backup_evidence.BackupError("backup_authentication_failed")
    # No decryption, decompression, SQLite open or plaintext output before MAC.
    try:
        if manifest["policy_id"] != policy.policy_id or file_sha256(encrypted) != manifest["enc_sha256"]:
            raise backup_evidence.BackupError("backup_manifest_invalid")
        grouped = manifest["v"] == 3
        members = None
        if not grouped:
            _validate_v1_manifest(manifest, policy)
        if not allow_expired:
            backup_evidence.check_fresh(manifest["created_at"], policy)
            if manifest["v"] != 3:
                ledger = _ledger_member(manifest)
                backup_evidence.check_fresh(ledger["inventory"]["last_successful_run"], policy)
        with encrypted.open("rb") as src:
            if src.read(8) != b"Salted__":
                raise backup_evidence.BackupError("backup_cipher_header_invalid")
        compressed = work / ("payload.gz" if grouped else "ledger.gz")
        _openssl(encrypted, compressed, key, decrypt=True,
                 **({"deadline": deadline} if deadline is not None else {}))
        budget = ({"max_steps": max_steps, "deadline": deadline}
                  if max_steps is not None else {})
        restored: dict[str, Path] = {}
        if not grouped:
            plain = work / "ledger.db"
            remaining = manifest["plain_size"]
            with gzip.open(compressed, "rb") as src, plain.open("xb") as dst:
                plain.chmod(0o600)
                while remaining:
                    chunk = src.read(min(CHUNK, remaining))
                    if not chunk:
                        raise backup_evidence.BackupError("backup_plain_size_mismatch")
                    dst.write(chunk)
                    remaining -= len(chunk)
                if src.read(1):
                    raise backup_evidence.BackupError("backup_plain_size_mismatch")
            if file_sha256(plain) != manifest["plain_sha256"]:
                raise backup_evidence.BackupError("backup_plain_checksum_failed")
            if not backup_evidence.inventory_matches(plain, manifest["inventory"], **budget):
                raise backup_evidence.BackupError("backup_inventory_mismatch")
            return plain, manifest

        payload_magic = GROUP_PAYLOAD_MAGIC_V3
        with gzip.open(compressed, "rb") as src:
            magic = src.read(len(payload_magic))
            if magic != payload_magic:
                raise backup_evidence.BackupError("backup_payload_invalid")
            if manifest["v"] == 3:
                inner_len_raw = src.read(4)
                if len(inner_len_raw) != 4:
                    raise backup_evidence.BackupError("backup_payload_invalid")
                inner_size = int.from_bytes(inner_len_raw, "big")
                if not 0 < inner_size <= MAX_INNER_HEADER:
                    raise backup_evidence.BackupError("backup_format_invalid")
                inner_json = src.read(inner_size)
                if len(inner_json) != inner_size:
                    raise backup_evidence.BackupError("backup_payload_invalid")
                manifest, members = _merge_v3_inner(manifest, inner_json, policy)
                if not allow_expired:
                    ledger = _ledger_member(manifest)
                    backup_evidence.check_fresh(
                        ledger["inventory"]["last_successful_run"], policy)
            for member in members:
                plain = work / member["file"]
                if plain.parent != work:
                    plain.parent.mkdir(mode=0o700, exist_ok=True)
                member_digest = hashlib.sha256()
                remaining = member["size"]
                with plain.open("xb") as dst:
                    plain.chmod(0o600)
                    while remaining:
                        chunk = src.read(min(CHUNK, remaining))
                        if not chunk:
                            raise backup_evidence.BackupError("backup_plain_size_mismatch")
                        dst.write(chunk)
                        member_digest.update(chunk)
                        remaining -= len(chunk)
                if member_digest.hexdigest() != member["sha256"]:
                    raise backup_evidence.BackupError("backup_plain_checksum_failed")
                if member["role"] != "attachment":
                    matches = (backup_evidence.inventory_matches if member["role"] == "ledger"
                               else backup_evidence.homecare_inventory_matches)
                    if not matches(plain, member["inventory"], **budget):
                        raise backup_evidence.BackupError("backup_inventory_mismatch")
                restored[_member_key(member)] = plain
            if src.read(1):
                raise backup_evidence.BackupError("backup_plain_size_mismatch")
        return restored, manifest
    except (ValueError, TypeError, KeyError, EOFError, gzip.BadGzipFile, zlib.error):
        raise backup_evidence.BackupError("backup_payload_invalid") from None


def _group_evidence(manifest: Manifest) -> dict | None:
    """Redacted grouped-member evidence retained beside a drill or restore."""
    if manifest["v"] != 3:
        return None
    return {"v": 1, "backup_format": manifest["v"], "group": manifest["group"],
            "members": manifest["members"]}


def _augment_report(report: held_restore.Verification, manifest: Manifest) -> dict:
    """Expose grouped-member validation without changing restore.json's legacy contract."""
    evidence = _group_evidence(manifest)
    if evidence is None:
        return report
    return {**report, "attachment_payloads_included":
            evidence["group"].get("attachment_payloads_included") is True,
            "backup_format": evidence["backup_format"],
            "group": evidence["group"], "members": evidence["members"]}


def _encrypted_report(source_sha256: str, ledger_member: dict, manifest: Manifest,
                      *, restore_pending: bool) -> held_restore.Verification:
    """Build the consent metadata contract for encrypted-bundle restores."""
    report = held_restore.report(source_sha256, ledger_member["sha256"],
                                 ledger_member["inventory"], restore_pending=restore_pending)
    report["v"] = 2
    report["backup_format"] = manifest["v"]
    return report


def verify(bundle: str, expected_sha256: str, policy: backup_evidence.BackupPolicy,
           passphrase_provider: Callable[[], bytes], *,
           drill_destination: str | None = None, max_steps: int | None = None,
           deadline: float | None = None, retained_work_dir: str | None = None,
           allow_expired: bool = False) -> dict:
    """Verify recovery, optionally retaining a NEW isolated held drill copy."""
    policy.validate()
    if (max_steps is not None and (type(max_steps) is not int or not 100 <= max_steps <= 1_000_000_000)
            or deadline is not None and (not backup_evidence.finite_number(deadline)
                                        or max_steps is None)):
        raise backup_evidence.BackupError("backup_inspection_budget_invalid")
    key = _key(passphrase_provider)
    target = Path(drill_destination) if drill_destination is not None else None
    if target is not None and (
            not target.is_absolute() or target.parent != Path(policy.scratch_dir)
            or target.name in ("", ".", "..") or os.path.lexists(target)):
        raise backup_evidence.BackupError("backup_drill_requires_new_local_directory")
    retained = Path(retained_work_dir) if retained_work_dir is not None else None
    if retained is not None:
        if (target is None or not retained.is_absolute() or retained.parent != target.parent
                or retained == target or os.path.lexists(retained)):
            raise backup_evidence.BackupError("backup_drill_requires_new_local_directory")
        retained.mkdir(mode=0o700)
    work_context = (nullcontext(str(retained)) if retained is not None else
                    tempfile.TemporaryDirectory(prefix="mcs-verify-", dir=policy.scratch_dir))
    with work_context as work:
        decode_options = ({"max_steps": max_steps, "deadline": deadline}
                          if max_steps is not None else {})
        if allow_expired:
            decode_options["allow_expired"] = True
        decoded, manifest = _decode(
            Path(bundle), expected_sha256, key, policy, Path(work), **decode_options)
        members, manifest = _normalized_decode(decoded, manifest)
        ledger_member = _ledger_member(manifest)
        report = _encrypted_report(expected_sha256, ledger_member, manifest,
                           restore_pending=target is not None)
        if manifest["v"] == 3:
            report["attachment_payloads_included"] = True
        if allow_expired:
            report["expired_generation_override"] = _expired_generation_evidence(manifest, policy)
        if deadline is not None and time.monotonic() >= deadline:
            raise backup_evidence.BackupError("backup_inspection_budget_exhausted")
        if target is not None:
            # Exclusive mkdir reserves ownership; never swap an existing DB.
            target.mkdir(mode=0o700)
            published = set()
            try:
                notify_spool.mark_restored(
                    str(target), by="mcs_backup_drill", phase="awaiting_consent",
                    report_id=expected_sha256)
                atomic_write(str(target / "drill.json"),
                             lambda f: json.dump(report, f, sort_keys=True),
                             mode=0o600)
                evidence = _group_evidence(manifest)
                if evidence is not None:
                    atomic_write(str(target / "bundle_members.json"),
                                 lambda f: json.dump(evidence, f, sort_keys=True),
                                 mode=0o600)
                # ledger.db is the consent/adoption commit point; paired members appear first.
                member_list = manifest.get("members") or [ledger_member]
                ordered = sorted(member_list, key=lambda item: item["role"] == "ledger")
                for member in ordered:
                    relative = member["file"]
                    if (Path(relative).is_absolute() or ".." in Path(relative).parts
                            or relative in ("", ".", "..")):
                        raise backup_evidence.BackupError("backup_format_invalid")
                    source_member = members[_member_key(member)]
                    with source_member.open("rb") as stream:
                        os.fsync(stream.fileno())
                    destination_member = target / relative
                    if destination_member.parent != target:
                        destination_member.parent.mkdir(mode=0o700, exist_ok=True)
                    if relative == "ledger.db" and len(member_list) > 1:
                        # Commit prior paired members before the consent/adoption commit point.
                        fsync_dir(target)
                    os.link(source_member, destination_member)
                    published.add(relative)
                    source_member.unlink()
                    if destination_member.parent != target:
                        fsync_dir(destination_member.parent)
                fsync_dir(target)
            except (OSError, backup_evidence.BackupError):
                # A concurrent database is not ours to replace or remove. Keep
                # its consent hold, as on the corresponding restore path.
                member_list = manifest.get("members") or [ledger_member]
                foreign = any(os.path.lexists(target / member["file"])
                              and member["file"] not in published
                              for member in member_list)
                if retained is None and not foreign:
                    shutil.rmtree(target)
                raise
        return _augment_report(report, manifest)


def restore(bundle: str, expected_sha256: str, policy: backup_evidence.BackupPolicy,
            passphrase_provider: Callable[[], bytes], *,
            destination: str, allow_expired: bool = False) -> dict:
    """Publish only into a NEW private directory, with consent hold before the DB."""
    policy.validate()
    target, pinned = held_restore.new_destination(destination, outside=Path(policy.destination))
    key = _key(passphrase_provider)
    with tempfile.TemporaryDirectory(prefix="mcs-restore-", dir=policy.scratch_dir) as work:
        decoded, manifest = _decode(
            Path(bundle), expected_sha256, key, policy, Path(work),
            **({"allow_expired": True} if allow_expired else {}))
        members, manifest = _normalized_decode(decoded, manifest)
        ledger_member = _ledger_member(manifest)
        report = _encrypted_report(expected_sha256, ledger_member, manifest,
                           restore_pending=True)
        if manifest["v"] == 3:
            report["attachment_payloads_included"] = True
        if allow_expired:
            report["expired_generation_override"] = _expired_generation_evidence(manifest, policy)
        if manifest["v"] == 1:
            placed = held_restore.place(target, pinned, members["ledger"], report,
                                        policy.max_snapshot_bytes)
        else:
            # ledger.db is the consent/adoption commit point; paired members appear first.
            ordered = sorted(manifest["members"], key=lambda item: item["role"] == "ledger")
            placed = held_restore.place_group(
                target, pinned,
                [(members[_member_key(member)], member["file"], member["sha256"])
                 for member in ordered],
                report, policy.max_snapshot_bytes,
                group_evidence=_group_evidence(manifest))
        return _augment_report(placed, manifest)


def _periodic_drill(records, policy, key, *, key_source):
    """Run one due held drill under the caller-held record lock; never prune a slot."""
    state = backup_evidence.read_state(records, policy)
    decision = backup_evidence.periodic_drill_status(records, policy, state)
    status = decision["periodic_drill_status"]
    if status != "due":
        return {"status": status, "due": decision["periodic_drill_due"]}
    if (os.path.lexists(records.root / "update_in_progress.marker")
            or notify_spool.restore_pending(str(records.root)) is not None):
        return {"status": "held", "due": True}
    settings = policy.periodic_drill
    policy.validate()
    receipt = state.get("receipt")
    if (not isinstance(receipt, dict) or receipt.get("policy_id") != policy.policy_id
            or not isinstance(receipt.get("bundle"), str)
            or Path(receipt["bundle"]).parent != Path(policy.destination)
            or re.fullmatch(r"snapshot-[0-9a-f]{32}\.mcsb", Path(receipt["bundle"]).name) is None
            or not isinstance(receipt.get("sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", receipt["sha256"]) is None):
        raise backup_evidence.BackupError("backup_trusted_receipt_required")
    backup_evidence.check_fresh(receipt.get("created_at"), policy)
    backup_evidence.check_fresh(receipt.get("last_successful_run"), policy)
    folder = records.root / "drills"
    if os.path.lexists(folder):
        backup_evidence.require_private_directory(folder)
        with os.scandir(folder) as entries:
            for count, entry in enumerate(entries, 1):
                if (count >= settings.max_records or not entry.is_file(follow_symlinks=False)
                        or re.fullmatch(r"[0-9a-f]{32}\.json", entry.name) is None):
                    raise backup_evidence.BackupError("backup_periodic_capacity")
    needed = 3 * backup_evidence.bundle_ceiling(policy) + policy.max_snapshot_bytes
    if shutil.disk_usage(policy.scratch_dir).free < needed:
        raise backup_evidence.BackupError("backup_periodic_capacity")
    slot = Path(policy.scratch_dir) / "periodic-drill"
    attempt = {"id": os.urandom(16).hex(), "status": "started", "sha256": receipt["sha256"],
               "policy_fingerprint": backup_evidence.periodic_drill_fingerprint(policy),
               "started_at": time.time()}
    pending = {**state, "periodic_drill_attempt": attempt}
    records.write("backup_state.json", pending)
    deadline = time.monotonic() + settings.max_seconds
    try:
        slot.mkdir(mode=0o700)
        fsync_dir(slot.parent)
        identity = slot.stat().st_dev, slot.stat().st_ino
        target = slot / "held"
        bundle_path = receipt["bundle"]
        if settings.source == "cloud":
            if getattr(policy, "cloud", None) is None:
                raise backup_evidence.BackupError("backup_cloud_policy_required")
            object_name = Path(receipt["bundle"]).name
            downloaded = slot / "downloaded.mcsb"
            fetched = cloud_s3.get_object(
                getattr(policy, "cloud", None), object_name, downloaded,
                max_bytes=backup_evidence.bundle_ceiling(policy))
            if not hmac.compare_digest(fetched["sha256"], receipt["sha256"]):
                raise backup_evidence.BackupError("backup_receipt_mismatch")
            bundle_path = str(downloaded)
        report = verify(bundle_path, receipt["sha256"],
                        replace(policy, scratch_dir=str(slot), periodic_drill=None), lambda: key,
                        drill_destination=str(target), retained_work_dir=str(slot / "work"),
                        max_steps=settings.max_steps, deadline=deadline)
        policy.validate()
        backup_evidence.require_private_directory(slot)
        if (identity != (slot.stat().st_dev, slot.stat().st_ino)
                or time.monotonic() >= deadline
                or report["inventory"]["last_successful_run"] != receipt["last_successful_run"]):
            raise backup_evidence.BackupError("backup_periodic_state_unverified")
        updated = backup_evidence.record_success(records, pending, "drill", report,
                        key_source=key_source, destination=str(target),
                        max_steps=settings.max_steps, deadline=deadline)
        if time.monotonic() >= deadline:
            raise backup_evidence.BackupError("backup_inspection_budget_exhausted")
        now = updated["last_drill_at"]
        completed = {**attempt, "status": "complete", "completed_at": now,
                     "record": updated["last_drill_record"]}
        records.write("backup_state.json", {**updated, "last_periodic_drill_at": now,
            "periodic_drill_attempt": completed, "last_periodic_drill_success": completed})
        return {"status": "complete", "due": False}
    except (backup_evidence.BackupError, OSError, ValueError, TypeError, sqlite3.Error,
            RecursionError) as exc:
        # Evidence may already be committed: reload rather than reverting offsite/drill state.
        latest = backup_evidence.read_state(records, policy)
        records.write("backup_state.json", {**latest, "periodic_drill_attempt": {
            **attempt, "status": "failed", "error": backup_evidence.failure_code(exc)}})
        return {"status": "failed", "due": True, "error": backup_evidence.failure_code(exc)}


def main(argv: list[str] | None = None, *,
         keychain_reader: Callable[[], bytes | None] = _keychain_read,
         keychain_store: KeychainStore = store_keychain) -> int:
    """Local CLI: explicit policy/records, exact raw key-fd or dedicated Keychain."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("keygen", "offsite", "verify",
                                          "drill", "restore", "status", "plan", "preflight", "review-drill"))
    parser.add_argument("--policy", help="explicit owner policy JSON")
    parser.add_argument("--state-dir", required=True, help="private local records directory")
    keys = parser.add_mutually_exclusive_group()
    keys.add_argument("--key-fd", type=int, help="exactly 32 raw key bytes, never argv")
    keys.add_argument("--keychain", action="store_true", help="dedicated mcs-backup service")
    snapshots = parser.add_mutually_exclusive_group()
    snapshots.add_argument("--snapshot")
    snapshots.add_argument("--snapshot-dir", help="private daily-backup directory")
    parser.add_argument("--homecare-snapshot",
                        help="same-generation homecare-YYYYMMDD.db paired with --snapshot")
    parser.add_argument("--attempt-id", help="exact interrupted periodic attempt to review")
    parser.add_argument("--bundle")
    parser.add_argument("--sha256", help="receipt pinned outside backup storage")
    parser.add_argument("--destination", help="NEW private restore or drill directory")
    parser.add_argument("--show-escrow", action="store_true")
    parser.add_argument("--confirm-human", action="store_true")
    parser.add_argument("--independent-escrow", action="store_true",
                        help="attest the drill key was retrieved from independent custody")
    parser.add_argument("--allow-expired-generation", action="store_true",
                        help="human-approved recovery path for an explicitly receipt-pinned old generation")
    parser.add_argument("--reason")
    parser.add_argument("--max-steps", type=int, help="readonly SQLite VM budget")
    parser.add_argument("--max-seconds", type=float, help="readonly SQLite deadline budget")
    parser.add_argument("--scheduled", action="store_true",
                        help="requires scheduled:true in the explicit owner policy")
    args = parser.parse_args(argv)
    if args.action != "keygen" and not args.policy:
        parser.error("explicit policy required")
    if args.scheduled and args.action != "offsite":
        parser.error("scheduled mode is offsite only")
    if args.action == "review-drill" and (not args.confirm_human
            or not isinstance(args.reason, str) or not args.reason.strip()
            or len(args.reason) > MAX_REASON or args.attempt_id is None
            or args.key_fd is not None or args.keychain or args.bundle or args.destination
            or args.snapshot or args.snapshot_dir or args.homecare_snapshot):
        parser.error("review-drill requires attempt-id, human confirmation and reason; no keys or restore")
    if args.attempt_id is not None and args.action != "review-drill":
        parser.error("attempt-id is review-drill only")
    if args.independent_escrow and (args.action != "drill" or args.key_fd is None
            or not args.confirm_human or not isinstance(args.reason, str)
            or not args.reason.strip() or len(args.reason) > MAX_REASON):
        parser.error("independent escrow requires drill, key-fd, human confirmation and reason")
    if args.allow_expired_generation and (args.action not in ("verify", "drill", "restore")
            or not args.bundle or not args.sha256):
        parser.error("expired generation recovery requires an explicit bundle/receipt")
    if args.show_escrow and args.action != "keygen":
        parser.error("escrow display is keygen only")
    if args.action in ("verify", "drill", "restore") and not (
            args.bundle and args.sha256):
        parser.error("explicit bundle and separately trusted receipt required")
    if args.action in ("drill", "restore") and not args.destination:
        parser.error("explicit NEW destination required")
    if args.action not in ("keygen", "status", "plan", "preflight", "review-drill") and args.key_fd is None and not args.keychain:
        parser.error("explicit key-fd or dedicated Keychain required")
    if args.action == "keygen" and (args.key_fd is not None or args.keychain):
        parser.error("keygen generates a new key; imported keys are not accepted")
    if args.action not in ("plan", "preflight") and (
            args.max_steps is not None or args.max_seconds is not None):
        parser.error("inspection budgets are plan/preflight only")
    if args.homecare_snapshot and (args.action not in ("offsite", "plan", "preflight")
                                   or not args.snapshot):
        parser.error("homecare-snapshot pairs only with an explicit offsite/plan snapshot")
    if args.action in ("plan", "preflight"):
        if args.key_fd is not None or args.keychain or args.snapshot_dir:
            parser.error("readonly inspection accepts an explicit snapshot and no key access")
        result = backup_evidence.plan(args.policy, snapshot=args.snapshot, state_dir=args.state_dir,
                      destination=args.destination, bundle=args.bundle,
                      expected_sha256=args.sha256,
                      homecare_snapshot=args.homecare_snapshot,
                      max_steps=args.max_steps if args.max_steps is not None else 10_000_000,
                      max_seconds=args.max_seconds if args.max_seconds is not None else 5.0)
        print(json.dumps(result, sort_keys=True, allow_nan=False))
        return result["exit_code"]
    try:
        if args.action == "keygen":
            result = keygen(args.state_dir, show_escrow=args.show_escrow,
                            confirm_human=args.confirm_human, reason=args.reason,
                            keychain_reader=keychain_reader, keychain_store=keychain_store)
            print(json.dumps(result, sort_keys=True))
            return 0
        policy, scheduled = backup_evidence.load_policy(args.policy, require_scheduled=args.scheduled)
        if args.scheduled and scheduled is not True:
            print(json.dumps({"status": "disabled"}))
            return 0
        assert policy is not None
        policy.validate()
        if args.action == "status":
            print(json.dumps(backup_evidence.status(args.state_dir, policy), sort_keys=True))
            return 0
        records = backup_evidence.open_records(args.state_dir, policy)
        with backup_evidence.record_lock(records):
            state = backup_evidence.read_state(records, policy)
            if args.action == "review-drill":
                result = backup_evidence.review_periodic_drill(
                    records, policy, attempt_id=args.attempt_id, reason=args.reason)
                print(json.dumps(result, sort_keys=True))
                return 0
            try:
                if (args.action == "offsite" and args.scheduled and args.snapshot_dir
                        and backup_evidence.first_snapshot_pending(args.snapshot_dir, state)):
                    # Nothing to send yet: neither a success nor a failure is recorded.
                    print(json.dumps({"status": "waiting_first_snapshot"}))
                    return 0
                if args.keychain:
                    key = _key(keychain_reader)
                elif args.key_fd is not None:
                    with fdopen_owned(os.dup(args.key_fd), "rb") as handle:
                        key = _key(lambda: handle.read(33))
                else:
                    raise backup_evidence.BackupError("backup_key_required")
                if args.allow_expired_generation:
                    approved = (args.confirm_human is True and isinstance(args.reason, str)
                                and bool(args.reason.strip()) and len(args.reason) <= MAX_REASON)
                    if not approved:
                        preview = expired_generation_preview(
                            args.bundle, args.sha256, policy, key)
                        print(json.dumps({
                            "status": "rejected",
                            "error": "backup_expired_generation_requires_human_approval",
                            "expired_generation_preview": preview}, sort_keys=True))
                        return 1
                if args.action == "offsite":
                    snapshot = args.snapshot or (
                        backup_evidence.latest_snapshot(args.snapshot_dir)
                        if args.snapshot_dir else None)
                    if snapshot is None:
                        raise backup_evidence.BackupError("backup_explicit_snapshot_required")
                    result = offsite(
                        snapshot, policy, lambda: key,
                        homecare_snapshot=args.homecare_snapshot,
                        homecare_in_use=backup_evidence.state_homecare_present(args.state_dir))
                elif args.action == "restore":
                    result = restore(args.bundle, args.sha256, policy, lambda: key,
                                     destination=args.destination,
                                     allow_expired=args.allow_expired_generation)
                else:
                    result = verify(args.bundle, args.sha256, policy, lambda: key,
                                    drill_destination=args.destination
                                    if args.action == "drill" else None,
                                    allow_expired=args.allow_expired_generation)
                if args.action == "offsite":
                    backup_receipt_notice.write_receipt_handoff(str(records.root), result)
                updated_state = backup_evidence.record_success(
                                records, state, args.action, result,
                                key_source="keychain" if args.keychain else "key_fd",
                                destination=args.destination if args.action in ("drill", "restore") else None,
                                escrow_reason=args.reason if args.independent_escrow else None,
                                approval_reason=args.reason if args.allow_expired_generation else None)
                if args.action == "offsite" and getattr(policy, "cloud", None) is not None:
                    try:
                        uploaded = cloud_s3.put_object(
                            getattr(policy, "cloud", None), Path(result["bundle"]),
                            expected_sha256=result["sha256"],
                            max_bytes=backup_evidence.bundle_ceiling(policy))
                        updated_state = backup_evidence.record_cloud_success(
                            records, updated_state, uploaded)
                        result = {**result, "cloud_upload": {
                            "status": "ok", "object": uploaded["object"],
                            "size": uploaded["size"],
                            "object_lock_retain_until": uploaded["object_lock_retain_until"]}}
                    except (backup_evidence.BackupError, OSError, ValueError, TypeError) as exc:
                        updated_state = backup_evidence.record_cloud_failure(records, updated_state, exc)
                        result = {**result, "cloud_upload": {
                            "status": "failed", "error": backup_evidence.failure_code(exc)}}
                if args.action == "offsite" and getattr(policy, "ssd_prune", None) is not None:
                    try:
                        pruned = retention_prune.prune_ssd_generations(records, policy, updated_state)
                        result = {**result, "ssd_prune": pruned}
                    except (backup_evidence.BackupError, OSError, ValueError, TypeError) as exc:
                        result = {**result, "ssd_prune": {
                            "status": "failed", "error": backup_evidence.failure_code(exc)}}
            except (backup_evidence.BackupError, OSError, ValueError, TypeError, sqlite3.Error,
                    RecursionError) as exc:
                backup_evidence.record_failure(records, state, args.action, exc)
                raise
            if args.scheduled and policy.periodic_drill is not None:
                try:
                    drill = _periodic_drill(
                        records, policy, key, key_source="keychain" if args.keychain else "key_fd")
                except (backup_evidence.BackupError, OSError, ValueError, TypeError,
                        sqlite3.Error, RecursionError) as exc:
                    # The completed action's receipt is still printed; the drill alone failed.
                    drill = {"status": "failed", "due": True,
                             "error": backup_evidence.failure_code(exc)}
                result = {**result, "periodic_drill": drill}
        print(json.dumps(result, sort_keys=True))
        if result.get("periodic_drill", {}).get("status") in ("failed", "unverified"):
            return 1
        if result.get("cloud_upload", {}).get("status") == "failed":
            return 1
        if result.get("ssd_prune", {}).get("status") == "failed":
            return 1
        return 0
    except backup_evidence.BackupError as exc:
        print(json.dumps({"error": backup_evidence.failure_code(exc)}))
    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError):
        print(json.dumps({"error": "backup_io_or_policy_failed"}))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

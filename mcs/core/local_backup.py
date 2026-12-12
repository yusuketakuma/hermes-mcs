#!/usr/bin/env python3
"""Local backups of the ledger and the home-care records: verified daily rotations and pre-update copies.

Every copy is a stepped sqlite ``.backup`` into a private staging file and a
schema/quick_check before an atomic publish into ``data/backups`` (0700);
a completed daily ledger copy may wait in staging until its verification fits.
The home-care records database (``data/homecare.db``) is copied only when
that file exists; it is never created here.
Health reads only names, stat and the ``.ok`` marker; nothing here opens
the live ledger for writing. Encrypted off-device bundles are ``mcs_backup``.
"""
import glob
import hashlib
import json
import lzma
import math
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import closing, suppress
from pathlib import Path
from time import monotonic

from backup_names import BACKUP_CLASSES, backup_class
from homecare_store import FOUNDATION as HOMECARE_FOUNDATION, default_path as homecare_default_path
from ledger import valid_mcs_db
from llm_availability import disk_floor_mb
from maintenance_errors import MaintenanceError
from mcs_util import HOME, has_sqlite_sidecars, strict_json
from safe_io import atomic_write, publish_tmp, read_json_nofollow, read_regular_nofollow
import sql_deadline

BACKUP_DIR = os.path.join(HOME, "data", "backups")
HOMECARE_DB = str(homecare_default_path(HOME))
BACKUP_KEEP = 3
BACKUP_OVERDUE_S = 2 * 86400
# an apply publishes its preupdate backup, then waits up to 20min for the
# run lock before recording backup_path in state; prune must not race it
PREUPDATE_GRACE_S = 86400
# M7: a backup is a copy + quick_check of the whole ledger. It starts only
# when the time left before the caller's hard deadline covers the file at
# these bounded rates plus margins; otherwise it is skipped with a
# recorded reason instead of being killed by the watchdog every tick.
BACKUP_RATE_BPS = 32 * 1024 * 1024
BACKUP_MARGIN_S = 5.0
BACKUP_VERIFY_MARGIN_S = 10.0
# quick_check measurements move by about 2x between quiet and congested
# runs. The fallback keeps that 2x spread; a measured slow scan or a
# truncated scan is already congestion evidence, so it gets bounded headroom
# rather than another doubling.
BACKUP_COPY_MEASURE_FACTOR = 1.25
BACKUP_COPY_FAILURE_FACTOR = 2.0
BACKUP_VERIFY_MEASURE_FACTOR = 1.25
BACKUP_VERIFY_FAILURE_FACTOR = 1.25
BACKUP_VERIFY_FALLBACK_FACTOR = 2.0
BACKUP_MEASURE_MIN_BYTES = 64 * 1024 * 1024
BACKUP_MEASUREMENT_MAX_AGE_S = 7 * 86400
BACKUP_COPY_FAILURE_MAX_AGE_S = 86400
BACKUP_VERIFY_FAILURE_MAX_AGE_S = BACKUP_COPY_FAILURE_MAX_AGE_S
BACKUP_STAGED_STALE_S = 86400
BACKUP_STEP_PAGES = 256    # copy granularity the deadline is checked at
BACKUP_CHECK_SLACK_S = 5.0  # return margin after the same-day check
# Copies of the whole ledger a human-approved operation takes before it
# writes. Its applied receipt names the copy; prune_operation_backups
# deletes it this long after it was taken, never while no receipt names it.
OPERATION_BACKUP_KINDS = ("ocr_ack", "notification_cancel")
OPERATION_BACKUP_KEEP_S = 7 * 86400
OPERATION_RECEIPT_READ_S = 30.0   # bound of the receipt read when no deadline is given
# Rotation copies older than the newest generation are lzma-compressed in
# place: ``ledger-YYYYMMDD.db`` becomes ``ledger-YYYYMMDD.db.xz`` with a
# ``.sha256`` sidecar naming the sha256 of the DECOMPRESSED bytes. The copy
# bytes were already SQLite-verified before compression, and compression is
# itself verified by decoding the compressed artifact back to the identical
# input before the original is deleted, so the proof chain is unbroken:
# a copy whose decode matches its sidecar holds exactly the bytes that
# passed verification. The newest generation is never compressed: it is the
# input the off-device bundle builder validates and reads.
COMPRESS_SUFFIX = ".xz"
COMPRESS_CHUNK = 1024 * 1024
# Conservative lzma input/decode throughput floors until local measurements
# exist; both are re-estimated from recorded timings like copy/verify.
BACKUP_COMPRESS_RATE_BPS = 16 * 1024 * 1024
BACKUP_COMPRESS_DECODE_BPS = 48 * 1024 * 1024
BACKUP_COMPRESS_MEASURE_FACTOR = 1.25
BACKUP_COMPRESS_MARGIN_S = 5.0


def _stat_sig(path: str, st: os.stat_result | None = None) -> str | None:
    """Identify a static regular copy and the checks covered by its marker."""
    try:
        if st is None:
            st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or has_sqlite_sidecars(path):
        return None
    # Older home-care markers predate the foreign key check.
    prefix = "fk1 " if backup_class(os.path.basename(path)) == "homecare_daily" else ""
    if path.endswith(COMPRESS_SUFFIX):
        # the marker fast path is only valid while the proof the compressed
        # copy is verified against is present and well-formed
        proof = _read_compress_proof(path)
        if proof is None:
            return None
        prefix += proof + " "
    return f"{prefix}{st.st_size} {st.st_mtime_ns}"


def _verified_unchanged(dest: str) -> bool:
    """Skip verification only for a static copy with a current marker."""
    return marker_matches(dest)


def _require_static_destination(dest: str) -> None:
    if has_sqlite_sidecars(dest):
        raise MaintenanceError("backup_static_snapshot_required")


def _valid(path: str, deadline: float | None) -> bool:
    """valid_mcs_db, bounded by ``deadline`` only when one is given."""
    if deadline is None:
        return valid_mcs_db(path)
    return valid_mcs_db(path, deadline=deadline)


def homecare_migrations(db: sqlite3.Connection) -> dict[str, int] | None:
    """Highest applied migration per module, or None unless the core foundation is recorded."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "schema_migrations" not in tables or db.execute(
            "SELECT 1 FROM schema_migrations WHERE module='core' AND number=1 AND name=?",
            (HOMECARE_FOUNDATION,)).fetchone() is None:
        return None
    return {module: number for module, number in db.execute(
        "SELECT module, MAX(number) FROM schema_migrations GROUP BY module ORDER BY module")}


def homecare_integrity_ok(db: sqlite3.Connection, *, full: bool) -> bool:
    check = "PRAGMA integrity_check" if full else "PRAGMA quick_check"
    return (db.execute(check).fetchall() == [("ok",)]
            and db.execute("PRAGMA foreign_key_check").fetchone() is None)


def _valid_homecare(path: str, deadline: float | None) -> bool:
    """A static home-care copy with intact references and the foundation migration."""
    if deadline is not None and monotonic() >= deadline:
        return False
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        return False
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro&immutable=1",
                                     uri=True)) as db:
            if deadline is not None:
                sql_deadline.stop_at(db, deadline, steps=1000, clock=monotonic)
            return (homecare_integrity_ok(db, full=False)
                    and homecare_migrations(db) is not None
                    and (deadline is None or monotonic() < deadline))
    except (OSError, sqlite3.DatabaseError):
        return False


def _copy_backup(db_path: str, tmp: str, deadline: float | None, *,
                 measure_failure: bool = False) -> None:
    """Copy ``db_path`` into ``tmp`` in bounded SQLite backup steps."""
    size = os.path.getsize(db_path) if measure_failure else 0
    copied_ratio = {"value": 0.0}
    started = monotonic()

    def check_deadline(*progress):
        if len(progress) >= 3 and progress[2]:
            copied_ratio["value"] = max(
                copied_ratio["value"], min(1.0, (progress[2] - progress[1]) / progress[2]))
        if deadline is not None:
            if monotonic() >= deadline:
                raise MaintenanceError("backup_deadline_exceeded")
            if progress and progress[0] in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                time.sleep(min(0.01, max(0, deadline - monotonic())))
                if monotonic() >= deadline:
                    raise MaintenanceError("backup_deadline_exceeded")

    def connection_budget(connection):
        if deadline is not None:
            check_deadline()
            milliseconds = int(min(5.0, max(0, deadline - monotonic())) * 1000)
            connection.execute(f"PRAGMA busy_timeout={milliseconds}")
            sql_deadline.stop_at(connection, deadline, steps=1000, clock=monotonic)

    try:
        check_deadline()
        with closing(sqlite3.connect(
                Path(db_path).resolve().as_uri() + "?mode=ro", uri=True,
                **({} if deadline is None else {'timeout': min(5.0, max(0, deadline - monotonic()))}))) as src:
            with closing(sqlite3.connect(tmp, **({} if deadline is None else {'timeout': min(5.0, max(0, deadline - monotonic()))}))) as dst:
                connection_budget(src)
                connection_budget(dst)
                # one read snapshot across the steps: a write by another
                # connection would otherwise restart the copy every step
                src.execute("BEGIN")
                connection_budget(src)
                src.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
                src.backup(dst, pages=BACKUP_STEP_PAGES, progress=check_deadline,
                           **({} if deadline is None else {'sleep': 0.0}))
                connection_budget(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
    except BaseException:
        if measure_failure:
            _record_backup_measurement(
                "copy_failed", int(size * copied_ratio["value"]), max(0.0, monotonic() - started))
        raise


def _verify_publish_backup(tmp: str, dest: str, deadline: float | None, valid,
                           *, measure: bool = False) -> None:
    """Verify ``tmp`` and atomically publish it; the caller owns cleanup."""
    started = monotonic()
    verified = valid(tmp, deadline)
    elapsed = max(0.0, monotonic() - started)
    if measure:
        try:
            size = os.path.getsize(tmp)
        except OSError:
            size = 0
        if verified:
            _record_backup_measurement("verify", size, elapsed)
        elif deadline is not None and monotonic() >= deadline:
            _record_backup_measurement("verify_failed", size, elapsed)
    if not verified:
        if deadline is not None and monotonic() >= deadline:
            raise MaintenanceError("backup_deadline_exceeded")
        raise MaintenanceError("backup_verify_failed")
    if deadline is not None and monotonic() >= deadline:
        raise MaintenanceError("backup_deadline_exceeded")
    if has_sqlite_sidecars(tmp):
        raise MaintenanceError("backup_static_snapshot_required")
    _require_static_destination(dest)
    publish_tmp(tmp, dest, mode=0o600)


def publish_backup(db_path: str, tmp: str, dest: str,
                    deadline: float | None = None, *, valid=_valid) -> None:
    """Copy, verify and publish a backup while owning its staging file.
    The copy is stepped so ``deadline`` abandons it mid-way instead of
    running past the watchdog."""
    try:
        _copy_backup(db_path, tmp, deadline)
        _verify_publish_backup(tmp, dest, deadline, valid)
    except BaseException as error:
        with suppress(OSError):
            os.unlink(tmp)
        if deadline is not None and monotonic() >= deadline and isinstance(error, Exception):
            raise MaintenanceError("backup_deadline_exceeded") from None
        raise


def backup_need_mb(db_path: str) -> float:
    """Room for two ledger copies above the disk floor."""
    return os.path.getsize(db_path) * 2 / (1024 * 1024) + disk_floor_mb()


def _backup_performance_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(BACKUP_DIR)),
                        "ledger-backup-performance.json")


def _read_backup_performance() -> dict:
    try:
        state = read_json_nofollow(_backup_performance_path(), 4096)
    except (OSError, ValueError, TypeError, RecursionError):
        return {}
    return state if isinstance(state, dict) else {}


def _record_backup_measurement(kind: str, bytes_copied: int, seconds: float) -> None:
    """Keep the latest small copy/verify timing sample; never fail a backup for it."""
    if (type(bytes_copied) is not int or bytes_copied < BACKUP_MEASURE_MIN_BYTES
            or type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0):
        return
    state = dict(_read_backup_performance())
    state["v"] = 1
    state[kind] = {"bytes": bytes_copied, "seconds": round(float(seconds), 3),
                   "at": time.time()}
    try:
        atomic_write(_backup_performance_path(),
                     lambda f: json.dump(state, f, sort_keys=True, separators=(",", ":")),
                     mode=0o600)
    except (OSError, TypeError, ValueError, RecursionError):
        pass


def _measurement_row(state: dict, key: str, max_age_s: float, now: float) -> dict | None:
    row = state.get(key)
    if not isinstance(row, dict):
        return None
    size, seconds, measured_at = row.get("bytes"), row.get("seconds"), row.get("at")
    if (type(size) is not int or size <= 0
            or type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0
            or type(measured_at) not in (int, float) or not math.isfinite(measured_at)
            or measured_at > now or now - measured_at > max_age_s):
        return None
    return row


def backup_copy_time_needed_s(db_path: str) -> float:
    """Seconds the ledger copy is budgeted to take, from fresh local evidence."""
    try:
        size = os.path.getsize(db_path)
    except OSError:
        size = 0
    state = _read_backup_performance()
    now = time.time()
    measured = _measurement_row(state, "copy", BACKUP_MEASUREMENT_MAX_AGE_S, now)
    failed = _measurement_row(state, "copy_failed", BACKUP_COPY_FAILURE_MAX_AGE_S, now)
    use_failed = failed is not None and (
        measured is None or failed["at"] > measured["at"])
    row = failed if use_failed else measured
    factor = BACKUP_COPY_FAILURE_FACTOR if use_failed else BACKUP_COPY_MEASURE_FACTOR
    rate = row["bytes"] / row["seconds"] if row is not None else BACKUP_RATE_BPS
    return size / rate * factor + BACKUP_MARGIN_S


def backup_verify_time_needed_s(db_path: str) -> float:
    """Seconds the ledger quick_check is budgeted to take, with congestion headroom."""
    try:
        size = os.path.getsize(db_path)
    except OSError:
        size = 0
    state = _read_backup_performance()
    now = time.time()
    measured = _measurement_row(state, "verify", BACKUP_MEASUREMENT_MAX_AGE_S, now)
    failed = _measurement_row(state, "verify_failed", BACKUP_VERIFY_FAILURE_MAX_AGE_S, now)
    estimate = (size / BACKUP_RATE_BPS * BACKUP_VERIFY_FALLBACK_FACTOR
                + BACKUP_VERIFY_MARGIN_S)
    if measured is not None:
        rate = measured["bytes"] / measured["seconds"]
        estimate = max(estimate, size / rate * BACKUP_VERIFY_MEASURE_FACTOR
                       + BACKUP_VERIFY_MARGIN_S)
    if failed is not None:
        rate = failed["bytes"] / failed["seconds"]
        estimate = max(estimate, size / rate * BACKUP_VERIFY_FAILURE_FACTOR
                       + BACKUP_VERIFY_MARGIN_S)
    return estimate


def backup_time_needed_s(db_path: str) -> float:
    """Seconds a copy + verify of this ledger is budgeted to take."""
    return backup_copy_time_needed_s(db_path) + backup_verify_time_needed_s(db_path)


def _oneshot_backup_time_needed_s(db_path: str) -> float:
    """Seconds pre-update and home-care copies budget under their unchanged one-shot rule."""
    try:
        size = os.path.getsize(db_path)
    except OSError:
        size = 0
    return size / BACKUP_RATE_BPS + BACKUP_MARGIN_S


def _oneshot_verify_time_needed_s(db_path: str) -> float:
    """Seconds a one-shot backup's existing copy is budgeted to re-check."""
    try:
        size = os.path.getsize(db_path)
    except OSError:
        size = 0
    return size / BACKUP_RATE_BPS + BACKUP_VERIFY_MARGIN_S


def _write_ok_marker(dest: str, sig: str | None = None) -> None:
    _require_static_destination(dest)
    sig = sig or _stat_sig(dest)
    if sig:
        with suppress(OSError):   # marker is only a fast path
            atomic_write(dest + ".ok", lambda f: f.write(sig), mode=0o600)


LEDGER_STAGED_SUFFIX = ".staged.db.tmp"
BACKUP_COPY_TMP_SUFFIX = ".db.tmp"
_LEDGER_STAGED_RE = re.compile(r"ledger-(\d{8})-[^.]+\.staged\.db\.tmp")


def _unlink_family(path: str) -> None:
    for candidate in (path, path + "-journal", path + "-wal", path + "-shm"):
        with suppress(OSError):
            os.unlink(candidate)


def _ledger_staged_rows() -> list[tuple[str, str, os.stat_result]]:
    rows = []
    try:
        with os.scandir(BACKUP_DIR) as entries:
            for entry in entries:
                match = _LEDGER_STAGED_RE.fullmatch(entry.name)
                if match is None:
                    continue
                with suppress(FileNotFoundError):
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode):
                        rows.append((entry.path, match.group(1), st))
    except OSError:
        return []
    return rows


def _ledger_staged_copy(db_path: str) -> tuple[str, str, os.stat_result] | None:
    """The single completed copy awaiting verification, after obsolete rows are swept."""
    rows = _ledger_staged_rows()
    if not rows:
        return None
    rows.sort(key=lambda row: (row[2].st_mtime_ns, row[0]), reverse=True)
    keep = rows[0]
    for extra in rows[1:]:
        _unlink_family(extra[0])
    path, stamp, st = keep
    today = time.strftime("%Y%m%d")
    for day in {stamp, today}:
        if _verified_unchanged(os.path.join(BACKUP_DIR, f"ledger-{day}.db")):
            _unlink_family(path)
            return None
    if time.time() - st.st_mtime > BACKUP_STAGED_STALE_S:
        _unlink_family(path)
        return None
    try:
        source_mtime = os.path.getmtime(db_path)
    except OSError:
        source_mtime = None
    if source_mtime is not None and source_mtime - st.st_mtime > BACKUP_STAGED_STALE_S:
        _unlink_family(path)
        return None
    return keep


def _discard_incomplete_ledger_copy_staging() -> None:
    """Interrupted pre-rename copies are disposable; completed staged copies are not."""
    for path in glob.glob(os.path.join(BACKUP_DIR, "ledger-*.db.tmp")):
        if path.endswith(LEDGER_STAGED_SUFFIX):
            continue
        _unlink_family(path)


def _publish_staged_copy(staged, valid, deadline: float | None):
    """Verify the completed staged copy once its scan fits, then publish its copy date."""
    path, stamp, _st = staged
    dest = os.path.join(BACKUP_DIR, f"ledger-{stamp}.db")
    _require_static_destination(dest)
    if has_sqlite_sidecars(path):
        _unlink_family(path)
        raise MaintenanceError("backup_static_snapshot_required")
    if deadline is not None and (
            deadline - monotonic() < backup_verify_time_needed_s(path)):
        return "staged"
    try:
        _verify_publish_backup(path, dest, deadline, valid, measure=True)
    except MaintenanceError as error:
        reason = str(error)
        if reason == "backup_deadline_exceeded":
            return "staged"
        if reason in ("backup_verify_failed", "backup_static_snapshot_required"):
            _unlink_family(path)
        raise
    _write_ok_marker(dest)
    return "published"


def _stage_ledger_copy(db_path: str, stamp: str, deadline: float | None):
    """Copy the ledger into one completed private staging row."""
    fd, tmp = tempfile.mkstemp(
        prefix=f"ledger-{stamp}-", suffix=BACKUP_COPY_TMP_SUFFIX, dir=BACKUP_DIR)
    os.close(fd)
    staged = tmp[:-len(BACKUP_COPY_TMP_SUFFIX)] + LEDGER_STAGED_SUFFIX
    started = monotonic()
    try:
        _copy_backup(db_path, tmp, deadline, measure_failure=True)
        publish_tmp(tmp, staged, mode=0o600)
    except BaseException as error:
        _unlink_family(tmp)
        _unlink_family(staged)
        if deadline is not None and monotonic() >= deadline and isinstance(error, Exception):
            raise MaintenanceError("backup_deadline_exceeded") from None
        raise
    try:
        size = os.path.getsize(db_path)
    except OSError:
        size = 0
    _record_backup_measurement("copy", size, max(0.0, monotonic() - started))
    return staged, stamp, os.stat(staged)


def _after_daily_publish(prefix: str, valid, deadline: float | None):
    files = _daily_backups("daily" if prefix == "ledger" else "homecare_daily", prefix)
    # Recheck retained copies only when rotation is due and their markers are stale.
    if len(files) > BACKUP_KEEP:
        for retained in files[-BACKUP_KEEP:]:
            if not (_verified_unchanged(retained) or _revalidate_rotation_copy(retained, valid, deadline)):
                return "published"
    for old in files[:-BACKUP_KEEP]:
        if has_sqlite_sidecars(old):
            continue
        for path in _rotation_family(old):
            with suppress(OSError):
                os.unlink(path)
    return "published"


def _revalidate_rotation_copy(path: str, valid, deadline: float | None) -> bool:
    """Rotation revalidation: compressed copies prove their decode against the
    sidecar (the bytes that passed the SQLite check), uncompressed ones are
    re-opened and checked."""
    if path.endswith(COMPRESS_SUFFIX):
        return _revalidate_compressed_copy(path, deadline)
    return _revalidate_copy(path, valid, deadline)


def _revalidate_copy(path: str, valid, deadline: float | None) -> bool:
    sig = _stat_sig(path)
    if sig is None or not valid(path, deadline) or sig != _stat_sig(path):
        return False
    _write_ok_marker(path, sig)
    return True


def _read_compress_proof(xz_path: str) -> str | None:
    """The sha256 the compressed copy must decode to; None when absent or malformed."""
    try:
        raw = read_regular_nofollow(xz_path + ".sha256", 128, _MarkerUnreadable)
        proof = raw.decode("ascii").strip()
        if len(proof) == 64 and all(c in "0123456789abcdef" for c in proof):
            return proof
    except (OSError, ValueError, _MarkerUnreadable, UnicodeDecodeError):
        pass
    return None


def _compressed_info(xz_path: str, deadline: float | None) -> tuple[str, int] | None:
    """Streaming (sha256, byte length) of the decoded bytes; None on corrupt
    or absent input. Raises backup_deadline_exceeded when the deadline
    cannot hold the decode."""
    h = hashlib.sha256()
    total = 0
    try:
        with lzma.open(xz_path, "rb") as stream:
            while True:
                if deadline is not None and monotonic() >= deadline:
                    raise MaintenanceError("backup_deadline_exceeded")
                chunk = stream.read(COMPRESS_CHUNK)
                if not chunk:
                    break
                h.update(chunk)
                total += len(chunk)
    except (lzma.LZMAError, OSError, EOFError):
        return None
    return (h.hexdigest(), total)


def compressed_copy_info(xz_path: str, deadline: float | None = None) -> tuple[str, int] | None:
    """(sha256, byte length) of the plaintext one compressed copy decodes to,
    returned only when that digest equals the sidecar proof — the exact bytes
    that passed the SQLite verification before compression."""
    proof = _read_compress_proof(xz_path)
    if proof is None:
        return None
    info = _compressed_info(xz_path, deadline)
    if info is None or info[0] != proof:
        return None
    return info


def verify_compressed_copy(xz_path: str, deadline: float | None = None) -> bool:
    """The compressed copy still decodes to exactly the bytes its proof names —
    the same bytes that passed the SQLite verification before compression."""
    return compressed_copy_info(xz_path, deadline) is not None


def _revalidate_compressed_copy(path: str, deadline: float | None) -> bool:
    sig = _stat_sig(path)
    if sig is None or not verify_compressed_copy(path, deadline) or sig != _stat_sig(path):
        return False
    _write_ok_marker(path, sig)
    return True


def backup_compress_time_needed_s(path: str) -> float:
    """Seconds compressing plus verifying one copy is budgeted to take."""
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    state = _read_backup_performance()
    now = time.time()
    compress = _measurement_row(state, "compress", BACKUP_MEASUREMENT_MAX_AGE_S, now)
    decode = _measurement_row(state, "compress_decode", BACKUP_MEASUREMENT_MAX_AGE_S, now)
    compress_rate = compress["bytes"] / compress["seconds"] if compress else BACKUP_COMPRESS_RATE_BPS
    decode_rate = decode["bytes"] / decode["seconds"] if decode else BACKUP_COMPRESS_DECODE_BPS
    return (size / compress_rate + size / decode_rate) * BACKUP_COMPRESS_MEASURE_FACTOR \
        + BACKUP_COMPRESS_MARGIN_S


def compress_rotation_copy(path: str, deadline: float | None = None) -> str:
    """Compress one already-verified rotation copy in place; returns "compressed",
    "skipped_deadline" or "skipped". The original is deleted only after the
    compressed artifact was decoded back to a byte-identical sha256, so an
    interrupted or failed attempt always leaves the verified uncompressed copy.
    A decode mismatch is corruption evidence and raises."""
    name = os.path.basename(path)
    if backup_class(name) not in ("daily", "homecare_daily") or name.endswith(COMPRESS_SUFFIX):
        return "skipped"
    try:
        st = os.lstat(path)
    except OSError:
        return "skipped"
    if not stat.S_ISREG(st.st_mode) or has_sqlite_sidecars(path) or not _verified_unchanged(path):
        return "skipped"
    xz_path = path + COMPRESS_SUFFIX
    if deadline is not None and deadline - monotonic() < backup_compress_time_needed_s(path):
        return "skipped_deadline"
    original = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    if os.path.lexists(xz_path):
        # an interrupted earlier attempt published the compressed form but
        # never removed the original; the compressed form is the proof-carrying one.
        # one consistent read chain: the signature binds the proof, the info digest
        # is measured against the same proof, and the signature must survive both.
        sig = _stat_sig(xz_path)
        info = compressed_copy_info(xz_path, deadline) if sig else None
        # the source is deleted only when it still holds exactly the proven bytes
        if (info is None or _hash_plain_file(path, deadline) != info[0]
                or _stat_sig(xz_path) != sig):
            return "skipped"
        _write_ok_marker(xz_path, sig)   # the crash may have preceded the first marker write
        if not (_verified_unchanged(xz_path) and _rotation_source_unchanged(path, original)):
            return "skipped"
        _unlink_rotation_source(path)
        return "compressed"
    # compressing needs room for the plaintext copy plus its compressed form
    # on top of the same floor the daily copy itself requires
    if shutil.disk_usage(BACKUP_DIR).free / (1024 * 1024) < backup_need_mb(path):
        return "skipped"
    started = monotonic()
    fd, tmp = tempfile.mkstemp(prefix=name + "-", suffix=BACKUP_COPY_TMP_SUFFIX, dir=BACKUP_DIR)
    os.close(fd)
    h = hashlib.sha256()
    try:
        try:
            with open(path, "rb") as source, lzma.open(tmp, "wb", preset=1) as out:
                while True:
                    if deadline is not None and monotonic() >= deadline:
                        raise MaintenanceError("backup_deadline_exceeded")
                    chunk = source.read(COMPRESS_CHUNK)
                    if not chunk:
                        break
                    h.update(chunk)
                    out.write(chunk)
        except (OSError, lzma.LZMAError):
            with suppress(OSError):
                os.unlink(tmp)
            return "skipped"
        _record_backup_measurement("compress", st.st_size, max(0.0, monotonic() - started))
        digest = h.hexdigest()
        # the compressed artifact must decode to exactly the verified input bytes
        decode_started = monotonic()
        if _compressed_info(tmp, deadline) != (digest, st.st_size):
            with suppress(OSError):
                os.unlink(tmp)
            raise MaintenanceError("backup_compress_verify_failed")
        _record_backup_measurement("compress_decode", st.st_size,
                                   max(0.0, monotonic() - decode_started))
        atomic_write(xz_path + ".sha256", lambda f: f.write(digest), mode=0o600)
        publish_tmp(tmp, xz_path, mode=0o600)
        os.utime(xz_path, ns=(st.st_atime_ns, st.st_mtime_ns))
        _write_ok_marker(xz_path)
        if not (_verified_unchanged(xz_path) and _rotation_source_unchanged(path, original)):
            return "skipped"
        _unlink_rotation_source(path)
        return "compressed"
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def _hash_plain_file(path: str, deadline: float | None) -> str | None:
    """Streaming sha256 of a plaintext copy; None when it cannot be read.
    Raises backup_deadline_exceeded when the deadline cannot hold the read."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as source:
            while True:
                if deadline is not None and monotonic() >= deadline:
                    raise MaintenanceError("backup_deadline_exceeded")
                chunk = source.read(COMPRESS_CHUNK)
                if not chunk:
                    break
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _rotation_source_unchanged(path: str, original: tuple) -> bool:
    """The verified plaintext source still is the file the compression work
    started from — same identity, size and timestamps, marker still current."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return ((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns) == original
            and _verified_unchanged(path))


def _unlink_rotation_source(path: str) -> None:
    for candidate in (path, path + ".ok"):
        with suppress(OSError):
            os.unlink(candidate)


def compress_rotated_backups(prefix: str, deadline: float | None = None) -> int:
    """Compress every retained rotation copy except the newest generation,
    newest-eligible first, while the deadline fits; returns how many finished."""
    kind = "daily" if prefix == "ledger" else "homecare_daily"
    files = _daily_backups(kind, prefix)
    compressed = 0
    for path in reversed(files[:-1]):
        if path.endswith(COMPRESS_SUFFIX):
            continue
        try:
            outcome = compress_rotation_copy(path, deadline)
        except MaintenanceError as error:
            if str(error) == "backup_deadline_exceeded":
                break
            raise
        if outcome == "compressed":
            compressed += 1
        elif outcome == "skipped_deadline":
            break
    return compressed


def decompress_rotation_copy(xz_path: str, dest: str, deadline: float | None = None,
                             *, expected: tuple[str, int] | None = None) -> str:
    """Write the plaintext bytes of one compressed rotation copy to ``dest`` —
    the manual restore path. ``expected`` is the proven (sha256, byte length)
    pair of ``compressed_copy_info``; it is measured when not given. The output
    is published only when its length and hash match that pair and the sidecar
    proof still names the same digest, so ``dest`` never holds unproven bytes,
    and the write stops rather than growing past the proven length."""
    if expected is None:
        expected = compressed_copy_info(xz_path, deadline)
    if expected is None:
        raise MaintenanceError("backup_compress_verify_failed")
    digest, size = expected
    fd, tmp = tempfile.mkstemp(prefix="decompress-", suffix=BACKUP_COPY_TMP_SUFFIX,
                               dir=os.path.dirname(os.path.abspath(dest)) or ".")
    os.close(fd)
    try:
        h = hashlib.sha256()
        written = 0
        try:
            with lzma.open(xz_path, "rb") as stream, open(tmp, "wb") as out:
                while True:
                    if deadline is not None and monotonic() >= deadline:
                        raise MaintenanceError("backup_deadline_exceeded")
                    chunk = stream.read(COMPRESS_CHUNK)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > size:
                        raise MaintenanceError("backup_compress_verify_failed")
                    h.update(chunk)
                    out.write(chunk)
        except (lzma.LZMAError, EOFError):
            raise MaintenanceError("backup_compress_verify_failed") from None
        if written != size or h.hexdigest() != digest:
            raise MaintenanceError("backup_compress_verify_failed")
        if _read_compress_proof(xz_path) != digest:
            raise MaintenanceError("backup_compress_verify_failed")
        publish_tmp(tmp, dest, mode=0o600)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise
    return dest


def daily_backup(db_path: str, *, deadline: float | None = None):
    """One VERIFIED sqlite .backup of the ledger per day — write to tmp,
    schema/quick_check, then atomic publish. A present-but-broken file must
    never block a fresh backup (Oracle B24). Returns "skipped_disk_low"
    without writing when the volume lacks room for two ledger copies above
    the disk floor — a backup must not be what fills the disk.

    ``deadline`` (time.monotonic) is the caller's hard stop, e.g. the
    watchdog kill time. Returns "skipped_deadline" without writing when
    even the copy cannot fit. The ledger copy is staged before verification;
    when verification does not fit or cannot finish, the completed copy stays
    staged and the result is "staged" until a later call can publish it."""
    outcome = _daily_copy(db_path, "ledger", _valid, deadline)
    # a volume too full for today's copy is too full for compression work too
    if outcome != "skipped_disk_low":
        compress_rotated_backups("ledger", deadline)
    if outcome == "published":
        prune_preupdate_backups()
        return None
    return outcome


def daily_homecare_backup(*, deadline: float | None = None):
    """The same verified daily copy of the home-care records database,
    only when that file exists; returns daily_backup's skip reasons."""
    if not os.path.isfile(HOMECARE_DB):
        return None
    outcome = _daily_copy(HOMECARE_DB, "homecare", _valid_homecare, deadline)
    if outcome != "skipped_disk_low":
        compress_rotated_backups("homecare", deadline)
    return None if outcome == "published" else outcome


def _daily_copy(db_path: str, prefix: str, valid, deadline: float | None):
    """Publish today's ``<prefix>-YYYYMMDD.db`` and rotate to BACKUP_KEEP;
    "published", "staged", a skip reason, or None when today's copy is already good."""
    os.makedirs(BACKUP_DIR, mode=0o700, exist_ok=True)
    os.chmod(BACKUP_DIR, 0o700)   # PHI store: never umask-loose
    stamp = time.strftime("%Y%m%d")
    dest = os.path.join(BACKUP_DIR, f"{prefix}-{stamp}.db")
    # the .ok marker (size+mtime_ns at publish time) skips the full
    # quick_check while the verified file is untouched; any change or a
    # missing marker falls back to validation (B24)
    _require_static_destination(dest)
    staged = None
    if prefix == "ledger":
        _discard_incomplete_ledger_copy_staging()
        staged = _ledger_staged_copy(db_path)
    if _verified_unchanged(dest):
        return None
    if staged is not None:
        outcome = _publish_staged_copy(staged, valid, deadline)
        return (_after_daily_publish(prefix, valid, deadline)
                if outcome == "published" else outcome)
    # checking today's file needs only the check itself; a failed check then
    # budgets its replacement separately, and ledger copies can stay staged
    verify_budget = (backup_verify_time_needed_s if prefix == "ledger"
                     else _oneshot_verify_time_needed_s)
    check_by = None if deadline is None else deadline - BACKUP_CHECK_SLACK_S
    if (deadline is None or check_by - monotonic() >= verify_budget(db_path)) \
            and _revalidate_copy(dest, valid, check_by):
        return None
    if prefix == "ledger":
        if deadline is not None and (
                deadline - monotonic() < backup_copy_time_needed_s(db_path)):
            return "skipped_deadline"
        if shutil.disk_usage(BACKUP_DIR).free / (1024 * 1024) < backup_need_mb(db_path):
            return "skipped_disk_low"
        staged = _stage_ledger_copy(db_path, stamp, deadline)
        outcome = _publish_staged_copy(staged, valid, deadline)
        if outcome == "published":
            return _after_daily_publish(prefix, valid, deadline)
        return outcome
    if deadline is not None and (
            deadline - monotonic() < _oneshot_backup_time_needed_s(db_path)):
        return "skipped_deadline"
    if shutil.disk_usage(BACKUP_DIR).free / (1024 * 1024) < backup_need_mb(db_path):
        return "skipped_disk_low"
    # private from creation; prune_leftovers sweeps a copy a hard kill strands
    fd, tmp = tempfile.mkstemp(
        prefix=f"{prefix}-{stamp}-", suffix=BACKUP_COPY_TMP_SUFFIX, dir=BACKUP_DIR)
    os.close(fd)
    publish_backup(db_path, tmp, dest, deadline=deadline, valid=valid)
    _write_ok_marker(dest)
    return _after_daily_publish(prefix, valid, deadline)


def _daily_backups(kind: str = "daily", prefix: str = "ledger") -> list[str]:
    """One path per rotation day, oldest first — the uncompressed copy when both
    forms exist (a compression attempt interrupted before removing its source),
    else the compressed one. Only owned daily files contribute."""
    by_day = {}
    day_re = re.compile(rf"{re.escape(prefix)}-(\d{{8}})\.db")
    for path in sorted(glob.glob(os.path.join(BACKUP_DIR, f"{prefix}-*.db*"))):
        name = os.path.basename(path)
        if backup_class(name) != kind:
            continue
        match = day_re.fullmatch(name[:-len(COMPRESS_SUFFIX)] if name.endswith(COMPRESS_SUFFIX)
                                 else name)
        if match is None:
            continue
        by_day.setdefault(match.group(1), path)   # .db sorts before .db.xz: uncompressed wins
    return [by_day[day] for day in sorted(by_day)]


def _rotation_family(path: str) -> tuple[str, ...]:
    """Every artifact of one rotation day, compressed or not."""
    base = path[:-len(COMPRESS_SUFFIX)] if path.endswith(COMPRESS_SUFFIX) else path
    return (base, base + ".ok", base + COMPRESS_SUFFIX, base + COMPRESS_SUFFIX + ".ok",
            base + COMPRESS_SUFFIX + ".sha256")


def newest_backup_age_s() -> float | None:
    """Age of the newest daily backup; None when there is none."""
    stamps = []
    for path in _daily_backups():
        with suppress(OSError):   # rotated away mid-scan
            stamps.append(os.path.getmtime(path))
    return time.time() - max(stamps) if stamps else None


LOCAL_STATUS_SCAN_MAX = 256      # directory entries one health read examines
LOCAL_STATUS_SCAN_S = 0.5
OK_MARKER_MAX = 256


class _MarkerUnreadable(Exception):
    pass


def _read_ok_marker(dest: str) -> str | None:
    """Read the bounded verification marker shared by backup and health."""
    try:
        marker = read_regular_nofollow(dest + ".ok", OK_MARKER_MAX, _MarkerUnreadable)
        if len(marker) <= OK_MARKER_MAX:
            return marker.decode("ascii").strip()
    except (OSError, ValueError, _MarkerUnreadable):
        pass
    return None


def marker_matches(path: str, st: os.stat_result | None = None) -> bool:
    """True when the marker covers this static file and the current checks."""
    sig = _stat_sig(path, st)
    return sig is not None and _read_ok_marker(path) == sig


def ledger_staged_backup_present() -> bool | None:
    """Whether a completed staged ledger copy exists; None when a bounded scan cannot tell."""
    stop = monotonic() + LOCAL_STATUS_SCAN_S
    try:
        with os.scandir(BACKUP_DIR) as entries:
            for n, entry in enumerate(entries):
                if n >= LOCAL_STATUS_SCAN_MAX or monotonic() > stop:
                    return None
                if _LEDGER_STAGED_RE.fullmatch(entry.name) is None:
                    continue
                try:
                    if stat.S_ISREG(entry.stat(follow_symlinks=False).st_mode):
                        return True
                except FileNotFoundError:
                    continue
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return False


def local_backup_status(*, now: float) -> dict:
    """Read-only state of the newest daily backup for health: a bounded
    scan, lstat, and a bounded no-follow read of the .ok marker — no DB
    open, no quick_check, no path or error text."""
    staged_seen = False

    def out(state, age=None):
        row = {"state": state, "newest_age_s": age, "observed_at": now}
        if staged_seen:
            row["staged"] = True
        return row
    try:
        stop = monotonic() + LOCAL_STATUS_SCAN_S
        newest = None
        with os.scandir(BACKUP_DIR) as entries:
            for n, entry in enumerate(entries):
                if n >= LOCAL_STATUS_SCAN_MAX or monotonic() > stop:
                    return out("unknown")      # cannot know which is newest
                if _LEDGER_STAGED_RE.fullmatch(entry.name) is not None:
                    with suppress(FileNotFoundError):
                        staged_seen = staged_seen or stat.S_ISREG(
                            entry.stat(follow_symlinks=False).st_mode)
                if backup_class(entry.name) != "daily":
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue                   # rotated away mid-scan
                if stat.S_ISREG(st.st_mode) and (newest is None or st.st_mtime > newest[1].st_mtime):
                    newest = (entry.path, st)
    except FileNotFoundError:
        return out("missing")
    except OSError:
        return out("unreadable")
    except Exception:
        return out("unknown")
    if newest is None:
        return out("missing")
    path, st = newest
    age = now - st.st_mtime
    if not (math.isfinite(age) and age >= 0):
        return out("unknown")
    return out("verified" if marker_matches(path, st) else "unverified", age)


def backup_bytes_by_class() -> dict | None:
    """Bytes of regular files in data/backups by the owner that keeps them
    (daily rotation, its .ok markers, pre-update copies, patient-context
    reset copies, pre-operation copies, in-flight staging, hand-made copies). Names and stat only — no DB open. A number for
    health only: nothing here deletes. None when the scan is unbounded or
    unreadable; all zero when the directory is missing."""
    totals = dict.fromkeys(BACKUP_CLASSES, 0)
    stop = monotonic() + LOCAL_STATUS_SCAN_S
    try:
        with os.scandir(BACKUP_DIR) as entries:
            for n, entry in enumerate(entries):
                if n >= LOCAL_STATUS_SCAN_MAX or monotonic() > stop:
                    return None
                with suppress(FileNotFoundError):
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode):
                        totals[backup_class(entry.name)] += st.st_size
    except FileNotFoundError:
        return totals
    except OSError:
        return None
    # A scan finished past its budget is late, not a settled total.
    return None if monotonic() > stop else totals


def manual_backup_bytes() -> int | None:
    """Total bytes of regular files in data/backups that no rotation or
    prune owns (copies an operator made by hand). A number for health
    only: these are never deleted. None when the scan is unbounded or
    unreadable; 0 when the directory is missing."""
    totals = backup_bytes_by_class()
    return None if totals is None else totals["manual"]


def backup_overdue() -> bool:
    """True when no daily backup exists or the newest is older than BACKUP_OVERDUE_S.
    A fresh install is due rather than incident-free: the first copy should be
    made on the first tick that has budget left; health still carries a grace
    episode before absence alone becomes an operator warning."""
    age = newest_backup_age_s()
    return age is None or age > BACKUP_OVERDUE_S


def preupdate_backup(db_path: str, *, deadline: float | None = None) -> str:
    """Verified .backup before an apply — distinct 'preupdate-' prefix
    so the daily ledger-* rotation can never evict a rollback point
    (B3). Returns the published path; an optional monotonic deadline bounds the copy."""
    return _stamped_copy(db_path, "preupdate", _valid, deadline)


def preupdate_homecare_backup(*, deadline: float | None = None) -> str | None:
    """Verified copy of the home-care records before an apply, only when that
    file exists. Returns the path or None; nothing is rotated here — the
    attempt discards its own copy when it fails and rotates when it succeeds."""
    if not os.path.isfile(HOMECARE_DB):
        return None
    return _stamped_copy(HOMECARE_DB, "homecare-preupdate", _valid_homecare, deadline)


def _homecare_preupdate_backups() -> list[str]:
    return sorted(path for path in glob.glob(os.path.join(BACKUP_DIR, "homecare-preupdate-*.db"))
                  if backup_class(os.path.basename(path)) == "homecare_preupdate")


def discard_homecare_preupdate(path: str | None) -> None:
    """Remove the copy a failed apply attempt made, so it never takes the
    place of a copy that predates a successful update."""
    if path and os.path.abspath(path) in map(os.path.abspath, _homecare_preupdate_backups()):
        with suppress(OSError):
            os.unlink(path)


def rotate_homecare_preupdate() -> None:
    """After a successful apply, keep the newest BACKUP_KEEP home-care copies."""
    for old in _homecare_preupdate_backups()[:-BACKUP_KEEP]:
        with suppress(OSError):
            os.unlink(old)


def reset_backup(db_path: str) -> str:
    """Verified copy before a patient-context reset; its prefix keeps it out of every automatic rotation."""
    return _stamped_copy(db_path, "patient-context-reset", _valid, None)


def operation_backup(db_path: str, kind: str, *, backup_dir: str | None = None) -> str:
    """Verified ``op-<kind>-<time>-<random>.db`` of the ledger before a
    human-approved operation writes, in ``backup_dir`` (the operation's own
    data/backups; BACKUP_DIR when None). Returns the published path. Raises
    ValueError with the operation commands' reason tokens (backup_disk_low,
    backup_verification_failed) so their rejection contract is unchanged."""
    if kind not in OPERATION_BACKUP_KINDS:
        raise ValueError("operation_backup_kind_invalid")
    try:
        return _stamped_copy(db_path, f"op-{kind}", _valid, None, backup_dir=backup_dir)
    except MaintenanceError as error:
        reason = str(error)
        raise ValueError("backup_verification_failed" if reason == "backup_verify_failed"
                         else reason) from None


def _applied_operation_backups(db_path: str, deadline: float) -> set[str] | None:
    """Real paths the applied command receipts name as their ``backup`` (a
    path relative to the ledger's data directory or an absolute one); None
    when the ledger cannot be read within ``deadline``."""
    data_dir = os.path.dirname(os.path.abspath(db_path))
    if monotonic() >= deadline:
        return None
    try:
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=max(0.0, min(5.0, deadline - monotonic())))) as db:
            sql_deadline.stop_at(db, deadline, steps=1000, clock=monotonic)
            rows = db.execute("SELECT receipt_json FROM command_receipts WHERE outcome='applied' "
                              "AND typeof(receipt_json)='text' AND instr(receipt_json,'op-')>0").fetchall()
    except (OSError, sqlite3.Error):
        return None
    if monotonic() >= deadline:   # a short read can finish between progress checks
        return None
    named = set()
    for (raw,) in rows:
        try:
            backup = strict_json(raw).get("backup")
            if isinstance(backup, str) and backup:
                named.add(os.path.realpath(os.path.join(data_dir, backup)))
        except (ValueError, TypeError, AttributeError, RecursionError):
            continue   # an unreadable receipt names nothing: its copy stays
    return named


def prune_operation_backups(db_path: str, *, backup_dir: str | None = None,
                            now: float | None = None, deadline: float | None = None) -> int:
    """Delete operation copies (``op-*``) in ``backup_dir`` older than
    OPERATION_BACKUP_KEEP_S that an applied command receipt in the ledger
    names — an allowlist: a copy no applied receipt names (an uncommitted,
    failed, interrupted or running operation) is never deleted, and nothing
    is when the ledger cannot be read. The ledger is opened only when such
    an old copy exists. Returns how many were deleted."""
    backup_dir = BACKUP_DIR if backup_dir is None else backup_dir
    now = time.time() if now is None else now
    expired = {}
    try:
        with os.scandir(backup_dir) as entries:
            for entry in entries:
                if backup_class(entry.name) != "operation":
                    continue
                with suppress(FileNotFoundError):
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode) and now - st.st_mtime > OPERATION_BACKUP_KEEP_S:
                        expired[os.path.realpath(entry.path)] = entry.path
    except FileNotFoundError:
        return 0
    if not expired:
        return 0
    stop = monotonic() + OPERATION_RECEIPT_READ_S
    named = _applied_operation_backups(db_path, stop if deadline is None else min(stop, deadline))
    if named is None:
        return 0
    removed = 0
    for real, path in expired.items():
        if real not in named or has_sqlite_sidecars(path):
            continue
        with suppress(FileNotFoundError):
            os.unlink(path)
            removed += 1
    return removed


def _stamped_copy(db_path: str, prefix: str, valid, deadline: float | None, *,
                  backup_dir: str | None = None) -> str:
    """Publish one verified ``<prefix>-<time>-<random>.db`` in ``backup_dir``
    (BACKUP_DIR when None); the room and deadline are checked before
    anything is written."""
    backup_dir = BACKUP_DIR if backup_dir is None else backup_dir
    if deadline is not None:
        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            raise MaintenanceError("backup_deadline_invalid")
        if deadline - monotonic() < _oneshot_backup_time_needed_s(db_path):
            raise MaintenanceError("backup_deadline_exceeded")
    os.makedirs(backup_dir, mode=0o700, exist_ok=True)
    os.chmod(backup_dir, 0o700)
    # same room check as daily_backup: apply bails on this before quiesce
    if shutil.disk_usage(backup_dir).free / (1024 * 1024) < backup_need_mb(db_path):
        raise MaintenanceError("backup_disk_low")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    fd, tmp = tempfile.mkstemp(prefix=f"{prefix}-{stamp}-", suffix=".db.tmp", dir=backup_dir)
    os.close(fd)
    dest = tmp[:-4]
    publish_backup(db_path, tmp, dest, deadline=deadline, valid=valid)
    return dest


def prune_preupdate_backups(state_path: str | None = None) -> int:
    """Delete only preupdate-* backups NOT referenced by an actionable
    record — reference-based retention (B3): a flapping fetch loop can
    never push out the backup a rollback still needs. Actionable means
    the in-flight `applying` journal, a pending `restore_consent` hold,
    and every schema_bump `applied` entry, so successive rollbacks retain
    the DB copy for each schema boundary. Ordinary applied updates do not
    retain a separate copy."""
    state_path = state_path or os.path.join(
        HOME, "data", "update_state.json")
    referenced: set[str] = set()
    try:
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict) or not isinstance(state.get("applied"), list):
            return 0
        applied = list(state["applied"])
        held = [state[k] for k in ("applying", "restore_consent")
                if state.get(k) is not None]
        for rec in applied + held:
            if not isinstance(rec, dict):
                return 0
            bp = rec.get("backup_path")
            if bp is not None and (not isinstance(bp, str) or not bp.strip()):
                return 0
        for rec in held + [r for r in applied if r.get("schema_bump")]:
            if isinstance(rec.get("backup_path"), str):
                referenced.add(os.path.abspath(rec["backup_path"]))
    except (OSError, ValueError, TypeError, RecursionError):
        # unreadable state => keep EVERYTHING (fail-safe, S17)
        return 0
    removed = 0
    for path in glob.glob(os.path.join(BACKUP_DIR, "preupdate-*.db")):
        if os.path.abspath(path) in referenced:
            continue
        with suppress(OSError):
            # fresh and not yet recorded: an apply may still be waiting
            # for the run lock before it writes backup_path to state
            if time.time() - os.path.getmtime(path) < PREUPDATE_GRACE_S:
                continue
        with suppress(OSError):
            os.unlink(path)
            removed += 1
    return removed



def staging_patterns() -> list[str]:
    """Globs of the staging copies (and SQLite sidecars) a hard kill strands
    in the backup directory; prune_leftovers sweeps them once day-old."""
    return [os.path.join(BACKUP_DIR, "*.db.tmp" + suffix)
            for suffix in ("", "-journal", "-wal", "-shm")]


_GENERATION_ORDER = ("daily", "preupdate", "patient_context_reset", "operation",
                     "homecare_daily", "homecare_preupdate")


def generations() -> list[tuple[str, str, os.stat_result]]:
    """(name, kind, lstat) of the ledger's daily, pre-update, pre-reset and pre-operation backups and the home-care copies,
    in that kind order and newest name first within each. Names and stat only — no DB open."""
    found = []
    try:
        with os.scandir(BACKUP_DIR) as entries:
            for entry in entries:
                kind = backup_class(entry.name)
                if kind not in _GENERATION_ORDER:
                    continue
                with suppress(FileNotFoundError):   # rotated away mid-scan
                    st = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode):
                        found.append((entry.name, kind, st))
    except FileNotFoundError:
        return []
    found.sort(key=lambda item: item[0], reverse=True)
    return sorted(found, key=lambda item: _GENERATION_ORDER.index(item[1]))

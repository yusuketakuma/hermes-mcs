#!/usr/bin/env python3
"""MCS housekeeping — log rotation, pruning, read-only snapshot publish, DB upkeep.

Split from run_check orchestration: these run at the end of every tick
and must each be independently failure-isolated by the caller.
"""
import errno
import fcntl
import glob
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import sys
import time
from pathlib import Path
from contextlib import closing, suppress
from time import monotonic

import snapshots
from snapshots import publish_snapshot as _publish_snapshot
from mcs_util import HOME, config_read_state
from safe_io import atomic_write, fdopen_owned
from maintenance_errors import MaintenanceError
import local_backup
import history_retention
import json_state
from history_retention import PRUNE_BATCH, _quote, _tables
import sql_deadline

SNAPSHOT_DIR = os.path.join(HOME, "data", "snapshots")
LOGFILE = os.path.join(HOME, "data", "mcs.log")
LOG_MAX = 5 * 1024 * 1024
ATTACHMENT_KEEP_S = 14 * 86400
LEFTOVER_KEEP_S = 86400
# H4: the read-only snapshot is republished only when the ledger changed
# (cheap marker, see _content_signature) or the published copy is this old
SNAPSHOT_MAX_AGE_S = 3600
# RC4: a change that only appended rows, and a background snapshot_dirty
# flag (extraction refresh, OCR, card redraw), waits this long after the last
# publish (about every other 10-minute tick) instead of copying the whole
# ledger each tick; 0 restores publish-on-every-change. Urgent changes skip
# the wait.
SNAPSHOT_MIN_INTERVAL_S = 900
# marker keys a human acts on right away (schema, patient display fields,
# requests and command receipts): any move publishes without the wait
SNAPSHOT_URGENT_KEYS = frozenset({"", "patients@content", "requests@updated_at",
                                  "command_receipts"})
SNAPSHOT_SIG_NAME = ".publish-sig.json"
# bookkeeping every tick writes, and the patient-list count cache the rollup
# rewrites from tables the marker already watches; alone they never warrant a
# full copy
SNAPSHOT_SIG_IGNORED = frozenset({"runs", "snapshot_meta", "patient_list_stats"})
# M3 + retention: daily SQLite upkeep, weekly FTS merge
DB_MAINT_STATE = os.path.join(HOME, "data", "db_maintenance.json")
DB_MAINT_INTERVAL_S = 86400
FTS_OPTIMIZE_INTERVAL_S = 7 * 86400
DB_MAINT_MIN_S = 30.0        # time left needed to start the daily pass
FTS_OPTIMIZE_MIN_S = 90.0    # ... and the weekly FTS merge
# held sends older than this that still pin expired attachments are
# surfaced in health (the files are kept: a release may still send them)
HELD_PIN_WARN_S = 30 * 86400


def rotate_log(paths=None):
    """Rotate only the shared MCS runtime log during ordinary maintenance.

    Explicit old-utility paths retain the former >5MB -> <name>.1 contract:
    generation). The drainer logs are held open by resident launchd
    writers, so rename-rotation would strand them on the old inode —
    copy the content aside then truncate the live file in place
    (copytruncate): the writer's O_APPEND fd resumes at offset 0 (F21).
    A symlinked <name>.1 is refused and that log left unrotated; the other
    logs still rotate, then MaintenanceError reports the refusal. The live
    log itself is opened no-follow and only when lstat shows a regular
    file. Idempotent and cheap (one lstat per log), so it runs every tick."""
    if paths is None:
        import run_log
        try:
            return run_log.rotate(os.path.join(HOME, "data"), max_bytes=LOG_MAX)
        except FileNotFoundError:
            return None
        except (OSError, run_log.RunLogError):
            raise MaintenanceError("run_log_rotation_failed") from None
    # Explicit-path compatibility is retained for callers of the old utility;
    # production maintenance never discovers or truncates legacy/shared logs.
    refused = []
    for path in paths:
        try:
            st = os.lstat(path)
            # a symlinked or special live log is never read or truncated
            if not stat.S_ISREG(st.st_mode) or st.st_size <= LOG_MAX:
                continue
            live = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
            with fdopen_owned(live, "rb") as src:
                if not stat.S_ISREG(os.fstat(live).st_mode):
                    continue
                with suppress(FileNotFoundError):
                    mode = os.lstat(path + ".1").st_mode
                    if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                        continue        # never write into a FIFO/device
                # owner-only regardless of umask, also for an older loose .1
                fd = os.open(path + ".1", os.O_WRONLY | os.O_CREAT
                             | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
                with fdopen_owned(fd, "wb") as dst:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        continue
                    os.fchmod(fd, 0o600)
                    shutil.copyfileobj(src, dst)
                os.ftruncate(live, 0)
        except OSError as e:
            if e.errno == errno.ELOOP:   # a symlinked .1 is never followed
                refused.append(path)
    if refused:
        raise MaintenanceError("log_rotate_symlink_refused")


def _plain_file(path: str) -> bool:
    """A regular file that is not a symlink (lstat)."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def ocr_retained_payloads(con, rows, cfg, config_state, *, deadline=None) -> set[int]:
    """Downloaded payloads OCR may still need; unknown or invalid settings keep them all.

    A ``deadline`` (monotonic) raises TimeoutError instead of returning a partial set."""
    import attachment_ocr
    downloaded = [row["attachment_id"] for row in rows if row["state"] == "downloaded"]
    if config_state == "unreadable" or attachment_ocr.config_error(cfg):
        return set(downloaded)
    if cfg.get("attachment_ocr", {}).get("enabled") is not True:
        return set()
    keep = set()
    for attachment_id in downloaded:
        if deadline is not None and monotonic() >= deadline:
            raise TimeoutError("ocr_retained_deadline")
        try:
            awaiting = attachment_ocr.awaiting_result(con, attachment_id)
        except Exception:
            awaiting = True
        if awaiting:
            keep.add(attachment_id)
    return keep


def prune_attachments(db_path: str) -> int:
    """Delete downloaded attachment payloads older than 14 days —
    retention-bound the attachments/ directory. The row survives as state='pruned' with name/bytes/sha256/url
    intact so views still record that the attachment existed; only the
    payload goes. 'pending'/'failed' rows are untouched — a failed
    download keeps its retry path and never ages out mid-retry. While OCR
    is enabled, an original it may still produce a result for is kept, and
    unreadable or invalid OCR settings keep every downloaded original.

    F12: notify_flush aliases each file to `<path><ext>` for upload —
    the alias is part of the same asset and is unlinked too. Files
    still referenced by an unsent notification are kept. Returns the
    number of payloads whose cleanup completed. Missing payloads are
    retired without counting a deletion; failed cleanup keeps the path
    on a non-sendable row so the next run can retry."""
    cutoff = time.time() - ATTACHMENT_KEEP_S
    con = sqlite3.connect(db_path, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout=30000")
        keep_mids = {r[0] for r in con.execute("""
          SELECT DISTINCT value FROM notify_outbox,
            json_each(notify_outbox.payload, '$.message_ids')
          WHERE kind='new_messages' AND state IN ('pending','failed')
            AND json_valid(payload)""")}
        keep_ids = {r[0] for r in con.execute("""
          SELECT json_extract(payload,'$.attachment_id') FROM notify_outbox
          WHERE kind='attachment_followup' AND state IN ('pending','failed')
            AND json_valid(payload)""")}
        # An accepted card can still have unsent or uncertain companion
        # files. Their durable part journal owns those payloads until settled;
        # parts held by card revocation can never be sent and own nothing.
        keep_ids.update(r[0] for r in con.execute("""
          SELECT p.attachment_id FROM notification_render_parts p
          LEFT JOIN notification_renders r USING(delivery_id)
          WHERE p.kind='attachment_part' AND p.state IN ('pending','unknown','held')
            AND p.error_code IS NOT 'card_revoked'
            AND r.state IS NOT 'cancelled' AND p.attachment_id IS NOT NULL
        """))
        rows = [a for a in con.execute("""
          SELECT attachment_id, message_id, name, local_path, state
          FROM attachments
          WHERE state IN ('downloaded','withdrawn','pruned')
            AND local_path IS NOT NULL AND downloaded_at < ?""",
          (cutoff,)).fetchall()
          if a["message_id"] not in keep_mids
          and a["attachment_id"] not in keep_ids]
        keep_ids.update(ocr_retained_payloads(con, rows, *config_read_state()))
        rows = [a for a in rows if a["attachment_id"] not in keep_ids]
        pruned = 0
        failed = False
        root = Path(db_path).resolve().parent / "attachments"
        # short write transactions; files go only after the row stopped
        # advertising a sendable payload. Keep the cleanup path until
        # every unlink succeeds, including across a process crash.
        for i in range(0, len(rows), PRUNE_BATCH):
            batch = []
            for a in rows[i:i + PRUNE_BATCH]:
                cur = con.execute("""
                  UPDATE attachments SET
                    state=CASE WHEN state='withdrawn' THEN 'withdrawn' ELSE 'pruned' END
                  WHERE attachment_id=? AND local_path=?""",
                  (a["attachment_id"], a["local_path"]))
                if cur.rowcount:
                    batch.append(a)
            con.commit()
            for a in batch:
                try:
                    removed = _unlink_attachment(a["local_path"], root)
                except _ForeignPayload:
                    # Not ours to delete: retire the pointer without
                    # touching the file, and report it once — a retry
                    # could never succeed and would fail every run.
                    failed, removed = True, False
                except OSError:
                    failed = True
                    continue
                con.execute("UPDATE attachments SET local_path=NULL "
                            "WHERE attachment_id=? AND local_path=? "
                            "AND state IN ('pruned','withdrawn')",
                            (a["attachment_id"], a["local_path"]))
                con.commit()
                pruned += int(removed)
        if failed:
            raise MaintenanceError("attachment_prune_failed")
        return pruned
    finally:
        con.close()


class _ForeignPayload(OSError):
    """A stored path that is outside, or not a plain file in, the store."""


def _unlink_attachment(path: str, root: Path) -> bool:
    """Remove only owned payloads/aliases; keep the raw file until last."""
    payload = Path(path)
    if root.is_symlink():
        raise OSError("attachment_prune_root_invalid")   # retried: config fault
    if (not payload.is_absolute() or payload.parent.resolve() != root
            or payload.is_symlink() or payload.is_dir()):
        raise _ForeignPayload("attachment_prune_path_invalid")
    aliases = []
    if not os.path.splitext(path)[1]:
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if not entry.name.startswith(payload.name + "."):
                        continue
                    ext = entry.name[len(payload.name):]
                    if 1 < len(ext) <= 9 and ext[1:].isascii() and ext[1:].isalnum():
                        if entry.is_symlink():
                            raise OSError("attachment_prune_path_invalid")
                        if entry.is_file(follow_symlinks=False):
                            aliases.append(entry.path)
        except FileNotFoundError:
            pass
    removed = False
    for candidate in [*aliases, path]:
        try:
            os.unlink(candidate)
            removed = True
        except FileNotFoundError:
            pass
    return removed


def prune_leftovers() -> int:
    """Delete day-old download temp files (a hard kill skips the
    adapter's own cleanup), quarantined cmd/ and cmd_int/
    *.json.invalid files and the backup/snapshot staging copies (PHI)
    and their SQLite sidecars a hard kill strands, plus atomic-write
    temporaries (.atomic.*.tmp, .pub-*, .alias-*.tmp) in cmd_results/ and
    every *_render/ and *_state/ directory (render specs carry PHI).
    ctime: a quarantine rename keeps the original mtime."""
    cutoff = time.time() - LEFTOVER_KEEP_S
    removed = _prune_spool_temporaries(os.path.join(HOME, "data"), cutoff)
    patterns = [os.path.join(HOME, "data", "attachments", ".download-*.part"),
                os.path.join(HOME, "data", "cmd", "*.json.invalid"),
                os.path.join(HOME, "data", "cmd_int", "*.json.invalid")]
    patterns.extend(local_backup.staging_patterns())

    def prune(patterns):
        nonlocal removed
        for pattern in patterns:
            for path in glob.glob(pattern):
                with suppress(OSError):
                    if os.stat(path).st_ctime < cutoff:
                        os.unlink(path)
                        removed += 1

    prune(patterns)
    try:
        fd = os.open(os.path.join(SNAPSHOT_DIR, ".snapshot.lock"),
                     os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with fdopen_owned(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            prune(os.path.join(SNAPSHOT_DIR, ".snapshot.*.tmp" + suffix)
                  for suffix in ("", "-journal", "-wal", "-shm"))
    except OSError:
        pass
    return removed


def _atomic_temporary(name: str) -> bool:
    return name.startswith(".pub-") or (
        name.endswith(".tmp") and name.startswith((".atomic.", ".alias-")))


def _prune_spool_temporaries(data: str, cutoff: float) -> int:
    """Stale atomic-write temporaries in data/cmd_results, data/*_render
    and data/*_state. Each directory is opened no-follow and pinned by
    fd; entries are checked and unlinked relative to that fd, so a
    symlinked spool directory (or entry) never reaches outside data/."""
    removed = 0
    try:
        names = os.listdir(data)
    except OSError:
        return 0
    for name in names:
        if name != "cmd_results" and not name.endswith(("_render", "_state")):
            continue
        try:
            fd = os.open(os.path.join(data, name),
                         os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            continue                     # symlink, not a directory, gone
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    if not _atomic_temporary(entry.name):
                        continue
                    with suppress(OSError):
                        st = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                        if stat.S_ISREG(st.st_mode) and st.st_ctime < cutoff:
                            os.unlink(entry.name, dir_fd=fd)
                            removed += 1
        except OSError:
            pass
        finally:
            os.close(fd)
    return removed


def publish_snapshot(db_path: str, *, deadline: float | None = None, _lock_fd=None,
                     verification_context=None) -> bool:
    """Regenerate the read-only snapshot consumed by the sandboxed CCO
    (backup -> tmp -> DELETE journal -> verify -> atomic rename)."""
    if _lock_fd is not None:
        snapshots._reset_status()
        return bool(snapshots._publish_snapshot_locked(
            db_path, SNAPSHOT_DIR, _lock_fd, deadline=deadline,
            verification_context=verification_context))
    return bool(_publish_snapshot(db_path, SNAPSHOT_DIR, deadline=deadline,
                                  verification_context=verification_context))


# ---------- H4: publish the snapshot only when it would change ----------

class _SnapshotSignatureDeadline(Exception):
    pass


def _content_signature(db_path: str, *, deadline: float | None = None) -> dict | None:
    """Cheap change marker of the ledger: schema_version plus MAX(rowid)
    of every rowid table (an index seek each, never a scan). Tick
    bookkeeping (runs) and the patient-list count cache are left out so an
    idle tick reads as unchanged.
    In-place edits of requests (MAX(updated_at)) and patient display
    fields (a digest of the small patients table) move it too; other
    in-place updates reach readers through the snapshot_dirty flag
    (notification state) or the SNAPSHOT_MAX_AGE_S forced republish. None when unreadable —
    the tick then publishes (fail toward fresh); the commands worker leaves
    it to the tick."""
    def check_deadline():
        if deadline is not None and monotonic() >= deadline:
            raise _SnapshotSignatureDeadline

    try:
        check_deadline()
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        timeout = 5 if deadline is None else min(5, max(0, deadline - monotonic()))
        with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as con:
            if deadline is not None:
                sql_deadline.stop_at(con, deadline, steps=1000, clock=monotonic)

            def execute(sql):
                check_deadline()
                if deadline is not None:
                    ms = int(min(5, max(0, deadline - monotonic())) * 1000)
                    con.execute(f"PRAGMA busy_timeout={ms}")
                    check_deadline()
                return con.execute(sql)

            execute("BEGIN")
            sig = {"": execute("PRAGMA schema_version").fetchone()[0]}
            for name, sql in execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name"):
                check_deadline()
                text = (sql or "").upper()
                if (name in SNAPSHOT_SIG_IGNORED or "WITHOUT ROWID" in text
                        or text.startswith("CREATE VIRTUAL")):
                    continue
                sig[name] = execute(
                    f"SELECT MAX(rowid) FROM {_quote(name)}").fetchone()[0]
            # small tables edited in place: a request status change or a
            # renamed patient must republish without waiting an hour
            if "requests" in sig:
                sig["requests@updated_at"] = execute(
                    "SELECT MAX(updated_at) FROM requests").fetchone()[0]
            if "patients" in sig:
                digest = hashlib.sha256()
                for row in execute(
                        "SELECT project_id,project_type,patient_name,disease,"
                        "station_name,url FROM patients ORDER BY project_id"):
                    check_deadline()
                    digest.update(json.dumps(row).encode())
                sig["patients@content"] = digest.hexdigest()
            check_deadline()
            return sig
    except (OSError, sqlite3.Error):
        check_deadline()
        return None


def _snapshot_sig_path() -> str:
    return os.path.join(SNAPSHOT_DIR, SNAPSHOT_SIG_NAME)


def _recent(at, now: float, interval: float) -> bool:
    return (isinstance(at, int | float) and not isinstance(at, bool)
            and 0 <= now - at < interval)


def _rows_appended_only(old, new: dict) -> bool:
    """True when every marker move since ``old`` is a table's MAX(rowid)
    growing and no urgent key moved. A table added or dropped, a lower or
    vanished MAX(rowid) (restore, rollback) or any other change is False."""
    if not isinstance(old, dict) or old.keys() != new.keys():
        return False
    for key, value in new.items():
        before = old[key]
        if before == value:
            continue
        if key in SNAPSHOT_URGENT_KEYS or type(value) is not int \
                or not (before is None or (type(before) is int and value > before)):
            return False
    return True


def _published_copy_fresh(prev: dict, dest: str, now: float) -> bool:
    """A published copy exists and its marker is younger than SNAPSHOT_MAX_AGE_S."""
    return _plain_file(dest) and _recent(prev.get("published_at"), now, SNAPSHOT_MAX_AGE_S)


def _interval_defers(prev: dict, sig: dict, now: float) -> bool:
    """An append-only change (or none) within SNAPSHOT_MIN_INTERVAL_S of the
    last publish waits for the interval."""
    return (_recent(prev.get("published_at"), now, SNAPSHOT_MIN_INTERVAL_S)
            and _rows_appended_only(prev.get("sig"), sig))


def _publish_skip(prev: dict, sig, dest: str, *, dirty: bool, now: float) -> str | None:
    """'unchanged' or 'deferred' when a non-forced publish is not needed yet;
    None when it is (no readable signature or published copy, or a change
    the interval does not hold back)."""
    if sig is None or not _plain_file(dest):
        return None
    if not dirty and prev.get("sig") == sig and _published_copy_fresh(prev, dest, now):
        return "unchanged"
    if _interval_defers(prev, sig, now):
        return "deferred"   # the marker stays: the wait counts from the last publish
    return None


def _commands_urgent(prev: dict, sig, dest: str, *, dirty: bool, now: float) -> bool:
    """Whether the commands snapshot publisher copies now: a dirty mark with no
    fresh copy, with more than appended rows, or once the last publish is
    SNAPSHOT_MIN_INTERVAL_S old; or any content change after that interval."""
    return bool(
        dirty and (not _published_copy_fresh(prev, dest, now)
                   or sig is not None and not _rows_appended_only(prev.get("sig"), sig)
                   or not _recent(prev.get("published_at"), now, SNAPSHOT_MIN_INTERVAL_S))
        or sig is not None and prev.get("sig") != sig
        and not _recent(prev.get("published_at"), now, SNAPSHOT_MIN_INTERVAL_S))


def commands_publish_due(db_path: str, *, dirty: bool, now: float | None = None,
                         deadline: float | None = None) -> bool:
    """Whether the commands worker should start the snapshot publisher.

    True only when the publisher's own freshness, interval, retry-cooldown
    and urgency checks would copy now, so an idle ledger or a held-back
    change starts no publisher process on every commands pass. False while
    another publisher holds the publication fence or the signature misses
    ``deadline``; a fence that cannot be set up is left to the publisher to
    report."""
    with snapshots._publication_lock(SNAPSHOT_DIR) as lock_fd:
        if lock_fd is None:
            due = snapshots.last_failure().get("reason") != "snapshot_lock_busy"
        else:
            due = _commands_copy_wanted(db_path, dirty=dirty,
                                        now=time.time() if now is None else now,
                                        deadline=deadline)
    snapshots._reset_status()
    return due


def _commands_copy_wanted(db_path: str, *, dirty: bool, now: float, deadline) -> bool:
    try:
        sig = _content_signature(db_path, deadline=deadline)
    except _SnapshotSignatureDeadline:
        return False
    prev = json_state.read_dict(_snapshot_sig_path())
    dest = os.path.join(SNAPSHOT_DIR, "ledger-snapshot.db")
    return (_publish_skip(prev, sig, dest, dirty=dirty, now=now) is None
            and _commands_retry_wait(prev, sig, db_path, now) is None
            and _commands_urgent(prev, sig, dest, dirty=dirty, now=now))


def snapshot_publish_deferrable(db_path: str, *, now: float,
                                deadline: float | None = None) -> bool:
    """True when a tick publish at wall time ``now`` would still be held by
    the interval for what the ledger holds now; False (keep the publish
    reserve) when the copy or marker is missing, the signature is
    unreadable or late, or an urgent key already moved."""
    prev = json_state.read_dict(_snapshot_sig_path())
    if not _plain_file(os.path.join(SNAPSHOT_DIR, "ledger-snapshot.db")):
        return False
    try:
        sig = _content_signature(db_path, deadline=deadline)
    except _SnapshotSignatureDeadline:
        return False
    return sig is not None and _interval_defers(prev, sig, now)


def snapshot_published_age_s(now: float | None = None) -> float | None:
    """Seconds since the published copy was last replaced (its mtime);
    None when there is no published copy."""
    try:
        mtime = os.stat(os.path.join(SNAPSHOT_DIR, "ledger-snapshot.db")).st_mtime
    except OSError:
        return None
    return max(0.0, (time.time() if now is None else now) - mtime)


def _source_identity(db_path):
    """(st_dev, st_ino) of the source ledger; None when it cannot be read."""
    try:
        info = os.stat(db_path)
    except OSError:
        return None
    return [info.st_dev, info.st_ino]


def _signature_value_valid(key, value) -> bool:
    """One marker value in the type _content_signature gives that key. No bools and no
    floats where an int belongs: True == 1 and 1.0 == 1 must never match a marker."""
    if key == "":
        return type(value) is int and value >= 0                   # schema_version
    if key == "patients@content":
        return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None
    if key == "requests@updated_at":
        return (value is None or type(value) is int or type(value) is str
                or type(value) is float and math.isfinite(value))
    return value is None or type(value) is int and value >= 0       # a table's MAX(rowid)


def _same_signature_shape(stored, current) -> bool:
    """The stored failure signature has the current signature's keys and value types."""
    return (isinstance(stored, dict) and stored.keys() == current.keys()
            and all(_signature_value_valid(key, stored[key]) for key in stored))


def _commands_retry_wait(prev: dict, sig, db_path: str, now: float):
    """Seconds left before the commands worker may retry the publish that failed for
    this same change, or None when no valid failure applies (state missing or
    malformed, a future time, the source replaced, or a change that is more than
    appended rows). Only a background retry of the same change waits."""
    state = prev.get("commands_retry")
    if (not isinstance(state, dict) or sig is None
            or not _same_signature_shape(state.get("failed_sig"), sig)):
        return None
    failed_at, identity = state.get("failed_at"), state.get("source_identity")
    if (type(failed_at) not in (int, float) or not math.isfinite(failed_at) or failed_at < 0
            or not 0 <= now - failed_at < SNAPSHOT_MIN_INTERVAL_S
            or not isinstance(identity, list) or len(identity) != 2
            or any(type(part) is not int or part < 0 for part in identity)
            or _source_identity(db_path) != identity
            or not _rows_appended_only(state["failed_sig"], sig)):
        return None
    # rounded up to the millisecond: a deferral always reports a positive wait
    return math.ceil((SNAPSHOT_MIN_INTERVAL_S - (now - failed_at)) * 1000) / 1000


def _save_commands_retry(prev: dict, sig, identity, db_path: str, failed_at: float, lock_fd) -> None:
    """Remember a commands publish of this change that failed or was deferred
    for low disk, so its retry waits the cooldown. The success marker
    (sig, published_at) is kept as it is; nothing is written when the change,
    the source or the publication fence cannot be confirmed."""
    if (sig is None or identity is None or _source_identity(db_path) != identity
            or not snapshots._verified_publication_lock(SNAPSHOT_DIR, lock_fd)):
        return
    kept = {key: prev[key] for key in ("sig", "published_at") if key in prev}
    text = json.dumps({**kept, "commands_retry": {"failed_at": failed_at, "failed_sig": sig,
                                                  "source_identity": identity}})
    try:
        os.makedirs(SNAPSHOT_DIR, mode=0o700, exist_ok=True)
        atomic_write(_snapshot_sig_path(), lambda f: f.write(text), mode=0o600)
    except OSError:
        snapshots._status.failure.setdefault("retry_state", "retry_state_write_failed")


def refresh_snapshot(db_path: str, *, force: bool = False, dirty: bool = False,
                     publish: bool = True, now: float | None = None,
                     deadline: float | None = None,
                     verification_context=None, commands_retry: bool = False) -> str | None:
    """Publish the read-only snapshot when it would differ (H4).

    Every tick used to copy and quick_check the whole ledger (144 full
    copies a day). Now a publish happens when ``force``, an urgent marker
    key moved or any MAX(rowid) fell, no published copy or marker exists,
    or the copy is SNAPSHOT_MAX_AGE_S old. A change that only appended
    rows, or ``dirty`` (the notification snapshot_dirty flag: never
    'unchanged'), publishes once SNAPSHOT_MIN_INTERVAL_S has passed since
    the last publish and is 'deferred' before that. When the caller has released its
    publish reserve, publish=False defers any non-forced publication. The ages trigger another attempt, not a
    freshness guarantee when publication fails. Returns 'published',
    'unchanged', 'deferred', or None when a needed publish failed. The
    marker is taken BEFORE the copy: a write landing in between only
    makes the next tick publish again.

    ``commands_retry`` (the commands snapshot publisher): after its publish failed, a
    background retry of the same change (rows only appended since that
    attempt) waits SNAPSHOT_MIN_INTERVAL_S from the failure (or low-disk
    deferral) and returns 'retry_deferred' without copying. Without ``force`` it publishes only an
    urgent change (more than appended rows since the success marker, or no
    published copy younger than SNAPSHOT_MAX_AGE_S) or, with or without the
    flag, any change once the last publish is SNAPSHOT_MIN_INTERVAL_S old (a
    ledger whose copy+verify budget eats the window, or any tick that
    reaches finish late, has no window for its own publish); any other change is
    'deferred'. ``force`` and every
    other caller publish as before."""
    snapshots._reset_status()
    total_started = time.perf_counter()
    if deadline is not None and monotonic() >= deadline:
        snapshots._fail("signature_deadline")
        return None
    with snapshots._publication_lock(SNAPSHOT_DIR) as lock_fd:
        if lock_fd is None:
            if snapshots.last_failure().get("reason") == "snapshot_lock_busy":
                # Another publisher is mid-copy: retry next run instead
                # of recording a publish failure.
                snapshots._status.failure.clear()
                snapshots._record_timing(defer_reason="publication_lock_busy")
                return "deferred"
            return None
        return _refresh_snapshot_locked(db_path, force=force, dirty=dirty, now=now, publish=publish,
                                        deadline=deadline,
                                        lock_fd=lock_fd, total_started=total_started,
                                        verification_context=verification_context,
                                        commands_retry=commands_retry)


def _refresh_snapshot_locked(db_path: str, *, force: bool, dirty: bool, now, deadline, lock_fd,
                             total_started, verification_context=None, commands_retry=False, publish=True):
    """Check freshness and save its marker under the same publication fence."""
    clock = time.time if now is None else (lambda: now)
    now = clock()
    signature_started = time.perf_counter()
    try:
        sig = _content_signature(db_path, deadline=deadline)
    except _SnapshotSignatureDeadline:
        snapshots._fail("signature_deadline")
        return None
    signature_s = time.perf_counter() - signature_started
    prev = json_state.read_dict(_snapshot_sig_path())
    dest = os.path.join(SNAPSHOT_DIR, "ledger-snapshot.db")
    if deadline is not None and monotonic() >= deadline:
        snapshots._fail("signature_deadline")
        return None
    skip = None if force else _publish_skip(prev, sig, dest, dirty=dirty, now=now)
    if skip is None and not force and not publish:
        skip = "deferred"   # caller kept no publish reserve; marker and dirty stay
    if skip is not None:
        if deadline is not None and monotonic() >= deadline:
            snapshots._fail("signature_deadline")
            return None
        return skip
    identity = _source_identity(db_path) if commands_retry else None
    # A stored failure that is not used for waiting is reported, never treated as proof.
    retry_note = None
    if commands_retry and not force:
        wait = _commands_retry_wait(prev, sig, db_path, now)
        if wait is None and "commands_retry" in prev:
            retry_note = "retry_state_not_applied"
        if wait is not None:
            snapshots._record_timing(retry_reason="snapshot_retry_cooldown", retry_after_s=wait,
                                     signature_s=round(signature_s, 3),
                                     total_s=round(time.perf_counter() - total_started, 3))
            return "retry_deferred"
    # Commands snapshot publisher: only an urgent change is worth copying
    # immediately. A background dirty mark or appended rows wait for the
    # interval; the independent publisher has a wider window than the tick,
    # but still bounds each copy so a wedged child cannot run forever.
    # A missing or SNAPSHOT_MAX_AGE_S-old copy is urgent too: crashes or
    # restart pauses must not leave readers without any refresh.
    # Any change waits at most SNAPSHOT_MIN_INTERVAL_S even when a tick has
    # no window left for its own publish (the copy+verify budget eats the
    # window, or the tick reaches finish late).
    urgent_commands = commands_retry and _commands_urgent(prev, sig, dest, dirty=dirty, now=now)
    if commands_retry and not force and not urgent_commands:
        snapshots._record_timing(defer_reason="commands_background",
                                 signature_s=round(signature_s, 3))
        return "deferred"
    # The tmp copy needs a ledger's worth of free disk above the shared
    # floor; starting below it fills the disk mid-copy, so defer instead
    # of recording a publish failure.
    try:
        free_mb = shutil.disk_usage(SNAPSHOT_DIR).free / (1024 * 1024)
        need_mb = os.path.getsize(db_path) / (1024 * 1024) \
            + local_backup.disk_floor_mb()
    except OSError:
        free_mb = need_mb = None
    if free_mb is not None and free_mb < need_mb:
        snapshots._record_timing(defer_reason="disk_low",
                                 free_mb=round(free_mb, 1),
                                 need_mb=round(need_mb, 1))
        print(json.dumps({"event": "snapshot_disk_deferred",
                          "pid": os.getpid(), "ts": time.time(),
                          "free_mb": round(free_mb, 1),
                          "need_mb": round(need_mb, 1)}),
              file=sys.stderr, flush=True)
        if commands_retry:
            # the same change then waits the retry cooldown instead of a publisher per pass
            _save_commands_retry(prev, sig, identity, db_path, clock(), lock_fd)
        return "deferred"
    if deadline is not None:
        # Commands charge the initial lock wait to the same deadline. An urgent
        # change can use the 300s window; the publisher still fences both child
        # deadlines before the full reacquire and publication reserve.
        gate = verification_context is not None
        min_window = (snapshots.SNAPSHOT_MIN_WINDOW_GATE_S if gate and not urgent_commands
                      else snapshots.SNAPSHOT_MIN_WINDOW_S)
        if deadline - monotonic() < min_window:
            # Too little window left for copy + verify + tail: defer before
            # the copy so the attempt cannot burn the verify budget.
            snapshots._record_timing(defer_reason="window_insufficient",
                                     remaining_s=round(deadline - monotonic(), 3),
                                     gate=gate)
            # Deferred attempts otherwise leave no log trace: emit the same
            # fields so the window check's effect is observable in mcs.log.
            print(json.dumps({"event": "snapshot_window_deferred",
                              "pid": os.getpid(), "ts": time.time(),
                              "gate": gate,
                              "remaining_s": round(deadline - monotonic(), 3)}),
                  file=sys.stderr, flush=True)
            if commands_retry:
                # like low disk: the same change waits the retry cooldown, not a publisher per pass
                _save_commands_retry(prev, sig, identity, db_path, clock(), lock_fd)
            return "deferred"
    if not publish_snapshot(db_path, deadline=deadline, _lock_fd=lock_fd,
                            verification_context=verification_context):
        if commands_retry:
            if retry_note is not None:
                snapshots._status.failure.setdefault("retry_state", retry_note)
            _save_commands_retry(prev, sig, identity, db_path, clock(), lock_fd)
        return None
    marker_started = time.perf_counter()
    marker_state = "unavailable"
    if sig is None:
        with suppress(OSError):
            os.unlink(_snapshot_sig_path())
    else:
        text = json.dumps({"sig": sig, "published_at": now})
        try:
            os.makedirs(SNAPSHOT_DIR, mode=0o700, exist_ok=True)
            atomic_write(_snapshot_sig_path(), lambda f: f.write(text), mode=0o600)
        except OSError:
            pass  # Publication succeeded; its optional reuse marker did not.
        else:
            marker_state = "saved"
    if marker_state != "saved" and "commands_retry" in prev:
        retry_note = "retry_state_not_cleared"   # the old failure record stays until it expires
    if retry_note is not None:
        snapshots._record_timing(retry_state=retry_note)
    snapshots._record_timing(signature_s=round(signature_s, 3),
                             marker_s=round(time.perf_counter() - marker_started, 3),
                             marker_state=marker_state,
                             total_s=round(time.perf_counter() - total_started, 3))
    return "published"


# ---------- held sends pinning expired attachments ----------

def held_pinned_attachments(db, now: float | None = None) -> dict:
    """Attachments past ATTACHMENT_KEEP_S kept only because a HELD send
    (state='failed', next_try NULL) older than HELD_PIN_WARN_S still
    lists their post. prune_attachments keeps them — a release may still
    send them — so they would otherwise sit on disk unnoticed; this makes
    them visible. Counts only, never names or paths."""
    now = time.time() if now is None else now
    row = db.execute("""
      SELECT COUNT(DISTINCT a.attachment_id), COALESCE(SUM(a.bytes),0)
      FROM notify_outbox o, json_each(CASE WHEN json_valid(o.payload)
        THEN o.payload ELSE '{}' END, '$.message_ids') j
      JOIN attachments a ON a.message_id=j.value
      WHERE o.kind='new_messages' AND o.state='failed' AND o.next_try IS NULL
        AND o.created_at < ? AND a.local_path IS NOT NULL
        AND a.state IN ('downloaded','withdrawn','pruned')
        AND a.downloaded_at < ?""",
        (now - HELD_PIN_WARN_S, now - ATTACHMENT_KEEP_S)).fetchone()
    return {"count": row[0] or 0, "bytes": row[1] or 0}


# ---------- M3 + retention: daily database upkeep ----------

def db_maintenance(db_path: str, *, deadline: float | None = None,
                   now: float | None = None) -> dict | None:
    """Daily SQLite upkeep under the caller's run lock (M3).

    Once per DB_MAINT_INTERVAL_S: retention (prune_history), then
    `PRAGMA optimize` (bounded ANALYZE) and `wal_checkpoint(TRUNCATE)`.
    Once per FTS_OPTIMIZE_INTERVAL_S: an FTS5 'optimize' merge of
    messages_fts. ``deadline`` (time.monotonic) is the caller's hard stop:
    a pass that cannot start with enough time left is skipped and retried
    next tick, and a running statement is interrupted at the deadline
    (its transaction rolls back). Returns None when nothing was due.
    After a successful daily pass whose state was saved, it may also create the
    optional accounting indexes (cloud_usage_order_index and
    cloud_usage_unit_index in the result)."""
    now = time.time() if now is None else now
    state = json_state.read_dict(DB_MAINT_STATE)
    daily = not _recent(state.get("daily_at"), now, DB_MAINT_INTERVAL_S)
    fts = not _recent(state.get("fts_at"), now, FTS_OPTIMIZE_INTERVAL_S)
    # a TRUNCATE a reader held off is retried every tick, not next day
    retry_ckpt = not daily and state.get("checkpoint_pending") is True
    if not (daily or fts or retry_ckpt):
        return None

    def left() -> float:
        return float("inf") if deadline is None else deadline - monotonic()

    if left() < DB_MAINT_MIN_S:
        return {"skipped": "deadline"}
    out: dict = {}
    retention_error = None
    saved = False
    con = sqlite3.connect(db_path, timeout=5)
    try:
        con.execute("PRAGMA busy_timeout=5000")
        con.execute("PRAGMA foreign_keys=ON")
        if deadline is not None:
            con.set_progress_handler(
                lambda: int(monotonic() >= deadline), 10000)
        if daily:
            try:
                out["pruned"] = history_retention.prune_history(con, now)
            except MaintenanceError as error:
                if str(error) != "source_repair_retention_scope_invalid":
                    raise
                # Preserve the ambiguous accounting evidence and report the
                # incomplete retention pass after independent upkeep runs.
                retention_error = error
            con.execute("PRAGMA analysis_limit=1000")
            con.execute("PRAGMA optimize=0x10002")
            if retention_error is None:
                state["daily_at"] = now
        if daily or retry_ckpt:
            # pending until its outcome is known: an interrupted or failed
            # TRUNCATE is retried next tick like a busy one
            state["checkpoint_pending"] = True
            # busy: a reader kept the WAL from being truncated (no error)
            busy, log, done = con.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            out["checkpoint"] = {"busy": busy, "log": log, "done": done}
            if not busy:
                state.pop("checkpoint_pending", None)
        if fts and "messages_fts" not in _tables(con):
            state["fts_at"] = now
        elif fts and left() < FTS_OPTIMIZE_MIN_S:
            out["fts"] = "deferred"
        elif fts:
            with con:
                con.execute("INSERT INTO messages_fts(messages_fts) "
                            "VALUES('optimize')")
            state["fts_at"] = now
            out["fts"] = "optimized"
        if retention_error is not None:
            raise retention_error
    except sqlite3.OperationalError as e:
        if deadline is not None and monotonic() >= deadline:
            raise MaintenanceError("db_maintenance_deadline") from e
        raise
    finally:
        con.close()
        text = json.dumps(state)
        with suppress(OSError):
            atomic_write(DB_MAINT_STATE, lambda f: f.write(text), mode=0o600)
            saved = True
    if daily:
        out.update(_cloud_usage_indexes(db_path, deadline) if saved
                   else dict.fromkeys(_CLOUD_USAGE_INDEXES, "state_unpersisted"))
    return out


# Result key -> installer name in ledger_cloud_usage_guard (looked up per call).
_CLOUD_USAGE_INDEXES = {"cloud_usage_order_index": "install_cloud_usage_order_index",
                        "cloud_usage_unit_index": "install_cloud_usage_unit_index"}


def _cloud_usage_indexes(db_path: str, deadline: float | None) -> dict:
    """Create the optional accounting indexes on their own bounded connection.

    Only after the daily pass and its state were saved, so a failed or interrupted
    build waits for the next daily pass instead of repeating every tick."""
    import ledger_cloud_usage_guard
    if deadline is None or deadline - monotonic() < DB_MAINT_MIN_S:
        return dict.fromkeys(_CLOUD_USAGE_INDEXES, "deadline")
    wait_s = min(5.0, max(0.0, deadline - monotonic()))
    con = sqlite3.connect(db_path, timeout=wait_s)
    out = {}
    try:
        con.execute(f"PRAGMA busy_timeout={int(wait_s * 1000)}")
        sql_deadline.stop_at(con, deadline, steps=10000, clock=monotonic)
        for key, installer in _CLOUD_USAGE_INDEXES.items():
            try:
                out[key] = getattr(ledger_cloud_usage_guard, installer)(con, deadline=deadline)
            except sqlite3.OperationalError as error:
                if monotonic() >= deadline:
                    out[key] = "deadline"
                elif getattr(error, "sqlite_errorcode", 0) & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    out[key] = "busy"
                else:
                    raise
        return out
    finally:
        con.close()

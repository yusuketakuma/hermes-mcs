"""Refetch pruned OCR originals through the existing attachment download path, one local day at a time."""
from __future__ import annotations

import datetime
import json
import math
import os
from pathlib import Path
import time

from ledger_capture import attachment_failure_permanent
from mcs_contract import MCSError, SessionExpired
import mcs_download
from safe_io import atomic_write, read_json_nofollow

STATE_NAME = "attachment_refetch_state.json"
TERMINAL_PREFIX = "refetch_terminal:"
RETRY_PREFIX = "refetch_retry:"
# Failures one original may take before health warns, and daily refetches failing in
# a row before health warns: a long untried backlog spreads failures over fresh
# originals so that none reaches the count. One refetch runs per local day, so either
# way the failure has lasted at least this many days; it is the point where the
# refetch used to give up before failures stopped retiring originals.
WARN_RETRIES = 3
# Every this many local days, the daily refetch goes to the failing original with the
# fewest failures before the ones never tried, so a single transient failure clears
# within days however long the untried backlog is.
FAILING_TURN_DAYS = 3
# Failures recorded as ``refetch_retry:<n>:<kind>``; the v1.3.3 ``refetch_retry:<kind>``
# form counts as one. The only definition of the count: ordering, health and the next
# record all read it.
_RETRIES = (f"(CASE WHEN substr(a.error,1,{len(RETRY_PREFIX)})='{RETRY_PREFIX}' "
            f"THEN max(1,CAST(substr(a.error,{len(RETRY_PREFIX) + 1}) AS INTEGER)) ELSE 0 END)")
# Pruned originals a refetch could still restore: a recorded hash and size, no OCR
# record and no terminal refetch evidence. Binds _eligible_params().
_ELIGIBLE = """
      FROM attachments a JOIN messages m ON m.message_id=a.message_id
      WHERE a.state='pruned' AND a.local_path IS NULL AND a.url!=''
        AND length(COALESCE(a.sha256,''))=64 AND COALESCE(a.bytes,0)>0
        AND (a.error IS NULL OR substr(a.error,1,?) != ?)
        AND NOT EXISTS(
          SELECT 1 FROM artifacts x
          WHERE x.kind=? AND x.project_id=m.project_id AND x.message_id=a.message_id
            AND json_extract(CASE WHEN json_valid(x.meta) THEN x.meta END,'$.attachment_id')=a.attachment_id)"""


def _state_path(attach_dir):
    return Path(attach_dir).parent / STATE_NAME


def _read_state(path):
    """When the last refetch started and how many refetches in a row failed leaving
    their original due while some original stayed due (``failed_in_row``, 0 when an
    older state file lacks it)."""
    try:
        value = read_json_nofollow(path, 1024)
    except FileNotFoundError:
        return None, 0
    except (OSError, ValueError):
        raise ValueError("refetch_state_invalid") from None
    if value is None:
        return None, 0
    started = value.get("last_started") if isinstance(value, dict) else None
    in_row = value.get("failed_in_row", 0) if isinstance(value, dict) else None
    if (type(started) not in (int, float) or not math.isfinite(started) or started < 0
            or type(in_row) is not int or in_row < 0):
        raise ValueError("refetch_state_invalid")
    return float(started), in_row


def _write_state(path, started, in_row):
    atomic_write(str(path), lambda stream: json.dump(
        {"version": 1, "last_started": started, "failed_in_row": in_row}, stream), mode=0o600)


def failed_in_row(data) -> int:
    """Daily refetches in a row whose failure left the original due; 0 when unrecorded
    or unreadable (the refetch itself then stops with refetch_state_invalid)."""
    try:
        return _read_state(Path(data) / STATE_NAME)[1]
    except ValueError:
        return 0


def _same_local_day(first, second):
    a, b = time.localtime(first), time.localtime(second)
    return (a.tm_year, a.tm_yday) == (b.tm_year, b.tm_yday)


def _eligible_params():
    import attachment_ocr
    return (len(TERMINAL_PREFIX), TERMINAL_PREFIX, attachment_ocr.KIND)


def _failing_turn(now):
    day = time.localtime(now)
    return datetime.date(day.tm_year, day.tm_mon, day.tm_mday).toordinal() % FAILING_TURN_DAYS == 0


def due_candidate(db, *, now=None):
    """The oldest refetchable pruned original never tried; originals whose refetch
    failed take turns by their failure count after them, and before them every
    FAILING_TURN_DAYS-th local day."""
    now = time.time() if now is None else now
    return db.execute(
        "SELECT a.attachment_id,a.message_id,a.file_id,a.name,a.url,a.sha256,a.bytes,m.project_id"
        + _ELIGIBLE + f" ORDER BY ({_RETRIES}>0)!=?,{_RETRIES},a.downloaded_at,a.attachment_id LIMIT 1",
        (*_eligible_params(), int(_failing_turn(now)))).fetchone()


def failing_counts(db) -> tuple[int, int]:
    """Refetchable pruned originals whose last refetch failed and stays due, and how
    many of them have failed at least WARN_RETRIES times."""
    return tuple(db.execute(
        f"SELECT count(*),COALESCE(sum({_RETRIES}>=?),0)" + _ELIGIBLE + f" AND {_RETRIES}>0",
        (WARN_RETRIES, *_eligible_params())).fetchone())


def _note_run(state_path, started, in_row):
    """Record the run's outcome; the day was claimed before the download, so a failed
    write costs only the count."""
    try:
        _write_state(state_path, started, in_row)
    except OSError:
        pass


def _record_failure(db, state_path, row, kind, started, in_row):
    """Retire the original when retrying its url can never fix the failure: the content
    differs from the recorded hash, or the normal attachment download gives up on the
    same url (attachment_failure_permanent). Any other failure keeps it due and extends
    the run of failed refetches; a retirement leaves that run as it was, and run_one
    starts a new run once no failing original stays due."""
    retire = kind == "sha256_mismatch" or attachment_failure_permanent(kind)
    attachment_id = row["attachment_id"]
    with db:
        retries = db.execute(f"SELECT {_RETRIES} FROM attachments a WHERE attachment_id=?",
                             (attachment_id,)).fetchone()
        if retire:
            error = TERMINAL_PREFIX + kind
        else:
            error = f"{RETRY_PREFIX}{(retries[0] if retries else 0) + 1}:{kind}"
        db.execute("UPDATE attachments SET error=? WHERE attachment_id=? AND state='pruned'",
                   (error[:80], attachment_id))
    if not retire:
        _note_run(state_path, started, in_row + 1)
    return {"refetched": 0, "reason": kind, "attachment_id": attachment_id}


def run_one(adapter, ledger, attach_dir, deadline, *, semantic=False, now=None):
    """Refetch at most one pruned OCR-never-run original in the current local day.

    The state file is written before the network call, so a crash cannot spend a
    second MCS download on the same day. A successful restore intentionally uses
    `attachment_saved(..., followup=False)`: extraction may resume, but no notification
    is re-sent and no read mark is touched.
    """
    now = time.time() if now is None else now
    if time.monotonic() > deadline - 20:
        return {"refetched": 0, "reason": "deadline"}
    # The restore exists only to feed OCR: with OCR disabled no record can ever
    # retire the candidate, and the same original would be refetched after every
    # prune.  An unreadable config fails closed the same as a disabled one.
    try:
        import mcs_util
        cfg = mcs_util.load_config()
    except (OSError, ValueError):
        cfg = {}
    ocr = cfg.get("attachment_ocr") if isinstance(cfg, dict) else None
    if not isinstance(ocr, dict) or ocr.get("enabled") is not True:
        return {"refetched": 0, "reason": "ocr_disabled"}
    state_path = _state_path(attach_dir)
    try:
        started, in_row = _read_state(state_path)
    except ValueError as error:
        return {"refetched": 0, "reason": str(error)}
    if started is not None and _same_local_day(started, now):
        return {"refetched": 0, "reason": "daily_cap"}
    row = due_candidate(ledger.db, now=now)
    if row is None:
        return {"refetched": 0, "reason": "none"}
    if not failing_counts(ledger.db)[0]:
        # No original is left due by a failure (each was restored or retired), so the
        # run of failed refetches has ended: the next failure starts a new one.
        in_row = 0
    try:
        _write_state(state_path, now, in_row)
    except OSError:
        return {"refetched": 0, "reason": "state_unavailable"}
    dest = os.path.join(attach_dir, str(row["attachment_id"]))
    try:
        info = adapter.download(row["url"], dest)
    except SessionExpired:
        raise
    except (MCSError, OSError) as error:
        return _record_failure(ledger.db, state_path, row,
                               mcs_download.failure_kind(error, adapter), now, in_row)
    if not isinstance(info, dict) or info.get("sha256") != row["sha256"]:
        try:
            os.unlink(dest)
        except OSError:
            pass
        return _record_failure(ledger.db, state_path, row, "sha256_mismatch", now, in_row)
    ledger.attachment_saved(row["attachment_id"], dest, info.get("bytes"), info["sha256"],
                            semantic=semantic, followup=False)
    _note_run(state_path, now, 0)
    return {"refetched": 1, "attachment_id": row["attachment_id"]}

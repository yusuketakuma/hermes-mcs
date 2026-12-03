"""Refetch pruned OCR originals through the existing attachment download path, one local day at a time."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import time

from mcs_contract import MCSError, SessionExpired
from mcs_util import RETRY_LATER_4XX
from safe_io import atomic_write, read_json_nofollow

STATE_NAME = "attachment_refetch_state.json"
TERMINAL_PREFIX = "refetch_terminal:"
RETRY_PREFIX = "refetch_retry:"
# Local days a transient failure may take before the original is retired.
MAX_RETRY_DAYS = 3
_PERMANENT = frozenset({"download_too_large", "url_not_allowed", "download_empty", "sha256_mismatch"})


def _state_path(attach_dir):
    return Path(attach_dir).parent / STATE_NAME


def _last_started(attach_dir):
    path = _state_path(attach_dir)
    try:
        value = read_json_nofollow(path, 1024)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise ValueError("refetch_state_invalid") from None
    if value is None:
        return None
    started = value.get("last_started") if isinstance(value, dict) else None
    if (type(started) not in (int, float) or not math.isfinite(started) or started < 0):
        raise ValueError("refetch_state_invalid")
    return float(started)


def _same_local_day(first, second):
    a, b = time.localtime(first), time.localtime(second)
    return (a.tm_year, a.tm_yday) == (b.tm_year, b.tm_yday)


def due_candidate(db, *, now=None):
    """The oldest pruned original with no OCR record and no terminal refetch evidence;
    originals already retried wait behind ones never tried."""
    import attachment_ocr
    return db.execute("""
      SELECT a.attachment_id,a.message_id,a.file_id,a.name,a.url,a.sha256,a.bytes,
             m.project_id
      FROM attachments a JOIN messages m ON m.message_id=a.message_id
      WHERE a.state='pruned' AND a.local_path IS NULL AND a.url!=''
        AND length(COALESCE(a.sha256,''))=64 AND COALESCE(a.bytes,0)>0
        AND (a.error IS NULL OR substr(a.error,1,?) != ?)
        AND NOT EXISTS(
          SELECT 1 FROM artifacts x
          WHERE x.kind=? AND x.project_id=m.project_id AND x.message_id=a.message_id
            AND json_extract(CASE WHEN json_valid(x.meta) THEN x.meta END,'$.attachment_id')=a.attachment_id)
      ORDER BY a.error IS NOT NULL,a.downloaded_at,a.attachment_id LIMIT 1
    """, (len(TERMINAL_PREFIX), TERMINAL_PREFIX, attachment_ocr.KIND)).fetchone()


def _permanent_kind(kind):
    if kind in _PERMANENT:
        return True
    return (kind.startswith("http_") and kind[5:].isdigit()
            and 400 <= int(kind[5:]) < 500 and int(kind[5:]) not in RETRY_LATER_4XX)


def _retries(error):
    """Transient failures already recorded as ``refetch_retry:<n>:<kind>``; the older
    ``refetch_retry:<kind>`` form counts as one."""
    if not isinstance(error, str) or not error.startswith(RETRY_PREFIX):
        return 0
    count = error[len(RETRY_PREFIX):].split(":", 1)[0]
    return int(count) if count.isdigit() else 1


def _record_failure(db, attachment_id, kind):
    with db:
        row = db.execute("SELECT error FROM attachments WHERE attachment_id=?", (attachment_id,)).fetchone()
        retries = _retries(row[0] if row else None) + 1
        if _permanent_kind(kind) or retries >= MAX_RETRY_DAYS:
            error = TERMINAL_PREFIX + kind
        else:
            error = f"{RETRY_PREFIX}{retries}:{kind}"
        db.execute("UPDATE attachments SET error=? WHERE attachment_id=? AND state='pruned'",
                   (error[:80], attachment_id))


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
    try:
        started = _last_started(attach_dir)
    except ValueError as error:
        return {"refetched": 0, "reason": str(error)}
    if started is not None and _same_local_day(started, now):
        return {"refetched": 0, "reason": "daily_cap"}
    row = due_candidate(ledger.db, now=now)
    if row is None:
        return {"refetched": 0, "reason": "none"}
    state_path = _state_path(attach_dir)
    try:
        atomic_write(str(state_path), lambda stream: json.dump(
            {"version": 1, "last_started": now}, stream), mode=0o600)
    except OSError:
        return {"refetched": 0, "reason": "state_unavailable"}
    dest = os.path.join(attach_dir, str(row["attachment_id"]))
    try:
        info = adapter.download(row["url"], dest)
    except SessionExpired:
        raise
    except (MCSError, OSError) as error:
        kind = getattr(error, "kind", None)
        status = getattr(error, "status", None)
        kind = (f"http_{status}" if kind == "http_error" and status else
                kind or f"fs_{type(error).__name__}")
        _record_failure(ledger.db, row["attachment_id"], kind)
        return {"refetched": 0, "reason": kind, "attachment_id": row["attachment_id"]}
    if not isinstance(info, dict) or info.get("sha256") != row["sha256"]:
        try:
            os.unlink(dest)
        except OSError:
            pass
        _record_failure(ledger.db, row["attachment_id"], "sha256_mismatch")
        return {"refetched": 0, "reason": "sha256_mismatch", "attachment_id": row["attachment_id"]}
    ledger.attachment_saved(row["attachment_id"], dest, info.get("bytes"), info["sha256"],
                            semantic=semantic, followup=False)
    return {"refetched": 1, "attachment_id": row["attachment_id"]}

"""Read durable delivery evidence using the worker's journal parsing contract."""
from __future__ import annotations

import os
import json
import math
import time
from notify_scope import SUPPORTED_TRANSPORTS
from mcs_util import unique_pairs

PHASES = ("claimed", "begin", "granted", "denied", "started", "result", "receipt")


class JournalReadLimit(ValueError):
    """A bounded observation cannot claim complete delivery evidence."""


def _journal_dirs(dirs: dict) -> list:
    return [dirs[t + "_state"] for t in SUPPORTED_TRANSPORTS]


def scan_journals(dirs: dict, *, deadline=None, max_bytes=None, max_rows=None, missing_ok=False) -> tuple[dict, bool]:
    """attempt_id -> {"rows": [...], "tainted": bool}, across every
    per-worker journal file in all transport state dirs.

    A file with an unparsable non-empty line is tainted: a torn tail
    is survivable, but a corrupt middle line could hide a 'started' or
    'result' row — absence-of-evidence verdicts are untrustworthy for
    any attempt recorded in it.
    """
    if any(value is not None and (type(value) is not int or value <= 0)
           for value in (max_bytes, max_rows)) or (deadline is not None and (
               type(deadline) not in (int, float)
               or type(deadline) is float and not math.isfinite(deadline))):
        raise ValueError("bad_journal_budget")

    def check_deadline():
        if deadline is not None and time.monotonic() >= deadline:
            raise JournalReadLimit("journal_read_limit")

    out: dict[str, dict] = {}
    incomplete = False
    for _path, file_rows, tainted in _journal_files(
            dirs, check_deadline, max_bytes, max_rows, missing_ok=missing_ok):
        incomplete = incomplete or tainted
        for aid, rows in file_rows.items():
            rec = out.setdefault(aid, {"rows": [], "tainted": False})
            rec["rows"].extend(rows)
            if tainted:
                rec["tainted"] = True
    check_deadline()
    return out, incomplete


def tainted_journal_files(dirs: dict, *, deadline=None) -> list[str]:
    """Paths of journal files with a torn or unparsable line, for the
    operator check. Absent transport state dirs are skipped; an unreadable
    one propagates, like the restore scan."""
    def check_deadline():
        if deadline is not None and time.monotonic() >= deadline:
            raise JournalReadLimit("journal_read_limit")
    return [path for path, _rows, tainted in _journal_files(
        dirs, check_deadline, None, None, missing_ok=True) if tainted]


def _journal_files(dirs, check_deadline, max_bytes, max_rows, *, missing_ok=False):
    """Yield (path, attempt_id -> rows, tainted) per journal file."""
    bytes_read = rows_read = 0
    for state_dir in _journal_dirs(dirs):
        check_deadline()
        try:
            listed = os.listdir(state_dir)
        except FileNotFoundError:
            if not missing_ok:
                raise
            continue
        names = sorted(n for n in listed
                       if n.startswith("journal-") and n.endswith(".jsonl"))
        for name in names:
            check_deadline()
            file_rows: dict[str, list] = {}
            tainted = False
            # an OSError propagates: an inaccessible journal can contain an
            # effect lost by the restored DB, so the global restore hold stays.
            # A file compacted away between listdir and open is skipped instead:
            # its effects were already merged before the unlink.
            try:
                fh = open(os.path.join(state_dir, name), "rb")
            except FileNotFoundError:
                continue
            with fh:
                while True:
                    check_deadline()
                    raw = fh.readline() if max_bytes is None else fh.readline(max_bytes - bytes_read + 1)
                    if not raw:
                        break
                    bytes_read += len(raw)
                    rows_read += 1
                    if (max_bytes is not None and bytes_read > max_bytes
                            or max_rows is not None and rows_read > max_rows):
                        raise JournalReadLimit("journal_read_limit")
                    terminated = raw.endswith(b"\n")
                    raw = raw.strip()
                    if not raw:
                        continue
                    if not terminated:
                        tainted = True
                    try:
                        row = json.loads(raw, object_pairs_hook=unique_pairs)
                    except (ValueError, RecursionError):
                        tainted = True
                        continue
                    if not isinstance(row, dict):
                        tainted = True
                        continue
                    if row.get("phase") not in PHASES:
                        tainted = True
                    aid = row.get("attempt_id")
                    if isinstance(aid, str) and aid:
                        file_rows.setdefault(aid, []).append(row)
                    else:
                        tainted = True
            yield os.path.join(state_dir, name), file_rows, tainted


def scan_state(dirs: dict, *, deadline=None, max_bytes=None, max_rows=None,
               missing_ok=False) -> tuple[str, dict]:
    """One journal observation as (state, attempts).

    State is ``clean`` or ``incomplete`` for a successful scan, ``read_limited``
    when the byte/row/time budget cut it short, ``unreadable`` on an I/O error,
    and ``absent`` when no transport state dir exists at all — the last only
    with ``missing_ok``, for observers (health) that may run before the data
    dir is provisioned; evidence readers (card_part_check) never pass it, so
    a missing dir stays ``unreadable`` for them.
    """
    if missing_ok and not any(os.path.isdir(dirs[t + "_state"]) for t in SUPPORTED_TRANSPORTS):
        return "absent", {}
    try:
        attempts, incomplete = scan_journals(
            dirs, deadline=deadline, max_bytes=max_bytes, max_rows=max_rows,
            missing_ok=missing_ok)
    except JournalReadLimit:
        return "read_limited", {}
    except OSError:
        return "unreadable", {}
    return ("incomplete" if incomplete else "clean"), attempts

"""通知の処理から在宅台帳を読み取り専用で開き、読めないときは結果なしとして扱う。

Notification paths only read the home-care ledger. ``connect_readonly`` never
migrates, so a ledger the local chat has not opened since an update still has
the older schema; a query against it fails with ``sqlite3.OperationalError``.
That, a locked or foreign file, and a missing file all mean "no home-care
context" here — never a failed notification tick.
"""
from __future__ import annotations

import sqlite3

READ_ERRORS = (sqlite3.Error, RuntimeError, OSError)


def open_readonly():
    """``(connection, "ok")``, or ``(None, "missing")`` / ``(None, "unreadable")``."""
    import mcs_util
    import homecare_store
    path = homecare_store.default_path(mcs_util.HOME)
    if not path.exists():
        return None, "missing"
    try:
        return homecare_store.connect_readonly(path), "ok"
    except READ_ERRORS:
        return None, "unreadable"


def read(query, default=None):
    """``query(connection)`` on the read-only ledger, or ``default`` when the ledger is
    missing, unreadable, or lacks what the query reads (an older schema)."""
    return read_with_state(query, default)[0]


def read_with_state(query, default=None):
    """``(result, state)``: like ``read``, with ``"ok"``, ``"missing"`` or ``"unreadable"``."""
    hc, state = open_readonly()
    if hc is None:
        return default, state
    try:
        return query(hc), "ok"
    except READ_ERRORS:
        return default, "unreadable"
    finally:
        hc.close()

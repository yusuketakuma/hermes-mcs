"""収集実行の段ごとの時間予算・計測・持ち越しと、段の間で開いたトランザクションの検出を扱う。"""
import sqlite3
import time
from contextlib import contextmanager

import collection_diagnostics
import sql_deadline

RUN_DEADLINE_S = 480          # whole-run cap; per-request timeouts are not enough


class TickTransactionOpen(RuntimeError):
    """A tick stage left a transaction open that later stages must not commit."""


def _require_closed_transaction(ledger, result):
    if ledger.db.in_transaction:
        if "tick: transaction_open" not in result["errors"]:
            result["errors"].append("tick: transaction_open")
        raise TickTransactionOpen("tick_transaction_open")


def _defer_stage(result, name):
    deferred = result.setdefault("deferred_stages", [])
    deferred.append(name)
    # skipped work is not success: the run record must be partial.
    # One compact entry so later errors survive the runs.error [:8] cut.
    errors = result.setdefault("errors", [])
    prev = "deadline_deferred:" + ",".join(deferred[:-1])
    entry = "deadline_deferred:" + ",".join(deferred)
    if prev in errors:
        errors[errors.index(prev)] = entry
    else:
        errors.append(entry)


@contextmanager
def _stage_timer(result, name, deadline, started=None):
    """Record one stage's elapsed seconds and the run summary on exit."""
    if started is None:
        started = time.monotonic()
    try:
        yield
    finally:
        finished = time.monotonic()
        durations = result.setdefault("stage_elapsed_s", {})
        durations[name] = round(max(0, finished - started), 3)
        result["run"] = {
            "elapsed_s": round(max(0, finished - (deadline - RUN_DEADLINE_S)), 3),
            "overshoot_s": round(max(0, finished - deadline), 3),
            "slowest_stage": max(durations, key=durations.get),
        }


def _run_stage(result, name, deadline, function, *args, required=False, stop_sql=None, **kwargs):
    """Measure a stage and defer optional work once the run budget is spent.

    With ``stop_sql`` (a SQLite connection) the stage's statements on it stop
    at the deadline too, and that interrupt defers the stage like a late start."""
    started = time.monotonic()
    if started >= deadline and not required:
        _defer_stage(result, name)
        return None
    if stop_sql is not None:
        sql_deadline.stop_at(stop_sql, deadline, clock=time.monotonic)
    with _stage_timer(result, name, deadline, started):
        try:
            return function(*args, **kwargs)
        except sqlite3.OperationalError as e:
            if (stop_sql is not None and time.monotonic() >= deadline
                    and getattr(e, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT):
                _defer_stage(result, name)
                return None
            collection_diagnostics.mark_stage(e, name)
            raise
        except BaseException as e:
            collection_diagnostics.mark_stage(e, name)
            raise
        finally:
            if stop_sql is not None:
                sql_deadline.release(stop_sql)

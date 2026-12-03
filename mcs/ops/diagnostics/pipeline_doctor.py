"""クラウドLLM・ローカルLLM・Jev・患者コンテキストの残りが直近の窓で減っているかを、読取り専用で件数と理由コードだけ診断する。"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import mcs_util
import semantic_circuit
import sql_deadline

# One deadline covers the whole command: every SQL statement, every log line and every stage.
READ_SECONDS = 10.0
# Each statement returns at most this many rows; more is a stopped reading, never a truncated count.
ROW_LIMIT = 5000
VALUE_BYTES = 1024 * 1024
LOG_TAIL_BYTES = 8 * 1024 * 1024
WINDOW_MIN = (5, 1440)

PIPELINES = ("cloud_llm", "local_llm", "jev", "patient_context")
LABELS = {"cloud_llm": "クラウドLLM", "local_llm": "ローカルLLM", "jev": "Jev（意味解析）",
          "patient_context": "患者コンテキスト"}
VERDICTS = {"progressing": "進んでいる", "drained": "残りなし", "stalled": "停滞", "unknown": "未確定"}
REASONS = frozenset({
    "remaining_decreased", "nothing_left", "no_completions", "not_decreasing",
    "too_few_observations", "no_activity", "remaining_not_observable",
    "sends_succeeding", "sends_failing", "circuit_open",
    "read_deadline", "read_limit", "read_failed", "log_unavailable", "log_window_truncated",
})
# patient_context_pass statuses as cloud_backlog_codes._context_pass_observation fixes them.
_CONTEXT_STATUSES = frozenset({"off", "complete", "progressed", "deferred", "source_changed", "failed",
                               "error", "unclassified"})
_CLOUD_MODEL_PREFIXES = ("claude-", "gpt-")


class _Stopped(Exception):
    """The reading stopped at the deadline or a row limit; its reason is the only argument."""


def judge_series(points, completions):
    """Judge one pipeline from its remaining-count observations (oldest first) and its completions."""
    if not points or len(points) < 2 and points[-1] != 0:
        return "unknown", "too_few_observations"
    first, last = points[0], points[-1]
    if last == 0:
        return "drained", "nothing_left"
    if last < first:
        return "progressing", "remaining_decreased"
    return "stalled", "no_completions" if completions == 0 else "not_decreasing"


def judge_context(statuses, completions):
    """Patient context has no cheap global remaining count: only an empty queue or no output decides."""
    if not statuses:
        return "unknown", "no_activity"
    if statuses[-1] == "complete":
        return "drained", "nothing_left"
    if completions == 0:
        return "stalled", "no_completions"
    return "unknown", "remaining_not_observable"


def judge_cloud(succeeded, failed, circuit_open):
    """The cloud has no queue of its own; it is judged by whether its sends in the window succeed."""
    if circuit_open:
        return "stalled", "circuit_open"
    if not succeeded and not failed:
        return "unknown", "no_activity"
    if not succeeded:
        return "stalled", "no_completions"
    if succeeded < failed:
        return "stalled", "sends_failing"
    return "progressing", "sends_succeeding"


def _row(verdict, reason, *, points=None, completions=None, failures=None):
    assert verdict in VERDICTS and reason in REASONS
    return {"verdict": verdict, "reason": reason,
            "remaining_first": points[0] if points else None,
            "remaining_last": points[-1] if points else None,
            "observations": len(points) if points is not None else None,
            "completions": completions, "failures": failures}


class _Ledger:
    """Bounded statements on one read-only connection; a stop is raised, never returned as zero."""

    def __init__(self, db, deadline, clock):
        self.db, self.deadline, self.clock = db, deadline, clock

    def check(self):
        if self.clock() >= self.deadline:
            raise _Stopped("read_deadline")

    def rows(self, sql, params):
        self.check()
        try:
            rows = self.db.execute(sql, params).fetchmany(ROW_LIMIT + 1)
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorname", None) == "SQLITE_INTERRUPT" or self.clock() >= self.deadline:
                raise _Stopped("read_deadline") from None
            raise
        if len(rows) > ROW_LIMIT:
            raise _Stopped("read_limit")
        return rows

    def count(self, kind, start, extra=""):
        return self.rows(f"SELECT count(*) FROM artifacts WHERE kind=? AND created_at>=?{extra}",
                         (kind, start))[0][0]

    def window(self, columns, kind, start):
        # kind + created_at is idx_artifacts_kind_created; no JSON is evaluated in SQL
        return self.rows(f"SELECT {columns} FROM artifacts WHERE kind=? AND created_at>=? ORDER BY created_at",
                         (kind, start))

    def circuit_open(self, kind, now):
        self.check()
        try:
            state = semantic_circuit._circuit_state(SimpleNamespace(db=self.db), now, kind=kind)
        except sqlite3.OperationalError:
            if self.clock() >= self.deadline:
                raise _Stopped("read_deadline") from None
            raise
        return semantic_circuit._circuit_is_open(state, now)


def _json_object(raw):
    try:
        value = json.loads(raw) if isinstance(raw, str) else None
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _read_log(path, start, deadline, clock):
    """Records with a finite ts inside the window from the log's bounded tail, and whether the tail
    began after the window start (then log-based series do not cover the window)."""
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(path)
    with open(path, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        offset = max(0, size - LOG_TAIL_BYTES)
        handle.seek(offset)
        lines = handle.read(LOG_TAIL_BYTES).split(b"\n")
    if offset:
        lines = lines[1:]  # the first line is cut by the tail
    records, first_ts = [], None
    for index, line in enumerate(lines):
        if index % 1000 == 0 and clock() >= deadline:
            raise _Stopped("read_deadline")
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        ts = record.get("ts") if isinstance(record, dict) else None
        if type(ts) not in (int, float) or not math.isfinite(ts):
            continue
        first_ts = ts if first_ts is None else first_ts
        if ts >= start:
            records.append(record)
    return records, bool(offset) and (first_ts is None or first_ts > start)


def _extract_points(records):
    """Real pending counts from the local lanes: ``left`` or a just-refreshed ``left_estimate``.

    An older estimate is the last count minus this process's own completions, so it falls with every
    completion and would pass a stalled backlog; it is never used."""
    points = []
    for record in records:
        if "lane" not in record or "turn" not in record:
            continue
        left = _count(record.get("left"))
        if left is None and record.get("left_estimate_age_s") == 0:
            left = _count(record.get("left_estimate"))
        if left is not None:
            points.append(left)
    return points


def _context_statuses(records):
    return [record.get("status") if record.get("status") in _CONTEXT_STATUSES else "unclassified"
            for record in records if record.get("event") == "patient_context_pass"]


def _ledger_step(read, fallback):
    """One ledger reading; a stop or an SQL error is an unknown verdict with its fixed reason."""
    try:
        return read(), None
    except _Stopped as stopped:
        return fallback, stopped.args[0]
    except (sqlite3.Error, ValueError, TypeError):
        return fallback, "read_failed"


def _cloud(ledger, start, now):
    def read():
        succeeded = failed = 0
        for (raw,) in ledger.window("meta", "cloud_usage_result", start):
            http = (_json_object(raw) or {}).get("http_class")
            if http == "http_200":
                succeeded += 1
            elif http != "not_sent":
                failed += 1
        return succeeded, failed, ledger.circuit_open("cloud_circuit", now)
    value, stop = _ledger_step(read, None)
    if stop:
        return _row("unknown", stop)
    succeeded, failed, circuit = value
    return _row(*judge_cloud(succeeded, failed, circuit), completions=succeeded, failures=failed)


def _local(ledger, start, records, log_stop):
    local = " AND NOT (" + " OR ".join("COALESCE(model,'') LIKE ?" for _ in _CLOUD_MODEL_PREFIXES) + ")"
    completions, stop = _ledger_step(lambda: ledger.rows(
        f"SELECT count(*) FROM artifacts WHERE kind='extract_llm' AND created_at>=?{local}",
        (start, *(prefix + "%" for prefix in _CLOUD_MODEL_PREFIXES)))[0][0], None)
    if stop or log_stop:
        return _row("unknown", stop or log_stop)
    points = _extract_points(records)
    return _row(*judge_series(points, completions), points=points, completions=completions)


def _jev(ledger, start, now):
    def read():
        points, done = [], 0
        for (raw,) in ledger.window("content", "semantic_drain_run", start):
            run = _json_object(raw) or {}
            done += _count(run.get("done")) or 0
            left = _count(run.get("left"))  # None: a scoped drain that did not count the backlog
            if left is not None:
                points.append(left)
        return points, done, ledger.circuit_open("semantic_circuit", now)
    value, stop = _ledger_step(read, None)
    if stop:
        return _row("unknown", stop)
    points, done, circuit = value
    verdict = ("stalled", "circuit_open") if circuit else judge_series(points, done)
    return _row(*verdict, points=points, completions=done)


def _context(ledger, start, records, log_stop):
    completions, stop = _ledger_step(lambda: ledger.count("patient_context_v1", start), None)
    if stop or log_stop:
        return _row("unknown", stop or log_stop)
    return _row(*judge_context(_context_statuses(records), completions), completions=completions)


def diagnose(home, window_min, *, now=None, clock=time.monotonic, seconds=READ_SECONDS, steps=1000):
    """The report for one window: fixed verdicts, reason codes and counts only."""
    now = time.time() if now is None else now
    start = now - window_min * 60
    deadline = clock() + seconds
    data = Path(home) / "data"
    try:
        records, truncated = _read_log(data / "mcs.log", start, deadline, clock)
        log_stop = "log_window_truncated" if truncated else None
    except _Stopped as stopped:
        records, log_stop = [], stopped.args[0]
    except (OSError, ValueError):
        records, log_stop = [], "log_unavailable"
    path = data / "ledger.db"
    pipelines = {}
    try:
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(path)
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    except (OSError, sqlite3.Error):
        pipelines = {name: _row("unknown", "read_failed") for name in PIPELINES}
    else:
        try:
            db.execute("PRAGMA query_only=ON")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, VALUE_BYTES)
            db.row_factory = sqlite3.Row
            sql_deadline.stop_at(db, deadline, steps=steps, clock=clock)
            ledger = _Ledger(db, deadline, clock)
            pipelines = {"cloud_llm": _cloud(ledger, start, now),
                         "local_llm": _local(ledger, start, records, log_stop),
                         "jev": _jev(ledger, start, now),
                         "patient_context": _context(ledger, start, records, log_stop)}
        finally:
            sql_deadline.release(db)
            db.close()
    verdicts = {row["verdict"] for row in pipelines.values()}
    overall = "stalled" if "stalled" in verdicts else "unknown" if "unknown" in verdicts else "ok"
    return {"window_min": window_min, "overall": overall, "pipelines": pipelines}


def _lines(report):
    yield f"処理の進み具合（直近{report['window_min']:g}分、読取り専用。件数と理由コードのみ）"
    for name, row in report["pipelines"].items():
        parts = [f"{LABELS[name]}: {VERDICTS[row['verdict']]}（{row['reason']}）"]
        if row["observations"]:
            parts.append(f"残り {row['remaining_first']}→{row['remaining_last']}件（観測{row['observations']}回）")
        if row["completions"] is not None:
            parts.append(f"完了{row['completions']}件")
        if row["failures"] is not None:
            parts.append(f"失敗{row['failures']}件")
        yield "  " + "、".join(parts)
    yield {"ok": "総合: すべて進んでいるか、残りがありません",
           "stalled": "総合: 停滞している処理があります",
           "unknown": "総合: 確かめられない処理があります（正常とは扱いません）"}[report["overall"]]


def _window(value):
    try:
        minutes = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("数値で指定してください") from None
    if not math.isfinite(minutes) or not WINDOW_MIN[0] <= minutes <= WINDOW_MIN[1]:
        raise argparse.ArgumentTypeError(f"{WINDOW_MIN[0]}〜{WINDOW_MIN[1]}分で指定してください")
    return minutes


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="mcs doctor pipelines",
        description="4つの処理の残りが直近の窓で減っているかを読取り専用で診断します（上限10秒、本番の処理を止めません）")
    parser.add_argument("--window-min", type=_window, default=60.0,
                        help=f"診断する直近の分数（{WINDOW_MIN[0]}〜{WINDOW_MIN[1]}、既定60）")
    parser.add_argument("--json", action="store_true", help="結果を機械処理用のJSONで表示します")
    args = parser.parse_args(argv)
    report = diagnose(mcs_util.HOME, args.window_min)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print("\n".join(_lines(report)))
    return 0 if report["overall"] == "ok" else 1


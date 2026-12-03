"""クラウドLLM・ローカルLLM・Jev・患者コンテキストが直近の窓で進んでいるかを、読取り専用で件数と理由コードだけ診断する。"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import backlog_health
import cloud_policy
import mcs_queries
import mcs_util
import patient_context_refresh_state
import semantic_circuit
import semantic_policy
import sql_deadline

# One deadline covers the whole command: every SQL statement, every log line and every stage.
READ_SECONDS = 10.0
# Each statement returns at most this many rows; more is a stopped reading, never a truncated count.
ROW_LIMIT = 5000
# Fetched rows are parsed in Python; the deadline is checked every this many rows and after the last.
PARSE_CHECK_ROWS = 500
VALUE_BYTES = 1024 * 1024
LOG_TAIL_BYTES = 8 * 1024 * 1024
WINDOW_MIN = (5, 1440)

PIPELINES = ("cloud_llm", "local_llm", "jev", "patient_context")
LABELS = {"cloud_llm": "クラウドLLM", "local_llm": "ローカルLLM", "jev": "Jev（意味解析）",
          "patient_context": "患者コンテキスト"}
# "disabled" is a pipeline the configuration keeps off on purpose and "idle" a sending route with nothing
# to send that sent nothing in the window; both are left out of the overall verdict.
VERDICTS = {"progressing": "進んでいる", "drained": "残りなし", "stalled": "停滞", "unknown": "未確定",
            "disabled": "設定で停止中", "idle": "待機中"}
_OUT_OF_OVERALL = frozenset({"disabled", "idle"})
# The cloud route's unintended stops, as backlog_health.cloud_route_state names them.
_CLOUD_STOPS = frozenset({"auth_error", "payment_required", "pricing_unverified", "circuit_open",
                          "restore_paused", "no_api_key"})
REASONS = frozenset({
    "remaining_decreased", "nothing_left", "no_completions", "not_decreasing",
    "too_few_observations", "no_activity", "remaining_not_counted", "outputs_written", "waiting_only",
    "retry_waiting_only", "sends_succeeding", "sends_failing", "no_sends", "work_not_sent", "queue_not_counted",
    "counts_not_comparable",
    "cloud_off", "cloud_paused", "semantic_off", "context_off", "config_unreadable", "config_invalid",
    "read_deadline", "read_limit", "read_failed", "log_unavailable", "log_window_truncated",
    *_CLOUD_STOPS,
})
_CLOUD_MODEL_PREFIXES = ("claude-", "gpt-")
# What one pass record says about its worker's queue (cloud_backlog_codes._context_pass_observation).
# A resting lane repeats the reason of the pass before it (extract_llm_resident._background_context_refresh),
# so the status is not read: a reason, or a claimed unit's lane, is. Any other record says nothing.
_EMPTY_REASONS = frozenset({"patient_context_nothing_due", "patient_context_other_role"})
_WAITING_REASONS = frozenset({"patient_context_waiting"})
# How old a worker's last queue reading may be before it no longer speaks for now: a child passes at
# least every pass deadline (900 s) plus its longest wait (60 s); a local lane may spend a 3600 s
# extraction batch between context passes.
_READING_MAX_AGE_S = {"cloud": 1200, "local": 4800}


class _Stopped(Exception):
    """The reading stopped at the deadline or a row limit; its reason is the only argument."""


def judge_series(points, completions):
    """Judge one pipeline from its remaining-count observations (oldest first) and its completions.

    A count that falls with no completion was deferred or withdrawn, not worked off."""
    if not points or len(points) < 2 and points[-1] != 0:
        return "unknown", "too_few_observations"
    first, last = points[0], points[-1]
    if last == 0:
        return "drained", "nothing_left"
    if completions == 0:
        return "stalled", "no_completions"
    if last < first:
        return "progressing", "remaining_decreased"
    return "stalled", "not_decreasing"


def judge_jev(points, done, due, waiting, circuit_open, excluded=0):
    """Jev from the drain passes' due counts (``points``), the window's completions and the queue now.

    A pass's ``left`` counts only jobs due at its end, so a pass that defers every job records 0;
    only an empty queue (``due`` and ``waiting`` both 0) is drained. ``excluded`` jobs (deferred for a
    reason) are left out of the queue now but may be in a recorded ``left``, which then only bounds the
    scoped jobs from above: a scoped queue at or past the first record did not fall, and a smaller one
    is not compared."""
    if circuit_open:
        return "stalled", "circuit_open"
    if due == 0 and waiting == 0:
        return "drained", "nothing_left"
    if done == 0:
        return "stalled", "no_completions"
    if due == 0:
        return "progressing", "retry_waiting_only"
    if excluded and (not points or due < points[0]):
        return "unknown", "counts_not_comparable"
    return judge_series([*points, due], done)


# One worker's verdict when it wrote nothing in the window, by its last queue reading.
_WITHOUT_OUTPUTS = {"empty": ("drained", "nothing_left"), "due": ("stalled", "no_completions"),
                    "waiting": ("unknown", "waiting_only"), None: ("unknown", "remaining_not_counted")}
# the worst verdict of the workers is the pipeline's
_CONTEXT_ORDER = ("stalled", "unknown", "progressing", "drained")


def judge_context(workers):
    """Patient context by worker (a cloud child, a local lane): ``workers`` maps each worker seen in the
    window to its outputs written in the window and its last queue reading ("empty", "due", "waiting"
    or None). An output is progress; without one the reading decides."""
    judged = [("progressing", "outputs_written") if outputs else _WITHOUT_OUTPUTS[reading]
              for outputs, reading in workers.values()]
    if not judged:
        return "unknown", "no_activity"
    return min(judged, key=lambda pair: _CONTEXT_ORDER.index(pair[0]))


def judge_cloud(succeeded, failed, not_sent, queue):
    """A sending route is judged by whether its sends in the window succeed, and a window that sent
    nothing by what it had to send (``queue``: "empty", "due", "waiting" or None).

    Only an empty queue is idle; a reservation that was never sent is not idle either."""
    if not succeeded and not failed:
        if not_sent:
            return "unknown", "no_activity"
        return {"empty": ("idle", "no_sends"), "due": ("stalled", "work_not_sent")}.get(
            queue, ("unknown", "queue_not_counted"))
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

    def step(self, read):
        """One reading as ``(value, None)``, or ``(None, reason)`` when it stopped or failed."""
        try:
            self.check()
            return read(), None
        except _Stopped as stopped:
            return None, stopped.args[0]
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorname", None) == "SQLITE_INTERRUPT" or self.clock() >= self.deadline:
                return None, "read_deadline"
            return None, "read_failed"
        except (sqlite3.Error, ValueError, TypeError):
            return None, "read_failed"

    def rows(self, sql, params):
        self.check()
        rows = self.db.execute(sql, params).fetchmany(ROW_LIMIT + 1)
        if len(rows) > ROW_LIMIT:
            raise _Stopped("read_limit")
        return rows

    def each(self, rows):
        """The rows for Python-side work, under the same deadline."""
        for index, row in enumerate(rows):
            if index % PARSE_CHECK_ROWS == 0:
                self.check()
            yield row
        self.check()

    def window(self, columns, kind, start):
        # kind + created_at is idx_artifacts_kind_created; no JSON is evaluated in SQL
        return self.rows(f"SELECT {columns} FROM artifacts WHERE kind=? AND created_at>=? ORDER BY created_at",
                         (kind, start))

    def circuit_open(self, kind, now):
        self.check()
        state = semantic_circuit._circuit_state(SimpleNamespace(db=self.db), now, kind=kind)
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
    """Records with a finite ts inside the window from the log's bounded tail, and whether the lines
    read began after the window start: a tail cut at the byte limit, or a log rotated inside the
    window (maintenance rotates it past 5 MiB). Then log-based series do not cover the window."""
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
    return records, first_ts is None or first_ts > start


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


def _queue_reading(record):
    if record.get("lane") in ("A", "B", "C"):
        return "due"   # the pass claimed a unit
    reason = record.get("reason")
    return "empty" if reason in _EMPTY_REASONS else "waiting" if reason in _WAITING_REASONS else None


def _context_readings(records, now):
    """Per worker seen in the window: its last queue reading and its failed passes. A child (``event``)
    serves the cloud's patients and a lane (a ``patient_context`` record) the others
    (extract_llm_resident._context_role); a reading older than the worker's pass gap is None."""
    workers = {}
    for record in records:
        if record.get("event") == "patient_context_pass":
            worker, observed = "cloud", record
        elif isinstance(record.get("patient_context"), dict):
            worker, observed = "local", record["patient_context"]
        else:
            continue
        seen = workers.setdefault(worker, {"reading": None, "at": None, "failures": 0})
        seen["failures"] += observed.get("status") in ("failed", "error")
        reading = _queue_reading(observed)
        if reading is not None:
            seen["reading"], seen["at"] = reading, record["ts"]
    for worker, seen in workers.items():
        if seen["at"] is not None and now - seen["at"] > _READING_MAX_AGE_S[worker]:
            seen["reading"] = None
    return workers


def _context_outputs(ledger, start):
    """Work a successful unit saved in the window (patient_context_refresh_save), per worker: an overview
    (lane A), a scanned source unit's chunks (lane B, counted once per unit) and an audited scan
    checkpoint (lane C). The progress row and a scan row are also written for a claim, a failure or a
    hold, and a later hold of the same source replaces lane B's checkpoint, so neither is read as one.
    A row of a patient on the cloud route names its provider or route provider (_record_backend)."""
    state = patient_context_refresh_state
    outputs, units = {"cloud": 0, "local": 0}, set()

    def count(raw_meta):
        meta = _json_object(raw_meta) or {}
        outputs["cloud" if meta.get("provider") or meta.get("route_provider") else "local"] += 1
    for (raw_meta,) in ledger.each(ledger.window("meta", state.KIND, start)):
        count(raw_meta)
    for (raw_meta,) in ledger.each(ledger.window("meta", state.CHUNK, start)):
        unit = (_json_object(raw_meta) or {}).get("unit_key")
        if unit not in units:
            units.add(unit)
            count(raw_meta)
    # a scan row carries its facts: only its flags are read, on the rows the kind and time index select
    flag = "CASE WHEN json_valid(content) AND json_type(content)='object' THEN json_extract(content,'$.{}') END"
    for raw_meta, audited, failure, held, quality in ledger.each(ledger.rows(
            "SELECT meta, " + ", ".join(flag.format(key) for key in ("audited", "failure", "held", "quality_state"))
            + " FROM artifacts WHERE kind=? AND created_at>=? ORDER BY created_at", (state.SCAN, start))):
        if audited == 1 and not failure and not held and quality is None:
            count(raw_meta)
    return outputs


def _cloud_queue(cfg, readings, log_stop):
    """What the cloud has to send: "empty", "due", "waiting", or None when it cannot be told."""
    settings, _ = cloud_policy.resolve_settings(cfg)
    if settings["mode"] != "on":
        return None   # no child reports what a shadow route would send
    if cloud_policy.reextract_planned(cfg) or (
            "semantic_backlog" in settings["routes"] and cloud_policy.semantic_backlog_window(cfg)):
        return None   # a stored-message window keeps no count the doctor can read by index
    if "patient_context" not in settings["routes"] or not patient_context_refresh_state.options(cfg)["enabled"]:
        return "empty"
    return None if log_stop else readings.get("cloud", {}).get("reading")


def _cloud(ledger, cfg, start, readings, log_stop):
    if cfg is None:
        return _row("unknown", "config_unreadable")
    state, stop = ledger.step(lambda: backlog_health.cloud_route_state(ledger.db, cfg))
    if stop:
        return _row("unknown", stop)
    if state is not None:
        return _row(*{"off": ("disabled", "cloud_off"), "paused": ("disabled", "cloud_paused"),
                      "config_invalid": ("unknown", "config_invalid")}.get(state, ("stalled", state)))

    def read():
        succeeded = failed = not_sent = 0
        for (raw,) in ledger.each(ledger.window("meta", "cloud_usage_result", start)):
            http = (_json_object(raw) or {}).get("http_class")
            if http == "http_200":
                succeeded += 1
            elif http == "not_sent":
                not_sent += 1
            else:
                failed += 1
        return succeeded, failed, not_sent
    value, stop = ledger.step(read)
    if stop:
        return _row("unknown", stop)
    succeeded, failed, not_sent = value
    return _row(*judge_cloud(succeeded, failed, not_sent, _cloud_queue(cfg, readings, log_stop)),
                completions=succeeded, failures=failed)


def _local(ledger, start, records, log_stop):
    def read():
        # a failed extraction is stored with the same kind and model, marked by meta.error
        # (extract_llm_errors._fail_tx; extract_llm_progress reads it the same way)
        done = failed = 0
        for model, raw in ledger.each(ledger.window("model, meta", "extract_llm", start)):
            if str(model or "").lower().startswith(_CLOUD_MODEL_PREFIXES):
                continue
            if (_json_object(raw) or {}).get("error"):
                failed += 1
            else:
                done += 1
        return done, failed
    value, stop = ledger.step(read)
    if stop or log_stop:
        return _row("unknown", stop or log_stop)
    completions, failures = value
    points = _extract_points(records)
    return _row(*judge_series(points, completions), points=points, completions=completions, failures=failures)


def _jev(ledger, cfg, start, now):
    if cfg is None:
        return _row("unknown", "config_unreadable")
    scfg, errors = semantic_policy.runtime_config(cfg)
    if errors:
        return _row("unknown", "config_invalid")
    kinds = semantic_policy.drain_kinds(scfg)
    if not kinds:
        return _row("disabled", "semantic_off")

    def read():
        points, done = [], 0
        for (raw,) in ledger.each(ledger.window("content", "semantic_drain_run", start)):
            run = _json_object(raw) or {}
            done += _count(run.get("done")) or 0
            left = _count(run.get("left"))  # None: a scoped drain that did not count the backlog
            if left is not None:
                points.append(left)
        # mcs_queries.paused, read once for every patient: the latest control row decides, and a patient
        # without one is never paused. The planner may walk a patient's whole history by project_id for
        # the per-patient query, so the control rows are read by kind.
        latest = {}
        for project_id, content in ledger.each(ledger.rows(
                "SELECT project_id, content FROM artifacts INDEXED BY idx_artifacts_lookup "
                "WHERE kind=? ORDER BY artifact_id", (mcs_queries.SEMANTIC_CONTROL_KIND,))):
            latest[project_id] = content
        paused = {pid for pid, content in latest.items() if content != "running"}
        due = waiting = excluded = 0
        # the drain's own left query (semantic_drain.run_due), split into due and waiting, per patient;
        # without ANALYZE statistics the planner may take the unique (kind, project_id, message_id)
        # index for the GROUP BY and walk finished jobs too, so the pending index is named
        for project_id, pending, now_due in ledger.each(ledger.rows(
                f"SELECT project_id, count(*), COALESCE(SUM(next_try<=?),0) FROM fetch_jobs "
                f"INDEXED BY idx_fetch_jobs_pending_due "
                f"WHERE kind IN ({','.join('?' * len(kinds))}) AND state='pending' GROUP BY project_id",
                (now, *kinds))):
            # the drain defers these with no attempt limit, so they never leave the queue on their own
            if (scfg["project_ids"] is not None and project_id not in scfg["project_ids"]
                    or project_id in paused):
                excluded += pending
                continue
            due, waiting = due + now_due, waiting + pending - now_due
        return points, done, due, waiting, excluded, ledger.circuit_open("semantic_circuit", now)
    value, stop = ledger.step(read)
    if stop:
        return _row("unknown", stop)
    points, done, due, waiting, excluded, circuit = value
    return _row(*judge_jev(points, done, due, waiting, circuit, excluded), points=[*points, due], completions=done)


def _context(ledger, cfg, start, readings, log_stop):
    # an unreadable config is never read as switched off
    if cfg is not None and not patient_context_refresh_state.options(cfg)["enabled"]:
        return _row("disabled", "context_off")
    if log_stop:
        return _row("unknown", log_stop)
    outputs, stop = ledger.step(lambda: _context_outputs(ledger, start))
    if stop:
        return _row("unknown", stop)
    workers = {worker: (outputs[worker], readings.get(worker, {}).get("reading"))
               for worker in outputs if outputs[worker] or worker in readings}
    return _row(*judge_context(workers), completions=sum(outputs.values()),
                failures=sum(seen["failures"] for seen in readings.values()))


def diagnose(home, window_min, cfg, *, now=None, clock=time.monotonic, seconds=READ_SECONDS, steps=1000):
    """The report for one window: fixed verdicts, reason codes and counts only.

    ``cfg`` is the configuration as the services read it, or None when it could not be read."""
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
            readings = _context_readings(records, now)
            pipelines = {"cloud_llm": _cloud(ledger, cfg, start, readings, log_stop),
                         "local_llm": _local(ledger, start, records, log_stop),
                         "jev": _jev(ledger, cfg, start, now),
                         "patient_context": _context(ledger, cfg, start, readings, log_stop)}
        finally:
            sql_deadline.release(db)
            db.close()
    verdicts = {row["verdict"] for row in pipelines.values()} - _OUT_OF_OVERALL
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
    yield {"ok": "総合: 設定で止めたものと待機中のものを除き、すべて進んでいるか、残りがありません",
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
        description="4つの処理が直近の窓で進んでいるかを読取り専用で診断します（上限10秒、本番の処理を止めません）")
    parser.add_argument("--window-min", type=_window, default=60.0,
                        help=f"診断する直近の分数（{WINDOW_MIN[0]}〜{WINDOW_MIN[1]}、既定60）")
    parser.add_argument("--json", action="store_true", help="結果を機械処理用のJSONで表示します")
    args = parser.parse_args(argv)
    cfg, state = mcs_util.config_read_state()
    # provider settings that could not be read close the paid routes in a synthesized view
    report = diagnose(mcs_util.HOME, args.window_min,
                      None if state == "unreadable" or cfg.get("provider_unavailable") else cfg)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print("\n".join(_lines(report)))
    return 0 if report["overall"] == "ok" else 1


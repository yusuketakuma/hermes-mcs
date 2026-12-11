#!/usr/bin/env python3
"""Read bounded snapshots of processing queues, rates, coverage and interruptions.

Read-only: dumps semantic job states, audit-status distribution, finding
codes, Jev usage, and backlog progress. Use during the shadow period to
decide when assist/enforce is safe:

    python3 semantic_observe.py            # human-readable snapshot
    python3 semantic_observe.py --json     # one JSON line (appendable)
    python3 semantic_observe.py --days 14  # recent_drain window (default 14)

Gates to watch (phase-j-record §7):
- current audit completion/PASS rate; historical outcomes are labelled separately
- jev_requests_today vs daily_request_budget (read from config)
- jev_effect: what Jev was asked per operation and what it answered over
  the window, to compare the requests spent with the results they change
- pending drain rate vs new-arrival rate
- failed job count staying at 0
"""
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace

# flat-import bootstrap: put mcs/ root on sys.path, then _mcs_path
# registers every subdir holding .py files (any depth) as an import root
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
import _mcs_path  # noqa: F401

from semantic_policy import (JOB_KIND, KIND_DRAIN_RUN, QC_JOB_KIND, SCHED_KIND,
                             primary_verdicts_consumed, runtime_config)  # noqa: E402

from operational_progress import progress_reason_label
from mcs_util import HOME, loads_dict  # noqa: E402 — honours MCS_ROOT
import sql_deadline
DB = os.path.join(HOME, "data", "ledger.db")


OBSERVE_BUDGET_S = 30.0
# Each heavy section gets its own time cap so one slow scan degrades only
# itself: the section is reported as not obtained — never as a partial
# value — and the rest of the observation still returns. The overall 30s
# deadline is unchanged; caps are sized so the healthy path never nears
# them (extract count 17s worst measured, jev 8.8s, audit 5.7s).
SECTION_CAP_EXTRACT_LEFT_S = 9.0
SECTION_CAP_AUDIT_S = 6.0
SECTION_CAP_JEV_S = 6.0
SECTION_CAP_RECENT_S = 4.0
SECTION_CAP_AUDIT_HISTORY_S = 7.0
SECTION_CAP_EXTRACT_RECENT_S = 7.0
# Seconds reserved for assembling the snapshot itself: a heavy section is
# never started when its cap cannot fit before this reserve, so the global
# deadline can only arrive inside a capped section — never mid-assembly.
ASSEMBLY_RESERVE_S = 3.0
OBSERVE_MAX_ITEMS = 500_000
OBSERVE_MAX_TEXT = 128 * 1024 * 1024
OBSERVE_MAX_CELL = 1024 * 1024


class _ObservationLimit(Exception):
    """A complete snapshot could not be produced within its read budget."""


class _ReadBudget:
    def __init__(self, deadline):
        self.deadline = deadline
        self.items = self.text = 0
        self.streaming = 0

    def stream(self):
        """Mark a scan whose rows are aggregated and discarded row by row.

        The text budget bounds rows materialized in memory; a streaming scan
        keeps at most one row live, so its bytes are not charged — memory
        pressure is already bounded by the per-cell cap, scan time by the
        deadline, and row volume by the item count."""
        budget = self

        class _Streaming:
            def __enter__(self):
                budget.streaming += 1

            def __exit__(self, *exc):
                budget.streaming -= 1

        return _Streaming()

    def checkpoint(self):
        if time.monotonic() >= self.deadline:
            raise _ObservationLimit("observation_deadline_exceeded")
        self.items += 1
        if self.items > OBSERVE_MAX_ITEMS:
            raise _ObservationLimit("observation_size_exceeded")

    def payload(self, value):
        """Charge a text cell without consuming another observed item."""
        if isinstance(value, (str, bytes)):
            # Character limits also bound Python's Unicode allocation.
            if len(value) > OBSERVE_MAX_CELL:
                raise _ObservationLimit("observation_size_exceeded")
            if not self.streaming:
                self.text += len(value)
        if self.text > OBSERVE_MAX_TEXT:
            raise _ObservationLimit("observation_size_exceeded")

    def row(self, cursor, values):
        self.checkpoint()
        for value in values:
            self.payload(value)
        return sqlite3.Row(cursor, values)


def observe(db_path: str = DB, cfg: dict | None = None, days: int = 14, *,
            budget_s: float = OBSERVE_BUDGET_S) -> dict:
    if type(days) is not int or days < 1:
        raise ValueError("observation_days_invalid")
    if (type(budget_s) not in (int, float) or not math.isfinite(budget_s)
            or not 0 < budget_s <= OBSERVE_BUDGET_S):
        raise ValueError("observation_budget_invalid")
    started = time.time()
    deadline = time.monotonic() + budget_s
    budget = _ReadBudget(deadline)
    c = None
    try:
        c = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True,
                            timeout=min(0.25, budget_s))
        c.row_factory = budget.row
        # Bound a single SQLite row before allocating or parsing it in Python.
        c.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 * OBSERVE_MAX_CELL)
        c.execute("PRAGMA query_only=ON")
        sql_deadline.stop_at(c, deadline, steps=1000, clock=time.monotonic)
        c.execute("BEGIN")
        # Establish the read view before any of the component queries.
        c.execute("SELECT rootpage FROM sqlite_master LIMIT 1").fetchone()
        snapshot = _observe(c, cfg, days, now=started, checkpoint=budget.checkpoint,
                            payload_checkpoint=budget.payload, budget=budget)
        # The heaviest scans run last: exhausting the budget there leaves
        # only those components unavailable, never the sections already read.
        try:
            budget.checkpoint()
            quality = snapshot["current_quality"] = _bounded_quality(
                c, cfg, budget.checkpoint, deadline)
            if snapshot.get("pipeline_progress", {}).get("status") == "recorded":
                snapshot["pipeline_progress"]["result_validity"] = {
                    "status": "recorded" if quality.get("available") else "unavailable",
                    "reason": quality.get("reason"),
                    "basis": "current_terminal_summary_audit_pair_not_clinical_accuracy",
                    **{key: quality.get(key) for key in
                       ("denominator", "complete", "incomplete", "audit_statuses")},
                }
        except _ObservationLimit as exc:
            quality = snapshot["current_quality"] = {"available": False, "reason": str(exc)}
        except sqlite3.Error as exc:
            quality = snapshot["current_quality"] = {
                "available": False,
                "reason": _limit_reason(exc, deadline) or "observation_database_unavailable"}
        try:
            extract_quality = _bounded_extract_quality(c, days, started, budget.checkpoint, deadline)
        except sqlite3.Error as exc:
            extract_quality = {
                "status": "unavailable",
                "reason": _limit_reason(exc, deadline) or "observation_database_unavailable"}
        snapshot["extract_quality_observation"] = extract_quality
        unavailable = list(snapshot.pop("_unavailable_sections", []) or [])
        if quality.get("reason") in _LIMIT_REASONS:
            unavailable.append("current_quality")
        if extract_quality.get("status") == "unavailable":
            unavailable.append("extract_quality_observation")
        snapshot["observation"] = {"status": "partial" if unavailable else "complete",
                                   "at": started,
                                   "consistency": "single_read_transaction"}
        if unavailable:
            snapshot["observation"]["unavailable_components"] = unavailable
        return snapshot
    except _ObservationLimit as exc:
        return {"status": "unavailable", "reason": str(exc), "ts": int(started)}
    except sqlite3.Error as exc:
        return {"status": "unavailable", "ts": int(started),
                "reason": _limit_reason(exc, deadline) or "observation_database_unavailable"}
    finally:
        if c is not None:
            c.close()


_LIMIT_REASONS = ("observation_deadline_exceeded", "observation_size_exceeded")


def _limit_reason(exc, deadline):
    """The budget reason behind a SQLite error, or None for other failures."""
    if time.monotonic() >= deadline:
        return "observation_deadline_exceeded"
    if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_TOOBIG:
        return "observation_size_exceeded"
    return None


def _bounded_quality(c, cfg, checkpoint, deadline):
    from semantic_metrics import current_quality
    try:
        quality = current_quality(SimpleNamespace(db=c), cfg, checkpoint=checkpoint)
        checkpoint()   # its last lookup and decode may finish past the deadline
        return quality
    except _ObservationLimit as exc:
        return {"available": False, "reason": str(exc)}
    except sqlite3.Error as exc:
        reason = _limit_reason(exc, deadline)
        if reason is None:
            raise
        return {"available": False, "reason": reason}


def _bounded_extract_quality(c, days, now, checkpoint, deadline):
    """Isolate the extraction-quality scan so its budget failure cannot hide other diagnostics."""
    try:
        result = _extract_quality_observation(c, days, now=now, checkpoint=checkpoint)
        checkpoint()
        return result
    except _ObservationLimit as exc:
        return {"status": "unavailable", "reason": str(exc)}
    except sqlite3.Error as exc:
        return {"status": "unavailable",
                "reason": _limit_reason(exc, deadline) or "observation_database_unavailable"}


def _sectioned(c, deadline, cap_s, fn, checkpoint, restore_deadline=None):
    """One heavy section under its own time cap. Returns (result, None) or
    (None, reason): a section that cannot finish in time yields no value at
    all — the no-partial-sums principle holds at section granularity — and
    the connection stays usable for the remaining sections."""
    section_deadline = min(deadline, time.monotonic() + cap_s)
    sql_deadline.stop_at(c, section_deadline, steps=1000, clock=time.monotonic)

    def section_checkpoint():
        # the section's own cap binds Python-side work too: the connection's
        # progress handler only interrupts long statements, so a stream of
        # small rows is stopped here between rows
        if time.monotonic() >= section_deadline:
            raise _ObservationLimit("observation_deadline_exceeded")
        checkpoint()

    try:
        result = fn(section_checkpoint)
        section_checkpoint()
        return result, None
    except _ObservationLimit as exc:
        return None, str(exc)
    except sqlite3.Error as exc:
        reason = _limit_reason(exc, section_deadline)
        if reason is None and time.monotonic() >= section_deadline:
            reason = "observation_deadline_exceeded"
        if reason is None:
            raise
        return None, reason
    finally:
        # Between sections the full deadline governs again; the next section
        # re-caps itself, and after the last one the quality scans in
        # observe() must see the true deadline, not the assembly reserve.
        sql_deadline.stop_at(c, restore_deadline or deadline, steps=1000,
                             clock=time.monotonic)


def _observe(c, cfg, days: int = 14, *, now: float | None = None,
             checkpoint=lambda: None, payload_checkpoint=lambda raw: None,
             budget=None) -> dict:
    now = time.time() if now is None else now
    deadline = budget.deadline if budget is not None else time.monotonic() + OBSERVE_BUDGET_S
    from operational_status import interrupted_runs
    from operational_progress import collection_progress, pipeline_progress
    from semantic_metrics import audit_history
    ledger = SimpleNamespace(db=c)

    def q(sql, p=()):
        return c.execute(sql, p).fetchall()

    # Incremental assembly: every completed stage writes its keys straight
    # into the snapshot. Once the connection's deadline passes no statement
    # can run at all, so a breach mid-observation jumps to the fill stage —
    # pure Python, immune to the deadline — which marks whatever is missing
    # as unavailable instead of losing the sections already read.
    out = {"ts": int(now)}
    unavailable_sections = []

    def attempt(name, cap_s, fn):
        """One heavy section, never started unless its cap still fits before
        the assembly reserve: a section that cannot be complete in time is
        not attempted at all — burning the budget first would only cost the
        sections behind it."""
        if time.monotonic() + cap_s > deadline - ASSEMBLY_RESERVE_S:
            unavailable_sections.append(name)
            return None, "observation_deadline_exceeded"
        result, fail = _sectioned(c, deadline - ASSEMBLY_RESERVE_S, cap_s, fn, checkpoint,
                                  restore_deadline=deadline)
        if fail is not None:
            unavailable_sections.append(name)
        return result, fail

    try:
        # ---- light sections first: the operational skeleton ----
        jobs = dict(q(
            "SELECT state, COUNT(*) FROM fetch_jobs WHERE kind=? "
            "GROUP BY state", (JOB_KIND,)))
        scfg, config_errors = runtime_config(cfg if isinstance(cfg, dict) else {})
        results_consumed = (None if config_errors
                            else primary_verdicts_consumed(scfg))
        out["jobs"] = jobs
        out["eligible_pending"] = q(
            "SELECT COUNT(*) FROM fetch_jobs WHERE kind=? "
            "AND state='pending' AND CASE WHEN json_valid(payload) THEN "
            "json_extract(payload,'$.eligible')=1 ELSE 0 END", (JOB_KIND,))[0][0]
        out["semantic_results_consumed"] = results_consumed
        out["unread_semantic_pending"] = (jobs.get("pending", 0)
                                          if results_consumed is False else 0)
        out["runnable_semantic_pending"] = (jobs.get("pending", 0)
                                            if results_consumed is True else 0)
        out["runnable_eligible_pending"] = (out["eligible_pending"]
                                            if results_consumed is True else 0)
        from semantic_store import jev_usage_today
        try:
            out["jev_requests_today"] = jev_usage_today(ledger)
        except ValueError:
            out["jev_requests_today"] = None
            out["jev_usage_error"] = "semantic_usage_invalid"
        out["jev_daily_budget"] = _daily_budget(cfg)
        out["last_interrupt"] = interrupted_runs(c, now=now)
        out["pipeline_progress"] = pipeline_progress(
            c, cfg, now=now, checkpoint=checkpoint,
            payload_checkpoint=payload_checkpoint)
        out["collection_progress"] = collection_progress(c, now=now, checkpoint=checkpoint)

        # ---- heavy sections, each under its own cap: cheapest first, so
        # the sections that can still complete in a large ledger run before
        # the full-corpus count, which the skip rule then keeps from burning
        # budget it can never repay ----
        from extract_llm import EXTRACT_VERSION, pending_pred

        oldest_msg = None   # the count runs last; its byproduct is patched in after
        queued, queue_fail = attempt(
            "queue_stats", 3.0, lambda cp: _queue_stats(c, oldest_msg, now=now))
        if queue_fail is not None:
            queue_ages, cohorts, scheduler = (
                {"status": "unavailable", "reason": queue_fail}, {}, {})
        else:
            queue_ages, cohorts, scheduler = queued
        out["queue_ages_s"] = queue_ages
        out["cohorts"] = cohorts
        out["scheduler"] = scheduler

        def _audit(cp):
            stream = budget.stream() if budget is not None else _nullcontext()
            with stream:
                return audit_history(ledger, checkpoint=cp)

        history, audit_fail = attempt("audit_history", SECTION_CAP_AUDIT_HISTORY_S, _audit)
        if audit_fail is None:
            out.update(history)
            out["history"] = history
        else:
            out["history"] = {"status": "unavailable", "reason": audit_fail}

        extract_recent, erecent_fail = attempt(
            "extract_recent", SECTION_CAP_EXTRACT_RECENT_S,
            lambda cp: _extract_recent(c, checkpoint=cp))
        out["extract_recent"] = ({"status": "unavailable", "reason": erecent_fail}
                                 if erecent_fail is not None else extract_recent)

        recent, recent_fail = attempt(
            "recent_drain", SECTION_CAP_RECENT_S,
            lambda cp: _recent_runs(c, days, now=now, checkpoint=cp, budget=budget))
        out["recent_drain"] = ({"status": "unavailable", "reason": recent_fail}
                               if recent_fail is not None else recent)

        jev_effect, jev_fail = attempt("jev_effect", SECTION_CAP_JEV_S,
                                       lambda cp: _jev_effect(c, days, now=now))
        out["jev_effect"] = ({"status": "unavailable", "reason": jev_fail}
                             if jev_fail is not None else jev_effect)

        def _extract_left(cp):
            return q("SELECT COUNT(*), MIN(m.posted_at_ts) FROM messages m WHERE "
                     + pending_pred(c))[0]

        counted, extract_fail = attempt("extract_llm_left", SECTION_CAP_EXTRACT_LEFT_S,
                                        _extract_left)
        extract_backlog_present = None
        if extract_fail is not None:
            extract_left, oldest_msg = None, None
            # cheap existence evidence in place of the count: the guarded probe
            # stops at the first matching row — a boolean, never a partial count.
            # Itself capped: in a fully settled corpus the probe scans everything.
            def _probe(cp):
                return q("SELECT 1 FROM messages m WHERE " + pending_pred(c) + " LIMIT 1")
            probe, probe_fail = _sectioned(c, deadline - ASSEMBLY_RESERVE_S, 1.5,
                                           _probe, checkpoint, restore_deadline=deadline)
            extract_backlog_present = (bool(probe) if probe_fail is None else None)
        else:
            extract_left, oldest_msg = counted
        out["extract_llm_left"] = ({"status": "unavailable", "reason": extract_fail,
                                    "backlog_present": extract_backlog_present}
                                   if extract_fail is not None else extract_left)
        out["legacy_extraction"] = {
            "predicate_pending": (None if extract_fail is not None else extract_left),
            "extract_count_unavailable": extract_fail,
            "extract_version": EXTRACT_VERSION,
            "scope": "stored_body_current_predicate",
            "runnable": None,
            "reason": "admission_lease_retry_not_evaluated"}

        if extract_fail is None and oldest_msg is not None \
                and isinstance(out.get("queue_ages_s"), dict) \
                and "status" not in out["queue_ages_s"]:
            # the count finished after the queue section: its oldest-pending
            # timestamp is exactly the field that section left unknown
            out["queue_ages_s"]["extract_llm"] = max(0.0, now - oldest_msg) \
                if oldest_msg else None

        out["audit_statuses_scope"] = "history"
    except _ObservationLimit:
        unavailable_sections.append("truncated_by_deadline")
    except sqlite3.Error as exc:
        unavailable_sections.append(
            "truncated_by_deadline" if time.monotonic() >= deadline
            or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
            else "truncated_by_database_error")

    # ---- fill stage: pure Python only, no statement may start here ----
    for key in ("jobs", "eligible_pending", "semantic_results_consumed",
                "unread_semantic_pending", "runnable_semantic_pending",
                "runnable_eligible_pending", "jev_requests_today",
                "jev_daily_budget", "last_interrupt", "pipeline_progress",
                "collection_progress", "extract_llm_left", "legacy_extraction",
                "queue_ages_s", "cohorts", "scheduler", "recent_drain",
                "extract_recent", "jev_effect", "history", "audit_statuses_scope"):
        if key not in out:
            out[key] = {"status": "unavailable", "reason": "observation_deadline_exceeded"}
            if key not in unavailable_sections:
                unavailable_sections.append(key)
    out["current_quality"] = None      # observe() fills it under its own budget
    out["extract_quality_observation"] = None  # observe() fills it under its own budget
    out["_unavailable_sections"] = unavailable_sections
    return out

def _queue_stats(c, oldest_msg, *, now=None):
    """T14: queue ages, cohort split, scheduler — every field stays
    None (unknown) when its data is absent; a missing measurement is
    never reported as zero."""
    def q(sql, p=()):
        return c.execute(sql, p).fetchall()

    now = time.time() if now is None else now

    def age(value):
        return max(0.0, now - value) if _nonnegative(value) else None

    queue_ages = {}
    for name, kinds in (("semantic", (JOB_KIND,)),
                        ("extract_qc", (QC_JOB_KIND,))):
        oldest = q(
            "SELECT MIN(created_at) FROM fetch_jobs "
            "WHERE state='pending' AND kind=?",
            kinds)[0][0]
        queue_ages[name] = age(oldest)
    queue_ages["extract_llm"] = age(oldest_msg)
    cohorts = {"arrival": 0, "backfill": 0}
    cohorts.update(q(
        "SELECT CASE WHEN json_valid(payload) "
        "AND json_extract(payload,'$.eligible')=1 "
        "THEN 'arrival' ELSE 'backfill' END, COUNT(*) "
        "FROM fetch_jobs WHERE kind=? AND state='pending' "
        "GROUP BY 1", (JOB_KIND,)))
    sched_row = q("SELECT payload FROM fetch_jobs WHERE kind=? "
                  "AND project_id=0 AND message_id=0", (SCHED_KIND,))
    sched = {}
    if sched_row:
        sched = loads_dict(sched_row[0][0]) or {}
    if not isinstance(sched, dict):
        sched = {}
    scheduler = {
        "arrival_selected": sched.get("arrival_selected"),
        "backfill_selected": sched.get("backfill_selected"),
        "backfill_last_served_at": sched.get("backfill_last_served_at"),
        "qc_selected": sched.get("qc_selected"),
        "qc_last_served_at": sched.get("qc_last_served_at"),
    }
    return queue_ages, cohorts, scheduler


def _nonnegative(value, *, integer=False) -> bool:
    if type(value) not in ((int,) if integer else (int, float)):
        return False
    try:
        return value >= 0 and math.isfinite(value)
    except OverflowError:
        return False


def _complete_total(values, *, reducer=sum, integer=False, checkpoint=lambda: None):
    """A total needs every observation; missing phases stay unknown."""
    if not values:
        return None
    for value in values:
        checkpoint()
        if not _nonnegative(value, integer=integer):
            return None
    result = reducer(values)
    return result if _nonnegative(result, integer=integer) else None


def _recent_runs(c, days: int = 14, *, now=None, checkpoint=lambda: None,
                 budget=None) -> dict:
    """Aggregate measured phases over the semantic drain runs of the last
    `days` days (capacity gate: llm_s per window + per-job llm_s p90).

    Rows stream through the cursor and are folded into running totals one
    at a time: memory stays flat at any history depth, so the scan reads
    exactly the rows the exact answer needs — no more, no less — while the
    item count bounds row volume, the per-cell cap bounds one row, and the
    deadline bounds total time."""
    from stats_math import percentile
    stream = budget.stream() if budget is not None else _nullcontext()
    with stream:
        rows = c.execute(
            "SELECT content FROM artifacts WHERE kind=? "
            "AND created_at >= ? ORDER BY artifact_id DESC",
            (KIND_DRAIN_RUN, (time.time() if now is None else now) - days * 86400))
        recent = {"runs": 0, "done": 0, "deferred": 0, "failed": 0}
        phases = {key: [] for key in ("llm_s", "jev_s", "post_s", "queue_wait_s")}
        tokens = []
        for (content,) in rows:
            checkpoint()
            run = loads_dict(content)
            if not isinstance(run, dict):
                continue
            recent["runs"] += 1
            for key in ("done", "deferred", "failed"):
                value = run.get(key)
                if _nonnegative(value, integer=True):
                    recent[key] += value
            metrics = run.get("job_metrics")
            if not isinstance(metrics, list):
                metrics = [None]
            for metric in metrics:
                metric = metric if isinstance(metric, dict) else {}
                for key, values in phases.items():
                    values.append(metric.get(key))
                usage = metric.get("usage")
                usage = usage if isinstance(usage, dict) else {}
                tokens.append(_complete_total(
                    [usage.get("input_tokens"), usage.get("output_tokens")],
                    integer=True) if type(usage.get("unreported_requests")) is int
                    and usage["unreported_requests"] == 0 else None)
    checkpoint()
    recent.update({key: _complete_total(phases[key])
                   for key in ("llm_s", "jev_s", "post_s")})
    recent["queue_wait_s_max"] = _complete_total(phases["queue_wait_s"], reducer=max)
    # same completeness rule as the total: any job without a valid llm_s
    # leaves both gate inputs unknown instead of a p90 over a subset
    recent["llm_s_p90"] = (None if recent["llm_s"] is None
                           else percentile(phases["llm_s"], 0.90))
    checkpoint()
    recent["usage_tokens"] = _complete_total(tokens, integer=True)
    return recent


class _nullcontext:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return None


def _extract_recent(c, *, checkpoint=lambda: None) -> dict:
    """Aggregate independently measured extraction metrics over 200 rows."""
    rows = c.execute(
        "SELECT meta FROM artifacts WHERE kind='extract_llm' "
        "ORDER BY artifact_id DESC LIMIT 200")
    recent = {"artifacts": 0}
    values = {key: [] for key in ("calls", "prompt_ms", "predicted_ms", "tokens")}
    for (raw,) in rows:
        checkpoint()
        meta = loads_dict(raw)
        integrity = meta.get("integrity") if isinstance(meta, dict) else None
        if not isinstance(integrity, dict):
            continue
        recent["artifacts"] += 1
        # Batch rows repeat one call's measurements without a stable call identity.
        batch = integrity.get("batch", 1)
        if type(batch) is not int or batch != 1:
            integrity = {}
        values["calls"].append(integrity.get("calls"))
        timings = integrity.get("timings")
        timings = timings if isinstance(timings, dict) else {}
        for key in ("prompt_ms", "predicted_ms"):
            values[key].append(timings.get(key))
        usage = integrity.get("usage")
        values["tokens"].append(usage.get("total_tokens")
                                if isinstance(usage, dict) else None)
    recent.update({key: _complete_total(observations, integer=key in ("calls", "tokens"))
                   for key, observations in values.items()})
    return recent



_QUALITY_ARRAY_FIELDS = ("meds", "symptoms", "labs", "requests", "event_records",
                         "patient_context", "allergies", "vital_readings")
# Only axes whose validator itself writes a meaningful item-level `unverified`
# mark. clinical_allergies marks every kept allergy candidate unverified, so
# its share is always 100% and is not a validation-quality measurement.
_UNVERIFIED_FIELDS = ("meds", "symptoms", "labs", "requests", "event_records")


def _extract_quality_sql():
    """Production window scan: one top-level JSON pass, with counted arrays/objects expanded once."""
    select = []
    names = []
    for field in _QUALITY_ARRAY_FIELDS:
        names.extend((field + "_total", field + "_unverified"))
        select.extend((
            f"COUNT(CASE WHEN top.key='{field}' AND item.key IS NOT NULL THEN 1 END)",
            f"COUNT(CASE WHEN top.key='{field}' AND item.type='object' THEN CASE WHEN "
            "COALESCE(json_type(item.value,'$.unverified'),'false')!='false' THEN 1 END END)",
        ))
    names.append("vitals_total")
    select.append("COUNT(CASE WHEN top.key='vitals' AND item.type IN ('integer','real') THEN 1 END)")
    meta_names = (
        "extract_version", "items_dropped", "evidence_dropped", "calls",
        "prompt_ms", "predicted_ms", "input_tokens", "output_tokens", "total_tokens",
        "prompt_tokens", "completion_tokens", "cache_creation_input_tokens",
        "cache_read_input_tokens", "batch", "batch_kind", "prefilter", "providers")
    meta_select = (
        _meta_json('$.extract_version', numeric=True),
        _meta_json('$.integrity.validation.items_dropped', numeric=True),
        _meta_json('$.integrity.validation.evidence_dropped', numeric=True),
        _meta_json('$.integrity.calls', numeric=True),
        _meta_json('$.integrity.timings.prompt_ms', numeric=True),
        _meta_json('$.integrity.timings.predicted_ms', numeric=True),
        _meta_json('$.integrity.usage.input_tokens', numeric=True),
        _meta_json('$.integrity.usage.output_tokens', numeric=True),
        _meta_json('$.integrity.usage.total_tokens', numeric=True),
        _meta_json('$.integrity.usage.prompt_tokens', numeric=True),
        _meta_json('$.integrity.usage.completion_tokens', numeric=True),
        _meta_json('$.integrity.usage.cache_creation_input_tokens', numeric=True),
        _meta_json('$.integrity.usage.cache_read_input_tokens', numeric=True),
        _meta_json('$.integrity.batch', numeric=True),
        _meta_type('$.integrity.batch'),
        _meta_json('$.prefilter'),
        _meta_json('$.provider_provenance.providers'),
    )
    sql = """
      SELECT a.artifact_id,a.message_id,a.model,a.created_at,
             COALESCE(MAX(CASE WHEN top.key='_chunks_total' AND top.type='integer'
                          THEN CAST(top.value AS INTEGER) END),0),
      """ + ",".join(select) + "," + ",".join(meta_select) + """
      FROM artifacts a INDEXED BY idx_artifacts_kind_created
      LEFT JOIN json_each(CASE WHEN json_valid(a.content) THEN a.content ELSE '{}' END) top
      LEFT JOIN json_each(CASE WHEN top.type IN ('array','object')
                          THEN top.value ELSE '{}' END) item
      WHERE a.kind='extract_llm' AND a.created_at>=?
        AND json_valid(a.content) AND substr(ltrim(a.content,char(9)||char(10)||char(13)||' '),1,1)='{'
        AND json_valid(a.meta) AND substr(ltrim(a.meta,char(9)||char(10)||char(13)||' '),1,1)='{'
        AND json_extract(CASE WHEN json_valid(a.meta) THEN a.meta END,'$.error') IS NULL
      GROUP BY a.artifact_id,a.message_id,a.model,a.created_at
      ORDER BY a.created_at,a.artifact_id
    """
    return sql, names, meta_names


def _nonnegative_int(value):
    return type(value) is int and 0 <= value < 2**63


def _finite_nonnegative(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _meta_type(path):
    source = "CASE WHEN json_valid(a.meta) THEN a.meta END"
    return f"json_type({source},'{path}')"


def _meta_json(path, *, numeric=False):
    source = "CASE WHEN json_valid(a.meta) THEN a.meta END"
    value = f"json_extract({source},'{path}')"
    if numeric:
        return (f"CASE WHEN json_type({source},'{path}') IN ('integer','real') "
                f"THEN {value} END")
    return value


def _extract_quality_rows(c, since, checkpoint):
    sql, names, meta_names = _extract_quality_sql()
    for row in c.execute(sql, (since,)):
        checkpoint()
        yield dict(zip(("artifact_id", "message_id", "model", "created_at",
                        "chunks_total", *names, *meta_names), row))


def _input_token_total(row):
    """Input tokens in the provider's own definition; Anthropic cache input is input too."""
    anthropic = _nonnegative_int(row.get("input_tokens"))
    primary = row.get("input_tokens") if anthropic else row.get("prompt_tokens")
    if not _nonnegative_int(primary):
        return None
    total = primary
    if anthropic:
        for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
            value = row.get(key)
            if value is None:
                continue
            if not _nonnegative_int(value):
                return None
            total += value
    return total if _nonnegative_int(total) else None


def _extract_quality_observation(c, days, *, now=None, checkpoint=lambda: None) -> dict:
    """Period x extraction-generation x model quality and timing counts.

    The SQL evaluates clinical JSON in place and returns counts only; message
    bodies, evidence text, patient names and sender names never leave SQLite."""
    from stats_math import finite_number, percentile
    now = time.time() if now is None else now
    since = now - days * 86400
    latest = {}
    for row in _extract_quality_rows(c, since, checkpoint):
        version = row.get("extract_version")
        version = version if type(version) is int and version > 0 else None
        model = row["model"] if isinstance(row["model"], str) and row["model"] else "unknown"
        key = (version, model, row["message_id"])
        old = latest.get(key)
        if old is None or (row["created_at"], row["artifact_id"]) >= (old["created_at"], old["artifact_id"]):
            latest[key] = {**row, "extract_version": version, "axis_model": model}
    groups = {}
    for row in latest.values():
        checkpoint()
        key = (row["extract_version"], row["axis_model"])
        group = groups.setdefault(key, {
            "posts": 0,
            "categories": {field: {"total": 0, "unverified": 0}
                           for field in (*_QUALITY_ARRAY_FIELDS, "vitals")},
            "dropped": {"items": 0, "evidence": 0, "not_recorded": 0},
            "chunked_posts": 0,
            "timing_ms": [], "calls": [], "input_tokens": [], "output_tokens": [],
            "total_tokens": [], "timing_missing": {"cloud": 0, "reuse": 0, "unknown": 0},
            "shared_batch_measurement_excluded": 0, "prefiltered_posts": 0,
        })
        group["posts"] += 1
        batch_kind = row.get("batch_kind")
        independent_measurement = (batch_kind is None or
                                   (batch_kind == "integer" and row.get("batch") == 1))
        if not independent_measurement:
            group["shared_batch_measurement_excluded"] += 1
        prefiltered = row.get("prefilter") == "no_signal"
        if prefiltered:
            group["prefiltered_posts"] += 1
        for field in _QUALITY_ARRAY_FIELDS:
            total = row.get(field + "_total")
            unverified = row.get(field + "_unverified")
            if _nonnegative_int(total) and _nonnegative_int(unverified):
                group["categories"][field]["total"] += total
                group["categories"][field]["unverified"] += unverified
        vitals = row.get("vitals_total")
        if _nonnegative_int(vitals):
            group["categories"]["vitals"]["total"] += vitals
        valid_drop = True
        for target, key in (("items", "items_dropped"), ("evidence", "evidence_dropped")):
            value = row.get(key)
            if _nonnegative_int(value):
                group["dropped"][target] += value
            else:
                valid_drop = False
        if not valid_drop:
            group["dropped"]["not_recorded"] += 1
        chunks = row.get("chunks_total")
        if _nonnegative_int(chunks) and chunks >= 2:
            group["chunked_posts"] += 1
        if independent_measurement and not prefiltered:
            calls = row.get("calls")
            prompt, predicted = row.get("prompt_ms"), row.get("predicted_ms")
            timing = (prompt + predicted
                      if finite_number(prompt) and finite_number(predicted)
                      and prompt >= 0 and predicted >= 0 else None)
            if finite_number(timing):
                group["timing_ms"].append(timing)
            else:
                try:
                    providers = json.loads(row.get("providers") or "[]")
                except (ValueError, TypeError, RecursionError):
                    providers = []
                if not isinstance(providers, list):
                    providers = []
                if calls == 0:
                    group["timing_missing"]["reuse"] += 1
                elif any(isinstance(p, str) and p != "local" for p in providers):
                    group["timing_missing"]["cloud"] += 1
                else:
                    group["timing_missing"]["unknown"] += 1
            if _nonnegative_int(calls):
                group["calls"].append(calls)
            input_tokens = _input_token_total(row)
            token_values = (
                ("input_tokens", input_tokens),
                ("output_tokens", row.get("output_tokens") if _nonnegative_int(row.get("output_tokens"))
                 else row.get("completion_tokens")),
                ("total_tokens", row.get("total_tokens")),
            )
            for target, value in token_values:
                if _nonnegative_int(value):
                    group[target].append(value)
    out_groups = []
    for (version, model), group in sorted(groups.items(), key=lambda item: (
            item[0][0] is None, item[0][0] or 0, item[0][1])):
        categories = {}
        for field, values in group["categories"].items():
            total, unverified = values["total"], values["unverified"]
            if field in _UNVERIFIED_FIELDS:
                categories[field] = {**values,
                                     "unverified_share": (unverified / total if total else None)}
            else:
                categories[field] = {"total": total, "unverified": None,
                                     "unverified_share": None}
        out_groups.append({
            "extract_version": version,
            "model": model,
            "posts": group["posts"],
            "categories": categories,
            "dropped": group["dropped"],
            "chunked_posts": group["chunked_posts"],
            "chunked_denominator": group["posts"] - group["prefiltered_posts"],
            "chunked_share": (group["chunked_posts"] / (group["posts"] - group["prefiltered_posts"])
                              if group["posts"] - group["prefiltered_posts"] else None),
            "prefiltered_posts": group["prefiltered_posts"],
            "shared_batch_measurement_excluded": group["shared_batch_measurement_excluded"],
            "llm_timing_ms": {"count": len(group["timing_ms"]),
                              "median": percentile(group["timing_ms"], 0.5),
                              "p90": percentile(group["timing_ms"], 0.90)},
            "timing_missing": group["timing_missing"],
            "calls": {"count": len(group["calls"]), "median": percentile(group["calls"], 0.5)},
            "usage_tokens": {
                "input": {"count": len(group["input_tokens"]), "median": percentile(group["input_tokens"], 0.5)},
                "output": {"count": len(group["output_tokens"]), "median": percentile(group["output_tokens"], 0.5)},
                "total": {"count": len(group["total_tokens"]), "median": percentile(group["total_tokens"], 0.5)},
            },
        })
    return {"status": "complete", "window_days": days, "since": since, "groups": out_groups,
            "privacy": "aggregate_counts_only_no_body_evidence_or_names"}


def _jev_effect(c, days: int = 14, *, now=None) -> dict:
    """Count what Jev was asked and answered over the last `days` days.

    Requests are counted only over the usage receipts' retention window
    (``requests_window_days``), by the operation or job kind that reserved
    them. Answers count each message's newest record in the window, so a
    resumed assessment carrying earlier answers is not counted twice. A
    count says what was recorded, not whether it changed a downstream result."""
    from history_retention import USAGE_KEEP_S
    now = time.time() if now is None else now
    since = now - days * 86400
    request_days = min(days, USAGE_KEEP_S // 86400)

    def counts(sql, start=since):
        return {str(key): n for key, n in c.execute(sql, (start,)).fetchall()}

    def latest(kind, where="1"):
        # each message's newest record in the window; "+message_id" keeps the
        # planner on the kind+created_at index instead of scanning all history
        return ("SELECT a.content FROM artifacts a JOIN (SELECT MAX(artifact_id) AS id"
                f" FROM artifacts WHERE kind='{kind}' AND created_at>=? AND {where}"
                " GROUP BY +message_id) n ON n.id=a.artifact_id WHERE json_valid(a.content)")

    assess = latest("semantic_assess",  # medication-detail rows carry a fact_id
                    "json_extract(CASE WHEN json_valid(meta) THEN meta END,'$.fact_id') IS NULL")
    qc = latest("extract_qc")
    return {
        "window_days": days,
        "requests_window_days": request_days,
        "requests_by_operation": counts(
            "SELECT COALESCE(json_extract(u.meta,'$.operation'), j.kind, 'unknown'),"
            " SUM(json_extract(u.meta,'$.jev_requests')) FROM artifacts u"
            " LEFT JOIN fetch_jobs j ON j.job_id=json_extract(u.meta,'$.job_id')"
            " WHERE u.kind='semantic_usage' AND u.created_at>=? AND json_valid(u.meta)"
            " GROUP BY 1", now - request_days * 86400),
        "primary_verdicts": counts(
            "SELECT json_extract(v.value,'$.verdict'), COUNT(*) FROM (" + assess + ") a,"
            " json_each(json_extract(a.content,'$.verdicts')) v"
            " WHERE json_type(a.content,'$.verdicts')='object' GROUP BY 1"),
        "extract_qc_items": counts(
            "SELECT json_extract(i.value,'$.verdict'), COUNT(*) FROM (" + qc + ") a,"
            " json_each(json_extract(a.content,'$.items')) i"
            " WHERE json_type(a.content,'$.items')='array' GROUP BY 1"),
        # "extracted>jev" pairs: a differing pair is where Jev's urgency disagreed.
        "extract_qc_urgency": counts(
            "SELECT COALESCE(json_extract(a.content,'$.urgency.extracted'),'unknown') || '>'"
            " || COALESCE(json_extract(a.content,'$.urgency.jev'),'unknown'), COUNT(*)"
            " FROM (" + qc + ") a GROUP BY 1"),
        "patient_quality": counts(
            "SELECT kind, COUNT(*) FROM artifacts WHERE kind LIKE 'patient_context_%quality%'"
            " AND created_at>=? GROUP BY kind"),
    }


def _incomplete(snap) -> bool:
    return (snap.get("status") == "unavailable"
            or snap.get("observation", {}).get("status") == "partial")


def _daily_budget(cfg) -> int:
    from semantic_policy import runtime_config
    return runtime_config(cfg if isinstance(cfg, dict) else {})[0]["daily_request_budget"]


def _percent_text(value):
    return "不明" if value is None else f"{value * 100:.0f}%"


def _ms_text(value):
    return "不明" if value is None else f"{value:.0f}ms"


def _token_text(value):
    return "不明" if value is None else f"{value:.0f}"


def main() -> int:
    from mcs_util import load_config
    days = 14
    if "--days" in sys.argv:
        try:
            days = int(sys.argv[sys.argv.index("--days") + 1])
            if days < 1:
                raise ValueError(days)
        except (ValueError, IndexError):
            print("usage: semantic_observe.py [--json] [--days N>=1]",
                  file=sys.stderr)
            return 2
    snap = observe(cfg=load_config(), days=days)
    if "--json" in sys.argv:
        print(json.dumps(snap, ensure_ascii=False))
        return 2 if _incomplete(snap) else 0
    if snap.get("status") == "unavailable":
        print(f"observation: unavailable ({snap['reason']})")
        return 2
    j = snap["jobs"]
    print(f"jobs: done={j.get('done',0)} pending={j.get('pending',0)} "
          f"failed={j.get('failed',0)} "
          f"(runnable: {snap['runnable_semantic_pending']}, "
          f"unread: {snap['unread_semantic_pending']}, "
          f"notify-eligible queued: {snap['eligible_pending']})")
    print(f"audit history: {snap['audit_statuses'] or 'none yet'}")
    if snap["repaired_audits"]:
        print(f"repaired history: {snap['repaired_audits']}")
    if snap["finding_codes"]:
        print(f"findings history: {snap['finding_codes']}")
    quality = snap["current_quality"]
    if quality["available"]:
        print(f"current audit coverage: {quality['complete']}/{quality['denominator']} "
              f"complete, {quality['incomplete']} incomplete; "
              f"{quality['audit_statuses']}")
    else:
        print(f"current audit coverage: unavailable ({quality['reason']})")
    print(f"jev today: {snap['jev_requests_today']}/"
          f"{snap['jev_daily_budget']} | "
          f"legacy extraction predicate pending: {snap['extract_llm_left']} "
          "(admission/lease/retry not evaluated)")
    extract_quality = snap.get("extract_quality_observation") or {}
    if extract_quality.get("status") == "unavailable":
        print(f"抽出品質: 未確認（{extract_quality.get('reason')}）")
    else:
        for group in extract_quality.get("groups", []):
            version = group.get("extract_version")
            version_text = f"v{version}" if version is not None else "世代不明"
            parts = []
            for field in _QUALITY_ARRAY_FIELDS:
                cat = group["categories"].get(field) or {}
                total = cat.get("total") or 0
                if total == 0:
                    continue
                if cat.get("unverified") is None:
                    parts.append(f"{field}{total}")
                else:
                    share = cat.get("unverified_share")
                    percent = "未確認率不明" if share is None else f"未確認{share * 100:.0f}%"
                    parts.append(f"{field}{total}({percent})")
            vitals = (group["categories"].get("vitals") or {}).get("total") or 0
            if vitals:
                parts.append(f"vitals{vitals}")
            timing = group.get("llm_timing_ms") or {}
            missing = group.get("timing_missing") or {}
            dropped = group.get("dropped") or {}
            usage = group.get("usage_tokens") or {}
            print(f"抽出品質 {version_text} {group.get('model')}: 投稿{group.get('posts')}件 | "
                  f"{' / '.join(parts) if parts else '項目なし'} | "
                  f"落ちた項目 items={dropped.get('items', 0)} evidence={dropped.get('evidence', 0)} "
                  f"記録なし={dropped.get('not_recorded', 0)} | "
                  f"分割{group.get('chunked_posts')}件/{group.get('chunked_denominator')}件"
                  f"（{_percent_text(group.get('chunked_share'))}・事前除外{group.get('prefiltered_posts')}件） | "
                  f"共有バッチ計測除外{group.get('shared_batch_measurement_excluded')}件 | "
                  f"LLM処理時間 中央値{_ms_text(timing.get('median'))} p90={_ms_text(timing.get('p90'))} "
                  f"記録なし cloud={missing.get('cloud', 0)} reuse={missing.get('reuse', 0)} "
                  f"unknown={missing.get('unknown', 0)} | "
                  f"tokens in/out/total中央値="
                  f"{_token_text((usage.get('input') or {}).get('median'))}/"
                  f"{_token_text((usage.get('output') or {}).get('median'))}/"
                  f"{_token_text((usage.get('total') or {}).get('median'))}")
    effect = snap["jev_effect"]
    print(f"jev last {effect['window_days']}d (requests: last {effect['requests_window_days']}d): "
          f"requests={effect['requests_by_operation'] or 'none'} | "
          f"primary={effect['primary_verdicts'] or 'none'} | "
          f"extract_qc items={effect['extract_qc_items'] or 'none'} "
          f"urgency(extracted>jev)={effect['extract_qc_urgency'] or 'none'} | "
          f"patient quality={effect['patient_quality'] or 'none'}")
    ages = snap["queue_ages_s"]
    print("queue ages: " + ", ".join(
        f"{k}={f'{v:.0f}s' if v is not None else 'unknown'}"
        for k, v in ages.items()))
    co = snap["cohorts"]
    sched = snap["scheduler"]
    print(f"cohorts pending: arrival={co['arrival']} "
          f"backfill={co['backfill']} | "
          f"selected arrival={sched['arrival_selected']} "
          f"backfill={sched['backfill_selected']}")
    r = snap["recent_drain"]
    print(f"recent drains: {r['runs']} runs, "
          f"done={r['done']} deferred={r['deferred']} "
          f"failed={r['failed']} "
          f"(llm_s={r['llm_s']}, llm_s_p90={r['llm_s_p90']}, "
          f"jev_s={r['jev_s']})")
    pipeline = snap["pipeline_progress"]
    if pipeline["status"] == "recorded":
        scheduled_at = pipeline["last_scheduler_at"]
        scheduled = (time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(scheduled_at))
                     if scheduled_at is not None else "未確認")
        print(f"観測範囲{pipeline['completion_observation_window_s']:.0f}秒 | "
              f"最終巡回: {scheduled} | 更新時間目標: 未設定（target_not_defined）")
        print("完了時刻は現世代ジョブの記録。臨床上の正確性・通知全体の送信完了とは別集計")
        for name, title in (("arrival", "新着"), ("backfill", "履歴"),
                            ("qc", "抽出品質チェック"), ("unclassified", "分類不明")):
            slot = pipeline["queues"][name]
            rate, estimate = slot["throughput"], slot["estimate"]
            speed = (f"{rate['per_hour']:.1f}件/時（観測{rate['window_s']:.0f}秒）"
                     if rate["status"] == "recorded" else f"算出不能: {progress_reason_label(rate['reason'])}")
            eta = (f"{estimate['seconds'] / 3600:.1f}時間（追加なし・条件不変の場合）"
                   if estimate["status"] == "conditional" else f"算出不能: {progress_reason_label(estimate['reason'])}")
            completed_at = rate["latest_completed_at"]
            completed = (time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(completed_at))
                         if completed_at is not None else "観測範囲では未確認")
            age = slot["oldest_acquired_age_s"]
            acquired = f"{age:.0f}秒" if age is not None else "未確認"
            wait_age = slot["oldest_age_s"]
            waiting = f"{wait_age:.0f}秒" if wait_age is not None else "未確認"
            print(f"{title}: 待ち{slot['pending']}件、失敗{slot['failed']}件、"
                  f"再試行時刻待ち{slot['retry_wait']}件 | 速度 {speed} | 見通し {eta} | "
                  f"最終完了 {completed} | 最古待機 {waiting} | "
                  f"取得時刻が確認できる待ちの最古 {acquired}（取得時刻不明{slot['acquisition_time_unknown']}件）")
    else:
        print(f"工程別の進捗: 未確認（{progress_reason_label(pipeline['reason'])}）")
    collection = snap["collection_progress"]
    print(f"履歴収集: 記録上の遅延{collection['lagging']}件 / {collection['rooms']}室 "
          f"（理由内訳: {collection['by_reason']}）")
    # a partial snapshot printed its parts but is not a complete observation
    return 2 if _incomplete(snap) else 0


if __name__ == "__main__":
    sys.exit(main())

"""mcs doctor pipelines judges each pipeline by its remaining work in the window, read-only and bounded."""
import json
import sqlite3
from contextlib import closing

import pytest

import cloud_policy
import pipeline_doctor
from ledger import Ledger

NOW = 2_000_000.0
MIN = 60.0
CLOUD_ON = {"mode": "on", "project_ids": [1]}
JEV_ON = {"mode": "shadow", "project_ids": None}
# The production shape until the cloud is resumed: the cloud off on purpose, the local lanes and Jev on.
CFG = {"cloud_llm": {"mode": "off"}, "semantic": JEV_ON}


@pytest.fixture(autouse=True)
def provider(monkeypatch):
    keys = {"anthropic": "synthetic-key"}
    monkeypatch.setattr(cloud_policy, "provider_key", lambda name, root=None: keys.get(name))
    monkeypatch.setattr(cloud_policy, "pricing_valid", lambda now=None, **kw: True)
    return keys


@pytest.fixture
def home(tmp_path):
    (tmp_path / "data").mkdir()
    Ledger(str(tmp_path / "data" / "ledger.db")).close()
    # a line older than the window: the log covers the whole window
    (tmp_path / "data" / "mcs.log").write_text(json.dumps({"event": "synthetic", "ts": NOW - 90 * MIN}) + "\n")
    return tmp_path


def add(home, kind, *, ago, content=None, meta=None, model=None, project_id=None):
    with closing(sqlite3.connect(home / "data" / "ledger.db")) as db, db:
        db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) "
                   "VALUES(?,?,NULL,?,?,?,?)",
                   (kind, project_id, content if content is None or isinstance(content, str) else json.dumps(content),
                    model,
                    json.dumps(meta) if meta is not None else None, NOW - ago * MIN))


def job(home, kind="semantic", *, due=True, state="pending", project_id=1):
    with closing(sqlite3.connect(home / "data" / "ledger.db")) as db, db:
        db.execute("INSERT INTO fetch_jobs(kind,project_id,message_id,state,next_try,created_at) "
                   "VALUES(?,?,(SELECT COALESCE(MAX(message_id),0)+1 FROM fetch_jobs),?,?,?)",
                   (kind, project_id, state, NOW - 60 if due else NOW + 3600, NOW - 3600))


def log(home, *records):
    with open(home / "data" / "mcs.log", "a") as handle:
        for ago, record in records:
            handle.write(json.dumps({**record, "ts": NOW - ago * MIN}) + "\n")


def report(home, cfg=CFG, **kwargs):
    return pipeline_doctor.diagnose(home, 60, cfg, now=NOW, **kwargs)


def run(home, cfg=CFG, **kwargs):
    return report(home, cfg, **kwargs)["pipelines"]


def verdict(row):
    return row["verdict"], row["reason"]


def lane(left=None, *, estimate=None, age=None):
    return {"lane": 0, "turn": "extract", "left": left, "left_estimate": estimate, "left_estimate_age_s": age}


NOTHING_DUE = "patient_context_nothing_due"
SCAN = "patient_context_scan_v1"
OVERVIEW = "patient_context_v1"
CHUNK = "patient_context_scan_chunk_v1"


def context_pass(worker, status, reason=None, unit=None):
    """One pass record as a cloud child (``event``) or a local lane (``patient_context``) logs it."""
    record = {"status": status, **({"reason": reason} if reason else {}), **({"lane": unit} if unit else {})}
    return {"event": "patient_context_pass", **record} if worker == "cloud" else {"patient_context": record}


def output(home, kind=SCAN, *, ago, cloud=False, unit="u1", **content):
    """A stored context row (a scan row is an audited checkpoint unless told otherwise); a cloud-route
    patient's row names its provider."""
    add(home, kind, ago=ago, project_id=1, content={"failure": None, "held": False, "audited": True, **content},
        meta={"unit_key": unit, **({"provider": "anthropic", "model": "claude-synthetic"} if cloud
                                   else {"model": "local-synthetic"})})


def test_local_llm_passes_only_when_the_real_pending_count_falls(home):
    log(home, (50, lane(120)), (30, lane(estimate=110, age=0)), (10, lane(90)))
    add(home, "extract_llm", ago=20, model="local-synthetic")
    row = run(home)["local_llm"]
    assert (row["verdict"], row["reason"], row["remaining_first"], row["remaining_last"]) == \
        ("progressing", "remaining_decreased", 120, 90)
    assert (row["observations"], row["completions"]) == (3, 1)


def test_local_llm_with_a_growing_backlog_and_no_local_completion_is_stalled(home):
    log(home, (50, lane(120)), (10, lane(125)))
    add(home, "extract_llm", ago=20, model="claude-synthetic")  # a cloud extraction is not a local one
    row = run(home)["local_llm"]
    assert (row["verdict"], row["reason"], row["completions"]) == ("stalled", "no_completions", 0)


def test_a_local_backlog_that_falls_with_no_completion_was_deferred_not_worked(home):
    log(home, (50, lane(120)), (10, lane(90)))
    assert verdict(run(home)["local_llm"]) == ("stalled", "no_completions")


def test_a_failed_local_extraction_is_not_a_completion(home):
    # a failure is stored as kind=extract_llm with the local model too (extract_llm_errors._fail_tx)
    log(home, (50, lane(120)), (10, lane(90)))
    add(home, "extract_llm", ago=20, model="local-synthetic", content={"_model": "local-synthetic", "_error": True},
        meta={"error": True, "attempts": 1})
    row = run(home)["local_llm"]
    assert (*verdict(row), row["completions"], row["failures"]) == ("stalled", "no_completions", 0, 1)
    add(home, "extract_llm", ago=15, model="local-synthetic", meta={"hash": "synthetic"})
    row = run(home)["local_llm"]
    assert (*verdict(row), row["completions"], row["failures"]) == ("progressing", "remaining_decreased", 1, 1)


def test_an_aged_estimate_that_only_subtracts_own_completions_is_not_evidence(home):
    log(home, (50, lane(estimate=120, age=0)), (10, lane(estimate=100, age=2400)))
    assert run(home)["local_llm"]["verdict"] == "unknown"
    assert run(home)["local_llm"]["reason"] == "too_few_observations"


def test_jev_completions_without_a_falling_backlog_are_not_a_pass(home):
    add(home, "semantic_drain_run", ago=50, content={"left": 40, "done": 2})
    add(home, "semantic_drain_run", ago=40, content={"left": None, "done": 1})  # scoped drain: no count
    add(home, "semantic_drain_run", ago=10, content={"left": 44, "done": 3})
    for _ in range(44):
        job(home)
    row = run(home)["jev"]
    # the queue read now is the last observation
    assert (row["verdict"], row["reason"], row["observations"], row["completions"]) == \
        ("stalled", "not_decreasing", 3, 6)


def test_jev_progresses_when_its_due_queue_falls_with_completions(home):
    add(home, "semantic_drain_run", ago=50, content={"left": 40, "done": 2})
    for _ in range(30):
        job(home)
    job(home, "semantic", state="done")
    row = run(home)["jev"]
    assert (*verdict(row), row["remaining_first"], row["remaining_last"]) == \
        ("progressing", "remaining_decreased", 40, 30)


def test_jev_with_an_empty_queue_is_drained_even_in_an_idle_window(home):
    # the drain records a pass only when it selected due work, so an idle window has no rows
    assert verdict(run(home)["jev"]) == ("drained", "nothing_left")
    add(home, "semantic_circuit", ago=1,
        content={"consecutive_failures": 3, "open_until": NOW + 600, "failure_class": "timeout"})
    assert verdict(run(home)["jev"]) == ("stalled", "circuit_open")


def test_a_jev_pass_that_only_defers_is_neither_drained_nor_progressing(home):
    # left counts only jobs due at the pass's end: deferring every job records 0
    add(home, "semantic_drain_run", ago=30, content={"left": 5, "done": 0, "deferred": 0})
    add(home, "semantic_drain_run", ago=10, content={"left": 0, "done": 0, "deferred": 5})
    for _ in range(5):
        job(home, due=False)
    assert verdict(run(home)["jev"]) == ("stalled", "no_completions")
    add(home, "semantic_drain_run", ago=5, content={"left": 0, "done": 2})
    assert verdict(run(home)["jev"]) == ("progressing", "retry_waiting_only")


def test_jev_counts_only_the_job_kinds_its_drain_runs(home):
    for _ in range(3):
        job(home, "extract_qc")  # QC jobs wait unrun while extraction QC is off
    assert verdict(run(home)["jev"]) == ("drained", "nothing_left")
    assert verdict(run(home, {"semantic": {**JEV_ON, "extract_qc": "annotate"}})["jev"]) == \
        ("stalled", "no_completions")


def test_jev_leaves_out_jobs_its_drain_only_defers_for_a_reason(home):
    # the drain defers out-of-scope and paused patients' jobs by 300 s with no attempt limit
    scoped = {**CFG, "semantic": {**JEV_ON, "project_ids": [1, 3]}}
    for _ in range(3):
        job(home, project_id=2, due=False)  # outside the rollout scope
        job(home, project_id=3, due=False)  # a patient whose semantic work a human paused
    add(home, "semantic_control", ago=30, content="paused", project_id=3)
    assert verdict(run(home, scoped)["jev"]) == ("drained", "nothing_left")
    job(home, project_id=1)
    assert verdict(run(home, scoped)["jev"]) == ("stalled", "no_completions")
    add(home, "semantic_control", ago=5, content="running", project_id=3)  # resumed: its jobs count again
    row = run(home, scoped)["jev"]
    assert (*verdict(row), row["remaining_last"]) == ("stalled", "no_completions", 1)


def test_jev_does_not_compare_recorded_counts_with_a_queue_it_filtered(home):
    # a recorded left still holds the out-of-scope jobs that were due then; the queue now leaves them out
    scoped = {**CFG, "semantic": {**JEV_ON, "project_ids": [1]}}
    add(home, "semantic_drain_run", ago=50, content={"left": 40, "done": 1})
    for _ in range(30):
        job(home, project_id=1)
    for _ in range(15):
        job(home, project_id=2)
    assert verdict(run(home, scoped)["jev"]) == ("unknown", "counts_not_comparable")


def test_jev_with_excluded_jobs_is_stalled_when_its_scoped_queue_alone_is_not_below_the_record(home):
    # a recorded left holds the scoped jobs due then plus perhaps some excluded ones, so it bounds the
    # scoped count from above: a scoped queue now at or past it did not fall
    scoped = {**CFG, "semantic": {**JEV_ON, "project_ids": [1]}}
    add(home, "semantic_drain_run", ago=50, content={"left": 40, "done": 1})
    for _ in range(40):
        job(home, project_id=1)
    job(home, project_id=2)
    row = run(home, scoped)["jev"]
    assert (*verdict(row), row["remaining_first"], row["remaining_last"]) == ("stalled", "not_decreasing", 40, 40)


def test_jev_switched_off_is_disabled(home):
    result = report(home, {"semantic": {"mode": "off"}})
    assert verdict(result["pipelines"]["jev"]) == ("disabled", "semantic_off")


@pytest.mark.parametrize("classes, expected", [
    ([], ("idle", "no_sends")),
    (["not_sent"], ("unknown", "no_activity")),
    (["http_200", "http_200", "http_200", "timeout"], ("progressing", "sends_succeeding")),
    (["http_200", "http_529", "timeout"], ("stalled", "sends_failing")),
    (["http_429", "transport"], ("stalled", "no_completions")),
])
def test_cloud_is_judged_by_its_sends_in_the_window(home, classes, expected):
    log(home, (5, context_pass("cloud", "complete", NOTHING_DUE)))
    add(home, "cloud_usage_result", ago=90, meta={"http_class": "http_200"})  # outside the window
    for http in classes:
        add(home, "cloud_usage_result", ago=10, meta={"http_class": http}, model="claude-synthetic")
    row = run(home, {**CFG, "cloud_llm": CLOUD_ON})["cloud_llm"]
    assert (row["verdict"], row["reason"]) == expected


PAYMENT_STOP = {"consecutive_failures": 1, "open_until": 1e30, "failure_class": "payment_required"}


@pytest.mark.parametrize("failure_class, reason", [
    ("payment_required", "payment_required"), ("auth_error", "auth_error"), ("http_5xx", "circuit_open")])
def test_a_sending_cloud_held_by_a_latched_stop_is_stalled_with_its_code(home, failure_class, reason):
    add(home, "cloud_usage_result", ago=10, meta={"http_class": "http_200"})
    add(home, "cloud_circuit", ago=5, content={**PAYMENT_STOP, "failure_class": failure_class})
    before = (home / "data" / "ledger.db").read_bytes()
    result = report(home, {**CFG, "cloud_llm": CLOUD_ON})
    assert verdict(result["pipelines"]["cloud_llm"]) == ("stalled", reason)
    assert result["overall"] == "stalled"
    assert (home / "data" / "ledger.db").read_bytes() == before


def test_a_sending_cloud_with_nothing_to_send_is_idle_and_left_out_of_the_overall(home):
    log(home, (50, lane(120)), (10, lane(90)), (5, context_pass("local", "complete", NOTHING_DUE)),
        (4, context_pass("cloud", "deferred", NOTHING_DUE)))
    add(home, "extract_llm", ago=20, model="local-synthetic")
    result = report(home, {**CFG, "cloud_llm": CLOUD_ON})
    assert verdict(result["pipelines"]["cloud_llm"]) == ("idle", "no_sends")
    assert result["overall"] == "ok"


@pytest.mark.parametrize("records, expected", [
    # no child reported: a stopped child and a quiet one look alike
    ([], ("unknown", "queue_not_counted")),
    ([context_pass("cloud", "deferred", "patient_context_cloud_deferred", unit="B")], ("stalled", "work_not_sent")),
    ([context_pass("cloud", "deferred", "patient_context_waiting")], ("unknown", "queue_not_counted")),
    # a local lane's empty queue says nothing about the cloud's patients
    ([context_pass("local", "complete", NOTHING_DUE)], ("unknown", "queue_not_counted")),
])
def test_a_sending_cloud_with_nothing_sent_is_judged_by_its_queue(home, records, expected):
    log(home, *((10 - i, r) for i, r in enumerate(records)))
    assert verdict(run(home, {**CFG, "cloud_llm": CLOUD_ON})["cloud_llm"]) == expected


def test_an_empty_queue_from_a_child_that_stopped_reporting_is_not_idle(home):
    # a child passes at least every pass deadline plus its longest wait; an older reading may be a dead child's
    log(home, (30, context_pass("cloud", "complete", NOTHING_DUE)))
    assert verdict(run(home, {**CFG, "cloud_llm": CLOUD_ON})["cloud_llm"]) == ("unknown", "queue_not_counted")
    assert verdict(run(home, {**CFG, "cloud_llm": CLOUD_ON})["patient_context"]) == \
        ("unknown", "remaining_not_counted")


def test_a_cloud_with_a_stored_message_window_open_is_not_idle(home):
    # the reextract backlog keeps no count the doctor can read by index
    log(home, (5, context_pass("cloud", "complete", NOTHING_DUE)))
    window = {**CLOUD_ON, "provider": "anthropic", "daily_cost_limit_usd": 30, "monthly_cost_limit_usd": 300,
              "provider_budgets": {"anthropic": {"daily_cost_limit_usd": 15, "monthly_cost_limit_usd": 150}},
              "reextract_backlog_until": "2999-01-01T00:00:00+09:00"}
    assert verdict(run(home, {**CFG, "cloud_llm": window})["cloud_llm"]) == ("unknown", "queue_not_counted")


def test_parsing_the_fetched_rows_stays_inside_the_deadline(home, monkeypatch):
    for _ in range(3):
        add(home, "cloud_usage_result", ago=10, meta={"http_class": "http_200"})
    clock = [0.0]
    parse = pipeline_doctor._json_object

    def slow_parse(raw):
        clock[0] = 100.0  # the deadline passes while the fetched rows are parsed
        return parse(raw)
    monkeypatch.setattr(pipeline_doctor, "_json_object", slow_parse)
    row = run(home, {**CFG, "cloud_llm": CLOUD_ON}, clock=lambda: clock[0])["cloud_llm"]
    assert verdict(row) == ("unknown", "read_deadline")


def test_cloud_switched_on_without_its_key_is_stalled(home, provider):
    provider.clear()
    assert verdict(run(home, {**CFG, "cloud_llm": CLOUD_ON})["cloud_llm"]) == ("stalled", "no_api_key")


@pytest.mark.parametrize("cloud", [{"mode": "off"}, {}])
def test_the_cloud_kept_off_on_purpose_is_disabled_and_the_overall_stays_ok(home, provider, cloud):
    # the production state until the cloud resumes: mode off (or no mode and no key), a payment stop latched
    provider.clear()
    add(home, "cloud_circuit", ago=5, content=PAYMENT_STOP)
    log(home, (50, lane(120)), (10, lane(90)), (5, context_pass("local", "complete", NOTHING_DUE)))
    add(home, "extract_llm", ago=20, model="local-synthetic")
    result = report(home, {**CFG, "cloud_llm": cloud})
    assert verdict(result["pipelines"]["cloud_llm"]) == ("disabled", "cloud_off")
    assert result["overall"] == "ok"


def test_a_human_cloud_stop_is_disabled_but_a_restore_stop_is_stalled(home):
    add(home, "cloud_control", ago=5, content="paused")
    assert verdict(run(home, {**CFG, "cloud_llm": CLOUD_ON})["cloud_llm"]) == ("disabled", "cloud_paused")
    add(home, "cloud_control", ago=1, content="paused", meta={"reason": cloud_policy.RESTORE_PAUSE})
    assert verdict(run(home, {**CFG, "cloud_llm": CLOUD_ON})["cloud_llm"]) == ("stalled", "restore_paused")


def test_an_unreadable_or_invalid_config_is_unknown_never_disabled(home):
    pipelines = run(home, None)
    assert verdict(pipelines["cloud_llm"]) == verdict(pipelines["jev"]) == ("unknown", "config_unreadable")
    pipelines = run(home, {"cloud_llm": {"mode": "sometimes"}, "semantic": {"mode": "enforce"}})
    assert verdict(pipelines["cloud_llm"]) == verdict(pipelines["jev"]) == ("unknown", "config_invalid")


def test_a_resting_lane_with_nothing_due_is_drained_whichever_pass_is_last(home):
    # a lane that found nothing due rests a minute; each resting pass logs deferred with the same reason,
    # and a lane past 08:00 or refused admission logs a deferred pass with no reason at all
    log(home, *((50 - i, context_pass("local", "complete" if i % 2 == 0 else "deferred", NOTHING_DUE))
                for i in range(6)), (40, context_pass("local", "deferred")))
    row = run(home)["patient_context"]
    assert (*verdict(row), row["completions"], row["failures"]) == ("drained", "nothing_left", 0, 0)


def test_a_failure_recovered_by_a_retry_is_progressing(home):
    log(home, (40, context_pass("local", "error")), (30, context_pass("local", "progressed", unit="B")),
        (20, context_pass("local", "complete", NOTHING_DUE)))
    output(home, CHUNK, ago=30)
    output(home, ago=40, failure="patient_context_length_stop")  # the failed attempt's row is no output
    row = run(home)["patient_context"]
    assert (*verdict(row), row["completions"], row["failures"]) == ("progressing", "outputs_written", 1, 1)


def test_resting_deferrals_do_not_outweigh_written_outputs(home):
    log(home, *((50 - i, context_pass("local", "progressed", unit="A")) for i in range(3)),
        *((40 - i, context_pass("local", "deferred", "patient_context_waiting")) for i in range(5)))
    for ago in (50, 49, 48):
        output(home, OVERVIEW, ago=ago)
    row = run(home)["patient_context"]
    assert (*verdict(row), row["completions"]) == ("progressing", "outputs_written", 3)


@pytest.mark.parametrize("records, expected", [
    ([], ("unknown", "no_activity")),
    # a pass that claimed a unit and wrote nothing: due work that is not done
    ([context_pass("local", "deferred", "patient_context_cloud_deferred", unit="B")], ("stalled", "no_completions")),
    ([context_pass("local", "failed", "patient_context_length_stop", unit="B")], ("stalled", "no_completions")),
    # patients that wait (a generation quota, a backoff, an unready source) are paced, not proven stuck
    ([context_pass("local", "deferred", "patient_context_waiting")], ("unknown", "waiting_only")),
    ([context_pass("local", "deferred", "patient_context_selection_busy"), context_pass("local", "deferred")],
     ("unknown", "remaining_not_counted")),
    ([context_pass("local", "deferred", "patient_context_other_role")], ("drained", "nothing_left")),
    # a later pass that says nothing about the queue does not hide the last one that did
    ([context_pass("local", "failed", unit="A"), context_pass("local", "deferred", "patient_context_selection_busy")],
     ("stalled", "no_completions")),
])
def test_patient_context_without_outputs_is_judged_by_its_latest_queue_reading(home, records, expected):
    log(home, *((40 - i, r) for i, r in enumerate(records)))
    assert verdict(run(home)["patient_context"]) == expected


def test_failed_or_held_rows_are_not_outputs(home):
    log(home, (10, context_pass("local", "failed", "patient_context_length_stop", unit="C")))
    output(home, ago=10, failure="patient_context_length_stop")
    output(home, ago=9, held=True)
    output(home, ago=8, audited=False, quality_state="held")
    output(home, ago=90)  # before the window
    assert verdict(run(home)["patient_context"]) == ("stalled", "no_completions")


def test_a_scanned_unit_counts_once_even_after_a_later_hold_replaced_its_checkpoint(home):
    # lane B saves the unit's chunks and its checkpoint; a lane C hold of the same source then replaces
    # the checkpoint in its slot, leaving the chunks
    log(home, (30, context_pass("local", "progressed", unit="B")),
        (20, context_pass("local", "deferred", "source_quality_pending", unit="C")))
    output(home, CHUNK, ago=30, unit="u1")
    output(home, CHUNK, ago=30, unit="u1")  # a second part of the same unit
    output(home, ago=20, audited=False, quality_state="pending")
    row = run(home)["patient_context"]
    assert (*verdict(row), row["completions"]) == ("progressing", "outputs_written", 1)
    output(home, ago=10, audited=False)  # a checkpoint not yet audited is lane B's, counted by its chunks
    assert run(home)["patient_context"]["completions"] == 1


def test_patient_context_judges_the_cloud_child_and_the_local_lane_apart(home):
    # the child writes for the cloud's patients; the lane claims a unit of its own and writes nothing
    log(home, (40, context_pass("cloud", "progressed", unit="B")), (30, context_pass("local", "failed", unit="B")))
    output(home, ago=40, cloud=True)
    row = run(home)["patient_context"]
    assert (*verdict(row), row["completions"], row["failures"]) == ("stalled", "no_completions", 1, 1)
    output(home, ago=20)  # a local output: both workers progress
    assert verdict(run(home)["patient_context"]) == ("progressing", "outputs_written")


def test_patient_context_switched_off_is_disabled(home):
    off = {**CFG, "extract": {"patient_context": {"enabled": False}}}
    result = report(home, off)
    assert verdict(result["pipelines"]["patient_context"]) == ("disabled", "context_off")
    assert verdict(run(home, None)["patient_context"]) == ("unknown", "no_activity")  # unreadable is never off


def test_a_log_rotated_inside_the_window_is_unknown_whatever_its_size(home):
    # maintenance rotates mcs.log past 5 MiB on every tick, well under the 8 MiB tail
    (home / "data" / "mcs.log").write_text("")
    log(home, (8, lane(120)), (2, lane(90)), (1, context_pass("local", "complete", NOTHING_DUE)))
    add(home, "extract_llm", ago=5, model="local-synthetic")
    output(home, ago=5)  # an output does not stand in for a log that does not cover the window
    result = report(home)
    for name in ("local_llm", "patient_context"):
        assert verdict(result["pipelines"][name]) == ("unknown", "log_window_truncated")
    assert result["overall"] == "unknown"


def test_a_query_stopped_by_the_deadline_is_unknown_never_zero(home):
    log(home, (50, lane(120)), (10, lane(90)))
    for _ in range(50):
        add(home, "cloud_usage_result", ago=10, meta={"http_class": "http_200"})
    ticks = iter([0.0, 0.0, 0.0])  # the deadline, the log's first line, the check before the first query

    def clock():
        return next(ticks, 100.0)  # then only SQLite's progress handler sees the deadline pass
    result = report(home, {**CFG, "cloud_llm": CLOUD_ON}, clock=clock, seconds=1, steps=1)
    assert result["overall"] == "unknown"
    for name in ("cloud_llm", "local_llm", "jev", "patient_context"):
        row = result["pipelines"][name]
        assert (row["verdict"], row["reason"]) == ("unknown", "read_deadline")
        assert row["completions"] is None and row["remaining_last"] is None


def test_a_row_limit_is_unknown(home, monkeypatch):
    monkeypatch.setattr(pipeline_doctor, "ROW_LIMIT", 2)
    for _ in range(3):
        add(home, "cloud_usage_result", ago=10, meta={"http_class": "http_200"})
    assert run(home, {**CFG, "cloud_llm": CLOUD_ON})["cloud_llm"]["reason"] == "read_limit"


def test_missing_sources_are_unknown(tmp_path):
    result = report(tmp_path)
    assert result["overall"] == "unknown"
    assert {row["reason"] for row in result["pipelines"].values()} == {"read_failed"}


def test_cli_prints_counts_and_codes_only(home, monkeypatch, capsys):
    monkeypatch.setattr(pipeline_doctor.mcs_util, "HOME", str(home))
    monkeypatch.setattr(pipeline_doctor.time, "time", lambda: NOW)
    monkeypatch.setattr(pipeline_doctor.mcs_util, "config_read_state", lambda: (CFG, "read"))
    log(home, (50, lane(120)), (10, {**lane(0), "patient": "SYNTHETIC-PRIVATE"}),
        (6, {"event": "patient_context_pass", "status": "deferred", "reason": "SYNTHETIC-PRIVATE"}),
        (5, {**context_pass("cloud", "complete", NOTHING_DUE), "patient": "SYNTHETIC-PRIVATE"}))
    add(home, "extract_llm", ago=20, model="local-synthetic", project_id=424242)
    add(home, "semantic_drain_run", ago=30, content={"left": 0, "done": 1})
    assert pipeline_doctor.main(["--json"]) == 0
    out = capsys.readouterr().out
    result = json.loads(out)
    assert result["overall"] == "ok"
    assert verdict(result["pipelines"]["cloud_llm"]) == ("disabled", "cloud_off")
    for secret in ("SYNTHETIC-PRIVATE", "424242", "synthetic"):
        assert secret not in out
    assert pipeline_doctor.main([]) == 0
    out = capsys.readouterr().out
    assert "ローカルLLM: 残りなし" in out and "クラウドLLM: 設定で停止中（cloud_off）" in out
    monkeypatch.setattr(pipeline_doctor.mcs_util, "config_read_state", lambda: ({}, "unreadable"))
    assert pipeline_doctor.main([]) == 1
    capsys.readouterr()
    with pytest.raises(SystemExit):
        pipeline_doctor.main(["--window-min", "100000"])

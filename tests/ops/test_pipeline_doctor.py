"""mcs doctor pipelines judges each pipeline by what certainly happened in the window, read-only and bounded."""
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
    # a line older than the window and than SILENT_S: the log covers both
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


def context_pass(worker, status, reason=None, unit=None, **fields):
    """One pass record as a cloud child (``event``) or a local lane (``patient_context``) logs it."""
    record = {"status": status, **({"reason": reason} if reason else {}), **({"lane": unit} if unit else {}),
              **fields}
    return {"event": "patient_context_pass", **record} if worker == "cloud" else {"patient_context": record}


def output(home, kind=SCAN, *, ago, meta=None, unit="u1", **content):
    """A stored context row (a scan row is an audited checkpoint unless told otherwise); a failure is
    saved with when it happened (patient_context_refresh_save)."""
    stamp = {"failure_at": NOW - ago * MIN} if content.get("failure") else {}
    add(home, kind, ago=ago, project_id=1,
        content={"failure": None, "held": False, "audited": True, **stamp, **content},
        meta={"unit_key": unit, "model": "local-synthetic", **(meta or {})})


def codes(row):
    return [tuple(pair) for pair in row["codes"]]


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


@pytest.mark.parametrize("done, expected", [
    ((5, 10), ("progressing", "completions_only")), ((0, 0), ("stalled", "no_completions"))])
def test_jev_with_excluded_jobs_below_the_record_is_judged_by_its_completions(home, done, expected):
    # a recorded left still holds the out-of-scope jobs that were due then; the queue now leaves them out,
    # so a scoped queue below the record is not a measured fall: the window's completions decide
    scoped = {**CFG, "semantic": {**JEV_ON, "project_ids": [1]}}
    add(home, "semantic_drain_run", ago=50, content={"left": 40, "done": done[0]})
    add(home, "semantic_drain_run", ago=10, content={"left": 25, "done": done[1]})
    for _ in range(20):
        job(home, project_id=1)
    for _ in range(15):
        job(home, project_id=2)
    row = run(home, scoped)["jev"]
    assert (*verdict(row), row["completions"]) == (*expected, sum(done))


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
    ([], ("unknown", "no_sends")),
    (["not_sent"], ("unknown", "no_sends")),
    (["http_200", "http_200", "http_200", "timeout"], ("progressing", "sends_succeeding")),
    # sends that succeed but fail more often are degraded; sends with no 200 at all are stalled
    (["http_200", "http_529", "timeout"], ("degraded", "sends_failing")),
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


@pytest.mark.parametrize("records, expected_codes", [
    # a child that found nothing due: nothing records what is left to send, so it is not idle
    ([context_pass("cloud", "complete", NOTHING_DUE)], [(NOTHING_DUE, 1)]),
    # a unit the daily cap kept from the cloud after its claim is held back, not stuck
    ([context_pass("cloud", "deferred", "patient_context_cloud_deferred", unit="A", cloud_refusal="daily_cap"),
      context_pass("cloud", "deferred", "patient_context_waiting")],
     [("daily_cap", 1), ("patient_context_waiting", 1)]),
    # no child reported: a stopped child and a quiet one look alike
    ([], []),
    # a local lane's passes say nothing about the cloud
    ([context_pass("local", "complete", NOTHING_DUE)], []),
])
def test_a_sending_cloud_with_nothing_sent_is_unknown_with_the_child_codes(home, records, expected_codes):
    log(home, *((10 - i, r) for i, r in enumerate(records)))
    result = report(home, {**CFG, "cloud_llm": CLOUD_ON})
    row = result["pipelines"]["cloud_llm"]
    assert (*verdict(row), codes(row)) == ("unknown", "no_sends", expected_codes)
    assert result["overall"] != "ok"


def test_a_child_that_writes_without_sending_is_not_stalled(home):
    # a lane C audit is done without a send; the cloud reports what it cannot know, the context progresses
    log(home, (10, context_pass("cloud", "progressed", unit="C", done=1)))
    output(home, ago=10, meta={"provider": "anthropic"})
    add(home, "cloud_usage_result", ago=12, meta={"http_class": "not_sent"})
    pipelines = run(home, {**CFG, "cloud_llm": CLOUD_ON})
    assert (*verdict(pipelines["cloud_llm"]), codes(pipelines["cloud_llm"])) == \
        ("unknown", "no_sends", [("not_sent", 1)])
    assert verdict(pipelines["patient_context"]) == ("progressing", "outputs_written")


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
def test_the_production_shape_progresses_locally_with_the_cloud_disabled(home, provider, cloud):
    # until the cloud resumes: mode off (or no mode and no key), a payment stop latched, the local lanes
    # extracting and writing patient context, Jev with an empty queue
    provider.clear()
    add(home, "cloud_circuit", ago=5, content=PAYMENT_STOP)
    log(home, (50, lane(120)), (10, lane(90)), (30, context_pass("local", "progressed", unit="A", done=1)),
        (5, context_pass("local", "complete", NOTHING_DUE)))
    add(home, "extract_llm", ago=20, model="local-synthetic")
    output(home, OVERVIEW, ago=30)
    result = report(home, {**CFG, "cloud_llm": cloud})
    assert {name: verdict(row) for name, row in result["pipelines"].items()} == {
        "cloud_llm": ("disabled", "cloud_off"), "local_llm": ("progressing", "remaining_decreased"),
        "jev": ("drained", "nothing_left"), "patient_context": ("progressing", "outputs_written")}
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


def test_a_resting_lane_with_nothing_due_is_unknown_with_its_codes(home):
    # a lane that found nothing due rests a minute and logs each resting pass with the same reason; nothing
    # records how much is left, so a quiet system is not proven drained
    log(home, *((50 - i, context_pass("local", "complete" if i % 2 == 0 else "deferred", NOTHING_DUE))
                for i in range(6)), (40, context_pass("local", "deferred")))
    result = report(home)
    row = result["pipelines"]["patient_context"]
    assert (*verdict(row), row["completions"], row["failures"], codes(row)) == \
        ("unknown", "remaining_not_counted", 0, 0, [(NOTHING_DUE, 6), ("deferred", 1)])
    assert result["overall"] == "unknown"


def test_patients_waiting_for_their_extraction_are_unknown_not_stalled(home):
    log(home, *((50 - 5 * i, context_pass("local", "deferred", "patient_context_waiting")) for i in range(10)))
    row = run(home)["patient_context"]
    assert (*verdict(row), codes(row)) == ("unknown", "remaining_not_counted", [("patient_context_waiting", 10)])


def test_a_failure_recovered_by_a_retry_is_progressing(home):
    log(home, (40, context_pass("local", "failed", "patient_context_length_stop", unit="B")),
        (30, context_pass("local", "progressed", unit="B")), (20, context_pass("local", "complete", NOTHING_DUE)))
    output(home, CHUNK, ago=30)
    output(home, ago=40, failure="patient_context_length_stop")  # the failed attempt's row is no output
    row = run(home)["patient_context"]
    assert (*verdict(row), row["completions"], row["failures"]) == ("progressing", "outputs_written", 1, 1)


def test_outputs_with_more_failures_than_outputs_are_degraded(home):
    # four sources fail six times each; each attempt replaces the source's row, so only the last one is kept
    log(home, *((50 - i, context_pass("local", "failed", "patient_context_length_stop", unit="B")) for i in range(24)),
        (20, context_pass("local", "progressed", unit="A", done=1)))
    for source in range(4):
        add(home, SCAN, ago=27 + source, project_id=1, meta={"source_key": f"s{source}"},
            content={"failure": "patient_context_length_stop", "failure_at": NOW - (27 + source) * MIN})
    output(home, OVERVIEW, ago=20)
    result = report(home)
    row = result["pipelines"]["patient_context"]
    assert (*verdict(row), row["completions"], row["failures"]) == ("degraded", "outputs_failing", 1, 24)
    assert result["overall"] == "degraded"
    assert "総合: 失敗の多い処理があります" in "\n".join(pipeline_doctor._lines(result))


def test_failed_overviews_are_counted_from_the_log(home):
    # lane A keeps a failure only in the patient's progress row: ten failed overviews, three scanned units
    log(home, *((55 - 5 * i, context_pass("local", "failed", "ValueError", unit="A")) for i in range(10)),
        *((ago, context_pass("local", "progressed", unit="B", done=1)) for ago in (40, 30, 20)),
        (2, context_pass("local", "deferred", NOTHING_DUE)))
    for i, ago in enumerate((40, 30, 20)):
        output(home, CHUNK, ago=ago, unit=f"u{i}")
    row = run(home)["patient_context"]
    assert (*verdict(row), row["completions"], row["failures"]) == ("degraded", "outputs_failing", 3, 10)


def test_every_retry_of_a_failing_source_counts(home):
    # four sources fail three times each in the hour; each retry replaces the source's row, the log keeps all
    log(home, *((ago - source, context_pass("local", "failed", "ValueError", unit="B"))
                for source in range(4) for ago in (58, 48, 28)),
        *((ago, context_pass("local", "progressed", unit="B", done=1)) for ago in (45, 35, 25, 15, 10)),
        (2, context_pass("local", "deferred", NOTHING_DUE)))
    for source in range(4):
        add(home, SCAN, ago=28 - source, project_id=1, meta={"source_key": f"s{source}"},
            content={"failure": "ValueError", "failure_at": NOW - (28 - source) * MIN, "attempts": 3})
    for i, ago in enumerate((45, 35, 25, 15, 10)):
        output(home, CHUNK, ago=ago, unit=f"u{i}")
    row = run(home)["patient_context"]
    assert (*verdict(row), row["completions"], row["failures"]) == ("degraded", "outputs_failing", 5, 12)


def test_resting_deferrals_do_not_outweigh_written_outputs(home):
    log(home, *((50 - i, context_pass("local", "progressed", unit="A")) for i in range(3)),
        *((40 - i, context_pass("local", "deferred", "patient_context_waiting")) for i in range(5)))
    for ago in (50, 49, 48):
        output(home, OVERVIEW, ago=ago)
    row = run(home)["patient_context"]
    assert (*verdict(row), row["completions"]) == ("progressing", "outputs_written", 3)


@pytest.mark.parametrize("records", [
    # a completed pass that names the lane of its unit, its output saved before the window
    [context_pass("local", "complete", unit="A", done=1)],
    # a unit the daily cap kept from the cloud after its claim
    [context_pass("local", "deferred", "patient_context_cloud_deferred", unit="B", cloud_refusal="daily_cap")],
    # a summary waiting for its quality check writes no output on every pass
    [context_pass("local", "deferred", "summary_quality_pending", unit="A") for _ in range(10)],
    [context_pass("local", "failed", "patient_context_length_stop", unit="B")],
    [context_pass("local", "deferred", "patient_context_other_role")],
])
def test_patient_context_without_outputs_from_a_live_worker_is_unknown(home, records):
    log(home, *((40 - i, r) for i, r in enumerate(records)))
    assert verdict(run(home)["patient_context"]) == ("unknown", "remaining_not_counted")


@pytest.mark.parametrize("last_pass_min, window, expected", [
    # a worker that passed within SILENT_S is alive, whatever the window
    (30, 5, ("unknown", "remaining_not_counted")),
    (58, 60, ("unknown", "remaining_not_counted")),
    # a claim that hung after the last pass: silent past SILENT_S is stalled
    (85, 60, ("stalled", "no_activity")),
    (None, 60, ("stalled", "no_activity")),
])
def test_patient_context_without_outputs_is_stalled_only_when_every_worker_went_silent(
        home, last_pass_min, window, expected):
    if last_pass_min is not None:
        log(home, (last_pass_min, context_pass("local", "complete", NOTHING_DUE)))
    row = pipeline_doctor.diagnose(home, window, CFG, now=NOW)["pipelines"]["patient_context"]
    assert verdict(row) == expected


def test_a_silence_the_log_does_not_reach_back_over_is_unknown(home):
    # rotated 60 minutes ago: the window is covered, SILENT_S is not
    (home / "data" / "mcs.log").write_text(json.dumps({"event": "synthetic", "ts": NOW - 60 * MIN}) + "\n")
    row = pipeline_doctor.diagnose(home, 30, CFG, now=NOW)["pipelines"]["patient_context"]
    assert verdict(row) == ("unknown", "log_window_truncated")


def test_failed_or_held_rows_are_not_outputs(home):
    log(home, (10, context_pass("local", "failed", "patient_context_length_stop", unit="C")))
    output(home, ago=10, failure="patient_context_length_stop")
    output(home, ago=9, held=True)
    output(home, ago=8, audited=False, quality_state="held")
    output(home, ago=90)  # before the window
    row = run(home)["patient_context"]
    assert (*verdict(row), row["completions"], row["failures"]) == ("unknown", "remaining_not_counted", 0, 1)


def test_a_retried_exception_is_no_failure_and_shows_as_a_code(home):
    # a database locked for three minutes: the child retries its pass every 5 seconds, each ending in an
    # exception that saved nothing (cloud_backlog_codes._context_retry_delay), in a healthy hour
    log(home, *((50 - 10 * i, context_pass("cloud", "progressed", unit="A", done=1)) for i in range(5)),
        *((30 - i / 12, context_pass("cloud", "error", "OperationalError")) for i in range(36)),
        (5, context_pass("cloud", "deferred", NOTHING_DUE)))
    for i in range(5):
        output(home, OVERVIEW, ago=50 - 10 * i)
    result = report(home, {**CFG, "cloud_llm": CLOUD_ON})
    row = result["pipelines"]["patient_context"]
    assert (*verdict(row), row["completions"], row["failures"], codes(row)) == \
        ("progressing", "outputs_written", 5, 0, [("error", 36), (NOTHING_DUE, 1)])


def test_a_failure_kept_by_a_later_hold_counts_once(home):
    # a lane C hold copies the failed row's failure and its time; only the failed pass counts, and a failed
    # pass before the window does not
    log(home, (90, context_pass("local", "failed", "patient_context_length_stop", unit="C")),
        (20, context_pass("local", "failed", "patient_context_length_stop", unit="C")),
        (10, context_pass("local", "deferred", "source_quality_held", unit="C")),
        (5, context_pass("local", "deferred", NOTHING_DUE)))
    output(home, ago=20, failure="patient_context_length_stop")
    add(home, SCAN, ago=10, project_id=1, content={"failure": "patient_context_length_stop", "failure_at": NOW - 20 * MIN,
                                                   "audited": False, "quality_state": "held"})
    add(home, SCAN, ago=10, project_id=2, content={"failure": "patient_context_length_stop", "failure_at": NOW - 90 * MIN,
                                                   "audited": False, "quality_state": "held"})
    row = run(home)["patient_context"]
    assert (row["completions"], row["failures"]) == (0, 1)


def test_outputs_saved_before_every_worker_went_silent_are_stalled(home):
    # a whole day's window: one output 1000 minutes ago, and no worker has logged a pass for 100 minutes
    (home / "data" / "mcs.log").write_text(json.dumps({"event": "synthetic", "ts": NOW - 1500 * MIN}) + "\n")
    log(home, (1000, context_pass("local", "progressed", unit="A", done=1)),
        (100, context_pass("local", "deferred", "patient_context_waiting")))
    output(home, OVERVIEW, ago=1000)
    row = pipeline_doctor.diagnose(home, 1440, CFG, now=NOW)["pipelines"]["patient_context"]
    assert (*verdict(row), row["completions"]) == ("stalled", "no_activity", 1)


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


@pytest.mark.parametrize("meta", [{"provider": "anthropic"}, {"route_provider": "anthropic", "local_fallback": True},
                                  {}])
def test_patient_context_counts_outputs_whichever_worker_wrote_them(home, meta):
    # a local lane that took over the cloud's patients, or serves every patient, writes rows that name
    # the cloud route; a child that failed does not outweigh them
    log(home, (40, context_pass("local", "progressed", unit="B")), (30, context_pass("cloud", "failed", unit="B")))
    output(home, CHUNK, ago=40, meta=meta)
    output(home, ago=30, failure="patient_context_length_stop")
    row = run(home, {**CFG, "cloud_llm": CLOUD_ON})["patient_context"]
    assert (*verdict(row), row["completions"], row["failures"]) == ("progressing", "outputs_written", 1, 1)


def test_patient_context_switched_off_is_disabled(home):
    off = {**CFG, "extract": {"patient_context": {"enabled": False}}}
    result = report(home, off)
    assert verdict(result["pipelines"]["patient_context"]) == ("disabled", "context_off")
    assert verdict(run(home, None)["patient_context"]) == ("unknown", "config_unreadable")  # never off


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
    output(home, OVERVIEW, ago=20)
    assert pipeline_doctor.main(["--json"]) == 0
    out = capsys.readouterr().out
    result = json.loads(out)
    assert result["overall"] == "ok"
    assert verdict(result["pipelines"]["cloud_llm"]) == ("disabled", "cloud_off")
    # a reason the log carries that is not a fixed code is reported as unclassified
    assert codes(result["pipelines"]["patient_context"]) == [(NOTHING_DUE, 1), ("unclassified", 1)]
    for secret in ("SYNTHETIC-PRIVATE", "424242", "synthetic"):
        assert secret not in out
    assert pipeline_doctor.main([]) == 0
    out = capsys.readouterr().out
    assert "ローカルLLM: 残りなし" in out and "クラウドLLM: 設定で停止中（cloud_off）" in out
    assert "作業しなかった回の理由 patient_context_nothing_due 1回・unclassified 1回" in out
    monkeypatch.setattr(pipeline_doctor.mcs_util, "config_read_state", lambda: ({}, "unreadable"))
    assert pipeline_doctor.main([]) == 1
    capsys.readouterr()
    with pytest.raises(SystemExit):
        pipeline_doctor.main(["--window-min", "100000"])

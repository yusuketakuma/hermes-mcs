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
    (tmp_path / "data" / "mcs.log").write_text("")
    return tmp_path


def add(home, kind, *, ago, content=None, meta=None, model=None, project_id=None):
    with closing(sqlite3.connect(home / "data" / "ledger.db")) as db, db:
        db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at) "
                   "VALUES(?,?,NULL,?,?,?,?)",
                   (kind, project_id, content if content is None or isinstance(content, str) else json.dumps(content),
                    model,
                    json.dumps(meta) if meta is not None else None, NOW - ago * MIN))


def job(home, kind="semantic", *, due=True, state="pending"):
    with closing(sqlite3.connect(home / "data" / "ledger.db")) as db, db:
        db.execute("INSERT INTO fetch_jobs(kind,project_id,message_id,state,next_try,created_at) "
                   "VALUES(?,1,(SELECT COALESCE(MAX(message_id),0)+1 FROM fetch_jobs),?,?,?)",
                   (kind, state, NOW - 60 if due else NOW + 3600, NOW - 3600))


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


def test_jev_switched_off_is_disabled(home):
    result = report(home, {"semantic": {"mode": "off"}})
    assert verdict(result["pipelines"]["jev"]) == ("disabled", "semantic_off")


@pytest.mark.parametrize("classes, expected", [
    ([], ("unknown", "no_activity")),
    (["not_sent"], ("unknown", "no_activity")),
    (["http_200", "http_200", "http_200", "timeout"], ("progressing", "sends_succeeding")),
    (["http_200", "http_529", "timeout"], ("stalled", "sends_failing")),
    (["http_429", "transport"], ("stalled", "no_completions")),
])
def test_cloud_is_judged_by_its_sends_in_the_window(home, classes, expected):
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


def test_cloud_switched_on_without_its_key_is_stalled(home, provider):
    provider.clear()
    assert verdict(run(home, {**CFG, "cloud_llm": CLOUD_ON})["cloud_llm"]) == ("stalled", "no_api_key")


@pytest.mark.parametrize("cloud", [{"mode": "off"}, {}])
def test_the_cloud_kept_off_on_purpose_is_disabled_and_the_overall_stays_ok(home, provider, cloud):
    # the production state until the cloud resumes: mode off (or no mode and no key), a payment stop latched
    provider.clear()
    add(home, "cloud_circuit", ago=5, content=PAYMENT_STOP)
    log(home, (50, lane(120)), (10, lane(90)), (5, {"patient_context": {"status": "complete"}}))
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


@pytest.mark.parametrize("statuses, expected", [
    ([], ("unknown", "no_activity")),
    (["progressed", "complete"], ("drained", "nothing_left")),
    (["deferred", "deferred"], ("stalled", "no_completions")),
    (["progressed", "deferred", "progressed", "failed"], ("progressing", "remaining_not_counted")),
    (["progressed", "failed", "error", "deferred"], ("stalled", "failures_not_fewer")),
    (["progressed", "failed"], ("stalled", "failures_not_fewer")),
])
@pytest.mark.parametrize("shape", ["cloud_child", "local_lane"])
def test_patient_context(home, statuses, expected, shape):
    def record(status):
        return ({"event": "patient_context_pass", "status": status} if shape == "cloud_child"
                else {"patient_context": {"status": status, "lane": "B"}})
    log(home, *((40 - i, record(s)) for i, s in enumerate(statuses)))
    row = run(home)["patient_context"]
    assert verdict(row) == expected
    assert (row["completions"], row["failures"]) == (
        statuses.count("progressed"), statuses.count("failed") + statuses.count("error"))


def test_a_query_stopped_by_the_deadline_is_unknown_never_zero(home):
    log(home, (50, lane(120)), (10, lane(90)))
    for _ in range(50):
        add(home, "cloud_usage_result", ago=10, meta={"http_class": "http_200"})
    ticks = iter([0.0, 0.0, 0.0])  # the deadline, the log's first line, the check before the first query

    def clock():
        return next(ticks, 100.0)  # then only SQLite's progress handler sees the deadline pass
    result = report(home, {**CFG, "cloud_llm": CLOUD_ON}, clock=clock, seconds=1, steps=1)
    assert result["overall"] == "unknown"
    for name in ("cloud_llm", "local_llm", "jev"):  # patient context reads only the log, read before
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
        (5, {"event": "patient_context_pass", "status": "complete", "reason": "SYNTHETIC-PRIVATE"}))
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

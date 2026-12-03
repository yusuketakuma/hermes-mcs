"""mcs doctor pipelines judges each pipeline by its remaining work in the window, read-only and bounded."""
import json
import sqlite3
from contextlib import closing

import pytest

import pipeline_doctor
from ledger import Ledger

NOW = 2_000_000.0
MIN = 60.0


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
                   (kind, project_id, json.dumps(content) if content is not None else None, model,
                    json.dumps(meta) if meta is not None else None, NOW - ago * MIN))


def log(home, *records):
    with open(home / "data" / "mcs.log", "a") as handle:
        for ago, record in records:
            handle.write(json.dumps({**record, "ts": NOW - ago * MIN}) + "\n")


def run(home, **kwargs):
    return pipeline_doctor.diagnose(home, 60, now=NOW, **kwargs)["pipelines"]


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


def test_an_aged_estimate_that_only_subtracts_own_completions_is_not_evidence(home):
    log(home, (50, lane(estimate=120, age=0)), (10, lane(estimate=100, age=2400)))
    assert run(home)["local_llm"]["verdict"] == "unknown"
    assert run(home)["local_llm"]["reason"] == "too_few_observations"


def test_jev_completions_without_a_falling_backlog_are_not_a_pass(home):
    add(home, "semantic_drain_run", ago=50, content={"left": 40, "done": 2})
    add(home, "semantic_drain_run", ago=40, content={"left": None, "done": 1})  # scoped drain: no count
    add(home, "semantic_drain_run", ago=10, content={"left": 44, "done": 3})
    row = run(home)["jev"]
    assert (row["verdict"], row["reason"], row["observations"], row["completions"]) == \
        ("stalled", "not_decreasing", 2, 6)


def test_jev_drained_and_open_circuit(home):
    add(home, "semantic_drain_run", ago=50, content={"left": 3, "done": 0})
    add(home, "semantic_drain_run", ago=10, content={"left": 0, "done": 3})
    assert run(home)["jev"]["verdict"] == "drained"
    add(home, "semantic_circuit", ago=1,
        content={"consecutive_failures": 3, "open_until": NOW + 600, "failure_class": "timeout"})
    assert (run(home)["jev"]["verdict"], run(home)["jev"]["reason"]) == ("stalled", "circuit_open")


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
    row = run(home)["cloud_llm"]
    assert (row["verdict"], row["reason"]) == expected


def test_cloud_with_a_latched_circuit_is_stalled(home):
    add(home, "cloud_usage_result", ago=10, meta={"http_class": "http_200"})
    add(home, "cloud_circuit", ago=5,
        content={"consecutive_failures": 1, "open_until": 1e30, "failure_class": "payment_required"})
    assert run(home)["cloud_llm"]["reason"] == "circuit_open"


@pytest.mark.parametrize("statuses, contexts, expected", [
    ([], 0, ("unknown", "no_activity")),
    (["progressed", "complete"], 1, ("drained", "nothing_left")),
    (["deferred", "deferred"], 0, ("stalled", "no_completions")),
    (["progressed", "deferred"], 2, ("unknown", "remaining_not_observable")),
])
def test_patient_context(home, statuses, contexts, expected):
    log(home, *((40 - i, {"event": "patient_context_pass", "status": s}) for i, s in enumerate(statuses)))
    for _ in range(contexts):
        add(home, "patient_context_v1", ago=20, project_id=424242)
    row = run(home)["patient_context"]
    assert (row["verdict"], row["reason"]) == expected


def test_a_query_stopped_by_the_deadline_is_unknown_never_zero(home):
    log(home, (50, lane(120)), (10, lane(90)))
    for _ in range(50):
        add(home, "cloud_usage_result", ago=10, meta={"http_class": "http_200"})
    ticks = iter([0.0, 0.0, 0.0])  # the deadline, the log's first line, the check before the first query

    def clock():
        return next(ticks, 100.0)  # then only SQLite's progress handler sees the deadline pass
    report = pipeline_doctor.diagnose(home, 60, now=NOW, clock=clock, seconds=1, steps=1)
    assert report["overall"] == "unknown"
    for row in report["pipelines"].values():
        assert (row["verdict"], row["reason"]) == ("unknown", "read_deadline")
        assert row["completions"] is None and row["remaining_last"] is None


def test_a_row_limit_is_unknown(home, monkeypatch):
    monkeypatch.setattr(pipeline_doctor, "ROW_LIMIT", 2)
    for _ in range(3):
        add(home, "cloud_usage_result", ago=10, meta={"http_class": "http_200"})
    assert run(home)["cloud_llm"]["reason"] == "read_limit"


def test_missing_sources_are_unknown(tmp_path):
    report = pipeline_doctor.diagnose(tmp_path, 60, now=NOW)
    assert report["overall"] == "unknown"
    assert {row["reason"] for row in report["pipelines"].values()} == {"read_failed"}


def test_cli_prints_counts_and_codes_only(home, monkeypatch, capsys):
    monkeypatch.setattr(pipeline_doctor.mcs_util, "HOME", str(home))
    monkeypatch.setattr(pipeline_doctor.time, "time", lambda: NOW)
    log(home, (50, lane(120)), (10, {**lane(0), "patient": "SYNTHETIC-PRIVATE"}),
        (5, {"event": "patient_context_pass", "status": "complete", "reason": "SYNTHETIC-PRIVATE"}))
    add(home, "extract_llm", ago=20, model="local-synthetic", project_id=424242)
    add(home, "semantic_drain_run", ago=30, content={"left": 0, "done": 1})
    add(home, "cloud_usage_result", ago=10, meta={"http_class": "http_200", "model": "claude-synthetic"},
        model="claude-synthetic")
    assert pipeline_doctor.main(["--json"]) == 0
    out = capsys.readouterr().out
    report = json.loads(out)
    assert report["overall"] == "ok"
    for secret in ("SYNTHETIC-PRIVATE", "424242", "synthetic"):
        assert secret not in out
    assert pipeline_doctor.main([]) == 0
    assert "ローカルLLM: 残りなし" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        pipeline_doctor.main(["--window-min", "100000"])

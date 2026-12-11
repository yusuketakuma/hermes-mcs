"""Current audit coverage excludes history, stale generations and orphan results."""
import json
import sqlite3
import time

import pytest

from inference_version import CURRENT_VERSION, VERSION_KEY
from ledger import Ledger
import semantic
import semantic_observe
from semantic_testkit import _cfg, _message, _audit_pair as _pair


@pytest.mark.parametrize("batch,counted", [(1, True), (2, False), (True, False),
                                           (1.0, False), (None, False), (0, False), ("1", False)])
def test_extract_metrics_do_not_count_shared_batch_measurements_per_artifact(batch, counted):
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE artifacts (artifact_id INTEGER, kind TEXT, meta TEXT)")
        integrity = {"calls": 1, "batch": batch, "timings": {
            "prompt_ms": 2.0, "predicted_ms": 3.0}, "usage": {"total_tokens": 10}}
        db.executemany("INSERT INTO artifacts VALUES (?, 'extract_llm', ?)",
                       [(i, json.dumps({"integrity": integrity})) for i in range(2)])
        observed = semantic_observe._extract_recent(db)
        assert observed["artifacts"] == 2
        expected = {"calls": 2, "prompt_ms": 4.0, "predicted_ms": 6.0, "tokens": 20}
        assert {key: observed[key] for key in expected} == (
            expected if counted else dict.fromkeys(expected))


def test_observation_and_status_share_current_denominator_not_history(tmp_path):
    db_path = str(tmp_path / "ledger.db")
    db = Ledger(db_path)
    cfg = _cfg(project_ids=[1])
    try:
        db.save_messages([_message(1), _message(2), _message(3),
                          _message(4, pid=2), _message(5), _message(99)])
        _pair(db, 1, cfg, "NEEDS_REVIEW")
        _pair(db, 1, cfg)
        _pair(db, 2, cfg, "PENDING")
        _pair(db, 3, cfg, "NEEDS_REVIEW")
        _pair(db, 5, cfg, "NEEDS_REVIEW")
        _pair(db, 99, cfg)
        with db.db:
            db.db.execute("DELETE FROM artifacts WHERE kind='semantic_summary' "
                          "AND message_id=3")
            db.db.execute("DELETE FROM messages WHERE message_id=99")
        changes = db.db.total_changes
        status = semantic.status_report(db, cfg)
        snapshot = semantic_observe.observe(db_path, cfg)
        assert status["current_quality"] == snapshot["current_quality"]
        assert status["history"] == snapshot["history"]
        assert status["audit_statuses_scope"] == snapshot["audit_statuses_scope"] == "history"
        assert sum(status["audit_statuses"].values()) == 6
        quality = status["current_quality"]
        assert quality["total_messages"] == 5 and quality["excluded_messages"] == 1
        assert (quality["denominator"], quality["complete"], quality["incomplete"]) == (4, 2, 2)
        assert quality["audit_statuses"] == {"PASS": 1, "NEEDS_REVIEW": 1}
        assert quality["completion_rate"] == 1 / 2 and quality["pass_rate"] == 1 / 4
        assert db.db.total_changes == changes
    finally:
        db.close()


@pytest.mark.parametrize("change", ["source", "policy", "publication",
                                    "revision", "summary_status"])
def test_changed_generation_or_inconsistent_pair_is_not_complete(tmp_path, change):
    db = Ledger(str(tmp_path / "ledger.db"))
    cfg = _cfg()
    try:
        db.save_messages([_message(1)])
        _pair(db, 1, cfg)
        assert semantic.status_report(db, cfg)["current_quality"]["complete"] == 1
        if change == "source":
            db.save_messages([_message(1, body="合成記録を訂正しました。")])
        elif change == "policy":
            cfg["semantic"]["calibration_version"] = "synthetic-revised"
        elif change == "publication":
            cfg["semantic"]["summary_mode"] = "assist"
        else:
            row = db.db.execute("SELECT artifact_id,meta,content FROM artifacts "
                                "WHERE kind='semantic_summary'").fetchone()
            if change == "revision":
                updated = json.loads(row["meta"])
                updated["target_revision"] = "obsolete"
                column = "meta"
            else:
                updated = json.loads(row["content"])
                updated["audit_status"] = "PENDING"
                column = "content"
            with db.db:
                db.db.execute(f"UPDATE artifacts SET {column}=? WHERE artifact_id=?",
                              (json.dumps(updated), row["artifact_id"]))
        report = semantic.status_report(db, cfg)
        assert report["audit_statuses"] == {"PASS": 1}
        assert report["current_quality"]["complete"] == 0
        assert report["current_quality"]["incomplete"] == 1
    finally:
        db.close()


def test_missing_or_disabled_config_is_not_reported_as_current_quality(tmp_path,
                                                                       monkeypatch):
    db_path = str(tmp_path / "ledger.db")
    db = Ledger(db_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("snapshot functions must not load host configuration")

    monkeypatch.setattr(semantic, "load_config", forbidden)
    try:
        db.save_messages([_message(1)])
        assert semantic.status_report(db)["current_quality"] == {
            "available": False, "reason": "config_not_supplied"}
        assert semantic_observe.observe(db_path)["current_quality"] == {
            "available": False, "reason": "config_not_supplied"}
        quality = semantic.status_report(db, _cfg("off"))["current_quality"]
        assert quality["available"] is False and quality["reason"] == "summary_disabled"
        assert quality["complete"] is None and quality["incomplete"] is None
        assert quality["completion_rate"] is None
        # U07-F06: an enabled supplied config is used as-is — bundling
        # the threads must not fall back to the host config file
        quality = semantic.status_report(db, _cfg())["current_quality"]
        assert quality["available"] is True
        assert quality["denominator"] == 1
        quality = semantic_observe.observe(db_path, _cfg())["current_quality"]
        assert quality["available"] is True
    finally:
        db.close()


def test_observation_excludes_partial_bodies_from_extract_backlog(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1, body="完全な合成本文"),
                          _message(2, body="部分的な合成本文")])
        with db.db:
            db.db.execute("UPDATE messages SET body_state='snippet' "
                          "WHERE message_id=2")

        snapshot = semantic_observe.observe(str(tmp_path / "ledger.db"))
        assert snapshot["extract_llm_left"] == 1
    finally:
        db.close()


def test_observation_extract_backlog_excludes_v4_current_messages(tmp_path):
    """A message with only a current v4 row is not pending for run_pending,
    so the observed backlog and its age must drain to empty too."""
    from semantic_projection import PROJECTION_VERSION
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1, body="合成のv4済み本文")])
        row = db.db.execute("SELECT project_id,content_hash FROM messages "
                            "WHERE message_id=1").fetchone()
        with db.db:
            db.db.execute(
                "INSERT INTO artifacts(kind,project_id,message_id,content,"
                "meta,created_at) VALUES('semantic_facts_v4',?,1,'{}',?,?)",
                (row["project_id"], json.dumps({
                    VERSION_KEY: CURRENT_VERSION, "hash": row["content_hash"], "engine_version": 4,
                    "extract_version": 4,
                    "projection_version": PROJECTION_VERSION}), time.time()))

        snapshot = semantic_observe.observe(str(tmp_path / "ledger.db"))
        assert snapshot["extract_llm_left"] == 0
        assert snapshot["queue_ages_s"]["extract_llm"] is None
    finally:
        db.close()


def test_observation_reports_invalid_usage_as_unknown(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        now = time.time()
        with db.db:
            db.db.execute(
                "INSERT INTO artifacts(kind,content,meta,created_at) "
                "VALUES('semantic_usage','{}','{broken',?)", (now,))
            db.db.execute(
                "INSERT INTO artifacts(kind,content,meta,created_at) "
                "VALUES('semantic_usage','{}',?,?)",
                (json.dumps({"jev_requests": 2}), now))

        snapshot = semantic_observe.observe(str(tmp_path / "ledger.db"))
        assert snapshot["jev_requests_today"] is None
        assert snapshot["jev_usage_error"] == "semantic_usage_invalid"
    finally:
        db.close()


def test_jev_effect_counts_requests_and_answers_in_window(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        now = time.time()
        db.save_messages([_message(mid) for mid in (1, 2, 3, 4)])
        with db.db:
            qc_job = db.db.execute(
                "INSERT INTO fetch_jobs(kind,project_id,message_id,state) "
                "VALUES('extract_qc',1,3,'done')").lastrowid
        rows = [
            (None, "semantic_usage", "{}", {"jev_requests": 1}, now),
            (None, "semantic_usage", "{}", {"jev_requests": 1, "job_id": qc_job}, now),
            (None, "semantic_usage", "{}", {"jev_requests": 1, "operation": "patient_source_quality"}, now),
            # outside the usage receipts' retention window, which may already be pruned
            (None, "semantic_usage", "{}", {"jev_requests": 5}, now - 10 * 86400),
            # a resumed assessment copies P01 into its completed row: counted once
            (1, "semantic_assess", {"verdicts": {"P01": {"noul": 0.9, "verdict": "MATCH"}}}, {}, now - 60),
            (1, "semantic_assess", {"verdicts": {"P01": {"noul": 0.9, "verdict": "MATCH"},
                                                 "P02": {"noul": 0.1, "verdict": "NO_MATCH"}}}, {}, now),
            (1, "semantic_assess", {"verdicts": {"detail": {"verdict": "MATCH"}}}, {"fact_id": 7}, now),
            (2, "semantic_assess", {"verdicts": {}}, {"skipped": "prefilter_no_signal"}, now),
            (3, "extract_qc", {"items": [{"verdict": "MATCH"}, {"verdict": "NO_MATCH"}],
                               "urgency": {"extracted": "routine", "jev": "high"}}, {}, now),
            (4, "extract_qc", "{broken", {}, now),
            (None, "patient_context_source_quality_fail_v1", "{}", {}, now),
        ]
        with db.db:
            for mid, kind, content, meta, ts in rows:
                db.db.execute(
                    "INSERT INTO artifacts(kind,message_id,content,meta,created_at) VALUES(?,?,?,?,?)",
                    (kind, mid, content if isinstance(content, str) else json.dumps(content),
                     json.dumps(meta), ts))

        effect = semantic_observe.observe(str(tmp_path / "ledger.db"), days=14)["jev_effect"]
        assert effect == {
            "window_days": 14,
            "requests_window_days": 7,
            "requests_by_operation": {"unknown": 1, "extract_qc": 1, "patient_source_quality": 1},
            "primary_verdicts": {"MATCH": 1, "NO_MATCH": 1},
            "extract_qc_items": {"MATCH": 1, "NO_MATCH": 1},
            "extract_qc_urgency": {"routine>high": 1},
            "patient_quality": {"patient_context_source_quality_fail_v1": 1},
        }
    finally:
        db.close()


def test_observation_skips_invalid_job_json(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        with db.db:
            db.db.execute(
                "INSERT INTO fetch_jobs(kind,project_id,message_id,payload,state) "
                "VALUES('semantic',1,1,'{broken','pending')")

        assert semantic_observe.observe(str(tmp_path / "ledger.db"))[
            "eligible_pending"] == 0
    finally:
        db.close()


def test_observation_marks_semantic_jobs_unread_without_result_consumer(tmp_path):
    db_path = str(tmp_path / "ledger.db")
    db = Ledger(db_path)
    cfg = _cfg("assist", summary_mode="off", loop_mode="off")
    try:
        db.job_add("semantic", 1, 1,
                   payload={"generation": "synthetic", "eligible": True})
        db.db.commit()
    finally:
        db.close()

    snapshot = semantic_observe.observe(db_path, cfg=cfg)
    assert snapshot["semantic_results_consumed"] is False
    assert snapshot["jobs"]["pending"] == 1
    assert snapshot["unread_semantic_pending"] == 1
    assert snapshot["runnable_semantic_pending"] == 0
    assert snapshot["eligible_pending"] == 1
    assert snapshot["runnable_eligible_pending"] == 0


def test_recent_drain_window_and_llm_p90(tmp_path):
    from stats_math import percentile
    db_path = str(tmp_path / "ledger.db")
    db = Ledger(db_path)
    try:
        def run(job_llm_s, age_days=0):
            metrics = [{"llm_s": v} for v in job_llm_s] if job_llm_s is not None else None
            rid = db.artifact_add("semantic_drain_run", json.dumps(
                {"v": 1, "done": len(job_llm_s or []), "job_metrics": metrics}))
            with db.db:
                db.db.execute("UPDATE artifacts SET created_at=? WHERE artifact_id=?",
                              (time.time() - age_days * 86400, rid))
        run([1.0, 3.0])
        run([2.0, 10.0], age_days=13)
        run([500.0], age_days=15)  # outside the 14-day window

        recent = semantic_observe.observe(db_path, days=14)["recent_drain"]
        assert recent["runs"] == 2 and recent["done"] == 4
        assert recent["llm_s"] == 16.0
        # pinned to the module's existing interpolating percentile helper
        # (linear interpolation: 3 + (10 - 3) * 0.7 = 7.9; ceil-rank would give 10)
        assert recent["llm_s_p90"] == percentile([1.0, 3.0, 2.0, 10.0], 0.90)
        assert abs(recent["llm_s_p90"] - 7.9) < 1e-9
        assert recent["jev_s"] is None and recent["post_s"] is None
        assert semantic_observe.observe(db_path, days=30)["recent_drain"]["runs"] == 3
        assert semantic_observe.observe(db_path, days=30)["recent_drain"]["llm_s"] == 516.0

        with db.db:
            db.db.execute("DELETE FROM artifacts")
        run(None)
        recent = semantic_observe.observe(db_path)["recent_drain"]
        assert recent["runs"] == 1 and recent["llm_s_p90"] is None
        assert recent["llm_s"] is None

        # mixed window: one run with metrics, one without, one with a
        # non-numeric llm_s -> both gate inputs unknown, never a subset p90
        run([1.0, 3.0])
        recent = semantic_observe.observe(db_path)["recent_drain"]
        assert recent["runs"] == 2 and recent["llm_s"] is None
        assert recent["llm_s_p90"] is None
        with db.db:
            db.db.execute("DELETE FROM artifacts")
        run([1.0, 3.0])
        db.artifact_add("semantic_drain_run", json.dumps(
            {"v": 1, "done": 1, "job_metrics": [{"llm_s": "9"}]}))
        recent = semantic_observe.observe(db_path)["recent_drain"]
        assert recent["runs"] == 2 and recent["llm_s"] is None
        assert recent["llm_s_p90"] is None
    finally:
        db.close()


@pytest.mark.parametrize("argv", [["--days"], ["--days", "2w"], ["--days", "0"]])
def test_main_rejects_bad_days_with_usage(monkeypatch, capsys, argv):
    """A bad --days is a usage error (exit 2), never a traceback or a
    silently empty window that reads as 'no drains'."""
    monkeypatch.setattr(semantic_observe.sys, "argv", ["semantic_observe.py"] + argv)
    assert semantic_observe.main() == 2
    assert "usage" in capsys.readouterr().err


def test_observer_components_share_a_read_view_during_writes(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.db"
    writer = sqlite3.connect(path)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE witness (value INTEGER)")
    writer.execute("INSERT INTO witness VALUES (1)")
    writer.commit()
    readers = []

    def components(c, cfg, days, *, now, checkpoint, payload_checkpoint, **_):
        readers.append(c)
        assert c.in_transaction
        before = c.execute("SELECT COUNT(*) FROM witness").fetchone()[0]
        writer.execute("INSERT INTO witness VALUES (2)")
        writer.commit()
        after = c.execute("SELECT COUNT(*) FROM witness").fetchone()[0]
        with pytest.raises(sqlite3.OperationalError):
            c.execute("DELETE FROM witness")
        return {"before": before, "after": after}

    monkeypatch.setattr(semantic_observe, "_observe", components)
    try:
        out = semantic_observe.observe(str(path))
        assert out["before"] == out["after"] == 1
        assert writer.execute("SELECT COUNT(*) FROM witness").fetchone()[0] == 2
        assert out["observation"]["consistency"] == "single_read_transaction"
        with pytest.raises(sqlite3.ProgrammingError):
            readers[0].execute("SELECT 1")
    finally:
        writer.close()


def test_observer_interrupts_expensive_sql_and_closes_connection(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.db"
    sqlite3.connect(path).close()
    ticks = iter(range(10000))
    monkeypatch.setattr(semantic_observe.time, "monotonic", lambda: next(ticks))
    readers = []

    def expensive(c, cfg, days, *, now, checkpoint, payload_checkpoint, **_):
        readers.append(c)
        c.execute("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL "
                  "SELECT x+1 FROM n WHERE x<100000000) SELECT SUM(x) FROM n").fetchone()
        pytest.fail("query was not interrupted")

    monkeypatch.setattr(semantic_observe, "_observe", expensive)
    out = semantic_observe.observe(str(path), budget_s=3)
    assert out["status"] == "unavailable"
    assert out["reason"] == "observation_deadline_exceeded"
    assert "jobs" not in out
    with pytest.raises(sqlite3.ProgrammingError):
        readers[0].execute("SELECT 1")


def test_missing_observation_database_is_not_created_or_exposed(tmp_path):
    path = tmp_path / "synthetic-private-location.db"
    out = semantic_observe.observe(str(path))
    assert out["status"] == "unavailable"
    assert not path.exists()
    assert str(tmp_path) not in json.dumps(out)


@pytest.mark.parametrize("failure", ["binding", "interface"])
def test_sqlite_error_without_errorcode_stays_unavailable_and_closes_reader(
        tmp_path, monkeypatch, failure):
    path = tmp_path / "synthetic.db"
    sqlite3.connect(path).close()
    readers = []

    def invalid(c, cfg, days, *, now, checkpoint, payload_checkpoint, **_):
        readers.append(c)
        if failure == "binding":
            c.execute("SELECT ?", ({"synthetic": "unsupported binding"},))
        raise sqlite3.InterfaceError("synthetic-private-error")

    monkeypatch.setattr(semantic_observe, "_observe", invalid)
    out = semantic_observe.observe(str(path))
    assert out["status"] == "unavailable"
    assert out["reason"] == "observation_database_unavailable"
    assert "jobs" not in out
    assert "private" not in json.dumps(out)
    with pytest.raises(sqlite3.ProgrammingError):
        readers[0].execute("SELECT 1")


def test_deadline_interrupts_python_metric_loop_before_all_items(tmp_path, monkeypatch):
    path = str(tmp_path / "synthetic.db")
    db = Ledger(path)
    try:
        db.artifact_add("semantic_drain_run", json.dumps({
            "done": 2000, "job_metrics": [{"llm_s": 1, "usage": {
                "input_tokens": 1, "output_tokens": 1,
                "unreported_requests": 0}}] * 2000}))
    finally:
        db.close()
    # rows stream into Python-side aggregation one at a time, and the
    # section's deadline is enforced both by the per-row checkpoint and by
    # the connection's progress handler: pin that a section timing out
    # mid-stream never returns a partial total — the section is reported
    # not obtained while the rest of the snapshot still returns
    monkeypatch.setattr(semantic_observe, "SECTION_CAP_RECENT_S", 0.0)
    out = semantic_observe.observe(path)
    drain = out["recent_drain"]
    assert drain["status"] == "unavailable"
    assert "llm_s" not in drain
    assert out["observation"]["status"] == "partial"
    assert "recent_drain" in out["observation"]["unavailable_components"]
    assert "jobs" in out
    # positive control: the same rows complete with exact totals under the cap
    monkeypatch.undo()
    done = semantic_observe.observe(path)
    assert done["recent_drain"]["llm_s"] == 2000
    assert done["recent_drain"]["usage_tokens"] == 4000


@pytest.mark.parametrize("size", [semantic_observe.OBSERVE_MAX_CELL + 1,
                                 semantic_observe.OBSERVE_MAX_CELL * 3])
def test_large_stored_json_is_rejected_before_python_parsing(tmp_path, size):
    """A stored cell past the per-row cap is rejected before Python parses
    it: streaming aggregation holds at most one row live, and the cap is
    what bounds that spike."""
    path = str(tmp_path / "synthetic.db")
    db = Ledger(path)
    try:
        db.artifact_add("semantic_drain_run", json.dumps({"padding": "x" * size}))
    finally:
        db.close()
    out = semantic_observe.observe(path)
    # the oversized row degrades only the section that reads it: the drain
    # aggregation reports not obtained, the rest of the snapshot survives,
    # and the oversized private content never leaks into the report
    assert out["recent_drain"]["status"] == "unavailable"
    assert out["recent_drain"]["reason"] == "observation_size_exceeded"
    assert out["observation"]["status"] == "partial"
    assert "jobs" in out
    assert "padding" not in json.dumps(out)


def test_aggregated_totals_stay_complete_beyond_any_row_volume(tmp_path, monkeypatch):
    """Regression for observation_size_exceeded on a busy ledger: the drain
    aggregation streams rows through the cursor and folds each one into the
    running totals in Python, so a window with far more metric entries than
    the item budget still returns exact complete totals — never a partial
    total and never the size error."""
    path = str(tmp_path / "synthetic.db")
    db = Ledger(path)
    try:
        db.artifact_add("semantic_drain_run", json.dumps({
            "done": 2000, "job_metrics": [{"llm_s": 1, "usage": {
                "input_tokens": 1, "output_tokens": 1,
                "unreported_requests": 0}}] * 2000}))
    finally:
        db.close()
    monkeypatch.setattr(semantic_observe, "OBSERVE_MAX_ITEMS", 50)
    out = semantic_observe.observe(path)
    assert out["recent_drain"]["llm_s"] == 2000
    assert out["recent_drain"]["llm_s_p90"] == 1
    assert out["recent_drain"]["usage_tokens"] == 4000


@pytest.mark.parametrize("argv", [["--json"], []])
def test_observation_failure_is_not_a_successful_empty_report(monkeypatch, capsys, argv):
    monkeypatch.setattr(semantic_observe.sys, "argv", ["semantic_observe.py", *argv])
    monkeypatch.setattr(semantic_observe, "observe", lambda **kw: {
        "status": "unavailable", "reason": "observation_database_unavailable"})
    assert semantic_observe.main() == 2
    assert "unavailable" in capsys.readouterr().out


@pytest.mark.parametrize("limit", ["deadline", "size"])
def test_quality_over_budget_keeps_other_components(tmp_path, monkeypatch, limit):
    path = str(tmp_path / "synthetic.db")
    db = Ledger(path)
    try:
        db.save_messages([_message(1), _message(2), _message(3)])
    finally:
        db.close()
    import semantic_metrics
    clock = [0]
    real = semantic_metrics.thread_bundle

    def exhausting(*a, **kw):
        if limit == "deadline":
            clock[0] = 100
        else:
            monkeypatch.setattr(semantic_observe, "OBSERVE_MAX_ITEMS", 0)
        return real(*a, **kw)

    monkeypatch.setattr(semantic_observe.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(semantic_metrics, "thread_bundle", exhausting)
    out = semantic_observe.observe(path, cfg=_cfg())
    reason = f"observation_{'deadline' if limit == 'deadline' else 'size'}_exceeded"
    assert out["current_quality"] == {"available": False, "reason": reason}
    assert out["extract_quality_observation"] == {"status": "unavailable", "reason": reason}
    assert out["observation"]["status"] == "partial"
    assert out["observation"]["unavailable_components"] == [
        "current_quality", "extract_quality_observation"]
    assert "status" not in out and "jobs" in out and "pipeline_progress" in out


@pytest.mark.parametrize("argv", [["--json"], []])
def test_partial_observation_exits_two_after_printing_parts(tmp_path, monkeypatch,
                                                           capsys, argv):
    path = str(tmp_path / "synthetic.db")
    Ledger(path).close()
    real = semantic_observe.observe
    monkeypatch.setattr(semantic_observe, "load_config", _cfg, raising=False)
    monkeypatch.setattr(semantic_observe.sys, "argv", ["semantic_observe.py", *argv])

    def partial(**kw):
        out = real(path, cfg=_cfg(), days=kw["days"])
        out["current_quality"] = {"available": False,
                                  "reason": "observation_size_exceeded"}
        out["observation"].update(status="partial",
                                  unavailable_components=["current_quality"])
        return out

    monkeypatch.setattr(semantic_observe, "observe", partial)
    assert semantic_observe.main() == 2
    printed = capsys.readouterr().out
    assert "observation_size_exceeded" in printed
    assert "jobs" in printed


def test_quality_finishing_past_the_deadline_is_not_complete(tmp_path, monkeypatch):
    path = str(tmp_path / "synthetic.db")
    db = Ledger(path)
    try:
        db.save_messages([_message(1)])
    finally:
        db.close()
    import semantic_metrics
    clock = [0]
    real = semantic_metrics.current_artifact
    looked_up = []

    def last_lookup(*a, **kw):
        result = real(*a, **kw)
        if a[1] == semantic_metrics.KIND_SUMMARY:
            clock[0] = 100     # the final summary lookup ends after the deadline
            looked_up.append(a[1])
        return result

    monkeypatch.setattr(semantic_observe.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(semantic_metrics, "current_artifact", last_lookup)
    out = semantic_observe.observe(path, cfg=_cfg())
    assert looked_up
    assert out["observation"]["status"] == "partial"
    assert out["current_quality"] == {"available": False,
                                      "reason": "observation_deadline_exceeded"}


def test_human_progress_explains_unavailable_eta_without_exposing_unknown_reason(tmp_path, monkeypatch, capsys):
    path = str(tmp_path / 'synthetic.db')
    Ledger(path).close()
    snapshot = semantic_observe.observe(path, cfg=_cfg())
    assert snapshot['pipeline_progress']['status'] == 'recorded'
    snapshot['pipeline_progress']['queues']['backfill']['estimate'] = {
        'status': 'unavailable', 'reason': 'insufficient_samples', 'seconds': None}
    snapshot['pipeline_progress']['queues']['arrival']['estimate'] = {
        'status': 'unavailable', 'reason': 'PRIVATE_DIAGNOSTIC_CANARY', 'seconds': None}
    monkeypatch.setattr(semantic_observe, 'observe', lambda **kw: snapshot)
    monkeypatch.setattr(semantic_observe.sys, 'argv', ['semantic_observe.py'])
    assert semantic_observe.main() == 0
    output = capsys.readouterr()
    assert '完了件数または観測時間が不足しています' in output.out
    assert 'insufficient_samples' in output.out
    assert 'PRIVATE_DIAGNOSTIC_CANARY' not in output.out + output.err
    assert '理由を確認できません' in output.out


def _quality_meta(version=11, **integrity):
    return {"extract_version": version, "integrity": {
        "calls": 1, "timings": {"prompt_ms": 10, "predicted_ms": 20},
        "usage": {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7},
        "validation": {"items_dropped": 0, "evidence_dropped": 0}, **integrity}}


def test_extract_quality_groups_by_generation_model_and_uses_latest_duplicate(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1), _message(2)])
        old = {"meds": [{"name": str(i)} for i in range(5)]}
        new = {"meds": [{"name": "新"}, {"name": "未", "unverified": True}]}
        db.artifact_add("extract_llm", json.dumps(old), project_id=1, message_id=1,
                        model="m1", meta=_quality_meta(11))
        db.artifact_add("extract_llm", json.dumps(new), project_id=1, message_id=1,
                        model="m1", meta=_quality_meta(11))
        db.artifact_add("extract_llm", json.dumps({"symptoms": [{"text": "咳"}]}),
                        project_id=1, message_id=2, model="m2", meta=_quality_meta(12))
        out = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())
        groups = {(g["extract_version"], g["model"]): g for g in out["groups"]}
        assert groups[(11, "m1")]["posts"] == 1
        assert groups[(11, "m1")]["categories"]["meds"]["total"] == 2
        assert groups[(11, "m1")]["categories"]["meds"]["unverified"] == 1
        assert groups[(12, "m2")]["categories"]["symptoms"]["total"] == 1
    finally:
        db.close()


def test_extract_quality_excludes_shared_batch_measurements_but_counts_content(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1), _message(2)])
        shared = _quality_meta(batch=2, timings={"prompt_ms": 100, "predicted_ms": 200},
                               usage={"input_tokens": 300, "output_tokens": 30, "total_tokens": 330})
        db.artifact_add("extract_llm", json.dumps({"meds": [{"name": "共有"}]}),
                        project_id=1, message_id=1, model="m", meta=shared)
        db.artifact_add("extract_llm", json.dumps({"meds": [{"name": "単独"}]}),
                        project_id=1, message_id=2, model="m", meta=_quality_meta())
        group = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())["groups"][0]
        assert group["posts"] == 2
        assert group["categories"]["meds"]["total"] == 2
        assert group["shared_batch_measurement_excluded"] == 1
        assert group["llm_timing_ms"] == {"count": 1, "median": 30, "p90": 30}
        assert group["calls"] == {"count": 1, "median": 1}
        assert group["usage_tokens"]["input"] == {"count": 1, "median": 3}
    finally:
        db.close()


def test_extract_quality_unverified_is_fail_closed_and_vitals_count_numeric_entries(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1)])
        meds = [{}, {"unverified": False}, {"unverified": True}, {"unverified": None},
                {"unverified": "false"}, {"unverified": 0}]
        content = {"meds": meds, "vitals": {"hr": 80, "sbp": 120, "note": "合成"},
                   "requests": [{}, {"unverified": True}],
                   "event_records": [{}, {"unverified": True}],
                   "allergies": [{}, {"unverified": True}]}
        db.artifact_add("extract_llm", json.dumps(content), project_id=1, message_id=1,
                        model="m", meta=_quality_meta())
        group = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())["groups"][0]
        assert group["categories"]["meds"] == {"total": 6, "unverified": 4,
                                               "unverified_share": 4 / 6}
        assert group["categories"]["vitals"]["total"] == 2
        assert group["categories"]["vitals"]["unverified"] is None
        assert group["categories"]["requests"]["unverified"] == 1
        assert group["categories"]["requests"]["unverified_share"] == 1 / 2
        assert group["categories"]["event_records"]["unverified"] == 1
        assert group["categories"]["event_records"]["unverified_share"] == 1 / 2
        assert group["categories"]["allergies"]["unverified"] is None
        assert group["categories"]["allergies"]["unverified_share"] is None
    finally:
        db.close()


def test_extract_quality_counts_drops_chunks_zero_time_and_missing_time_reasons(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(i) for i in range(1, 5)])
        base = {"meds": [], "_chunks_total": 2}
        valid = _quality_meta(timings={"prompt_ms": 0, "predicted_ms": 0},
                              validation={"items_dropped": 2, "evidence_dropped": 1})
        db.artifact_add("extract_llm", json.dumps(base), project_id=1, message_id=1, model="m", meta=valid)
        invalid = _quality_meta(validation={"items_dropped": True, "evidence_dropped": 0})
        invalid["integrity"].pop("timings")
        db.artifact_add("extract_llm", "{}", project_id=1, message_id=2, model="m", meta=invalid)
        reuse = _quality_meta(calls=0)
        reuse["integrity"].pop("timings")
        db.artifact_add("extract_llm", "{}", project_id=1, message_id=3, model="m", meta=reuse)
        cloud = _quality_meta()
        cloud["integrity"].pop("timings")
        cloud["provider_provenance"] = {"providers": ["openai"], "complete": True, "version": 1, "stage": "extract"}
        db.artifact_add("extract_llm", "{}", project_id=1, message_id=4, model="m", meta=cloud)
        group = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())["groups"][0]
        assert group["dropped"] == {"items": 2, "evidence": 1, "not_recorded": 1}
        assert group["llm_timing_ms"] == {"count": 1, "median": 0, "p90": 0}
        assert group["timing_missing"] == {"cloud": 1, "reuse": 1, "unknown": 1}
        assert group["chunked_posts"] == 1 and group["chunked_share"] == 1 / 4
    finally:
        db.close()


def test_extract_quality_input_tokens_include_anthropic_cache_input(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1)])
        meta = _quality_meta()
        meta["integrity"]["usage"].update({
            "input_tokens": 100, "cache_creation_input_tokens": 300,
            "cache_read_input_tokens": 600})
        db.artifact_add("extract_llm", "{}", project_id=1, message_id=1,
                        model="claude", meta=meta)
        group = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())["groups"][0]
        assert group["usage_tokens"]["input"] == {"count": 1, "median": 1000}
        assert group["usage_tokens"]["output"] == {"count": 1, "median": 4}
    finally:
        db.close()


def test_extract_quality_prompt_token_input_is_not_cache_adjusted_again(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1)])
        meta = _quality_meta()
        usage = meta["integrity"]["usage"]
        usage.pop("input_tokens")
        usage.pop("output_tokens")
        usage.update(prompt_tokens=50, completion_tokens=4,
                     cache_creation_input_tokens=300, cache_read_input_tokens=600)
        db.artifact_add("extract_llm", "{}", project_id=1, message_id=1,
                        model="m", meta=meta)
        group = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())["groups"][0]
        assert group["usage_tokens"]["input"] == {"count": 1, "median": 50}
    finally:
        db.close()


def test_extract_quality_prefiltered_posts_leave_the_chunked_denominator(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1), _message(2)])
        db.artifact_add("extract_llm", json.dumps({"_chunks_total": 2}),
                        project_id=1, message_id=1, model="m", meta=_quality_meta())
        prefilter = {"extract_version": 11, "prefilter": "no_signal",
                     "integrity": {"validation": {"items_dropped": 0, "evidence_dropped": 0}}}
        db.artifact_add("extract_llm", "{}", project_id=1, message_id=2,
                        model="m", meta=prefilter)
        group = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())["groups"][0]
        assert group["posts"] == 2
        assert group["prefiltered_posts"] == 1
        assert group["chunked_posts"] == 1
        assert group["chunked_denominator"] == 1
        assert group["chunked_share"] == 1
        assert group["llm_timing_ms"]["count"] == 1
        assert group["timing_missing"] == {"cloud": 0, "reuse": 0, "unknown": 0}
    finally:
        db.close()


def test_extract_quality_non_finite_timing_sum_is_missing_not_infinite(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1)])
        meta = _quality_meta(timings={"prompt_ms": 1e308, "predicted_ms": 1e308})
        db.artifact_add("extract_llm", "{}", project_id=1, message_id=1,
                        model="m", meta=meta)
        group = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())["groups"][0]
        assert group["llm_timing_ms"] == {"count": 0, "median": None, "p90": None}
        assert group["timing_missing"] == {"cloud": 0, "reuse": 0, "unknown": 1}
    finally:
        db.close()


def test_extract_quality_deadline_is_checked_after_aggregation(monkeypatch):
    monkeypatch.setattr(semantic_observe, "_extract_quality_observation",
                        lambda *args, **kwargs: {"status": "complete"})

    def expired():
        raise semantic_observe._ObservationLimit("observation_deadline_exceeded")

    out = semantic_observe._bounded_extract_quality(None, 14, time.time(), expired,
                                                    time.monotonic() + 30)
    assert out == {"status": "unavailable", "reason": "observation_deadline_exceeded"}


def test_extract_quality_20k_rows_complete_and_window_bounded(tmp_path):
    """20k synthetic rows finish deterministically; no seconds threshold is asserted."""
    db = Ledger(str(tmp_path / "ledger.db"))
    count = 20_000
    now = time.time()
    content = json.dumps({"urgency": "routine", "meds": [{"unverified": True}, {}],
                          "vitals": {"hr": 80}, "_chunks_total": 1})
    meta = json.dumps(_quality_meta(11))
    try:
        with db.db:
            db.db.execute("INSERT OR IGNORE INTO patients(project_id,patient_name) VALUES(1,'合成')")
            db.db.executemany(
                "INSERT INTO messages(message_id,project_id,posted_at_ts,sender_name,"
                "body_text,content_hash,body_state) VALUES(?,1,?,'n','合成','h','full')",
                [(mid, now) for mid in range(1, count + 2)])
            rows = [("extract_llm", 1, mid, content, "m", meta, now)
                    for mid in range(1, count + 1)]
            rows.append(("extract_llm", 1, count + 1, content, "m", meta,
                         now - 20 * 86400))
            db.db.executemany(
                "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at)"
                " VALUES(?,?,?,?,?,?,?)", rows)
        out = semantic_observe._extract_quality_observation(db.db, 14, now=now)
        assert out["status"] == "complete"
        assert len(out["groups"]) == 1
        group = out["groups"][0]
        assert group["posts"] == count
        assert group["categories"]["meds"]["total"] == count * 2
        assert group["categories"]["vitals"]["total"] == count
    finally:
        db.close()


def test_extract_quality_production_shape_scalars_and_string_items_do_not_fail(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1)])
        content = {"urgency": "routine", "active": True, "note": None, "score": 0.5,
                   "meds": ["合成", {"name": "薬", "unverified": True}]}
        db.artifact_add("extract_llm", json.dumps(content), project_id=1, message_id=1,
                        model="m", meta=_quality_meta())
        out = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())
        assert out["status"] == "complete"
        meds = out["groups"][0]["categories"]["meds"]
        assert meds["total"] == 2 and meds["unverified"] == 1
    finally:
        db.close()


def test_extract_quality_window_scan_is_indexed(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        rows = list(semantic_observe._extract_quality_rows(db.db, 0, lambda: None))
        assert rows == []
        plan = db.db.execute("EXPLAIN QUERY PLAN "
                             + semantic_observe._extract_quality_sql()[0], (0,)).fetchall()
        text = "\n".join(" ".join(str(cell) for cell in row) for row in plan)
        assert "SEARCH" in text and "idx_artifacts_kind_created" in text
        assert "SCAN a" not in text
    finally:
        db.close()


def test_extract_quality_bad_json_is_not_counted_and_does_not_fail(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1), _message(2)])
        db.artifact_add("extract_llm", "{broken", project_id=1, message_id=1,
                        model="m", meta=_quality_meta())
        with db.db:
            db.db.execute(
                "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at)"
                " VALUES('extract_llm',1,2,?,'m','{broken',?)",
                (json.dumps({"meds": [{"name": "合成"}]}), time.time()))
        out = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())
        assert out["groups"] == []

        with db.db:
            db.db.execute(
                "INSERT INTO artifacts(kind,project_id,message_id,content,model,meta,created_at)"
                " VALUES('extract_llm',1,2,?,'m',?,?)",
                ("\n\t" + json.dumps({"meds": [{"name": "合成"}]}),
                 "\r " + json.dumps(_quality_meta()), time.time()))
        out = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())
        assert len(out["groups"]) == 1 and out["groups"][0]["posts"] == 1
    finally:
        db.close()


def test_extract_quality_reads_local_token_keys_and_matches_item_unverified(tmp_path):
    from medication_queries import item_unverified
    db = Ledger(str(tmp_path / "ledger.db"))
    try:
        db.save_messages([_message(1)])
        meds = [{}, {"unverified": False}, {"unverified": True}, {"unverified": None},
                {"unverified": "false"}, {"unverified": 0}]
        meta = _quality_meta()
        usage = meta["integrity"]["usage"]
        usage.pop("input_tokens")
        usage.pop("output_tokens")
        usage.update(prompt_tokens=13, completion_tokens=21)
        db.artifact_add("extract_llm", json.dumps({"meds": meds}), project_id=1,
                        message_id=1, model="m", meta=meta)
        group = semantic_observe._extract_quality_observation(db.db, 14, now=time.time())["groups"][0]
        assert group["categories"]["meds"]["unverified"] == sum(item_unverified(item) for item in meds)
        assert group["usage_tokens"]["input"]["median"] == 13
        assert group["usage_tokens"]["output"]["median"] == 21
    finally:
        db.close()


@pytest.mark.parametrize("failure", ["size_limit", "sqlite_interrupted"])
def test_extract_quality_failure_leaves_other_observation_parts(tmp_path, monkeypatch, failure):
    path = str(tmp_path / "ledger.db")
    db = Ledger(path)
    try:
        db.save_messages([_message(1)])
    finally:
        db.close()

    clock = {"now": time.monotonic()}
    monkeypatch.setattr(semantic_observe.time, "monotonic", lambda: clock["now"])

    def fail(*args, **kwargs):
        clock["now"] += semantic_observe.OBSERVE_BUDGET_S + 1
        if failure == "size_limit":
            raise semantic_observe._ObservationLimit("observation_size_exceeded")
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(semantic_observe, "_extract_quality_observation", fail)
    out = semantic_observe.observe(path, cfg=_cfg())
    reason = ("observation_size_exceeded" if failure == "size_limit"
              else "observation_deadline_exceeded")
    assert out["extract_quality_observation"] == {"status": "unavailable", "reason": reason}
    assert out["observation"]["status"] == "partial"
    assert "extract_quality_observation" in out["observation"]["unavailable_components"]
    assert "jobs" in out and out["current_quality"]["available"] is True


def test_a_timed_out_section_is_reported_missing_not_partial(tmp_path, monkeypatch):
    """Section decomposition: when the extract count cannot finish inside
    its own cap, that section comes back explicitly not obtained — never a
    partial count — while the other sections still return."""
    db_path = str(tmp_path / "ledger.db")
    db = Ledger(db_path)
    cfg = _cfg(project_ids=[1])
    try:
        db.save_messages([_message(1), _message(2)])
        _pair(db, 1, cfg)
    finally:
        db.close()
    monkeypatch.setattr(semantic_observe, "SECTION_CAP_EXTRACT_LEFT_S", 0.0)
    snapshot = semantic_observe.observe(db_path, cfg)
    left = snapshot["extract_llm_left"]
    assert isinstance(left, dict) and left["status"] == "unavailable"
    assert "deadline" in (left["reason"] or "") or "interrupt" in (left["reason"] or "") or left["reason"]
    # the lightweight existence evidence rides along — a boolean, not a count
    assert left.get("backlog_present") in (True, False, None)
    # never a partial value: the integer count is absent in both shapes
    assert snapshot["legacy_extraction"]["predicate_pending"] is None
    # the other sections survived the degraded one
    assert snapshot["jobs"] is not None
    assert "extract_llm_left" in snapshot["observation"]["unavailable_components"]
    assert snapshot["observation"]["status"] == "partial"


def test_all_sections_present_when_everything_fits(tmp_path):
    """Baseline decomposition: nothing degraded — no unavailable markers,
    and the count key stays the bare integer consumers expect."""
    db_path = str(tmp_path / "ledger.db")
    db = Ledger(db_path)
    cfg = _cfg(project_ids=[1])
    try:
        db.save_messages([_message(1)])
        _pair(db, 1, cfg)
    finally:
        db.close()
    snapshot = semantic_observe.observe(db_path, cfg)
    assert snapshot["observation"]["status"] == "complete"
    assert isinstance(snapshot["extract_llm_left"], int)
    assert "_unavailable_sections" not in snapshot

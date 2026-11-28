"""Jev-only work drains in its own bounded pass: several jobs per resident
turn, ahead of the local-model turn, still stopped by the Jev daily cap and
backlog reserve; QC and semantic share the backlog window fairly. With
summary and loops off that work is QC alone: semantic jobs stay unrun.

Synthetic only: temp ledger, Jev/LLM stubs, no services."""
import contextlib
import json
import os
import time

import pytest

import extract_llm
import extract_llm_resident
import semantic_drain
import semantic_due_selection
import semantic_jev
import semantic_policy
import semantic_qc
import semantic_runtime
import writer_lock
from inference_version import CURRENT_VERSION, VERSION_KEY
from semantic_testkit import _FakeJev, _cfg, _ledger, _llm, _message, _patient

JEV_ONLY = {"summary_mode": "off", "loop_mode": "off"}


def _no_local_model(prompt, *args, **kwargs):
    raise AssertionError("a Jev-only job must not call the local model")


@pytest.fixture
def threads(tmp_path, monkeypatch):
    """Four synthetic patients, one pending semantic job each."""
    monkeypatch.setattr(semantic_due_selection, "_BACKLOG_TURN", {"since_qc": 0})
    monkeypatch.setattr(semantic_drain, "_BACKLOG_TURN", semantic_due_selection._BACKLOG_TURN)
    db = _ledger(tmp_path)
    for pid in range(1, 5):
        p = _patient(db, pid)
        p.messages = [_message(pid * 10, pid=pid)]
        db.save_patient(p, notify={"source": "unread"}, semantic=True)
    try:
        yield db
    finally:
        db.close()


def _pending(db):
    return db.db.execute("SELECT COUNT(*) FROM fetch_jobs WHERE kind=? AND state='pending'",
                         (semantic_drain.JOB_KIND,)).fetchone()[0]


def test_predicate_reads_the_resolved_semantic_config():
    scfg = semantic_policy.semantic_config(_cfg("shadow", **JEV_ONLY))[0]
    assert not semantic_policy.primary_verdicts_consumed(scfg)
    for stage in ("summary_mode", "loop_mode"):
        scfg = semantic_policy.semantic_config(_cfg("shadow", **{**JEV_ONLY, stage: "shadow"}))[0]
        assert semantic_policy.primary_verdicts_consumed(scfg)
    assert extract_llm_resident._jev_only_semantic(_cfg("shadow", **JEV_ONLY))
    assert not extract_llm_resident._jev_only_semantic(_cfg("shadow"))
    assert not extract_llm_resident._jev_only_semantic(_cfg("off", **JEV_ONLY))


def _qc_threads(threads, monkeypatch):
    """One pending QC job per synthetic post; the QC pass itself is stubbed."""
    for pid in range(1, 5):
        threads.job_add(semantic_drain.QC_JOB_KIND, pid, message_id=pid * 10,
                        payload={VERSION_KEY: CURRENT_VERSION})
    served = []

    def qc_pass(ledger, scfg, job, *a, **k):
        served.append(job["job_id"])
        ledger.db.execute("UPDATE fetch_jobs SET state='done' WHERE job_id=?", (job["job_id"],))
        ledger.db.commit()
        return "done"

    monkeypatch.setattr(semantic_drain.semantic_qc, "_process_qc_job", qc_pass)
    return served


def _qc_pending(db):
    return db.db.execute("SELECT COUNT(*) FROM fetch_jobs WHERE kind=? AND state='pending'",
                         (semantic_drain.QC_JOB_KIND,)).fetchone()[0]


def test_jev_only_due_set_drains_several_qc_jobs_in_one_pass(threads, monkeypatch):
    served = _qc_threads(threads, monkeypatch)
    out = semantic_drain.run_due(threads, _cfg("shadow", extract_qc="annotate", **JEV_ONLY), {"errors": []},
                                 time.monotonic() + 300, jev_client=_FakeJev(), llm_fn=_no_local_model,
                                 lane="backlog", max_jobs=extract_llm_resident._JEV_DRAIN_MAX_JOBS)
    assert len(served) == 4 and _qc_pending(threads) == 0
    # no feature reads the semantic jobs' results: they stay queued, unrun
    assert out["unread_semantic_pending"] == 4 and _pending(threads) == 4


@pytest.mark.parametrize("usage,stops", [(8, False), (9, True), (10, True)])
def test_daily_cap_and_backlog_reserve_stop_the_jev_only_drain(threads, monkeypatch, usage, stops):
    # budget 10 leaves the backlog lane 9 requests; the 10% reserve stays for realtime
    served = _qc_threads(threads, monkeypatch)
    monkeypatch.setattr(semantic_drain, "jev_usage_today", lambda ledger: usage)
    out = semantic_drain.run_due(threads, _cfg("shadow", budget=10, extract_qc="annotate", **JEV_ONLY),
                                 {"errors": []}, time.monotonic() + 300, jev_client=_FakeJev(),
                                 llm_fn=_no_local_model, lane="backlog", max_jobs=8)
    if stops:
        # nothing completes as a skipped check: the jobs wait for quota
        assert served == [] and out["budget_exhausted"] is True
        assert out["defer_reasons"] == {"backlog_reserved": 1}
        assert _qc_pending(threads) == 4
        rows = threads.db.execute("SELECT attempts FROM fetch_jobs WHERE kind=?",
                                  (semantic_drain.QC_JOB_KIND,)).fetchall()
        assert {r[0] for r in rows} == {0}
    else:
        assert served


def _background(monkeypatch, cfg):
    """_background_semantic with a stub lock and drain; returns the drain's kwargs."""
    seen = []
    fd = os.open(os.devnull, os.O_RDONLY)
    monkeypatch.setattr(extract_llm_resident, "load_config", lambda: cfg)
    monkeypatch.setattr(writer_lock, "wait_run_lock", lambda *a, **k: fd)
    monkeypatch.setattr(writer_lock, "code_stamp", lambda: 7)
    monkeypatch.setattr(semantic_drain, "run_due", lambda ledger, cfg, result, deadline, **k: seen.append(
        {**k, "budget": deadline - time.monotonic(),
         "start_window": None if k.get("start_by") is None else k["start_by"] - time.monotonic()})
        or {"done": 0})
    extract_llm_resident._background_semantic(object())
    return seen[0]


def test_background_pass_drains_jev_only_work_and_keeps_one_local_job(monkeypatch):
    drain = _background(monkeypatch, _cfg("shadow", **JEV_ONLY))
    assert drain["max_jobs"] == extract_llm_resident._JEV_DRAIN_MAX_JOBS > 1
    assert drain["lane"] == "backlog"
    job_budget = semantic_policy.semantic_config(_cfg("shadow"))[0]["job_budget_seconds"]
    # the cap closes only the start window; a started job keeps one job's room after it
    window = extract_llm_resident._JEV_DRAIN_BUDGET_S
    assert window - 5 < drain["start_window"] <= window
    assert drain["budget"] - drain["start_window"] == pytest.approx(job_budget + 30, abs=1)
    local = _background(monkeypatch, _cfg("shadow"))
    assert local["max_jobs"] == 1 and local["start_window"] is None
    assert local["budget"] <= job_budget + 30


def _resident_loop(monkeypatch, cfg, events, *, carry=False):
    monkeypatch.setattr(extract_llm_resident, "load_config", lambda: cfg)
    monkeypatch.setattr(extract_llm.sys, "argv",
                        ["extract_llm", "--all", "--semantic", "--stop-after", "600"])
    monkeypatch.setattr(extract_llm_resident, "Ledger",
                        lambda *a: type("DB", (), {"close": lambda self: None})())
    monkeypatch.setattr(extract_llm_resident.time, "sleep", lambda *a: None)
    monkeypatch.setattr(extract_llm_resident.cloud_backlog, "CloudBacklogPool",
                        lambda *a, **k: type("Pool", (), {"sync": lambda *a, **k: False,
                                                          "close": lambda self: None})())

    def run_pending(*a, **k):
        events.append("extract")
        if events.count("extract") > 3:
            raise KeyboardInterrupt("synthetic stop")
        return {"done": 1, "failed": 0, "left": 1, "selected": 1,
                **({"carry": ["synthetic-carry"]} if carry else {})}

    def background(*a):
        events.append("semantic")
        if events.count("semantic") > 1:
            raise KeyboardInterrupt("synthetic stop")
        return {"done": 0}

    def settle(led, carried, **kwargs):
        carried[:] = []
        return {"done": 0, "held_prior": 0, "deferred": 0}, 0, set()

    monkeypatch.setattr(extract_llm_resident, "run_pending", run_pending)
    monkeypatch.setattr(extract_llm_resident, "_background_semantic", background)
    monkeypatch.setattr(extract_llm_resident, "_settle_carry", settle)
    with pytest.raises(KeyboardInterrupt):
        extract_llm.main()


@pytest.mark.parametrize("carry", [False, True])
def test_resident_runs_the_jev_only_drain_ahead_of_extraction_and_carry(monkeypatch, carry):
    events = []
    _resident_loop(monkeypatch, _cfg("shadow", **JEV_ONLY), events, carry=carry)
    assert events == ["semantic", "extract", "semantic"]


@pytest.mark.parametrize("carry,expected", [
    (False, ["extract", "semantic", "extract", "semantic"]),
    # a carried extraction result still holds back local-model semantic work
    (True, ["extract", "extract", "extract", "extract"])])
def test_local_model_semantic_keeps_the_trailing_single_job_turn(monkeypatch, carry, expected):
    events = []
    _resident_loop(monkeypatch, _cfg("shadow"), events, carry=carry)
    assert events == expected


def _jobs(led, kind, count, start):
    for mid in range(start, start + count):
        led.job_add(kind, 1, message_id=mid, payload={VERSION_KEY: CURRENT_VERSION})


@pytest.mark.parametrize("since_qc,expected", [
    (0, "SSSQSSSQ"),
    (3, "QSSSQSSS")])
def test_backlog_window_gives_qc_a_bounded_fair_share(tmp_path, monkeypatch, since_qc, expected):
    monkeypatch.setattr(semantic_due_selection, "_BACKLOG_TURN", {"since_qc": since_qc})
    led = _ledger(tmp_path)
    try:
        led.ensure_patient(1)
        _jobs(led, semantic_drain.QC_JOB_KIND, 10, 100)
        _jobs(led, semantic_drain.JOB_KIND, 10, 200)
        due, *_ = semantic_drain._select_due(
            led, "backlog", (semantic_drain.JOB_KIND, semantic_drain.QC_JOB_KIND), True, 8)
        kinds = "".join("Q" if r["kind"] == semantic_drain.QC_JOB_KIND else "S" for r in due[:8])
        assert kinds == expected
        # each kind keeps its own oldest-first order
        for kind in (semantic_drain.JOB_KIND, semantic_drain.QC_JOB_KIND):
            ids = [r["job_id"] for r in due if r["kind"] == kind]
            assert ids == sorted(ids)
    finally:
        led.close()


def test_fair_share_leaves_spare_capacity_to_the_only_due_kind(monkeypatch):
    monkeypatch.setattr(semantic_due_selection, "_BACKLOG_TURN", {"since_qc": 0})
    assert semantic_due_selection._fair_backlog_order([], ["q1", "q2"]) == ["q1", "q2"]
    assert semantic_due_selection._fair_backlog_order(["s1", "s2"], []) == ["s1", "s2"]
    assert semantic_due_selection._fair_backlog_order(["s1", "s2", "s3", "s4", "s5"], ["q1"]) == \
        ["s1", "s2", "s3", "q1", "s4", "s5"]


def test_served_jobs_advance_the_fair_share(monkeypatch):
    turn = {"since_qc": 0}
    monkeypatch.setattr(semantic_due_selection, "_BACKLOG_TURN", turn)
    for _ in range(10):
        semantic_due_selection._note_backlog_turn(semantic_drain.JOB_KIND)
    assert turn["since_qc"] == semantic_due_selection._QC_FAIR_EVERY - 1   # bounded
    semantic_due_selection._note_backlog_turn(semantic_drain.QC_JOB_KIND)
    assert turn["since_qc"] == 0


class _CappedJev(_FakeJev):
    """Honors the per-pass request_cap the drain sets, as JevClient does."""
    request_cap = None

    def evaluate(self, state, questions, deadline):
        if self.request_cap is not None and self.requests_made >= self.request_cap:
            raise semantic_jev.JevError("budget_exceeded", "daily_cap", retryable=True)
        return super().evaluate(state, questions, deadline)


def _usage(monkeypatch, value):
    monkeypatch.setattr(semantic_drain, "jev_usage_today", lambda ledger: value)


def test_mid_job_daily_cap_leaves_the_qc_job_due_and_uncharged(tmp_path, monkeypatch):
    from extract_testkit import _hash, _v2_artifact
    db = _ledger(tmp_path)
    try:
        db.save_messages([_message(1)])
        content = {"meds": [{"name": f"合成薬M{i}", "action": "start", "subject": "patient"}
                            for i in range(3)], "urgency": "routine"}
        _v2_artifact(db, 1, _hash(db), content=content)
        cfg = _cfg("shadow", budget=10, max_questions_per_request=1, extract_qc="annotate", **JEV_ONLY)
        _usage(monkeypatch, 7)
        jev = _CappedJev()
        out = semantic_drain.run_due(db, cfg, {"errors": []}, time.monotonic() + 300,
                                     jev_client=jev, llm_fn=_no_local_model, lane="backlog", max_jobs=8)
        assert jev.requests_made == 2
        assert out["done"] == 0 and out["budget_exhausted"] is True
        job = db.db.execute("SELECT state,attempts FROM fetch_jobs WHERE kind=?",
                            (semantic_drain.QC_JOB_KIND,)).fetchone()
        assert tuple(job) == ("pending", 0)
        assert not db.db.execute("SELECT 1 FROM artifacts WHERE kind IN ('extract_qc','extract_qc_skipped')"
                                 ).fetchall()
    finally:
        db.close()


def test_a_long_job_budget_does_not_stretch_the_drain_or_block_its_jobs(threads, monkeypatch):
    cfg = _cfg("shadow", job_budget_seconds=1260, extract_qc="annotate", **JEV_ONLY)
    served = _qc_threads(threads, monkeypatch)
    run_due = semantic_drain.run_due
    drain = _background(monkeypatch, cfg)
    assert drain["start_window"] <= extract_llm_resident._JEV_DRAIN_BUDGET_S
    scfg = semantic_policy.semantic_config(cfg)[0]
    assert semantic_drain._backlog_commit_reserve(scfg) == 0.0
    out = run_due(threads, cfg, {"errors": []},
                  time.monotonic() + extract_llm_resident._JEV_DRAIN_BUDGET_S,
                  jev_client=_FakeJev(), llm_fn=_no_local_model, lane="backlog", max_jobs=8)
    assert len(served) == 4 and not out["floor_skipped"]


@pytest.mark.parametrize("reader", [False, True])
def test_local_breaker_stops_only_work_that_needs_the_local_model(threads, monkeypatch, reader):
    # Without a reader no semantic job runs at all and the breaker is not
    # consulted; with one, the open breaker stops the pass.
    monkeypatch.setattr(semantic_drain.llm_availability, "circuit_open_s", lambda db: 120)
    with threads.db:
        threads.db.execute("UPDATE fetch_jobs SET payload=json_set(payload,'$.eligible',1)")
    out = semantic_drain.run_due(threads, _cfg("shadow", **({} if reader else JEV_ONLY)), {"errors": []},
                                 time.monotonic() + 300, jev_client=_FakeJev(), llm_fn=_no_local_model,
                                 lane="realtime", max_jobs=4)
    assert out["done"] == 0 and _pending(threads) == 4
    assert ("circuit_open_s" in out) is reader
    assert ("unread_semantic_pending" in out) is not reader


def _clock(monkeypatch, start=1000.0):
    clock = [start]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    return clock


def _tick_holds_lock(monkeypatch, threads, hold_s, jev=None):
    """One drain whose first Jev answer meets a tick holding run.lock for hold_s."""
    clock = _clock(monkeypatch)
    windows = []

    @contextlib.contextmanager
    def tick_holds_lock(ledger, lock_fd, wait_s=None, deadline=None):
        try:
            yield
        finally:   # the retake follows the call's answer and its error alike
            if not windows:
                clock[0] += hold_s
            windows.append(deadline)
            if clock[0] >= deadline:   # the bounded retake ran out
                raise writer_lock.RunLockLost(held=False, updated=False)

    monkeypatch.setattr(writer_lock, "unlocked_transport", tick_holds_lock)
    fd = os.open(os.devnull, os.O_RDONLY)
    start_by = clock[0] + 10
    try:
        out = semantic_drain.run_due(threads, _cfg("shadow", summary_mode="shadow", loop_mode="off"),
                                     {"errors": []}, start_by + 45 + 30,
                                     jev_client=jev or _HookedJev(), llm_fn=_llm,
                                     lane="backlog", max_jobs=8, run_lock_fd=fd, start_by=start_by)
    finally:
        os.close(fd)
    # the retake keeps the caller's pass deadline; the job's own run deadline
    # bounds only its calls and its result check
    assert windows[0] == start_by + 45 + 30
    return out


def test_a_tick_holding_the_lock_past_the_start_window_defers_the_job(threads, monkeypatch):
    """The in-flight job retakes the lock after the start window closes;
    incomplete local work stays pending without charging an attempt."""
    jev = _HookedJev()
    out = _tick_holds_lock(monkeypatch, threads, 20, jev=jev)
    assert "run_lock_lost" not in out
    assert out["deferred"] == 1 and len(out["job_metrics"]) == 1, out
    assert jev.requests_made > 0 and _pending(threads) == 4
    rows = threads.db.execute("SELECT state,attempts FROM fetch_jobs WHERE kind=?",
                              (semantic_drain.JOB_KIND,)).fetchall()
    assert {tuple(r) for r in rows} == {("pending", 0)}


@pytest.mark.parametrize("error", [None, semantic_jev.JevError(
    "contract_error", "http_400", retryable=False, status=400)], ids=["answer", "http_400"])
def test_a_tick_holding_the_lock_past_the_job_deadline_still_settles_the_jev_outcome(threads, monkeypatch, error):
    """A response that arrived before the job deadline is not lost only because
    the run-lock retake finished late: the assessment outcome is written, while
    later deadline-bounded work still defers without spending a job attempt."""
    out = _tick_holds_lock(monkeypatch, threads, 50, jev=_HookedJev(error=error))
    rows = threads.db.execute("SELECT state,attempts FROM fetch_jobs WHERE kind=?",
                              (semantic_drain.JOB_KIND,)).fetchall()
    assessments = threads.db.execute("SELECT 1 FROM artifacts WHERE kind=?",
                                     (semantic_policy.KIND_ASSESS,)).fetchall()
    assert "run_lock_lost" not in out and assessments
    if error is None:
        assert out["done"] == out["failed"] == 0 and out["deferred"] == 1
        assert {tuple(r) for r in rows} == {("pending", 0)}
    else:
        assert out["failed"] == 1
        assert any(row["attempts"] == 1 for row in rows)


class _HookedJev(_FakeJev):
    """Runs the per-attempt hooks before each send, as JevClient does."""
    supports_attempt_hooks = True
    attempt_timeout = 20.0

    def evaluate(self, state, questions, deadline, before_attempt=None, after_result=None,
                 reserve_fn=None, transport=None):
        if before_attempt is not None:
            before_attempt()
        send = super().evaluate
        out = (transport(send, state, questions, deadline) if transport is not None
               else send(state, questions, deadline))
        if after_result is not None:
            after_result()
        return out


def _one_job(tmp_path):
    db = _ledger(tmp_path)
    p = _patient(db, 1)
    p.messages = [_message(10, pid=1)]
    db.save_patient(p, notify={"source": "unread"}, semantic=True)
    return db


def _job_row(db):
    return tuple(db.db.execute("SELECT state,attempts FROM fetch_jobs WHERE kind=?",
                               (semantic_drain.JOB_KIND,)).fetchone())


def test_a_first_request_refused_before_sending_charges_no_attempt(tmp_path, monkeypatch):
    clock = _clock(monkeypatch)
    db = _one_job(tmp_path)
    reserve = semantic_drain._reserve_long_defer

    def slow_reserve(*args, **kwargs):
        clock[0] += 12             # the job passed the floor, then lost time before its first send
        return reserve(*args, **kwargs)

    monkeypatch.setattr(semantic_drain, "_reserve_long_defer", slow_reserve)
    try:
        jev = _HookedJev()
        out = semantic_drain.run_due(db, _cfg("shadow", summary_mode="shadow", loop_mode="off"),
                                     {"errors": []}, clock[0] + 30, jev_client=jev,
                                     llm_fn=_llm, lane="backlog", max_jobs=8)
        assert jev.requests_made == 0 and out["done"] == 0
        assert [m["status"] for m in out["job_metrics"]] == ["deferred_short"]
        assert _job_row(db) == ("pending", 0)
    finally:
        db.close()


def test_a_start_window_closing_during_the_gates_leaves_the_job_unserved(tmp_path, monkeypatch):
    """The start window is checked again after the per-job gates: a job whose
    gates outlast it is not dispatched, its long-defer reservation is undone,
    and neither its attempts nor the fairness counters move."""
    clock = _clock(monkeypatch)
    db = _one_job(tmp_path)
    reserve = semantic_drain._reserve_long_defer
    start_by = clock[0] + 10

    def slow_reserve(*args, **kwargs):
        clock[0] = start_by + 1    # the gates ran past the start window
        return reserve(*args, **kwargs)

    def must_not_run(*args, **kwargs):
        raise AssertionError("a job past the start window must not be dispatched")

    accounted = []
    persist = semantic_drain._persist_drain_accounting

    def record(ledger, scfg, out, result, selected, *args, **kwargs):
        accounted.append(dict(selected))
        return persist(ledger, scfg, out, result, selected, *args, **kwargs)

    monkeypatch.setattr(semantic_drain, "_reserve_long_defer", slow_reserve)
    monkeypatch.setattr(semantic_drain, "_process_job", must_not_run)
    monkeypatch.setattr(semantic_drain, "_persist_drain_accounting", record)
    try:
        before = dict(semantic_drain._long_defers(db))
        jev = _HookedJev()
        out = semantic_drain.run_due(db, _cfg("shadow", summary_mode="shadow", loop_mode="off"),
                                     {"errors": []}, clock[0] + 300, jev_client=jev, llm_fn=_llm,
                                     lane="backlog",
                                     max_jobs=8, start_by=start_by)
        assert out["start_window_closed"] is True and out["done"] == 0
        assert jev.requests_made == 0 and not out["job_metrics"]
        assert _job_row(db) == ("pending", 0)
        assert dict(semantic_drain._long_defers(db)) == before
        assert accounted and not any(sum(c.values()) for c in accounted)
    finally:
        db.close()


def test_a_qc_larger_than_one_window_completes_over_several_days(tmp_path, monkeypatch):
    from extract_testkit import _hash, _v2_artifact
    from health_report import jev_block_reason
    db = _ledger(tmp_path)
    try:
        db.save_messages([_message(1)])
        db.artifact_add("semantic_assess", "{}", meta={"error_kind": "payment_required"})
        content = {"meds": [{"name": f"合成薬M{i}", "action": "start", "subject": "patient"}
                            for i in range(4)], "urgency": "routine"}
        _v2_artifact(db, 1, _hash(db), content=content)
        cfg = _cfg("shadow", budget=10, max_questions_per_request=1, extract_qc="annotate", **JEV_ONLY)
        _usage(monkeypatch, 7)      # two backlog requests per quota window
        asked = []
        for day in range(3):
            jev = _CappedJev()
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0")
            out = semantic_drain.run_due(db, cfg, {"errors": []}, time.monotonic() + 300,
                                         jev_client=jev, llm_fn=_no_local_model, lane="backlog", max_jobs=8)
            asked += [q for call in jev.calls for q in call]
            qc = db.db.execute("SELECT content FROM artifacts WHERE kind='extract_qc'").fetchone()
            if day < 2:
                assert qc is None and out["budget_exhausted"] is True
                assert jev_block_reason(db.db) == "payment_required"
                job = db.db.execute("SELECT state,attempts FROM fetch_jobs WHERE kind=?",
                                    (semantic_drain.QC_JOB_KIND,)).fetchone()
                assert tuple(job) == ("pending", 0)
        questions, _, _ = semantic_qc._qc_questions(content)
        # every question was asked exactly once across the three windows
        assert sorted(asked) == sorted(questions) and len(questions) == 5
        assert json.loads(qc[0])["coverage"]["checked"] == 5
        assert jev_block_reason(db.db) is None
        recovery, = db.artifacts(semantic_qc.KIND_JEV_HEALTH_RECOVERY)
        assert recovery["artifact_id"] > db.artifacts("extract_qc")[0]["artifact_id"]
        assert recovery["project_id"] is None and recovery["message_id"] is None
        assert set(json.loads(recovery["meta"])) == {"jev_requests"}
        assert json.loads(recovery["meta"])["jev_requests"] > 0
        semantic_qc._drop_stale_qc(db, 1, "edited-source-hash")
        db.artifact_add("extract_qc", "{}", project_id=1, message_id=1,
                        meta={"hash": "edited-source-hash", "qc": "done", "jev_requests": 0})
        assert jev_block_reason(db.db) is None
        assert not db.db.execute("SELECT 1 FROM artifacts WHERE kind=?", (semantic_qc.QC_WAIT_KIND,)).fetchall()
    finally:
        db.close()


@pytest.mark.parametrize("later_error", [False, True])
def test_replacing_the_only_legacy_qc_preserves_the_original_recovery_order(tmp_path, later_error):
    from extract_testkit import _hash, _v2_artifact
    from health_report import jev_block_reason

    with contextlib.closing(_ledger(tmp_path)) as db:
        db.save_messages([_message(1)])
        db.artifact_add("semantic_assess", "{}", meta={"error_kind": "payment_required"})
        recovery = db.artifact_add("extract_qc", '{"items":["synthetic"]}', 1, 1, "model",
                                   {"hash": _hash(db), "qc": "done", "jev_requests": 1})
        assert jev_block_reason(db.db) is None
        if later_error:
            db.artifact_add("semantic_assess", "{}", meta={"error_kind": "auth_error"})
        db.save_messages([_message(1, body="synthetic edit")])
        _v2_artifact(db, 1, _hash(db), content={"summary": "synthetic summary"})
        client = _FakeJev()
        cfg = _cfg("shadow", extract_qc="annotate", **JEV_ONLY)
        semantic_drain.run_due(db, cfg, {"errors": []}, time.monotonic() + 300,
                               jev_client=client, llm_fn=_no_local_model, lane="backlog")
        assert client.requests_made == 0
        assert [json.loads(row["meta"])["jev_requests"] for row in db.artifacts("extract_qc")] == [0]
        assert jev_block_reason(db.db) == ("auth_error" if later_error else None)
        marker, = db.artifacts(semantic_qc.KIND_JEV_HEALTH_RECOVERY)
        assert (marker["artifact_id"], marker["project_id"], marker["message_id"],
                marker["content"], marker["model"]) == (recovery, None, None, "{}", "")
        assert json.loads(marker["meta"]) == {"jev_requests": 1}


def test_qc_replacement_keeps_one_recovery_and_rolls_back_with_the_result(tmp_path):
    with contextlib.closing(_ledger(tmp_path)) as db:
        kind = semantic_qc.KIND_JEV_HEALTH_RECOVERY
        for mid, meta in enumerate([{"jev_requests": 1}, {"jev_requests": 2}, {}, {"jev_requests": 0}], 1):
            db.save_messages([_message(mid)])
            db.artifact_add("extract_qc", "{}", 1, mid, meta={"hash": "old", "qc": "done", **meta})
        for mid in (3, 4):
            with db.db:
                semantic_qc._drop_stale_qc(db, mid, "new")
        assert not db.artifacts(kind)
        with pytest.raises(RuntimeError, match="synthetic rollback"), db.db:
            semantic_qc._drop_stale_qc(db, 2, "new")
            raise RuntimeError("synthetic rollback")
        assert not db.artifacts(kind)
        assert [r["message_id"] for r in db.artifacts("extract_qc")] == [1, 2]
        latest = db.artifacts("extract_qc", message_id=2)[0]["artifact_id"]
        for mid in (2, 1):
            with db.db:
                semantic_qc._drop_stale_qc(db, mid, "new")
        assert [r["artifact_id"] for r in db.artifacts(kind)] == [latest]
        with pytest.raises(RuntimeError, match="synthetic rollback"), db.db:
            semantic_qc._drop_stale_qc(db, 2, "new", new_requests=1)
            raise RuntimeError("synthetic rollback")
        assert [r["artifact_id"] for r in db.artifacts(kind)] == [latest]


@pytest.mark.parametrize("sends", [False, True])
def test_realtime_consumer_needs_local_model_start_room(tmp_path, monkeypatch, sends):
    """A consumed semantic job cannot start with only 22 s left for its local stage."""
    clock = _clock(monkeypatch)
    db = _one_job(tmp_path)
    try:
        with db.db:
            db.db.execute("UPDATE fetch_jobs SET payload=json_set(payload,'$.eligible',1)")
        jev = _HookedJev() if sends else None
        out = semantic_drain.run_due(db, _cfg("shadow", budget=50 if sends else 0,
                                              summary_mode="shadow", loop_mode="off"),
                                     {"errors": []}, clock[0] + 22, jev_client=jev,
                                     llm_fn=_no_local_model, lane="realtime", max_jobs=4)
        assert out["done"] == 0 and out["floor_skipped"] == {"semantic": 1}
        assert (jev is None or jev.requests_made == 0) and _job_row(db) == ("pending", 0)
    finally:
        db.close()


def _qc_source(db, items=4):
    from extract_testkit import _hash, _v2_artifact
    db.save_messages([_message(1)])
    content = {"meds": [{"name": f"合成薬M{i}", "action": "start", "subject": "patient"}
                        for i in range(items - 1)], "urgency": "routine"}
    _v2_artifact(db, 1, _hash(db), content=content)


def _qc_state(db):
    job = db.db.execute("SELECT state,attempts FROM fetch_jobs WHERE kind=?",
                        (semantic_drain.QC_JOB_KIND,)).fetchone()
    kinds = {r[0] for r in db.db.execute(
        "SELECT kind FROM artifacts WHERE kind IN ('extract_qc','extract_qc_skipped',?)",
        (semantic_qc.QC_WAIT_KIND,))}
    return tuple(job), kinds


@pytest.mark.parametrize("usage,requests", [(9, 0), (7, 2)], ids=["at_reserve", "mid_job"])
def test_backlog_qc_waits_for_quota_with_local_model_stages_on(tmp_path, monkeypatch, usage, requests):
    """QC's whole result is Jev's whatever the semantic stages: in the backlog
    lane it waits for the next quota window instead of completing as skipped."""
    db = _ledger(tmp_path)
    try:
        _qc_source(db)
        cfg = _cfg("shadow", budget=10, max_questions_per_request=1, extract_qc="annotate")
        assert semantic_policy.primary_verdicts_consumed(semantic_policy.semantic_config(cfg)[0])
        _usage(monkeypatch, usage)
        jev = _CappedJev()
        out = semantic_drain.run_due(db, cfg, {"errors": []}, time.monotonic() + 300,
                                     jev_client=jev, llm_fn=_no_local_model, lane="backlog", max_jobs=8)
        assert jev.requests_made == requests and out["done"] == 0
        job, kinds = _qc_state(db)
        assert job == ("pending", 0)
        assert kinds == ({semantic_qc.QC_WAIT_KIND} if requests else set())
    finally:
        db.close()


def test_qc_answer_arriving_before_a_late_result_write_is_reused(tmp_path, monkeypatch):
    """A QC answer already received is kept when only the result write crosses the deadline."""
    db = _ledger(tmp_path)
    try:
        _qc_source(db)
        source = db.db.execute(
            "SELECT artifact_id,json_extract(meta,'$.hash') AS hash FROM artifacts "
            "WHERE kind='extract_llm' AND message_id=1").fetchone()
        db.job_add(semantic_drain.QC_JOB_KIND, 1, message_id=1,
                   payload={VERSION_KEY: CURRENT_VERSION,
                            "source_artifact_id": source["artifact_id"],
                            "hash": source["hash"],
                            "ver": extract_llm.EXTRACT_VERSION})
        clock = _clock(monkeypatch, start=time.monotonic())

        class LateAnswer(_FakeJev):
            def evaluate(self, state, questions, deadline):
                out = super().evaluate(state, questions, deadline)
                clock[0] += 50
                return out

        jev = LateAnswer()
        cfg = _cfg("shadow", budget=10, extract_qc="annotate", **JEV_ONLY)
        scfg = semantic_policy.semantic_config(cfg)[0]
        job = dict(db.db.execute("SELECT * FROM fetch_jobs WHERE kind=?",
                                 (semantic_drain.QC_JOB_KIND,)).fetchone())
        assert semantic_qc._process_qc_job(
            db, scfg, job, jev, clock[0] + 10, lane="backlog", diagnostics={}) == "done"
        assert jev.requests_made == 1
        assert db.db.execute("SELECT 1 FROM artifacts WHERE kind='extract_qc'").fetchone()
        job = db.db.execute("SELECT state,attempts FROM fetch_jobs WHERE kind=?",
                            (semantic_drain.QC_JOB_KIND,)).fetchone()
        assert tuple(job) == ("done", 0)
    finally:
        db.close()


def _jev_post(posts, after_first=None):
    """A synthetic Jev wire endpoint answering every question it is sent."""
    def post(body, _timeout):
        posts.append(sorted(body["questions"]))
        answers = {}
        for qid, question in body["questions"].items():
            if question["type"] == "choice":
                options = list(question["criteria"])
                answers[qid] = {"type": "choice", "choice": options[0], "confidence": 0.9,
                                "probabilities": {o: 1.0 / len(options) for o in options}}
            else:
                answers[qid] = {"type": "noul", "noul": 0.9}
        if after_first is not None and len(posts) == 1:
            after_first()
        return 200, {}, json.dumps({"model": body["model"], "answers": answers,
                                    "usage": {"input_tokens": 1, "output_tokens": 1}}).encode()
    return post


def _qc_wait_answers(db):
    rows = db.db.execute("SELECT content FROM artifacts WHERE kind=?",
                         (semantic_qc.QC_WAIT_KIND,)).fetchall()
    return [sorted(json.loads(row[0])["answers"]) for row in rows]


def test_a_deadline_stopping_the_next_qc_chunk_keeps_the_answer_already_received(tmp_path, monkeypatch):
    """One question per request: the first answer arrives, then the job deadline
    passes before the second send. That answer is kept, and the next pass asks
    only the three remaining questions — four sends in total."""
    db = _ledger(tmp_path)
    try:
        _qc_source(db)
        clock = _clock(monkeypatch, start=time.monotonic())
        cfg = _cfg("shadow", budget=50, max_questions_per_request=1, extract_qc="annotate", **JEV_ONLY)
        posts = []

        def late():
            clock[0] += 50   # answered; the run lock came back past the job deadline

        post = _jev_post(posts, after_first=late)
        out = semantic_drain.run_due(
            db, cfg, {"errors": []}, clock[0] + 300,
            jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
            llm_fn=_no_local_model, lane="backlog", max_jobs=8)
        assert len(posts) == 1 and out["done"] == 0
        assert _qc_wait_answers(db) == [posts[0]]
        job, kinds = _qc_state(db)
        assert job == ("pending", 0) and kinds == {semantic_qc.QC_WAIT_KIND}

        with db.db:
            db.db.execute("UPDATE fetch_jobs SET next_try=0")
        out = semantic_drain.run_due(
            db, cfg, {"errors": []}, clock[0] + 300,
            jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
            llm_fn=_no_local_model, lane="backlog", max_jobs=8)
        asked = [q for sent in posts for q in sent]
        assert len(posts) == len(set(asked)) == len(asked) == 4
        job, kinds = _qc_state(db)
        assert job[0] == "done" and kinds == {"extract_qc"}
        qc = json.loads(db.db.execute("SELECT content FROM artifacts WHERE kind='extract_qc'").fetchone()[0])
        assert qc["coverage"]["checked"] == 4
    finally:
        db.close()


def test_a_guard_refusing_the_next_qc_chunk_keeps_the_answer_already_received(tmp_path, monkeypatch):
    """The send guard (re-checked after a reservation that waited past the
    deadline) refuses the second question: the first answer is still kept and
    the next run asks only the remaining three."""
    db = _ledger(tmp_path)
    try:
        _qc_source(db)
        source = db.db.execute(
            "SELECT artifact_id,json_extract(meta,'$.hash') AS hash FROM artifacts "
            "WHERE kind='extract_llm' AND message_id=1").fetchone()
        db.job_add(semantic_drain.QC_JOB_KIND, 1, message_id=1,
                   payload={VERSION_KEY: CURRENT_VERSION,
                            "source_artifact_id": source["artifact_id"],
                            "hash": source["hash"],
                            "ver": extract_llm.EXTRACT_VERSION})
        clock = _clock(monkeypatch, start=time.monotonic())
        scfg = semantic_policy.semantic_config(
            _cfg("shadow", budget=50, max_questions_per_request=1, extract_qc="annotate", **JEV_ONLY))[0]
        posts, reservations = [], []

        def reserve(body, timeout):
            reservations.append(sorted(body["questions"]))
            if posts and len(reservations) == 2:
                clock[0] += 50   # the reservation waited past the deadline
            return None

        client = semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=_jev_post(posts))

        def run():
            job = dict(db.db.execute("SELECT * FROM fetch_jobs WHERE kind=?",
                                     (semantic_drain.QC_JOB_KIND,)).fetchone())
            return semantic_qc._process_qc_job(db, scfg, job, client, clock[0] + 10,
                                               reserve_fn=reserve, lane="backlog", diagnostics={})

        assert run() == "deferred"
        assert len(posts) == 1 and len(reservations) == 2
        assert _qc_wait_answers(db) == [posts[0]]
        assert run() == "done"
        asked = [q for sent in posts for q in sent]
        assert len(posts) == len(set(asked)) == len(asked) == 4
        job, kinds = _qc_state(db)
        assert job[0] == "done" and kinds == {"extract_qc"}
    finally:
        db.close()


def _primary_assessments(db):
    rows = db.db.execute("SELECT content,meta FROM artifacts WHERE kind=? ORDER BY artifact_id",
                         (semantic_policy.KIND_ASSESS,)).fetchall()
    return [(sorted(json.loads(row[0])["verdicts"]), json.loads(row[1])["technical_status"])
            for row in rows if json.loads(row[1]).get("fact_id") is None]


@pytest.mark.parametrize("stop", ["send_cutoff", "reservation_wait"])
def test_a_deadline_stopping_the_next_assessment_chunk_keeps_the_answer_already_received(
        tmp_path, monkeypatch, stop):
    """One proposition per request: the first answer arrives, then only the job's
    time stops the second send (the next 20 s attempt no longer fits the 45 s job,
    or its reservation waited past the deadline). That answer is kept on a pending
    assessment row and the next run asks only the other propositions."""
    clock = _clock(monkeypatch, start=time.monotonic())
    db = _one_job(tmp_path)
    try:
        cfg = _cfg("shadow", summary_mode="shadow", loop_mode="off", max_questions_per_request=1)
        propositions = set(semantic_jev.active_propositions(semantic_policy.semantic_config(cfg)[0]))
        posts, waited = [], []

        def answered():
            clock[0] += 30   # 30 s + a 20 s attempt overrun the 45 s job budget

        post = _jev_post(posts, after_first=answered if stop == "send_cutoff" else None)
        if stop == "reservation_wait":
            reserver = semantic_runtime.usage_reserver

            def slow_reserver(*args, **kwargs):
                reserve = reserver(*args, **kwargs)

                def waiting(body, timeout):
                    reservation = reserve(body, timeout)
                    if posts and not waited:
                        waited.append(True)
                        clock[0] += 50   # the write lock came back past the job deadline
                    return reservation
                return waiting

            monkeypatch.setattr(semantic_runtime, "usage_reserver", slow_reserver)

        def run():
            return semantic_drain.run_due(
                db, cfg, {"errors": []}, clock[0] + 300,
                jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
                llm_fn=_llm, lane="backlog", max_jobs=8)

        out = run()
        # a pass that kept an answer progressed: a send cutoff charges no attempt
        assert [m["status"] for m in out["job_metrics"]] == [
            "deferred_short" if stop == "send_cutoff" else "retry"]
        assert _job_row(db) == ("pending", 0 if stop == "send_cutoff" else 1)
        assert len(posts) == 1 and set(posts[0]) <= propositions
        assert _primary_assessments(db) == [(posts[0], "pending")]

        with db.db:
            db.db.execute("UPDATE fetch_jobs SET next_try=0")
        run()
        asked = [q for sent in posts for q in sent if q in propositions]
        assert sorted(asked) == sorted(propositions)   # the first one is not sent again
        assert _primary_assessments(db)[1] == (sorted(propositions), "complete")
    finally:
        db.close()


def _three_claim_llm(prompt):
    if "要約器" in prompt:
        return json.dumps({"claims": [{
            "section": "medication", "text": text,
            "claim_kind": "reported_fact", "fact_refs": [0],
            "status": "planned", "polarity": "affirmed"} for text in (
                "合成の用量変更の記載がある", "合成の変更は明日からとの記載がある",
                "合成の変更量は300mgとの記載がある")],
            "limitations": []}, ensure_ascii=False)
    return _llm(prompt)


def _claim_audits(db):
    rows = db.db.execute("SELECT content,meta FROM artifacts WHERE kind=? ORDER BY artifact_id",
                         (semantic_policy.KIND_AUDIT,)).fetchall()
    return [(json.loads(row[0])["status"], sorted(json.loads(row[1]).get("claim_audit") or {}),
             json.loads(row[0])["findings"]) for row in rows]


@pytest.mark.parametrize("elapsed, status", [(30, "deferred_short"), (50, "deferred")],
                         ids=["send_cutoff", "past_deadline"])
@pytest.mark.parametrize("first_choice", ["supports", "contradicts"])
def test_a_deadline_stopping_the_next_claim_audit_keeps_the_claims_already_answered(
        tmp_path, monkeypatch, first_choice, elapsed, status):
    """Real run_due and JevClient, one claim per request, three claims. In each
    run the first claim answer arrives at 30 s of the 45 s job (the next 20 s
    send no longer fits) or past the job deadline (a late run-lock retake). The
    received answer is stored on a PENDING audit (a negative one with its
    finding), the next run asks only the claims still unanswered, and no claim
    is ever sent twice. Past the deadline the client's own job budget refuses the
    next send (a resource wait, as before) and the pass promotes the PENDING
    result although the deadline has passed."""
    clock = _clock(monkeypatch, start=time.monotonic())
    db = _one_job(tmp_path)
    try:
        cfg = _cfg("shadow", summary_mode="shadow", loop_mode="off", max_questions_per_request=1)
        posts, first_claim = [], []
        answer = _jev_post(posts)

        def post(body, timeout):
            status, headers, raw = answer(body, timeout)
            claims = [q for q in body["questions"] if q.startswith("claim_")]
            if claims and not first_claim:
                first_claim.append(claims)
                clock[0] += elapsed
            if first_choice != "supports" and claims == ["claim_10_0"]:
                data = json.loads(raw)
                data["answers"]["claim_10_0"]["choice"] = first_choice
                raw = json.dumps(data).encode()
            return status, headers, raw

        def run():
            first_claim.clear()
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0")
            return semantic_drain.run_due(
                db, cfg, {"errors": []}, clock[0] + 300,
                jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
                llm_fn=_three_claim_llm, lane="backlog", max_jobs=8)

        def claims_sent():
            return [q for sent in posts for q in sent if q.startswith("claim_")]

        out = run()
        assert [m["status"] for m in out["job_metrics"]] == [status]
        assert claims_sent() == ["claim_10_0"]
        # Fails without the PENDING write on the first audit: nothing kept the
        # received answer (no semantic_audit row), and the next run re-sent it.
        # Past the deadline it also fails while the promote guard refuses for
        # the deadline alone and drops the pass's results.
        (audit_status, answered, findings), = _claim_audits(db)
        assert (audit_status, answered) == ("PENDING", ["claim_10_0"])
        assert ({"code": "claim_contradicts", "claim": "claim_10_0", "confidence": 0.9} in findings) \
            is (first_choice == "contradicts")

        run()
        assert claims_sent() == ["claim_10_0", "claim_10_1"]
        # Fails while claim_audit counts as a per-attempt field: the unchanged
        # findings deduplicated the write and claim_10_1 was lost.
        assert _claim_audits(db)[-1][:2] == ("PENDING", ["claim_10_0", "claim_10_1"])
        if first_choice != "supports":
            return

        out = run()
        assert claims_sent() == ["claim_10_0", "claim_10_1", "claim_10_2"], out
        audit_status, answered, _ = _claim_audits(db)[-1]
        # an evaluated, terminal audit (the synthetic summary's own code findings
        # make it NEEDS_REVIEW) over the answers of all three runs
        assert audit_status == "NEEDS_REVIEW" and answered == ["claim_10_0", "claim_10_1", "claim_10_2"]
        assert _job_row(db)[0] == "done"
    finally:
        db.close()


@pytest.mark.parametrize("tamper", [
    "json_set(meta,'$.claim_audit.claim_10_0.choice','supports')",
    "json_remove(meta,'$.claim_audit.claim_10_0')"], ids=["flipped", "removed"])
def test_a_recorded_claim_answer_disagreeing_with_its_hashed_finding_keeps_the_negative(
        tmp_path, monkeypatch, tamper):
    """Real run_due and JevClient, one claim per request, three claims. The
    first run stores claim_10_0's ``contradicts`` on a PENDING audit; then only
    its unhashed raw answer (meta.claim_audit) turns into ``supports`` or is
    gone, and Jev would now answer ``supports``. The hashed finding outranks
    the raw answer: the next run neither asks that claim again nor drops the
    negative from the new PENDING audit, whose answer is the one the finding
    implies."""
    clock = _clock(monkeypatch, start=time.monotonic())
    db = _one_job(tmp_path)
    try:
        cfg = _cfg("shadow", summary_mode="shadow", loop_mode="off", max_questions_per_request=1)
        posts, first_claim = [], []
        answer = _jev_post(posts)

        def post(body, timeout):
            status, headers, raw = answer(body, timeout)
            claims = [q for q in body["questions"] if q.startswith("claim_")]
            if claims and not first_claim:
                first_claim.append(claims)
                clock[0] += 30   # the next 20 s send no longer fits the 45 s job
            asked = [q for sent in posts for q in sent if q == "claim_10_0"]
            if claims == ["claim_10_0"] and len(asked) == 1:
                data = json.loads(raw)
                data["answers"]["claim_10_0"]["choice"] = "contradicts"
                raw = json.dumps(data).encode()
            return status, headers, raw

        def run():
            first_claim.clear()
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0")
            return semantic_drain.run_due(
                db, cfg, {"errors": []}, clock[0] + 300,
                jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
                llm_fn=_three_claim_llm, lane="backlog", max_jobs=8)

        negative = {"code": "claim_contradicts", "claim": "claim_10_0", "confidence": 0.9}
        run()
        (status, answered, findings), = _claim_audits(db)
        assert (status, answered) == ("PENDING", ["claim_10_0"]) and negative in findings
        with db.db:
            db.db.execute(f"UPDATE artifacts SET meta={tamper} WHERE kind=?", (semantic_policy.KIND_AUDIT,))

        run()
        assert [q for sent in posts for q in sent if q.startswith("claim_")] == ["claim_10_0", "claim_10_1"]
        row = db.db.execute("SELECT content,meta FROM artifacts WHERE kind=? ORDER BY artifact_id DESC LIMIT 1",
                            (semantic_policy.KIND_AUDIT,)).fetchone()
        content, meta = json.loads(row[0]), json.loads(row[1])
        # Fails while the raw answer was reused unchecked: the resumed audit
        # took ``supports`` and the new PENDING audit lost the known negative.
        assert content["status"] == "PENDING" and negative in content["findings"]
        assert meta["claim_audit"]["claim_10_0"] == {"choice": "contradicts", "confidence": 0.9}
    finally:
        db.close()


def _request_llm(prompt):
    if "要約器" in prompt:
        return _llm(prompt)
    return json.dumps({"facts": [{"statement": "確認依頼の記載がある",
        "kind": "explicit_request", "status": "not_stated", "polarity": "affirmed",
        "time_text": None, "quantity": None, "evidence_quote": "確認お願いします"}]})


def test_a_relation_reservation_waiting_past_the_deadline_keeps_the_audited_results(tmp_path, monkeypatch):
    """Real run_due and JevClient, two targets with loops on. Both summaries are
    audited (their claim answers received), then the relation pair's reservation
    waits past the job deadline, so its send is refused. The pass still commits
    the audited results and charges the attempt as before; the next run sends
    only the relation question, never a claim again."""
    clock = _clock(monkeypatch, start=time.monotonic())
    db = _ledger(tmp_path)
    try:
        p = _patient(db, 1)
        p.messages = [_message(10, pid=1, body="合成のカロナールの確認お願いします。")]
        p.messages[0].replies = [_message(11, pid=1, parent=10, body="合成の確認をしました。")]
        db.save_patient(p, notify={"source": "unread"}, semantic=True)
        posts, waited = [], []
        reserver = semantic_runtime.usage_reserver

        def slow_reserver(*args, **kwargs):
            reserve = reserver(*args, **kwargs)

            def waiting(body, timeout):
                reservation = reserve(body, timeout)
                if "relation" in body["questions"] and not waited:
                    waited.append(True)
                    clock[0] += 50   # the write lock came back past the job deadline
                return reservation
            return waiting

        monkeypatch.setattr(semantic_runtime, "usage_reserver", slow_reserver)
        cfg = _cfg("shadow", summary_mode="shadow", loop_mode="shadow", max_questions_per_request=1)

        def run():
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0")
            return semantic_drain.run_due(
                db, cfg, {"errors": []}, clock[0] + 300,
                jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1,
                                                  post_fn=_jev_post(posts)),
                llm_fn=_request_llm, lane="backlog", max_jobs=8)

        out = run()
        assert [m["status"] for m in out["job_metrics"]] == ["retry"]
        assert waited and not any("relation" in sent for sent in posts)
        # Fails while the loop pass's deadline stop propagated past the commit:
        # only the pre-repair PENDING rows survived, the final audits were lost.
        final = [status for status, _, _ in _claim_audits(db) if status != "PENDING"]
        assert final == ["NEEDS_REVIEW", "NEEDS_REVIEW"]
        sent = len(posts)
        out = run()
        assert posts[sent:] == [["relation"]] and _job_row(db)[0] == "done"
    finally:
        db.close()


def test_a_medication_detail_answer_arriving_past_the_stage_deadline_is_kept(tmp_path, monkeypatch):
    """Real run_due and JevClient, one detail question per request. The first
    medication detail answer arrives after the detail stage's deadline (42 s of
    the 45 s job): it is stored, the next send stops, and the next run never
    asks that dimension again."""
    clock = _clock(monkeypatch, start=time.monotonic())
    db = _one_job(tmp_path)
    try:
        cfg = _cfg("shadow", summary_mode="shadow", loop_mode="off", max_questions_per_request=1)
        posts, late = [], []
        answer = _jev_post(posts)

        def post(body, timeout):
            reply = answer(body, timeout)
            if set(body["questions"]) <= set(semantic_jev.MED_DETAIL_QUESTIONS) and not late:
                late.append(True)
                clock[0] += 42   # past the detail stage's deadline (job deadline - 5)
            return reply

        def run():
            late.clear()
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0")
            return semantic_drain.run_due(
                db, cfg, {"errors": []}, clock[0] + 300,
                jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
                llm_fn=_llm, lane="backlog", max_jobs=8)

        def details_sent():
            return [q for sent in posts for q in sent if q in semantic_jev.MED_DETAIL_QUESTIONS]

        run()
        first = details_sent()
        assert len(first) == 1
        stored = [json.loads(row[0])["dimension"] for row in db.db.execute(
            "SELECT meta FROM artifacts WHERE kind=? AND json_extract(meta,'$.dimension') IS NOT NULL",
            (semantic_policy.KIND_ASSESS,))]
        # Fails while the answer was dropped as medication_detail_deadline after it arrived.
        assert stored == first
        run()
        asked = details_sent()
        assert len(asked) == 2 and len(set(asked)) == 2   # the first dimension is not sent again
    finally:
        db.close()


def test_a_deadline_stopping_the_detail_re_ask_keeps_the_valid_dimensions(tmp_path, monkeypatch):
    """Real run_due and JevClient, every detail dimension in one request. The
    response answers one dimension malformed, at 30 s of the 45 s job, so its
    re-ask no longer fits. The valid dimensions are still stored (after the
    received-result guard), and the next run asks only the malformed one."""
    clock = _clock(monkeypatch, start=time.monotonic())
    db = _one_job(tmp_path)
    try:
        dimensions = set(semantic_jev.MED_DETAIL_QUESTIONS)
        cfg = _cfg("shadow", summary_mode="shadow", loop_mode="off",
                   max_questions_per_request=len(dimensions))
        posts, defective = [], []
        answer = _jev_post(posts)

        def post(body, timeout):
            status, headers, raw = answer(body, timeout)
            asked = sorted(body["questions"])
            if set(asked) == dimensions and not defective:
                defective.append(asked[1])
                data = json.loads(raw)
                data["answers"][asked[1]]["confidence"] = "malformed"
                raw = json.dumps(data).encode()
                clock[0] += 30   # 30 s + a 20 s re-ask overrun the 45 s job budget
            return status, headers, raw

        def run():
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0")
            return semantic_drain.run_due(
                db, cfg, {"errors": []}, clock[0] + 300,
                jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
                llm_fn=_llm, lane="backlog", max_jobs=8)

        def stored():
            return sorted(json.loads(row[0])["dimension"] for row in db.db.execute(
                "SELECT meta FROM artifacts WHERE kind=? AND json_extract(meta,'$.dimension') IS NOT NULL",
                (semantic_policy.KIND_ASSESS,)))

        out = run()
        assert [m["status"] for m in out["job_metrics"]] == ["deferred_short"], out["job_metrics"]
        assert len(defective) == 1
        # Fails while the request's valid dimensions lived only inside
        # evaluate_once_more: the re-ask's stop dropped them and none was stored.
        assert stored() == sorted(dimensions - set(defective))
        sent = len(posts)
        run()
        assert [sorted(q) for q in posts[sent:] if set(q) & dimensions] == [defective]
    finally:
        db.close()


def test_a_deadline_stopping_the_canonical_fact_audit_keeps_the_fact_verdicts(tmp_path, monkeypatch):
    """Canonical facts, real run_due and JevClient, one question per request.
    In each run the first fact-support answer arrives at 30 s of the 45 s job,
    so the next send no longer fits. The received verdicts are stored on an
    unevaluated audit row of the same document, and each next run asks only
    what is still unanswered (the other fact, then the coverage)."""
    from semantic_testkit import _PassJev, _llm_v2
    clock = _clock(monkeypatch, start=time.monotonic())
    db = _ledger(tmp_path)
    try:
        p = _patient(db, 1)
        p.messages = [_message(10, pid=1, body="アムロジピン5mgを継続します。")]
        db.save_patient(p, notify={"source": "unread"}, semantic=True)
        cfg = _cfg("enforce", loop_mode="off", fact_source="canonical",
                   fact_source_gate="g6-v1:test", max_questions_per_request=1)
        posts, answered = [], []
        judge = _PassJev()

        def post(body, timeout):
            target = body["state"]["target"]["id"]
            posts.append((target, sorted(body["questions"])))
            answers = judge.evaluate(body["state"], body["questions"], None)["answers"]
            if target == "facts" and not answered:
                answered.append(True)
                clock[0] += 30   # 30 s + a 20 s attempt overrun the 45 s job budget
            return 200, {}, json.dumps({"model": body["model"], "answers": answers,
                                        "usage": {"input_tokens": 1, "output_tokens": 1}}).encode()

        def run():
            answered.clear()
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0")
            return semantic_drain.run_due(
                db, cfg, {"errors": []}, clock[0] + 300,
                jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
                llm_fn=_llm_v2, lane="backlog", max_jobs=8)

        def fact_audits():
            return [json.loads(row[0]) for row in db.db.execute(
                "SELECT content FROM artifacts WHERE kind=? ORDER BY artifact_id",
                (semantic_policy.KIND_FACT_AUDIT,))]

        out = run()
        assert [m["status"] for m in out["job_metrics"]] == ["deferred_short"], out["job_metrics"]
        facts_asked = [q for target, q in posts if target == "facts"]
        assert len(facts_asked) == 1
        # Fails without the stopped audit's record: the stop dropped the verdict.
        audit, = fact_audits()
        assert audit["evaluated"] is False and sorted(audit["fact_verdicts"]) == facts_asked[0]
        for _ in range(3):   # each run asks one more fact, then the coverage
            if fact_audits()[-1]["evaluated"]:
                break
            run()
        asked = [qid for target, q in posts if target == "facts" for qid in q]
        assert len(asked) == len(set(asked)) >= 2   # no fact verdict is asked twice
        assert [q for target, q in posts if target == "source"] == [["source_fact_coverage"]]
        final = fact_audits()[-1]
        assert final["evaluated"] is True and sorted(final["fact_verdicts"]) == sorted(asked)
    finally:
        db.close()


def test_a_deadline_stopping_the_fact_re_ask_keeps_the_valid_half_of_the_chunk(tmp_path, monkeypatch):
    """Canonical facts, real run_due and JevClient, two facts per request. The
    first response answers one fact validly and the other malformed, at 30 s of
    the 45 s job, so the re-ask of the malformed one no longer fits. The valid
    verdict is stored on an unevaluated audit row of this document, and the
    next run asks only the unanswered fact (then the coverage)."""
    from semantic_testkit import _PassJev, _llm_v2
    clock = _clock(monkeypatch, start=time.monotonic())
    db = _ledger(tmp_path)
    try:
        p = _patient(db, 1)
        p.messages = [_message(10, pid=1, body="アムロジピン5mgを継続します。")]
        db.save_patient(p, notify={"source": "unread"}, semantic=True)
        cfg = _cfg("enforce", loop_mode="off", fact_source="canonical",
                   fact_source_gate="g6-v1:test", max_questions_per_request=2)
        posts, defective = [], []
        judge = _PassJev()

        def post(body, timeout):
            target = body["state"]["target"]["id"]
            asked = sorted(body["questions"])
            posts.append((target, asked))
            answers = judge.evaluate(body["state"], body["questions"], None)["answers"]
            if target == "facts" and len(asked) == 2 and not defective:
                defective.append(asked[1])
                answers[asked[1]]["confidence"] = "malformed"
                clock[0] += 30   # 30 s + a 20 s re-ask overrun the 45 s job budget
            return 200, {}, json.dumps({"model": body["model"], "answers": answers,
                                        "usage": {"input_tokens": 1, "output_tokens": 1}}).encode()

        def run():
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0")
            return semantic_drain.run_due(
                db, cfg, {"errors": []}, clock[0] + 300,
                jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
                llm_fn=_llm_v2, lane="backlog", max_jobs=8)

        def fact_audits():
            return [json.loads(row[0]) for row in db.db.execute(
                "SELECT content FROM artifacts WHERE kind=? ORDER BY artifact_id",
                (semantic_policy.KIND_FACT_AUDIT,))]

        out = run()
        assert [m["status"] for m in out["job_metrics"]] == ["deferred_short"], out["job_metrics"]
        (_, first), = [(t, q) for t, q in posts if t == "facts"]
        assert len(first) == 2 and defective == [first[1]]
        # Fails while the chunk's valid verdict lived only inside
        # evaluate_once_more: the re-ask's stop dropped it, no row was stored,
        # and the next run sent both facts again.
        audit, = fact_audits()
        assert audit["evaluated"] is False and sorted(audit["fact_verdicts"]) == [first[0]]
        run()
        assert [q for t, q in posts if t == "facts"][1:] == [[first[1]]]
        assert [q for t, q in posts if t == "source"] == [["source_fact_coverage"]]
        final = fact_audits()[-1]
        assert final["evaluated"] is True and sorted(final["fact_verdicts"]) == first
    finally:
        db.close()


def test_a_deadline_stopping_the_re_ask_keeps_the_valid_half_of_a_defective_answer(tmp_path, monkeypatch):
    """Two propositions per request. The first response answers one validly
    and one malformed; the re-ask of the malformed one no longer fits the job
    (30 s of 45 s). The valid answer is still kept on the pending assessment,
    and the next run never asks that proposition again."""
    clock = _clock(monkeypatch, start=time.monotonic())
    db = _one_job(tmp_path)
    try:
        cfg = _cfg("shadow", summary_mode="shadow", loop_mode="off", max_questions_per_request=2)
        propositions = set(semantic_jev.active_propositions(semantic_policy.semantic_config(cfg)[0]))
        posts = []
        answer = _jev_post(posts)

        def post(body, timeout):
            status, headers, raw = answer(body, timeout)
            asked = sorted(body["questions"])
            if len(posts) == 1 and set(asked) <= propositions and len(asked) == 2:
                data = json.loads(raw)
                data["answers"][asked[1]]["noul"] = "malformed"
                raw = json.dumps(data).encode()
                clock[0] += 30   # 30 s + a 20 s re-ask overrun the 45 s job budget
            return status, headers, raw

        def run():
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0")
            return semantic_drain.run_due(
                db, cfg, {"errors": []}, clock[0] + 300,
                jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
                llm_fn=_llm, lane="backlog", max_jobs=8)

        run()
        first = posts[0]
        assert len(posts) == 1 and len(first) == 2
        # Fails without collecting the valid answers inside the chunk: the
        # re-ask's stop dropped the valid half, and no pending row was written.
        assert _primary_assessments(db) == [([first[0]], "pending")]
        run()
        asked = [q for sent in posts for q in sent if q in propositions]
        assert asked.count(first[0]) == 1 and sorted(set(asked)) == sorted(propositions)
    finally:
        db.close()


def test_a_deadline_stopping_the_repair_reservation_keeps_the_received_audit(tmp_path, monkeypatch):
    """Real run_due and JevClient. The one claim's answer (not_supported) arrives
    past the job deadline, so the audit needs a repair whose reservation the
    deadline now refuses. The received audit is kept as a PENDING result with
    its negative finding and no repair spent; the next run reserves the repair
    from it without asking the original claim again."""
    from semantic_testkit import _PassJev
    clock = _clock(monkeypatch, start=time.monotonic())
    db = _one_job(tmp_path)
    try:
        cfg = _cfg("shadow", summary_mode="shadow", loop_mode="off", max_questions_per_request=1)
        posts, late = [], []
        judge = _PassJev()

        def post(body, timeout):
            posts.append(sorted(body["questions"]))
            answers = judge.evaluate(body["state"], body["questions"], None)["answers"]
            if "claim_10_0" in answers and not late:
                late.append(True)
                clock[0] += 50   # the answer is in; the job deadline has passed
                answers["claim_10_0"]["choice"] = "not_supported"
            return 200, {}, json.dumps({"model": body["model"], "answers": answers,
                                        "usage": {"input_tokens": 1, "output_tokens": 1}}).encode()

        def one_claim_llm(prompt):
            if "要約器" in prompt:
                return json.dumps({"claims": [{
                    "section": "medication", "text": "合成の用量変更の記載がある",
                    "claim_kind": "reported_fact", "fact_refs": [0],
                    "status": "planned", "polarity": "affirmed"}], "limitations": []},
                    ensure_ascii=False)
            return _llm(prompt)

        def run():
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0")
            return semantic_drain.run_due(
                db, cfg, {"errors": []}, clock[0] + 300,
                jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
                llm_fn=one_claim_llm, lane="backlog", max_jobs=8)

        def claims_sent():
            return [q for sent in posts for q in sent if q.startswith("claim_")]

        out = run()
        assert [m["status"] for m in out["job_metrics"]] == ["retry"]
        assert claims_sent() == ["claim_10_0"]
        assert not db.db.execute("SELECT 1 FROM artifacts WHERE kind=?",
                                 (semantic_policy.KIND_REPAIR,)).fetchone()
        # Fails while the repair reservation's deadline stop dropped the audit.
        (audit_status, answered, findings), = _claim_audits(db)
        assert (audit_status, answered) == ("PENDING", ["claim_10_0"])
        assert any(f.get("code") == "claim_not_supported" for f in findings)
        run()
        # the repair is reserved from the kept answer; only the repaired text is audited
        assert db.db.execute("SELECT 1 FROM artifacts WHERE kind=?",
                             (semantic_policy.KIND_REPAIR,)).fetchone()
        assert claims_sent() == ["claim_10_0", "claim_10_0"]
    finally:
        db.close()


def test_a_jev_skip_recorded_past_the_deadline_keeps_the_claims_already_answered(tmp_path, monkeypatch):
    """Real run_due and JevClient. The first claim's answer arrives past the job
    deadline, then the daily Jev cap skips the rest of the audit. The skip is
    recorded with the answer already received (only the deadline is lifted for
    it), so a later run with budget left never asks that claim again."""
    clock = _clock(monkeypatch, start=time.monotonic())
    db = _one_job(tmp_path)
    try:
        posts, late = [], []
        answer = _jev_post(posts)

        def post(body, timeout):
            reply = answer(body, timeout)
            if [q for q in body["questions"] if q.startswith("claim_")] and not late:
                late.append(True)
                clock[0] += 50   # the answer is in; the job deadline has passed
            return reply

        def run(budget):
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0")
            cfg = _cfg("shadow", summary_mode="shadow", loop_mode="off",
                       max_questions_per_request=1, budget=budget)
            return semantic_drain.run_due(
                db, cfg, {"errors": []}, clock[0] + 300,
                jev_client=semantic_jev.JevClient(api_key="synthetic", max_attempts=1, post_fn=post),
                llm_fn=_three_claim_llm, lane="backlog", max_jobs=8)

        def claims_sent():
            return [q for sent in posts for q in sent if q.startswith("claim_")]

        run(20)   # the backlog share of 20 requests ends right after the first claim
        assert claims_sent() == ["claim_10_0"]
        # Fails while claim_audit_skip refused for the deadline alone: the
        # pass's results were dropped and no audit row kept the answer.
        assert [answered for _, answered, _ in _claim_audits(db)] == [["claim_10_0"]]
        run(50)
        assert claims_sent().count("claim_10_0") == 1
    finally:
        db.close()


def test_waiting_qc_does_not_crowd_out_archived_local_model_work(tmp_path, monkeypatch):
    """Once QC waits for the quota, the rest of the pass selects no QC: an
    archived patient's local-model job behind 64+ waiting QC rows still runs."""
    db = _ledger(tmp_path)
    served = []
    try:
        p = _patient(db, 1)
        p.messages = [_message(10, pid=1)]
        db.save_patient(p, notify={"source": "unread"}, semantic=True)
        db.ensure_patient(2)
        with db.db:
            db.db.execute("UPDATE patients SET is_archived=1 WHERE project_id=1")
            db.db.execute("UPDATE patients SET is_archived=0 WHERE project_id=2")
        for mid in range(100, 170):
            db.job_add(semantic_drain.QC_JOB_KIND, 2, message_id=mid,
                       payload={VERSION_KEY: CURRENT_VERSION})

        def process(ledger, scfg, job, *args, **kwargs):
            served.append(job["message_id"])
            assert semantic_drain.runtime.transition(
                ledger, semantic_drain.runtime.JobToken.from_row(job), "done")
            return "done"

        monkeypatch.setattr(semantic_drain, "_process_job", process)
        monkeypatch.setattr(semantic_qc, "_qc_seed", lambda *a, **k: 0)
        _usage(monkeypatch, 9)      # the backlog lane's share is spent
        out = semantic_drain.run_due(db, _cfg("shadow", budget=10, extract_qc="annotate"), {"errors": []},
                                     time.monotonic() + 300, jev_client=_FakeJev(), llm_fn=_no_local_model,
                                     lane="backlog", max_jobs=1, prioritize_patients=True)
        assert served == [10] and out["done"] == 1
        rows = db.db.execute("SELECT DISTINCT state,attempts FROM fetch_jobs WHERE kind=?",
                             (semantic_drain.QC_JOB_KIND,)).fetchall()
        assert [tuple(r) for r in rows] == [("pending", 0)]
    finally:
        db.close()

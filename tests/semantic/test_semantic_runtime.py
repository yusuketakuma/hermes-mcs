"""Durable execution-boundary contracts for the semantic worker."""
import semantic_audit
import semantic_drain
import semantic_policy
import semantic_store
import json
import time
from pathlib import Path

import pytest

from inference_version import CURRENT_VERSION, VERSION_KEY
from ledger import Ledger
import semantic
import semantic_jev as jev
import semantic_runtime as runtime
from semantic_testkit import _cfg, _llm, _message, _seeded, _FakeJev, _seeded_two


def _job(tmp_path):
    db = Ledger(str(tmp_path / "ledger.db"))
    db.job_add("semantic", 1, 1, payload={
        VERSION_KEY: CURRENT_VERSION, "targets": [1], "generation": "g1", "source_generation": "s1"})
    row = db.db.execute(
        "SELECT * FROM fetch_jobs WHERE kind='semantic'").fetchone()
    return db, dict(row)


@pytest.mark.parametrize(("field", "value"), [
    ("daily_request_budget", 3), ("daily_cost_limit_usd", 1), ("monthly_cost_limit_usd", 2),
    ("max_concurrency", 1), ("usd_jpy", 100), ("window_budget_usd", 3),
    ("window_start", "2026-10-30T00:00:00+09:00"), ("until", "2026-11-01T00:00:00+09:00"),
    ("provider_budgets", {"openai": {"daily_cost_limit_usd": 1, "monthly_cost_limit_usd": 2}}),
])
def test_cloud_operating_limit_changes_keep_received_result_generation(field, value):
    base = {"semantic": {"mode": "shadow", "project_ids": [1], "daily_request_budget": 10},
            "cloud_llm": {"mode": "on", "provider": "openai", "project_ids": [1]}}
    changed = {**base, "cloud_llm": {**base["cloud_llm"], field: value}}
    assert runtime.config_generation(changed) == runtime.config_generation(base)


@pytest.mark.parametrize(("section", "field", "value"), [
    ("cloud_llm", "mode", "off"), ("cloud_llm", "provider", "anthropic"),
    ("cloud_llm", "project_ids", [2]), ("semantic", "daily_request_budget", 11),
])
def test_scope_mode_provider_and_jev_budget_still_change_generation(section, field, value):
    base = {"semantic": {"mode": "shadow", "project_ids": [1], "daily_request_budget": 10},
            "cloud_llm": {"mode": "on", "provider": "openai", "project_ids": [1]}}
    changed = {**base, section: {**base[section], field: value}}
    assert runtime.config_generation(changed) != runtime.config_generation(base)


def test_old_worker_cannot_transition_reused_job_id(tmp_path):
    db, row = _job(tmp_path)
    token = runtime.JobToken.from_row(row)
    assert runtime.job_matches(db, token)
    db.db.execute(
        "UPDATE fetch_jobs SET payload=? WHERE job_id=?",
        (json.dumps({VERSION_KEY: CURRENT_VERSION, "targets": [1], "generation": "g2",
                     "source_generation": "s2"}), token.job_id))
    db.db.commit()

    assert not runtime.job_matches(db, token)
    new_row = db.db.execute("SELECT * FROM fetch_jobs WHERE job_id=?", (token.job_id,)).fetchone()
    assert runtime.job_matches(db, runtime.JobToken.from_row(new_row))
    assert not runtime.transition(db, token, "retry", max_attempts=2)
    current = db.db.execute(
        "SELECT state,attempts FROM fetch_jobs WHERE job_id=?",
        (token.job_id,)).fetchone()
    assert current["state"] == "pending" and current["attempts"] == 0
    db.close()


def test_guard_rechecks_config_generation_and_off(tmp_path):
    db, row = _job(tmp_path)
    token = runtime.JobToken.from_row(row)
    cfg_path = Path(tmp_path) / "config.json"
    cfg = {"semantic": {"mode": "shadow",
                         "daily_request_budget": 10, "project_ids": [1]}}
    cfg_path.write_text(json.dumps(cfg))
    expected = runtime.config_generation(cfg)
    common = {
        "ledger": db, "token": token, "deadline": time.monotonic() + 10,
        "expected_config_generation": expected, "expected_mode": "shadow",
        "cfg_path": str(cfg_path), "load_cfg": semantic.load_config,
        "parse_cfg": semantic_policy.semantic_config}
    runtime.guard(**common)

    cfg_path.write_text(json.dumps({"semantic": {"mode": "off"}}))
    with pytest.raises(runtime.RuntimeOff):
        runtime.guard(**common)
    cfg_path.write_text(json.dumps({"semantic": {
        "mode": "shadow", "daily_request_budget": 11, "project_ids": [1]}}))
    with pytest.raises(runtime.RuntimeStale):
        runtime.guard(**common)
    db.close()


@pytest.mark.parametrize("stage", sorted(runtime.RECEIVED_RESULT_STAGES))
def test_received_result_stages_outlive_the_send_deadline_but_not_staleness(tmp_path, stage):
    db, row = _job(tmp_path)
    token = runtime.JobToken.from_row(row)
    common = {"ledger": db, "token": token, "deadline": time.monotonic() - 1,
              "expected_config_generation": None, "expected_mode": "shadow"}
    runtime.guard(**common, stage=stage)
    with pytest.raises(runtime.RuntimeBudget):
        runtime.guard(**common, stage="jev_attempt")

    db.db.execute("UPDATE fetch_jobs SET state='done' WHERE job_id=?", (token.job_id,))
    db.db.commit()
    with pytest.raises(runtime.RuntimeStale):
        runtime.guard(**common, stage=stage)
    db.close()


def test_usage_reservation_survives_unknown_post_failure(tmp_path):
    db, row = _job(tmp_path)
    db.save_messages([_message(1, body="synthetic reservation")], project_id=1)
    token = runtime.JobToken.from_row(row)
    calls = []

    def post(body, timeout):
        calls.append(timeout)
        raise OSError("connection dropped after send")

    client = jev.JevClient(api_key="synthetic", post_fn=post,
                           max_attempts=1)
    reserve = runtime.usage_reserver(
        db, token, kind="semantic_usage", model=jev.JEV_MODEL,
        project_id=1, message_id=1)
    guarded = runtime.bind_jev(client, lambda stage: None, reserve)
    with pytest.raises(jev.JevError) as error:
        guarded.evaluate({}, {"q": jev.noul_question("i", "t", "f")},
                         time.monotonic() + 10)
    assert error.value.kind == "transport"
    assert calls and semantic_store.jev_usage_today(db) == 1
    db.close()


def test_retryable_http_failure_skips_verification_without_spending_job_attempts(tmp_path, monkeypatch):
    # Pin the clock to JST noon: advancing +301s per drain must not cross
    # the daily-budget boundary that jev_usage_today() measures against.
    import math
    now = time.time()
    jst_noon = math.floor((now + 9 * 3600) / 86400) * 86400 \
        - 9 * 3600 + 12 * 3600
    clock = [jst_noon]
    monkeypatch.setattr(runtime.time, "time", lambda: clock[0])
    db = _seeded(tmp_path)
    calls = []

    def post(body, timeout):
        calls.append(1)
        return 503, {}, b"service unavailable"

    client = jev.JevClient(api_key="synthetic", post_fn=post,
                           max_attempts=1)
    result = {"errors": []}
    completed = semantic_drain.run_due(db, _cfg("shadow"), result,
                                      time.monotonic() + 60,
                                      jev_client=client, llm_fn=_llm)
    row = db.db.execute(
        "SELECT state,attempts FROM fetch_jobs WHERE kind='semantic'").fetchone()
    assert completed["done"] == 1 and row["state"] == "done" and row["attempts"] == 0
    audits = db.artifacts("semantic_audit")
    assert audits and all(json.loads(row["meta"])["audit_status"] == "SKIPPED" for row in audits)
    assert all(json.loads(row["meta"])["jev_skip_reason"] == "service_unavailable" for row in audits)
    assert len(calls) == semantic_store.jev_usage_today(db) > 0
    before = len(calls)
    clock[0] += 301
    replay = semantic_drain.run_due(db, _cfg("shadow"), result,
                                   time.monotonic() + 60,
                                   jev_client=client, llm_fn=_llm)
    assert replay["done"] == 0 and len(calls) == before
    db.close()


def test_status_reports_oldest_pending_age_without_writes(tmp_path, monkeypatch):
    import semantic
    from semantic_testkit import _seeded
    db = _seeded(tmp_path)
    try:
        with db.db:
            db.db.execute("UPDATE fetch_jobs SET created_at=100, next_try=9999 WHERE kind='semantic'")
        monkeypatch.setattr(semantic.time, "time", lambda: 150)
        changes = db.db.total_changes
        assert semantic.status_report(db)["oldest_pending_job_age_s"] == 50
        assert db.db.total_changes == changes
        with db.db:
            db.db.execute("UPDATE fetch_jobs SET state='done' WHERE kind='semantic'")
        assert semantic.status_report(db)["oldest_pending_job_age_s"] is None
    finally:
        db.close()


def test_canonical_readiness_reports_shadow_material(tmp_path):
    """The promotion readout must show how much v2 shadow material
    exists and what has passed the audit/publish stages — counts only,
    no model calls, and honest about a disabled/unavailable config."""
    db = _seeded(tmp_path)
    try:
        db.artifact_add("semantic_facts_v2", "{}",
                        project_id=1, message_id=1,
                        meta={"coverage_status": "complete"})
        db.artifact_add("semantic_facts_v2", "{}",
                        project_id=1, message_id=2,
                        meta={"coverage_status": "incomplete",
                              "needs_review": True})
        db.artifact_add("semantic_facts_audit", "{}",
                        project_id=1, message_id=1,
                        meta={"audit_status": "PASS"})
        db.artifact_add("semantic_facts_audit", "{}",
                        project_id=1, message_id=2,
                        meta={"audit_status": "NEEDS_REVIEW"})
        db.artifact_add("canonical_projection", "{}",
                        project_id=1, message_id=1)
        r = semantic._canonical_readiness(
            db, _cfg("shadow", fact_source="shadow"))
        assert r["available"] and r["fact_source"] == "shadow"
        assert r["shadow_v2_docs"] == 2
        assert r["v2_coverage_complete"] == 1
        assert r["v2_needs_review"] == 1
        assert r["fact_audits"] == {"PASS": 1, "NEEDS_REVIEW": 1}
        assert r["canonical_projection"] == 1
        assert r["semantic_facts_v4"] == 0

        assert semantic._canonical_readiness(db, None)["available"] \
            is False
    finally:
        db.close()


@pytest.mark.parametrize("failure", [False, True])
def test_drain_reports_measured_job_work_and_preserves_off(tmp_path, monkeypatch, failure):
    from semantic_testkit import _FakeJev
    db = _seeded(tmp_path)
    client = _FakeJev()
    # controllable clock: the fake LLM spends 2s of wall time per call,
    # every other phase is instant — the phase-split contract is what
    # is asserted, not a tick count
    now = [10.0]
    monkeypatch.setattr(semantic.time, "perf_counter", lambda: now[0])
    if failure:
        def broken(*args, **kwargs):
            client.requests_made += 1
            raise OSError("synthetic")
        monkeypatch.setattr(semantic_drain, '_process_job', broken)
        llm_fn = _llm
    else:
        def llm_fn(prompt):
            now[0] += 2.0
            return _llm(prompt)
    try:
        before = db.db.total_changes
        off = semantic_drain.run_due(db, _cfg("off"), {"errors": []},
                               time.monotonic() + 60, jev_client=client)
        assert "job_metrics" not in off and db.db.total_changes == before
        result = semantic_drain.run_due(db, _cfg(), {"errors": []},
                                  time.monotonic() + 60,
                                  jev_client=client, llm_fn=llm_fn)
        metric, = result["job_metrics"]
        if failure:
            assert metric["llm_s"] == 0 and metric["elapsed_s"] == 0
        else:
            assert metric["llm_s"] >= 2.0
            assert metric["elapsed_s"] >= metric["llm_s"]
        assert (metric["elapsed_s"]
                == pytest.approx(metric["llm_s"] + metric["jev_s"]
                                 + metric["post_s"]))
        assert result["elapsed_s"] == pytest.approx(now[0] - 10.0)
        assert metric["jev_requests"] == semantic_store.jev_usage_today(db) > 0
        assert metric["usage"]["reported_requests"] == 0
        assert metric["usage"]["unreported_requests"] == metric["jev_requests"]
        assert metric["project_id"] == 1 and metric["generation"]
        assert metric["job_age_s"] >= result["oldest_pending_job_age_s"] >= 0
        assert metric["status"] == ("error" if failure else "done")
        assert "テスト患者" not in json.dumps(result, ensure_ascii=False)
    finally:
        db.close()


def test_real_client_usage_reaches_offline_report_through_worker(tmp_path):
    import semantic_evaluation as evaluation
    from semantic_testkit import _record, MANIFEST, CRITERIA
    db = _seeded(tmp_path)
    calls = []

    def post(body, timeout):
        calls.append(body)
        answers = {}
        for qid, question in body["questions"].items():
            if question["type"] == "noul":
                answers[qid] = {"type": "noul", "noul": .9}
            else:
                options = list(question["criteria"])
                choice = "planned" if qid == "status" else options[0]
                answers[qid] = {"type": "choice", "choice": choice,
                                "confidence": 1,
                                "probabilities": {o: int(o == choice) for o in options}}
        return 200, {}, json.dumps({"model": jev.JEV_MODEL, "answers": answers,
                                    "usage": {"input_tokens": 7, "output_tokens": 2}}).encode()

    try:
        client = jev.JevClient(api_key="synthetic", post_fn=post, max_attempts=1)
        result = semantic_drain.run_due(db, _cfg(), {"errors": []}, time.monotonic() + 60,
                                  jev_client=client, llm_fn=_llm)
        assert result["done"] == 1 and len(calls) > 1
        metric, = result["job_metrics"]
        assert metric["usage"] == {"input_tokens": 7 * len(calls),
                                    "output_tokens": 2 * len(calls),
                                    "reported_requests": len(calls), "unreported_requests": 0}
        assert semantic_store.jev_usage_today(db) == len(calls)
        paths = {name: tmp_path / name for name in ("cases", "manifest", "criteria", "runs", "report")}
        paths["cases"].write_text(json.dumps(_record("human")) + "\n")
        paths["manifest"].write_text(json.dumps(MANIFEST))
        paths["criteria"].write_text(json.dumps(CRITERIA))
        paths["runs"].write_text(json.dumps({"account_id": "synthetic", "result": {
            "run_id": 1, "elapsed_s": result["elapsed_s"], "semantic": result}}) + "\n")
        assert evaluation.main(["--input", str(paths["cases"]), "--manifest", str(paths["manifest"]),
                                "--criteria", str(paths["criteria"]), "--runs", str(paths["runs"]),
                                "--output", str(paths["report"])]) == 0
        report = json.loads(paths["report"].read_text())
        usage = report["runtime"]["jev_usage"]["run"]
        assert usage["complete_observations"] == 1
        assert usage["tokens"]["input_tokens"]["complete_p50"] == 7 * len(calls)
    finally:
        db.close()


def test_pre_audit_candidate_survives_interruption_and_is_not_replaced(tmp_path, monkeypatch):
    from semantic_testkit import _FakeJev
    db = _seeded(tmp_path)
    original_audit = semantic_audit.audit_claims

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt("synthetic interruption after candidate save")

    monkeypatch.setattr(semantic_audit, 'audit_claims', interrupt)
    try:
        with pytest.raises(KeyboardInterrupt):
            semantic_drain.run_due(db, _cfg(), {"errors": []}, time.monotonic() + 60,
                             jev_client=_FakeJev(), llm_fn=_llm)
        initial = [dict(r) for r in db.artifacts("semantic_candidate", message_id=1)]
        assert len(initial) == 1
    finally:
        db.close()
    monkeypatch.setattr(semantic_audit, 'audit_claims', original_audit)
    db = Ledger(str(tmp_path / "ledger.db"))
    generated = []
    def no_regeneration(prompt):
        if "要約器" in prompt:
            generated.append(prompt)
        return _llm(prompt)

    try:
        result = semantic_drain.run_due(db, _cfg(), {"errors": []}, time.monotonic() + 60,
                                  jev_client=_FakeJev(), llm_fn=no_regeneration)
        assert result["done"] == 1
        assert len(generated) == 1  # only the not-yet-processed reply
        assert [dict(r) for r in db.artifacts("semantic_candidate", message_id=1)] == initial
        assert db.artifacts("semantic_summary", message_id=1)
    finally:
        db.close()


def test_guarded_llm_first_call_always_dispatches_next_needs_reserve(monkeypatch):
    import semantic_runtime as runtime
    clock = [1000.0]
    monkeypatch.setattr(runtime.time, "monotonic", lambda: clock[0])
    calls = []
    guarded = runtime.guarded_llm(lambda prompt: calls.append(prompt) or "ok",
                                  lambda stage: None, clock[0] + 100)
    assert guarded("first") == "ok"          # 100 s left < reserve: still sent
    with pytest.raises(runtime.RuntimeBudgetShort):
        guarded("second")                    # follow-up needs the reserve
    assert calls == ["first"]
    assert issubclass(runtime.RuntimeBudgetShort, runtime.RuntimeBudget)


# A budget stop on a later target's first summarize keeps earlier results.
def test_budget_short_on_second_target_commits_first(tmp_path, monkeypatch):
    state = {"sum": 0, "aud": 0}

    def llm(prompt):
        if "要約器" in prompt:
            state["sum"] += 1
            if state["sum"] == 2:      # target 2's first summarize
                raise runtime.RuntimeBudgetShort("llm_next_call")
        return _llm(prompt)

    real = semantic_audit.audit_claims

    def audit(*a):
        state["aud"] += 1
        return real(*a)

    monkeypatch.setattr(semantic_audit, 'audit_claims', audit)
    db = _seeded_two(tmp_path)
    cfg = _cfg("shadow", loop_mode="off")
    jev = _FakeJev()
    r1 = semantic_drain.run_due(db, cfg, {"errors": []}, time.monotonic() + 300,
                          jev_client=jev, llm_fn=llm)
    assert r1["job_metrics"][0]["status"] == "deferred_short"
    rows = db.artifacts("semantic_summary", message_id=1)
    assert rows, "target 1's audited summary was discarded"
    status1 = json.loads(rows[-1]["meta"] or "{}").get("audit_status")
    assert status1 in ("PASS", "NEEDS_REVIEW")
    audits_run1 = state["aud"]

    db.db.execute("update fetch_jobs set next_try=0")
    db.db.commit()
    semantic_drain.run_due(db, cfg, {"errors": []}, time.monotonic() + 300,
                     jev_client=jev, llm_fn=llm)
    # only target 2 is audited on the resumed pass
    assert state["aud"] == audits_run1 + 1
    assert db.artifacts("semantic_summary", message_id=2)


def test_small_reservation_primitive_needs_no_semantic_job(tmp_path):
    db = Ledger(str(tmp_path / "primitive.db"))
    events = []

    def check():
        assert db.db.in_transaction
        events.append("check")

    def write():
        events.append("write")
        return db.artifact_add_tx("cloud_usage_reserve", "{}")

    row_id = runtime.reserve_artifact(db, check, write)
    assert events == ["check", "write"] and not db.db.in_transaction
    assert db.db.execute("SELECT COUNT(*) FROM fetch_jobs").fetchone()[0] == 0
    assert db.db.execute("SELECT artifact_id FROM artifacts").fetchone()[0] == row_id
    db.close()


def test_jev_key_based_auto_assist_defaults_to_all_and_hard_cap_but_preserves_explicit_off():
    cfg, errors = semantic_policy.semantic_config({}, key_present=True)
    assert not errors and cfg["mode"] == "assist"
    assert cfg["daily_request_budget"] == jev.DAILY_REQUEST_LIMIT == 10000 and cfg["project_ids"] is None
    cfg, errors = semantic_policy.semantic_config({"semantic": {
        "mode": "off", "project_ids": [1], "daily_request_budget": 0}}, key_present=True)
    assert not errors and cfg["mode"] == "off" and cfg["daily_request_budget"] == 0


def test_jev_null_block_fails_closed_instead_of_auto_enabling():
    cfg, errors = semantic_policy.semantic_config({"semantic": None}, key_present=True)
    assert errors == ["config: semantic_not_object"]
    assert cfg["mode"] == "off" and cfg["daily_request_budget"] == 0


def test_jev_explicit_budget_never_exceeds_the_user_hard_cap():
    for budget, expected in ((0, 0), (500, 500), (10000, 10000), (20000, 10000)):
        cfg, errors = semantic_policy.semantic_config({"semantic": {
            "daily_request_budget": budget, "project_ids": []}}, key_present=True)
        assert not errors and cfg["daily_request_budget"] == expected and cfg["project_ids"] == []


def test_cloud_circuit_read_write_is_one_immediate_transaction(tmp_path, monkeypatch):
    db = Ledger(str(tmp_path / "circuit.db"))
    observed = []
    original = runtime._circuit_state

    def read(*args, **kwargs):
        assert db.db.in_transaction
        observed.append("read")
        return original(*args, **kwargs)

    monkeypatch.setattr(runtime, "_circuit_state", read)
    monkeypatch.setattr(db, "artifact_add", lambda *a, **k: pytest.fail("must not commit through artifact_add"))
    statements = []
    db.db.set_trace_callback(statements.append)
    runtime.record_circuit_result(db, jev.JevError("transport", retryable=True), kind="cloud_circuit")
    assert observed == ["read"] and not db.db.in_transaction
    assert statements[0] == "BEGIN IMMEDIATE" and statements[-1] == "COMMIT"
    db.close()


def test_cloud_circuit_rejects_borrowed_transaction_without_committing(tmp_path):
    db = Ledger(str(tmp_path / "circuit.db"))
    db.db.execute("BEGIN")
    db.artifact_add_tx("synthetic_caller_work", "{}")
    with pytest.raises(RuntimeError, match="cloud_circuit_transaction_active"):
        runtime.record_circuit_result(db, None, kind="cloud_circuit")
    assert db.db.in_transaction
    db.db.rollback()
    assert not db.artifacts("synthetic_caller_work") and not db.artifacts("cloud_circuit")
    db.close()


def test_cloud_circuit_concurrent_failures_preserve_counts_and_terminal_stop(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    path = str(tmp_path / "circuit.db")
    Ledger(path).close()

    def failure(kind):
        db = Ledger(path)
        try:
            return runtime.record_circuit_result(db, jev.JevError(kind, retryable=kind == "transport"),
                                                  kind="cloud_circuit")
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(failure, ["transport"] * 6))
    db = Ledger(path)
    assert runtime._circuit_state(db, kind="cloud_circuit")["consecutive_failures"] == 6
    assert runtime.circuit_open(db, kind="cloud_circuit")
    runtime.record_circuit_result(db, None, kind="cloud_circuit", reset=True)
    db.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(failure, ["auth_error", "transport"]))
    db = Ledger(path)
    assert runtime._circuit_state(db, kind="cloud_circuit")["failure_class"] == "auth_error"
    assert runtime.record_circuit_result(db, None, kind="cloud_circuit")
    runtime.record_circuit_result(db, None, kind="cloud_circuit", reset=True)
    assert not runtime.circuit_open(db, kind="cloud_circuit")
    db.close()

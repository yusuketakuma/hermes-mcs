"""Fact-extraction answers: whole-object parse, paid-answer rejection and failure reasons."""
import json
import time

import pytest

import anthropic_client
import mcs_util
import semantic_drain
import semantic_extraction as extraction
import semantic_jev as jev
import semantic_policy
import semantic_runtime as runtime
import semantic_store
import semantic_transport as transport
from inference_version import CURRENT_VERSION, VERSION_KEY
from semantic_cloud_testkit import cloud as cloud, direct, rows, snapshot
from semantic_testkit import _FakeJev, _cfg, _ledger, _message, _seeded
from test_cloud_response_recovery import legacy_cloud_routes

TAB_BODY = "明日から\tカロナール300mgを1日3回に変更します。"
TAB_QUOTE = "明日から\tカロナール300mg"


def _fact_answer(quote=TAB_QUOTE):
    # json.dumps would escape the TAB; the paid answer holds it raw.
    return ('{"facts": [{"statement": "用量変更の記載がある", "kind": "medication_event", '
            '"status": "planned", "polarity": "affirmed", "time_text": "明日から", '
            '"quantity": "300mg", "evidence_quote": "' + quote + '"}]}')


def _member(body=TAB_BODY, mid=7):
    return {"project_id": 1, "message_id": mid, "revision": "rev-1", "body_original": body}


# --- the answer parser ---------------------------------------------------

def test_answer_object_reads_raw_control_characters_in_strings():
    assert mcs_util.json_answer_object('前置き {"a": "x\ty"} 後書き') == {"a": "x\ty"}
    with pytest.raises(ValueError):
        json.loads('{"a": "x\ty"}')


@pytest.mark.parametrize("text", [
    '{"facts": [{"statement": "a"}, {"statement": ',       # truncated outer object
    '{"facts": [{"statement": "a"} garbled]}',               # broken outer, valid inner
    '{"facts": [], }',                                       # grammar otherwise unchanged
    '{"value": NaN',                                         # unterminated
    '["not", "an", "object"]',
    "", None, 3,
])
def test_answer_object_never_salvages_an_inner_object(text):
    assert mcs_util.json_answer_object(text) is None


def test_shared_json_object_keeps_its_salvage_for_other_callers():
    broken = '{"facts": [{"statement": "a"} garbled]}'
    assert mcs_util.json_object(broken) == {"statement": "a"}
    assert mcs_util.json_answer_object(broken) is None


def test_valid_answers_parse_unchanged():
    text = '```json\n{"facts": [{"statement": "a"}]}\n``` 以上'
    assert mcs_util.json_answer_object(text) == mcs_util.json_object(text) == {"facts": [{"statement": "a"}]}


# --- local extraction ----------------------------------------------------

def test_raw_tab_in_evidence_quote_yields_verbatim_fact():
    result = extraction.extract_facts_resumable(lambda _prompt: _fact_answer(), _member())
    assert result["complete"] and result["failure_reason"] is None
    evidence = result["facts"][0]["_evidence"]
    assert evidence["quote"] == TAB_QUOTE
    assert TAB_BODY[evidence["start_codepoint"]:evidence["end_codepoint"]] == TAB_QUOTE


def test_inner_object_of_garbled_answer_is_no_result():
    garbled = _fact_answer()[:-3] + " garbled"
    result = extraction.extract_facts_resumable(lambda _prompt: garbled, _member())
    assert not result["complete"] and result["failure_reason"] == "model"
    assert result["facts"] == []


def test_local_answers_record_no_paid_rejection(tmp_path, monkeypatch):
    recorded = []
    monkeypatch.setattr(transport, "record_cloud_validation_failure", recorded.append)
    for answer, code in (("not json", "json_object_invalid"),
                         ('{"facts": {}}', "facts_not_list"),
                         ('{"facts": [{"statement": ""}]}', "facts_item_dropped")):
        result = extraction.extract_facts_resumable(lambda _prompt, a=answer: a, _member())
        assert result["failure_reason"] == "model"
        assert recorded[-1] == code
    # a missing answer (transport failure) and a valid answer reject nothing
    count = len(recorded)
    assert extraction.extract_facts_resumable(lambda _prompt: None, _member())["failure_reason"] == "model"
    assert extraction.extract_facts_resumable(lambda _prompt: _fact_answer(), _member())["complete"]
    assert len(recorded) == count
    # with no cloud provider in scope the shared recorder is a no-op
    assert transport._job_model.get() is None


@pytest.mark.parametrize("answer,code", [
    ('{"facts": [], "category_presence": {}} trailing {"facts": []}', None),
    ('{"facts": [{"statement": "a"} garbled], "category_presence": {}}', "json_object_invalid"),
    ('{"facts": {}, "category_presence": {}}', "facts_not_list"),
    ('{"facts": []}', "category_presence_invalid"),
])
def test_v2_chunk_answers_follow_the_same_rejection(monkeypatch, answer, code):
    recorded = []
    monkeypatch.setattr(transport, "record_cloud_validation_failure", recorded.append)
    result = extraction.extract_facts_v2(lambda _prompt: answer, _member(), source_fingerprint="synthetic-fp")
    assert recorded == ([] if code is None else [code])
    if code is not None:
        assert result["failure_reason"] == "model"


# --- paid answers --------------------------------------------------------

def _answering(monkeypatch, led, calls, answers):
    def request(self, method, body, timeout, **kwargs):
        assert not led.db.in_transaction
        calls.append(body)
        text = answers[min(len(calls), len(answers)) - 1]
        return 200, {}, json.dumps({
            "model": body["model"], "stop_reason": "end_turn",
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 10, "output_tokens": 10}}).encode()

    monkeypatch.setattr(anthropic_client.AnthropicClient, "request", request)


def _no_local(*args, **kwargs):
    pytest.fail("paid local fallback")


def _paid_extract(led, cfg, job, member, local_fallback=_no_local):
    with legacy_cloud_routes(), transport.inference_targets("synthetic-generation"):
        with transport.backlog_inference(led, cfg, job, time.monotonic() + 120, lambda: True, direct,
                                         local_fallback=local_fallback) as chat:
            transport.set_inference_target(member["message_id"], "facts")
            return extraction.extract_facts_resumable(chat, member, ledger=led, project_id=1,
                                                      source_fingerprint="synthetic-fp")


def _tab_cloud(cloud, monkeypatch):
    led, cfg, job, calls = cloud
    led.save_messages([_message(body=TAB_BODY)])
    snapshot(led)
    member = semantic_store.thread_bundle(led.db, 1, 1)["members"][0]
    assert member["body_original"] == TAB_BODY
    return led, cfg, job, calls, member


def test_stored_paid_answer_with_tab_completes_without_new_send(cloud, monkeypatch):
    led, cfg, job, calls, member = _tab_cloud(cloud, monkeypatch)
    _answering(monkeypatch, led, calls, [_fact_answer()])
    first = _paid_extract(led, cfg, job, member)
    assert first["complete"] and len(calls) == 1
    # The answer was paid before this parse existed: no chunk was kept.
    with led.db:
        led.db.execute("DELETE FROM artifacts WHERE kind=?", (extraction.KIND_CHUNK,))
    monkeypatch.setattr(anthropic_client.AnthropicClient, "request",
                        lambda *a, **kw: pytest.fail("stored paid answer sent again"))
    again = _paid_extract(led, cfg, job, member)
    assert again["complete"] and again["facts"][0]["_evidence"]["quote"] == TAB_QUOTE
    assert len(rows(led, "cloud_usage_reserve")) == len(rows(led, "cloud_usage_result")) == 1
    assert not rows(led, "cloud_usage_validation_failure")


@pytest.mark.parametrize("bad,code", [
    ('{"facts": [{"statement": "a"} garbled]}', "json_object_invalid"),
    ('{"facts": {"statement": "a"}}', "facts_not_list"),
    ('{"facts": [{"statement": ""}]}', "facts_item_dropped"),
])
def test_rejected_paid_answer_is_not_recovered_nor_sent_again_and_local_answers(cloud, monkeypatch, bad, code):
    led, cfg, job, calls, member = _tab_cloud(cloud, monkeypatch)
    _answering(monkeypatch, led, calls, [bad, _fact_answer()])
    first = _paid_extract(led, cfg, job, member)
    assert not first["complete"] and first["failure_reason"] == "model"
    failure, = rows(led, "cloud_usage_validation_failure")
    meta = json.loads(failure["meta"])
    assert meta["failure_reason"] == code and meta["validation_failure"] is True
    reserve, = rows(led, "cloud_usage_reserve")
    assert meta["reservation_id"] == json.loads(reserve["meta"])["reservation_id"]
    # the immutable result receipt is untouched
    result, = rows(led, "cloud_usage_result")
    assert json.loads(result["meta"])["http_class"] == "http_200"

    # Owner decision 2026-12-03: the same request is never sent again for an answer local
    # validation rejected; the next attempt ends it as replaced and local work answers.
    local_prompts = []
    second = _paid_extract(led, cfg, job, member,
                           local_fallback=lambda prompt, *a, **kw: local_prompts.append(prompt) or _fact_answer())
    assert second["complete"] and len(local_prompts) == 1 and len(calls) == 1
    assert len(rows(led, "cloud_usage_reserve")) == len(rows(led, "cloud_usage_result")) == 1
    assert len(rows(led, "cloud_usage_validation_failure")) == 1
    assert [json.loads(row["meta"]).get("supersede_reason")
            for row in rows(led, "cloud_usage_disposition")] == ["resend_refused"]


def test_a_rejected_paid_answer_without_a_local_lane_is_handed_on_unsent(cloud, monkeypatch):
    """The cloud-only lane (no local fallback) never sends the same request again either:
    the request is recorded as replaced and the member is left to a local lane."""
    led, cfg, job, calls, member = _tab_cloud(cloud, monkeypatch)
    _answering(monkeypatch, led, calls, ["not json"])
    assert _paid_extract(led, cfg, job, member)["failure_reason"] == "model"
    assert len(calls) == 1
    with pytest.raises(runtime.LLMNotSent) as caught:
        _paid_extract(led, cfg, job, member, local_fallback=None)
    assert getattr(caught.value, "stage", None) == "cloud_superseded_local"
    assert len(calls) == 1
    assert [json.loads(row["meta"]).get("supersede_reason")
            for row in rows(led, "cloud_usage_disposition")] == ["resend_refused"]
    # A local lane then answers it, and nothing more is sent or billed.
    local_prompts = []
    local_answer = json.dumps({"facts": [], "category_presence": {}})
    _paid_extract(led, cfg, job, member,
                  local_fallback=lambda prompt, *a, **kw: local_prompts.append(prompt) or local_answer)
    assert len(local_prompts) == 1 and len(calls) == 1
    assert len(rows(led, "cloud_usage_reserve")) == len(rows(led, "cloud_usage_validation_failure")) == 1


# --- legacy primary assessment rows -------------------------------------------

def _assessment(db, scfg, *, meta_change):
    bundle = semantic_store.thread_bundle(db.db, 1, 1, [1])
    meta = {VERSION_KEY: CURRENT_VERSION, "fingerprint": bundle["source_fingerprint"],
            "policy_fingerprint": semantic_policy.policy_fingerprint(scfg),
            "schema": semantic_drain.SCHEMA_VERSION, "technical_status": "complete",
            "model": jev.JEV_MODEL, "registry": jev.REGISTRY_VERSION}
    meta_change(meta)
    verdicts = {name: {"noul": 0.9, "verdict": "MATCH"} for name in jev.active_propositions(scfg)}
    db.artifact_add(semantic_drain.KIND_ASSESS, json.dumps({"target_message_id": 1, "verdicts": verdicts}),
                    project_id=1, message_id=1, model=jev.JEV_MODEL, meta=meta)
    return bundle["source_fingerprint"], meta.get("policy_fingerprint")


def test_assessment_without_policy_binding_is_reevaluated(tmp_path, monkeypatch):
    db = _seeded(tmp_path)
    cfg = _cfg("shadow", summary_mode="off", loop_mode="off")
    scfg = semantic_policy.runtime_config(cfg)[0]
    try:
        fp, _ = _assessment(db, scfg, meta_change=lambda meta: meta.pop("policy_fingerprint"))
        policy = semantic_policy.policy_fingerprint(scfg)
        # the legacy row never stands for the current policy
        assert semantic_store._primary_assessment_history(db.db, 1, 1, fp, policy) == (None, [])
        monkeypatch.setattr(semantic_drain, "primary_verdicts_consumed", lambda scfg: True)
        client = _FakeJev()
        result = semantic_drain.run_due(db, cfg, {"errors": []}, time.monotonic() + 300,
                                        jev_client=client, llm_fn=lambda _: None)
        assert result["failed"] == 0
        assert all(m.get("retry_reason") != "assess_scope_invalid" for m in result["job_metrics"])
        assert client.calls, "the target is evaluated again under the current policy"
        assessment, _ = semantic_store._primary_assessment_history(db.db, 1, 1, fp, policy)
        assert assessment is not None and assessment["meta"]["policy_fingerprint"] == policy
    finally:
        db.close()


@pytest.mark.parametrize("change", [
    lambda meta: meta.update(policy_fingerprint=""),
    lambda meta: meta.update(policy_fingerprint=None),
    lambda meta: meta.pop("fingerprint"),
])
def test_corrupt_assessment_binding_still_fails_the_job(tmp_path, monkeypatch, change):
    db = _seeded(tmp_path)
    cfg = _cfg("shadow", summary_mode="off", loop_mode="off")
    scfg = semantic_policy.runtime_config(cfg)[0]
    try:
        fp, _ = _assessment(db, scfg, meta_change=change)
        with pytest.raises(ValueError, match="semantic_assessment_binding_invalid"):
            semantic_store._primary_assessment_history(db.db, 1, 1, fp, semantic_policy.policy_fingerprint(scfg))
        monkeypatch.setattr(semantic_drain, "primary_verdicts_consumed", lambda scfg: True)
        client = _FakeJev()
        result = semantic_drain.run_due(db, cfg, {"errors": []}, time.monotonic() + 300,
                                        jev_client=client, llm_fn=lambda _: pytest.fail("must not call LLM"))
        assert result["failed"] == 1 and client.calls == []
        row = db.db.execute("SELECT state,reason_code FROM fetch_jobs WHERE kind='semantic'").fetchone()
        assert tuple(row) == ("failed", "assess_scope_invalid")
    finally:
        db.close()


# --- reason_code -----------------------------------------------------------

def _job(tmp_path, attempts=0):
    db = _ledger(tmp_path)
    db.save_messages([_message()])
    db.semantic_seed(1, [1], {"source": "history_import"})
    with db.db:
        db.db.execute("UPDATE fetch_jobs SET attempts=? WHERE kind='semantic'", (attempts,))
    row = db.db.execute("SELECT * FROM fetch_jobs WHERE kind='semantic'").fetchone()
    return db, row


def _state(db):
    return tuple(db.db.execute("SELECT state,reason_code FROM fetch_jobs WHERE kind='semantic'").fetchone())


@pytest.mark.parametrize("code,stored", [
    ("fact_extract_model", "fact_extract_model"),
    ("exception_ValueError", "exception"),
    ("llm_admission:held", "unclassified"),
    (None, "unclassified"),
    ("semantic_payload_invalid", "unclassified"),
    ("x" * 65, "unclassified"),
])
def test_failure_reason_code_is_a_bounded_label(code, stored):
    assert runtime.failure_reason_code(code) == stored


def test_transitions_write_reason_code_and_ordinary_ones_clear_it(tmp_path):
    db, row = _job(tmp_path)
    try:
        token = runtime.JobToken.from_row(row)
        with pytest.raises(ValueError, match="invalid_job_reason"):
            runtime.transition(db, token, "retry", reason_code="exception_ValueError")
        assert runtime.transition(db, token, "retry", max_attempts=3, reason_code="fact_extract_model")
        assert _state(db) == ("pending", "fact_extract_model")
        token = runtime.JobToken.from_row(db.db.execute("SELECT * FROM fetch_jobs WHERE kind='semantic'").fetchone())
        assert runtime.transition(db, token, "defer", retry_in=0)
        assert _state(db) == ("pending", None)
        assert runtime.transition(db, token, "retry", max_attempts=2, reason_code="fact_extract_model")
        assert _state(db) == ("failed", "fact_extract_model")
    finally:
        db.close()


def test_explicit_failed_transition_writes_reason(tmp_path):
    db, row = _job(tmp_path)
    try:
        assert runtime.transition(db, runtime.JobToken.from_row(row), "failed", reason_code="attempt_limit")
        assert _state(db) == ("failed", "attempt_limit")
    finally:
        db.close()


@pytest.fixture
def drain_cfg(monkeypatch):
    monkeypatch.setattr(semantic_drain, "primary_verdicts_consumed", lambda scfg: True)
    return _cfg("shadow", summary_mode="off", loop_mode="off")


def test_attempt_overflow_writes_reason(tmp_path, drain_cfg):
    db, _ = _job(tmp_path, attempts=99)
    try:
        semantic_drain.run_due(db, drain_cfg, {"errors": []}, time.monotonic() + 300,
                               jev_client=_FakeJev(), llm_fn=lambda _: pytest.fail("must not call LLM"))
        assert _state(db) == ("failed", "attempt_limit")
    finally:
        db.close()


def test_exception_reaching_the_limit_writes_reason(tmp_path, drain_cfg, monkeypatch):
    db, _ = _job(tmp_path, attempts=0)
    try:
        def boom(*args, **kwargs):
            raise KeyError("synthetic")

        monkeypatch.setattr(semantic_drain, "_process_job", boom)
        monkeypatch.setattr(runtime, "attempt_limit", lambda payload: 1)
        semantic_drain.run_due(db, drain_cfg, {"errors": []}, time.monotonic() + 300, jev_client=_FakeJev())
        assert _state(db) == ("failed", "exception")
    finally:
        db.close()


@pytest.mark.parametrize("status,code,expected", [
    ("failed", "assess_scope_invalid", ("failed", "assess_scope_invalid")),
    ("retry", "fact_extract_model", ("failed", "fact_extract_model")),
])
def test_apply_job_status_writes_reason_of_failure(tmp_path, status, code, expected):
    import semantic_drain_accounting
    db, row = _job(tmp_path, attempts=2)
    try:
        out = {"done": 0, "deferred": 0, "failed": 0}
        semantic_drain_accounting._apply_job_status(
            db, runtime.JobToken.from_row(row), 3, status, False, out, reason_code=code)
        assert _state(db) == expected
    finally:
        db.close()


def test_revive_clears_reason_and_keeps_payload_invalid_out(tmp_path):
    db, row = _job(tmp_path, attempts=2)
    try:
        runtime.transition(db, runtime.JobToken.from_row(row), "retry", max_attempts=3,
                           reason_code="fact_extract_model")
        assert _state(db) == ("failed", "fact_extract_model")
        assert semantic_drain.revive_failed(db, time.time() + semantic_drain.REVIVE_COOLDOWN_S + 1)["revived"] == 1
        assert _state(db) == ("pending", None)
        with db.db:
            db.db.execute("UPDATE fetch_jobs SET state='failed',reason_code='semantic_payload_invalid'")
        assert semantic_drain.revive_failed(db, time.time() + 2 * semantic_drain.REVIVE_COOLDOWN_S)["revived"] == 0
        assert _state(db) == ("failed", "semantic_payload_invalid")
    finally:
        db.close()


def test_reseed_clears_reason_only_when_pending_again(tmp_path):
    db, row = _job(tmp_path, attempts=runtime.DEFAULT_ATTEMPT_LIMIT - 1)
    try:
        runtime.transition(db, runtime.JobToken.from_row(row), "retry",
                           reason_code="fact_extract_model")
        # the same exhausted input stays failed with its cause
        db.semantic_seed(1, [1], {"source": "history_import"})
        assert _state(db) == ("failed", "fact_extract_model")
        # an input change makes it pending: the old cause no longer applies
        db.save_messages([_message(body="明日からカロナール200mgに変更します。")])
        db.semantic_seed(1, [1], {"source": "history_import"})
        assert _state(db) == ("pending", None)
    finally:
        db.close()


def test_health_reports_failed_semantic_reasons(tmp_path):
    import health_report
    db, row = _job(tmp_path, attempts=2)
    try:
        runtime.transition(db, runtime.JobToken.from_row(row), "retry", max_attempts=3,
                           reason_code="fact_extract_model")
        items = health_report._attention_items(db.db, time.time(),
                                               {"attempts_unsettled": 0, "oldest_unsettled_age_s": None},
                                               lambda: 5.0)
        assert items["failed_jobs_24h"] == {"semantic": 1}
        assert items["failed_semantic_reasons_24h"] == {"fact_extract_model": 1}
    finally:
        db.close()

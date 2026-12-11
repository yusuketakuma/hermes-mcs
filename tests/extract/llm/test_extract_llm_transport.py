"""Synthetic extract llm transport contracts with isolated shared fixtures."""
import extract_llm_engine
import extract_llm_errors
import extract_llm_provider
import extract_llm_runner
import extract_schema
import json
import time
import pytest
import extract_llm
from extract_testkit import _ledger, _message
from extract_llm_testkit import _Opener as _Opener, _http_error as _http_error, _request_from_opener as _request_from_opener


def test_probe_prefers_schema_then_caches(monkeypatch):
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    op = _Opener({"schema": "ok"})
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(op))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    assert extract_llm._probe_format() == "schema"
    assert extract_llm._probe_format() == "schema"
    assert len(op.calls) == 1          # probed once per process


def test_probe_cache_is_per_endpoint_and_model(monkeypatch):
    import local_llm
    monkeypatch.setattr(extract_llm_provider, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, "_FMT_TS", 0.0)
    target_a = ("http://synthetic-a", "model-a")
    target_b = ("http://synthetic-b", "model-b")
    current = [target_a]
    calls = []
    monkeypatch.setattr(extract_llm_provider, "_resolved_llm", lambda: current[0])
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)

    def probe(endpoint, model, *args, **kwargs):
        calls.append((endpoint, model))
        return "schema" if (endpoint, model) == target_a else "plain"

    monkeypatch.setattr(local_llm, "probe_format", probe)
    assert extract_llm_provider._probe_format() == "schema"
    assert extract_llm_provider._probe_format() == "schema"
    current[0] = target_b
    assert extract_llm_provider._probe_format() == "plain"
    current[0] = target_a
    assert extract_llm_provider._probe_format() == "schema"
    assert calls == [target_a, target_b]



def test_format_downgrade_does_not_change_another_target(monkeypatch):
    import local_llm
    target_a = ("http://synthetic-a", "model-a")
    target_b = ("http://synthetic-b", "model-b")
    now = time.monotonic()
    monkeypatch.setattr(extract_llm_provider, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, "_FMT_TS", 0.0)
    monkeypatch.setattr(extract_llm_provider, "_FMT_CACHE", {
        target_a: ("schema", now), target_b: ("schema", now)})
    current = [target_b]
    monkeypatch.setattr(extract_llm_provider, "_resolved_llm", lambda: current[0])
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)

    def chat(prompt, **kwargs):
        rf = kwargs.get("response_format")
        if rf is not None and rf.get("type") == "json_schema":
            return {"text": None, "finish_reason": None, "usage": None, "status": 400}
        return {"text": "{}", "finish_reason": "stop", "usage": {}, "status": 200}

    monkeypatch.setattr(local_llm, "chat", chat)
    assert extract_llm_provider._llm_call("synthetic prompt") == {}
    assert extract_llm_provider._FMT_CACHE[target_b][0] == "object"
    current[0] = target_a
    monkeypatch.setattr(local_llm, "probe_format",
                        lambda *args, **kwargs: pytest.fail("target A must stay cached"))
    assert extract_llm_provider._probe_format() == "schema"
    assert extract_llm_provider._FMT_CACHE[target_a][0] == "schema"



def test_probe_falls_back_schema_to_object(monkeypatch):
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    op = _Opener({"schema": 400, "object": "ok"})
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(op))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    assert extract_llm._probe_format() == "object"


def test_probe_all_rejected_means_plain(monkeypatch):
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    op = _Opener({"schema": 422, "object": 400})
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(op))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    assert extract_llm._probe_format() == "plain"


def test_probe_transport_death_stays_unprobed_no_raise(monkeypatch):
    """A probe send that died in transport left its completion
    unconfirmed — it is unobserved like a refused connection, never a
    cached "plain" verdict."""
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)

    class Down:
        def open(self, req, timeout=None):
            raise OSError("conn reset")

    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(Down()))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    assert extract_llm._probe_format() is None
    assert extract_llm_provider._FMT_MODE is None


def test_extract_sends_response_format_when_supported(monkeypatch):
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    op = _Opener({"schema": "ok"})
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(op))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    extract_llm.llm_extract("本文")
    extract_req = op.calls[-1]
    assert extract_req["response_format"]["type"] == "json_schema"
    assert extract_req["response_format"]["json_schema"] \
        == extract_schema.SCHEMA


def test_extract_degrades_mid_run_on_format_reject(monkeypatch):
    """Probe says schema OK but the real call gets 400 (server swap) —
    degrade to plain once and retry, don't fail the message."""
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    state = {"degraded": False}

    class Swap:
        def __init__(self):
            self.calls = []

        def open(self, req, timeout=None):
            import io
            data = json.loads(req.data.decode())
            self.calls.append(data)
            if data.get("response_format", {}).get("type") \
                    == "json_schema" and len(self.calls) > 1 \
                    and not state["degraded"]:
                state["degraded"] = True
                raise _http_error(400)
            return io.BytesIO(json.dumps(
                {"choices": [{"message":
                              {"content": '{"symptoms":[],"summary":"ok"}'}, "finish_reason": "stop"}]}
            ).encode())

    op = Swap()
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(op))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    out = extract_llm.llm_extract("本文")
    assert out == {"symptoms": [], "summary": "ok"}
    # degrade is ONE rung on the ladder — schema -> object, not
    # straight to plain
    assert extract_llm_provider._FMT_MODE == "object"
    # probe(schema) + rejected schema call + retried object call
    assert len(op.calls) == 3


def test_chunked_full_coverage_and_merge(monkeypatch):
    """A >3000-char body is covered in full; outputs merge
    deterministically (progression-preserving dedup, last-vitals,
    any-high urgency, no partial summary)."""
    # vitals need their labelled numbers in the body — the vitals guard
    # anchors each key to the label nearest its value (脈は80 -> hr)
    part_a = "あ" * 2500 + "脈は80"
    part_b = "い" * 600 + "脈は90 SpO2は95" + "い" * 580
    body = part_a + "\n" + part_b
    seen_bodies = []

    def fake_call(prompt, **_ignored):
        # rsplit — the few-shot examples also contain a 対象本文: block;
        # the REAL target carries the posted timestamp label (F09)
        tgt = prompt.rsplit(
            "対象本文(投稿日時: 不明):\n<<<\n", 1)[1].rsplit(
            "\n>>>\nJSON:", 1)[0]
        seen_bodies.append(tgt)
        if tgt.startswith("あ"):
            return {"meds": [{"name": "薬A", "action": "stop"}],
                    "symptoms": [{"text": "発熱", "status": "new"}],
                    "vitals": {"hr": 80}, "urgency": "routine",
                    "summary": "前半の要約"}
        return {"meds": [{"name": "薬A", "action": "start"},
                         {"name": "薬B"}],
                "symptoms": [{"text": "発熱", "status": "resolved"}],
                "vitals": {"hr": 90, "spo2": 95}, "urgency": "high",
                "urgency_evidence": ["脈は90"],
                "summary": "後半の要約"}

    monkeypatch.setattr(extract_llm, "_llm_call", fake_call)
    monkeypatch.setattr(extract_llm_engine, '_llm_call', extract_llm._llm_call)
    monkeypatch.setattr(extract_llm_runner, '_llm_call', extract_llm._llm_call)
    out = extract_llm.llm_extract(body)
    assert "".join(seen_bodies) == body      # full coverage, no drop
    # (name, subject, action) key — a stop AND a later start coexist
    assert [(m["name"], m["action"]) for m in out["meds"]] == [
        ("薬A", "stop"), ("薬A", "start"), ("薬B", None)]
    # Both reported states survive; source order alone must not erase history.
    assert out["symptoms"] == [
        {"text": "発熱", "negated": False, "status": "new", "unverified": True},
        {"text": "発熱", "negated": False, "status": "resolved", "unverified": True}]
    assert out["vitals"] == {"hr": 90.0, "spo2": 95.0}
    assert out["urgency"] == "high"
    # a part-summary must not masquerade as the whole message's gist
    assert "summary" not in out
    assert out["_chunks_total"] == 2


def test_chunk_failure_fails_message_not_partial(monkeypatch):
    """Any failed chunk fails the WHOLE message (None -> error path) —
    a partial artifact would gate re-extraction while looking complete."""
    body = "あ" * 2500 + "\n" + "い" * 1200
    calls = {"n": 0}

    def fake_call(prompt, **_ignored):
        calls["n"] += 1
        return {"symptoms": [], "summary": "ok"} if calls["n"] == 1 else None

    monkeypatch.setattr(extract_llm, "_llm_call", fake_call)
    monkeypatch.setattr(extract_llm_engine, '_llm_call', extract_llm._llm_call)
    monkeypatch.setattr(extract_llm_runner, '_llm_call', extract_llm._llm_call)
    assert extract_llm.llm_extract(body) is None
    assert calls["n"] == 2

    def all_fail(prompt, **_ignored):
        return None

    monkeypatch.setattr(extract_llm, "_llm_call", all_fail)
    monkeypatch.setattr(extract_llm_engine, '_llm_call', extract_llm._llm_call)
    monkeypatch.setattr(extract_llm_runner, '_llm_call', extract_llm._llm_call)
    assert extract_llm.llm_extract(body) is None


def test_chunk_deadline_defers_without_error(tmp_path, monkeypatch):
    """A deadline mid-chunk returns _DEFERRED — run_pending leaves the
    message pending WITHOUT writing an error artifact (budget
    exhaustion is not a retryable failure)."""
    monkeypatch.setattr(extract_llm, "_llm_call",
                        lambda prompt, **_ignored: {"symptoms": [], "summary": "ok"})
    monkeypatch.setattr(extract_llm_engine, '_llm_call', extract_llm._llm_call)
    monkeypatch.setattr(extract_llm_runner, '_llm_call', extract_llm._llm_call)
    body = "あ" * 2500 + "\n" + "い" * 1200
    # deadline between chunk 1 and chunk 2
    assert extract_llm.llm_extract(
        body, deadline=time.monotonic()) is extract_llm._DEFERRED

    db = _ledger(tmp_path)
    db.save_messages([_message(body=body)])
    monkeypatch.setattr(
        extract_llm, "llm_extract",
        lambda b, **_: extract_llm._DEFERRED)
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=30)
    assert res["done"] == 0 and res["failed"] == 0
    assert db.artifacts("extract_llm") == []   # no error row written
    db.close()


def test_parallel_workers_process_all_selected(tmp_path, monkeypatch):
    """workers>1 fans out llm_extract across threads; every selected
    message still lands exactly one current v2 artifact."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=i, body=f"本文{i}") for i in range(1, 6)])
    monkeypatch.setattr(extract_llm, "_probe_format", lambda **kw: "plain")
    monkeypatch.setattr(extract_llm_provider, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm_runner, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": f"s:{body}"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=30, workers=3)
    assert res["done"] == 5 and res["failed"] == 0 and res["left"] == 0
    arts = db.artifacts("extract_llm")
    assert len(arts) == 5
    assert all(json.loads(a["meta"])["extract_version"] == extract_llm.EXTRACT_VERSION
               for a in arts)
    db.close()


def test_parallel_defer_reasons_are_per_worker_and_count_crashes(tmp_path, monkeypatch, capsys):
    import threading
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=i, body=f"本文{i}") for i in range(1, 4)])
    barrier = threading.Barrier(3, timeout=10)
    monkeypatch.setattr(extract_llm, "_probe_format", lambda **kw: "plain")
    monkeypatch.setattr(extract_llm_provider, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm_runner, '_probe_format', extract_llm._probe_format)

    def deferred(body, **kwargs):
        extract_llm._CALL_NOTES.defer_reason = {"本文1": "busy", "本文2": "admission"}.get(body)
        barrier.wait()
        if body == "本文3":
            raise RuntimeError("synthetic")
        return extract_llm._DEFERRED

    monkeypatch.setattr(extract_llm, "llm_extract", deferred)
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    result = extract_llm.run_pending(db, limit=10, budget_s=30, workers=3)
    assert result["deferred"] == 3
    assert result["defer_reasons"] == {"busy": 1, "admission": 1, "worker_error": 1}
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    failure = next(event for event in events if event.get("event") == "extract_worker_error")
    assert type(failure["ts"]) is float and type(failure["pid"]) is int
    assert failure["error"] == "RuntimeError" and "synthetic" not in json.dumps(failure)
    assert db.artifacts("extract_llm") == []
    db.close()


@pytest.mark.parametrize("kind,status,reason", [
    ("busy", None, "busy"), ("not_sent", None, "not_sent"),
    ("unreachable", None, "endpoint_down"), (None, 503, "endpoint_down"),
])
def test_local_defer_reason_matches_observed_transport(monkeypatch, kind, status, reason):
    monkeypatch.setattr(extract_llm, "_probe_format", lambda **kw: "plain")
    monkeypatch.setattr(extract_llm_provider, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm_runner, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm.local_llm, "admission_enabled", lambda: False)

    def call(*args, **kwargs):
        if kind:
            kwargs["error_out"]["kind"] = kind
        return {"status": status} if status else None

    monkeypatch.setattr(extract_llm.local_llm, "chat", call)
    extract_llm._CALL_NOTES.defer_reason = None
    assert extract_llm._llm_call("synthetic") is extract_llm._DEFERRED
    assert extract_llm._CALL_NOTES.defer_reason == reason


def test_parallel_workers_keep_fail_count_and_backoff(tmp_path,
                                                      monkeypatch):
    """A None result in the parallel path still writes the error row —
    the serial commit loop is unchanged."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=i, body=f"本文{i}") for i in range(1, 4)])
    monkeypatch.setattr(extract_llm, "_probe_format", lambda **kw: "plain")
    monkeypatch.setattr(extract_llm_provider, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm_runner, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm, "_llm_up", lambda **kw: True)
    monkeypatch.setattr(extract_llm_runner, '_llm_up', extract_llm._llm_up)
    monkeypatch.setattr(
        extract_llm, "llm_extract",
        lambda body, **_: None if body == "本文2" else {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=30, workers=3)
    assert res["done"] == 2 and res["failed"] == 1
    err = db.db.execute(
        "SELECT meta FROM artifacts WHERE kind='extract_llm' "
        "AND message_id=2").fetchone()
    assert json.loads(err["meta"])["error"] is True
    db.close()


def test_parallel_endpoint_down_keeps_later_successes(tmp_path,
                                                     monkeypatch):
    """Endpoint-down must not discard already-computed parallel results.
    pool.map materializes every result before the commit loop, so a
    None followed by successes must still persist the successes; only
    the error-row writes are skipped (the message stays pending instead
    of burning an attempt on an outage)."""
    db = _ledger(tmp_path)
    # the failing message sorts first (posted_at_ts DESC), so a `break`
    # would drop the two already-computed successes behind it
    db.save_messages([
        _message(mid=1, body="本文1", posted_at="2026-09-20T00:00:00+09:00"),
        _message(mid=2, body="本文2"),
        _message(mid=3, body="本文3")])
    monkeypatch.setattr(extract_llm, "_probe_format", lambda **kw: "plain")
    monkeypatch.setattr(extract_llm_provider, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm_runner, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm, "_llm_up", lambda **kw: False)
    monkeypatch.setattr(extract_llm_runner, '_llm_up', extract_llm._llm_up)
    monkeypatch.setattr(
        extract_llm, "llm_extract",
        lambda body, **_: None if body == "本文1" else {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=30, workers=3)
    assert res["done"] == 2 and res["failed"] == 1
    arts = {a["message_id"] for a in db.artifacts("extract_llm")}
    assert arts == {2, 3}
    db.close()


def test_unreachable_endpoint_defers_not_fails(tmp_path, monkeypatch):
    """Connection-refused (server down/starting) defers the message like
    a deadline expiry — no error row, no attempt burned, and the batch
    reports `deferred` so the drainer can back off. Distinct from a
    completed-but-bad response, which still fails normally."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="本文1")])
    monkeypatch.setattr(extract_llm, "_probe_format", lambda **kw: "plain")
    monkeypatch.setattr(extract_llm_provider, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm_runner, '_probe_format', extract_llm._probe_format)

    def _down(prompt, **kw):
        kw["error_out"]["kind"] = "unreachable"
        return
    monkeypatch.setattr(extract_llm.local_llm, "chat", _down)
    assert extract_llm.llm_extract("本文1") is extract_llm._DEFERRED

    res = extract_llm.run_pending(db, limit=10, budget_s=30)
    assert res["done"] == 0 and res["failed"] == 0
    assert res["deferred"] == 1
    assert db.artifacts("extract_llm") == []
    db.close()


def test_loading_server_defers_not_fails(tmp_path, monkeypatch):
    """A 503 (llama-server still loading after its daily restart) did no
    work either — defer like a refused connection."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="本文1")])
    monkeypatch.setattr(extract_llm, "_probe_format", lambda **kw: "plain")
    monkeypatch.setattr(extract_llm_provider, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm_runner, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm, "_llm_up", lambda **kw: True)
    monkeypatch.setattr(extract_llm_runner, '_llm_up', extract_llm._llm_up)
    monkeypatch.setattr(extract_llm.local_llm, "chat", lambda prompt, **kw: {
        "text": None, "finish_reason": None, "usage": None, "status": 503})
    res = extract_llm.run_pending(db, limit=10, budget_s=120)
    assert res["done"] == 0 and res["failed"] == 0
    assert res["deferred"] == 1
    db.close()


def test_transport_error_still_fails(tmp_path, monkeypatch):
    """A non-refused transport failure (e.g. a timeout that consumed
    real server work) is NOT deferred — it stays on the normal failure
    path so attempts still bound a systematically stuck message."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="本文1")])
    monkeypatch.setattr(extract_llm, "_probe_format", lambda **kw: "plain")
    monkeypatch.setattr(extract_llm_provider, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm_runner, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm, "_llm_up", lambda **kw: True)
    monkeypatch.setattr(extract_llm_runner, '_llm_up', extract_llm._llm_up)

    def _timeout(prompt, **kw):
        kw["error_out"]["kind"] = "transport"
        return
    monkeypatch.setattr(extract_llm.local_llm, "chat", _timeout)
    # budget above the doomed-call floor so the call actually fires
    res = extract_llm.run_pending(db, limit=10, budget_s=120)
    assert res["done"] == 0 and res["failed"] == 1
    assert res["deferred"] == 0
    db.close()


def test_chunk_checkpoint_resumes_without_reinference(tmp_path, monkeypatch):
    """F14: a message interrupted mid-chunk resumes from its durable
    checkpoint — completed chunks are never re-inferred."""
    db = _ledger(tmp_path)
    db.save_messages([_message(body="あ" * 2500 + "\n" + "い" * 1200)])
    calls = []

    def fake_call(prompt, **_):
        calls.append(1)
        return {"symptoms": [], "summary": "x"} if len(calls) == 1 \
            else extract_llm._DEFERRED

    monkeypatch.setattr(extract_llm, "_llm_call", fake_call)
    monkeypatch.setattr(extract_llm_engine, '_llm_call', extract_llm._llm_call)
    monkeypatch.setattr(extract_llm_runner, '_llm_call', extract_llm._llm_call)
    r = extract_llm.run_pending(db, limit=5, budget_s=60)
    assert r["deferred"] == 1 and r["done"] == 0
    assert db.db.execute(
        "SELECT count(*) FROM artifacts WHERE kind='extract_llm_chunk'"
    ).fetchone()[0] == 1

    calls.clear()
    monkeypatch.setattr(
        extract_llm, "_llm_call",
        lambda p, **_: calls.append(1) or {"symptoms": [], "summary": "y"})
    monkeypatch.setattr(extract_llm_engine, '_llm_call', extract_llm._llm_call)
    monkeypatch.setattr(extract_llm_runner, '_llm_call', extract_llm._llm_call)
    r = extract_llm.run_pending(db, limit=5, budget_s=60)
    assert r["done"] == 1
    assert len(calls) == 1
    assert db.db.execute(
        "SELECT count(*) FROM artifacts WHERE kind='extract_llm_chunk'"
    ).fetchone()[0] == 0
    assert db.db.execute(
        "SELECT count(*) FROM fetch_jobs WHERE kind='extract_claim'"
    ).fetchone()[0] == 0
    db.close()


def test_doomed_call_defers_before_firing(monkeypatch):
    """A call whose remaining budget is under need_s never reaches the
    transport — decode killed by the deadline would be pure waste; the
    row simply stays pending."""
    calls = []
    monkeypatch.setattr(extract_llm.local_llm, "chat",
                        lambda *a, **kw: calls.append(1) or {"text": "{}"})
    # "schema" short-circuits the capability probe entirely
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "schema")
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    d = extract_llm._llm_call("prompt",
                              deadline=time.monotonic() + 30,
                              need_s=90)
    assert d is extract_llm._DEFERRED and not calls
    # above the floor the call fires normally
    monkeypatch.setattr(
        extract_llm.local_llm, "chat",
        lambda *a, **kw: calls.append(1)
        or {"text": '{"summary":"x"}', "finish_reason": "stop",
            "usage": None, "timings": None, "status": 200})
    d = extract_llm._llm_call("prompt",
                              deadline=time.monotonic() + 95,
                              need_s=90)
    assert isinstance(d, dict) and len(calls) == 1


def test_llm_extract_short_budget_defers_without_call(tmp_path, monkeypatch):
    """run_pending leaves the row pending when the budget cannot fit
    even one extraction call — no doomed generation is started."""
    db = _ledger(tmp_path)
    db.ensure_patient(1)
    db.save_messages([_message(mid=1)])
    calls = []
    monkeypatch.setattr(extract_llm.local_llm, "chat",
                        lambda *a, **kw: calls.append(1) or {"text": "{}"})
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "schema")
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    res = extract_llm.run_pending(db, limit=5, budget_s=10)
    assert res["deferred"] == 1 and res["done"] == 0 and not calls
    # and the row is still extractable — nothing was marked failed
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "s"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=5, budget_s=200)
    assert res["done"] == 1
    db.close()


def test_degrade_retry_respects_need_floor(monkeypatch):
    """A format-degrade retry is still a full generation — the loop
    gate applies need_s so a 4xx cannot re-fire a call that can no
    longer finish before the deadline."""
    now = [10_000.0]
    monkeypatch.setattr(extract_llm.time, "monotonic", lambda: now[0])
    calls = []

    def _chat(*a, **kw):
        calls.append(1)
        now[0] += 10                       # the round-trip ate 10s
        return {"status": 400, "text": "", "usage": None,
                "timings": None}
    monkeypatch.setattr(extract_llm.local_llm, "chat", _chat)
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "schema")
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    d = extract_llm._llm_call("p", deadline=now[0] + 95, need_s=90)
    # entry gate passes (95 >= 90) -> 400 -> degrade -> loop gate:
    # 95-10 = 85 < 90 -> deferred after ONE call, not a ladder burn
    assert d is extract_llm._DEFERRED and len(calls) == 1


def test_probe_deadline_reserves_body_floor(monkeypatch):
    """The format probe's deadline stops need_s short of the caller's
    — the format check cannot spend the time the body call needs."""
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    seen = {}

    def probe(deadline=None, **kw):
        seen["deadline"] = deadline
        return "plain"

    monkeypatch.setattr(extract_llm_provider, "_probe_format", probe)
    op = _Opener({"plain": "ok"})
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(op))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    deadline = time.monotonic() + 200
    extract_llm._llm_call("prompt", deadline=deadline, need_s=75)
    assert seen["deadline"] == pytest.approx(deadline - 75)


def test_llm_call_defers_before_probe_when_floor_unmet(monkeypatch):
    """Less than the body floor left defers before the probe fires —
    zero probe sends, zero body sends."""
    monkeypatch.setattr(extract_llm_provider, "_probe_format",
                        lambda **kw: pytest.fail("probed without budget"))
    op = _Opener({"plain": "ok"})
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(op))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    assert extract_llm._llm_call(
        "prompt", deadline=time.monotonic() + 50, need_s=75) \
        is extract_llm._DEFERRED
    assert op.calls == []


def test_unconfirmed_probe_fails_with_transport_evidence(monkeypatch):
    """A probe send that died in transport consumed real work — the call
    fails like a sent body timeout (never a not-sent defer), records the
    endpoint evidence for the runner breaker, sends zero body requests
    and caches no plain verdict."""
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)

    class Down:
        def __init__(self):
            self.calls = 0
            self.methods = []

        def open(self, req, timeout=None):
            self.calls += 1
            self.methods.append(req.get_method())
            raise OSError("reset by peer")

    down = Down()
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(down))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    extract_llm._CALL_NOTES.transport = None
    extract_llm._CALL_NOTES.transport_at = None
    assert extract_llm._llm_call(
        "prompt", deadline=time.monotonic() + 200, need_s=75) is None
    # one probe send, zero body sends — the GET is the /slots contention
    # observation that follows a transport failure, not a body request
    assert down.methods.count("POST") == 1
    assert down.calls == len(down.methods)
    assert extract_llm_provider._FMT_MODE is None
    assert extract_llm._CALL_NOTES.transport == "transport"
    assert isinstance(extract_llm._CALL_NOTES.transport_at, float)


def test_probe_and_body_share_one_turn_slot(tmp_path, monkeypatch):
    """Probe and body run under one held turn: both sends carry the same
    physical id_slot instead of re-queueing for a fresh one."""
    import local_llm
    monkeypatch.setenv(local_llm.TURN_LOCK_ENV, str(tmp_path / "turn.lock"))
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    op = _Opener({"schema": "ok"})
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(op))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    extract_llm._llm_call("prompt", deadline=time.monotonic() + 200, need_s=75)
    assert len(op.calls) >= 2
    assert op.calls[0]["id_slot"] == op.calls[-1]["id_slot"]


def test_parallel_warmup_probe_reserves_body_floor(tmp_path, monkeypatch):
    """The pre-fan-out format warm-up stops _MIN_CALL_S short of the run
    deadline so the workers' body calls keep their floor."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=i, body=f"本文{i}") for i in range(1, 4)])
    deadlines = []

    def probe(**kw):
        deadlines.append(kw.get("deadline"))
        return "plain"

    monkeypatch.setattr(extract_llm, "_probe_format", probe)
    monkeypatch.setattr(extract_llm_provider, '_probe_format', extract_llm._probe_format)
    monkeypatch.setattr(extract_llm_runner, '_probe_format', probe)
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    extract_llm.run_pending(db, limit=10, budget_s=120, workers=2)
    assert deadlines and deadlines[0] is not None
    floor = extract_llm_runner._MIN_CALL_S
    assert time.monotonic() < deadlines[0] \
        <= time.monotonic() + 120 - floor + 1
    db.close()


def test_stale_cached_format_still_defers_on_unconfirmed_probe(monkeypatch):
    """A stale "object" cache must not wave the body through when the
    re-probe dies in transport: the unconfirmed run is no verdict, the
    body never sends and the stale entry is left for the next probe."""
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "object")
    monkeypatch.setattr(extract_llm, "_FMT_TS", 0.0)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', "object")
    monkeypatch.setattr(extract_llm_provider, '_FMT_TS', 0.0)

    class Down:
        def __init__(self):
            self.calls = 0
            self.methods = []

        def open(self, req, timeout=None):
            self.calls += 1
            self.methods.append(req.get_method())
            raise OSError("reset by peer")

    down = Down()
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(down))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    extract_llm._CALL_NOTES.transport = None
    extract_llm._CALL_NOTES.transport_at = None
    assert extract_llm._llm_call(
        "prompt", deadline=time.monotonic() + 200, need_s=75) is None
    # probe send only — zero body sends (the GET is the /slots contention
    # observation after a transport failure, not a body request)
    assert down.methods.count("POST") == 1
    assert extract_llm_provider._FMT_MODE == "object"   # stale, unconfirmed
    assert extract_llm._CALL_NOTES.transport == "transport"


def test_probe_503_defers_as_endpoint_down(monkeypatch):
    """A probe answered 503 (server still loading) is an endpoint outage,
    not a format verdict: the call defers with endpoint evidence and the
    body never sends."""
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', extract_llm._FMT_MODE)
    op = _Opener({"schema": 503})
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(op))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    extract_llm._CALL_NOTES.transport = None
    extract_llm._CALL_NOTES.transport_at = None
    extract_llm._CALL_NOTES.defer_reason = None
    assert extract_llm._llm_call(
        "prompt", deadline=time.monotonic() + 200, need_s=75) \
        is extract_llm._DEFERRED
    assert op.calls and all(
        c.get("max_tokens") == 20 for c in op.calls)   # probe sends only
    assert extract_llm._CALL_NOTES.transport == "unavailable"
    assert extract_llm._CALL_NOTES.defer_reason == "endpoint_down"


def test_format_downgrade_retry_releases_held_turn(monkeypatch):
    """The held turn covers probe+first body only: a 4xx format downgrade
    loops back through the ordinary per-send path, so the retry send runs
    with no enclosing _OWNED_TURN instead of reusing the stale slot."""
    import local_llm
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_TS', 0.0)

    def probe(deadline=None, error_out=None):
        extract_llm_provider._FMT_MODE = "object"
        extract_llm_provider._FMT_TS = time.monotonic()
        return "object"

    monkeypatch.setattr(extract_llm_provider, "_probe_format", probe)
    owned, formats = [], []

    def fake_chat(prompt, **kw):
        owned.append(local_llm._OWNED_TURN.get())
        formats.append(kw.get("response_format"))
        if len(formats) == 1:
            return {"status": 400, "text": "", "finish_reason": None}
        return {"status": 200, "text": '{"ok": true}',
                "finish_reason": "stop"}

    monkeypatch.setattr(local_llm, "chat", fake_chat)
    answer = extract_llm._llm_call(
        "prompt", deadline=time.monotonic() + 200, need_s=75)
    assert answer == {"ok": True}
    assert formats == [{"type": "json_object"}, None]  # object -> plain
    assert owned[0] is not None      # first body inside the held turn
    assert owned[1] is None          # downgrade retry acquired its own


@pytest.mark.parametrize("kind,status,sent,probe_runs", [
    # unreachable dies before the wire: breaker hears it, probe_runs not
    ("unreachable", None, False, 0),
    (None, 503, True, 1),
    ("transport", None, True, 1),
])
def test_warm_probe_outage_feeds_breaker_once(tmp_path, monkeypatch,
                                              kind, status, sent,
                                              probe_runs, capsys):
    """The pre-fan-out warm probe is a real inference run on the owner
    thread: its unreachable/503/transport outcome reaches the breaker
    exactly once. Workers defer before any call so every observation
    counted here is the warm probe's own."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=i, body=f"本文{i}") for i in range(1, 4)])
    failures, successes = [], []

    def warm(deadline=None, error_out=None):
        if error_out is not None:
            if kind:
                error_out["kind"] = kind
            if status:
                error_out["status"] = status
            if sent:
                error_out["sent"] = True
        return None

    monkeypatch.setattr(extract_llm_runner, "_probe_format", warm)
    monkeypatch.setattr(extract_llm_provider, "_probe_format",
                        lambda **kw: "plain")
    monkeypatch.setattr(extract_llm, "_probe_format",
                        extract_llm_provider._probe_format)
    monkeypatch.setattr(extract_llm_runner, "circuit_failure",
                        lambda _db: failures.append(1))
    monkeypatch.setattr(extract_llm_runner, "circuit_success",
                        lambda _db: successes.append(1))
    # silent workers: a deferred row carries no transport note, so the
    # breaker can only have heard the warm probe
    monkeypatch.setattr(extract_llm_runner, "llm_extract",
                        lambda *a, **k: extract_llm._DEFERRED)
    res = extract_llm.run_pending(db, limit=10, budget_s=200, workers=2)
    assert failures == [1]
    assert successes == []
    assert res["failed"] == 0
    assert (res["llm_calls"] or {}).get("probe_runs", 0) == probe_runs
    db.close()


def test_warm_probe_answered_resets_breaker(tmp_path, monkeypatch):
    """A warm probe that returns a verdict proves the endpoint alive —
    the observation resets the streak like any answered call. Only a
    real 200 answer carries the answered flag; workers defer silently
    so the single success is the warm probe's own."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=i, body=f"本文{i}") for i in range(1, 3)])
    failures, successes = [], []

    def warm(deadline=None, error_out=None):
        extract_llm_provider._FMT_MODE = "plain"
        extract_llm_provider._FMT_TS = time.monotonic()
        if error_out is not None:
            error_out["sent"] = True
            error_out["answered"] = True
        return "plain"

    monkeypatch.setattr(extract_llm_runner, "_probe_format", warm)
    monkeypatch.setattr(extract_llm_provider, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm, "_probe_format", warm)
    monkeypatch.setattr(extract_llm_runner, "circuit_failure",
                        lambda _db: failures.append(1))
    monkeypatch.setattr(extract_llm_runner, "circuit_success",
                        lambda _db: successes.append(1))
    monkeypatch.setattr(extract_llm_runner, "llm_extract",
                        lambda *a, **k: extract_llm._DEFERRED)
    res = extract_llm.run_pending(db, limit=10, budget_s=200, workers=2)
    assert successes == [1]
    assert failures == []
    assert res["failed"] == 0
    assert res["llm_calls"]["probe_runs"] == 1
    db.close()


def test_warm_probe_busy_never_reaches_wire_observation(tmp_path, monkeypatch):
    """A busy/unsent warm probe consumed no endpoint work — the breaker
    hears nothing and the workers still run their own calls."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=i, body=f"本文{i}") for i in range(1, 3)])
    failures = []

    def warm(deadline=None, error_out=None):
        if error_out is not None:
            error_out["kind"] = "busy"
        return None

    monkeypatch.setattr(extract_llm_runner, "_probe_format", warm)
    monkeypatch.setattr(extract_llm_provider, "_probe_format",
                        lambda **kw: "plain")
    monkeypatch.setattr(extract_llm, "_probe_format",
                        extract_llm_provider._probe_format)
    monkeypatch.setattr(extract_llm_runner, "circuit_failure",
                        lambda _db: failures.append(1))
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract',
                        extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=200, workers=2)
    assert failures == []
    assert res["done"] == 2
    assert (res["llm_calls"] or {}).get("probe_runs", 0) == 0   # busy never hit the wire
    db.close()


@pytest.mark.parametrize("budget_s,warm_calls", [(76, 0), (80, 1)])
def test_warm_probe_needs_body_floor_plus_probe_margin(
        tmp_path, monkeypatch, budget_s, warm_calls):
    """Below _MIN_CALL_S + PROBE_TURN_MIN_S the warm probe may not POST
    at all — the same floor+margin contract a body call's probe obeys.
    At the gate it runs once before fan-out."""
    import local_llm
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=i, body=f"本文{i}") for i in range(1, 3)])
    probes = []

    def warm(deadline=None, error_out=None):
        probes.append(1)
        if error_out is not None:
            error_out["sent"] = True
            error_out["answered"] = True
        return "plain"

    gate = extract_llm_runner._MIN_CALL_S + local_llm.PROBE_TURN_MIN_S
    assert budget_s in (gate - 1, gate + 3)
    monkeypatch.setattr(extract_llm_runner, "_probe_format", warm)
    monkeypatch.setattr(extract_llm_provider, "_probe_format",
                        lambda **kw: "plain")
    monkeypatch.setattr(extract_llm, "_probe_format",
                        extract_llm_provider._probe_format)
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract',
                        extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=budget_s,
                                  workers=2)
    assert len(probes) == warm_calls
    assert res["done"] == 2
    db.close()


class _ProbeOpener:
    """Scripted probe replies per response_format: (status, content)."""

    def __init__(self, by_mode):
        self.by_mode = by_mode

    def open(self, req, timeout=None):
        import io
        data = json.loads(req.data.decode())
        rf = data.get("response_format") or {}
        mode = ("schema" if rf.get("type") == "json_schema"
                else "object" if rf.get("type") == "json_object"
                else "plain")
        status, content = self.by_mode.get(mode, (200, '{"ok":true}'))
        if status != 200:
            raise _http_error(status)
        return io.BytesIO(json.dumps(
            {"choices": [{"message": {"content": content},
                          "finish_reason": "stop"}]}).encode())


@pytest.mark.parametrize("by_mode,failures,successes", [
    # a pure format-rejection streak proves the endpoint alive
    ({"schema": (400, ""), "object": (400, "")}, [], [1]),
    # a completed answer that fails the format verify is still alive
    ({"schema": (200, "not json"), "object": (200, "not json")}, [], [1]),
    # server errors and unusable 200s are endpoint trouble
    ({"schema": (500, ""), "object": (500, "")}, [1], []),
    ({"schema": (200, ""), "object": (200, "")}, [1], []),
    # a rejection beside an unusable 200 is not a pure rejection streak
    ({"schema": (400, ""), "object": (200, "")}, [1], []),
    ({"schema": (200, ""), "object": (400, "")}, [1], []),
])
def test_warm_probe_real_format_run_observes_endpoint_health(
        tmp_path, monkeypatch, by_mode, failures, successes):
    """The warm observation runs the REAL probe_format against a
    synthetic request_fn — format selection and endpoint health stay
    separate, so stubbing the success flag cannot hide the skew."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=i, body=f"本文{i}") for i in range(1, 3)])
    seen_failures, seen_successes = [], []
    op = _ProbeOpener(by_mode)

    monkeypatch.setattr(extract_llm_provider, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, "_FMT_TS", 0.0)
    monkeypatch.setattr(extract_llm_provider, "_opener_request",
                        _request_from_opener(op))
    monkeypatch.setattr(extract_llm_runner, "circuit_failure",
                        lambda _db: seen_failures.append(1))
    monkeypatch.setattr(extract_llm_runner, "circuit_success",
                        lambda _db: seen_successes.append(1))
    # silent workers: every breaker observation is the warm probe's own
    monkeypatch.setattr(extract_llm_runner, "llm_extract",
                        lambda *a, **k: extract_llm._DEFERRED)
    res = extract_llm.run_pending(db, limit=10, budget_s=200, workers=2)
    assert seen_failures == failures
    assert seen_successes == successes
    assert res["failed"] == 0
    assert res["llm_calls"]["probe_runs"] == 1
    db.close()


def test_sent_probe_counts_once_when_body_never_leaves(tmp_path, monkeypatch):
    """A probe that reached the wire then deferred (503 verdict) is
    probe-run evidence only: probe_runs counts it once and no body
    call is recorded."""
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_TS', 0.0)
    op = _Opener({"schema": 503, "object": 503})
    monkeypatch.setattr(extract_llm, "_opener_request", _request_from_opener(op))
    monkeypatch.setattr(extract_llm_errors, '_opener_request', extract_llm._opener_request)
    monkeypatch.setattr(extract_llm_provider, '_opener_request', extract_llm._opener_request)
    extract_llm._CALL_NOTES.transport = None
    extract_llm._CALL_NOTES.transport_at = None
    extract_llm._CALL_NOTES.defer_reason = None
    extract_llm_provider._note_list().clear()
    assert extract_llm._llm_call(
        "prompt", deadline=time.monotonic() + 200, need_s=75) \
        is extract_llm._DEFERRED
    summary = extract_llm_provider._integrity_summary(
        extract_llm_provider._note_list())
    assert summary["probe_runs"] == 1
    assert summary["calls"] == 0


def test_sent_probe_counts_once_when_floor_closes_after_probe(monkeypatch):
    """The probe consumed budget and the body floor closed before the
    first send: the sent probe still counts once, the body never does."""
    import local_llm
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_TS', 0.0)
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)
    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def probe(deadline=None, error_out=None):
        clock[0] += 5.0
        if error_out is not None:
            error_out["sent"] = True
            error_out["answered"] = True
        return "plain"

    monkeypatch.setattr(extract_llm_provider, "_probe_format", probe)
    monkeypatch.setattr(local_llm, "chat",
                        lambda *a, **k: pytest.fail("body sent under floor"))
    extract_llm_provider._note_list().clear()
    # 79s left, 75s floor: the probe's 5s leaves 74s — floor closed
    assert extract_llm._llm_call(
        "prompt", deadline=clock[0] + 79, need_s=75) is extract_llm._DEFERRED
    summary = extract_llm_provider._integrity_summary(
        extract_llm_provider._note_list())
    assert summary["probe_runs"] == 1
    assert summary["calls"] == 0


def test_sent_probe_counts_once_when_admission_refuses_body(monkeypatch):
    """With admission on, an admitted_chat slot refusal returns before
    any body send: the already-sent probe still counts exactly once."""
    import local_llm
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_TS', 0.0)
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: True)

    def probe(deadline=None, error_out=None):
        if error_out is not None:
            error_out["sent"] = True
            error_out["answered"] = True
        return "plain"

    monkeypatch.setattr(extract_llm_provider, "_probe_format", probe)
    monkeypatch.setattr(local_llm, "admitted_chat",
                        lambda *a, **k: {"admission": "slot_busy"})
    extract_llm._CALL_NOTES.defer_reason = None
    extract_llm_provider._note_list().clear()
    assert extract_llm._llm_call(
        "prompt", deadline=time.monotonic() + 200, need_s=75) \
        is extract_llm._DEFERRED
    summary = extract_llm_provider._integrity_summary(
        extract_llm_provider._note_list())
    assert summary["probe_runs"] == 1
    assert summary["calls"] == 0


def test_serial_run_skips_warm_probe(tmp_path, monkeypatch):
    """workers=1 never fans out, so the warm probe does not run at all —
    no extra inference call and no breaker observation from it."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="本文1")])
    warm_calls = []

    def warm(deadline=None, error_out=None):
        warm_calls.append(1)
        return "plain"

    monkeypatch.setattr(extract_llm_runner, "_probe_format", warm)
    monkeypatch.setattr(extract_llm_provider, "_probe_format",
                        lambda **kw: "plain")
    monkeypatch.setattr(extract_llm, "_probe_format",
                        extract_llm_provider._probe_format)
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract',
                        extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=200, workers=1)
    assert warm_calls == []
    assert res["done"] == 1
    db.close()


@pytest.mark.parametrize("admission", [False, True])
@pytest.mark.parametrize("kind,status", [("unreachable", None), (None, 503)])
def test_probe_wrapper_classification_keeps_evidence(monkeypatch,
                                                      admission, kind, status):
    """Regardless of the admission gate, an unobserved probe returns
    None with its transport evidence intact — 503 stays a status, never
    a rewritten kind — and caches no verdict."""
    import local_llm
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: admission)
    monkeypatch.setattr(extract_llm, "_FMT_MODE", None)
    monkeypatch.setattr(extract_llm, "_FMT_TS", 0.0)
    monkeypatch.setattr(extract_llm_provider, '_FMT_MODE', None)
    monkeypatch.setattr(extract_llm_provider, '_FMT_TS', 0.0)

    def fake_probe(*a, **kw):
        err = kw.get("error_out")
        if err is not None:
            if kind:
                err["kind"] = kind
            if status:
                err["status"] = status
        return None

    monkeypatch.setattr(local_llm, "probe_format", fake_probe)
    monkeypatch.setattr(local_llm, "admitted_probe_format", fake_probe)
    err = {}
    assert extract_llm_provider._probe_format(error_out=err) is None
    if kind:
        assert err.get("kind") == kind
    if status:
        assert err.get("status") == status and "kind" not in err
    assert extract_llm_provider._FMT_MODE is None


def test_format_retry_selects_the_wire_slot_at_each_send(monkeypatch):
    """A format downgrade retries through the caller's slot selection again,
    instead of pinning the first send's dynamic physical-slot choice."""
    import local_llm
    monkeypatch.setattr(local_llm, "admission_enabled", lambda: False)
    monkeypatch.setattr(extract_llm_provider, "_FMT_MODE", "schema")
    monkeypatch.setattr(extract_llm_provider, "_FMT_TS", time.monotonic())
    chosen = iter([1, 2])
    monkeypatch.setattr(extract_llm_provider, "_choose_slot", lambda: next(chosen))
    wire_slots = []
    replies = iter([
        {"status": 422, "text": None, "finish_reason": None},
        {"status": 200, "text": "{}", "finish_reason": "stop"},
    ])

    def chat(prompt, **kw):
        wire_slots.append(kw["extra_payload"]["id_slot"])
        return next(replies)

    monkeypatch.setattr(local_llm, "chat", chat)
    assert extract_llm_provider._llm_call("synthetic prompt") == {}
    assert wire_slots == [1, 2]

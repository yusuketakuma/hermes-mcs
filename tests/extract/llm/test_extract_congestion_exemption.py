"""#896 C: a timeout with /slots-observed contention retries free of the
attempt ceiling (bounded per body), a quiet timeout charges as before."""
import json
import time

import extract_llm
import extract_llm_runner
from extract_llm_call_context import _CALL_NOTES
import extract_llm_errors
from extract_testkit import _ledger, _message


def _failing_transport(monkeypatch, *, congested):
    """llm_extract that ends exactly like a wire timeout does — the runner
    only ever sees the notes, so set them the way the real call path does."""

    def extract(body, **_):
        _CALL_NOTES.transport = "transport"
        _CALL_NOTES.transport_at = time.monotonic()
        _CALL_NOTES.congested = 1 if congested else None
        return None
    monkeypatch.setattr(extract_llm, "llm_extract", extract)
    monkeypatch.setattr(extract_llm_runner, "llm_extract", extract)
    monkeypatch.setattr(extract_llm_runner, "_llm_up", lambda **kw: True)


def _error_meta(db, mid):
    rows = db.artifacts("extract_llm", message_id=mid)
    assert rows, "expected an error row"
    return json.loads(rows[-1]["meta"])


def test_congestion_timeout_retries_free_under_the_cap(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="混雑の合成本文")])
    _failing_transport(monkeypatch, congested=True)
    res = extract_llm.run_pending(db, limit=5, budget_s=200, workers=1)
    assert res["failed"] == 1
    meta = _error_meta(db, 1)
    # the ceiling never moved, the exemption did, and the next try is soon
    assert meta["attempts"] == 0
    assert meta["congestion_exemptions"] == 1
    assert meta["next_try"] - time.time() < 3600
    db.close()


def test_quiet_timeout_charges_the_ceiling_as_before(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="静かな合成本文")])
    _failing_transport(monkeypatch, congested=False)
    res = extract_llm.run_pending(db, limit=5, budget_s=200, workers=1)
    assert res["failed"] == 1
    meta = _error_meta(db, 1)
    assert meta["attempts"] == 1
    assert "congestion_exemptions" not in meta
    db.close()


def test_exemption_cap_walks_back_to_normal_charging(tmp_path, monkeypatch):
    """the cap decision lives inside _fail (its docstring says so): feed it
    a congested failure series and the exemption count must stop at the
    per-body cap, the next failure charging the ceiling as before."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="ずっと混雑の合成本文")])
    src = db.db.execute("SELECT content_hash, project_id FROM messages WHERE message_id=1").fetchone()
    r = {"message_id": 1, "content_hash": src["content_hash"], "project_id": src["project_id"]}
    series = []
    for _ in range(extract_llm_errors.CONGESTION_EXEMPT_CAP + 2):
        extract_llm_errors._fail(db, dict(r), 0, congestion_exempt=True)
        meta = _error_meta(db, 1)
        series.append((meta["attempts"], meta.get("congestion_exemptions", 0)))
    cap = extract_llm_errors.CONGESTION_EXEMPT_CAP
    # the free retries count exemptions up, never the ceiling …
    assert series[:cap] == [(0, n) for n in range(1, cap + 1)], series
    # … and once the cap is spent the same congestion failure charges as before
    assert series[cap][0] == 1, series
    assert series[cap + 1][0] == 2, series
    db.close()


def test_slots_observation_reaches_the_exemption_end_to_end(tmp_path, monkeypatch):
    """the whole chain in one run: the body POST dies in transport while
    /slots shows another slot processing, and the row is retried free of
    the ceiling — no hand-written notes anywhere. The format verdict is
    already cached so no probe defers on the busy slots."""
    import extract_llm_provider
    from extract_llm_testkit import _request_from_opener

    class Opener:
        def open(self, req, timeout=None):
            if req.get_method() == "GET":
                import io
                body = json.dumps([{"id": 0, "is_processing": True},
                                   {"id": 1, "is_processing": True}]).encode()
                return io.BytesIO(body)
            raise OSError("reset by peer")

    req = _request_from_opener(Opener())
    import local_llm
    # the post-failure slot watch only runs for turn-coordinated calls
    monkeypatch.setenv(local_llm.TURN_LOCK_ENV, str(tmp_path / "turn.lock"))
    monkeypatch.setattr(local_llm, "SLOT_WAIT_POLL_S", 0.01)
    monkeypatch.setattr(local_llm, "SLOT_WAIT_MAX_S", 0.05)
    monkeypatch.setattr(extract_llm, "_FMT_MODE", "object")
    monkeypatch.setattr(extract_llm_provider, "_FMT_MODE", "object")
    monkeypatch.setattr(extract_llm, "_FMT_TS", time.monotonic())
    monkeypatch.setattr(extract_llm_provider, "_FMT_TS", time.monotonic())
    monkeypatch.setattr(extract_llm, "_opener_request", req)
    monkeypatch.setattr(extract_llm_errors, "_opener_request", req)
    monkeypatch.setattr(extract_llm_provider, "_opener_request", req)
    monkeypatch.setattr(extract_llm_runner, "_llm_up", lambda **kw: True)
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="通しの混雑本文")])
    extract_llm.run_pending(db, limit=5, budget_s=200, workers=1)
    meta = _error_meta(db, 1)
    assert meta["attempts"] == 0
    assert meta["congestion_exemptions"] == 1
    db.close()

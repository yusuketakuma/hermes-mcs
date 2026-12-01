"""Low-signal prefilter tests (B1).

Only a complete standalone greeting or explicitly allowed thanks with no rule findings
is settled with a durable meta.prefilter='no_signal' marker instead of
an LLM call — recorded, out of pending, and re-evaluated on edit.
Synthetic fixtures + temp DB only.
"""
import extract_llm_runner
import llm_availability
import extract_validation_vocab
import json
import time

import pytest

import extract_llm
from extract_testkit import _hash, _ledger, _message


@pytest.fixture(autouse=True)
def _prefilter_on(monkeypatch):
    monkeypatch.setenv("MCS_EXTRACT_PREFILTER", "on")


def _artifacts(db, mid):
    return [dict(r) for r in db.db.execute(
        "SELECT * FROM artifacts WHERE kind='extract_llm'"
        " AND message_id=?", (mid,)).fetchall()]


def test_low_signal_unit():
    assert extract_llm._low_signal("こんにちは。", {"v": 1})
    assert not extract_llm._low_signal("了解です。", {"v": 1})
    assert not extract_llm._low_signal("ありがとうございます", {"v": 1})
    # digits, clinical words, request vocabulary -> keep on the LLM path
    assert not extract_llm._low_signal("3時に伺います", {"v": 1})
    assert not extract_llm._low_signal("体調の報告です", {"v": 1})
    assert not extract_llm._low_signal("確認しました", {"v": 1})
    # any v1 finding or an unparseable hint pass never skips
    assert not extract_llm._low_signal("了解です", {"v": 1, "events": ["x"]})
    assert not extract_llm._low_signal("了解です", None)


def test_no_signal_message_marked_without_llm(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="こんにちは。"),
                      _message(mid=2, body="体温38.2度、咳嗽あり")])
    calls = []
    monkeypatch.setattr(
        extract_llm, "llm_extract",
        lambda body, **_: calls.append(body) or {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)

    res = extract_llm.run_pending(db, limit=10, budget_s=30)

    assert res["skipped"] == 1 and res["done"] == 1
    assert calls == ["体温38.2度、咳嗽あり"]     # only the signal body ran
    rows = _artifacts(db, 1)
    assert len(rows) == 1
    meta = json.loads(rows[0]["meta"])
    assert meta["prefilter"] == "no_signal"
    assert meta["hash"] == _hash(db, 1)
    assert meta["extract_version"] == extract_llm.EXTRACT_VERSION
    content = json.loads(rows[0]["content"])   # honest empty shape
    assert content["meds"] == [] and "summary" not in content
    db.close()


def test_prefilter_marker_leaves_pending(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="こんにちは。")])
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "unreachable"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)

    res = extract_llm.run_pending(db, limit=10, budget_s=30)
    assert res["skipped"] == 1
    res2 = extract_llm.run_pending(db, limit=10, budget_s=30)
    assert res2["skipped"] == 0 and res2["selected"] == 0
    db.close()


def test_body_edit_reenters_queue(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="こんにちは。")])
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    extract_llm.run_pending(db, limit=10, budget_s=30)
    assert db.db.execute(
        "SELECT COUNT(*) FROM artifacts WHERE kind='extract_llm'"
        " AND json_extract(meta,'$.prefilter') IS NOT NULL"
    ).fetchone()[0] == 1

    # an edit carrying signal changes the hash — the marker stops
    # covering the body and the LLM path runs normally
    msg = _message(mid=1, body="訂正: 脈拍120台です")
    db.save_messages([msg])
    res = extract_llm.run_pending(db, limit=10, budget_s=30)
    assert res["done"] == 1


def test_manifest_admitted_rows_bypass_prefilter(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="こんにちは。")])
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)

    res = extract_llm.run_pending(db, limit=10, budget_s=30,
                                  admitted_ids={1})
    assert res["done"] == 1 and res["skipped"] == 0
    db.close()


def test_env_off_disables_prefilter(tmp_path, monkeypatch):
    monkeypatch.setenv("MCS_EXTRACT_PREFILTER", "off")
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="こんにちは。")])
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=30)
    assert res["done"] == 1 and res["skipped"] == 0
    db.close()


def test_v1_artifact_written_for_filtered_body(tmp_path, monkeypatch):
    """Speed-lane coverage: a filtered body still mints its extract_v1
    artifact so instant-analysis readers never wait on the LLM lane."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="こんにちは。")])
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    extract_llm.run_pending(db, limit=10, budget_s=30)
    rows = db.db.execute(
        "SELECT meta FROM artifacts WHERE kind='extract_v1'"
        " AND message_id=1").fetchall()
    assert len(rows) == 1
    db.close()


# ---------- endpoint circuit breaker + disk guard ----------

def _endpoint_dead(monkeypatch):
    """LLM calls return nothing and the endpoint probe reports dead."""
    monkeypatch.setattr(extract_llm, "llm_extract", lambda body, **_: None)
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    monkeypatch.setattr(extract_llm, "_llm_up", lambda **_: False)
    monkeypatch.setattr(extract_llm_runner, '_llm_up', extract_llm._llm_up)


def test_circuit_trips_after_repeated_endpoint_down(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="体温38度です")])
    _endpoint_dead(monkeypatch)

    for _ in range(llm_availability._CIRCUIT_TRIP):
        extract_llm.run_pending(db, limit=10, budget_s=30)
    assert llm_availability.circuit_open_s(db.db) > 0

    calls = []
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: calls.append(body))
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=30)
    assert calls == []                       # lane closed — no claims
    assert res["circuit_open_s"] is not None and res["done"] == 0
    # no error rows burned either — the row simply stays pending
    assert db.db.execute(
        "SELECT COUNT(*) FROM artifacts WHERE kind='extract_llm'"
    ).fetchone()[0] == 0
    db.close()


def test_circuit_resets_on_answered_call(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="体温38度です")])
    _endpoint_dead(monkeypatch)
    for _ in range(llm_availability._CIRCUIT_TRIP):
        extract_llm.run_pending(db, limit=10, budget_s=30)
    assert llm_availability.circuit_open_s(db.db) > 0

    # server recovers before the cooldown ends: force-close the file
    # to simulate time passing, then a successful call clears state
    llm_availability.circuit_state_path(db.db).unlink()
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=30)
    assert res["done"] == 1
    assert not llm_availability.circuit_state_path(db.db).exists()
    db.close()


def test_disk_guard_defers_llm_lane(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="体温38度です")])
    monkeypatch.setenv("MCS_DISK_GUARD_MB", "999999999")
    calls = []
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: calls.append(body))
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)

    res = extract_llm.run_pending(db, limit=10, budget_s=30)
    assert calls == [] and res["done"] == 0
    assert res["disk_free_mb"] is not None and res["disk_low"] is True
    db.close()


def test_prefilter_still_settles_when_circuit_open(tmp_path, monkeypatch):
    """No-signal rows never needed the endpoint — markers still write
    while the breaker holds the LLM lane closed."""
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="こんにちは。"),
                      _message(mid=2, body="体温38度です")])
    # a real cooldown never exceeds _CIRCUIT_MAX_S; a longer stamp reads as damaged (closed)
    llm_availability.circuit_state_path(db.db).write_text(
        json.dumps({"open_until": time.time() + llm_availability._CIRCUIT_MAX_S / 2}))
    calls = []
    monkeypatch.setattr(extract_llm, "llm_extract",
                        lambda body, **_: calls.append(body))
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=30)
    assert res["skipped"] == 1 and calls == []
    meta = json.loads(_artifacts(db, 1)[0]["meta"])
    assert meta["prefilter"] == "no_signal"
    db.close()


# U05-F01: bodies the validator's own event cues recognise (death,
# fall, visit/exam wording) were settled as routine without an LLM
# read. Fully synthetic sentences.
@pytest.mark.parametrize("body", [
    "昨日亡くなりました。",
    "夜中に亡くなられました",
    "ベッドから落ちました",
    "廊下で倒れていました",
    "外来に行ってきました",
    "家に来てくださいました",
])
def test_event_cue_bodies_never_low_signal(body):
    import rules_message
    hints = rules_message.extract_message(body, "2026-09-20T10:00:00+09:00")
    assert not extract_llm._low_signal(body, hints)


def test_every_event_cue_match_is_not_low_signal():
    # invariant: the prefilter is a superset of the validator's cues
    for kind, cue in extract_validation_vocab.EVENT_CUES.items():
        for token in cue.pattern.replace("(?:", "").replace(")", "") \
                .split("|"):
            body = f"本日{token}の件"
            if cue.search(body):
                assert not extract_llm._low_signal(body, {"v": 1}), \
                    (kind, token)


def test_eol_body_reaches_llm_not_prefilter(tmp_path, monkeypatch):
    db = _ledger(tmp_path)
    db.save_messages([_message(mid=1, body="昨日亡くなりました。")])
    calls = []
    monkeypatch.setattr(
        extract_llm, "llm_extract",
        lambda body, **_: calls.append(body) or {"summary": "ok"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    res = extract_llm.run_pending(db, limit=10, budget_s=30)
    assert res["skipped"] == 0 and calls == ["昨日亡くなりました。"]
    db.close()


@pytest.mark.parametrize("body", ["おはようございます", "こんにちは。", "こんばんは！", " こんにちは。\n"])
def test_only_three_complete_greetings_are_skipped(body):
    assert extract_llm._low_signal(body, {"v": 1})


@pytest.mark.parametrize("body", ["了解です。", "承知しました。", "ありがとうございます。明日伺います。",
                                  "ご飯がうまく飲み込めない。", "口からこぼれる。",
                                  "こんにちは。ご飯がうまく飲み込めない。"])
def test_replies_and_keyword_free_details_reach_inference(tmp_path, monkeypatch, body):
    db = _ledger(tmp_path)
    db.save_messages([_message(body=body)])
    calls = []
    monkeypatch.setattr(extract_llm, "llm_extract", lambda text, **kw:
                        calls.append(text) or {"summary": "完全合成の抽出結果"})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', extract_llm.llm_extract)
    result = extract_llm.run_pending(db, limit=1, budget_s=30)
    assert result["done"] == 1 and result["skipped"] == 0 and calls == [body]
    db.close()

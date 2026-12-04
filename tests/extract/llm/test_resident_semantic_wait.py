"""The resident lane waits long for the run lock on its semantic slot only
when its extraction has nothing more to commit (synthetic stubs, no services)."""
import pytest

import cloud_inference
import extract_llm
import extract_llm_context
import extract_llm_prepare
import extract_llm_provider
import extract_llm_qc
import extract_llm_resident
import extract_llm_runner
import extract_llm_selection
import extract_llm_store
import writer_lock
from common_testkit import ledger_fixture
from extract_testkit import _message

db = ledger_fixture(name="db")


def _resident(monkeypatch, passes, waits, limits):
    """Run main() over the given extraction results; record each semantic slot's lock wait."""
    for module in (extract_llm, extract_llm_context, extract_llm_prepare, extract_llm_provider,
                   extract_llm_qc, extract_llm_resident, extract_llm_runner,
                   extract_llm_selection, extract_llm_store):
        monkeypatch.setattr(module, "load_config", lambda: {})
    monkeypatch.setattr(cloud_inference, "load_config", lambda: {})
    monkeypatch.setattr(extract_llm.sys, "argv",
                        ["extract_llm", "--all", "--semantic", "--stop-after", "3600"])
    monkeypatch.setattr(extract_llm_resident, "Ledger",
                        lambda *a: type("DB", (), {"close": lambda self: None})())
    monkeypatch.setattr(extract_llm_resident, "_next_due_in", lambda *a, **k: None)
    monkeypatch.setattr(extract_llm_resident, "_next_retry", lambda *a, **k: None)
    monkeypatch.setattr(extract_llm.time, "sleep", lambda *a: None)

    def run_pending(*a, **k):
        if not passes:
            raise KeyboardInterrupt("synthetic stop")
        limits.append(k["limit"])
        return passes.pop(0)

    def background(ledger, stop, wait_s):
        waits.append(wait_s)
        return {"errors": []}

    monkeypatch.setattr(extract_llm_resident, "run_pending", run_pending)
    monkeypatch.setattr(extract_llm_resident, "_background_semantic", background)


def _real_reports(db, monkeypatch, *, limit, admitted, passes):
    """Reports of the real run_pending over three synthetic posts with a stubbed model."""
    db.save_messages([_message(mid=mid, body=f"合成の投稿{mid}です") for mid in (1, 2, 3)])
    monkeypatch.setattr(extract_llm, "llm_extract", lambda *args, **kw: {"summary": "合成"})
    monkeypatch.setattr(extract_llm_runner, "llm_extract", extract_llm.llm_extract)
    return [extract_llm.run_pending(db, limit=limit, admitted_ids=admitted) for _ in range(passes)]


@pytest.mark.parametrize("admitted", [{1, 2, 3}, None])
def test_semantic_slot_waits_short_while_the_one_row_lane_commits(db, monkeypatch, admitted):
    # The --all --semantic lane extracts one row per pass and passes its admission set.
    reports = _real_reports(db, monkeypatch, limit=1, admitted=admitted, passes=4)
    assert [r["done"] for r in reports] == [1, 1, 1, 0]
    limits, waits = [], []
    _resident(monkeypatch, [dict(r) for r in reports], waits, limits)
    with pytest.raises(KeyboardInterrupt):
        extract_llm.main()
    short, long = extract_llm_resident._RESIDENT_WRITE_WAIT_S, extract_llm_resident._SEMANTIC_LOCK_WAIT_S
    assert limits == [1, 1, 1, 1]
    # A pass that committed its full selection may have more behind it; an empty one has none.
    assert waits == [short, short, short, long]
    assert short < long


def test_a_pass_that_drained_its_selection_or_committed_nothing_waits_long(db, monkeypatch):
    drained, = _real_reports(db, monkeypatch, limit=5, admitted={1, 2, 3}, passes=1)
    assert drained["done"] == 3 and drained["left"] is None
    assert not extract_llm_resident._extraction_left(drained, 5)
    assert not extract_llm_resident._extraction_left({**drained, "done": 0}, 3)
    # A counted backlog decides by its count.
    assert extract_llm_resident._extraction_left({"done": 2, "left": 3, "selected": 2}, 8)
    assert not extract_llm_resident._extraction_left({"done": 2, "left": 0, "selected": 2}, 8)
    # An early return reports no selection at all.
    assert not extract_llm_resident._extraction_left({"done": 1, "left": None, "selected": None}, 1)


def test_background_semantic_passes_the_callers_wait(monkeypatch):
    waited = []
    monkeypatch.setattr(extract_llm_resident, "load_config", lambda: {})
    monkeypatch.setattr(writer_lock, "code_stamp", lambda: 7)
    monkeypatch.setattr(writer_lock, "wait_run_lock",
                        lambda *a, **k: waited.append(k["wait_s"]) or None)
    out = extract_llm_resident._background_semantic(
        object(), None, extract_llm_resident._RESIDENT_WRITE_WAIT_S)
    assert out == {"skipped": "lock_busy"}
    assert waited == [extract_llm_resident._RESIDENT_WRITE_WAIT_S]

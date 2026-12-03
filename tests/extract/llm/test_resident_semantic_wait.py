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


def _resident(monkeypatch, passes, waits):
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
        return passes.pop(0)

    def background(ledger, stop, wait_s):
        waits.append(wait_s)
        return {"errors": []}

    monkeypatch.setattr(extract_llm_resident, "run_pending", run_pending)
    monkeypatch.setattr(extract_llm_resident, "_background_semantic", background)


def test_semantic_slot_waits_short_while_extraction_work_is_left(monkeypatch):
    waits = []
    _resident(monkeypatch, [
        {"done": 1, "failed": 0, "left": 3, "selected": 1},   # committed, more left
        {"done": 1, "failed": 0, "left": 0, "selected": 1},   # committed the last row
        {"done": 0, "failed": 0, "left": 0, "selected": 0},   # queue empty
        {"done": 0, "failed": 1, "left": 2, "selected": 1},   # nothing committed
    ], waits)
    with pytest.raises(KeyboardInterrupt):
        extract_llm.main()
    short, long = extract_llm_resident._RESIDENT_WRITE_WAIT_S, extract_llm_resident._SEMANTIC_LOCK_WAIT_S
    assert waits == [short, long, long, long]
    assert short < long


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

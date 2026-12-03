"""A lane that serves patient context still gives extraction its turn."""
from types import SimpleNamespace

import pytest

import extract_llm_resident


@pytest.mark.parametrize("lane", ["3", "1"])
def test_context_lane_extracts_between_continuous_context_passes(monkeypatch, tmp_path, lane):
    """Every context pass completing a unit used to skip extraction, so a lane with patient
    context always due never extracted. Each _CONTEXT_FIRST_TURNS-th pass now goes on to one
    extraction (and its semantic pass); the lane order is otherwise unchanged."""
    import llm_slot_schedule
    module = extract_llm_resident
    now, events = [0.0], []
    clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0],
                            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(module, "HOME", str(tmp_path))
    monkeypatch.setattr(module, "_writer_current", lambda **kw: True)
    monkeypatch.setattr(module, "_open_resident_ledger", lambda _: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(module, "load_config", lambda: {})
    monkeypatch.setattr(module, "legacy_admissions", lambda *a: None)
    monkeypatch.setattr(module, "_recent_arrivals", lambda _: set())
    monkeypatch.setattr(module, "_next_due_in", lambda *a, **kw: None)
    monkeypatch.setattr(module, "_settle_carry", lambda *a, **kw: None)
    monkeypatch.setattr(module, "_jev_only_semantic", lambda cfg: False)
    monkeypatch.setattr(llm_slot_schedule, "night", lambda: True)
    monkeypatch.setattr(module.sys, "argv", ["extract", "--all", "--lane", lane, "--semantic",
                                             "--stop-after", "40"])
    monkeypatch.setattr(module, "_background_context_refresh",
                        lambda *a, **k: events.append("context") or {"status": "complete", "done": 1})
    monkeypatch.setattr(module, "run_pending", lambda *a, **k: events.append("extract") or {
        "done": 1, "failed": 0, "left": 1, "selected": 1, "carry": []})
    monkeypatch.setattr(module, "_background_semantic",
                        lambda *a, **k: events.append("semantic") or {"errors": [], "job_metrics": []})
    assert module.main() == 0
    assert events.count("context") > 3 and events.count("extract") >= 2
    turn = ["context"] * module._CONTEXT_FIRST_TURNS + ["extract", "semantic"]
    assert events[:2 * len(turn)] == turn * 2

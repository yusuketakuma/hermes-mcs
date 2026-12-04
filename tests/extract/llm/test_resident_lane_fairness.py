"""A lane that serves patient context still gives extraction its turn."""
from types import SimpleNamespace

import pytest

import extract_llm_resident

BUSY = {"done": 1, "failed": 0, "left": 1, "selected": 1}


def _run_context_lane(monkeypatch, tmp_path, lane, extracted):
    """Run a resident whose patient context is always due; return (event, clock, wait_s)."""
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
    monkeypatch.setattr(module, "_next_retry", lambda *a, **kw: None)
    monkeypatch.setattr(module, "_settle_carry", lambda *a, **kw: None)
    monkeypatch.setattr(module, "_jev_only_semantic", lambda cfg: False)
    monkeypatch.setattr(llm_slot_schedule, "night", lambda: True)
    monkeypatch.setattr(module.sys, "argv", ["extract", "--all", "--lane", lane, "--semantic",
                                             "--stop-after", "40"])
    monkeypatch.setattr(module, "_background_context_refresh", lambda *a, **k: events.append(
        ("context", now[0], None)) or {"status": "complete", "done": 1})
    monkeypatch.setattr(module, "run_pending", lambda *a, **k: events.append(
        ("extract", now[0], None)) or {**extracted, "carry": []})
    monkeypatch.setattr(module, "_background_semantic", lambda led, stop, wait_s: events.append(
        ("semantic", now[0], wait_s)) or {"errors": [], "job_metrics": []})
    assert module.main() == 0
    return events


@pytest.mark.parametrize("lane", ["3", "1"])
def test_context_lane_extracts_between_continuous_context_passes(monkeypatch, tmp_path, lane):
    """Every context pass completing a unit used to skip extraction, so a lane with patient
    context always due never extracted. Each _CONTEXT_FIRST_TURNS-th pass now goes on to one
    extraction (and its semantic pass); the lane order is otherwise unchanged."""
    events = [name for name, _, _ in _run_context_lane(monkeypatch, tmp_path, lane, BUSY)]
    assert events.count("context") > 3 and events.count("extract") >= 2
    turn = ["context"] * extract_llm_resident._CONTEXT_FIRST_TURNS + ["extract", "semantic"]
    assert events[:2 * len(turn)] == turn * 2


@pytest.mark.parametrize("extracted", [
    {"done": 0, "failed": 0, "left": 0, "selected": 0},    # nothing due
    {"done": 0, "failed": 1, "left": 3, "selected": 1}])   # failed, retry not yet due
def test_context_lane_goes_back_to_context_after_an_idle_extraction_turn(
        monkeypatch, tmp_path, extracted):
    """An extraction turn taken between context passes that finds or finishes nothing must
    not idle, back off or wait out the semantic lock while patient context is still due."""
    events = _run_context_lane(monkeypatch, tmp_path, "3", extracted)
    semantic = [i for i, (name, _, _) in enumerate(events) if name == "semantic"]
    assert len(semantic) >= 2
    for i in semantic[:-1]:
        resumed = next(at for name, at, _ in events[i + 1:] if name == "context")
        assert resumed - events[i][1] <= 1
    assert all(events[i][2] == extract_llm_resident._RESIDENT_WRITE_WAIT_S for i in semantic)

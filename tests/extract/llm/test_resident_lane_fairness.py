"""A lane that serves patient context still gives extraction its turn."""
import json
from types import SimpleNamespace

import pytest

import extract_llm_resident

BUSY = {"done": 1, "failed": 0, "left": 1, "selected": 1}


def _run_context_lane(monkeypatch, tmp_path, lane, extracted, *, context_result=None, prepare=None,
                      scan_s=0.0):
    """Run a resident whose patient context is always due; return (event, clock, wait_s).

    Each scan takes ``scan_s`` seconds of the fake clock. The yield probes report no waiting
    extraction or semantic work unless ``prepare`` replaces them."""
    import llm_slot_schedule
    module = extract_llm_resident
    now, events = [0.0], []
    clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0],
                            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(module, "HOME", str(tmp_path))
    monkeypatch.setattr(module, "_writer_current", lambda **kw: True)
    monkeypatch.setattr(module, "_open_resident_ledger",
                        lambda _: SimpleNamespace(db=None, close=lambda: None))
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

    def scan(*a, **k):
        events.append(("context", now[0], None))
        now[0] += scan_s
        return context_result or {"status": "complete", "done": 1}

    monkeypatch.setattr(module, "_background_context_refresh", scan)
    monkeypatch.setattr(module, "_extraction_pending", lambda led, **kw: False)
    monkeypatch.setattr(module, "_semantic_pending", lambda led, **kw: False)
    monkeypatch.setattr(module, "run_pending", lambda *a, **k: events.append(
        ("extract", now[0], None)) or {**extracted, "carry": []})
    monkeypatch.setattr(module, "_background_semantic", lambda led, stop, wait_s: events.append(
        ("semantic", now[0], wait_s)) or {"errors": [], "job_metrics": []})
    if prepare is not None:
        prepare(module)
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


@pytest.mark.parametrize("lane", ["3", "1"])
def test_incomplete_context_scan_continues_to_next_unit_until_cycle_bound(
        monkeypatch, tmp_path, lane):
    """A scan that selected but did not complete a unit tries the next unit in the same cycle,
    bounded so extraction and semantic still get their turn."""
    failed = {"status": "failed", "done": 0, "lane": "B"}
    events = [name for name, _, _ in _run_context_lane(
        monkeypatch, tmp_path, lane, BUSY, context_result=failed)]
    bound = extract_llm_resident._CONTEXT_SCAN_CYCLE_MAX
    assert events[:bound] == ["context"] * bound
    assert events[bound:bound + 2] == ["extract", "semantic"]


def _prime_extraction_floor(module, monkeypatch, meter_holder):
    """Make lane 2 start one ten-second extraction pass below the rolling-half floor."""
    real_meter = module._ContextScanShare

    def meter_factory(started, **kwargs):
        meter = real_meter(started, **kwargs)
        if kwargs.get("cap") == module._EXTRACTION_SHARE_FLOOR:
            meter.started -= meter.window_s
            meter.periods.append((-1780.0, 0.0))
            meter_holder.append(meter)
        return meter

    monkeypatch.setattr(module, "circuit_open_s", lambda db: 0.0)
    monkeypatch.setattr(module, "disk_free_mb", lambda db: None)
    monkeypatch.setattr(module, "_ContextScanShare", meter_factory)


def test_lane2_defers_semantic_until_extraction_share_floor(monkeypatch, tmp_path):
    """Lane 2 serves no semantic pass while its rolling extraction share is below half."""
    order = []
    meter_holder = []

    def prepare(module):
        import llm_slot_schedule
        monkeypatch.setattr(llm_slot_schedule, "night", lambda: False)
        monkeypatch.setattr(module, "_extraction_pending", lambda led, **kw: True)
        _prime_extraction_floor(module, monkeypatch, meter_holder)

        def extract(*args, **kwargs):
            order.append("extract")
            module.time.sleep(10)
            return {"done": 1, "failed": 0, "left": 1, "selected": 1, "carry": []}

        def semantic(*args, **kwargs):
            order.append("semantic")
            meter_holder[0].periods.clear()
            return {"errors": [], "progressed": 1,
                    "job_metrics": [{"kind": "semantic", "status": "done"}]}

        monkeypatch.setattr(module, "run_pending", extract)
        monkeypatch.setattr(module, "_background_semantic", semantic)

    _run_context_lane(monkeypatch, tmp_path, "2", BUSY, prepare=prepare)
    assert order[:3] == ["extract", "extract", "semantic"]


def test_lane2_extraction_floor_bypasses_empty_recent_window(monkeypatch, tmp_path):
    """Below the floor lane 2 does not narrow selection to an empty recent-arrival window."""
    admitted = []
    meter_holder = []

    def prepare(module):
        import llm_slot_schedule
        monkeypatch.setattr(llm_slot_schedule, "night", lambda: False)
        monkeypatch.setattr(module, "_extraction_pending",
                            lambda led, **kw: not kw.get("recent_only", False))
        _prime_extraction_floor(module, monkeypatch, meter_holder)

        def extract(*args, **kwargs):
            admitted.append(kwargs.get("admitted_ids"))
            module.time.sleep(10)
            return {"done": 1, "failed": 0, "left": 1, "selected": 1, "carry": []}

        def semantic(*args, **kwargs):
            meter_holder[0].periods.clear()
            return {"errors": [], "progressed": 1,
                    "job_metrics": [{"kind": "semantic", "status": "done"}]}

        monkeypatch.setattr(module, "run_pending", extract)
        monkeypatch.setattr(module, "_background_semantic", semantic)

    _run_context_lane(monkeypatch, tmp_path, "2", BUSY, prepare=prepare)
    assert len(admitted) >= 3
    assert admitted[-1] is None


def test_lane2_extraction_floor_keeps_live_recent_priority(monkeypatch, tmp_path):
    """The backfill bypass opens only when the recent window has no selectable work."""
    admitted = []
    meter_holder = []

    def prepare(module):
        import llm_slot_schedule
        monkeypatch.setattr(llm_slot_schedule, "night", lambda: False)
        monkeypatch.setattr(module, "_extraction_pending", lambda led, **kw: True)
        monkeypatch.setattr(module, "_recent_arrivals", lambda led: {123})
        _prime_extraction_floor(module, monkeypatch, meter_holder)

        def extract(*args, **kwargs):
            admitted.append(kwargs.get("admitted_ids"))
            module.time.sleep(10)
            return {"done": 1, "failed": 0, "left": 1, "selected": 1, "carry": []}

        def semantic(*args, **kwargs):
            meter_holder[0].periods.clear()
            return {"errors": [], "progressed": 1,
                    "job_metrics": [{"kind": "semantic", "status": "done"}]}

        monkeypatch.setattr(module, "run_pending", extract)
        monkeypatch.setattr(module, "_background_semantic", semantic)

    _run_context_lane(monkeypatch, tmp_path, "2", BUSY, prepare=prepare)
    assert len(admitted) >= 3
    assert admitted[-1] == {123}


def test_arrival_during_context_scan_keeps_the_live_recent_window(monkeypatch, tmp_path):
    """An arrival found only after the scan started is re-probed before lane 2 chooses
    its extraction window: the pre-scan answer must not decide that pass boundary."""
    admitted = []
    state = {"arrived": False}

    def prepare(module):
        def pending(led, **kw):
            return state["arrived"]

        monkeypatch.setattr(module, "_extraction_pending", pending)
        monkeypatch.setattr(module, "_recent_arrivals", lambda led: {123})
        scan = module._background_context_refresh

        def scan_with_arrival(*args, **kwargs):
            state["arrived"] = True
            return scan(*args, **kwargs)

        def extract(*args, **kwargs):
            admitted.append(kwargs.get("admitted_ids"))
            return {"done": 1, "failed": 0, "left": 1, "selected": 1, "carry": []}

        monkeypatch.setattr(module, "_background_context_refresh", scan_with_arrival)
        monkeypatch.setattr(module, "run_pending", extract)
        monkeypatch.setattr(module, "_background_semantic", lambda *args, **kwargs: {
            "errors": [], "progressed": 1,
            "job_metrics": [{"kind": "semantic", "status": "done"}]})

    _run_context_lane(monkeypatch, tmp_path, "2", BUSY,
                      context_result={"status": "complete", "done": 0}, prepare=prepare)
    assert len(admitted) >= 2
    assert admitted[1] == {123}


def test_context_scan_rechecks_fresh_extraction_before_the_next_unit(monkeypatch, tmp_path):
    """The continuation probe after a long context scan must see extraction that arrived
    during that scan instead of reusing the scan's pre-start answer."""
    state = {"arrived": False}

    def prepare(module):
        monkeypatch.setattr(module, "_extraction_pending",
                            lambda led, **kw: state["arrived"] and kw.get("recent_only"))
        monkeypatch.setattr(module, "_semantic_pending", lambda led, *, due_only: False)
        scan = module._background_context_refresh

        def scan_with_arrival(*args, **kwargs):
            state["arrived"] = True
            return scan(*args, **kwargs)

        monkeypatch.setattr(module, "_background_context_refresh", scan_with_arrival)

    failed = {"status": "failed", "done": 0, "lane": "B"}
    events = [name for name, _, _ in _run_context_lane(
        monkeypatch, tmp_path, "3", BUSY, context_result=failed, prepare=prepare)]
    assert events[:2] == ["context", "extract"]


def test_lane2_extraction_floor_rechecks_availability_after_the_last_item(monkeypatch, tmp_path):
    """When the extraction pass drains the last selectable row, the post-pass probe must
    see that and let semantic run instead of carrying the pre-pass 'work remains' answer."""
    order = []
    state = {"pending": True}
    meter_holder = []

    def prepare(module):
        import llm_slot_schedule
        monkeypatch.setattr(llm_slot_schedule, "night", lambda: False)
        monkeypatch.setattr(module, "_extraction_pending",
                            lambda led, **kw: state["pending"])
        _prime_extraction_floor(module, monkeypatch, meter_holder)

        def extract(*args, **kwargs):
            order.append("extract")
            state["pending"] = False
            module.time.sleep(10)
            return {"done": 1, "failed": 0, "left": 0, "selected": 1, "carry": []}

        def semantic(*args, **kwargs):
            order.append("semantic")
            return {"errors": [], "progressed": 1,
                    "job_metrics": [{"kind": "semantic", "status": "done"}]}

        monkeypatch.setattr(module, "run_pending", extract)
        monkeypatch.setattr(module, "_background_semantic", semantic)

    _run_context_lane(monkeypatch, tmp_path, "2", BUSY, prepare=prepare)
    assert order[:2] == ["extract", "semantic"]


def test_run_lock_context_deferral_keeps_extraction_turn(monkeypatch, tmp_path):
    """A run-lock deferral does not start another scan immediately; the old waiting shape stays."""
    deferred = {"status": "deferred", "done": 0, "lane": "B", "reason": "run_lock"}
    events = [name for name, _, _ in _run_context_lane(
        monkeypatch, tmp_path, "3", BUSY, context_result=deferred)]
    assert events[:3] == ["context", "extract", "semantic"]


def test_extraction_patient_priority_does_not_depend_on_cloud_mode(monkeypatch, tmp_path):
    """The extraction pass keeps patient-activity order with cloud mode off."""
    seen = []

    def capture(module):
        def run_pending(*args, **kwargs):
            seen.append(kwargs.get("prioritize_patients"))
            return {"done": 0, "failed": 0, "left": 0, "selected": 0, "carry": []}
        monkeypatch.setattr(module, "run_pending", run_pending)

    _run_context_lane(monkeypatch, tmp_path, "3", BUSY, prepare=capture)
    assert seen and all(value is True for value in seen)


def test_semantic_patient_priority_does_not_depend_on_cloud_mode(monkeypatch, tmp_path):
    """The shared semantic drain keeps patient-activity order with cloud mode off."""
    import os
    import semantic_drain
    seen = []
    fd = os.open(tmp_path / "lock", os.O_CREAT | os.O_RDWR, 0o600)
    monkeypatch.setattr(extract_llm_resident, "acquire_run_lock", lambda: fd)
    monkeypatch.setattr(extract_llm_resident, "load_config", lambda: {"cloud_llm": {"mode": "off"}})

    def run_due(*args, **kwargs):
        seen.append(kwargs.get("prioritize_patients"))
        return {"errors": []}

    monkeypatch.setattr(semantic_drain, "run_due", run_due)
    assert extract_llm_resident._background_semantic(object(), wait_s=0) == {"errors": []}
    assert seen == [True]


def test_fresh_extraction_goes_before_context_scan(monkeypatch, tmp_path):
    """A recent unextracted arrival takes the lane before patient-context scanning."""

    def fresh(module):
        monkeypatch.setattr(module, "_extraction_pending", lambda led, *, recent_only, **kw: recent_only)
        monkeypatch.setattr(module, "_semantic_pending", lambda led, *, due_only: False)

    failed = {"status": "failed", "done": 0, "lane": "B"}
    events = [name for name, _, _ in _run_context_lane(
        monkeypatch, tmp_path, "3", BUSY, context_result=failed, prepare=fresh)]
    assert events[:2] == ["extract", "semantic"]
    assert events[2] == "context"


def test_due_semantic_goes_before_context_scan(monkeypatch, tmp_path):
    """A semantic job whose retry time has come takes the lane before patient-context scanning."""

    def due(module):
        monkeypatch.setattr(module, "_extraction_pending", lambda led, *, recent_only, **kw: False)
        monkeypatch.setattr(module, "_semantic_pending", lambda led, *, due_only: due_only)

    failed = {"status": "failed", "done": 0, "lane": "B"}
    events = [name for name, _, _ in _run_context_lane(
        monkeypatch, tmp_path, "3", BUSY, context_result=failed, prepare=due)]
    assert events[:2] == ["extract", "semantic"]
    assert events[2] == "context"


def test_context_scan_share_cap_blocks_another_scan():
    """The rolling-hour scan share stops at the configured cap."""
    meter = extract_llm_resident._ContextScanShare(0.0, window_s=100.0, cap=0.70)
    meter.periods.append((0.0, 69.0))
    assert meter.allow_scan(100.0)
    meter.periods.append((69.0, 70.0))
    assert not meter.allow_scan(100.0)
    obs = meter.observation(100.0)
    assert obs["scan_s"] == 70.0 and obs["lane_s"] == 100.0


def test_scan_end_prunes_periods_outside_the_rolling_window():
    """Repeated lane passes must not keep every ended scan for the process lifetime."""
    meter = extract_llm_resident._ContextScanShare(0.0, window_s=100.0, cap=0.70)
    for index in range(20):
        started = index * 200.0
        meter.begin_scan(started)
        meter.end_scan(started + 10.0)
    assert list(meter.periods) == [(3800.0, 3810.0)]


def test_scan_end_clips_only_the_part_inside_the_rolling_window():
    """The lane-2 share meter keeps window history while discarding only expired time."""
    meter = extract_llm_resident._ContextScanShare(0.0, window_s=100.0, cap=0.70)
    meter.periods.append((0.0, 150.0))
    meter.begin_scan(150.0)
    meter.end_scan(160.0)
    assert list(meter.periods) == [(60.0, 150.0), (150.0, 160.0)]
    assert meter.scan_seconds(160.0) == 100.0


@pytest.mark.parametrize("night,expected", [(True, True), (False, False)])
def test_lane2_scans_only_at_night(monkeypatch, night, expected):
    """Lane 2 is a patient-context scan lane only during the night window."""
    import llm_slot_schedule
    monkeypatch.setattr(llm_slot_schedule, "night", lambda: night)
    assert extract_llm_resident.context_lane_active(
        extract_llm_resident.local_llm.LANES[2]) is expected
    assert extract_llm_resident.context_lane_active(
        extract_llm_resident.local_llm.LANES[1]) is expected


def test_lane2_joins_scan_after_its_first_extraction_turn(monkeypatch, tmp_path):
    """Lane 2 extracts once, then joins the night scan under the same share cap as lane 1."""
    events = [name for name, _, _ in _run_context_lane(monkeypatch, tmp_path, "2", BUSY)]
    assert events[:3] == ["extract", "semantic", "context"]


@pytest.mark.parametrize("priority", ["extraction", "semantic"])
def test_lane2_yields_one_turn_to_priority_then_scans(monkeypatch, tmp_path, priority):
    """Lane 2 follows lane 1: fresh extraction or due user-facing semantic work gets one
    turn, but cannot keep the scan away forever."""

    def waiting(module):
        monkeypatch.setattr(module, "_extraction_pending",
                            lambda led, *, recent_only, **kw: priority == "extraction" and recent_only)
        monkeypatch.setattr(module, "_semantic_pending",
                            lambda led, *, due_only: priority == "semantic" and due_only)

    events = [name for name, _, _ in _run_context_lane(
        monkeypatch, tmp_path, "2", BUSY, prepare=waiting)]
    assert events[:5] == ["extract", "semantic", "extract", "semantic", "context"]


def test_scan_share_cap_returns_the_lane_to_extraction(monkeypatch, tmp_path):
    """A scan whose time reached the share cap neither continues the cycle nor starts again
    until the scanned share of the lane time falls back under the cap."""
    failed = {"status": "failed", "done": 0, "lane": "B"}
    events = _run_context_lane(monkeypatch, tmp_path, "3", BUSY, context_result=failed, scan_s=20.0)
    assert [name for name, _, _ in events[:3]] == ["context", "extract", "semantic"]
    scans = [at for name, at, _ in events if name == "context"]
    # 20 s of scanning stays at or above 70 % of the lane time until about 28.6 s.
    assert len(scans) >= 2
    assert scans[1] >= 20.0 / extract_llm_resident._CONTEXT_SCAN_SHARE_CAP


def _run_due_reprocess_backlog_lane(monkeypatch, tmp_path, lane):
    """Run one scan lane against a large due reprocess-only semantic backlog."""
    import mcs_util
    from extract_testkit import _ledger

    monkeypatch.setattr(mcs_util, "CONF_PATH", str(tmp_path / "config.json"))
    db = _ledger(tmp_path)
    payload = json.dumps({
        "eligible": True, "notification_free": True, "reprocess_only": True})
    db.db.executemany(
        "INSERT INTO fetch_jobs(kind,project_id,message_id,payload,state,next_try,"
        "created_at,updated_at) VALUES('semantic',1,?,?,'pending',-1,0,0)",
        [(mid, payload) for mid in range(1, 1001)])
    real_semantic_pending = extract_llm_resident._semantic_pending

    def real_probes(module):
        _semantic_reader(monkeypatch)
        monkeypatch.setattr(module, "_open_resident_ledger", lambda _: db)
        monkeypatch.setattr(module, "_semantic_pending", real_semantic_pending)

    return [name for name, _, _ in _run_context_lane(
        monkeypatch, tmp_path, lane, BUSY, prepare=real_probes)]


@pytest.mark.parametrize("lane", ["3", "1"])
def test_due_reprocess_only_backlog_keeps_completed_scan_units_to_bound(
        monkeypatch, tmp_path, lane):
    """A due backlog that cannot notify users is not fresh semantic work: completed scan
    units still continue to the long-standing three-unit bound before extraction."""
    events = _run_due_reprocess_backlog_lane(monkeypatch, tmp_path, lane)
    assert events[:extract_llm_resident._CONTEXT_FIRST_TURNS] == (
        ["context"] * extract_llm_resident._CONTEXT_FIRST_TURNS)
    assert events[extract_llm_resident._CONTEXT_FIRST_TURNS:
                  extract_llm_resident._CONTEXT_FIRST_TURNS + 2] == ["extract", "semantic"]


def test_lane2_joins_context_scan_with_only_due_reprocess_backlog(monkeypatch, tmp_path):
    """Reprocess-only backlog is not user-facing new semantic work, so it does not keep
    lane 2 out of the night scan."""
    events = _run_due_reprocess_backlog_lane(monkeypatch, tmp_path, "2")
    assert events[0] == "extract"
    assert "context" in events[:6]


def test_lane2_resumes_a_carried_result_before_its_night_scan(monkeypatch, tmp_path):
    """At night lane 2 saves the result its extraction carried before it starts a scan."""

    def carried(module):
        extract = module.run_pending
        state = {"carried": False}

        def run_pending(*a, **k):
            out = extract(*a, **k)
            if "vital_policy" not in k:
                # the carry resume: it saves the carried result and keeps nothing
                return {"done": 1, "failed": 0, "left": 0, "carry": []}
            if not state["carried"]:
                state["carried"] = True
                return {**out, "carry": [{"synthetic": 1}]}
            return out

        monkeypatch.setattr(module, "run_pending", run_pending)

    events = [name for name, _, _ in _run_context_lane(
        monkeypatch, tmp_path, "2", BUSY, prepare=carried)]
    assert events[:3] == ["extract", "extract", "context"]


def test_a_turn_the_share_cap_blocks_does_not_use_up_the_yield(monkeypatch, tmp_path):
    """The yield to fresh extraction is recorded only on a turn that could scan: a post
    extracted while the share cap blocked the scan does not let the first turn under the cap
    scan ahead of a post that is waiting by then."""
    fresh = [2]   # two arrivals; each extraction turn takes one

    def prepare(module):
        class CapUntilOne(module._ContextScanShare):
            def allow_scan(self, now):
                return now >= 1.0

        extract = module.run_pending

        def run_pending(*a, **k):
            fresh[0] = max(0, fresh[0] - 1)
            return extract(*a, **k)

        monkeypatch.setattr(module, "_ContextScanShare", CapUntilOne)
        monkeypatch.setattr(module, "run_pending", run_pending)
        monkeypatch.setattr(module, "_extraction_pending",
                            lambda led, *, recent_only, **kw: recent_only and fresh[0] > 0)

    events = [name for name, _, _ in _run_context_lane(
        monkeypatch, tmp_path, "3", BUSY, prepare=prepare)]
    assert events[:5] == ["extract", "semantic", "extract", "semantic", "context"]


def test_lane2_scans_even_while_qc_waits(monkeypatch, tmp_path):
    """QC backlog is not user-facing new semantic work, so it does not hold lane 2 out."""
    import mcs_util
    from extract_testkit import _ledger

    monkeypatch.setattr(mcs_util, "CONF_PATH", str(tmp_path / "config.json"))
    db = _ledger(tmp_path)
    _job(db, next_try=0, kind="extract_qc")
    real_semantic_pending = extract_llm_resident._semantic_pending

    def real_probes(module):
        _semantic_reader(monkeypatch)
        monkeypatch.setattr(module, "_open_resident_ledger", lambda _: db)
        monkeypatch.setattr(module, "_semantic_pending", real_semantic_pending)

    events = [name for name, _, _ in _run_context_lane(
        monkeypatch, tmp_path, "2", BUSY, prepare=real_probes)]
    assert events[:3] == ["extract", "semantic", "context"]


def _semantic_reader(monkeypatch, on=True):
    """Point the resident at a config whose semantic jobs a feature reads (or not)."""
    cfg = {"semantic": {"mode": "assist" if on else "off", "project_ids": [1]}}
    monkeypatch.setattr(extract_llm_resident, "load_config", lambda: cfg)


def _job(db, *, next_try, kind="semantic", payload=None):
    payload = json.dumps(payload if payload is not None else {
        "eligible": True, "notification_free": False})
    db.db.execute("INSERT INTO fetch_jobs(kind,project_id,message_id,payload,state,next_try,"
                  "created_at,updated_at) VALUES(?,1,1,?,'pending',?,0,0)",
                  (kind, payload, next_try))


def test_context_backlog_probes_read_real_extraction_and_semantic_rows(tmp_path, monkeypatch):
    """The yield probes answer from real rows: work the next turn could run counts, and
    nothing else does."""
    import time

    import mcs_util
    from extract_testkit import _ledger, _message
    monkeypatch.setattr(mcs_util, "CONF_PATH", str(tmp_path / "config.json"))
    _semantic_reader(monkeypatch)
    module = extract_llm_resident
    db = _ledger(tmp_path)
    try:
        assert module._extraction_pending(db, recent_only=False) is False
        assert module._semantic_pending(db, due_only=False) is False
        db.save_messages([_message(body="合成の本文です。" * 20)])
        db.db.execute("UPDATE messages SET notified_at=?", (time.time() - 2 * 86400,))
        assert module._extraction_pending(db, recent_only=True) is False
        assert module._extraction_pending(db, recent_only=False) is True
        assert module._context_priority_pending(db) is False
        db.db.execute("UPDATE messages SET notified_at=?", (time.time(),))
        assert module._extraction_pending(db, recent_only=True) is True
        assert module._context_priority_pending(db) is True
        # an admission set that leaves the post out, or another shard, selects nothing
        assert module._extraction_pending(db, recent_only=False, admitted_ids=set()) is False
        assert module._extraction_pending(db, recent_only=False, admitted_ids={1}) is True
        assert module._extraction_pending(db, recent_only=False, shard=(0, 2)) is False
        assert module._extraction_pending(db, recent_only=False, shard=(1, 2)) is True
        # semantic jobs; an empty admission set leaves the extraction side empty
        nothing = {"admitted_ids": set()}
        _job(db, next_try=time.time() + 3600)
        assert module._semantic_pending(db, due_only=True) is False
        assert module._semantic_pending(db, due_only=False) is True
        db.db.execute("UPDATE fetch_jobs SET next_try=0 WHERE kind='semantic'")
        assert module._semantic_pending(db, due_only=True) is True
        assert module._context_priority_pending(db, **nothing) is True
        db.db.execute("DELETE FROM fetch_jobs")
        _job(db, next_try=0, payload={
            "eligible": True, "notification_free": True, "reprocess_only": True})
        assert module._semantic_pending(db, due_only=True) is False
        assert module._semantic_pending(db, due_only=False) is False
        assert module._context_priority_pending(db, **nothing) is False
        db.db.execute("DELETE FROM fetch_jobs")
        _job(db, next_try=0, kind="extract_qc")
        assert module._semantic_pending(db, due_only=True) is False
        db.db.execute("DELETE FROM fetch_jobs")
        _job(db, next_try=0)
        # semantic jobs no feature reads stay queued unrun: they are not work for the lane
        _semantic_reader(monkeypatch, on=False)
        assert module._semantic_pending(db, due_only=False) is False
    finally:
        db.close()


def test_extraction_probe_skips_retry_waits_and_other_lanes_claims(tmp_path, monkeypatch):
    """A post waiting out its retry backoff, or claimed by another lane, is not work this
    lane's next extraction turn could select, so a scan does not yield to it."""
    import time

    import extract_llm
    import inference_dependency_loss
    import mcs_util
    from extract_testkit import _hash, _ledger, _message
    from inference_version import CURRENT_VERSION, VERSION_KEY
    monkeypatch.setattr(mcs_util, "CONF_PATH", str(tmp_path / "config.json"))
    _semantic_reader(monkeypatch, on=False)
    module = extract_llm_resident
    db = _ledger(tmp_path)
    try:
        db.save_messages([_message(body="合成の本文です。" * 20)])
        db.db.execute("UPDATE messages SET notified_at=?", (time.time(),))
        db.db.commit()
        error = db.artifact_add(extract_llm.KIND, "{}", project_id=1, message_id=1,
                                model=extract_llm.MODEL,
                                meta={VERSION_KEY: CURRENT_VERSION, "hash": _hash(db, 1),
                                      "extract_version": extract_llm.EXTRACT_VERSION,
                                      "error": 1, "attempts": 1, "next_try": time.time() + 3600})
        assert module._context_priority_pending(db) is False
        db.db.execute("DELETE FROM artifacts WHERE artifact_id=?", (error,))
        db.db.commit()   # the claim below opens its own writer transaction
        assert module._context_priority_pending(db) is True
        row = dict(db.db.execute("SELECT * FROM messages WHERE message_id=1").fetchone())
        row["_source_binding"] = inference_dependency_loss.source_binding(db.db, 1, 1)
        assert extract_llm._claim(db, row) is not None
        assert module._context_priority_pending(db) is False
    finally:
        db.close()


def test_a_failing_probe_keeps_the_lane_order_without_it(tmp_path, monkeypatch, capsys):
    """A probe that cannot read answers False, so the scan does not yield to phantom work.
    One record per failure streak."""
    import mcs_util
    from extract_testkit import _ledger
    monkeypatch.setattr(mcs_util, "CONF_PATH", str(tmp_path / "config.json"))
    _semantic_reader(monkeypatch)
    db = _ledger(tmp_path)
    db.close()   # every read now raises
    module = extract_llm_resident
    assert module._context_priority_pending(db) is False
    records = [line for line in capsys.readouterr().err.splitlines() if "context_probe_error" in line]
    assert len(records) == 1

"""A scanned source reaches the overview before its audit; the audit result follows it."""
import pytest

import patient_context_quality_controller
import patient_context_refresh_readiness as readiness
import patient_context_refresh_state as state
import patient_context_refresh_sources as sources
import patient_context_schedule
from anthropic_context_testkit import CFG, _REPAIR_BED, cloud, drain, runtime, source_repair, step
from test_patient_context_refresh import document, seed

__all__ = ['runtime', 'cloud', 'source_repair']


@pytest.fixture
def overview_before_audit(monkeypatch):
    rotate = patient_context_schedule.lane_rotation

    def rotation(best, bookmark):
        if 'A' in best and 'C' in best:
            best = {lane: unit for lane, unit in best.items() if lane != 'C'}
        return rotate(best, bookmark)

    monkeypatch.setattr(patient_context_schedule, 'lane_rotation', rotation)


def _publish_before_audit(runtime):
    led, _, _ = runtime
    for _ in range(12):
        step(runtime)
        if readiness.context_view_input(led.db, 1, cfg=CFG) is not None:
            break
    assert readiness.context_view_input(led.db, 1, cfg=CFG) is not None
    scan = document(led, state.SCAN)
    assert scan and scan['complete'] and not scan.get('audited')
    return led


def test_scanned_source_is_shown_before_its_audit_and_a_pass_keeps_the_overview(
        runtime, cloud, overview_before_audit):
    seed(runtime[0], body='本人の生活環境: 完全合成の居住記録。')
    led = _publish_before_audit(runtime)
    proof = readiness.inference_coverage(led.db, 1, CFG)
    assert proof['status'] == 'audit_pending' and not proof['complete']
    assert proof['publication_eligible'] is True
    overviews = [row['artifact_id'] for row in led.artifacts(state.KIND, project_id=1)]
    shown = readiness.context_view_input(led.db, 1, cfg=CFG)
    drain(runtime)
    assert document(led, state.SCAN)['audited']
    # The audit passed without changing a fact: no new overview, and the same one stays shown.
    assert [row['artifact_id'] for row in led.artifacts(state.KIND, project_id=1)] == overviews
    assert readiness.context_view_input(led.db, 1, cfg=CFG) == shown
    assert readiness.inference_coverage(led.db, 1, CFG)['complete']


@pytest.mark.parametrize('outcome', ['held', 'failed'])
def test_audit_that_refuses_the_source_takes_it_out_of_the_overview(
        runtime, cloud, overview_before_audit, monkeypatch, outcome):
    seed(runtime[0], body='本人の生活環境: 完全合成の居住記録。')
    led = _publish_before_audit(runtime)
    original = patient_context_quality_controller._quality_step

    def refuse(*args, **kwargs):
        if kwargs.get('source') is not None:
            return outcome, None
        return original(*args, **kwargs)

    monkeypatch.setattr(patient_context_quality_controller, '_quality_step', refuse)
    for _ in range(4):
        step(runtime)
        if readiness.context_view_input(led.db, 1, cfg=CFG) is None:
            break
    assert readiness.context_view_input(led.db, 1, cfg=CFG) is None
    assert not readiness.inference_coverage(led.db, 1, CFG)['complete']


def test_saved_source_rejection_hides_overview_until_repair_is_adopted(
        runtime, source_repair, overview_before_audit, monkeypatch):
    led = _publish_before_audit(runtime)
    _, clock, _ = runtime
    failure_kind = state._quality_kind(state.QUALITY_FAIL, {"purpose": "source"})
    for _ in range(8):
        step(runtime)
        if led.artifacts(failure_kind, project_id=1):
            break
    assert led.artifacts(failure_kind, project_id=1)
    assert not source_repair["sent"]

    def scan_state():
        snapshot = sources._snapshot(led.db, 1, CFG, hydrate=False)
        scans = sources._current_scans(led.db, 1, snapshot["sources"], snapshot["route"], cfg=CFG)
        return snapshot["sources"], scans

    scoped_sources, scans = scan_state()
    _, overview_meta = state._latest(led.db, state.KIND, 1)
    assert scans[1]["complete"] and scans[1]["quality_state"] == "pending"
    assert not sources._scan_usable(scans[1])
    assert sources._scan_facts_sig(scoped_sources, scans) != overview_meta["scan_facts_sig"]
    assert readiness.context_view_input(led.db, 1, cfg=CFG) is None

    with monkeypatch.context() as unavailable:
        def cannot_bind(*args, **kwargs):
            raise ValueError("patient_source_quality_scope")

        unavailable.setattr(sources, "_source_quality_capture", cannot_bind)
        scoped_sources, scans = scan_state()
        assert not sources._scan_usable(scans[1])
        assert sources._scan_facts_sig(scoped_sources, scans) != overview_meta["scan_facts_sig"]
        snapshot = sources._snapshot(led.db, 1, CFG)
        assert sources._all_facts(led.db, 1, snapshot, "synthetic", cfg=CFG) == ([], 0)
        assert readiness.context_view_input(led.db, 1, cfg=CFG) is None

    with monkeypatch.context() as blocked:
        blocked.setattr(patient_context_quality_controller, "_source_quality_repair_step",
                        lambda *args, **kwargs: ("deferred", None))
        assert step(runtime)["reason"] == "source_quality_deferred"
        assert not sources._scan_usable(scan_state()[1][1])
        assert readiness.context_view_input(led.db, 1, cfg=CFG) is None

    clock.wall += 3 * 3600 + 61
    drain(runtime)
    assert source_repair["sent"]
    repaired = scan_state()[1][1]
    assert repaired["accepted_candidate_ref"] and sources._scan_usable(repaired)
    overview = readiness.context_view_input(led.db, 1, cfg=CFG)
    assert overview is not None and _REPAIR_BED in {fact["text"] for fact in overview["facts"]}

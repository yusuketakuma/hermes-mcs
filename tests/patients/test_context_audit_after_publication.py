"""A scanned source reaches the overview before its audit; the audit result follows it."""
import pytest

import patient_context_quality_controller
import patient_context_refresh_readiness as readiness
import patient_context_refresh_state as state
import patient_context_schedule
from anthropic_context_testkit import CFG, cloud, drain, runtime, step
from test_patient_context_refresh import document, seed

__all__ = ['runtime', 'cloud']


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
    seed(led, body='本人の生活環境: 完全合成の居住記録。')
    for _ in range(12):
        step(runtime)
        if readiness.context_view_input(led.db, 1, cfg=CFG) is not None:
            break
    scan = document(led, state.SCAN)
    assert scan and scan['complete'] and not scan.get('audited')
    return led


def test_scanned_source_is_shown_before_its_audit_and_a_pass_keeps_the_overview(
        runtime, cloud, overview_before_audit):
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

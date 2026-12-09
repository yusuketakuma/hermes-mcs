"""Which gate held a source repair, and another input's spent summary repair refusing only a new paid one (#874)."""
import json

import pytest

import extract_llm as worker
import patient_context_artifacts as context_artifacts
import patient_context_quality_controller as controller
import patient_context_refresh_sources as sources
import patient_context_refresh_state as state
from anthropic_context_testkit import CFG, _REPAIR_BED, _REPAIR_HOME, cloud, runtime, source_repair
from inference_version import CURRENT_VERSION, VERSION_KEY
from test_context_local_source_repair import _cloud_off, _local_model, _repair_calls, _rows, _run, _scan, _until_failed
from test_patient_summary_quality import repair

__all__ = ['runtime', 'cloud', 'source_repair', 'repair']

# These tests follow one source through scan, audit and overview in that order.
pytestmark = pytest.mark.usefixtures('audit_before_overview')


def _spend_another_source_repair(led):
    """Another input of the same raw source already spent its one repair."""
    led.db.execute('BEGIN')
    try:
        captured = sources._source_quality_capture(led.db, 1, CFG, 1, {'code': 'a' * 64, 'policy': 'b' * 64})
    finally:
        led.db.rollback()
    source = captured['sources'][0]
    origin = context_artifacts.repair_origin(
        source, context_artifacts.source_occurrence(led.db, 1, source), captured['qa_binding'],
        repair_input_key='f' * 64, audit_key='c' * 64, failure_key='d' * 64, chunks_sig=captured['chunks_sig'],
        protected_sig=state._facts_sig([]), receipts_sig='e' * 64, local=True)
    led.artifact_add(state.SOURCE_REPAIR, json.dumps({'phase': 'held', 'cursor': 0, 'split': 0}),
                     project_id=1, meta=origin)


def _unresolved(*_args, **_kwargs):
    raise ValueError('patient_context_source_repair_unresolved')


@pytest.mark.parametrize('gate', ['repair_other_spent', 'repair_evidence_unresolved', 'repair_headerless_work'])
def test_a_held_source_repair_names_the_gate_that_held_it(runtime, cloud, source_repair, monkeypatch, gate):
    led, _, _ = runtime
    _until_failed(runtime)
    if gate == 'repair_other_spent':
        _spend_another_source_repair(led)
    elif gate == 'repair_evidence_unresolved':
        # The audit evidence of the repair stays uncertain.
        monkeypatch.setattr(sources, '_source_repair_inputs', _unresolved)
    else:
        # Repair work of an earlier repair of this input is left without its header.
        monkeypatch.setattr(controller, '_headerless_repair_work', lambda *_args: True)
    _local_model(monkeypatch, runtime, [_REPAIR_HOME, _REPAIR_BED])
    _cloud_off(monkeypatch, cloud, 'mode_off')
    outcomes = _run(runtime, lambda: _scan(led).get('quality_state') == 'held')
    assert (outcomes[-1].get('lane'), outcomes[-1].get('quality_detail')) == ('C', gate), outcomes[-1]
    assert not _repair_calls(runtime) and not _rows(led, state.SOURCE_REPAIR_CANDIDATE)


def _spend_another_summary_repair(led):
    led.artifact_add(state.QUALITY_REPAIR, '{}', project_id=1,
                     meta={VERSION_KEY: CURRENT_VERSION, 'input_key': '9' * 64, 'candidate_key': '8' * 64})


def test_another_inputs_spent_summary_repair_leaves_the_local_repair(repair):
    led, run, facts, _, sent, enabled, _ = repair
    _spend_another_summary_repair(led)
    enabled[0] = False
    status, candidate = run()
    assert status == 'candidate' and candidate['fact_ids'] == [facts[1]['id'], facts[0]['id']]
    assert not sent and not led.artifacts('cloud_usage_reserve', project_id=1)
    assert len(led.artifacts(state.QUALITY_REPAIR)) == 1


def test_this_inputs_paid_summary_candidate_is_reused_after_another_input_spent_its_repair(repair):
    led, run, _, _, sent, _, _ = repair
    worker.load_config()['cloud_llm']['provider_profiles'] = {
        'anthropic': {'patient_context': 'sonnet-high', 'quality_repair': 'sonnet-high'}}
    status, result = run()
    assert status == 'candidate' and len(sent) == 1
    _spend_another_summary_repair(led)
    assert run() == ('candidate', result) and len(sent) == 1


def test_another_inputs_spent_summary_repair_still_refuses_a_new_paid_one(repair):
    led, run, _, _, sent, _, _ = repair
    _spend_another_summary_repair(led)
    with state.capture_quality_detail() as detail:
        assert run() == ('held', None)
    assert detail['code'] == 'repair_other_spent'
    assert not sent and not led.artifacts('cloud_usage_reserve', project_id=1)
    assert len(led.artifacts(state.QUALITY_REPAIR)) == 1

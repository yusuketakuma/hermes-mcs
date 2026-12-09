"""Synthetic local source-repair rows: every reader takes the marked format and refuses each mix (#851 LP2)."""
import json
from types import SimpleNamespace

import pytest

import inference_dependency_loss as dependency_loss
import patient_context_artifacts as context_artifacts
import patient_context_plan as context_plan
import patient_context_quality_receipts as receipts
import patient_context_refresh_sources as sources
import patient_context_refresh_state as state
from anthropic_context_testkit import CFG as CLOUD_CFG, cloud, drain
from test_patient_context_refresh import CFG as LOCAL_CFG, finish, runtime, seed

__all__ = ['runtime', 'cloud']

# The schedule may take the overview before the audit; these tests read one finished source.
pytestmark = pytest.mark.usefixtures('audit_before_overview')

LOCAL_MODEL = 'synthetic-local-repair'
ASSESSMENT = {'code': 'a' * 64, 'policy': 'b' * 64}


def _scanned(runtime, request, producer):
    """Finish one scan of source 1, made by the cloud or by the local model; return its config."""
    led, _, _ = runtime
    if producer == 'cloud':
        request.getfixturevalue('cloud')
        seed(led, body='見出しのない完全合成の居住記録。')
        drain(runtime)
        return CLOUD_CFG
    seed(led)
    finish(runtime)
    return LOCAL_CFG


def _stage(led, cfg):
    """Store one sealed local repair of source 1 with the format's own builders, not yet adopted."""
    led.db.execute('BEGIN')
    try:
        captured = sources._source_quality_capture(led.db, 1, cfg, 1, ASSESSMENT)
    finally:
        led.db.rollback()
    source, identity, binding = captured['sources'][0], captured['identity'], captured['qa_binding']
    occurrence = context_artifacts.source_occurrence(led.db, 1, source)
    repair_key = identity['source_input_key']
    origin = context_artifacts.repair_origin(
        source, occurrence, binding, repair_input_key=repair_key, audit_key=identity['audit_key'],
        failure_key=identity['failure_key'], chunks_sig=captured['chunks_sig'],
        protected_sig=state._facts_sig([]), receipts_sig='e' * 64, local=True)
    header = led.artifact_add(state.SOURCE_REPAIR, json.dumps({'phase': 'scanning', 'cursor': 0, 'split': 0,
                                                               'attempts': 0}), project_id=1, meta=origin)
    span = [0, source['body_length']]
    slot_meta = context_artifacts.local_repair_slot_meta(
        origin, context_artifacts.local_repair_unit_key(repair_key, span, 0), LOCAL_MODEL)
    slot = led.artifact_add(state.SOURCE_REPAIR_CANDIDATE, json.dumps(
        {'phase': 'complete', 'chunk_span': span, 'part': 0, 'parts': 1, 'facts': captured['facts']},
        ensure_ascii=False), project_id=1, message_id=1, model=LOCAL_MODEL, meta=slot_meta)
    _, facts, chunks_sig = sources._source_repair_parts(led.db, 1, source, binding, repair_key)
    seal = {'phase': 'ready', 'cursor': 1, 'split': 0, 'attempts': 0, 'chunks_sig': chunks_sig,
            'candidate_key': state._digest(sorted(state._facts_sig([fact]) for fact in facts.values()))}
    with led.db:
        led.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?', (json.dumps(seal), header))
    ref = {'repair_artifact_id': header, 'repair_input_key': repair_key,
           'candidate_key': seal['candidate_key'], 'chunks_sig': chunks_sig}
    return SimpleNamespace(source=source, occurrence=occurrence, binding=binding, header=header, slot=slot,
                           ref=ref, repair_key=repair_key, origin=origin, slot_meta=slot_meta)


def _adopt(led, staged):
    """Point the scan at the candidate, as the adoption after Jev's PASS writes it."""
    row = led.db.execute('SELECT artifact_id,content FROM artifacts WHERE kind=? AND project_id=1 '
                         'ORDER BY artifact_id DESC LIMIT 1', (state.SCAN,)).fetchone()
    content = {**json.loads(row[1]), 'accepted_candidate_ref': staged.ref, 'source_occurrence_version': 1,
               'source_occurrence': staged.occurrence}
    with led.db:
        led.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?',
                       (json.dumps(content, ensure_ascii=False), row[0]))


def _set_meta(led, artifact_id, change):
    meta = json.loads(led.db.execute('SELECT meta FROM artifacts WHERE artifact_id=?', (artifact_id,)).fetchone()[0])
    change(meta)
    with led.db:
        led.db.execute('UPDATE artifacts SET meta=? WHERE artifact_id=?',
                       (json.dumps(meta, ensure_ascii=False), artifact_id))


def _read(led, staged, *, pid=1, occurrence=None, body_size=None):
    """The candidate read the adoption makes, bound to the scan's QA identity and occurrence."""
    occurrence = occurrence or staged.occurrence
    return context_artifacts.candidate_rows(
        led.db, pid, 1, staged.ref, source_sig=context_plan.source_signature(staged.source),
        binding=staged.binding, source_binding=occurrence['source_binding'], source_occurrence=occurrence,
        body_size=staged.source['body_length'] if body_size is None else body_size)


@pytest.mark.parametrize('producer', ['cloud', 'local'])
def test_every_reader_takes_a_local_repair_of_a_scan_from_either_backend(runtime, request, producer):
    """A local repair keeps the QA identity of the scan it repairs: a cloud scan's provider stays in
    its origin, and the parts name the local model only in their own provenance."""
    led, _, _ = runtime
    staged = _stage(led, _scanned(runtime, request, producer))
    assert (staged.binding['provider'] is not None) is (producer == 'cloud')
    assert staged.origin['repair_backend'] == 'local' and not set(context_artifacts.CLOUD_REPAIR_KEYS) & set(staged.slot_meta)
    receipts._quality_integrity(led.db, 1)
    units = sources._source_repair_units(led.db, 1, staged.repair_key)
    assert [(unit['artifact_id'], unit['phase']) for unit in units] == [(staged.slot, 'complete')]
    assert [row['artifact_id'] for row in _read(led, staged)] == [staged.slot]
    chunks = sources._source_repair_chunks(led.db, 1, staged.source, staged.binding, staged.ref)
    assert [chunk['_artifact_id'] for chunk in chunks] == [staged.slot]
    # A local mark beside a cloud repair's provider is never a valid read.
    with pytest.raises(ValueError):
        context_artifacts.staged_rows(
            led.db, 1, 1, staged.repair_key, source_sig=context_plan.source_signature(staged.source),
            binding=staged.binding, source_binding=staged.occurrence['source_binding'],
            body_size=staged.source['body_length'], repair_provider={'backend': 'anthropic', 'model': 'synthetic'},
            repair_backend='local')

    _adopt(led, staged)
    assert [row['artifact_id'] for row in context_artifacts.selected_rows(led.db, 1, 1)] == [staged.slot]
    led.db.execute('BEGIN')
    try:
        captured = dependency_loss.capture_tx(led.db, 1, 1)
    finally:
        led.db.rollback()
    assert not [gap for gap in captured['gaps'] if gap['kind'] == 'patient_context_candidate_unavailable']
    adopted = state._scan_sig(led.db, 1)
    with led.db:
        led.db.execute("UPDATE artifacts SET content=json_set(content,'$.synthetic',1) WHERE artifact_id=?",
                       (staged.slot,))
    assert state._scan_sig(led.db, 1) != adopted   # the scan signature covers the adopted local parts


def _unmark(meta):
    meta.pop('repair_backend')


@pytest.mark.parametrize('case', [
    'header_unmarked', 'slot_unmarked', 'slot_reservation', 'header_repair_provider', 'slot_model',
    'slot_phase_reserved', 'other_pid', 'other_occurrence', 'other_body_length', 'cloud_unreserved'])
def test_a_local_repair_is_refused_on_any_mix_or_other_input(runtime, request, case):
    led, _, _ = runtime
    staged = _stage(led, _scanned(runtime, request, 'cloud'))
    assert _read(led, staged)
    occurrence, body_size, pid = None, None, 1
    if case == 'header_unmarked':
        _set_meta(led, staged.header, _unmark)
    elif case == 'slot_unmarked':
        _set_meta(led, staged.slot, _unmark)
    elif case == 'slot_reservation':
        _set_meta(led, staged.slot, lambda meta: meta.update(
            reservation_artifact_id=1, reservation_id='0' * 32, request_fp='f' * 64))
    elif case == 'header_repair_provider':
        _set_meta(led, staged.header, lambda meta: meta.update(repair_provider=staged.binding['provider']))
    elif case == 'slot_model':
        with led.db:
            led.db.execute('UPDATE artifacts SET model=? WHERE artifact_id=?', ('synthetic-other-local', staged.slot))
    elif case == 'slot_phase_reserved':
        with led.db:
            led.db.execute("UPDATE artifacts SET content=json_set(content,'$.phase','reserved') WHERE artifact_id=?",
                           (staged.slot,))
    elif case == 'other_pid':
        # The same rows read for another patient: the stored occurrence names patient 1.
        with led.db:
            led.db.execute('UPDATE artifacts SET project_id=2 WHERE artifact_id IN (?,?)', (staged.header, staged.slot))
        pid = 2
    elif case == 'other_occurrence':
        occurrence = {**staged.occurrence, 'first_seen': (staged.occurrence['first_seen'] or 0) + 1}
    elif case == 'other_body_length':
        body_size = staged.source['body_length'] + 1
    else:
        # Rows without the mark are cloud rows, which still need their reservation.
        _set_meta(led, staged.header, _unmark)
        _set_meta(led, staged.slot, lambda meta: (meta.pop('repair_backend'), meta.pop('provenance')))
    with pytest.raises(ValueError):
        _read(led, staged, pid=pid, occurrence=occurrence, body_size=body_size)


@pytest.mark.parametrize('case', ['reservation', 'phase_reserved', 'mark', 'cloud_unreserved'])
def test_repair_units_and_integrity_hold_marked_rows_to_the_local_format(runtime, request, case):
    led, _, _ = runtime
    staged = _stage(led, _scanned(runtime, request, 'local'))
    if case == 'reservation':
        _set_meta(led, staged.slot, lambda meta: meta.update(reservation_id='0' * 32))
    elif case == 'phase_reserved':
        with led.db:
            led.db.execute("UPDATE artifacts SET content=json_set(content,'$.phase','reserved') WHERE artifact_id=?",
                           (staged.slot,))
    elif case == 'mark':
        _set_meta(led, staged.slot, lambda meta: meta.update(repair_backend='cloud'))
    else:
        _set_meta(led, staged.slot, _unmark)
    with pytest.raises(ValueError, match='patient_context_source_repair_invalid'):
        sources._source_repair_units(led.db, 1, staged.repair_key)
    if case != 'phase_reserved':
        with pytest.raises(ValueError, match='patient_summary_quality_metadata_invalid'):
            receipts._quality_integrity(led.db, 1)

"""Synthetic scan/summary contract split and per-artifact provenance (P0-2a, P0-2b)."""
import hashlib
import json
from pathlib import Path

import pytest

import extract_llm
import inference_dependency_loss as dependency_loss
import patient_context_artifacts as context_artifacts
import patient_context_plan as context_plan
import patient_context_projection as context_projection
import patient_context_refresh as context_refresh
import patient_context_refresh_readiness as readiness
import patient_context_refresh_sources as sources
import patient_context_refresh_state as state
import patient_context_scan
import patient_context_schedule
import patient_context_selection
from test_patient_context_refresh import CFG, document, finish, runtime as runtime, seed

__all__ = ['runtime']


def _code(*modules):
    return hashlib.sha256(b''.join(Path(module.__file__).read_bytes() for module in modules)).hexdigest()


def _rows(led, kind):
    return [json.loads(row[0]) for row in led.db.execute(
        'SELECT meta FROM artifacts WHERE kind=? AND project_id=1 ORDER BY artifact_id', (kind,))]


def test_contracts_hold_code_and_versions_but_no_backend_name():
    contract, summary = state._contract(), state._summary_contract()
    # Extraction generations and the item adapters are bound per source (P0-2b).
    assert set(contract) == {'version', state.VERSION_KEY, 'chunks', 'facts', 'scan_code', 'context'}
    assert set(summary) == {'version', 'code'} and summary['version'] == 'patient-context-summary/1'
    assert contract['version'] == 'patient-context-nightly/1'
    assert not {'model', 'provider', 'context_checks', 'state_code', 'dependency_code'} & set(contract)
    route = state._route({'local_llm': {'model': 'synthetic-named-local'}})
    assert 'synthetic-named-local' not in json.dumps([contract, summary])
    assert route['local_model'] == 'synthetic-named-local' and route['contract'] == contract
    assert route['provider'] is None and route['local_model_pinned'] is True


# The modules each contract generation stands for, and the bytes of them reviewed for each
# generation. An edit of a bound module fails the test below until it is classified:
# - the edit changes what a scan stores or what an overview selects or reads: raise
#   SCAN_GENERATION / SUMMARY_GENERATION and add an entry for the new generation;
# - the edit keeps that output (comments, renames, refactors, speed): replace the digest of
#   the current generation. Stored scans and overviews then stay current after the release.
BOUND = {'scan': (context_plan, patient_context_scan),
         'summary': (patient_context_selection, context_projection, dependency_loss)}
REVIEWED = {
    'scan': {1: 'd1b0bab24a01149b657ab6767036ddfeb72dc933b2444332ee818dd44051602c'},
    'summary': {1: '9eb56a20e3b0125d7897dd481614cc585aad09249de609b570901bd42c26c127'},
}


@pytest.mark.parametrize('name', ['scan', 'summary'])
def test_every_edit_of_a_bound_module_is_classified(name):
    generation = {'scan': state.SCAN_GENERATION, 'summary': state.SUMMARY_GENERATION}[name]
    assert set(REVIEWED[name]) == set(range(1, generation + 1))
    assert REVIEWED[name][generation] == _code(*BOUND[name]), (
        f'{name} contract modules changed: raise the generation if the output changes, '
        'otherwise record the new digest for the current generation')


# The identity stored artifacts carried when generations replaced the file digests. It never
# changes: REVIEWED above follows the files, this follows the stored artifacts.
FIRST_GENERATION = {
    'scan': 'ae22b17c9f9ad0ce1f3c230e508a1a981e80ef0442d43855da5ec96cb76e678e',
    'summary': 'be58533d66cdb3292212e8c508c58c64472dccbdf378260900e216ce1a8048bc',
}


def test_source_unit_key_and_backend_slot_fixed_values():
    source_sig = '1' * 64
    chunk_span = [3, 17]
    contract = {'version': 'patient-context-nightly/1', 'chunks': 2, 'facts': 2}
    occurrence = {'source_binding': '2' * 64, 'first_seen': 100.0, 'scope': {'project_id': 1}}
    cloud = {'backend': 'anthropic', 'model': 'claude-test', 'profile': None}
    local_meta = {
        'source_sig': source_sig, 'contract': contract, 'provider': None,
        'provenance': {'backend': 'local', 'model': 'synthetic', 'profile': None},
        'source_occurrence': occurrence, 'source_binding': '2' * 64,
    }
    cloud_meta = {
        'source_sig': source_sig, 'contract': contract, 'provider': cloud,
        'provenance': {'backend': 'anthropic', 'model': 'claude-test', 'profile': None},
        'source_occurrence': occurrence, 'source_binding': '2' * 64,
    }
    fallback_meta = {
        **local_meta, 'route_provider': cloud, 'local_fallback': True,
    }
    assert state._unit_key(source_sig, chunk_span, contract, None, 'synthetic', occurrence) == '101f4693a64fa7bcae4e555eb6528d53bba3ab255f055751aabcaa881df2b063'
    assert state._unit_key(source_sig, chunk_span, contract, cloud, None, occurrence) == '3626d74cc6f352e3a9a3c8ea3faaa75dd2c2b8444ee9c09529fa3a4d70478fcb'
    assert state._unit_key(source_sig, chunk_span, contract, cloud, 'synthetic', occurrence) == '910b911a2b0e96f440ea417473fd9ec324ea6e661b1ae348ed27a05c3047ad83'
    assert state._stored_unit_key(local_meta, chunk_span) == '101f4693a64fa7bcae4e555eb6528d53bba3ab255f055751aabcaa881df2b063'
    assert state._stored_unit_key(cloud_meta, chunk_span) == '3626d74cc6f352e3a9a3c8ea3faaa75dd2c2b8444ee9c09529fa3a4d70478fcb'
    assert state._stored_unit_key(fallback_meta, chunk_span) == '910b911a2b0e96f440ea417473fd9ec324ea6e661b1ae348ed27a05c3047ad83'
    assert state._artifact_meta(state.SCAN, local_meta, 1)['backend_slot'] == '2e79478a2be139670f91c32a2865a8dd803eeed7cd73cf8be5d8cc526f49b33a'
    assert state._artifact_meta(state.SCAN, cloud_meta, 1)['backend_slot'] == '8c15ad6b3ca0be2e5016271073bbfe3530703eddc3d438416ad9549fd6fc0f3f'
    assert state._artifact_meta(state.SCAN, fallback_meta, 1)['backend_slot'] == '2e79478a2be139670f91c32a2865a8dd803eeed7cd73cf8be5d8cc526f49b33a'
    assert state._artifact_meta(state.SCAN_RESCAN, local_meta, 1)['backend_slot'] == '2e79478a2be139670f91c32a2865a8dd803eeed7cd73cf8be5d8cc526f49b33a'


def test_contract_code_follows_the_generation_not_the_file_bytes():
    assert state._SCAN_CODE == state._generation_code('scan', state.SCAN_GENERATION)
    assert state._SUMMARY_CODE == state._generation_code('summary', state.SUMMARY_GENERATION)
    for name in ('scan', 'summary'):
        assert state._generation_code(name, 1) == FIRST_GENERATION[name]
    codes = {state._generation_code(name, generation)
             for name in ('scan', 'summary') for generation in (1, 2, 3)}
    assert len(codes) == 6 and all(len(code) == 64 for code in codes)
    assert state._checks() == state._digest([state._SCAN_CODE, state._SUMMARY_CODE])


def test_scheduling_code_is_in_neither_contract():
    schedule = Path(patient_context_schedule.__file__).read_bytes()
    for modules in BOUND.values():
        assert all(Path(module.__file__).read_bytes() != schedule for module in modules)


def test_summary_code_change_hides_publication_but_keeps_every_scan(runtime, monkeypatch):
    led, clock, _ = runtime
    seed(led)
    finish(runtime)
    before = sources._snapshot(led.db, 1, CFG)
    scans = sources._current_scans(led.db, 1, before['sources'], before['route'], cfg=CFG)
    assert scans and readiness.context_view_input(led.db, 1, cfg=CFG) is not None
    checks = state._checks()
    monkeypatch.setattr(state, '_SUMMARY_CODE', 'f' * 64)
    after = sources._snapshot(led.db, 1, CFG)
    assert after['source_sig'] != before['source_sig']
    assert after['scan_source_sig'] == before['scan_source_sig'] and after['contract'] == before['contract']
    assert sources._current_scans(led.db, 1, after['sources'], after['route'], cfg=CFG) == scans
    # The view never renders the stale read-time interpretation.
    assert readiness.context_view_input(led.db, 1, cfg=CFG) is None
    assert state._checks() != checks
    pending = readiness._pending(led.db, 1, CFG, now=clock.wall)[2]
    assert pending['A'] and not pending['B'] and not pending['C']


def test_scan_code_change_reopens_the_scans(runtime, monkeypatch):
    led, _, _ = runtime
    seed(led)
    finish(runtime)
    monkeypatch.setattr(state, '_SCAN_CODE', 'e' * 64)
    after = sources._snapshot(led.db, 1, CFG)
    assert sources._current_scans(led.db, 1, after['sources'], after['route'], cfg=CFG) == {}


@pytest.mark.parametrize('name', ['mcs_queries', 'patient_context', 'extract_llm'])
def test_loaded_extraction_code_enters_neither_patient_context_contract(monkeypatch, name):
    # mcs_queries (the source reader) and the item adapters change often; the
    # scan input they produce is bound per source instead of by their code.
    contract, summary = state._contract(), state._summary_contract()
    assert name in extract_llm._LOADED_SOURCE_DIGESTS
    monkeypatch.setitem(extract_llm._LOADED_SOURCE_DIGESTS, name, '0' * 64)
    assert state._contract() == contract and state._summary_contract() == summary


def test_stored_scan_facts_carry_no_temporal_and_reads_compute_it(runtime):
    led, _, _ = runtime
    seed(led)
    finish(runtime)
    chunks = [json.loads(row[0]) for row in led.db.execute(
        'SELECT content FROM artifacts WHERE kind=?', (state.CHUNK,))]
    stored = [fact for chunk in chunks for fact in chunk['facts']]
    assert stored and all('temporal' not in fact for fact in stored)
    snapshot = sources._snapshot(led.db, 1, CFG)
    source = snapshot['sources'][0]
    scan = sources._current_scans(led.db, 1, snapshot['sources'], snapshot['route'], cfg=CFG)[1]
    read = list(sources._scan_facts(led.db, 1, source, snapshot['route'], scan))
    assert read and all(fact['temporal'] == context_projection.annotate(fact, source['body_text']) for fact in read)
    assert all(fact['temporal'] for fact in document(led)['facts'])


def test_every_artifact_stores_its_local_provenance(runtime):
    led, _, _ = runtime
    seed(led)
    finish(runtime)
    expected = {'backend': 'local', 'model': 'synthetic', 'profile': None}
    for kind in (state.SCAN, state.CHUNK, state.KIND):
        metas = _rows(led, kind)
        assert metas and all(meta['provenance'] == expected and meta['model'] == 'synthetic'
                             and context_artifacts.provenance(meta) == expected for meta in metas)
        assert all('route_contract' not in meta and 'model' not in meta['contract'] for meta in metas)


def test_local_model_change_reuses_the_completed_scan_but_rebuilds_the_summary(runtime, monkeypatch):
    led, _, _ = runtime
    seed(led)
    finish(runtime)
    before = sources._snapshot(led.db, 1, CFG)
    before_scans = sources._current_scans(led.db, 1, before['sources'], before['route'], cfg=CFG)
    monkeypatch.setattr(context_refresh.local_llm, 'resolve', lambda cfg: ('http://invalid.test', 'synthetic-other'))
    changed = sources._snapshot(led.db, 1, CFG)
    # The scan is input evidence under the same contract: the local model only makes
    # the stored overview stale, never the completed source scan.
    assert changed['source_sig'] == before['source_sig']
    reused = sources._current_scans(led.db, 1, changed['sources'], changed['route'], cfg=CFG)
    assert reused == before_scans
    assert reused[1]['_source_meta']['provenance']['model'] == 'synthetic'
    assert readiness.context_view_input(led.db, 1, cfg=CFG) is None
    pending = readiness._pending(led.db, 1, CFG, now=None)[2]
    assert pending['A'] and not pending['B']


def _as_cloud_produced_rows(led, provider):
    """Rewrite the finished rows as if the cloud provider had produced them."""
    provenance = {'backend': provider['backend'], 'model': provider['model'], 'profile': None}
    for kind in (state.SCAN, state.CHUNK):
        for artifact_id, content, raw in led.db.execute(
                'SELECT artifact_id,content,meta FROM artifacts WHERE kind=? AND project_id=1', (kind,)).fetchall():
            meta = {key: value for key, value in json.loads(raw).items()
                    if key not in ('route_provider', 'local_fallback')}
            meta.update(provider=provider, model=provider['model'], provenance=provenance)
            if kind == state.CHUNK:
                doc = json.loads(content)
                meta['unit_key'] = state._stored_unit_key(meta, doc['chunk_span'])
                meta['chunk_key'] = state._digest([meta['unit_key'], doc['part']])
            led.db.execute('UPDATE artifacts SET meta=? WHERE artifact_id=?', (json.dumps(meta), artifact_id))
    led.db.commit()


def _as_cloud_route_fallback(led, provider):
    """Rewrite the finished local rows as the fallback a cloud route would have stored."""
    for kind in (state.SCAN, state.CHUNK):
        for artifact_id, content, raw in led.db.execute(
                'SELECT artifact_id,content,meta FROM artifacts WHERE kind=? AND project_id=1', (kind,)).fetchall():
            meta = {**json.loads(raw), 'route_provider': provider, 'local_fallback': True}
            if kind == state.CHUNK:
                doc = json.loads(content)
                meta['unit_key'] = state._stored_unit_key(meta, doc['chunk_span'])
                meta['chunk_key'] = state._digest([meta['unit_key'], doc['part']])
            led.db.execute('UPDATE artifacts SET meta=? WHERE artifact_id=?', (json.dumps(meta), artifact_id))
    led.db.commit()


def test_local_route_reuses_a_complete_cloud_route_fallback_scan(runtime):
    led, _, _ = runtime
    seed(led)
    finish(runtime)
    _as_cloud_route_fallback(led, {'backend': 'synthetic-cloud', 'model': 'synthetic-cloud-model'})
    snapshot = sources._snapshot(led.db, 1, CFG)
    assert snapshot['route']['provider'] is None
    scans = sources._current_scans(led.db, 1, snapshot['sources'], snapshot['route'], cfg=CFG)
    assert scans and scans[1]['complete'] and scans[1]['_source_meta']['local_fallback'] is True
    assert readiness._pending(led.db, 1, CFG, now=None)[2]['B'] is False


def test_cloud_produced_complete_scan_is_reused_after_cloud_is_stopped(runtime):
    led, _, _ = runtime
    seed(led)
    finish(runtime)
    provider = {'backend': 'synthetic-cloud', 'model': 'synthetic-cloud-model'}
    _as_cloud_produced_rows(led, provider)
    snapshot = sources._snapshot(led.db, 1, CFG)
    assert snapshot['route']['provider'] is None
    scans = sources._current_scans(led.db, 1, snapshot['sources'], snapshot['route'], cfg=CFG)
    assert scans and scans[1]['complete'] and scans[1]['_provider_contract'] == provider
    assert readiness._pending(led.db, 1, CFG, now=None)[2]['B'] is False
    facts = list(sources._scan_facts(led.db, 1, snapshot['sources'][0], snapshot['route'], scans[1]))
    assert facts


def test_live_route_without_a_local_model_value_never_accepts_a_local_row():
    contract = state._contract()
    meta = {'contract': contract, 'model': 'synthetic',
            'provenance': {'backend': 'local', 'model': 'synthetic', 'profile': None}}
    pinned = {'contract': contract, 'provider': None, 'local_model': None, 'local_model_pinned': True}
    assert not context_artifacts.route_accepts(pinned, meta)
    assert context_artifacts.route_accepts({**pinned, 'local_model': 'synthetic'}, meta)
    # Only the explicit snapshot-reader flag accepts the stored model.
    assert context_artifacts.route_accepts({**pinned, 'local_model_pinned': False}, meta)


def test_local_fallback_and_pure_local_rows_are_distinct_producers():
    contract = state._contract()
    provider = {'backend': 'synthetic-cloud', 'model': 'synthetic-cloud-model'}
    local = {'contract': contract, 'model': 'synthetic',
             'provenance': {'backend': 'local', 'model': 'synthetic', 'profile': None}}
    fallback = {**local, 'route_provider': provider, 'local_fallback': True}
    cloud = {'contract': contract, 'provider': provider, 'model': provider['model'],
             'provenance': {'backend': 'synthetic-cloud', 'model': provider['model'], 'profile': None}}
    local_route = {'contract': contract, 'provider': None, 'local_model': 'synthetic', 'local_model_pinned': True}
    cloud_route = {**local_route, 'provider': provider}
    assert context_artifacts.route_accepts(local_route, local) and not context_artifacts.route_accepts(local_route, fallback)
    assert context_artifacts.route_accepts(cloud_route, fallback) and not context_artifacts.route_accepts(cloud_route, local)
    assert context_artifacts.route_accepts(cloud_route, cloud) and not context_artifacts.route_accepts(local_route, cloud)
    # A cloud artifact never depends on the local model.
    assert context_artifacts.route_accepts({**cloud_route, 'local_model': 'synthetic-other'}, cloud)
    assert not context_artifacts.route_accepts({**cloud_route, 'local_model': 'synthetic-other'}, fallback)
    assert {key: fallback.get(key) for key in context_artifacts.BINDING_KEYS} != {
        key: local.get(key) for key in context_artifacts.BINDING_KEYS}
    # Source QA keeps the provider of the route but never a local model.
    assert context_artifacts.quality_binding(fallback) == context_artifacts.quality_binding(cloud_route)
    assert context_artifacts.quality_binding(local) == {'contract': contract, 'provider': None}
    for broken in ({**fallback, 'local_fallback': False}, {**cloud, 'route_provider': provider},
                   {**local, 'provenance': {**local['provenance'], 'backend': 'synthetic-cloud'}},
                   {**cloud, 'provenance': {**cloud['provenance'], 'backend': 'local'}},
                   {**local, 'model': 'synthetic-other'}):
        assert context_artifacts.provenance(broken) is None
        assert not any(context_artifacts.route_accepts(route, broken) for route in (local_route, cloud_route))


def test_completed_scan_reuse_is_cross_origin_but_contract_and_invalidation_still_bind(runtime):
    led, _, _ = runtime
    seed(led)
    finish(runtime)
    snapshot = sources._snapshot(led.db, 1, CFG)
    provider = {'backend': 'synthetic-cloud', 'model': 'synthetic-cloud-model'}
    cloud_route = {**snapshot['route'], 'provider': provider}
    scans = sources._current_scans(led.db, 1, snapshot['sources'], cloud_route, cfg=CFG)
    assert scans and scans[1]['complete']
    meta = scans[1]['_source_meta']
    assert sources._scan_row_accepts(cloud_route, scans[1], meta)
    assert not sources._scan_row_accepts(cloud_route, {**scans[1], 'complete': False}, {**meta, 'provenance': {'backend':'other','model':'other','profile':None}})
    wrong_contract = dict(meta, contract={**meta['contract'], 'scan_code': '0' * 64})
    assert not sources._scan_row_accepts(snapshot['route'], scans[1], wrong_contract)
    assert context_artifacts.quality_binding({'provider': provider, 'contract': meta['contract']}) != \
        context_artifacts.quality_binding(snapshot['route'])
    assert context_artifacts.quality_binding({'provider': provider, 'contract': meta['contract']})['provider'] == provider
    led.db.execute('UPDATE artifacts SET meta=json_set(meta,\'$.invalidated\',1) WHERE kind=? AND project_id=1', (state.SCAN,))
    led.db.commit()
    assert sources._current_scans(led.db, 1, snapshot['sources'], cloud_route, cfg=CFG) == {}

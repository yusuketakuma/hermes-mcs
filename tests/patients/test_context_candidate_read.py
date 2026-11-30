"""One source read per candidate of the patient-context selection (synthetic only)."""
import pytest

import mcs_queries
import patient_context_refresh as refresh
import patient_context_refresh_sources as sources
from test_context_cloud_update_identity import runtime
from test_patient_context_refresh import CFG, seed, step

__all__ = ['runtime']


def _seeded(runtime, patients=2, posts=3):
    ledger, _, _ = runtime
    for pid in range(1, patients + 1):
        for index in range(posts):
            seed(ledger, mid=pid * 10 + index, pid=pid, body=f'本人は合成の居室{pid}-{index}で生活しています。')
    return ledger


def _count_source_reads(monkeypatch):
    reads, real = [], mcs_queries.patient_context_sources

    def counted(db, pid, **kwargs):
        reads.append((pid, getattr(db, 'read_witness', None) is not None))
        return real(db, pid, **kwargs)

    monkeypatch.setattr(mcs_queries, 'patient_context_sources', counted)
    return reads


def _select(runtime):
    ledger, clock, _ = runtime
    observed = {}
    out = refresh._select_patient(ledger, CFG, clock.wall, clock.mono + 600, lambda: True, lambda pid: True,
                                  observed_out=observed)
    best = {lane: (snapshot, progress, published) for lane, (snapshot, progress, published) in out[0].items()}
    for snapshot, _, _ in best.values():
        # The proof is bound to the reader connection of its own pass.
        snapshot.pop('_readiness_proof', None)
    return best, out[1], out[3:], observed


@pytest.mark.parametrize('progressed', [0, 2, 40])
def test_a_candidate_reads_its_sources_once_outside_the_recorded_observation(runtime, monkeypatch, progressed):
    """Reproduction: each candidate read all its posts and extractions three to six times."""
    _seeded(runtime)
    for _ in range(progressed):
        step(runtime)
    reads = _count_source_reads(monkeypatch)
    _, _, counters, _ = _select(runtime)
    scanned = counters[0]
    plain = [pid for pid, recorded in reads if not recorded]
    assert scanned >= 1 and len(plain) == len(set(plain)) == scanned, (reads, counters)
    # The recorded readiness observation still makes every read itself, for its witness.
    assert all(count <= 1 for count in
               ([pid for pid, recorded in reads if recorded].count(pid) for pid in set(plain))), reads


@pytest.mark.parametrize('progressed', [0, 2, 5, 40])
def test_the_selection_is_the_same_with_and_without_the_shared_read(runtime, monkeypatch, progressed):
    ledger = _seeded(runtime)
    for _ in range(progressed):
        step(runtime)
    rotation = refresh.patient_context_refresh_state._latest(ledger.db, refresh.patient_context_refresh_state.PROGRESS, 0)
    shared = _select(runtime)
    # The scan bookmark moved: put it back so that the second pass reads the same candidates.
    with ledger.db:
        refresh.patient_context_refresh_state._replace(
            ledger, refresh.patient_context_refresh_state.PROGRESS, 0, rotation[0],
            refresh.patient_context_refresh_state._latest(ledger.db, refresh.patient_context_refresh_state.PROGRESS, 0)[1])
    monkeypatch.setattr(sources, '_reusable_read', lambda *args: False)
    reads = _count_source_reads(monkeypatch)
    separate = _select(runtime)
    assert shared == separate
    assert len([pid for pid, recorded in reads if not recorded]) > separate[2][0], reads


def test_a_read_is_reused_only_for_the_state_and_inputs_it_saw(runtime, monkeypatch):
    ledger = _seeded(runtime, patients=1)
    db = ledger.db
    fresh = sources._snapshot(db, 1, CFG, hydrate=False)
    scoped = sources._snapshot(db, 1, CFG, hydrate=False, source_keys=[10, 12])
    reads = _count_source_reads(monkeypatch)
    db.execute('BEGIN')
    try:
        read = sources._read_sources(db, 1, CFG)
        assert len(reads) == 1
        assert sources._snapshot(db, 1, CFG, hydrate=False, read=read) == fresh
        assert sources._snapshot(db, 1, CFG, hydrate=False, source_keys=[10, 12], read=read) == scoped
        assert len(reads) == 1
        # Each snapshot owns its rows: a caller that fills one in does not change the next.
        first = sources._snapshot(db, 1, CFG, hydrate=False, read=read)
        first['sources'][0]['body_text'] = 'synthetic'
        first['scope']['fetch_reason'] = 'synthetic'
        assert sources._snapshot(db, 1, CFG, hydrate=False, read=read) == fresh and len(reads) == 1
        # Another patient, another config object and a hydrated read are read for themselves.
        for kwargs in ({'pid': 2}, {'cfg': dict(CFG)}, {'hydrate': True}):
            before = len(reads)
            sources._snapshot(db, kwargs.get('pid', 1), kwargs.get('cfg', CFG), hydrate=kwargs.get('hydrate', False),
                              read=read)
            assert len(reads) == before + (kwargs.get('pid', 1) == 1), kwargs
        assert not sources._reusable_read(db, 2, CFG, False, read)
        # A write through the connection ends the reuse.
        seed(ledger, mid=19, pid=1, body='本人は合成の別棟で生活しています。')
    finally:
        if db.in_transaction:
            db.rollback()
    assert not sources._reusable_read(db, 1, CFG, False, read)
    db.execute('BEGIN')
    try:
        changed = sources._snapshot(db, 1, CFG, hydrate=False, read=read)
    finally:
        db.rollback()
    assert len(changed['sources']) == len(fresh['sources']) + 1
    # A recorded observation reads for itself, so that its witness sees each query.
    with sources._candidate_reader(ledger, runtime[1].mono + 600) as reader:
        read = sources._read_sources(reader.db, 1, CFG)
        assert sources._reusable_read(reader.db, 1, CFG, False, read)
        reader.db.read_witness = object()
        assert not sources._reusable_read(reader.db, 1, CFG, False, read)

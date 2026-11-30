"""The published overview stays shown while a newer one waits for its quality check (synthetic only)."""
import json

import pytest

import patient_context_quality_controller as controller
import patient_context_refresh_readiness as readiness
import patient_context_refresh_state as state
from test_context_cloud_update_identity import cloud, finish, real_cloud, runtime
from test_patient_context_refresh import seed, step

__all__ = ['cloud', 'real_cloud', 'runtime']

# These tests follow one source through scan, audit and overview in that order.
pytestmark = pytest.mark.usefixtures('audit_before_overview')

FIRST = '本人は合成の自宅で生活しています。'
SECOND = '本人は合成の通所施設を週2回利用しています。'


def _rows(ledger, pid=1):
    return [(row[0], json.loads(row[1]).get('published')) for row in ledger.db.execute(
        "SELECT artifact_id,meta FROM artifacts WHERE kind=? AND project_id=? ORDER BY artifact_id",
        (state.KIND, pid))]


def _texts(view):
    return sorted(fact['text'] for fact in view['facts'])


def _update(runtime, cfg, limit=40):
    """Run until the update is complete; yields the view and the overview rows after every pass."""
    ledger, clock, _ = runtime
    for _ in range(limit):
        result = step(runtime, cfg=cfg, local_admit=lambda: False)
        yield result, readiness.context_view_input(ledger.db, 1, cfg=cfg), _rows(ledger)
        if result['status'] == 'complete':
            return
        if result.get('generation_reason') == 'patient_context_generation_interval' and not result.get('done'):
            clock.wall += 3 * 3600   # the next overview of the day may start three hours after the last
    pytest.fail('synthetic update did not finish')


def test_the_published_overview_stays_shown_until_the_next_one_is_published(runtime, real_cloud):
    """Reproduction: every added record hid the patient's context until Jev had answered every page again."""
    ledger, _, _ = runtime
    cfg, _ = real_cloud
    finish(runtime, cfg)
    first = readiness.context_view_input(ledger.db, 1, cfg=cfg)
    assert _texts(first) == [FIRST] and _rows(ledger)[-1][1] is True and len(_rows(ledger)) == 1
    seed(ledger, mid=2, pid=1, body=SECOND, posted_at='2026-09-20T00:00:00+09:00')
    waiting = 0
    for result, view, rows in _update(runtime, cfg):
        assert view is not None, (result, rows)
        assert len(rows) <= 2 and sum(bool(published) for _, published in rows) == 1, rows
        if rows[-1][1] is not True:
            # A newer overview waits for its quality check: the display still reads the published one,
            # and says that a record is not reflected in it.
            waiting += 1
            assert rows[0][1] is True and _texts(view) == [FIRST], (result, rows)
            assert view['coverage']['unreflected'] == 1 and view['coverage']['partial'] is True
            assert state._latest(ledger.db, state.KIND, 1)[1]['published'] is False
            assert state._shown(ledger.db, 1)[1]['published'] is True
    assert waiting >= 1
    rows = _rows(ledger)
    assert len(rows) == 1 and rows[0][1] is True
    final = readiness.context_view_input(ledger.db, 1, cfg=cfg)
    assert _texts(final) == sorted([FIRST, SECOND]) and final['coverage']['unreflected'] == 0


def _unscoped_overview(runtime, *, whole_scan_sig=False):
    """A published overview bound to the whole patient, as stored before overviews recorded their sources."""
    from test_patient_context_refresh import CFG, finish as finish_local

    ledger, _, _ = runtime
    seed(ledger, body=FIRST)
    finish_local(runtime)
    row_id, doc, meta = state._shown_row(ledger.db, 1)
    whole = readiness.patient_context_refresh_sources._snapshot(ledger.db, 1, CFG, hydrate=False)
    meta.pop('source_scope')
    meta.pop('source_coverage')
    doc['source_sig'] = meta['source_sig'] = whole['source_sig']
    if whole_scan_sig:
        # Older still: no record of the facts it read, only the digest of every scan row.
        meta.pop('scan_facts_sig')
        meta['scan_sig'] = state._scan_sig(ledger.db, 1)
    with ledger.db:
        ledger.db.execute('UPDATE artifacts SET content=?, meta=? WHERE artifact_id=?',
                          (json.dumps(doc), json.dumps(meta), row_id))
    assert _texts(readiness.context_view_input(ledger.db, 1, cfg=CFG)) == [FIRST]
    return CFG


def _add_later_record(runtime):
    ledger, clock, _ = runtime
    seed(ledger, mid=2, body=SECOND)
    with ledger.db:
        ledger.db.execute('UPDATE messages SET first_seen=? WHERE message_id=2', (clock.wall + 1,))


def test_legacy_whole_signature_accepts_only_additions(runtime):
    ledger, _, _ = runtime
    cfg = _unscoped_overview(runtime)
    _add_later_record(runtime)
    view, coverage = readiness.context_view_read(ledger.db, 1, cfg=cfg)
    assert _texts(view) == [FIRST] and view['coverage']['unreflected'] == 1
    assert coverage['publication_eligible'] and not coverage['complete']
    seed(ledger, body='本人は合成の集合住宅へ転居しました。')
    assert readiness.context_view_input(ledger.db, 1, cfg=cfg) is None


def test_legacy_whole_scan_digest_follows_only_the_scans_it_read(runtime):
    ledger, _, _ = runtime
    cfg = _unscoped_overview(runtime, whole_scan_sig=True)
    _add_later_record(runtime)
    assert _texts(readiness.context_view_input(ledger.db, 1, cfg=cfg)) == [FIRST]
    # The scan of the added record is not one the overview read.
    with ledger.db:
        state._replace(ledger, state.SCAN, 1, {'complete': False}, {'source_key': 2}, 2)
    assert state._scan_sig(ledger.db, 1) != state._shown(ledger.db, 1)[1]['scan_sig']
    assert _texts(readiness.context_view_input(ledger.db, 1, cfg=cfg)) == [FIRST]
    # A scan it read has changed.
    with ledger.db:
        row_id, content = ledger.db.execute('SELECT artifact_id,content FROM artifacts WHERE kind=? AND message_id=1',
                                            (state.SCAN,)).fetchone()
        ledger.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?',
                          (json.dumps({**json.loads(content), 'checks': 'changed'}), row_id))
    assert readiness.context_view_input(ledger.db, 1, cfg=cfg) is None


def test_legacy_overview_is_hidden_when_a_record_time_cannot_be_compared(runtime):
    ledger, _, _ = runtime
    cfg = _unscoped_overview(runtime)
    _add_later_record(runtime)
    with ledger.db:
        ledger.db.execute("UPDATE messages SET first_seen='later' WHERE message_id=2")
    view, coverage = readiness.context_view_read(ledger.db, 1, cfg=cfg)
    assert view is None and not coverage['publication_eligible']


def _waiting_overview(runtime, cfg):
    """A published overview and a newer one that still waits for its quality check."""
    ledger, _, _ = runtime
    finish(runtime, cfg)
    seed(ledger, mid=2, pid=1, body=SECOND, posted_at='2026-09-20T00:00:00+09:00')
    for _, view, rows in _update(runtime, cfg):
        if rows[-1][1] is not True and len(rows) == 2:
            assert view is not None
            return
    pytest.fail('no overview waited for its quality check')


def test_the_kept_overview_is_hidden_when_its_own_record_changes(runtime, real_cloud):
    ledger, _, _ = runtime
    cfg, _ = real_cloud
    _waiting_overview(runtime, cfg)
    seed(ledger, mid=1, pid=1, body='本人は合成の集合住宅へ転居しました。', posted_at='2026-09-19T00:00:00+09:00')
    assert readiness.context_view_input(ledger.db, 1, cfg=cfg) is None


def test_the_kept_overview_is_hidden_when_publication_is_switched_off(runtime, real_cloud):
    ledger, _, _ = runtime
    cfg, _ = real_cloud
    _waiting_overview(runtime, cfg)
    off = {**cfg, 'extract': {'patient_context': {'enabled': True, 'publication': False}}}
    assert readiness.context_view_input(ledger.db, 1, cfg=off) is None


def test_the_kept_overview_is_hidden_when_its_quality_receipt_is_gone(runtime, real_cloud):
    ledger, _, _ = runtime
    cfg, _ = real_cloud
    _waiting_overview(runtime, cfg)
    shown = state._shown(ledger.db, 1)[1]
    with ledger.db:
        deleted = ledger.db.execute(
            "DELETE FROM artifacts WHERE kind=? AND project_id=1 AND json_extract(meta,'$.audit_key')=?",
            (state.QUALITY_PASS, shown['quality_audit_key'])).rowcount
    assert deleted == 1
    assert readiness.context_view_input(ledger.db, 1, cfg=cfg) is None


def test_the_wait_is_counted_as_a_shown_overview_with_work_in_progress(runtime, real_cloud):
    ledger, _, _ = runtime
    cfg, _ = real_cloud
    _waiting_overview(runtime, cfg)
    coverage = readiness.inference_coverage(ledger.db, 1, cfg)
    assert not coverage['complete'] and coverage['summary']['current']
    assert readiness.lane_metrics(ledger.db)['published'] == 1
    import patient_context_status
    counts = patient_context_status.state_counts(ledger.db)
    assert counts['partition']['published'] == 0 and counts['partition']['in_progress'] == 1


@pytest.mark.parametrize('refusal', ['held', 'failed'])
def test_a_refused_newer_overview_takes_the_kept_one_off_display(runtime, real_cloud, monkeypatch, refusal):
    ledger, clock, _ = runtime
    cfg, _ = real_cloud
    _waiting_overview(runtime, cfg)
    kept, newest = _rows(ledger)
    monkeypatch.setattr(controller, '_quality_step', lambda *args, **kwargs: (refusal, None))
    for _ in range(12):
        result = step(runtime, cfg=cfg, local_admit=lambda: False)
        if result.get('reason') == 'summary_quality_' + refusal:
            break
        clock.wall += 61
        clock.mono += 61
    else:
        pytest.fail('the quality check never refused the newer overview')
    # As before the change: an overview the quality check refused leaves nothing on display.
    assert _rows(ledger) == [newest]
    assert readiness.context_view_input(ledger.db, 1, cfg=cfg) is None


@pytest.mark.parametrize('wait', ['unknown', 'deferred'])
def test_an_unsettled_quality_check_leaves_the_kept_overview_shown(runtime, real_cloud, monkeypatch, wait):
    ledger, clock, _ = runtime
    cfg, _ = real_cloud
    _waiting_overview(runtime, cfg)
    rows = _rows(ledger)
    monkeypatch.setattr(controller, '_quality_step', lambda *args, **kwargs: (wait, None))
    for _ in range(12):
        result = step(runtime, cfg=cfg, local_admit=lambda: False)
        if result.get('reason') == 'summary_quality_' + wait:
            break
        clock.wall += 61
        clock.mono += 61
    else:
        pytest.fail('the quality check was never asked')
    assert _rows(ledger) == rows
    assert _texts(readiness.context_view_input(ledger.db, 1, cfg=cfg)) == [FIRST]


def test_no_overview_is_kept_while_publication_is_off(runtime, real_cloud):
    """An unpublished overview that will never be published must not sit behind a kept one."""
    ledger, _, _ = runtime
    cfg, _ = real_cloud
    finish(runtime, cfg)
    published, = _rows(ledger)
    off = {**cfg, 'extract': {'patient_context': {'enabled': True, 'publication': False}}}
    seed(ledger, mid=2, pid=1, body=SECOND, posted_at='2026-09-20T00:00:00+09:00')
    for _, _, rows in _update(runtime, off):
        assert len(rows) == 1, rows
    (newest, is_published), = _rows(ledger)
    assert newest > published[0] and is_published is False
    assert state._shown_row(ledger.db, 1)[0] == newest
    assert readiness.inference_coverage(ledger.db, 1, off)['complete']
    assert readiness.context_view_input(ledger.db, 1, cfg=off) is None


def test_only_the_published_row_is_kept(runtime):
    ledger, _, _ = runtime

    def save(published, text, keep=None):
        with ledger.db:
            return state._replace(ledger, state.KIND, 1, {'text': text}, {'published': published}, keep=keep)

    assert state._shown_row(ledger.db, 1) == (None, {}, {})
    first = save(True, 'first')
    assert state._shown_row(ledger.db, 1)[:2] == (first, {'text': 'first'})
    # Each unpublished overview replaces the one before it and leaves the published one.
    for text in ('second', 'third'):
        newest = save(False, text, keep=state._shown_row(ledger.db, 1)[0])
        assert [row[0] for row in _rows(ledger)] == [first, newest]
        assert state._shown(ledger.db, 1)[0] == {'text': 'first'}
        assert state._latest(ledger.db, state.KIND, 1)[0] == {'text': text}
    # A published overview replaces both.
    last = save(True, 'fourth')
    assert _rows(ledger) == [(last, True)] and state._shown(ledger.db, 1)[0] == {'text': 'fourth'}
    # An unpublished overview saved without ``keep`` replaces the published one: the newest row is
    # read, and the display's own checks refuse it.
    only = save(False, 'fifth')
    assert _rows(ledger) == [(only, False)] and state._shown_row(ledger.db, 1)[:2] == (only, {'text': 'fifth'})
    with ledger.db:
        ledger.db.execute('BEGIN IMMEDIATE')
        assert state._drop_kept_tx(ledger.db, 1) is False
    with pytest.raises(RuntimeError, match='patient_context_source_transaction_required'):
        state._drop_kept_tx(ledger.db, 1)
    # Only a published row behind an unpublished newest one is dropped.
    with ledger.db:
        state._replace(ledger, state.KIND, 1, {'text': 'sixth'}, {'published': True})
        newest = state._replace(ledger, state.KIND, 1, {'text': 'seventh'}, {'published': False},
                                keep=state._shown_row(ledger.db, 1)[0])
        assert state._drop_kept_tx(ledger.db, 1) is True and state._drop_kept_tx(ledger.db, 1) is False
    assert _rows(ledger) == [(newest, False)]

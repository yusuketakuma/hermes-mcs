"""Synthetic rejected saves retain only a finite owner-bound selection wait."""
import extract_llm_carry
import extract_llm_context
import extract_llm_errors
import cloud_inference
import extract_llm_runner
import extract_llm_store
from dataclasses import replace
import json

import pytest

import extract_llm as worker
from extract_testkit import _ledger, _message
from test_anthropic_runtime import old, routed as routed
from test_lane_slot_and_lock import _lock_stub


def claim_rows(ledger):
    return [dict(row) for row in ledger.db.execute(
        "SELECT * FROM fetch_jobs WHERE kind='extract_claim' ORDER BY message_id")]


@pytest.mark.parametrize('path', ['normal', 'tail', 'carry'])
def test_rejected_save_yields_next_pass_to_healthy_source(routed, monkeypatch, tmp_path, path):
    ledger, _cfg, calls, _reserves, _results = routed
    old(ledger, mid=1, pid=2)
    old(ledger, mid=2, pid=2)
    atomic = worker._commit_extraction_atomic
    rejected = []
    def reject_head(db, row, *args, **kwargs):
        if row['message_id'] == 2:
            assert worker._persist_chunks(db, row, {0: json.loads(args[0])}, args[1],
                chunk_size=row['_chunk_size'], lease=row['_current_lease'], guard=row['_checkpoint_guard'])
            row['_checkpoint_conflict'] = True
            rejected.append(row)
        return atomic(db, row, *args, **kwargs)
    monkeypatch.setattr(worker, '_commit_extraction_atomic', reject_head)
    monkeypatch.setattr(extract_llm_runner, '_commit_extraction_atomic', worker._commit_extraction_atomic)
    lock = _lock_stub(monkeypatch, tmp_path,
                      blocked_after_call=None if path == 'carry' else 60 if path == 'tail' else 0)
    options = {'per_write_lock': True} if path != 'normal' else {}
    if path == 'carry':
        options.update(write_wait_s=1, carry=[])
    first = worker.run_pending(ledger, limit=1, budget_s=180, **options)
    if path == 'carry':
        assert first['done'] == first['deferred'] == 0 and len(first['carry']) == 1
        lock['blocked'] = 0
        settled, count, _pids = worker._settle_carry(ledger, first['carry'], report=False)
        assert count == 1 and not first['carry']
        assert settled['deferred'] == 1 and settled['defer_reasons'] == {'commit_checkpoint': 1}
    else:
        assert first['done'] == first['failed'] == 0 and first['deferred'] == 1
        assert first['defer_reasons'] == {'commit_checkpoint': 1}
    assert len(rejected) == 1
    waiting = claim_rows(ledger)
    assert len(waiting) == 1 and waiting[0]['message_id'] == 2
    now = worker.time.time()
    assert now < waiting[0]['next_try'] <= now + worker._PREPARE_HOLD_S
    evidence = [tuple(row) for row in ledger.db.execute(
        "SELECT * FROM artifacts WHERE message_id=2 ORDER BY artifact_id")]
    assert any(row['kind'] == 'extract_llm_chunk' for row in ledger.db.execute(
        'SELECT kind FROM artifacts WHERE message_id=2'))
    lock['blocked'] = 0
    second = worker.run_pending(ledger, limit=1, budget_s=180)
    assert second['done'] == 1 and second['failed'] == second['deferred'] == 0
    assert len(rejected) == 1 and not calls
    assert claim_rows(ledger) == waiting
    assert [tuple(row) for row in ledger.db.execute(
        "SELECT * FROM artifacts WHERE message_id=2 ORDER BY artifact_id")] == evidence


@pytest.mark.parametrize('boundary', ['owner', 'lease', 'source', 'expired', 'expired_after_owner', 'missing_binding', 'normal'])
def test_release_hold_never_fences_a_foreign_or_changed_occurrence(tmp_path, monkeypatch, boundary):
    ledger = _ledger(tmp_path)
    try:
        ledger.save_messages([_message(body='完全合成の対象本文')])
        row = dict(ledger.db.execute('SELECT * FROM messages WHERE message_id=1').fetchone())
        lease = worker._claim(ledger, row)
        assert lease is not None
        row['_commit_hold'] = boundary != 'normal'
        # These opaque synthetic receipts/checkpoints must not be touched by selection bookkeeping.
        for kind in ('extract_llm_chunk', 'cloud_usage_reserve', 'cloud_usage_result'):
            ledger.artifact_add(kind, '{}', project_id=1, message_id=1, meta={'synthetic': True})
        evidence = [tuple(saved) for saved in ledger.db.execute('SELECT * FROM artifacts')]
        if boundary == 'owner':
            row['_claim_token'] = 'synthetic-foreign-token'
        elif boundary == 'lease':
            lease += 1
        elif boundary == 'source':
            with ledger.db:
                ledger.db.execute("UPDATE messages SET sender_name='synthetic-new-occurrence' WHERE message_id=1")
        elif boundary == 'expired':
            monkeypatch.setattr(worker.time, 'time', lambda: lease + 1)
        elif boundary == 'expired_after_owner':
            now = [worker.time.time()]
            owns = worker._owns_current_source
            def expires_after_check(*args):
                current = owns(*args)
                assert current
                now[0] = lease + 1
                return current
            monkeypatch.setattr(worker.time, 'time', lambda: now[0])
            monkeypatch.setattr(worker, '_owns_current_source', expires_after_check)
            monkeypatch.setattr(extract_llm_carry, '_owns_current_source', worker._owns_current_source)
            monkeypatch.setattr(extract_llm_context, '_owns_current_source', worker._owns_current_source)
            monkeypatch.setattr(extract_llm_errors, '_owns_current_source', worker._owns_current_source)
            monkeypatch.setattr(extract_llm_runner, '_owns_current_source', worker._owns_current_source)
            monkeypatch.setattr(extract_llm_store, '_owns_current_source', worker._owns_current_source)
        elif boundary == 'missing_binding':
            row.pop('_source_binding')
        before = claim_rows(ledger)
        worker._release(ledger, row, lease)
        assert claim_rows(ledger) == (before if boundary in ('owner', 'lease') else [])
        assert [tuple(saved) for saved in ledger.db.execute('SELECT * FROM artifacts')] == evidence
        assert not ledger.db.in_transaction and '_commit_hold' not in row
    finally:
        ledger.close()


@pytest.mark.parametrize('outcome', ['written', 'held', 'current'])
def test_nonrejected_commit_does_not_keep_a_stale_hold_intent(routed, monkeypatch, outcome):
    ledger, _cfg, _calls, _reserves, _results = routed
    old(ledger, pid=2)
    monkeypatch.setattr(worker, 'llm_extract', lambda *args, **kwargs: {})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', worker.llm_extract)
    def completed(_ledger, row, *args, **kwargs):
        assert '_commit_hold' not in row
        return outcome
    prepare = worker._prepare_jobs
    def stale_intent(*args, **kwargs):
        jobs, skipped, blocked = prepare(*args, **kwargs)
        for row, *_rest in jobs:
            row['_commit_hold'] = True
        return jobs, skipped, blocked
    monkeypatch.setattr(worker, '_prepare_jobs', stale_intent)
    monkeypatch.setattr(extract_llm_runner, '_prepare_jobs', worker._prepare_jobs)
    monkeypatch.setattr(worker, '_commit_extraction_atomic', completed)
    monkeypatch.setattr(extract_llm_runner, '_commit_extraction_atomic', worker._commit_extraction_atomic)
    result = worker.run_pending(ledger, limit=1, budget_s=180)
    assert result['deferred'] == 0 and claim_rows(ledger) == []


def _refuse_medication_input(monkeypatch, refuse):
    """Make the medication-reference build refuse each row ``refuse(row)``
    selects as it refuses a body that is not text (the input-stable refusal);
    return the message ids whose build the real preparation reached.

    This covers the hold MECHANISM only: no stored row reaches that refusal
    through run_pending, because a non-text (BLOB) body has no source binding
    and is set aside before the build (see the unbindable-head test)."""
    import extract_llm_prepare
    import extraction_medications
    pending = extract_llm_prepare._pending_context_frame
    build = extraction_medications.build
    current, reached = [None], []

    def note_row(db, row, **kwargs):
        # Preparation reads each row's pending frame right before its build.
        current[0] = row
        return pending(db, row, **kwargs)

    def refusing_build(*args, **kwargs):
        reached.append(current[0]['message_id'])
        if refuse(current[0]):
            raise ValueError('medication_reference_input_invalid')
        return build(*args, **kwargs)

    monkeypatch.setattr(extract_llm_prepare, '_pending_context_frame', note_row)
    monkeypatch.setattr(extraction_medications, 'build', refusing_build)
    return reached


def test_input_stable_prepare_rejection_holds_head_and_yields_tail(routed, monkeypatch):
    """#416 hold mechanism (stubbed refusal, not a reachable stored state): an
    input-stable prepare rejection must not re-head the queue."""
    ledger, _cfg, calls, _reserves, _results = routed
    old(ledger, mid=1, pid=2)
    old(ledger, mid=2, pid=2)
    old(ledger, mid=3, pid=2)
    prepare_calls = _refuse_medication_input(monkeypatch, lambda row: row['message_id'] in (2, 3))
    monkeypatch.setattr(worker, '_probe_format', lambda **kwargs: 'plain')
    monkeypatch.setattr(extract_llm_runner, '_probe_format', worker._probe_format)
    monkeypatch.setattr(worker, '_llm_up', lambda **kwargs: True)
    monkeypatch.setattr(extract_llm_runner, '_llm_up', worker._llm_up)

    def local_chat(prompt, **kwargs):
        return {'status': 200, 'finish_reason': 'stop', 'text': json.dumps({'symptoms': []}, ensure_ascii=False)}

    monkeypatch.setattr(worker.local_llm, 'chat', local_chat)
    monkeypatch.setattr(worker.local_llm, 'admitted_chat', lambda _client, prompt, **kwargs: local_chat(prompt, **kwargs))
    first = worker.run_pending(ledger, limit=1, budget_s=180)
    assert first['failed'] == 0 and first['done'] == 1 and first['deferred'] == 2
    assert first['defer_reasons'] == {'prepare_context_medication_input_invalid': 2}
    heads = sorted(mid for mid in prepare_calls if mid in (2, 3))
    assert heads == [2, 3]
    waiting = claim_rows(ledger)
    assert len(waiting) == 2 and {row['message_id'] for row in waiting} == {2, 3}
    now = worker.time.time()
    cooldown = extract_llm_runner.REVIVE_COOLDOWN_S
    for row in waiting:
        assert now + cooldown - 120 < row['next_try'] <= now + cooldown + 5
    # While the heads wait out their bounded hold they are not re-selected,
    # so re-preparation never re-runs for them.
    second = worker.run_pending(ledger, limit=1, budget_s=180)
    assert second['done'] == second['deferred'] == second['failed'] == 0
    assert sorted(mid for mid in prepare_calls if mid in (2, 3)) == [2, 3]
    assert claim_rows(ledger) == waiting
    # A changed input is re-selected without waiting out the hold.
    with ledger.db:
        ledger.db.execute("UPDATE messages SET content_hash=printf('%064x', message_id + 99) WHERE message_id=2")
    third = worker.run_pending(ledger, limit=1, budget_s=180)
    assert sorted(mid for mid in prepare_calls if mid in (2, 3)) == [2, 2, 3]
    assert third['deferred'] == 1

@pytest.mark.parametrize('outcome', ['validation_failed', 'send_blocked'])
def test_cloud_fallback_row_completes_in_local_lane(routed, monkeypatch, outcome):
    """#416: a row whose cloud attempt fails with a known outcome falls back
    and must complete in the local lane instead of returning to deferral.
    A send the budget policy blocks before any request (no partial chunks)
    is such an outcome: nothing was sent, so the row switches to local."""
    led, _, calls, *_ = routed
    old(led)
    local, raised = [], []
    if outcome == 'send_blocked':
        import cloud_policy
        # The send policy is the outermost boundary: its definitive pre-send
        # stop makes the real provider raise cloud_send_blocked before any
        # transport call (and before any chunk exists).
        monkeypatch.setattr(cloud_policy, 'request_send_block_reason',
                            lambda *args, **kwargs: 'monthly_cap')

    def infer(_body, **kwargs):
        provider = kwargs.get('provider')
        if provider is not None:
            try:
                provider('synthetic complete request', deadline=kwargs['deadline'], max_tokens=100)
            except cloud_inference.CloudFallback as error:
                raised.append(str(error))
                raise
            raise cloud_inference.CloudFallback('cloud_validation_failed')
        local.append(True)
        return {}

    monkeypatch.setattr(worker, 'llm_extract', infer)
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', worker.llm_extract)
    from test_cloud_response_recovery import legacy_cloud_routes
    with legacy_cloud_routes():
        report = worker.run_pending(led, budget_s=180)
    # Without the local switch for this outcome the row defers: done=0, deferred=1.
    assert report['done'] == 1 and report['deferred'] == report['failed'] == 0
    assert len(calls) == (0 if outcome == 'send_blocked' else 1) and len(local) == 1
    # The cloud path was really taken and the provider itself blocked the send.
    assert raised == (['cloud_send_blocked'] if outcome == 'send_blocked' else [])
    assert not claim_rows(led)


def test_send_blocked_fallback_defers_without_input_stable_hold(routed, monkeypatch):
    """#416 reproduction: a cloud_send_blocked with partial paid work defers
    as cloud_fallback instead of switching to local (the paid partial chunks
    must not be discarded). The block is time-varying — budget windows reset
    and circuits close without the input changing — so the row must not wait
    out the input-stable long hold before its next selection."""
    led, _, calls, *_ = routed
    old(led)
    seen = []

    def infer(_body, **kwargs):
        provider = kwargs.get('provider')
        seen.append(provider is not None)
        if provider is not None:
            # A blocked send never starts: nothing is possibly sent, so the
            # unit is not unresolved; the partial chunks are what keeps the
            # row off the local switch.
            kwargs['chunks_out'][0] = {'synthetic': 'partial-paid-chunk'}
            raise cloud_inference.CloudFallback('cloud_send_blocked')
        return {}

    monkeypatch.setattr(worker, 'llm_extract', infer)
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', worker.llm_extract)
    from test_cloud_response_recovery import legacy_cloud_routes
    with legacy_cloud_routes():
        first = worker.run_pending(led, budget_s=180)
    assert seen and seen[0] is True, f'cloud path never taken: {seen}'
    assert first['deferred'] == 1 and first['done'] == first['failed'] == 0
    assert first['defer_reasons'] == {'cloud_fallback': 1}
    now = worker.time.time()
    cooldown = extract_llm_runner.REVIVE_COOLDOWN_S
    # Time-varying: no input-stable long hold may attach to the row, so a
    # budget reset is not missed by hours. Before the classification fix the
    # row kept a bounded claim with next_try at the long revive interval.
    waiting = claim_rows(led)
    assert all(row['next_try'] < now + cooldown - 120 for row in waiting)
    # The row is retried on the normal cadence instead: the next pass
    # re-selects it immediately and the blocked cloud attempt defers again.
    with legacy_cloud_routes():
        second = worker.run_pending(led, budget_s=180)
    assert second['deferred'] == 1 and second['defer_reasons'] == {'cloud_fallback': 1}
    assert len([row for row in claim_rows(led)
                if row['next_try'] >= now + cooldown - 120]) == 0


def _local_backend(monkeypatch):
    monkeypatch.setattr(worker, '_probe_format', lambda **kwargs: 'plain')
    monkeypatch.setattr(extract_llm_runner, '_probe_format', worker._probe_format)
    monkeypatch.setattr(worker, '_llm_up', lambda **kwargs: True)
    monkeypatch.setattr(extract_llm_runner, '_llm_up', worker._llm_up)

    def local_chat(prompt, **kwargs):
        return {'status': 200, 'finish_reason': 'stop', 'text': json.dumps({'symptoms': []}, ensure_ascii=False)}

    monkeypatch.setattr(worker.local_llm, 'chat', local_chat)
    monkeypatch.setattr(worker.local_llm, 'admitted_chat', lambda _client, prompt, **kwargs: local_chat(prompt, **kwargs))


@pytest.mark.parametrize('change', ['none', 'body', 'sender'])
def test_input_stable_hold_lasts_only_while_the_source_binding_is_unchanged(routed, monkeypatch, change):
    """#416 hold mechanism (stubbed refusal, not a reachable stored state): a
    sender-only change (same body hash) re-selects an input-stable head at
    once and lets it complete, like a body change; an unchanged source keeps
    waiting out the hold."""
    ledger, *_ = routed
    old(ledger, mid=1, pid=2)
    old(ledger, mid=2, pid=2)
    head_bindings = []

    def reject_head(row):
        # The body refusal holds for the first source occurrence only.
        if row['message_id'] != 2:
            return False
        head_bindings.append(row['_source_binding'])
        return row['_source_binding'] == head_bindings[0]

    _refuse_medication_input(monkeypatch, reject_head)
    _local_backend(monkeypatch)
    first = worker.run_pending(ledger, limit=1, budget_s=180)
    assert first['done'] == 1 and first['deferred'] == 1
    assert first['defer_reasons'] == {'prepare_context_medication_input_invalid': 1}
    held, = claim_rows(ledger)
    now = worker.time.time()
    assert held['message_id'] == 2 and held['next_try'] > now + extract_llm_runner.REVIVE_COOLDOWN_S - 120
    # The hold records the claim-time source binding it is valid for.
    assert json.loads(held['payload'])['binding'] == head_bindings[0]
    if change == 'body':
        ledger.save_messages([_message(2, '完全合成の記録。訂正済み。', project_id=2)])
    elif change == 'sender':
        ledger.save_messages([replace(_message(2, '完全合成の記録。', project_id=2), sender_name='合成の別の投稿者')])
        assert ledger.db.execute('SELECT content_hash FROM messages WHERE message_id=2').fetchone()[0] \
            == json.loads(held['payload'])['hash']
    second = worker.run_pending(ledger, limit=1, budget_s=180)
    if change == 'none':
        assert len(head_bindings) == 1 and second['done'] == second['deferred'] == 0
        assert claim_rows(ledger) == [held]
    else:
        # Before the binding the sender change kept the long hold: done=0.
        assert len(head_bindings) == 2 and head_bindings[1] != head_bindings[0]
        assert second['done'] == 1 and second['deferred'] == second['failed'] == 0
        assert claim_rows(ledger) == []


@pytest.mark.parametrize('changed', [False, True])
@pytest.mark.parametrize('kind', ['live', 'held', 'bound', 'held_bound'])
def test_only_an_input_bound_wait_yields_to_a_changed_source(tmp_path, kind, changed):
    """#416: a changed sender under the same body hash replaces only a wait
    bound to the source binding; a live lease and an unbound hold (such as a
    paid-unknown unit's) keep their owner CAS."""
    ledger = _ledger(tmp_path)
    try:
        ledger.save_messages([_message(body='完全合成の対象本文')])
        row = dict(ledger.db.execute('SELECT * FROM messages WHERE message_id=1').fetchone())
        lease = worker._claim(ledger, row, 3600, input_bound=kind == 'bound')
        assert lease is not None
        if kind in ('held', 'held_bound'):
            row['_commit_hold'] = extract_llm_runner.REVIVE_COOLDOWN_S
            row['_hold_input_bound'] = kind == 'held_bound'
            worker._release(ledger, row, lease)
        before, = claim_rows(ledger)
        assert ('binding' in json.loads(before['payload'])) == (kind in ('bound', 'held_bound'))
        if changed:
            with ledger.db:
                ledger.db.execute('UPDATE messages SET sender_id=sender_id + 1 WHERE message_id=1')
        again = dict(ledger.db.execute('SELECT * FROM messages WHERE message_id=1').fetchone())
        replaced = worker._claim(ledger, again) is not None
        assert replaced == (changed and kind in ('bound', 'held_bound'))
        if not replaced:
            assert claim_rows(ledger) == [before]
    finally:
        ledger.close()


def test_unencodable_source_value_never_aborts_the_selection(routed):
    """#416: a source value the binding digest cannot encode (an infinite
    timestamp) under a source-bound hold yields no binding for that row
    instead of failing the whole selection statement for every row."""
    import inference_dependency_loss
    ledger, *_ = routed
    old(ledger, mid=1, pid=2)
    old(ledger, mid=2, pid=2)
    row = dict(ledger.db.execute('SELECT * FROM messages WHERE message_id=1').fetchone())
    assert worker._claim(ledger, row, 3600, input_bound=True) is not None
    assert 'binding' in json.loads(claim_rows(ledger)[0]['payload'])
    with ledger.db:
        ledger.db.execute('UPDATE messages SET posted_at_ts=9e999 WHERE message_id=1')
    inference_dependency_loss.register_source_binding_sql(ledger.db)
    # Before the guard both statements raised "user-defined function raised exception".
    assert ledger.db.execute(f'SELECT {inference_dependency_loss.SOURCE_BINDING_SQL} FROM messages m '
                             'WHERE m.message_id=1').fetchone()[0] is None
    rows, _fresh = worker._select_pending(ledger, 5, None, None, False)
    assert 2 in {selected['message_id'] for selected in rows}


@pytest.mark.parametrize('column,unencodable', [('body_text', "x'7861'"), ('posted_at_ts', '9e999')])
def test_an_unbindable_head_is_set_aside_and_the_next_row_runs_in_the_same_pass(
        routed, monkeypatch, column, unencodable):
    """#416 review: a head row whose stored body is a BLOB (or whose posted
    time is infinite) has no source binding. Only that row is set aside: no
    binding is made up, no claim is written, nothing is sent or billed, and
    the refill runs the row behind it in the same pass. Each later pass
    selects it again; once its value is readable again it completes."""
    ledger, _cfg, calls, *_ = routed
    old(ledger, mid=1, pid=2)
    old(ledger, mid=2, pid=2)
    _local_backend(monkeypatch)
    body, = ledger.db.execute(f'SELECT {column} FROM messages WHERE message_id=2').fetchone()
    with ledger.db:
        ledger.db.execute(f'UPDATE messages SET {column}={unencodable} WHERE message_id=2')
    head = [tuple(row) for row in ledger.db.execute(
        'SELECT * FROM artifacts WHERE message_id=2 ORDER BY artifact_id')]
    # Before the fix this pass raised TypeError from the head's binding digest.
    first = worker.run_pending(ledger, allow_cloud=False, limit=1, budget_s=180)
    assert first['selected'] == 2 and first['done'] == 1 and first['failed'] == 0
    assert first['deferred'] == 1 and first['defer_reasons'] == {'prepare_source_unbindable': 1}
    assert claim_rows(ledger) == []
    second = worker.run_pending(ledger, allow_cloud=False, limit=1, budget_s=180)
    assert second['selected'] == 1 and second['done'] == second['failed'] == 0
    assert second['defer_reasons'] == {'prepare_source_unbindable': 1} and claim_rows(ledger) == []
    # No attempt, error, receipt or checkpoint was recorded for the set-aside row.
    assert [tuple(row) for row in ledger.db.execute(
        'SELECT * FROM artifacts WHERE message_id=2 ORDER BY artifact_id')] == head
    assert not calls and not ledger.db.execute(
        "SELECT 1 FROM artifacts WHERE kind LIKE 'cloud_usage_%'").fetchone()
    with ledger.db:
        ledger.db.execute(f'UPDATE messages SET {column}=? WHERE message_id=2', (body,))
    third = worker.run_pending(ledger, allow_cloud=False, limit=1, budget_s=180)
    assert third['done'] == 1 and third['deferred'] == third['failed'] == 0


def test_an_unbindable_stale_result_is_kept_and_the_pass_still_runs(routed, monkeypatch):
    """#416 review: the stale-result reconciliation at the start of each pass
    reads the source binding of a row whose current-generation result has an
    old hash. A BLOB body has none: that result is kept (no deletion, no loss
    record), the reconciliation finishes its page, and the same pass still
    runs the row behind it."""
    import extract_llm_selection
    from inference_version import CURRENT_VERSION, VERSION_KEY
    ledger, _cfg, calls, *_ = routed
    old(ledger, mid=1, pid=2)
    old(ledger, mid=2, pid=2)
    _local_backend(monkeypatch)
    stale = ledger.artifact_add(worker.KIND, '{}', project_id=2, message_id=2,
                                meta={VERSION_KEY: CURRENT_VERSION, 'hash': 'synthetic-stale-hash'})
    with ledger.db:
        ledger.db.execute("UPDATE messages SET body_text=x'7861' WHERE message_id=2")
    monkeypatch.setattr(extract_llm_selection, '_stale_gc_at', 0)
    # Before the fix this pass raised TypeError from the reconciliation's binding read.
    report = worker.run_pending(ledger, allow_cloud=False, limit=1, budget_s=180)
    assert 'gc_error' not in report and extract_llm_selection._stale_gc_at > 0
    assert report['done'] == 1 and report['failed'] == 0
    assert ledger.db.execute('SELECT 1 FROM artifacts WHERE artifact_id=?', (stale,)).fetchone()
    assert not ledger.db.execute("SELECT 1 FROM artifacts WHERE kind='inference_dependency_loss'").fetchone()
    assert claim_rows(ledger) == [] and not calls


def _frames(ledger, mid):
    import extraction_context
    return [dict(row) for row in ledger.db.execute(
        'SELECT * FROM artifacts WHERE kind=? AND message_id=? ORDER BY artifact_id',
        (extraction_context.KIND, mid))]


@pytest.mark.parametrize('damage', ['reference', 'unreadable'])
def test_every_stored_frame_refusal_keeps_the_short_hold(routed, monkeypatch, damage):
    """#416 review: a stored frame refused against this attempt's model and
    settings (an invalid reference in the attempt's own, digest-intact frame)
    and a record that is no frame at all both keep the short prepare hold
    without a source binding, so the row is retried after about a minute. The
    pass after the resolving model changed prepares a fresh frame for the
    invalid reference; the lone unreadable record is refused again on the same
    short cadence. Neither damaged record is ever adopted or rewritten."""
    import extraction_context
    ledger, cfg, *_ = routed
    old(ledger, mid=1, pid=2)
    old(ledger, mid=2, pid=2)
    _local_backend(monkeypatch)
    # The real preparation writes the frame of the attempt the runner resolves.
    rows = [row for row in worker._select_pending(ledger, 5, None, None, False)[0] if row['message_id'] == 2]
    jobs, _skipped, blocked = worker._prepare_jobs(ledger, rows, worker._resolved_llm(), False,
                                                   load_checkpoints=False)
    assert blocked == 0 and len(jobs) == 1
    written, = _frames(ledger, 2)
    doc = json.loads(written['content'])
    if damage == 'reference':
        doc['refs'] = {'S1': {'unverified': True}}
        doc['digest'] = extraction_context._digest(extraction_context._frame_payload(doc))
        content = json.dumps(doc)
    else:
        content = 'synthetic unreadable record'
    with ledger.db:
        ledger.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?', (content, written['artifact_id']))
    if damage == 'reference':
        # Still an intact frame of this attempt: only its reference is invalid.
        assert extraction_context.load(ledger.db, written['artifact_id'], dict(rows[0])) is not None
    damaged, = _frames(ledger, 2)
    first = worker.run_pending(ledger, limit=5, budget_s=180)
    reason = ('prepare_context_prepare_snapshot_invalid' if damage == 'reference'
              else 'prepare_context_prepare_snapshot_unreadable')
    assert first['failed'] == 0 and first['defer_reasons'] == {reason: 1}
    held, = claim_rows(ledger)
    now = worker.time.time()
    assert held['message_id'] == 2
    # Before the narrowed list this refusal waited the six-hour source-bound hold.
    assert held['next_try'] <= now + worker._PREPARE_HOLD_S
    assert 'binding' not in json.loads(held['payload'])
    # Only the resolving model changes (its configuration is the boundary);
    # body, sender and version stay, and the short hold has passed.
    cfg['local_llm'] = {'model': 'synthetic-other-model'}
    real_time = worker.time.time
    monkeypatch.setattr(worker.time, 'time', lambda: real_time() + worker._PREPARE_HOLD_S + 5)
    second = worker.run_pending(ledger, limit=5, budget_s=180)
    assert second['failed'] == 0
    frames_after = _frames(ledger, 2)
    assert frames_after[0] == damaged
    if damage == 'reference':
        assert second['deferred'] == 0 and claim_rows(ledger) == [] and second['done'] >= 1
        assert [frame['model'] for frame in frames_after[1:]] == ['synthetic-other-model']
    else:
        # The only stored record is read by every model: refused again, short.
        assert second['deferred'] == 1 and second['defer_reasons'] == {reason: 1}
        assert frames_after == [damaged]
        again, = claim_rows(ledger)
        assert again['next_try'] <= worker.time.time() + worker._PREPARE_HOLD_S
        assert 'binding' not in json.loads(again['payload'])


def test_an_unreadable_record_refusal_depends_on_the_attempt_and_is_retried_short(routed, monkeypatch):
    """#416 review reproduction: one post and one source binding hold an older
    frame of model A and a newer healthy frame of model B; then only A's record
    is damaged (its content becomes []). A's attempt passes B's frame (not its
    own) and reaches the damaged record: context_snapshot_unreadable. B's
    attempt reuses its own newer frame before reading A's record. The verdict
    depends on the attempt, so the refusal keeps the short prepare hold without
    a source binding, and the pass under B completes the row with B's frame
    reused byte for byte; A's damaged record is never adopted or rewritten."""
    ledger, cfg, *_ = routed
    old(ledger, mid=2, pid=2)
    _local_backend(monkeypatch)

    def write_frame(model):
        # The real preparation writes the frame of the attempt under ``model``.
        cfg['local_llm'] = {'model': model}
        rows, _fresh = worker._select_pending(ledger, 5, None, None, False)
        jobs, _skipped, blocked = worker._prepare_jobs(
            ledger, [row for row in rows if row['message_id'] == 2], worker._resolved_llm(), False,
            load_checkpoints=False)
        assert blocked == 0 and len(jobs) == 1

    write_frame('synthetic-model-a')
    write_frame('synthetic-model-b')
    frame_a, frame_b = _frames(ledger, 2)
    assert (frame_a['model'], frame_b['model']) == ('synthetic-model-a', 'synthetic-model-b')
    with ledger.db:
        ledger.db.execute("UPDATE artifacts SET content='[]' WHERE artifact_id=?", (frame_a['artifact_id'],))
    damaged_a, _ = _frames(ledger, 2)

    cfg['local_llm'] = {'model': 'synthetic-model-a'}
    first = worker.run_pending(ledger, limit=5, budget_s=180)
    assert first['failed'] == first['done'] == 0
    assert first['defer_reasons'] == {'prepare_context_prepare_snapshot_unreadable': 1}
    held, = claim_rows(ledger)
    now = worker.time.time()
    # With the unreadable record in the long-hold list this claim waited six
    # hours bound to the source binding, and the pass under B below selected
    # nothing (done stayed 0) although B's frame was healthy.
    assert held['message_id'] == 2 and held['next_try'] <= now + worker._PREPARE_HOLD_S
    assert 'binding' not in json.loads(held['payload'])
    assert _frames(ledger, 2) == [damaged_a, frame_b]

    cfg['local_llm'] = {'model': 'synthetic-model-b'}
    real_time = worker.time.time
    monkeypatch.setattr(worker.time, 'time', lambda: real_time() + worker._PREPARE_HOLD_S + 5)
    second = worker.run_pending(ledger, limit=5, budget_s=180)
    assert second['failed'] == second['deferred'] == 0 and second['done'] == 1
    assert claim_rows(ledger) == []
    # B's healthy frame served the row as is; no new frame, A's record unchanged.
    assert _frames(ledger, 2) == [damaged_a, frame_b]


def test_a_body_turned_blob_after_preparation_is_not_claimed_and_the_next_row_runs(routed, monkeypatch):
    """#416 review, local control: the head's body turns into a BLOB (hash
    unchanged) after the real preparation and before its claim. The claim's
    common write guard treats it as not current, so nothing is claimed,
    recorded or sent for it and the next prepared row runs in the same pass."""
    ledger, _cfg, calls, *_ = routed
    old(ledger, mid=1, pid=2)
    old(ledger, mid=2, pid=2)
    _local_backend(monkeypatch)
    prepare, turned = extract_llm_runner._prepare_jobs, []

    def then_blob(led, rows, *args, **kwargs):
        prepared = prepare(led, rows, *args, **kwargs)
        if len(prepared[0]) == 2 and not turned:
            turned.append(prepared[0][0][0]['message_id'])
            with led.db:
                led.db.execute('UPDATE messages SET body_text=CAST(body_text AS BLOB) WHERE message_id=?',
                               (turned[0],))
        return prepared
    monkeypatch.setattr(extract_llm_runner, '_prepare_jobs', then_blob)
    # Before the fix this pass raised UnbindableSource from the head's claim.
    report = worker.run_pending(ledger, allow_cloud=False, limit=2, budget_s=180)
    assert turned and report['done'] == 1 and report['failed'] == 0
    assert claim_rows(ledger) == [] and not calls
    assert not ledger.db.execute(
        "SELECT 1 FROM artifacts WHERE message_id=? AND kind=? AND json_extract(meta,'$.extract_version')=?",
        (turned[0], worker.KIND, worker.EXTRACT_VERSION)).fetchone()


def test_a_thread_member_with_a_blob_body_is_left_out_of_the_reply_context(routed, monkeypatch):
    """#416: a thread root whose stored body is a BLOB is set aside as its own
    row, and the reply's reference context leaves it out like an empty body,
    so the reply is still extracted in the same pass."""
    ledger, _cfg, calls, *_ = routed
    old(ledger, mid=1, pid=2)
    old(ledger, mid=2, pid=2)
    _local_backend(monkeypatch)
    with ledger.db:
        ledger.db.execute('UPDATE messages SET parent_id=1 WHERE message_id=2')
        ledger.db.execute("UPDATE messages SET body_text=x'7861' WHERE message_id=1")
    # Before the fix the reply's context raised TypeError on the bytes body.
    report = worker.run_pending(ledger, allow_cloud=False, limit=2, budget_s=180)
    assert report['done'] == 1 and report['failed'] == 0
    assert report['defer_reasons'] == {'prepare_source_unbindable': 1}
    assert claim_rows(ledger) == [] and not calls

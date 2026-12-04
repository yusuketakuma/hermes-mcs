"""Scheduling of semantic holds no retry can lift: an ended cloud request whose
member the local lanes cannot take is parked, the cloud-only lane's hand-over
yields its slot, off refusals and deterministic empty-repair verdicts wait,
and an idle cloud selection is not rebuilt on every pass.

Synthetic fixtures and temp DB only; the provider's HTTP boundary or the
transport is stubbed and never reached for the held members."""
import time

import pytest

import semantic_drain
import semantic_drain_accounting
import semantic_due_selection
import semantic_job_processor
import semantic_runtime as runtime
import semantic_transport as transport
from semantic_cloud_testkit import cloud as cloud, direct as direct, snapshot as snapshot
from semantic_testkit import _cfg, _ledger, _llm, _message, _patient
from test_cloud_response_recovery import legacy_cloud_routes
from test_free_defer_backoff import (_HELD, _TAIL, _cloud_drain, _cloud_lane, _job, _job_id,
                                     _processor, _row, _run, jobs_db as jobs_db)
from test_semantic_cloud import _member_targets
from test_semantic_cloud_selection_scan import _PAGE_SQL, _clock, _seed, _select
from test_semantic_cloud_supersede import STALE_AGE, _dispositions, _member_reservation


def _chat(led, cfg, job, prompt, local_fallback, prefix_refused):
    with transport.inference_targets('synthetic-gen'):
        with transport.backlog_inference(led, cfg, job, time.monotonic() + 120, lambda: True, direct,
                                         local_fallback=local_fallback,
                                         fallback_current=lambda mid: not prefix_refused) as chat:
            transport.set_inference_target(2)
            return chat(prompt)


@pytest.mark.parametrize('prefix_refused', [False, True])
def test_cloud_only_hand_over_is_unsent_and_parks_only_when_local_is_refused(cloud, prefix_refused):
    """S3/S4: the worker's hand-over of an ended request proves nothing left.
    It is parked only when the member's cloud prefix refuses the local lanes
    too; otherwise a local lane can take it. Before the fix the refusal had
    no marks, so the worker kept its only slot and retried every minute."""
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    _member_reservation(led, cfg, job, 'synthetic member prompt', age=STALE_AGE)
    with legacy_cloud_routes(), pytest.raises(runtime.LLMNotSent, match='cloud_superseded_local') as refused:
        _chat(led, cfg, job, 'synthetic member prompt', None, prefix_refused)
    assert refused.value.unsent is True and refused.value.worker_wait is False
    assert refused.value.parked is prefix_refused
    assert [row['supersede_reason'] for row in _dispositions(led)] == ['result_missing_stale']
    assert not calls


def test_local_refusal_after_an_ended_request_parks_instead_of_waiting_for_the_worker(cloud):
    """S4: a local lane that itself proved the member's request ended, and whose
    local path the cloud prefix refuses, cannot be helped by the worker either.
    Before the fix it named the worker (worker_wait) and the worker's 60 s
    defer then cleared the hour."""
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    _member_reservation(led, cfg, job, 'synthetic member prompt', age=STALE_AGE)
    local = []
    with pytest.raises(runtime.LLMNotSent, match='cloud_fallback_unavailable') as refused:
        _chat(led, cfg, job, 'synthetic member prompt', lambda p, timeout=None: local.append(p), True)
    assert refused.value.unsent is True and refused.value.parked is True
    assert refused.value.worker_wait is False
    assert not local and not calls


@pytest.mark.parametrize('cloud_only', [False, True])
def test_ended_request_on_a_member_still_owned_is_parked(cloud, cloud_only):
    """S2: the ended request is refused on every retry while another request of
    the same member still owns it, in both lanes. Before the fix it carried no
    settled mark and retried every minute forever."""
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    _member_reservation(led, cfg, job, 'synthetic member prompt', age=STALE_AGE)
    _member_reservation(led, cfg, job, 'synthetic other member prompt')
    local = []
    fallback = None if cloud_only else (lambda p, timeout=None: local.append(p))
    with legacy_cloud_routes(), pytest.raises(runtime.LLMNotSent, match='cloud_unit_unresolved') as refused:
        _chat(led, cfg, job, 'synthetic member prompt', fallback, False)
    assert refused.value.parked is True and refused.value.settled_repeat is False
    assert not local and not calls


def test_young_request_is_not_parked(cloud):
    """Control: a request not proven ended keeps the minute retry."""
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    _member_reservation(led, cfg, job, 'synthetic member prompt')
    with legacy_cloud_routes(), pytest.raises(runtime.LLMNotSent, match='cloud_unit_unresolved') as refused:
        _chat(led, cfg, job, 'synthetic member prompt', None, True)
    assert refused.value.parked is False and refused.value.settled_repeat is False
    assert not _dispositions(led) and not calls


def test_cloud_only_lane_passes_the_local_path_check(monkeypatch, jobs_db):
    """The worker reads the same local-path check, never a local model."""
    jobs_db.save_messages([_message(100)], project_id=1)
    jobs_db.semantic_seed(1, [100], {"source": "synthetic"})
    job = jobs_db.db.execute("SELECT * FROM fetch_jobs WHERE kind='semantic'").fetchone()
    seen = {}

    class _Stop(Exception):
        pass

    def backlog_inference(*args, **kwargs):
        seen.update(kwargs)
        raise _Stop

    monkeypatch.setattr(transport, 'backlog_inference', backlog_inference)
    scfg = semantic_drain.runtime_config(_cfg("shadow"))[0]
    with pytest.raises(_Stop):
        semantic_job_processor._process_job(
            jobs_db, scfg, job, None, lambda *a, **k: pytest.fail('no local model'),
            time.monotonic() + 60, lane='backlog', diagnostics=semantic_drain._job_diagnostics(),
            cloud_transport=lambda call, *a, **k: call(*a, **k), cloud_only=True)
    assert seen['local_fallback'] is None and callable(seen['fallback_current'])


@pytest.mark.parametrize('stage, marks, wait, reason', [
    # S3: the hand-over yields the slot and keeps the minute, so a local lane takes it next
    ('cloud_superseded_local', {'unsent': True}, 60, None),
    # S1 exit A: both lanes declined it, so it waits the hour under its own reason
    ('cloud_superseded_local', {'unsent': True, 'parked': True},
     semantic_drain.NOT_SENT_BACKOFF_S, transport.HANDOVER_REFUSED_REASON),
    (transport.LOCAL_REFUSED_STAGE, {'unsent': True, 'parked': True},
     semantic_drain.NOT_SENT_BACKOFF_S, transport.HANDOVER_REFUSED_REASON),
    # S2: an ended request of a member still owned
    ('cloud_unit_unresolved', {'parked': True},
     semantic_drain.NOT_SENT_BACKOFF_S, transport.HANDOVER_REFUSED_REASON),
    # the stage name alone proves nothing
    ('cloud_superseded_local', {}, 60, None),
])
def test_handover_holds_yield_and_park(tmp_path, monkeypatch, stage, marks, wait, reason):
    """Through the real run_due and _process_job with the cloud context
    replaced. Before the fix cloud_superseded_local kept the worker's only
    slot (served == [head]) and every one of these retried after 60 s."""
    def answer(root, prompt):
        if root == _TAIL:
            return _llm(prompt)
        error = runtime.LLMNotSent(stage)
        for name, value in marks.items():
            setattr(error, name, value)
        raise error

    db = _ledger(tmp_path)
    _patient(db)
    try:
        db.save_messages([_message(_HELD[0])], project_id=1)
        db.semantic_seed(1, [_HELD[0]], {"source": "synthetic"})
        held = _job_id(db, _HELD[0])
        served = _cloud_lane(monkeypatch, answer)
        _cloud_drain(db, 1)    # the head saves what precedes its refused call
        db.save_messages([_message(_TAIL)], project_id=1)
        db.semantic_seed(1, [_TAIL], {"source": "synthetic"})
        tail = _job_id(db, _TAIL)
        with db.db:
            db.db.execute("UPDATE fetch_jobs SET next_try=0 WHERE kind='semantic'")
        del served[:]
        out = _cloud_drain(db, 1)
        row = _row(db, held)
        assert row['state'] == 'pending' and row['attempts'] == 0
        assert row['next_try'] == row['updated_at'] + wait and row['reason_code'] == reason
        if not marks.get('unsent') and stage != 'cloud_unit_unresolved':
            assert served == [_HELD[0]] and out['done'] == 0
            return
        assert served == [_HELD[0], _TAIL]
        assert out['done'] == 1 and _row(db, tail)['state'] == 'done'
    finally:
        db.close()


def test_worker_wait_outranks_a_parked_member(jobs_db, monkeypatch):
    """A job with one member the worker can still send keeps the worker's reason."""
    held = _job(jobs_db, 100)
    _processor(monkeypatch, code='cloud_unit_unresolved', extra={
        'unsent_settled': True, 'unsent_worker_wait': True, 'unsent_parked': True})
    _run(jobs_db)
    row = _row(jobs_db, held)
    assert row['next_try'] == row['updated_at'] + semantic_drain.NOT_SENT_BACKOFF_S
    assert row['reason_code'] == transport.WORKER_WAIT_REASON


@pytest.mark.parametrize('code', semantic_drain_accounting._EMPTY_REPAIR_HOLD_CODES)
def test_deterministic_empty_repair_holds_yield_and_wait_an_hour(jobs_db, monkeypatch, code):
    """N3: verdicts over the target's own stored marker and candidate. Before
    the fix every code but candidate_binding kept the slot (served == [100])
    and came back after 60 s."""
    held = _job(jobs_db, 100)
    _job(jobs_db, 999)
    served = _processor(monkeypatch, code=code)
    _run(jobs_db)
    assert served == [100, 999]
    row = _row(jobs_db, held)
    assert row['next_try'] == row['updated_at'] + semantic_drain.NOT_SENT_BACKOFF_S


@pytest.mark.parametrize('code', ['empty_repair_prior_unverified', 'empty_repair_provenance_unverified',
                                  'empty_repair_audit_not_ready', 'empty_repair_validation_unavailable',
                                  'fact_repaired_producer_unverified', 'fact_repaired_contract_changed',
                                  'fact_cached_rebuild_unverified'])
def test_empty_repair_and_fact_reuse_holds_other_writers_can_lift_keep_the_minute(
        jobs_db, monkeypatch, code):
    held = _job(jobs_db, 100)
    _job(jobs_db, 999)
    served = _processor(monkeypatch, code=code)
    _run(jobs_db)
    assert served == [100]
    row = _row(jobs_db, held)
    assert row['next_try'] == row['updated_at'] + 60


def test_permission_refusal_holds_the_job_instead_of_reselecting_it(jobs_db):
    """N1, through the real processor: a patient whose access was revoked
    stops the job at its admission guard. Before the fix the outcome wrote no
    transition, so the unchanged row stayed due and every pass re-ran it."""
    jobs_db.save_messages([_message(100)], project_id=1)
    jobs_db.semantic_seed(1, [100], {"source": "synthetic"})
    held = _job_id(jobs_db, 100)
    with jobs_db.db:
        jobs_db.db.execute("UPDATE patients SET fetch_reason='access_revoked' WHERE project_id=1")
    out = _run(jobs_db)
    assert out['job_metrics'][0]['status'] == 'stale'
    assert out['job_metrics'][0]['retry_reason'] == 'permission_refused'
    row = _row(jobs_db, held)
    assert row['state'] == 'pending' and row['attempts'] == 0 and row['reason_code'] is None
    assert row['next_try'] == row['updated_at'] + semantic_drain_accounting._OFF_HOLD_S


def test_an_off_refusal_never_writes_over_a_generation_that_changed_meanwhile(jobs_db, monkeypatch):
    """The off defer is generation-fenced: when the row was re-seeded while
    the job ran, the refusal leaves the new generation exactly as it is."""
    import json
    held = _job(jobs_db, 100)
    left = {}

    def inner(db, scfg, job, *args, **kwargs):
        payload = json.loads(job['payload'])
        payload['generation'] = 'synthetic-reseeded'
        with db.db:
            db.db.execute("UPDATE fetch_jobs SET payload=?,next_try=?,updated_at=? WHERE job_id=?",
                          (json.dumps(payload, sort_keys=True), 1.0, 2.0, held))
        left['row'] = tuple(_row(db, held))
        raise runtime.RuntimeOff('admission:scope')

    monkeypatch.setattr(semantic_job_processor, '_process_job_inner', inner)
    out = _run(jobs_db)
    assert out['job_metrics'][0]['status'] == 'stale'
    assert tuple(_row(jobs_db, held)) == left['row']


def _walks(sql):
    return sql.startswith(_PAGE_SQL) and 'NOT INDEXED' in sql


def test_idle_cloud_selection_is_kept_and_reads_only_due_rows(cloud, monkeypatch):
    """N2: with nothing eligible the retained progress is not rebuilt on every
    pass (no page walk, no per-job check of rows not yet due), yet a row that
    came due or was left for the worker is selected on the next pass. Before
    the fix the empty progress was dropped, so each idle pass walked every
    job and checked each pending one."""
    led, _, job, calls = cloud
    _seed(led, [2])
    second = _job_id(led, 2)
    snapshot(led)
    later = time.time() + 3600
    with led.db:
        led.db.execute("UPDATE fetch_jobs SET next_try=? WHERE kind='semantic'", (later,))
    _clock(monkeypatch)
    assert _select(led, 10.0) == []
    progress = semantic_due_selection._cloud_selection_progress
    assert progress is not None and progress['scanned'] is not None
    statements = []
    led.db.set_trace_callback(statements.append)
    try:
        assert _select(led, 10.0) == []
        assert not [sql for sql in statements if _walks(sql) or sql.startswith('SELECT j.* FROM')]
        with led.db:
            led.db.execute("UPDATE fetch_jobs SET next_try=0 WHERE job_id=?", (second,))
        assert [row['job_id'] for row in _select(led, 10.0, max_jobs=2)] == [second]
        # the worker finishes it, and another lane leaves the first job for the worker
        with led.db:
            led.db.execute("UPDATE fetch_jobs SET state='done' WHERE job_id=?", (second,))
            led.db.execute("UPDATE fetch_jobs SET reason_code=?, updated_at=? WHERE job_id=?",
                           (transport.WORKER_WAIT_REASON, time.time(), job['job_id']))
        # the accepted candidate is revalidated, and the hand-over is ranked on the same pass
        assert [row['job_id'] for row in _select(led, 10.0, max_jobs=2)] == [job['job_id']]
    finally:
        led.db.set_trace_callback(None)
    assert semantic_due_selection._cloud_selection_progress['binding'] == progress['binding']
    assert not [sql for sql in statements if _walks(sql)]
    assert not calls



def test_idle_cloud_selection_selects_a_worker_wait_hand_over(cloud, monkeypatch):
    """A retained idle selection, with no ranked row or accepted candidate
    left, selects a job another lane left for the worker on the next pass
    even though its next_try is still in the future."""
    led, _, job, calls = cloud
    _seed(led, [2])
    snapshot(led)
    with led.db:
        led.db.execute("UPDATE fetch_jobs SET next_try=? WHERE kind='semantic'", (time.time() + 3600,))
    _clock(monkeypatch)
    assert _select(led, 10.0) == []
    progress = semantic_due_selection._cloud_selection_progress
    assert not progress['rows'] and not progress['pending'] and progress['scanned'] is not None
    with led.db:
        led.db.execute("UPDATE fetch_jobs SET reason_code=? WHERE job_id=?",
                       (transport.WORKER_WAIT_REASON, job['job_id']))
    assert [row['job_id'] for row in _select(led, 10.0)] == [job['job_id']]
    assert semantic_due_selection._cloud_selection_progress is progress
    assert not calls


def test_worker_wait_hand_over_is_selected_while_ranked_rows_remain(cloud, monkeypatch):
    """A job the traversal already dropped as not due, then left for the
    worker by another lane, is selected on the next pass even though ranked
    rows remain. Before the fix only the idle re-read or the TTL rebuild saw
    it, so the hand-over waited for the whole backlog."""
    led, _, job, calls = cloud
    _seed(led, list(range(2, 40)))
    snapshot(led)
    with led.db:
        led.db.execute("UPDATE fetch_jobs SET next_try=? WHERE job_id=?", (time.time() + 3600, job['job_id']))
    _clock(monkeypatch)
    assert job['job_id'] not in [row['job_id'] for row in _select(led, 10.0)]
    progress = semantic_due_selection._cloud_selection_progress
    assert progress['rows'] and progress['scanned'] is None
    with led.db:
        led.db.execute("UPDATE fetch_jobs SET reason_code=?, next_try=?, updated_at=? WHERE job_id=?",
                       (transport.WORKER_WAIT_REASON, time.time() + 3600, time.time(), job['job_id']))
    assert job['job_id'] in [row['job_id'] for row in _select(led, 10.0)]
    assert semantic_due_selection._cloud_selection_progress is progress
    assert not calls

@pytest.mark.parametrize('arrival', [True, False])
def test_a_new_arrival_is_never_parked(jobs_db, monkeypatch, arrival):
    """The realtime lane, which no member hold binds, still serves a new
    arrival every minute, so only other jobs take the parked hour. The slot is
    handed on either way."""
    held = _job(jobs_db, 100, eligible=arrival)
    _job(jobs_db, 999)
    served = _processor(monkeypatch, code='cloud_unit_unresolved',
                        extra={'unsent_settled': True, 'unsent_parked': True})
    _run(jobs_db)
    assert served == [100, 999]
    row = _row(jobs_db, held)
    assert row['state'] == 'pending' and row['attempts'] == 0
    if arrival:
        assert row['next_try'] == row['updated_at'] + 60 and row['reason_code'] is None
    else:
        assert row['next_try'] == row['updated_at'] + semantic_drain.NOT_SENT_BACKOFF_S
        assert row['reason_code'] == transport.HANDOVER_REFUSED_REASON


@pytest.mark.parametrize('suffix, held', [(':jev_review', False), (':jev_unverified', True),
                                          (':scope', True), ('', True)])
def test_only_lasting_off_refusals_wait(jobs_db, monkeypatch, suffix, held):
    """A review withdrawn mid-job is run with Jev skipped on the next pass, so
    it keeps the row due; an unverifiable Jev skip waits like the drain's own
    jev_skip_unverified check, and scope or off like its own checks."""
    job_id = _job(jobs_db, 100)
    before = _row(jobs_db, job_id)

    def inner(*args, **kwargs):
        raise runtime.RuntimeOff('admission' + suffix)

    monkeypatch.setattr(semantic_job_processor, '_process_job_inner', inner)
    out = _run(jobs_db)
    assert out['job_metrics'][0]['status'] == 'stale'
    row = _row(jobs_db, job_id)
    assert row['attempts'] == 0 and row['state'] == 'pending'
    if held:
        assert row['next_try'] == row['updated_at'] + semantic_drain_accounting._OFF_HOLD_S
    else:
        assert tuple(row) == tuple(before)


def test_idle_re_read_keeps_reprocess_rows_after_other_work(cloud, monkeypatch):
    """The idle re-read ranks rows like the full walk: a notification-free
    reprocess row comes after an ordinary one even with the lower job id."""
    import json
    led, _, job, calls = cloud
    _seed(led, [2])
    ordinary = _job_id(led, 2)
    payload = json.loads(job['payload'])
    payload.pop('eligible', None)
    payload.update(reprocess_only=True, notification_free=True)
    with led.db:
        led.db.execute("UPDATE fetch_jobs SET payload=? WHERE job_id=?",
                       (json.dumps(payload), job['job_id']))
    snapshot(led)
    with led.db:
        led.db.execute("UPDATE fetch_jobs SET next_try=? WHERE kind='semantic'", (time.time() + 3600,))
    _clock(monkeypatch)
    assert _select(led, 10.0) == []
    assert job['job_id'] < ordinary
    with led.db:
        led.db.execute("UPDATE fetch_jobs SET next_try=0 WHERE kind='semantic'")
    statements = []
    led.db.set_trace_callback(statements.append)
    try:
        selected = [row['job_id'] for row in _select(led, 10.0, max_jobs=2)]
    finally:
        led.db.set_trace_callback(None)
    assert not [sql for sql in statements if _walks(sql)]    # the idle re-read served it
    assert selected == [ordinary, job['job_id']]
    assert not calls

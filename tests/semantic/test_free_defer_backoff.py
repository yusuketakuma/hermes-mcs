"""A free deterministic semantic hold (no call that may have run a model or
sent a request, no Jev request, no saved stage) waits NOT_SENT_BACKOFF_S and
hands its slot to the next due job, while LLM-availability defers and holds
that ran a model keep the one-minute retry. A pre-send cloud refusal hands
its slot on but waits the hour only when proven a settled repeat.

Synthetic fixtures and temp DB only; the processor or, for the real-path
tests, only the transport boundary is stubbed."""
import json
import sqlite3
import time
from contextlib import contextmanager

import pytest

import anthropic_client
import cloud_policy
import cloud_request_guard
import semantic_drain
import semantic_due_selection
import semantic_job_processor
import semantic_job_summary
import semantic_llm
import semantic_runtime as runtime
from semantic_policy import policy_fingerprint, runtime_config
import semantic_transport
from inference_version import CURRENT_VERSION, VERSION_KEY
from semantic_cloud_testkit import cloud as cloud, rows as rows, snapshot as snapshot
from semantic_testkit import _FakeJev, _cfg, _ledger, _llm, _message, _patient
from test_cloud_response_recovery import legacy_cloud_routes


@pytest.fixture
def jobs_db(tmp_path):
    db = _ledger(tmp_path)
    _patient(db)
    yield db
    db.close()


def _job(db, mid, targets=None, **extra):
    now = time.time() - 10
    payload = {VERSION_KEY: CURRENT_VERSION, "targets": targets or [mid],
               "eligible": True, "generation": f"g{mid}", **extra}
    with db.db:
        return db.db.execute(
            "INSERT INTO fetch_jobs(kind,project_id,message_id,parent_id,"
            "payload,state,attempts,next_try,created_at,updated_at)"
            " VALUES('semantic',1,?,NULL,?,'pending',0,?,?,?)",
            (mid, json.dumps(payload, sort_keys=True), now, now, now)).lastrowid


def _row(db, job_id):
    return db.db.execute("SELECT * FROM fetch_jobs WHERE job_id=?", (job_id,)).fetchone()


def _processor(monkeypatch, *, code='audit_empty_unverified', not_sent=None, model=False,
               held_codes=None, extra=None):
    # Only the processor's result contract is injected; selection, slot
    # accounting and the generation-fenced transitions stay real.
    served = []

    def process(db, scfg, job, jev_client, llm_fn, deadline, **kw):
        served.append(job['message_id'])
        if job['message_id'] == 999:
            assert runtime.transition(db, runtime.JobToken.from_row(job), 'done')
            return 'done'
        semantic_drain._why(kw['diagnostics'], code)
        if model:
            llm_fn('synthetic scheduler control')
        kw['diagnostics']['not_sent'] = not_sent
        kw['diagnostics'].update(extra or {})
        if held_codes is not None:
            targets = runtime.parse_payload(job)['targets']
            kw['diagnostics']['held_target_codes'] = {
                t: held_codes for t in targets}
        return 'deferred'

    monkeypatch.setattr(semantic_drain, '_process_job', process)
    return served


def _run(db, cfg=None, result=None, **kw):
    return semantic_drain.run_due(db, cfg or _cfg("shadow"),
                                  {"errors": []} if result is None else result,
                                  time.monotonic() + 300, jev_client=_FakeJev(),
                                  llm_fn=lambda prompt: '{}', lane='backlog',
                                  max_jobs=1, **kw)


@pytest.mark.parametrize('prioritize', [False, True])
@pytest.mark.parametrize('code', ['audit_empty_unverified', 'empty_repair_candidate_binding'])
def test_free_hold_hands_slot_on_and_waits_an_hour(jobs_db, monkeypatch, prioritize, code):
    held = _job(jobs_db, 100)
    _job(jobs_db, 999)
    served = _processor(monkeypatch, code=code)
    out = _run(jobs_db, prioritize_patients=prioritize)
    # before the change the held head consumed the only slot: served == [100]
    assert served == [100, 999]
    assert out['done'] == 1 and out['deferred'] == 1
    row = _row(jobs_db, held)
    assert row['state'] == 'pending' and row['attempts'] == 0
    # before the change: updated_at + 60
    assert row['next_try'] == row['updated_at'] + semantic_drain.NOT_SENT_BACKOFF_S


@pytest.mark.parametrize('prioritize', [False, True])
def test_free_holds_do_not_use_up_the_scan_window(jobs_db, monkeypatch, prioritize):
    """More due free holds than the window (16 at one job) no longer keep due work out."""
    held = [_job(jobs_db, mid) for mid in range(100, 130)]
    _job(jobs_db, 999)
    served = _processor(monkeypatch)
    out = _run(jobs_db, prioritize_patients=prioritize)
    # before the change the pass stopped after 16 holds: served == list(range(100, 116))
    assert served == [*range(100, 130), 999]
    assert out['done'] == 1 and out['deferred'] == len(held)


def test_free_hold_scan_stays_bounded(jobs_db, monkeypatch):
    for mid in range(100, 180):
        _job(jobs_db, mid)
    _job(jobs_db, 999)
    served = _processor(monkeypatch)
    out = _run(jobs_db)
    bound = semantic_drain._free_hold_scan_bound(16)
    assert served == list(range(100, 100 + bound)) and out['done'] == 0
    # the pass still fits one complete drain-run observation
    assert len(out['job_metrics']) == bound <= 64 and out['observation']['complete'] is True


@pytest.mark.parametrize('kind', ['model_time', 'llm_turn_busy', 'probe_unsent'])
def test_paid_or_llm_unavailable_defer_keeps_minute_and_slot(jobs_db, monkeypatch, kind):
    held = _job(jobs_db, 100)
    _job(jobs_db, 999)
    served = _processor(monkeypatch, model=kind == 'model_time',
                        not_sent=None if kind == 'model_time' else kind)
    out = _run(jobs_db, prioritize_patients=True)
    assert served == [100] and out['done'] == 0 and out['deferred'] == 1
    if kind == 'model_time':
        assert out['job_metrics'][0]['llm_s'] > 0
    row = _row(jobs_db, held)
    assert row['attempts'] == 0
    assert row['next_try'] == row['updated_at'] + 60


def _make_due(db, job_id):
    with db.db:
        db.db.execute("UPDATE fetch_jobs SET next_try=0 WHERE job_id=?", (job_id,))


_BINDING = 'empty_repair_candidate_binding'


def _input_hold(db, job_id):
    return semantic_due_selection._input_holds(db).get(str(job_id))


def _hold_once(db, monkeypatch, code=_BINDING):
    """One backlog pass that records the deterministic input hold of job 100."""
    held = _job(db, 100)
    served = _processor(monkeypatch, code=code, held_codes=code)
    _run(db)
    assert served == [100] and _input_hold(db, held) is not None
    served.clear()
    return held, served


def _sweep(db, cfg=None):
    scfg, _ = runtime_config(cfg or _cfg("shadow"))
    return semantic_due_selection._sweep_input_holds(db, scfg, policy_fingerprint(scfg))


def test_same_input_hold_is_not_served_until_the_digest_changes(jobs_db, monkeypatch):
    held = _job(jobs_db, 100)
    _job(jobs_db, 999)
    served = _processor(monkeypatch, code=_BINDING, held_codes=_BINDING)
    first = _run(jobs_db)
    assert served == [100, 999] and first['deferred'] == 1
    before = _row(jobs_db, held)
    served.clear()
    _make_due(jobs_db, held)
    out = _run(jobs_db)
    assert served == []
    assert out['input_holds'] == {'suppressed': 1, 'released': 0}
    row = _row(jobs_db, held)
    assert row['state'] == 'pending' and row['attempts'] == before['attempts'] == 0
    assert row['next_try'] > time.time() + 3000
    jobs_db.save_messages([_message(100)], project_id=1)
    jobs_db.artifact_add('semantic_candidate', '{}', project_id=1, message_id=100,
                         meta={'stage': 'empty_repair'})
    _make_due(jobs_db, held)
    out = _run(jobs_db)
    assert served == [100]
    assert out['input_holds'] == {'suppressed': 0, 'released': 1}
    assert _row(jobs_db, held)['attempts'] == 0


def test_input_hold_outer_bound_selects_the_unchanged_job_again(jobs_db, monkeypatch):
    held, served = _hold_once(jobs_db, monkeypatch, code='audit_empty_unverified')
    # ten minutes before the bound the re-defer is cut to the time left
    with semantic_due_selection._sched_update(jobs_db) as sched:
        sched['input_holds'][str(held)]['t'] = (
            time.time() - semantic_due_selection.INPUT_HOLD_MAX_S + 600)
    _make_due(jobs_db, held)
    out = _run(jobs_db)
    assert served == [] and out['input_holds'] == {'suppressed': 1, 'released': 0}
    row = _row(jobs_db, held)
    assert row['updated_at'] < row['next_try'] <= row['updated_at'] + 600
    # at the bound the unchanged job is served again
    with semantic_due_selection._sched_update(jobs_db) as sched:
        sched['input_holds'][str(held)]['t'] = time.time() - semantic_due_selection.INPUT_HOLD_MAX_S
    _make_due(jobs_db, held)
    out = _run(jobs_db)
    assert served == [100]
    assert out['input_holds'] == {'suppressed': 0, 'released': 1}
    assert _row(jobs_db, held)['attempts'] == 0


def test_person_retry_of_an_input_hold_is_served_at_the_next_pass(jobs_db, monkeypatch):
    """A person's confirmed retry adds retry_command_id and sets next_try=0
    but keeps the generation. While the hold compared the generation only,
    the next pass re-deferred it for up to six hours with the receipt applied."""
    held, served = _hold_once(jobs_db, monkeypatch)
    payload = json.loads(_row(jobs_db, held)['payload'])
    payload['retry_command_id'] = 'synthetic-command'
    with jobs_db.db:
        jobs_db.db.execute("UPDATE fetch_jobs SET payload=?,next_try=0 WHERE job_id=?",
                           (json.dumps(payload, sort_keys=True), held))
    out = _run(jobs_db)
    assert served == [100]
    assert out['input_holds'] == {'suppressed': 0, 'released': 1}
    assert runtime.parse_payload(_row(jobs_db, held))['generation'] == 'g100'


def test_summary_mode_change_releases_an_input_hold(jobs_db, monkeypatch):
    """The empty-repair verdicts compare the publication mode with
    summary_mode, which neither the policy nor the execution generation names."""
    held, served = _hold_once(jobs_db, monkeypatch)
    _make_due(jobs_db, held)
    out = _run(jobs_db, cfg=_cfg("shadow", summary_mode="assist"))
    assert served == [100]
    assert out['input_holds'] == {'suppressed': 0, 'released': 1}


@pytest.mark.parametrize('case', ['worker_wait', 'parked', 'member_hold'])
def test_input_hold_mixed_with_another_cause_is_not_recorded(jobs_db, monkeypatch, case):
    """``code`` keeps only the first cause. A pass whose other target waits on
    the cloud worker or a parked hand-over, or whose only target met a member
    refusal after the empty verdict, keeps the hourly check with its reason."""
    if case == 'member_hold':
        held = _job(jobs_db, 100)
        extra = {'held_target_codes': {100: 'cloud_target_unverified'}}
        code, reason = 'audit_empty_unverified', None
    else:
        held = _job(jobs_db, 100, targets=[100, 101], eligible=False)
        member = 'cloud_unit_unresolved' if case == 'worker_wait' else 'cloud_superseded_local'
        extra = {'held_target_codes': {100: _BINDING, 101: member}, 'unsent_settled': True,
                 f'unsent_{case}': True}
        code = _BINDING
        reason = (semantic_transport.WORKER_WAIT_REASON if case == 'worker_wait'
                  else semantic_transport.HANDOVER_REFUSED_REASON)
    _processor(monkeypatch, code=code, extra=extra)
    _run(jobs_db)
    row = _row(jobs_db, held)
    assert row['next_try'] == row['updated_at'] + semantic_drain.NOT_SENT_BACKOFF_S
    assert row['reason_code'] == reason
    assert _input_hold(jobs_db, held) is None


@pytest.mark.parametrize('reason', [semantic_transport.WORKER_WAIT_REASON,
                                    semantic_transport.HANDOVER_REFUSED_REASON])
def test_sweep_keeps_the_reason_other_lanes_select_by(jobs_db, monkeypatch, reason):
    """A recorded hold whose row later took a reason (another pass ended it
    waiting on the cloud worker) is left as it is: a re-defer would erase the
    reason the cloud-only worker selects by, for up to six hours."""
    held, _ = _hold_once(jobs_db, monkeypatch)
    token = runtime.JobToken.from_row(_row(jobs_db, held))
    assert runtime.transition(jobs_db, token, 'defer', retry_in=0, reason_code=reason)
    before = tuple(_row(jobs_db, held))
    time.sleep(0.01)
    assert _sweep(jobs_db) == {}
    assert tuple(_row(jobs_db, held)) == before
    assert _row(jobs_db, held)['reason_code'] == reason
    assert _input_hold(jobs_db, held) is None


@pytest.mark.parametrize('failure', ['digest', 'capacity'])
def test_input_hold_record_failure_writes_no_state_and_keeps_the_hour(
        jobs_db, monkeypatch, failure):
    holds = [_job(jobs_db, 100), _job(jobs_db, 101)]
    served = _processor(monkeypatch, code=_BINDING, held_codes=_BINDING)
    if failure == 'digest':
        def broken(*args, **kwargs):
            raise RuntimeError('synthetic')
        monkeypatch.setattr(semantic_drain, '_input_hold_digest', broken)
        note = 'semantic: input_hold_state_unsaved'
    else:
        monkeypatch.setattr(semantic_due_selection, '_INPUT_HOLD_MAX', 0)
        note = 'semantic: input_hold_capacity'
    result = {"errors": []}
    _run(jobs_db, result=result)
    assert served == [100, 101]
    assert result['errors'].count(note) == 1
    assert 'input_holds' not in semantic_due_selection._sched_state(jobs_db)
    for job_id in holds:
        row = _row(jobs_db, job_id)
        assert row['attempts'] == 0
        assert row['next_try'] == row['updated_at'] + semantic_drain.NOT_SENT_BACKOFF_S


def test_input_hold_sweep_failure_rolls_back_every_redefer(jobs_db, monkeypatch):
    holds = [_job(jobs_db, 100), _job(jobs_db, 101)]
    served = _processor(monkeypatch, code=_BINDING, held_codes=_BINDING)
    _run(jobs_db)
    assert served == [100, 101]
    for job_id in holds:
        _make_due(jobs_db, job_id)
    before = [tuple(_row(jobs_db, job_id)) for job_id in holds]
    recorded = semantic_due_selection._input_holds(jobs_db)
    assert set(recorded) == {str(job_id) for job_id in holds}
    real, calls = runtime.transition_tx, []

    def flaky(*args, **kwargs):
        calls.append(args[1].job_id)
        if len(calls) == 2:
            raise sqlite3.OperationalError('synthetic')
        return real(*args, **kwargs)

    monkeypatch.setattr(runtime, 'transition_tx', flaky)
    with pytest.raises(sqlite3.OperationalError):
        _sweep(jobs_db)
    assert sorted(calls) == sorted(holds)
    assert [tuple(_row(jobs_db, job_id)) for job_id in holds] == before
    assert semantic_due_selection._input_holds(jobs_db) == recorded


def test_multi_target_free_hold_hands_slot_on_but_keeps_minute(jobs_db, monkeypatch):
    # A later target may wait on a resource without a diagnostic code.
    held = _job(jobs_db, 100, targets=[100, 101])
    _job(jobs_db, 999)
    served = _processor(monkeypatch)
    _run(jobs_db)
    assert served == [100, 999]
    row = _row(jobs_db, held)
    assert row['next_try'] == row['updated_at'] + 60


@pytest.mark.parametrize('held_codes', ['empty_repair_candidate_binding', 'audit_empty_unverified'])
def test_multi_target_hold_of_every_target_waits_an_hour(jobs_db, monkeypatch, held_codes):
    held = _job(jobs_db, 100, targets=[100, 101])
    _job(jobs_db, 999)
    served = _processor(monkeypatch, code=held_codes, held_codes=held_codes)
    _run(jobs_db)
    assert served == [100, 999]
    row = _row(jobs_db, held)
    assert row['state'] == 'pending' and row['attempts'] == 0
    assert row['next_try'] == row['updated_at'] + semantic_drain.NOT_SENT_BACKOFF_S


def test_multi_target_hold_with_a_non_deterministic_target_keeps_minute(jobs_db, monkeypatch):
    held = _job(jobs_db, 100, targets=[100, 101])
    _processor(monkeypatch, code='empty_repair_candidate_binding',
               held_codes='empty_repair_prior_unverified')
    _run(jobs_db)
    row = _row(jobs_db, held)
    assert row['next_try'] == row['updated_at'] + 60


@pytest.mark.parametrize('code', ['cloud_unit_unresolved', semantic_transport.LOCAL_REFUSED_STAGE])
@pytest.mark.parametrize('worker_wait', [True, False])
def test_a_unit_only_the_worker_may_send_waits_an_hour_here_and_names_the_worker(
        jobs_db, monkeypatch, worker_wait, code):
    """Production shape: a pass that may not send met a member whose paid unit
    needs a new send. No retry of that pass can settle it, so it waits the
    hour and records the reason the worker's selection reads. An owner's send
    wait in a pass that may send keeps the minute and records nothing.

    Without the fix both waited updated_at + 60 with no reason."""
    held = _job(jobs_db, 100)
    _job(jobs_db, 999)
    served = _processor(monkeypatch, code=code, extra={
        'unsent_settled': worker_wait, **({'unsent_worker_wait': True} if worker_wait else {})})
    out = _run(jobs_db)
    assert served == [100, 999] and out['done'] == 1 and out['deferred'] == 1
    row = _row(jobs_db, held)
    assert row['state'] == 'pending' and row['attempts'] == 0
    if worker_wait:
        assert row['next_try'] == row['updated_at'] + semantic_drain.NOT_SENT_BACKOFF_S
        assert row['reason_code'] == semantic_transport.WORKER_WAIT_REASON
        # the next ordinary transition of any process clears the reason
        token = runtime.JobToken.from_row(row)
        assert runtime.transition(jobs_db, token, 'defer', retry_in=60)
        assert _row(jobs_db, held)['reason_code'] is None
    else:
        assert row['next_try'] == row['updated_at'] + 60
        assert row['reason_code'] is None


def test_multi_target_binding_holds_no_longer_starve_reprocess_rows(jobs_db, monkeypatch):
    """Live shape: more deterministic multi-target holds than one backlog
    pass scans (max_jobs=1 inspects 16 rows), with a notification-free
    reprocess row ordered last. Before the fix each hold came back after
    60 s, so every later pass rescanned the same holds and the reprocess
    row never ran; then the first pass still stopped after 16 holds. The
    holds now hand back their scan room, so the same pass reaches it."""
    holds = [_job(jobs_db, mid, targets=[mid, mid + 1000])
             for mid in range(100, 120)]
    reprocess = _job(jobs_db, 999, reprocess_only=True, notification_free=True)
    served = _processor(monkeypatch, code='empty_repair_candidate_binding',
                        held_codes='empty_repair_candidate_binding')
    out = _run(jobs_db)
    assert served == [*range(100, 120), 999]
    assert out['done'] == 1
    assert _row(jobs_db, reprocess)['state'] == 'done'
    for job_id in holds:
        row = _row(jobs_db, job_id)
        assert row['state'] == 'pending' and row['attempts'] == 0
        assert row['next_try'] == row['updated_at'] + semantic_drain.NOT_SENT_BACKOFF_S


def test_realtime_lane_free_hold_is_unchanged(jobs_db, monkeypatch):
    held = _job(jobs_db, 100)
    served = _processor(monkeypatch)
    semantic_drain.run_due(jobs_db, _cfg("shadow"), {"errors": []},
                           time.monotonic() + 300, jev_client=_FakeJev(),
                           llm_fn=None, lane='realtime', max_jobs=1)
    assert served == [100]
    row = _row(jobs_db, held)
    assert row['next_try'] == row['updated_at'] + 60


def test_reseed_after_input_change_returns_hold_to_now(jobs_db, monkeypatch):
    jobs_db.save_messages([_message(100)], project_id=1)
    jobs_db.semantic_seed(1, [100], {"source": "synthetic"})
    job_id = jobs_db.db.execute(
        "SELECT job_id FROM fetch_jobs WHERE kind='semantic' AND message_id=100").fetchone()[0]
    _processor(monkeypatch)
    _run(jobs_db)
    assert _row(jobs_db, job_id)['next_try'] > time.time() + 3000
    edited = _message(100, body="合成の別本文です。")
    jobs_db.save_messages([edited], project_id=1)
    jobs_db.semantic_seed(1, [100], {"source": "synthetic"})
    row = _row(jobs_db, job_id)
    assert row['state'] == 'pending' and row['next_try'] <= time.time()


@pytest.mark.parametrize('second_code', ['empty_repair_candidate_binding', 'empty_repair_marker_binding',
                                         'empty_repair_prior_unverified', None])
def test_real_processor_reports_every_target_hold(tmp_path, monkeypatch, second_code):
    """Through the real summary loop: when both targets of a two-target job
    are held by the empty-repair gate, the hourly wait applies only if each
    target's own cause is deterministic. Only the gate verdict is injected."""
    import semantic_transport
    from semantic_testkit import _PassJev, _canonical_cfg, _llm_v2, _seeded_two
    monkeypatch.setattr(semantic_transport, "_LLM_FAILURE", None)
    db = _seeded_two(tmp_path)
    try:
        codes = {1: 'empty_repair_candidate_binding', 2: second_code}
        real_gate = semantic_job_summary._empty_repair_candidate

        def gate(_db, _pid, mid, *args, reason_out=None, **kwargs):
            if codes[mid] is None:     # the real gate: target 2 publishes and is reused
                return real_gate(_db, _pid, mid, *args, reason_out=reason_out, **kwargs)
            reason_out['code'] = codes[mid]
            return None, True

        monkeypatch.setattr(semantic_job_summary, '_empty_repair_candidate', gate)

        def llm(prompt):
            semantic_transport._record_inference("local")
            return _llm_v2(prompt)

        def run():
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0 WHERE kind='semantic'")
            return semantic_drain.run_due(db, _canonical_cfg(), {"errors": []},
                                          time.monotonic() + 300, jev_client=_PassJev(),
                                          llm_fn=llm, lane='backlog', max_jobs=1)
        # the first passes write the facts and stage receipts (progress);
        # the steady state that repeats for days writes nothing
        run()
        run()
        out = run()
        assert out['progressed'] == 0 and out['deferred'] == 1
        assert out['defer_reasons'] == {'empty_repair_candidate_binding': 1}
        row = db.db.execute("SELECT * FROM fetch_jobs WHERE kind='semantic'").fetchone()
        assert json.loads(row['payload'])['targets'] == [1, 2]
        assert row['state'] == 'pending' and row['attempts'] == 0
        wait = (semantic_drain.NOT_SENT_BACKOFF_S
                if second_code != 'empty_repair_prior_unverified' else 60)
        assert row['next_try'] == row['updated_at'] + wait
        # only the hold whose every target is an empty-repair verdict is
        # recorded for the input-change sweep
        recorded = str(row['job_id']) in semantic_due_selection._input_holds(db)
        assert recorded == (wait == semantic_drain.NOT_SENT_BACKOFF_S)
    finally:
        db.close()


_HELD = (100, 101)
_TAIL = 102


def _no_local_model(prompt, timeout=None, max_tokens=None):
    pytest.fail('the backlog cloud lane must not call the local model')


def _cloud_lane(monkeypatch, answer):
    """Replace only the transport boundary: the backlog cloud context yields
    ``answer(root, prompt)`` as its chat; the local model stays unused."""
    served = []

    @contextmanager
    def backlog_inference(ledger, cfg, job, deadline, current, transport, **kw):
        root = job['message_id']
        served.append(root)
        yield lambda prompt, timeout=None: answer(root, prompt)

    monkeypatch.setattr(semantic_transport, 'backlog_inference', backlog_inference)
    monkeypatch.setattr(semantic_transport, 'llm_chat', _no_local_model)
    return served


def _cloud_drain(db, max_jobs, cfg=None):
    # llm_fn left out: the backlog lane then routes through the cloud context
    return semantic_drain.run_due(db, cfg or _cfg("shadow"), {"errors": []},
                                  time.monotonic() + 300, jev_client=_FakeJev(),
                                  lane='backlog', max_jobs=max_jobs)


def test_unsent_hold_stages_are_transport_pre_send_refusals():
    """The evidence exemption only covers stages the transport itself
    documents as raised before anything was dispatched."""
    assert semantic_job_processor.UNSENT_HOLD_STAGES
    assert semantic_job_processor.UNSENT_HOLD_STAGES <= semantic_transport._PRESEND_REFUSAL_STAGES
    assert semantic_job_processor.UNSENT_HOLD_STAGES <= semantic_transport.MEMBER_HOLD_STAGES


def _job_id(db, mid):
    return db.db.execute("SELECT job_id FROM fetch_jobs WHERE kind='semantic'"
                         " AND message_id=?", (mid,)).fetchone()[0]


@pytest.mark.parametrize('stage', ['cloud_unit_unresolved', 'llm_turn_busy'])
def test_real_unsent_cloud_holds_yield_to_the_tail(tmp_path, monkeypatch, stage):
    """Through the real run_due and _process_job with the cloud context
    replaced: head jobs whose cloud send is refused as unresolved before any
    reservation hand their slot to the job behind them. Before the fix the
    refusal's measured time (llm_s > 0) kept the only slot, so the measured
    pass served [100]. A refusal that carries no proof of a settled repeat
    keeps the minute retry: the stage name alone never grants the hour. A
    busy GPU turn can clear within a minute and keeps both."""
    def answer(root, prompt):
        if root == _TAIL:
            return _llm(prompt)
        raise runtime.LLMNotSent(stage)

    db = _ledger(tmp_path)
    _patient(db)
    try:
        db.save_messages([_message(mid) for mid in _HELD], project_id=1)
        db.semantic_seed(1, list(_HELD), {"source": "synthetic"})
        held = [_job_id(db, mid) for mid in _HELD]
        served = _cloud_lane(monkeypatch, answer)
        # First pass: each head saves its bundle and pays its Jev assessment
        # before the refused call, so it is no free hold.
        first = _cloud_drain(db, len(_HELD))
        assert served == list(_HELD) and first['progressed'] == len(_HELD)
        for job_id in held:
            row = _row(db, job_id)
            assert row['state'] == 'pending' and row['attempts'] == 0
            assert row['next_try'] == row['updated_at'] + 60
        db.save_messages([_message(_TAIL)], project_id=1)
        db.semantic_seed(1, [_TAIL], {"source": "synthetic"})
        tail = _job_id(db, _TAIL)
        with db.db:
            db.db.execute("UPDATE fetch_jobs SET next_try=0 WHERE kind='semantic'")
        del served[:]
        out = _cloud_drain(db, 1)
        if stage == 'llm_turn_busy':
            assert served == [_HELD[0]] and out['done'] == 0
            row = _row(db, held[0])
            assert row['next_try'] == row['updated_at'] + 60
            assert _row(db, tail)['state'] == 'pending'
            return
        assert served == [*_HELD, _TAIL]
        assert out['done'] == 1 and _row(db, tail)['state'] == 'done'
        assert out['progressed'] == 1    # only the tail saved anything
        metrics = {m['job_id']: m for m in out['job_metrics']}
        for job_id in held:
            metric, row = metrics[job_id], _row(db, job_id)
            # nothing paid or saved; the refusal's time is still measured
            assert metric['status'] == 'deferred' and metric['jev_requests'] == 0
            assert metric['retry_reason'] == 'cloud_unit_unresolved'
            assert metric['llm_s'] > 0
            assert row['state'] == 'pending' and row['attempts'] == 0
            assert row['next_try'] == row['updated_at'] + 60
    finally:
        db.close()


def test_answered_cloud_call_before_an_unsent_refusal_keeps_minute_and_slot(
        tmp_path, monkeypatch):
    """Control for the evidence split, through the real run_due, _process_job
    and stages with only the transport replaced: on the second pass the facts,
    assessment and coverage are reused, the summary call answers malformed and
    its one format repair is refused as unresolved before any reservation (the
    repair reservation is refunded), so nothing is paid or saved. The answered
    call may have been billed, so this is no free hold: the job keeps the
    minute retry and the only slot. Treating every cloud call as unsent would
    serve the tail too."""
    head = _HELD[0]
    repairs = []

    def answer(root, prompt):
        if '要約器' not in prompt:
            return _llm(prompt)
        if semantic_llm._FORMAT_REPAIR_SUFFIX in prompt:
            repairs.append(root)
            raise runtime.LLMNotSent('cloud_unit_unresolved')
        return None    # malformed: no JSON object

    db = _ledger(tmp_path)
    _patient(db)
    cfg = _cfg("shadow", loop_mode="off")
    try:
        monkeypatch.setattr(semantic_transport, '_LLM_FAILURE', None)
        db.save_messages([_message(head)], project_id=1)
        db.semantic_seed(1, [head], {"source": "synthetic"})
        held = _job_id(db, head)
        served = _cloud_lane(monkeypatch, answer)
        # First pass saves the facts and pays the Jev assessment and coverage.
        first = _cloud_drain(db, 1, cfg)
        assert served == [head] and first['progressed'] == 1
        assert repairs == [head]
        db.save_messages([_message(_TAIL)], project_id=1)
        db.semantic_seed(1, [_TAIL], {"source": "synthetic"})
        tail = _job_id(db, _TAIL)
        with db.db:
            db.db.execute("UPDATE fetch_jobs SET next_try=0 WHERE kind='semantic'")
        del served[:], repairs[:]
        out = _cloud_drain(db, 1, cfg)
        # preconditions: the answered call ran, nothing was paid or saved, and
        # the refusal is the job's code
        metric = out['job_metrics'][0]
        assert served == [head] and repairs == [head]
        assert metric['summary_validation_error'] == 'json_object_invalid'
        assert metric['retry_reason'] == 'cloud_unit_unresolved'
        assert metric['status'] == 'deferred' and metric['jev_requests'] == 0
        assert out['progressed'] == 0
        assert not db.artifacts('semantic_summary_format_repair', message_id=head)
        row = _row(db, held)
        assert row['state'] == 'pending' and row['attempts'] == 0
        assert row['next_try'] == row['updated_at'] + 60
        assert _row(db, tail)['state'] == 'pending'
    finally:
        db.close()


_CLOUD_HEADS = (1, 2)    # message 1 is the cloud fixture's own seeded job
_CLOUD_TAIL = 3


def _answer_every_send(monkeypatch):
    """The provider's HTTP boundary answers each prompt synthetically."""
    sent = []

    def request(self, method, body, timeout, **kw):
        content = body["messages"][0]["content"]
        prompt = content if isinstance(content, str) else "".join(b["text"] for b in content)
        sent.append(prompt)
        return 200, {}, json.dumps({
            "model": anthropic_client.MODEL, "stop_reason": "end_turn",
            "content": [{"type": "text", "text": _llm(prompt)}],
            "usage": {"input_tokens": 10, "output_tokens": 10}}).encode()

    monkeypatch.setattr(anthropic_client.AnthropicClient, "request", request)
    return sent


def _refuse_heads(monkeypatch, kind):
    """The shared send-history check refuses the head members' fresh sends:
    a verified repeat of an already settled request, a repeat whose earlier
    result is still unsettled, a locked read, or (for a member that owns a
    paid unit) a budget wait that can lift by itself."""
    real = cloud_policy.request_send_block_reason
    seen = []

    def guard(ledger, cfg, body, **kwargs):
        mid = kwargs.get("message_id")
        if mid not in _CLOUD_HEADS:
            return real(ledger, cfg, body, **kwargs)
        seen.append(mid)
        if kind in ("settled_repeat", "unsettled_repeat"):
            # the same error the real guard raises for its repeat verdict
            raise cloud_request_guard._classified(cloud_policy.AnthropicError(
                "budget_exceeded", "cloud_unit_unresolved"),
                "repeat_failed" if kind == "settled_repeat" else "repeat_unsettled")
        if kind == "read_locked":
            raise sqlite3.OperationalError("database is locked")
        return "daily_cap"

    monkeypatch.setattr(cloud_policy, "request_send_block_reason", guard)
    if kind == "owned_send_wait":
        owns = cloud_request_guard.owns_member_request
        monkeypatch.setattr(cloud_request_guard, "owns_member_request", lambda db, **kw: (
            kw.get("target_id") in _CLOUD_HEADS or owns(db, **kw)))
    return seen


@pytest.mark.parametrize("cloud_only", [True, False])
@pytest.mark.parametrize("kind", ["settled_repeat", "unsettled_repeat", "read_locked",
                                  "owned_send_wait"])
def test_real_cloud_unresolved_heads_yield_and_only_settled_repeats_wait(
        cloud, monkeypatch, kind, cloud_only):
    """Through the real run_due, _process_job, backlog_inference and
    CloudInferenceUnit with only the HTTP send and the send-history verdict
    replaced: head jobs refused as cloud_unit_unresolved before any
    reservation hand their slot on, in the resident cloud-only lane
    (max_jobs=1) as in the mixed lane, and the tail is done in the same pass.
    Only a verified repeat of a settled result (success or failure) waits
    NOT_SENT_BACKOFF_S; a repeat whose earlier result is unsettled, a locked
    read or an owned member's send wait may clear by itself and keeps the
    minute.

    Without the fix the cloud-only lane kept the slot (out['done'] == 0) and
    the mixed lane gave every refusal the hour by its name alone (next_try ==
    updated_at + NOT_SENT_BACKOFF_S for read_locked and owned_send_wait), and
    a repeat_unsettled verdict also got the hour."""
    led, cfg, _, _ = cloud
    cfg.clear()
    cfg.update({**_cfg("shadow", job_budget_seconds=1260),
                "cloud_llm": {"mode": "on", "project_ids": [1]}})
    monkeypatch.setattr(semantic_transport, "llm_chat", _no_local_model)
    sent = _answer_every_send(monkeypatch)
    seen = _refuse_heads(monkeypatch, kind)

    def drain(max_jobs):
        with legacy_cloud_routes():
            return semantic_drain.run_due(led, cfg, {"errors": []}, time.monotonic() + 1200,
                                          jev_client=_FakeJev(), lane="backlog",
                                          max_jobs=max_jobs, cloud_only=cloud_only)

    led.save_messages([_message(_CLOUD_HEADS[1])])
    led.semantic_seed(1, [_CLOUD_HEADS[1]], {"source": "history_import"})
    snapshot(led)
    heads = [_job_id(led, mid) for mid in _CLOUD_HEADS]
    # First pass: the heads save what precedes their refused call.
    drain(len(_CLOUD_HEADS))
    assert not sent
    led.save_messages([_message(_CLOUD_TAIL)])
    led.semantic_seed(1, [_CLOUD_TAIL], {"source": "history_import"})
    snapshot(led)
    tail = _job_id(led, _CLOUD_TAIL)
    with led.db:
        led.db.execute("UPDATE fetch_jobs SET next_try=0 WHERE kind='semantic'")
    del seen[:]
    out = drain(1)
    assert set(seen) == set(_CLOUD_HEADS)
    assert out["done"] == 1 and _row(led, tail)["state"] == "done"
    assert sent    # only the tail reached the provider
    assert not [r for r in rows(led, "cloud_usage_reserve") if r["message_id"] in _CLOUD_HEADS]
    wait = semantic_drain.NOT_SENT_BACKOFF_S if kind == "settled_repeat" else 60
    metrics = {m["job_id"]: m for m in out["job_metrics"]}
    for job_id in heads:
        metric, row = metrics[job_id], _row(led, job_id)
        assert metric["status"] == "deferred" and metric["jev_requests"] == 0
        assert metric["retry_reason"] == "cloud_unit_unresolved"
        assert row["state"] == "pending" and row["attempts"] == 0
        assert row["next_try"] == row["updated_at"] + wait
    if kind == "settled_repeat":
        # a re-seed after an input change makes the hold due again
        led.save_messages([_message(_CLOUD_HEADS[0], body="合成の別本文です。")])
        led.semantic_seed(1, [_CLOUD_HEADS[0]], {"source": "history_import"})
        row = _row(led, heads[0])
        assert row["state"] == "pending" and row["next_try"] <= time.time()


def test_every_target_of_a_thread_waiting_on_the_worker_waits_an_hour(tmp_path, monkeypatch):
    """Through the real processor: both targets of a two-target job meet a paid
    unit only the backlog worker may send. Each target's own cause is a
    deterministic hold, so the job waits the hour here and names the worker,
    exactly as a one-target job does. Without the per-target accounting a
    multi-target thread was re-selected every minute and stayed hidden from
    the worker."""
    from semantic_testkit import _PassJev, _canonical_cfg, _seeded_two

    def answer(root, prompt):
        error = runtime.LLMNotSent('cloud_unit_unresolved')
        error.worker_wait = True
        raise error

    monkeypatch.setattr(semantic_transport, '_LLM_FAILURE', None)
    db = _seeded_two(tmp_path)
    try:
        _cloud_lane(monkeypatch, answer)

        def run():
            with db.db:
                db.db.execute("UPDATE fetch_jobs SET next_try=0 WHERE kind='semantic'")
            return semantic_drain.run_due(db, _canonical_cfg(), {"errors": []},
                                          time.monotonic() + 300, jev_client=_PassJev(),
                                          lane='backlog', max_jobs=1)
        # the first pass saves the assessments it pays; the repeat spends nothing
        run()
        out = run()
        assert out['deferred'] == 1
        row = db.db.execute("SELECT * FROM fetch_jobs WHERE kind='semantic'").fetchone()
        assert json.loads(row['payload'])['targets'] == [1, 2]
        assert row['state'] == 'pending' and row['attempts'] == 0
        assert row['next_try'] == row['updated_at'] + semantic_drain.NOT_SENT_BACKOFF_S
        assert row['reason_code'] == semantic_transport.WORKER_WAIT_REASON
    finally:
        db.close()


@pytest.mark.parametrize('marks', [{}, {'unsent': True}, {'unsent': True, 'worker_wait': True}])
def test_a_refused_local_path_yields_to_the_tail_only_when_proven_unsent(tmp_path, monkeypatch, marks):
    """Through the real run_due and _process_job with the cloud context
    replaced: a head whose local path is refused before any call hands its
    slot to the job behind it, and waits the hour (naming the worker) only
    when the worker alone can lift it. The stage name alone proves nothing:
    an unmarked refusal keeps the slot and the minute.

    Without the fix every such head kept the slot and came back after 60 s,
    so a local lane re-ran the same cloud-owned jobs and never reached the
    tail."""
    def answer(root, prompt):
        if root == _TAIL:
            return _llm(prompt)
        error = runtime.LLMNotSent(semantic_transport.LOCAL_REFUSED_STAGE)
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
        if not marks:
            assert served == [_HELD[0]] and out['done'] == 0
            assert row['next_try'] == row['updated_at'] + 60
            return
        assert served == [_HELD[0], _TAIL]
        assert out['done'] == 1 and _row(db, tail)['state'] == 'done'
        if marks.get('worker_wait'):
            assert row['next_try'] == row['updated_at'] + semantic_drain.NOT_SENT_BACKOFF_S
            assert row['reason_code'] == semantic_transport.WORKER_WAIT_REASON
        else:
            assert row['next_try'] == row['updated_at'] + 60
            assert row['reason_code'] is None
    finally:
        db.close()


def test_a_superseded_member_is_a_member_hold_that_keeps_paid_answers():
    """The cloud-only lane hands a superseded member to a local lane: that
    refusal is bound to the member and proves nothing was dispatched, so the
    paid answers already taken for other members of the same pass stay."""
    stage = 'cloud_superseded_local'
    assert stage in semantic_transport.MEMBER_HOLD_STAGES
    assert stage in semantic_transport._PRESEND_REFUSAL_STAGES

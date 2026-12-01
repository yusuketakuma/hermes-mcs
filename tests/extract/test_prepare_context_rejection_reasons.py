"""Synthetic preparation diagnostics remain fixed while source holds stay unchanged."""
import extract_llm_prepare
import extract_llm_runner
import json

import pytest

import cloud_backlog_codes
import extract_llm as worker
from test_anthropic_runtime import old, routed as routed


CASES = [
    ('load', 'pending_context_unverifiable', 'prepare_context_load_unverifiable'),
    ('load', 'pending_context_superseded', 'prepare_context_load_superseded'),
    ('load', 'pending_context_reference_changed', 'prepare_context_load_reference_changed'),
    ('medication', 'medication_reference_input_invalid', 'prepare_context_medication_input_invalid'),
    ('medication', 'medication_reference_snapshot_invalid', 'prepare_context_medication_snapshot_invalid'),
    ('prepare', 'context_transaction_owned', 'prepare_context_prepare_transaction_owned'),
    ('prepare', 'invalid_context_options', 'prepare_context_prepare_options_invalid'),
    ('prepare', 'context_budget_exceeded', 'prepare_context_prepare_budget_exceeded'),
    ('prepare', 'context_medication_hints_invalid', 'prepare_context_prepare_medication_invalid'),
    ('prepare', 'context_source_changed', 'prepare_context_prepare_source_changed'),
    ('prepare', 'context_snapshot_invalid', 'prepare_context_prepare_snapshot_invalid'),
    ('prepare', 'context_snapshot_unreadable', 'prepare_context_prepare_snapshot_unreadable'),
]
# The refusals whose verdict is the same under every attempt of one source
# binding: the only ones a source-bound long hold may keep off the queue. A
# stored-frame refusal, even of a record that is no frame at all, is not one:
# which stored frame is read first depends on the attempt's model. The tests
# raise these refusals through a stubbed stage: for the message-bound one this
# covers the hold mechanism only, since no stored body reaches it in run_pending.
MESSAGE_BOUND = {'prepare_context_medication_input_invalid'}


def reject_stage(monkeypatch, stage, error, *, only_mid=None):
    pending = worker._pending_context_frame
    build = worker.extraction_medications.build
    prepare = worker.extraction_context.prepare
    current, reached = [None], []

    def fail_if_selected(at):
        if at == stage and (only_mid is None or current[0] == only_mid):
            reached.append(current[0])
            raise error

    def load(db, row, **kwargs):
        current[0] = row['message_id']
        fail_if_selected('load')
        return pending(db, row, **kwargs)

    def medication(*args, **kwargs):
        fail_if_selected('medication')
        return build(*args, **kwargs)

    def frame(*args, **kwargs):
        fail_if_selected('prepare')
        return prepare(*args, **kwargs)

    monkeypatch.setattr(worker, '_pending_context_frame', load)
    monkeypatch.setattr(extract_llm_prepare, '_pending_context_frame', worker._pending_context_frame)
    monkeypatch.setattr(worker.extraction_medications, 'build', medication)
    monkeypatch.setattr(worker.extraction_context, 'prepare', frame)
    return reached


@pytest.mark.parametrize('stage,code,expected', CASES)
def test_prepare_records_one_fixed_reason_without_claiming_or_changing_originals(routed, monkeypatch, capsys,
                                                                                stage, code, expected):
    ledger, _cfg, calls, _reserves, _results = routed
    old(ledger, pid=2)
    rows, _fresh = worker._select_pending(ledger, 1, None, None, False)
    assert len(rows) == 1 and rows[0]['message_id'] == 1
    before = [tuple(saved) for saved in ledger.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')]
    reached = reject_stage(monkeypatch, stage, ValueError(code))
    reasons, refused = {}, []
    jobs, skipped, blocked = worker._prepare_jobs(ledger, rows, ('', 'fictional-model'), False,
        load_checkpoints=False, blocked_reasons=reasons, blocked_rows=refused)
    assert reached == [1]
    assert jobs == [] and skipped == 0 and blocked == 1
    assert reasons == {expected: 1} and [reason for _row, reason in refused] == [expected]
    assert expected in cloud_backlog_codes._DEFER_REASONS
    assert expected in cloud_backlog_codes._PREPARE_CONTEXT_REJECTION_CODES
    assert [tuple(saved) for saved in ledger.db.execute('SELECT * FROM artifacts ORDER BY artifact_id')] == before
    assert not ledger.db.execute("SELECT 1 FROM fetch_jobs WHERE kind='extract_claim'").fetchone()
    assert not calls and capsys.readouterr() == ('', '')


class Unrenderable:
    def __str__(self):
        raise AssertionError('diagnostics must not render arbitrary error arguments')

    __repr__ = __str__


@pytest.mark.parametrize('stage,error', [
    pytest.param('load', ValueError('synthetic-private-detail /synthetic/path'), id='arbitrary-string'),
    pytest.param('load', ValueError('pending_context_unverifiable', 'synthetic-private-detail'), id='multiple-arguments'),
    pytest.param('load', ValueError({'synthetic-private-detail': 1}), id='dictionary-argument'),
    pytest.param('load', ValueError(Unrenderable()), id='unrenderable-argument'),
    pytest.param('load', ValueError(), id='missing-argument'),
    pytest.param('load', ValueError('context_snapshot_invalid'), id='known-code-wrong-stage'),
    pytest.param('unknown-stage', ValueError('pending_context_unverifiable'), id='unknown-stage'),
])
def test_unknown_or_misplaced_value_error_is_only_fixed_other(stage, error, capsys):
    reason = worker._prepare_context_rejection(stage, error)
    assert reason == 'prepare_context_other'
    assert reason in cloud_backlog_codes._DEFER_REASONS
    assert reason in cloud_backlog_codes._PREPARE_CONTEXT_REJECTION_CODES
    assert 'synthetic-private-detail' not in json.dumps({'reason': reason})
    assert capsys.readouterr() == ('', '')


@pytest.mark.parametrize('stage,code,expected', [CASES[0], CASES[2], CASES[-2], CASES[-1],
    ('load', 'synthetic-private-detail /synthetic/path', 'prepare_context_other')])
def test_new_fixed_reasons_keep_finite_hold_and_advance_to_healthy_local_source(routed, monkeypatch, capsys,
                                                                                            stage, code, expected):
    ledger, _cfg, calls, _reserves, _results = routed
    old(ledger, mid=1, pid=2)
    old(ledger, mid=2, pid=2)
    before = [tuple(saved) for saved in ledger.db.execute(
        'SELECT * FROM artifacts WHERE message_id=2 ORDER BY artifact_id')]
    reached = reject_stage(monkeypatch, stage, ValueError(code), only_mid=2)
    monkeypatch.setattr(worker, 'llm_extract', lambda *args, **kwargs: {})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', worker.llm_extract)
    result = worker.run_pending(ledger, limit=1, budget_s=180)
    assert reached == [2]
    assert result['selected'] == 2 and result['done'] == 1 and result['failed'] == 0
    assert result['context_blocked'] == 1 and result['defer_reasons'] == {expected: 1}
    assert [tuple(saved) for saved in ledger.db.execute(
        'SELECT * FROM artifacts WHERE message_id=2 ORDER BY artifact_id')] == before
    claim = ledger.db.execute("SELECT next_try FROM fetch_jobs WHERE kind='extract_claim' AND message_id=2").fetchone()
    # Input-stable rejections wait the long revive interval so they cannot
    # re-head the queue every pass; every other refusal keeps the short hold.
    hold_s = extract_llm_runner.REVIVE_COOLDOWN_S if expected in MESSAGE_BOUND else worker._PREPARE_HOLD_S
    assert claim is not None and worker.time.time() < claim[0] <= worker.time.time() + hold_s
    assert not ledger.db.execute("SELECT 1 FROM fetch_jobs WHERE kind='extract_claim' AND message_id=1").fetchone()
    assert not calls
    captured = capsys.readouterr()
    assert 'synthetic-private-detail' not in captured.out + captured.err + json.dumps(result)


@pytest.mark.parametrize('stage,code,expected', [CASES[3], CASES[4], CASES[6], CASES[8], CASES[10],
                                                 CASES[11]])
def test_only_message_bound_refusals_hold_long_and_state_bound_ones_retry_after_the_short_hold(
        routed, monkeypatch, stage, code, expected):
    """#416: a refusal that also reads the drug dictionary, its configuration
    or the configured model keeps the short prepare hold, so the pass after a
    fix of that state completes the row; only a refusal bound to the message
    alone waits the long hold, recorded with the claim-time source binding."""
    ledger, *_ = routed
    old(ledger, mid=1, pid=2)
    old(ledger, mid=2, pid=2)
    monkeypatch.setattr(worker, 'llm_extract', lambda *args, **kwargs: {})
    monkeypatch.setattr(extract_llm_runner, 'llm_extract', worker.llm_extract)
    with monkeypatch.context() as refusing:
        reached = reject_stage(refusing, stage, ValueError(code), only_mid=2)
        first = worker.run_pending(ledger, limit=1, budget_s=180)
    assert reached == [2]
    assert first['done'] == 1 and first['failed'] == 0 and first['defer_reasons'] == {expected: 1}
    next_try, payload = ledger.db.execute(
        "SELECT next_try,payload FROM fetch_jobs WHERE kind='extract_claim' AND message_id=2").fetchone()
    now = worker.time.time()
    stable = expected in MESSAGE_BOUND
    if stable:
        assert next_try > now + extract_llm_runner.REVIVE_COOLDOWN_S - 120
    else:
        # Before the narrowed list a dictionary-, configuration- or model-bound
        # refusal also waited the six-hour hold here.
        assert next_try <= now + worker._PREPARE_HOLD_S
    assert ('binding' in json.loads(payload)) is stable
    # The refusing state is fixed (the patches above are undone) and the short
    # hold has passed: only a message-bound refusal still keeps the row waiting.
    real_time = worker.time.time
    monkeypatch.setattr(worker.time, 'time', lambda: real_time() + worker._PREPARE_HOLD_S + 5)
    second = worker.run_pending(ledger, limit=1, budget_s=180)
    assert second['failed'] == 0 and second['done'] == (0 if stable else 1)
    assert reached == [2]

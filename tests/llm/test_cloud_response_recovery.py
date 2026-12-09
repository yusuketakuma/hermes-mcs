"""Paid answers survive restart; exact receipts never authorize another HTTP attempt."""
from contextlib import closing, contextmanager, nullcontext
import json
import time
from types import SimpleNamespace

import pytest

import anthropic_client
import cloud_backlog
import cloud_client
import cloud_inference
import cloud_policy
import cloud_profile_contract
import cloud_request_guard
import cloud_usage_record
import cloud_usage_tally
from ledger import Ledger
from mcs_util import payload_hash
from semantic_testkit import _message, _patient


@pytest.fixture
def paid(tmp_path, monkeypatch):
    path = str(tmp_path / 'synthetic.db')
    with closing(Ledger(path)) as ledger:
        _patient(ledger)
        ledger.save_messages([_message()])
    cfg = {'cloud_llm': {'mode': 'on', 'provider': 'anthropic', 'project_ids': [1]}}
    calls, locks, state = [], [], {'current': True, 'generation': 1, 'crash': False}
    monkeypatch.setattr(cloud_inference, 'load_config', lambda: cfg)
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *_args: 'synthetic-key')
    monkeypatch.setattr(cloud_policy, 'pricing_valid', lambda *args, **kwargs: True)
    monkeypatch.setattr(cloud_inference.writer_lock, 'updater_state', lambda: (False, state['generation']))
    monkeypatch.setattr(cloud_backlog, 'owner_alive', lambda: True)
    monkeypatch.setattr(cloud_backlog, 'request_slot', lambda *_args: locks.append(True) or nullcontext(True))
    original = anthropic_client.AnthropicClient

    def post(body, _timeout):
        calls.append(body)
        if state.get('reject_first') and len(calls) == 1:
            return 429, {'Retry-After': '0'}, b'{}'
        return 200, {}, json.dumps({'model': body['model'], 'stop_reason': 'end_turn',
            'content': [{'type': 'text', 'text': '{"synthetic":"answer"}'}],
            'usage': {'input_tokens': 10, 'output_tokens': 2}}).encode()

    monkeypatch.setattr(anthropic_client, 'AnthropicClient',
                        lambda key, **kwargs: original(key, post_fn=post, **kwargs))
    record = cloud_usage_record.record_result

    class Restart(BaseException):
        pass

    def store(*args, **kwargs):
        result = record(*args, **kwargs)
        if state['crash']:
            raise Restart()
        return result

    monkeypatch.setattr(cloud_usage_record, 'record_result', store)

    def unit(ledger, *, binding='original-input', owner='first', current=None, hook=None,
             route='reextract', purpose=None):
        return cloud_inference.CloudInferenceUnit(ledger, cfg, route=route, project_id=1,
            message_id=1, unit_key='synthetic-unit', deadline=time.monotonic() + 120,
            current=current or (lambda: state['current']), dispatch=lambda fn, **_kw: fn(),
            owner={'lease': owner}, input_binding=payload_hash(binding), on_reserved_tx=hook,
            purpose=purpose)

    return path, cfg, calls, locks, state, unit, Restart


@contextmanager
def legacy_cloud_routes():
    """Reproduce the pre-policy regime only while seeding paid artifacts.

    Recovery, replay and commit checks must run under the closed-route policy;
    wrap only the sends that create the historical paid data."""
    from unittest.mock import patch
    with patch.object(cloud_policy, 'send_route', lambda route: True), \
            patch.object(cloud_request_guard, 'owns_unit_request', lambda *args, **kwargs: True):
        yield


def _ask(unit, tokens=100):
    return unit('synthetic prompt', deadline=time.monotonic() + 60, max_tokens=tokens)


@pytest.mark.parametrize('observation', ['unknown', 'changed'])
def test_post_response_observation_distinguishes_unknown_from_changed_scope(paid, observation):
    path, _cfg, calls, _locks, _state, unit, _restart = paid
    def current():
        if calls:
            if observation == 'unknown':
                raise cloud_inference.CloudObservationIncomplete('cloud_current_unverified')
            return False
        return True
    with closing(Ledger(path)) as ledger:
        provider = unit(ledger, current=current)
        error = (cloud_inference.CloudObservationIncomplete if observation == 'unknown'
                 else cloud_inference.CloudFallback)
        with pytest.raises(error), legacy_cloud_routes():
            _ask(provider)
        assert len(calls) == 1
        result = ledger.artifacts('cloud_usage_result')[0]
        metadata = json.loads(result['meta'])
        assert metadata['http_class'] == 'http_200'
        assert json.loads(result['content'])['text'] == '{"synthetic":"answer"}'
        assert bool(metadata.get('disposition')) is (observation == 'changed')
        assert provider.discarded is (observation == 'changed')
        before = cloud_usage_tally.usage_report(ledger)
    with closing(Ledger(path)) as ledger:
        if observation == 'unknown':
            answer = _ask(unit(ledger, owner='verified-restart'))
            assert answer['reused_response'] is True
            assert cloud_usage_tally.usage_report(ledger) == before
        else:
            with pytest.raises(cloud_client.CloudNotSent):
                _ask(unit(ledger, owner='verified-restart'))
        assert len(calls) == 1


@pytest.mark.parametrize('waiting', ['deadline', 'owner', 'budget', 'read_error'])
def test_temporary_send_gate_keeps_previously_paid_answer(paid, monkeypatch, waiting):
    path, cfg, calls, _locks, _state, unit, _restart = paid
    with closing(Ledger(path)) as ledger:
        checking = [True]
        def current():
            assert checking[0], 'temporary send denial must precede expensive source proof'
            return True
        provider = unit(ledger, current=current)
        with legacy_cloud_routes():
            original = _ask(provider)
        before = [tuple(row) for row in ledger.db.execute(
            "SELECT * FROM artifacts WHERE kind LIKE 'cloud_usage_%' ORDER BY artifact_id")]
        with monkeypatch.context() as patch:
            if waiting == 'deadline':
                later = time.monotonic() + 1000
                patch.setattr(cloud_inference, 'time', SimpleNamespace(monotonic=lambda: later))
            elif waiting == 'owner':
                patch.setattr(cloud_backlog, 'owner_alive', lambda: False)
            elif waiting == 'budget':
                patch.setitem(cfg['cloud_llm'], 'daily_cost_limit_usd', 0)
            else:
                def unreadable(*args, **kwargs):
                    raise ValueError('synthetic accounting read failure')
                patch.setattr(cloud_policy, 'block_reason', unreadable)
            with pytest.raises(cloud_inference.CloudObservationIncomplete):
                checking[0] = False
                provider.guard()
            checking[0] = True
            provider.commit_guard()  # A send denial does not revoke adoption authority.
            assert not provider.discarded and provider.final_disposition is None
        recovered = _ask(unit(ledger, owner='verified-restart'))
        assert recovered.pop('reused_response') is True and recovered == original
        assert len(calls) == 1
        assert [tuple(row) for row in ledger.db.execute(
            "SELECT * FROM artifacts WHERE kind LIKE 'cloud_usage_%' ORDER BY artifact_id")] == before


@pytest.mark.parametrize('fault', ['empty_config', 'config_read', 'profile', 'key', 'source_read'])
def test_unreadable_post_response_guard_preserves_recoverable_answer(paid, monkeypatch, fault):
    path, cfg, calls, _locks, _state, unit, _restart = paid
    load, profile, key = cloud_inference.load_config, cloud_profile_contract.resolve_profile, cloud_policy.provider_key
    def observed_load():
        if calls and fault == 'empty_config':
            return {}
        if calls and fault == 'config_read':
            raise OSError('synthetic unreadable config')
        return load()
    def observed_profile(*args, **kwargs):
        return (None, ['synthetic unavailable']) if calls and fault == 'profile' else profile(*args, **kwargs)
    def observed_key(*args, **kwargs):
        return None if calls and fault == 'key' else key(*args, **kwargs)
    key_problem = cloud_policy.private_env_problem
    def observed_key_problem(*args, **kwargs):
        return "env_file_unreadable" if calls and fault == 'key' else key_problem(*args, **kwargs)
    def current():
        if calls and fault == 'source_read':
            raise ValueError('synthetic unreadable source')
        return True
    with closing(Ledger(path)) as ledger:
        with monkeypatch.context() as patch:
            patch.setattr(cloud_inference, 'load_config', observed_load)
            patch.setattr(cloud_profile_contract, 'resolve_profile', observed_profile)
            patch.setattr(cloud_policy, 'provider_key', observed_key)
            patch.setattr(cloud_policy, 'private_env_problem', observed_key_problem)
            provider = unit(ledger, current=current)
            with pytest.raises(cloud_inference.CloudObservationIncomplete), legacy_cloud_routes():
                _ask(provider)
            assert not provider.discarded and provider.final_disposition is None
        result = ledger.artifacts('cloud_usage_result')[0]
        assert json.loads(result['meta'])['http_class'] == 'http_200'
        assert not json.loads(result['meta']).get('disposition')
        before = cloud_usage_tally.usage_report(ledger)
        recovered = _ask(unit(ledger, owner='verified-restart'))
        assert recovered['reused_response'] is True
        assert len(calls) == 1 and cloud_usage_tally.usage_report(ledger) == before


def test_transient_unknown_requires_a_new_authoritative_check_before_returning_answer(paid):
    path, _cfg, calls, _locks, _state, unit, _restart = paid
    checks = []
    def current():
        if calls:
            checks.append(True)
            if len(checks) == 1:
                raise cloud_inference.CloudObservationIncomplete('cloud_current_unverified')
        return True
    with closing(Ledger(path)) as ledger:
        provider = unit(ledger, current=current)
        with legacy_cloud_routes():
            answer = _ask(provider)
        assert answer['text'] == '{"synthetic":"answer"}'
        assert len(checks) >= 2 and len(calls) == 1
        assert not provider.discarded and provider.final_disposition is None


def test_explicit_scope_withdrawal_remains_final_even_if_profile_cannot_be_read(paid, monkeypatch):
    path, cfg, calls, _locks, _state, unit, _restart = paid
    profile = cloud_profile_contract.resolve_profile
    with closing(Ledger(path)) as ledger:
        with monkeypatch.context() as patch:
            patch.setattr(cloud_inference, 'load_config', lambda: (
                {**cfg, 'cloud_llm': {**cfg['cloud_llm'], 'mode': 'off'}} if calls else cfg))
            patch.setattr(cloud_profile_contract, 'resolve_profile', lambda *a, **k: (
                (None, ['synthetic unavailable']) if calls else profile(*a, **k)))
            provider = unit(ledger)
            with pytest.raises(cloud_inference.CloudFallback, match='cloud_unit_changed'), legacy_cloud_routes():
                _ask(provider)
            assert provider.discarded
            assert json.loads(ledger.artifacts('cloud_usage_result')[0]['meta'])['disposition'] == 'discarded_scope'
        with pytest.raises(cloud_client.CloudNotSent):
            _ask(unit(ledger, owner='verified-restart'))
        assert len(calls) == 1


def test_restart_reuses_atomic_paid_answer_without_capacity_reservation_or_new_bill(paid):
    path, cfg, calls, locks, state, unit, restart = paid
    state['crash'] = True
    with closing(Ledger(path)) as ledger:
        with pytest.raises(restart), legacy_cloud_routes():
            _ask(unit(ledger))
        assert len(ledger.artifacts('cloud_usage_reserve')) == len(ledger.artifacts('cloud_usage_result')) == 1
        result = ledger.artifacts('cloud_usage_result')[0]
        assert json.loads(result['content'])['text'] == '{"synthetic":"answer"}'
        assert json.loads(result['content'])['text'] not in result['meta']
        before = cloud_usage_tally.usage_report(ledger)
    state['crash'] = False
    cfg['cloud_llm']['daily_cost_limit_usd'] = 0
    with closing(Ledger(path)) as ledger:
        provider = unit(ledger, owner='second', hook=lambda *_a: pytest.fail('a spent slot cannot reserve again'))
        answer = _ask(provider)
        assert answer['text'] == '{"synthetic":"answer"}'
        assert answer['reused_response'] is True
        assert provider.completed_reservations[0]['owner'] == {'lease': 'first'}
        assert cloud_usage_tally.usage_report(ledger) == before
        assert len(calls) == len(locks) == 1


def test_validation_failed_paid_answer_is_not_reused_and_allows_bounded_retry(paid):
    path, _cfg, calls, _locks, _state, unit, _restart = paid
    with closing(Ledger(path)) as ledger:
        with legacy_cloud_routes():
            first = _ask(unit(ledger))
        reservation = json.loads(ledger.artifacts('cloud_usage_reserve')[0]['meta'])
        ledger.db.execute('BEGIN')
        with ledger.db:
            artifact_id = cloud_usage_record.record_validation_failure_tx(
                ledger, reservation, failure_reason='validation', repair_issues={'evidence': 2})
            assert artifact_id == cloud_usage_record.record_validation_failure_tx(
                ledger, reservation, failure_reason='validation', repair_issues={'evidence': 2})
        with legacy_cloud_routes():
            second = _ask(unit(ledger, owner='retry-after-validation'))
        assert second['text'] == first['text'] and 'reused_response' not in second
        assert len(calls) == 2
        assert len(ledger.artifacts('cloud_usage_reserve')) == 2
        failure = ledger.artifacts(cloud_usage_record.VALIDATION_FAILURE_KIND)[0]
        failure_meta = json.loads(failure['meta'])
        assert failure_meta['validation_failure'] is True
        assert failure_meta['failure_reason'] == 'validation'
        assert failure_meta['repair_issues'] == {'evidence': 2}


def test_patient_context_validation_failed_paid_answer_is_not_reused_nor_sent_again(paid):
    """Owner decision 2026-12-03: on patient context the rejected answer is not taken up and
    the same request is refused without a new paid send; the unit's local path replaces it."""
    path, _cfg, calls, _locks, _state, unit, _restart = paid
    with closing(Ledger(path)) as ledger:
        with legacy_cloud_routes():
            _ask(unit(ledger, route='patient_context', purpose='patient_context'))
        reservation = json.loads(ledger.artifacts('cloud_usage_reserve')[0]['meta'])
        ledger.db.execute('BEGIN')
        with ledger.db:
            cloud_usage_record.record_validation_failure_tx(
                ledger, reservation, failure_reason='patient_context_invalid_response')
        provider = unit(ledger, owner='retry-after-validation', route='patient_context',
                        purpose='patient_context')
        with legacy_cloud_routes(), pytest.raises(cloud_client.CloudNotSent) as caught:
            _ask(provider)
        assert provider.refusal == ('history', 'repeat_failed')
        assert caught.value.retry_cap_reached is False
        assert len(calls) == 1
        assert len(ledger.artifacts('cloud_usage_reserve')) == 1
        assert ledger.artifacts('cloud_usage_disposition') == []


def test_patient_context_validation_failure_follows_the_recovered_answer(paid):
    path, _cfg, calls, _locks, _state, unit, _restart = paid
    with closing(Ledger(path)) as ledger:
        provider = unit(ledger, route='patient_context', purpose='patient_context')
        deadline = time.monotonic() + 60
        provider('synthetic first', deadline=deadline, max_tokens=100)
        first = provider.answered_reservations[-1]
        provider('synthetic second', deadline=deadline, max_tokens=100)
        second = provider.answered_reservations[-1]
        assert first['reservation_id'] != second['reservation_id']
        assert provider('synthetic first', deadline=deadline, max_tokens=100)['reused_response']
        assert provider.completed_reservations == [second, first]
        ledger.db.execute('BEGIN')
        with ledger.db:
            cloud_usage_record.record_validation_failure_tx(ledger, provider.answered_reservations[-1],
                                                       failure_reason='patient_context_invalid_response')
        failure, = ledger.artifacts(cloud_usage_record.VALIDATION_FAILURE_KIND)
        assert json.loads(failure['meta'])['reservation_id'] == first['reservation_id']
        assert provider.answered_reservations == [second, first]
        assert provider('synthetic second', deadline=deadline, max_tokens=100)['reused_response']
        assert len(calls) == len(ledger.artifacts('cloud_usage_reserve')) == 2


def test_validation_failure_binding_mismatch_fails_closed(paid):
    path, _cfg, _calls, _locks, _state, unit, _restart = paid
    with closing(Ledger(path)) as ledger:
        with legacy_cloud_routes():
            _ask(unit(ledger))
        reservation = json.loads(ledger.artifacts('cloud_usage_reserve')[0]['meta'])
        ledger.db.execute('BEGIN')
        with ledger.db:
            cloud_usage_record.record_validation_failure_tx(
                ledger, reservation, failure_reason='validation')
        row = ledger.artifacts(cloud_usage_record.VALIDATION_FAILURE_KIND)[0]
        with ledger.db:
            ledger.db.execute("UPDATE artifacts SET meta=json_set(meta,'$.unit_key','tampered') "
                              "WHERE artifact_id=?", (row['artifact_id'],))
        with pytest.raises(cloud_policy.AnthropicError) as caught:
            cloud_usage_record.recover_response(
                ledger, route=reservation['route'], project_id=1, message_id=1,
                unit_key=reservation['unit_key'], input_binding=reservation['input_binding'],
                request_fp=reservation['request_fp'],
                logical_request_fp=reservation['logical_request_fp'],
                model=reservation['model'], effort=reservation.get('effort'))
        assert (caught.value.kind, caught.value.detail) == ('pricing_unverified', 'usage_invalid')


def test_recovery_keeps_a_known_rejected_attempt_and_reuses_the_later_paid_answer(paid):
    path, _cfg, calls, locks, state, unit, _restart = paid
    state['reject_first'] = True
    with closing(Ledger(path)) as ledger:
        with legacy_cloud_routes():
            answer = _ask(unit(ledger))
        assert len(calls) == 2 and len(ledger.artifacts('cloud_usage_reserve')) == 2
    with closing(Ledger(path)) as ledger:
        recovered = _ask(unit(ledger, owner='restart'))
        assert recovered.pop('reused_response') is True
        assert recovered == answer
        assert len(calls) == 2 and len(locks) == 1


def test_settled_paid_failure_resends_through_the_entry_as_a_new_billed_attempt(paid):
    """A settled failure holds no saved answer: recovery misses it, the
    reservation guard admits one new billed send, and the entry answers fresh."""
    path, _cfg, calls, _locks, _state, unit, _restart = paid
    with closing(Ledger(path)) as ledger:
        first = unit(ledger)
        with legacy_cloud_routes():
            reservation = first.reserve(
                first.client.body('synthetic prompt', first.selection['max_tokens'], None), 30)
        cloud_usage_record.record_result(ledger, reservation, {
            'model': reservation['model'], 'request_fp': reservation['request_fp'],
            'usage': {'input_tokens': 10, 'output_tokens': 2},
            'http_class': 'http_200', 'request_id': None, 'error_kind': 'contract_error'})
        assert calls == []
        with legacy_cloud_routes():
            answer = _ask(unit(ledger, owner='resend'))
        assert answer['text'] == '{"synthetic":"answer"}'
        assert 'reused_response' not in answer
        assert len(calls) == 1
        assert len(ledger.artifacts('cloud_usage_reserve')) == 2


@pytest.mark.parametrize('damage', ['answer', 'duplicate', 'unknown', 'missing_answer',
                                   'missing_receipt', 'missing_reservation', 'discarded', 'legacy', 'input', 'tokens'])
def test_invalid_or_different_paid_evidence_never_replays_or_resends(paid, damage):
    path, _cfg, calls, _locks, _state, unit, _restart = paid
    with closing(Ledger(path)) as ledger:
        with legacy_cloud_routes():
            _ask(unit(ledger, route='patient_context', purpose='quality_repair')
                 if damage == 'tokens' else unit(ledger))
        with ledger.db:
            if damage in ('answer', 'missing_answer'):
                content = '{}' if damage == 'missing_answer' else '{"text":"tampered","finish_reason":"stop"}'
                ledger.db.execute("UPDATE artifacts SET content=? WHERE kind='cloud_usage_result'", (content,))
            elif damage == 'duplicate':
                row = ledger.artifacts('cloud_usage_result')[0]
                ledger.artifact_add_tx('cloud_usage_result', row['content'], project_id=1, message_id=1,
                                       model=row['model'], meta=json.loads(row['meta']))
            elif damage == 'unknown':
                ledger.db.execute("UPDATE artifacts SET meta=json_set(meta,'$.http_class','transport',"
                                  "'$.error_kind','transport','$.usage',NULL) WHERE kind='cloud_usage_result'")
            elif damage == 'missing_receipt':
                ledger.db.execute("DELETE FROM artifacts WHERE kind='cloud_usage_result'")
            elif damage == 'missing_reservation':
                ledger.db.execute("DELETE FROM artifacts WHERE kind='cloud_usage_reserve'")
            elif damage == 'discarded':
                reservation = json.loads(ledger.artifacts('cloud_usage_reserve')[0]['meta'])
                ledger.db.execute('BEGIN')
                cloud_usage_record.record_disposition_tx(ledger, reservation, 'discarded_scope')
            elif damage == 'legacy':
                ledger.db.execute("UPDATE artifacts SET meta=json_remove(meta,'$.input_binding'),content='{}' "
                                  "WHERE kind IN ('cloud_usage_reserve','cloud_usage_result')")
    with closing(Ledger(path)) as ledger:
        if damage == 'tokens':
            # An output-envelope change for the SAME input does not bill the identical prompt
            # again: the settled paid answer is reused and validation decides whether it applies.
            answer = _ask(unit(ledger, binding='original-input',
                               route='patient_context', purpose='patient_context'), tokens=101)
            assert isinstance(answer, dict) and answer['reused_response'] is True
        elif damage == 'input':
            # An answer paid for an earlier input is never taken up by the current one
            # (cloud_policy contract): the send is refused as logically already settled
            # rather than resent, and no reuse happens either.
            with pytest.raises(cloud_client.CloudNotSent):
                _ask(unit(ledger, binding='changed'), tokens=100)
        else:
            with pytest.raises(cloud_client.CloudNotSent):
                _ask(unit(ledger), tokens=100)
        assert len(calls) == 1
        assert len(ledger.artifacts('cloud_usage_reserve')) == (0 if damage == 'missing_reservation' else 1)


def test_patient_input_recovery_binding_detects_aba_even_when_original_text_returns(paid):
    import mcs_queries
    import patient_context_refresh

    path, *_ = paid
    with closing(Ledger(path)) as ledger:
        def binding():
            return patient_context_refresh._cloud_input_binding(ledger.db, 1,
                {'scan_source_sig': 'same-input', 'contract': {'version': 'synthetic'}, 'route': {'provider': None},
                 'sources': list(mcs_queries.patient_context_sources(ledger.db, 1, hydrate=False))})
        original = binding()
        ledger.save_messages([_message(body='合成の変更後本文。')])
        ledger.save_messages([_message()])
        assert binding() != original


def test_scan_recovery_binding_detects_aba_of_its_own_source_and_ignores_other_sources(paid):
    import mcs_queries
    import patient_context_artifacts
    import patient_context_plan
    import patient_context_refresh_state

    path, *_ = paid
    with closing(Ledger(path)) as ledger:
        def binding():
            source = next(row for row in mcs_queries.patient_context_sources(ledger.db, 1, hydrate=False)
                          if row['message_id'] == 1)
            return patient_context_refresh_state._cloud_scan_binding(
                patient_context_plan.source_signature(source), {'version': 'synthetic'}, None,
                patient_context_artifacts.source_occurrence(ledger.db, 1, source))
        original = binding()
        # Another message of the patient is no part of this source's input.
        ledger.save_messages([_message(mid=2, body='合成の別の連絡。')])
        assert binding() == original
        ledger.save_messages([_message(body='合成の変更後本文。')])
        assert binding() != original
        ledger.save_messages([_message()])
        assert binding() != original


@pytest.mark.parametrize('denial', ['owner', 'updater', 'scope'])
def test_recovery_rechecks_current_adoption_authority(paid, denial):
    path, cfg, calls, _locks, state, unit, _restart = paid
    with closing(Ledger(path)) as ledger:
        with legacy_cloud_routes():
            _ask(unit(ledger))
    with closing(Ledger(path)) as ledger:
        provider = unit(ledger, owner='new')
        if denial == 'owner':
            state['current'] = False
        elif denial == 'updater':
            state['generation'] += 1
        else:
            cfg['cloud_llm']['project_ids'] = []
        with pytest.raises(cloud_inference.CloudFallback):
            _ask(provider)
        assert len(calls) == 1


def test_response_insert_failure_leaves_reservation_unknown_and_never_resends(paid):
    path, _cfg, calls, _locks, _state, unit, _restart = paid
    with closing(Ledger(path)) as ledger:
        ledger.db.execute("CREATE TRIGGER stop_result BEFORE INSERT ON artifacts "
                          "WHEN NEW.kind='cloud_usage_result' BEGIN SELECT RAISE(ABORT,'synthetic disk fault'); END")
        ledger.db.commit()
        with pytest.raises(cloud_inference.CloudFallback), legacy_cloud_routes():
            _ask(unit(ledger))
        assert len(ledger.artifacts('cloud_usage_reserve')) == 1
        assert not ledger.artifacts('cloud_usage_result')
        ledger.db.execute('DROP TRIGGER stop_result')
        ledger.db.commit()
    with closing(Ledger(path)) as ledger:
        with pytest.raises(cloud_client.CloudNotSent):
            _ask(unit(ledger, owner='new'))
        assert len(calls) == 1

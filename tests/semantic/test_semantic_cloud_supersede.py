"""Synthetic checks: a semantic member request the send path never sends again ends in local work."""
import json
import time

import pytest

import cloud_inference
import cloud_policy
import cloud_profile_contract
import cloud_request_guard
import cloud_usage_record
import semantic_transport as transport
from semantic_cloud_testkit import cloud as cloud, direct as direct, rows as rows
from test_cloud_response_recovery import legacy_cloud_routes
from test_semantic_cloud import _member_targets, _profile_body

STALE_AGE = 2 * cloud_request_guard.RESULT_STALE_MARGIN_S + 600


def _member_reservation(led, cfg, job, prompt, *, age=0):
    selection, errors = cloud_profile_contract.resolve_profile(cfg, route='semantic_backlog', purpose='backlog')
    assert not errors
    reserver = cloud_policy.usage_reserver(
        led, {'cloud_llm': cloud_inference.resolve_cloud_settings(cfg)},
        route='semantic_backlog', project_id=1, message_id=2,
        # the unit key the job's own transport uses (job id and payload generation)
        unit_key=f"semantic:{job['job_id']}:{json.loads(job['payload']).get('generation', '')}",
        owner={'semantic_target_id': 2, 'semantic_thread_root': 1},
        input_binding='ab' * 32, selection=selection)
    with legacy_cloud_routes():
        reservation = reserver(_profile_body(selection, prompt), 30)
    if age:
        with led.db:
            led.db.execute("UPDATE artifacts SET created_at=created_at-? WHERE kind='cloud_usage_reserve' "
                           "AND json_extract(meta,'$.reservation_id')=?", (age, reservation['reservation_id']))
    return reservation


def _dispositions(led):
    return [json.loads(row['meta']) for row in rows(led, 'cloud_usage_disposition')]


def _chat(led, cfg, job, prompt, local_fallback):
    with transport.inference_targets('synthetic-gen'):
        with transport.backlog_inference(led, cfg, job, time.monotonic() + 120, lambda: True, direct,
                                         local_fallback=local_fallback) as chat:
            transport.set_inference_target(2)
            # A closed route with no cloud owner hands the job to the processor's
            # ordinary local function rather than building a cloud transport.
            return local_fallback(prompt) if chat is None else chat(prompt)


def test_stale_missing_member_request_is_replaced_locally_once(cloud):
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    reservation = _member_reservation(led, cfg, job, 'synthetic member prompt', age=STALE_AGE)
    local = []

    def fallback(prompt, timeout=None):
        local.append(prompt)
        return '{"facts": []}'

    assert json.loads(_chat(led, cfg, job, 'synthetic member prompt', fallback)) == {'facts': []}
    assert local == ['synthetic member prompt'] and not calls
    ended = _dispositions(led)
    assert [(row['reservation_id'], row['disposition'], row['supersede_reason']) for row in ended] == [
        (reservation['reservation_id'], 'superseded_local', 'result_missing_stale')]
    # a later pass goes local again without a new receipt or any send
    assert json.loads(_chat(led, cfg, job, 'synthetic member prompt', fallback)) == {'facts': []}
    assert len(local) == 2 and not calls and len(_dispositions(led)) == 1
    assert len(rows(led, 'cloud_usage_reserve')) == 1 and not rows(led, 'cloud_usage_result')


def test_local_fallback_receives_the_summary_output_cap(cloud):
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    _member_reservation(led, cfg, job, 'synthetic member prompt', age=STALE_AGE)
    seen = []

    def fallback(prompt, timeout=None, max_tokens=None):
        seen.append(max_tokens)
        return '{"facts": []}'

    with transport.inference_targets('synthetic-gen'):
        with transport.backlog_inference(led, cfg, job, time.monotonic() + 120, lambda: True, direct,
                                         local_fallback=fallback) as chat:
            transport.set_inference_target(2)
            assert chat('synthetic member prompt', max_tokens=transport.LLM_SUMMARY_MAX_TOKENS) == '{"facts": []}'
    assert seen == [transport.LLM_SUMMARY_MAX_TOKENS] and not calls


def test_missing_key_replaces_settled_member_request_locally(cloud, monkeypatch):
    """LP4 reproduction inverted: an owned member no longer waits forever after key removal."""
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    reservation = _member_reservation(led, cfg, job, 'synthetic member prompt')
    cloud_usage_record.record_result(led, reservation, {
        'model': reservation['model'], 'request_fp': reservation['request_fp'],
        'usage': {'input_tokens': 10, 'output_tokens': 2}, 'http_class': 'http_200',
        'request_id': 'req_synthetic', 'error_kind': None})
    monkeypatch.setattr(cloud_policy, 'api_key', lambda *args: None)
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *args: None)
    monkeypatch.setattr(cloud_policy, 'private_env_problem', lambda *args: 'key_missing')
    local = []

    def fallback(prompt, timeout=None):
        local.append(prompt)
        return '{"facts": []}'

    assert json.loads(_chat(led, cfg, job, 'synthetic member prompt', fallback)) == {'facts': []}
    assert local == ['synthetic member prompt'] and not calls
    assert [(row['reservation_id'], row['disposition'], row['supersede_reason']) for row in _dispositions(led)] == [
        (reservation['reservation_id'], 'superseded_local', 'cloud_lost')]


def test_expired_period_replaces_settled_member_request_locally(cloud):
    """LP4: an expired cloud period ends an owned member instead of holding it forever."""
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    reservation = _member_reservation(led, cfg, job, 'synthetic member prompt')
    cloud_usage_record.record_result(led, reservation, {
        'model': reservation['model'], 'request_fp': reservation['request_fp'],
        'usage': {'input_tokens': 10, 'output_tokens': 2}, 'http_class': 'http_200',
        'request_id': 'req_synthetic', 'error_kind': None})
    cfg['cloud_llm']['until'] = '2000-01-01T00:00:00+00:00'
    local = []

    def fallback(prompt, timeout=None):
        local.append(prompt)
        return '{"facts": []}'

    assert json.loads(_chat(led, cfg, job, 'synthetic member prompt', fallback)) == {'facts': []}
    assert local == ['synthetic member prompt'] and not calls
    assert [(row['reservation_id'], row['disposition'], row['supersede_reason']) for row in _dispositions(led)] == [
        (reservation['reservation_id'], 'superseded_local', 'cloud_lost')]


def test_missing_key_keeps_young_missing_member_request_held(cloud, monkeypatch):
    """LP4: only an unknown paid result continues to hold after the cloud is terminally lost."""
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    _member_reservation(led, cfg, job, 'synthetic member prompt')
    monkeypatch.setattr(cloud_policy, 'api_key', lambda *args: None)
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *args: None)
    monkeypatch.setattr(cloud_policy, 'private_env_problem', lambda *args: 'key_missing')
    local = []
    with pytest.raises(transport.runtime.LLMNotSent, match='cloud_unit_unresolved'):
        _chat(led, cfg, job, 'synthetic member prompt', lambda p, timeout=None: local.append(p))
    assert not local and not calls and not _dispositions(led)


def test_young_missing_member_request_still_holds(cloud):
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    _member_reservation(led, cfg, job, 'synthetic member prompt')
    local = []
    with pytest.raises(transport.runtime.LLMNotSent, match='cloud_unit_unresolved'):
        _chat(led, cfg, job, 'synthetic member prompt', lambda p, timeout=None: local.append(p))
    assert not local and not calls and not _dispositions(led)


def test_another_live_member_request_keeps_the_hold_after_the_replacement(cloud):
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    _member_reservation(led, cfg, job, 'synthetic member prompt', age=STALE_AGE)
    _member_reservation(led, cfg, job, 'synthetic other member prompt')     # young, different prompt
    local = []
    with pytest.raises(transport.runtime.LLMNotSent, match='cloud_unit_unresolved'):
        _chat(led, cfg, job, 'synthetic member prompt', lambda p, timeout=None: local.append(p))
    # the stale request is ended, but the live one still owns the member
    assert [row['supersede_reason'] for row in _dispositions(led)] == ['result_missing_stale']
    assert not local and not calls


def test_cloud_only_lane_records_the_replacement_and_leaves_the_job_to_a_local_lane(cloud):
    led, cfg, job, calls = cloud
    _member_targets(led, job)
    _member_reservation(led, cfg, job, 'synthetic member prompt', age=STALE_AGE)
    # the cloud-only lane runs only while the send route is open
    with legacy_cloud_routes(), pytest.raises(transport.runtime.LLMNotSent, match='cloud_superseded_local'):
        _chat(led, cfg, job, 'synthetic member prompt', None)
    assert [row['supersede_reason'] for row in _dispositions(led)] == ['result_missing_stale']
    # again on the next pass: no new row, no send, the same hand-over
    with legacy_cloud_routes(), pytest.raises(transport.runtime.LLMNotSent, match='cloud_superseded_local'):
        _chat(led, cfg, job, 'synthetic member prompt', None)
    assert len(_dispositions(led)) == 1 and not calls

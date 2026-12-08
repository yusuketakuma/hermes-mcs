"""Provision private Slack channels only for a durable explicit setup request."""
from __future__ import annotations

import asyncio
import time

import config_edit
import slack_channel_setup as setup
import slack_summary_channel as summary_channel
from .wire import single_attempt


def _payload(value):
    data = getattr(value, 'data', value)
    return data if isinstance(data, dict) else {}


async def _call(client, method, **kwargs):
    try:
        response = _payload(await getattr(client, method)(**kwargs))
    except Exception as error:
        response = _payload(getattr(error, 'response', {}))
        if not response:
            return {'ok': False, 'error': 'response_unknown'}
    return response


def channel_ext_shared(value) -> bool:
    """Slack Connect or Enterprise Grid cross-workspace shared channel."""
    return isinstance(value, dict) and (
        value.get('is_shared') is True or value.get('is_ext_shared') is True)


def _channel(value, channel_id, user, *, private=True):
    return (isinstance(value, dict) and value.get('id') == channel_id
            and (not private or value.get('is_private') is True)
            and value.get('is_archived') is False
            and value.get('is_member') is True
            and not channel_ext_shared(value)
            and bool(user))


async def _verified_identity(client, binding):
    """``(identity, None)`` of the binding's own bot, or ``(None, reason)``."""
    identity = await _call(client, 'auth_test')
    if (identity.get('ok') is not True or identity.get('team_id') != binding['team_id']
            or not identity.get('bot_id') or not identity.get('user_id')):
        return None, 'slack_setup_identity_unverified'
    bot = await _call(client, 'bots_info', bot=identity['bot_id'])
    if (bot.get('ok') is not True or (bot.get('bot') or {}).get('app_id') != binding['application_id']
            or (bot.get('bot') or {}).get('id') != identity['bot_id']
            or (bot.get('bot') or {}).get('deleted') is not False):
        return None, 'slack_setup_identity_unverified'
    return identity, None


async def _provision(client, state, record, users, identity, binding, deadline, persist):
    """Create (once) and verify one channel record of ``state``, inviting the operators.

    Every external write is preceded by a persisted marker, so an unknown
    outcome is never repeated. False when the intent stopped; the reason is
    already saved."""
    def stop(value, reason):
        state.update(state=value, reason=reason)
        persist()
        return False
    if record['state'] == 'pending':
        record['state'] = 'creating'
        persist()  # write-before-send: unknown never creates again
        response = await _call(client, 'conversations_create', name=record['name'], is_private=True)
        channel = response.get('channel') or {}
        if response.get('ok') is not True or not channel.get('id'):
            error = response.get('error')
            # only an explicit refusal is blocked; anything else may have created the channel
            refused = response.get('ok') is False and isinstance(error, str) and error not in ('', 'response_unknown')
            record['state'] = 'blocked' if refused else 'unknown'
            if record['state'] == 'blocked':
                record['create_error'] = response.get('error')
            return stop(record['state'], 'slack_setup_scope_required' if response.get('error') == 'missing_scope'
                        else 'slack_setup_name_conflict' if response.get('error') == 'name_taken'
                        else 'slack_setup_create_unverified')
        record.update(id=channel['id'], state='created', create_receipt={
            'request_id': state['request_id'], 'channel_id': channel['id'],
            'team_id': binding['team_id'], 'bot_id': identity['bot_id']})
        persist()
    if not record.get('id') and record['state'] == 'blocked':
        return False
    if not record.get('id'):
        return stop('unknown', 'slack_setup_create_unverified')
    response = await _call(client, 'conversations_info', channel=record['id'])
    if response.get('ok') is not True or not _channel(
            response.get('channel'), record['id'], identity['user_id'],
            private=bool(record.get('create_receipt'))):
        return stop('blocked', 'slack_setup_channel_unverified')
    if record.get('create_receipt'):
        if record['create_receipt']['bot_id'] != identity['bot_id']:
            raise ValueError('slack_setup_identity_changed')
        # Membership is reconciled before any invite, including after a lost response.
        found, cursor, complete = set(), None, False
        for _ in range(20):
            if time.monotonic() >= deadline:
                raise ValueError('slack_setup_deadline')
            response = await _call(client, 'conversations_members', channel=record['id'], limit=200,
                                   **({'cursor': cursor} if cursor else {}))
            if response.get('ok') is not True or not isinstance(response.get('members'), list):
                break
            found.update(response['members'])
            cursor = (response.get('response_metadata') or {}).get('next_cursor')
            if not cursor:
                complete = True
                break
        if not complete:
            return stop('blocked', 'slack_setup_members_unverified')
        missing = sorted(set(users) - found)
        if missing:
            if record.get('invite_state') == 'sending':
                return stop('unknown', 'slack_setup_invite_unverified')
            record['invite_state'] = 'sending'
            persist()
            response = await _call(client, 'conversations_invite', channel=record['id'], users=','.join(missing))
            if response.get('ok') is not True:
                return stop('unknown', 'slack_setup_invite_unverified')
        record['invite_state'] = 'confirmed'
    record['state'] = 'verified'
    persist()
    return True


def _single_attempt(client, state, persist):
    # The pinned SDK client retries internally by default, which would
    # bypass write-before-send. Only a verified single-attempt copy may
    # perform the bootstrap writes; the shared client stays unchanged.
    sender = single_attempt(client)
    if sender is None:
        state.update(state='blocked', reason='slack_setup_client_unverified')
        persist()
    return sender


async def _consume(root, client, binding):
    """Use the caller-owned native client; never allocate credentials or another client."""
    with config_edit._edit_lock(str(setup.path(root))):
        state = setup.read(root)
        if state is None or state.get('state') in ('verified', 'applied'):
            return state
        plan = state.get('plan', {})
        if binding != plan.get('binding'):
            return {'state': 'blocked', 'reason': 'slack_setup_binding_mismatch'}
        persist = lambda: setup.save(root, state)  # noqa: E731
        client = _single_attempt(client, state, persist)
        if client is None:
            return state
        identity, problem = await _verified_identity(client, binding)
        if problem:
            state.update(state='blocked', reason=problem)
            persist()
            return state
        deadline = time.monotonic() + 40
        for role in ('patient', 'system'):
            if time.monotonic() >= deadline:
                raise ValueError('slack_setup_deadline')
            if not await _provision(client, state, state['roles'][role], plan['users'], identity, binding,
                                    deadline, persist):
                return state
        if state['roles']['patient']['id'] == state['roles']['system']['id']:
            state.update(state='blocked', reason='slack_setup_channels_not_distinct')
        else:
            state.update(state='verified', reason=None)
        persist()
        return state


async def _consume_summary(root, client, binding):
    """Create the まとめ配信 channel of a pending request, after the patient and system channels."""
    with config_edit._edit_lock(str(summary_channel.path(root))):
        state = summary_channel.read(root)
        if state is None or state.get('state') != 'pending':
            return state
        if binding != state['binding']:
            return {'state': 'blocked', 'reason': 'slack_setup_binding_mismatch'}
        persist = lambda: summary_channel.save(root, state)  # noqa: E731
        client = _single_attempt(client, state, persist)
        if client is None:
            return state
        identity, problem = await _verified_identity(client, binding)
        if problem:
            state.update(state='blocked', reason=problem)
            persist()
            return state
        if await _provision(client, state, state['record'], state['users'], identity, binding,
                            time.monotonic() + 40, persist):
            state.update(state='verified', reason=None)
            persist()
        return state


def _mark_unknown(module, root, records, *, only_after_a_write=False):
    with config_edit._edit_lock(str(module.path(root))):
        state = module.read(root)
        if state and state.get('state') not in ('verified', 'applied'):
            if only_after_a_write and all(record['state'] == 'pending' for record in records(state)):
                return          # nothing was sent: the next start asks again
            for record in records(state):
                if record['state'] == 'creating':
                    record['state'] = 'unknown'
            state.update(state='unknown', reason='slack_setup_response_unknown')
            module.save(root, state)


async def consume(root, client, binding):
    """Bound each bootstrap and preserve any interrupted external write as unknown.

    The まとめ配信 channel is created only once the patient and system
    channels need nothing more."""
    try:
        state = await asyncio.wait_for(_consume(root, client, binding), timeout=45)
    except (asyncio.CancelledError, TimeoutError):
        _mark_unknown(setup, root, lambda state: state['roles'].values())
        raise
    if state is not None and state.get('state') not in ('verified', 'applied'):
        return state
    try:
        await asyncio.wait_for(_consume_summary(root, client, binding), timeout=45)
    except (asyncio.CancelledError, TimeoutError):
        _mark_unknown(summary_channel, root, lambda state: [state['record']], only_after_a_write=True)
        raise
    return state

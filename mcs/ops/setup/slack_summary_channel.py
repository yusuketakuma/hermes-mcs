"""まとめ配信の Slack チャンネルを、設定で作成を頼まれたときだけ1回作り、作成の記録を残す。

``periodic_summary.target = "slack:new"`` is the explicit request. The
request becomes a private intent file beside the patient/system channel
intent (``slack_channel_setup``) and is consumed by the same native owner
(``adapters.slack.provision``): the Hermes gateway's own Slack client, or
the standalone SDK owner. The channel is private, created by the binding's
bot, and the configured operators are invited. Only after the receipt is
verified does the setup save the channel ID as ``periodic_summary.target``.

The patient and system channel intent is never changed here, so a blocked
summary channel cannot hold the patient notifications.
"""
from __future__ import annotations

from copy import deepcopy
import json
import re
import uuid

import config_edit
import safe_io
import slack_channel_setup as channels

NAME = 'mcs-matome'      # Slack API names allow only lowercase letters, digits, - and _
REQUEST = 'slack:new'
_ID = r'[CG][A-Z0-9]{8,}'


def requested(cfg) -> bool:
    """Whether the operator asked setup to create the summary channel."""
    block = (cfg or {}).get('periodic_summary')
    return isinstance(block, dict) and block.get('enabled') is True and block.get('target') == REQUEST


def completes_connection(cfg) -> bool:
    """Whether the requested channel is also the Slack connection's only channel (Slack carries only the
    summary), so setup must create it before the first save: the connection is incomplete without its ID."""
    notify = (cfg or {}).get('notify') or {}
    scope = notify.get('slack') if isinstance(notify, dict) else None
    slack_elsewhere = notify.get('interactive') == 'slack' or any(
        isinstance(t, str) and t.startswith('slack:') for t in (cfg.get('notify_target'), cfg.get('notify_system_target')))
    return requested(cfg) and isinstance(scope, dict) and not scope.get('channel_id') and not slack_elsewhere


def path(root):
    return channels.path(root).with_name('slack-summary-channel.json')


def _validate(root, state):
    try:
        if (not isinstance(state, dict) or state.get('version') != 1
                or set(state) - {'version', 'root', 'request_id', 'binding', 'users', 'runtime_mode',
                                 'record', 'state', 'reason'}
                or state['root'] != str(channels._root(root))
                or str(uuid.UUID(state['request_id'])) != state['request_id']
                or state['state'] not in ('pending', 'blocked', 'unknown', 'verified', 'applied')
                or state['runtime_mode'] not in ('hermes', 'standalone')
                or state.get('reason') is not None and not isinstance(state['reason'], str)):
            raise ValueError
        binding, users = state['binding'], state['users']
        if (set(binding) != {'team_id', 'application_id', 'profile'}
                or not re.fullmatch(r'T[A-Z0-9]{8,}', binding['team_id'])
                or not re.fullmatch(r'A[A-Z0-9]{8,}', binding['application_id'])
                or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', binding['profile'])):
            raise ValueError
        if (not isinstance(users, list) or not users or len(users) > 100 or users != sorted(set(users))
                or any(not re.fullmatch(r'[UW][A-Z0-9]{8,}', user) for user in users)):
            raise ValueError
        record = state['record']
        if (set(record) - {'name', 'id', 'state', 'create_receipt', 'invite_state', 'create_error'}
                or record['name'] != NAME
                or record['state'] not in ('pending', 'creating', 'created', 'unknown', 'blocked', 'verified')
                or record.get('invite_state') not in (None, 'sending', 'confirmed')
                or record.get('create_error') is not None and not isinstance(record['create_error'], str)):
            raise ValueError
        channel_id, receipt = record['id'], record.get('create_receipt')
        if channel_id is None:
            if receipt is not None:
                raise ValueError
        elif (not re.fullmatch(_ID, channel_id) or not isinstance(receipt, dict)
                or set(receipt) != {'request_id', 'channel_id', 'team_id', 'bot_id'}
                or receipt['request_id'] != state['request_id'] or receipt['channel_id'] != channel_id
                or receipt['team_id'] != binding['team_id'] or not re.fullmatch(r'B[A-Z0-9]{8,}', receipt['bot_id'])):
            raise ValueError
        if state['state'] in ('verified', 'applied') and (
                not channel_id or record['state'] != 'verified' or record.get('invite_state') != 'confirmed'):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError('slack_setup_state_unverified') from None
    return state


def read(root):
    try:
        state = json.loads(safe_io.read_private_bytes(path(root)))
    except FileNotFoundError:
        return None
    return _validate(root, state)


def save(root, state):
    _validate(root, state)
    safe_io.atomic_write(str(path(root)), lambda stream: stream.write(
        json.dumps(state, sort_keys=True, ensure_ascii=False, allow_nan=False) + '\n'), mode=0o600)


def _rearmable(state) -> bool:
    """A blocked request that sent nothing (a refused create, or a check that failed before any write)
    is asked again from the current config by an explicit rerun. An unknown outcome never is:
    someone checks Slack and sets the channel ID instead."""
    record = state['record']
    return state['state'] == 'blocked' and record['id'] is None and record['state'] in ('pending', 'blocked')


def _unsent(state) -> bool:
    """A pending request whose create was never sent (the owner holds the lock while it sends)."""
    return state['state'] == 'pending' and state['record']['state'] == 'pending'


def _reverifiable(state) -> bool:
    """A created channel whose check stopped at a read (the channel or its members). An explicit rerun
    reads again: the record keeps its ID, so no second create is sent."""
    return (state['state'] == 'blocked' and state['record']['id'] is not None
            and state.get('reason') in ('slack_setup_channel_unverified', 'slack_setup_members_unverified'))


def prepare(root, cfg):
    """The intent for a requested summary channel: resumed, reused once created, or new. A request
    that sent nothing is rebuilt from the current config, so it never invites operators since removed."""
    if not requested(cfg):
        return None
    state = read(root)
    if state is not None and not _rearmable(state) and not _unsent(state) and not _reverifiable(state):
        return state                # resumed, held, or an existing channel to point at again
    # only the Slack connection is needed, whatever the patient and system routes are
    binding, users = channels.identity(cfg)
    wanted = {'binding': binding, 'users': users, 'runtime_mode': cfg.get('runtime_mode', 'hermes')}
    path(root).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with config_edit._edit_lock(str(path(root))):
        state = read(root)
        if state is not None and _reverifiable(state):
            # the same connection and operators only: the channel was made and invited for those
            if all(state[key] == value for key, value in wanted.items()):
                state.update(state='pending', reason=None)
                save(root, state)
            return state
        if state is not None and not _rearmable(state) and not (
                _unsent(state) and any(state[key] != value for key, value in wanted.items())):
            return state
        state = {'version': 1, 'root': str(channels._root(root)), 'request_id': str(uuid.uuid4()),
                 **wanted, 'record': {'name': NAME, 'id': None, 'state': 'pending'},
                 'state': 'pending', 'reason': None}
        save(root, state)
        return state


def candidate(root, cfg):
    """``cfg`` with the verified channel as the summary target."""
    state = read(root)
    if state is None or state['state'] not in ('verified', 'applied'):
        raise ValueError('slack_setup_not_ready_or_config_changed')
    if _binding(cfg) != state['binding']:
        raise ValueError('slack_setup_binding_mismatch')    # made by another Slack connection
    result = deepcopy(cfg)
    result['periodic_summary']['target'] = 'slack:' + state['record']['id']
    # The connection schema requires a channel ID even when Slack carries only the summary. A Slack
    # connection that also carries cards or patient text keeps its own channel: it is never filled here.
    if completes_connection(cfg):
        result['notify']['slack']['channel_id'] = state['record']['id']
    return result


def applied(root, saved):
    """Record that the saved config points at the created channel."""
    with config_edit._edit_lock(str(path(root))):
        state = read(root)
        if state is None or state['state'] != 'verified':
            return
        if ((saved.get('periodic_summary') or {}).get('target') != 'slack:' + state['record']['id']):
            raise ValueError('slack_setup_saved_config_mismatch')
        state['state'] = 'applied'
        save(root, state)


def _wire(cfg, binding, setup_args=None) -> bool:
    """The Hermes connection wiring the gateway's Slack owner needs; the card allowlists keep their
    current values (the invited operators are not granted card operations here)."""
    from types import SimpleNamespace
    import setup_integration
    # the first setup keeps its own interactive mode, so missing tokens are asked for like any other
    args = SimpleNamespace(yes=getattr(setup_args, 'yes', True), plugin_profile=binding['profile'], plugin_user_ids=None,
                           plugin_chat_ids=None, plugin_role_ids=None, plugin_project_ids=None)
    if (cfg.get('notify') or {}).get('interactive') == 'slack':
        return setup_integration._apply_plugin_integration(cfg, args)
    return setup_integration._apply_slack_text_bootstrap(cfg, args, binding)


def run_setup(root, cfg, setup_args=None):
    """Create the requested channel through the native owner and return the config that points at it.
    ``setup_args`` is the first setup's arguments when it runs before any connection was wired."""
    import time
    import mcs_util
    import service_management
    state = prepare(root, cfg)
    if state is None:
        return cfg
    if state['state'] in ('blocked', 'unknown'):
        raise ValueError(state.get('reason') or 'slack_setup_unverified')
    if state['state'] == 'pending':
        binding = state['binding']
        if state['runtime_mode'] == 'standalone':
            from adapters.slack.standalone import setup_channels
            if setup_args is not None:
                import setup_integration
                if not setup_integration._apply_plugin_integration(cfg, setup_args):
                    raise ValueError('slack_setup_credentials_or_scope_required')
            setup_channels(root, binding)
        else:
            # The gateway's Slack owner consumes pending intents when it starts.
            if not _wire(cfg, binding, setup_args):
                raise ValueError('slack_setup_credentials_or_scope_required')
            exe = mcs_util.hermes_exe(cfg)
            result = service_management.hermes_cli(exe, binding['profile'], 'gateway', 'status')
            for command in (('restart',) if result is not None and result.returncode == 0 else ('install', 'start')):
                result = service_management.hermes_cli(exe, binding['profile'], 'gateway', command)
                if result is None or result.returncode:
                    raise ValueError('slack_setup_gateway_unavailable')
            deadline = time.monotonic() + 55
            while time.monotonic() < deadline:
                current = read(root)
                if current and current['state'] != 'pending':
                    break
                time.sleep(0.25)
            else:
                raise ValueError('slack_setup_receipt_pending')
        state = read(root)
        if state is None or state['state'] in ('blocked', 'unknown', 'pending'):
            raise ValueError((state or {}).get('reason') or 'slack_setup_unverified')
    return candidate(root, cfg)


def _binding(cfg):
    """The configured Slack team/application/profile, spelled as the request records it."""
    notify = cfg.get('notify') if isinstance(cfg.get('notify'), dict) else {}
    scope = notify.get('slack') if isinstance(notify.get('slack'), dict) else {}
    return {'team_id': scope.get('team_id'), 'application_id': scope.get('application_id'),
            'profile': channels.binding_profile(cfg)}


def send_profile(root, cfg, destination):
    """The binding profile that must send to the created channel; None for a channel this setup did not create.

    The channel's creator bot is a member whatever happened to the invites, so a channel ID the
    operator set by hand after an unknown outcome, or a channel created in the other runtime, is
    served as long as the configured Slack team/application/profile is still the creator's. A
    blocked record (the channel failed its own checks) is never served."""
    state = read(root)
    if state is None or state['record']['id'] is None or destination != 'slack:' + state['record']['id']:
        return None
    binding = _binding(cfg)
    # a blocked record failed a check of the channel itself (private, not archived, not shared)
    if state['state'] in ('pending', 'blocked') or binding != state['binding']:
        raise ValueError('slack_setup_summary_profile_unverified')
    return binding['profile']

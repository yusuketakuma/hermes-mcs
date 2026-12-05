"""Persist explicit Slack channel setup requests without changing patient routes."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
import stat
from pathlib import Path
import re
import uuid

import config_edit
import safe_io

_ID = re.compile(r'[A-Z][A-Z0-9]{8,}')


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _root(root):
    # install.sh supports a linked ~/.mcs; residents see the link, setup the target.
    return Path(root).absolute().resolve()


def path(root):
    root = _root(root)
    for directory in (root, root / 'data'):
        if not directory.exists():
            continue
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o022):
            raise ValueError('slack_setup_root_unverified')
    return root / 'data' / 'slack-channel-setup.json'


def _validate(root, state):
    try:
        if (not isinstance(state, dict) or type(state.get('version')) is not int or state['version'] != 1
                or state.get('root') != str(_root(root))
                or str(uuid.UUID(state['request_id'])) != state['request_id']
                or state.get('state') not in ('pending', 'blocked', 'unknown', 'verified', 'applied')):
            raise ValueError
        if set(state) - {'version', 'root', 'request_id', 'plan_hash', 'plan', 'roles',
                         'state', 'reason', 'candidate_hash', 'applied_hash', 'worker_ready',
                         'flags_ready', 'rebase'}:
            raise ValueError
        if 'candidate_hash' in state and (state['state'] not in ('verified', 'applied')
                or not re.fullmatch(r'[0-9a-f]{64}', state['candidate_hash'])
                or state['state'] == 'applied' and state['candidate_hash'] != state.get('applied_hash')):
            raise ValueError
        if 'worker_ready' in state and (type(state['worker_ready']) is not bool or state['state'] != 'applied'):
            raise ValueError
        if 'flags_ready' in state and (type(state['flags_ready']) is not bool
                                       or state['state'] != 'applied'):
            raise ValueError
        if state['state'] == 'applied' and not re.fullmatch(r'[0-9a-f]{64}', state.get('applied_hash', '')):
            raise ValueError
        planned = state['plan']
        plan_keys = {'binding', 'users', 'roles', 'base_hash', 'runtime_mode'}
        if set(planned) == plan_keys | {'surfaces'}:
            surfaces = planned.get('surfaces')
            if (not isinstance(surfaces, dict) or set(surfaces) != {'text', 'card'}
                    or not all(type(value) is bool for value in surfaces.values())
                    or not any(surfaces.values())):
                raise ValueError
        elif set(planned) != plan_keys:
            raise ValueError
        if state['plan_hash'] != _hash(planned) or not re.fullmatch(r'[0-9a-f]{64}', planned['base_hash']):
            raise ValueError
        history = state.get('rebase', [])
        if (not isinstance(history, list)
                or any(not isinstance(entry, dict) or set(entry) != {'plan_hash', 'base_hash'}
                       or not re.fullmatch(r'[0-9a-f]{64}', entry['plan_hash'])
                       or not re.fullmatch(r'[0-9a-f]{64}', entry['base_hash'])
                       or _hash({**planned, 'base_hash': entry['base_hash']}) != entry['plan_hash']
                       for entry in history)):
            raise ValueError
        binding = planned['binding']
        if (set(binding) != {'team_id', 'application_id', 'profile'}
                or not re.fullmatch(r'T[A-Z0-9]{8,}', binding['team_id'])
                or not re.fullmatch(r'A[A-Z0-9]{8,}', binding['application_id'])
                or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', binding['profile'])
                or planned['runtime_mode'] not in ('hermes', 'standalone')):
            raise ValueError
        users = planned['users']
        if (not isinstance(users, list) or not users or len(users) > 100
                or users != sorted(set(users))
                or any(not re.fullmatch(r'[UW][A-Z0-9]{8,}', user) for user in users)):
            raise ValueError
        if set(planned['roles']) != {'patient', 'system'} or set(state['roles']) != {'patient', 'system'}:
            raise ValueError
        for role, name in (('patient', 'mcs'), ('system', 'mcslog')):
            original, record = planned['roles'][role], state['roles'][role]
            if (set(original) != {'name', 'id', 'state'} or original['name'] != name
                    or record['name'] != name or record['state'] not in
                    ('pending', 'existing', 'creating', 'created', 'unknown', 'blocked', 'verified')):
                raise ValueError
            original_id, channel_id = original['id'], record['id']
            if original_id is not None:
                if (not re.fullmatch(r'[CG][A-Z0-9]{8,}', original_id)
                        or original['state'] != 'existing' or channel_id != original_id
                        or record.get('create_receipt') is not None):
                    raise ValueError
            elif original['state'] != 'pending':
                raise ValueError
            if channel_id is not None and not re.fullmatch(r'[CG][A-Z0-9]{8,}', channel_id):
                raise ValueError
            receipt = record.get('create_receipt')
            if channel_id is not None and original_id is None:
                if (not isinstance(receipt, dict) or set(receipt) != {'request_id', 'channel_id', 'team_id', 'bot_id'}
                        or receipt['request_id'] != state['request_id'] or receipt['channel_id'] != channel_id
                        or receipt['team_id'] != binding['team_id'] or not re.fullmatch(r'B[A-Z0-9]{8,}', receipt['bot_id'])):
                    raise ValueError
            elif receipt is not None:
                raise ValueError
            if set(record) - {'name', 'id', 'state', 'create_receipt', 'invite_state', 'create_error'}:
                raise ValueError
            if record.get('invite_state') not in (None, 'sending', 'confirmed'):
                raise ValueError
            if record.get('create_error') is not None and not isinstance(record['create_error'], str):
                raise ValueError
            if state['state'] in ('verified', 'applied') and (
                    not channel_id or record['state'] != 'verified'
                    or receipt is not None and record.get('invite_state') != 'confirmed'):
                raise ValueError
        if state['state'] in ('verified', 'applied') and state['roles']['patient']['id'] == state['roles']['system']['id']:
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


def _plan_surfaces(plan):
    """v1 plans predating the discriminator are card-only by construction."""
    surfaces = plan.get('surfaces') if isinstance(plan, dict) else None
    if surfaces is None:
        return {'text': False, 'card': True}
    return surfaces


def _legacy_plan_match(planned, desired, cfg):
    """Resume a v1 plan only when every recorded requirement still matches.

    v1 plans carry no surfaces key and existed only for card-enabled
    requests (required() then meant interactive=slack). base_hash proves
    the config is unchanged, so the same request may also carry an
    existing concrete slack text target the v1 roles already covered.
    Any semantic drift keeps the existing-intent refusal."""
    keys = ('binding', 'users', 'roles', 'base_hash', 'runtime_mode')
    if 'surfaces' in planned or not all(
            planned.get(key) == desired.get(key) for key in keys):
        return False
    surfaces = desired['surfaces']
    if surfaces['card'] is not True:
        return False
    if surfaces['text']:
        # v1 predates 'slack:new': a text surface it could cover is only
        # a concrete existing channel, never a create request.
        target = cfg.get('notify_target')
        return (isinstance(target, str)
                and re.fullmatch(r'slack:[CG][A-Z0-9]{8,}', target) is not None)
    return True


def _rebase_allowed(state, desired, cfg):
    """A scope-blocked intent may rebind only to a verifiably identical request.

    Every declared requirement must match exactly except base_hash, no
    role record may carry a receipt, a sending invite or unresolved
    work, and the drifted config must still pass the settings checks."""
    if (state.get('state') != 'blocked'
            or state.get('reason') != 'slack_setup_scope_required'):
        return False
    planned = state['plan']
    if (set(planned) != set(desired)
            or any(planned[key] != desired[key] for key in desired if key != 'base_hash')):
        return False
    for role, record in state['roles'].items():
        record_state = record['state']
        if (record.get('create_receipt') is not None
                or record.get('invite_state') == 'sending'
                or record_state in ('unknown', 'creating', 'created')):
            return False
        if record_state == 'verified':
            original_id = planned['roles'][role].get('id')
            if not original_id or record['id'] != original_id:
                return False
        if (record_state == 'blocked'
                and (record['id'] is not None or record.get('create_error') != 'missing_scope')):
            return False
    errors, _ = preflight_errors(cfg)
    return not errors


def _created_channel_profile(root, cfg, destination, role, configured_key):
    """Resolve only a created channel's verified serving profile.

    Returns None for destinations this setup did not create (the caller's
    legacy profile path stays). A created destination whose evidence is
    absent or inconsistent raises so the sender fails before any HTTP
    call instead of falling back to an unverified profile."""
    state = read(root)
    if state is None:
        return None
    record = state['roles'][role]
    if not record.get('create_receipt') or destination != 'slack:' + record['id']:
        return None
    if state['state'] != 'applied':
        raise ValueError('slack_setup_' + role + '_profile_unverified')
    notify = cfg.get('notify')
    scope = notify.get('slack') if isinstance(notify, dict) else None
    binding = ({key: scope.get(key) for key in ('team_id', 'application_id', 'profile')}
               if isinstance(scope, dict) else None)
    configured = cfg.get(configured_key)
    if (not isinstance(configured, str) or configured.strip() != destination
            or state['plan']['runtime_mode'] != 'hermes'
            or binding != state['plan']['binding']
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', binding['profile'])):
        raise ValueError('slack_setup_' + role + '_profile_unverified')
    return binding['profile']


def system_send_profile(root, cfg, destination):
    """Resolve only a created system channel's verified serving profile."""
    return _created_channel_profile(root, cfg, destination, 'system', 'notify_system_target')


def patient_send_profile(root, cfg, destination):
    """Resolve only a created patient channel's verified serving profile."""
    return _created_channel_profile(root, cfg, destination, 'patient', 'notify_target')


def save(root, state):
    _validate(root, state)
    safe_io.atomic_write(str(path(root)), lambda stream: stream.write(
        json.dumps(state, sort_keys=True, ensure_ascii=False, allow_nan=False) + '\n'), mode=0o600)


@contextmanager
def _set_aside(current, kept):
    """Move the held intent aside; put it back unless the receipt commits."""
    os.replace(current, kept)
    try:
        yield
    except BaseException:
        os.replace(kept, current)
        raise


def discard_hold_tx(db, req, filesystem_changes):
    """Human-approved discard of a blocked/unknown channel intent (IA-033).

    Bound to the hold's request_id. The record is kept beside the live path as
    evidence, never deleted; a later setup plans afresh, and Slack's unique
    channel names refuse a second channel of the same name."""
    if filesystem_changes is None:
        raise RuntimeError('slack_setup_transaction_scope_required')
    main = db.execute('PRAGMA database_list').fetchone()['file']
    if not main:
        return 'slack_setup_no_data_dir', {}
    root = Path(os.path.abspath(main)).parent.parent
    try:
        live = path(root)
        filesystem_changes.enter_context(config_edit._edit_lock(str(live)))
        state = read(root)
    except ValueError as error:
        return str(error), {}
    if state is None:
        return 'slack_setup_hold_missing', {}
    if state['request_id'] != req['request_id']:
        return 'slack_setup_hold_changed', {}
    if state['state'] not in ('blocked', 'unknown'):
        return 'slack_setup_not_held', {}
    kept = live.with_name('slack-channel-setup.discarded-' + state['request_id'] + '.json')
    if os.path.lexists(kept):
        return 'slack_setup_discard_exists', {}
    try:
        filesystem_changes.enter_context(_set_aside(live, kept))
    except OSError:
        return 'slack_setup_io_error', {}
    return None, {'slack_setup_discarded': {
        'request_id': state['request_id'], 'state': state['state'], 'reason': state.get('reason'),
        'roles': {role: record['state'] for role, record in sorted(state['roles'].items())}}}


def required(cfg):
    """Identify Slack setup targets without reading credentials or external settings."""
    patient = cfg.get('notify_target')
    system = cfg.get('notify_system_target')
    if system and system != patient and not str(system).startswith('slack:'):
        return False
    notify = cfg.get('notify') or {}
    if not isinstance(notify, dict):
        raise ValueError('slack_setup_unverified')
    return (notify.get('interactive') == 'slack'
            or isinstance(patient, str) and patient.startswith('slack:'))


def _surfaces(cfg):
    """Active delivery surfaces: a slack text target and/or slack cards."""
    notify = cfg.get('notify') or {}
    patient = cfg.get('notify_target')
    return {'text': isinstance(patient, str) and patient.startswith('slack:'),
            'card': isinstance(notify, dict) and notify.get('interactive') == 'slack'}


def _channel_roles(cfg):
    patient = cfg.get('notify_target')
    system = cfg.get('notify_system_target')
    if patient not in (None, '') and (not isinstance(patient, str) or not patient.strip()):
        raise ValueError('slack_setup_patient_channel_invalid')
    if system and str(system).startswith('slack:') and not re.fullmatch(r'slack:[CG][A-Z0-9]{8,}', system):
        raise ValueError('slack_setup_system_channel_invalid')
    notify = cfg.get('notify') or {}
    slack_text = isinstance(patient, str) and patient.startswith('slack:')
    scope = notify.get('slack') or {}
    if not isinstance(scope, dict):
        raise ValueError('slack_setup_identity_required')
    card = scope.get('channel_id')
    if card not in (None, '') and (not isinstance(card, str)
            or not re.fullmatch(r'[CG][A-Z0-9]{8,}', card)):
        raise ValueError('slack_setup_card_channel_invalid')
    text_channel = patient.partition(':')[2] if slack_text else None
    if text_channel == 'new':
        # 'slack:new' is the explicit create request; it never persists —
        # candidate() replaces it with the verified channel ID.
        text_channel = None
    elif slack_text and not re.fullmatch(r'[CG][A-Z0-9]{8,}', text_channel):
        raise ValueError('slack_setup_patient_channel_invalid')
    patient_channel = text_channel or card or None
    surfaces = {channel for channel in (text_channel, card) if channel}
    system_channel = (system.partition(':')[2]
                      if system and str(system).startswith('slack:') else None)
    system_existing = (system_channel
                       if system_channel and system_channel not in surfaces else None)
    return {
        'patient': {'name': 'mcs', 'id': patient_channel,
                    'state': 'existing' if patient_channel else 'pending'},
        'system': {'name': 'mcslog', 'id': system_existing,
                   'state': 'existing' if system_existing else 'pending'}}


def _configured_channels(cfg):
    if not required(cfg):
        return False
    roles = _channel_roles(cfg)
    surfaces = _surfaces(cfg)
    patient = cfg.get('notify_target')
    target_ok = (isinstance(patient, str) and bool(patient.strip())
                 and (not surfaces['text']
                      or re.fullmatch(r'slack:[CG][A-Z0-9]{8,}', patient) is not None))
    scope = (cfg.get('notify') or {}).get('slack') or {}
    card = scope.get('channel_id') if isinstance(scope, dict) else None
    card_ok = (not surfaces['card']
               or isinstance(card, str)
               and re.fullmatch(r'[CG][A-Z0-9]{8,}', card) is not None)
    return (target_ok and card_ok
            and all(role['state'] == 'existing' for role in roles.values()))


def _post_complete(state):
    if state['state'] != 'applied':
        return False
    if not surfaces_card(state):
        return state.get('flags_ready') is True
    if state['plan']['runtime_mode'] == 'standalone':
        return state.get('flags_ready') is True
    return (state.get('worker_ready') is True
            or state.get('worker_ready') is not False
            and state['plan']['roles']['patient']['state'] != 'pending')


def surfaces_card(state):
    return _plan_surfaces(state['plan']).get('card') is True


def _applied_channels_match(cfg, state):
    """Whether the current concrete Slack routes are the channels this applied intent bound."""
    if not isinstance(state, dict) or state.get('state') != 'applied' or not _configured_channels(cfg):
        return False
    roles = state.get('roles')
    if not isinstance(roles, dict):
        return False
    notify = cfg.get('notify') or {}
    scope = notify.get('slack') if isinstance(notify, dict) else None
    scope = scope if isinstance(scope, dict) else {}
    patient = cfg.get('notify_target')
    surfaces = _surfaces(cfg)
    text_channel = (patient.partition(':')[2]
                    if surfaces['text'] and isinstance(patient, str) else None)
    card_channel = scope.get('channel_id') if surfaces['card'] else None
    system = cfg.get('notify_system_target')
    system_channel = system.partition(':')[2] if isinstance(system, str) else None
    patient_role = roles.get('patient') or {}
    system_role = roles.get('system') or {}
    patient_channels = {channel for channel in (text_channel, card_channel) if channel}
    if (patient_channels != {patient_role.get('id')}
            or system_role.get('id') != system_channel):
        return False
    desired = plan(cfg)
    planned = state.get('plan') or {}
    return (desired is not None
            and _plan_surfaces(planned).get('card') is True
            and desired['surfaces']['card'] is True
            and all(planned.get(key) == desired.get(key)
                    for key in ('binding', 'users', 'runtime_mode')))


def _standalone_flags_pending(state):
    return (isinstance(state, dict) and state.get('state') == 'applied'
            and state.get('plan', {}).get('runtime_mode') == 'standalone'
            and surfaces_card(state) and state.get('flags_ready') is not True)


def _flags_migration_pending(cfg, state):
    return _standalone_flags_pending(state) and _applied_channels_match(cfg, state)


def _config_publication_noop(previous, saved, state):
    return (saved == previous
            and (creation_unneeded(previous, state)
                 or _flags_migration_pending(previous, state)))


def creation_unneeded(cfg, state):
    """Identify a creation-only no-op without approving current routes or grants."""
    return _configured_channels(cfg) and (state is None or _post_complete(state))


def binding_profile(cfg):
    """The Hermes profile that serves this Slack binding."""
    scope = (cfg.get('notify') or {}).get('slack') or {}
    return scope.get('profile') or cfg.get('notify_bot_profile') or 'default'


def check_profile(cfg, args):
    """Refuse an explicit profile that cannot serve the Slack binding."""
    if (required(cfg) and cfg.get('runtime_mode', 'hermes') == 'hermes'
            and getattr(args, 'plugin_profile', None) not in (None, binding_profile(cfg))):
        raise ValueError('slack_setup_binding_mismatch')


def identity(cfg, *, users=None):
    """``(binding, users)``: the configured Slack team/application/profile and the operators to invite."""
    scope = (cfg.get('notify') or {}).get('slack') or {}
    binding = {key: scope.get(key) for key in ('team_id', 'application_id', 'profile')}
    binding['profile'] = binding_profile(cfg)
    if any(not isinstance(binding[key], str) or not binding[key].strip()
           for key in binding):
        raise ValueError('slack_setup_identity_required')
    if not all(_ID.fullmatch(binding[key]) for key in ('team_id', 'application_id')):
        raise ValueError('slack_setup_identity_invalid')
    users = scope.get('allowed_user_ids') if users is None else users
    if users is None and cfg.get('runtime_mode', 'hermes') == 'hermes':
        import mcs_util
        import service_management
        import setup_integration
        result = service_management.hermes_cli(mcs_util.hermes_exe(cfg), binding['profile'],
            'config', 'get', setup_integration.PLUGIN_SETTINGS + '.slack_allowed_user_ids', '--json')
        try:
            users = json.loads(result.stdout) if result is not None and result.returncode == 0 else None
        except (ValueError, TypeError, RecursionError):
            users = None
    if not isinstance(users, list) or not users or any(
            not isinstance(user, str) or not re.fullmatch(r'[UW][A-Z0-9]{8,}', user) for user in users):
        raise ValueError('slack_setup_operators_required')
    return binding, sorted(set(users))


def plan(cfg, *, users=None):
    """Keep explicit separate system routes and describe only missing Slack destinations."""
    if not required(cfg):
        return None
    roles = _channel_roles(cfg)
    binding, users = identity(cfg, users=users)
    surfaces = _surfaces(cfg)
    explicit_profile = cfg.get('notify_bot_profile')
    if (surfaces['text'] and roles['patient']['state'] == 'pending'
            and isinstance(explicit_profile, str) and explicit_profile.strip()
            and explicit_profile != binding['profile']):
        # Text to a channel this setup creates must be sent by the binding
        # profile's bot — an explicit different send profile cannot serve it.
        raise ValueError('slack_setup_profile_conflict')
    return {'binding': binding, 'users': users, 'roles': roles,
            'surfaces': surfaces,
            'base_hash': _hash(cfg), 'runtime_mode': cfg.get('runtime_mode', 'hermes')}


def prepare(root, cfg, *, users=None):
    """Only an explicit installer/setup/update call may create this durable intent."""
    if not required(cfg):
        return None
    existing = read(root)
    if creation_unneeded(cfg, existing):
        return None
    if _flags_migration_pending(cfg, existing):
        return None
    desired = plan(cfg, users=users)
    if desired is None:
        return None
    path(root).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with config_edit._edit_lock(str(path(root))):
        state = read(root)
        if creation_unneeded(cfg, state):
            return None
        if _flags_migration_pending(cfg, state):
            return None
        key = _hash(desired)
        if state:
            if state.get('state') == 'verified' and state.get('candidate_hash') == _hash(cfg):
                state.update(state='applied', applied_hash=state['candidate_hash'])
                if state['plan']['runtime_mode'] == 'hermes' and surfaces_card(state):
                    state['worker_ready'] = False
                save(root, state)
                return None
            if state.get('state') == 'applied' and state.get('applied_hash') == _hash(cfg):
                return None
            if state.get('plan_hash') != key:
                if _rebase_allowed(state, desired, cfg):
                    state.setdefault('rebase', []).append({
                        'plan_hash': state['plan_hash'],
                        'base_hash': state['plan']['base_hash']})
                    state['plan'], state['plan_hash'] = desired, key
                    save(root, state)
                elif not _legacy_plan_match(state.get('plan'), desired, cfg):
                    raise ValueError('slack_setup_existing_intent_conflict')
            return state
        state = {'version': 1, 'root': str(_root(root)), 'request_id': str(uuid.uuid4()), 'plan_hash': key,
                 'plan': desired, 'roles': deepcopy(desired['roles']), 'state': 'pending'}
        save(root, state)
        return state


def candidate(root, cfg):
    """Return a verified route-only candidate; the setup owner performs its existing CAS."""
    state = read(root)
    if creation_unneeded(cfg, state) or state is None or state.get('state') == 'applied' and state.get('applied_hash') == _hash(cfg):
        return cfg
    if state.get('state') != 'verified' or state.get('plan', {}).get('base_hash') != _hash(cfg):
        raise ValueError('slack_setup_not_ready_or_config_changed')
    roles = state['roles']
    patient, system = roles['patient']['id'], roles['system']['id']
    if patient == system or not all(isinstance(v, str) and re.fullmatch(r'[CG][A-Z0-9]{8,}', v)
                                    for v in (patient, system)):
        raise ValueError('slack_setup_receipt_invalid')
    result = deepcopy(cfg)
    scope = result.setdefault('notify', {}).setdefault('slack', {})
    new_patient = result.get('notify_target') in (None, '', 'slack:new')
    if new_patient:
        result['notify_target'] = 'slack:' + patient
    if surfaces_card(state):
        if new_patient and scope.get('channel_id') not in (None, '', patient):
            raise ValueError('slack_setup_patient_scope_conflict')
    # The connection schema requires this ID even when interactive cards are off.
    if not scope.get('channel_id'):
        scope['channel_id'] = patient
    result['notify_system_target'] = 'slack:' + system
    return result


def run_setup(root, cfg, args):
    """Complete an explicit setup request before the caller's final config CAS."""
    import time
    import mcs_util
    import service_management
    import setup_integration
    state = prepare(root, cfg)
    if state is None:
        if required(cfg) and cfg.get('runtime_mode', 'hermes') == 'hermes':
            check_profile(cfg, args)
            args.plugin_profile = binding_profile(cfg)
        print('既存の通知先を保持し、チャンネルの新規作成は行いません。')
        return cfg
    binding = state['plan']['binding']
    if getattr(args, 'plugin_profile', None) not in (None, binding['profile']):
        raise ValueError('slack_setup_binding_mismatch')
    args.plugin_profile = binding['profile']
    explicit_users = getattr(args, 'plugin_user_ids', None)
    if explicit_users is not None:
        try:
            selected = json.loads(explicit_users) if explicit_users.lstrip().startswith('[') else [
                item.strip() for item in explicit_users.split(',') if item.strip()]
        except (ValueError, TypeError, AttributeError):
            raise ValueError('slack_setup_operators_required') from None
        if not isinstance(selected, list) or sorted(set(selected)) != state['plan']['users']:
            raise ValueError('slack_setup_operator_binding_mismatch')
    args.plugin_user_ids = ','.join(state['plan']['users'])
    with config_edit._edit_lock(str(path(root))):
        state = read(root)
        if state is None:
            raise ValueError('slack_setup_existing_intent_conflict')
        if state and state['state'] == 'blocked' and state.get('reason') == 'slack_setup_scope_required':
            rejected = [record for record in state['roles'].values()
                        if record['state'] == 'blocked' and not record['id']
                        and record.get('create_error') == 'missing_scope']
            if rejected:
                for record in rejected:
                    record['state'] = 'pending'
                    record.pop('create_error', None)
                state.update(state='pending', reason=None)
                save(root, state)
    if state['state'] in ('blocked', 'unknown'):
        raise ValueError(state.get('reason') or 'slack_setup_unverified')
    if state.get('state') in ('verified', 'applied'):
        return candidate(root, cfg)
    if (state['plan']['runtime_mode'] == 'hermes'
            and not surfaces_card(state)):
        # Text-only setups have no card worker: wire just the slack
        # connection identity the native factory needs to consume the
        # pending intent — no adapter, allowlists or project grants.
        wired = setup_integration._apply_slack_text_bootstrap(
            cfg, args, state['plan']['binding'])
    else:
        wired = setup_integration._apply_plugin_integration(cfg, args)
    if not wired:
        raise ValueError('slack_setup_credentials_or_scope_required')
    if state['plan']['runtime_mode'] == 'standalone':
        from adapters.slack.standalone import setup_channels
        setup_channels(root, binding)
    else:
        exe = mcs_util.hermes_exe(cfg)
        result = service_management.hermes_cli(exe, binding['profile'], 'gateway', 'status')
        up = result is not None and result.returncode == 0
        commands = ('restart',) if up else ('install', 'start')
        for command in commands:
            result = service_management.hermes_cli(exe, binding['profile'], 'gateway', command)
            if result is None or result.returncode:
                raise ValueError('slack_setup_gateway_unavailable')
        deadline = time.monotonic() + 55
        while time.monotonic() < deadline:
            current = read(root)
            if current and current.get('state') == 'verified':
                break
            if current and current.get('state') in ('blocked', 'unknown'):
                raise ValueError(current.get('reason') or 'slack_setup_unverified')
            time.sleep(0.25)
        else:
            raise ValueError('slack_setup_receipt_pending')
    return candidate(root, cfg)


def preflight_errors(cfg):
    """Defer only absent channel IDs for an explicit new-channel setup candidate."""
    from mcs_config import validate_config
    import slack_summary_channel
    desired = None if _configured_channels(cfg) else plan(cfg)
    errors, warnings = validate_config(cfg)
    # a まとめ配信-only Slack connection gets its channel ID from the summary channel it creates
    if desired or slack_summary_channel.completes_connection(cfg):
        deferred = []
        if desired and cfg.get('notify_target') in (None, '', 'slack:new'):
            deferred.append('notify_target')
        if (cfg.get('notify') or {}).get('slack', {}).get('channel_id') in (None, ''):
            deferred.append('notify.slack.channel_id')
        # No fictitious ID enters configuration. Full validation is mandatory after receipt.
        errors = [error for error in errors if not any(
            error.startswith(key + ':')
            or error == f'必須の設定項目がありません: {key}' for key in deferred)]
    return errors, warnings


def report_problem(error):
    code = str(error)
    known = {'slack_setup_identity_required', 'slack_setup_identity_invalid',
             'slack_setup_operators_required', 'slack_setup_patient_channel_invalid',
             'slack_setup_existing_intent_conflict', 'slack_setup_scope_required',
             'slack_setup_name_conflict', 'slack_setup_create_unverified',
             'slack_setup_channel_unverified', 'slack_setup_members_unverified',
             'slack_setup_invite_unverified', 'slack_setup_gateway_unavailable',
             'slack_setup_receipt_pending', 'slack_setup_credentials_or_scope_required',
             'slack_setup_profile_conflict', 'slack_setup_binding_mismatch',
             'slack_setup_not_ready_or_config_changed'}
    if code not in known:
        code = 'slack_setup_unverified'
    print('Slackのチャンネル準備は未完了です（' + code + '）。既存の患者情報先は保持しています。')
    if code == 'slack_setup_scope_required':
        print('Slackアプリにgroups:write・groups:readを許可して再インストールし、設定を確認してください。')
    elif code in ('slack_setup_create_unverified', 'slack_setup_unverified', 'slack_setup_name_conflict'):
        print('作成の結果が確認できない準備記録が残っている場合は、Slackで同名のチャンネルを確認したうえで、'
              'mcs setup slack-channels --discard-hold --request-id <記録のrequest_id> --confirm-human --reason <理由> '
              'で記録を退避できます（記録は削除しません）。')
    elif code == 'slack_setup_binding_mismatch':
        print('指定したHermesの設定名が、Slackの接続に使う設定名（notify.slack.profile）と一致しません。'
              '同じ設定名を指定して再実行してください。')
    return 1


def stage_config(root, previous, saved):
    """Seal the exact verified config before its owner's config CAS."""
    if not required(previous):
        return
    if _config_publication_noop(previous, saved, read(root)):
        return
    with config_edit._edit_lock(str(path(root))):
        state = read(root)
        if _config_publication_noop(previous, saved, state):
            return
        if state is None or candidate(root, previous) != saved:
            raise ValueError('slack_setup_saved_config_mismatch')
        if state['state'] == 'applied':
            return
        state['candidate_hash'] = _hash(saved)
        save(root, state)


def applied(root, previous, saved):
    """Record successful CAS only when its result matches the verified receipt exactly."""
    if _config_publication_noop(previous, saved, read(root)):
        return
    with config_edit._edit_lock(str(path(root))):
        state = read(root)
        if _config_publication_noop(previous, saved, state):
            return
        if state is None:
            return
        if state.get('state') == 'applied':
            if state.get('applied_hash') != _hash(saved):
                raise ValueError('slack_setup_saved_config_mismatch')
            return
        if candidate(root, previous) != saved:
            raise ValueError('slack_setup_saved_config_mismatch')
        if state.get('candidate_hash') not in (None, _hash(saved)):
            raise ValueError('slack_setup_saved_config_mismatch')
        state.update(state='applied', applied_hash=_hash(saved))
        if (state['plan']['runtime_mode'] == 'hermes' and surfaces_card(state)
                and ((previous.get('notify') or {}).get('slack') or {}).get('channel_id')
                    != ((saved.get('notify') or {}).get('slack') or {}).get('channel_id')):
            state['worker_ready'] = False
        save(root, state)


def reconnect_ready(root, cfg):
    """Use the existing lifecycle owner and require a fresh normal worker witness."""
    import time
    import card_worker_status
    import mcs_util
    import service_management
    profile = cfg['notify']['slack']['profile']
    status_path = card_worker_status._path(Path(root) / 'data', 'slack', profile)
    def witness():
        try:
            return safe_io.read_private_bytes(status_path, 2048)
        except FileNotFoundError:
            return None
    before = witness()
    result = service_management.hermes_cli(mcs_util.hermes_exe(cfg), profile, 'gateway', 'restart')
    if result is None or result.returncode:
        raise ValueError('slack_setup_gateway_unavailable')
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if witness() != before and card_worker_status.status(Path(root) / 'data', 'slack', profile).get('state') == 'started':
            return
        time.sleep(0.25)
    raise ValueError('slack_setup_worker_pending')


def _publish_flags_ready(root, cfg, state):
    """Publish current route flags, then mark this exact applied intent converged."""
    import notify_spool
    notify_spool.ensure_dirs(str(Path(root) / 'data'))
    notify_spool.publish_flags(cfg, str(Path(root) / 'data'))
    with config_edit._edit_lock(str(path(root))):
        current = read(root)
        if current != state:
            raise ValueError('slack_setup_existing_intent_conflict')
        current['flags_ready'] = True
        save(root, current)


def finish_runtime(root, cfg, args):
    """Resume the post-CAS step without making another create request."""
    import notify_spool
    import setup_integration
    state = read(root)
    if state is None or state.get('state') != 'applied':
        return
    if not surfaces_card(state):
        # Text-only setups own no card worker: the applied CAS plus the
        # published flags are the whole postphase. flags_ready is recorded
        # only after publish_flags so a crash before it resumes here and a
        # crash after it converges without another external call.
        if state.get('flags_ready') is True:
            return
        if state.get('applied_hash') != _hash(cfg):
            raise ValueError('slack_setup_not_ready_or_config_changed')
        _publish_flags_ready(root, cfg, state)
        return
    if _post_complete(state):
        return
    standalone = state['plan']['runtime_mode'] == 'standalone'
    if state.get('applied_hash') != _hash(cfg) and not (
            standalone and _applied_channels_match(cfg, state)):
        raise ValueError('slack_setup_not_ready_or_config_changed')
    if standalone:
        # The standalone host owns its connector and restarts when the saved
        # config changes; there is no Hermes card worker to rewire. The route
        # flags are still the worker-visible publication and must be durable
        # before this setup is treated as converged.
        _publish_flags_ready(root, cfg, state)
        return
    args.plugin_profile = state['plan']['binding']['profile']
    args.plugin_user_ids = ','.join(state['plan']['users'])
    if not setup_integration._apply_plugin_integration(cfg, args):
        raise ValueError('slack_setup_credentials_or_scope_required')
    notify_spool.ensure_dirs(str(Path(root) / 'data'))
    notify_spool.publish_flags(cfg, str(Path(root) / 'data'))
    reconnect_ready(root, cfg)
    with config_edit._edit_lock(str(path(root))):
        current = read(root)
        if current != state:
            raise ValueError('slack_setup_existing_intent_conflict')
        current['worker_ready'] = True
        save(root, current)

"""The まとめ配信 Slack channel is created once on an explicit request, beside the patient/system intent."""
import asyncio
import json

import pytest
from types import SimpleNamespace

import slack_channel_setup as setup
import slack_summary_channel as summary
from adapters.slack import provision
from test_slack_channel_setup import Client, config


def requested(cfg=None):
    cfg = cfg or config()
    cfg['periodic_summary'] = {'enabled': True, 'target': 'slack:new'}
    return cfg


def consume(root, client, cfg):
    return asyncio.run(provision.consume(root, client, setup.plan(cfg)['binding']))


def finished_channels(tmp_path, client):
    """A completed patient/system setup, as an existing installation has it."""
    cfg = config()
    setup.prepare(tmp_path, cfg)
    consume(tmp_path, client, cfg)
    saved = setup.candidate(tmp_path, cfg)
    setup.applied(tmp_path, cfg, saved)
    state = setup.read(tmp_path)
    state['worker_ready'] = True
    setup.save(tmp_path, state)
    return saved


def test_request_is_valid_config_but_sends_nowhere_until_created():
    import mcs_config
    import summary_schedule
    cfg = requested({'periodic_summary': {}})
    assert not [e for e in mcs_config.validate_config(cfg)[0] if e.startswith('periodic_summary')]
    assert summary_schedule.target(cfg) is None


def test_first_setup_creates_all_three_channels_in_one_bootstrap(tmp_path):
    cfg, client = requested(), Client()
    summary.prepare(tmp_path, cfg)
    setup.prepare(tmp_path, cfg)
    assert consume(tmp_path, client, cfg)['state'] == 'verified'
    assert client.created == ['mcs', 'mcslog', summary.NAME]
    assert client.invites[-1] == ('C000000003', 'U000000001')
    saved = summary.candidate(tmp_path, setup.candidate(tmp_path, cfg))
    assert saved['periodic_summary']['target'] == 'slack:C000000003'
    summary.applied(tmp_path, saved)
    assert summary.read(tmp_path)['state'] == 'applied'
    assert summary.prepare(tmp_path, saved) is None          # the request is gone once the ID is saved


def test_existing_installation_adds_only_the_summary_channel(tmp_path):
    client = Client()
    saved = finished_channels(tmp_path, client)
    before = setup.read(tmp_path)
    cfg = requested(saved)
    assert setup.creation_unneeded(cfg, before)
    summary.prepare(tmp_path, cfg)
    consume(tmp_path, client, cfg)
    assert client.created == ['mcs', 'mcslog', summary.NAME]
    assert setup.read(tmp_path) == before                    # the patient/system intent is untouched
    assert summary.read(tmp_path)['state'] == 'verified'
    # a second request with the channel already made points at it again without creating another
    assert summary.prepare(tmp_path, cfg)['record']['id'] == 'C000000003'
    consume(tmp_path, client, cfg)
    assert client.created.count(summary.NAME) == 1


@pytest.mark.parametrize('failure,state', [('name_taken', 'blocked'), ('lost', 'unknown')])
def test_failed_creation_is_held_and_never_retried_without_holding_patient_sends(tmp_path, monkeypatch,
                                                                              failure, state):
    import mcs_util
    import notify_sender
    client = Client()
    saved = finished_channels(tmp_path, client)
    cfg = requested(saved)
    summary.prepare(tmp_path, cfg)
    client.failure = failure
    consume(tmp_path, client, cfg)
    assert summary.read(tmp_path)['state'] == state
    client.failure = None
    consume(tmp_path, client, cfg)
    assert client.created.count(summary.NAME) == 1          # the gateway never asks again by itself
    held = summary.read(tmp_path)
    if state == 'unknown':
        with pytest.raises(ValueError, match='slack_setup_response_unknown|slack_setup_create_unverified'):
            summary.run_setup(tmp_path, cfg)
        assert summary.read(tmp_path) == held
    else:
        # Slack refused outright and made nothing: an explicit rerun of setup may ask once more
        again = summary.prepare(tmp_path, cfg)
        assert again['state'] == 'pending' and again['request_id'] != held['request_id']
    monkeypatch.setattr(mcs_util, 'hermes_exe', lambda cfg: 'synthetic-hermes')
    argv = notify_sender.send_argv(saved, saved['notify_target'], str(tmp_path / 'config.json'), kind='new_messages')
    assert argv[:3] == ['synthetic-hermes', '-p', 'synthetic']


def test_created_summary_channel_is_sent_with_the_creator_binding_only(tmp_path, monkeypatch):
    import mcs_util
    import notify_sender
    client = Client()
    saved = finished_channels(tmp_path, client)
    cfg = requested(saved)
    summary.prepare(tmp_path, cfg)
    consume(tmp_path, client, cfg)
    target_cfg = summary.candidate(tmp_path, cfg)
    target_cfg['notify_bot_profile'] = 'other'
    target = target_cfg['periodic_summary']['target']
    monkeypatch.setattr(mcs_util, 'hermes_exe', lambda cfg: 'synthetic-hermes')
    argv = notify_sender.send_argv(target_cfg, target, str(tmp_path / 'config.json'), kind='periodic_summary')
    assert argv[:3] == ['synthetic-hermes', '-p', 'synthetic']
    # a different Slack app is not the channel's creator
    target_cfg['notify']['slack']['application_id'] = 'A000000002'
    with pytest.raises(notify_sender.SendFailed, match='summary_profile_unverified'):
        notify_sender.send_argv(target_cfg, target, str(tmp_path / 'config.json'), kind='periodic_summary')


def test_a_channel_id_set_by_hand_after_an_unknown_invite_is_served(tmp_path, monkeypatch):
    import mcs_util
    import notify_sender
    client = Client()
    saved = finished_channels(tmp_path, client)
    cfg = requested(saved)
    summary.prepare(tmp_path, cfg)
    consume(tmp_path, client, cfg)
    state = summary.read(tmp_path)
    state['state'], state['reason'] = 'unknown', 'slack_setup_response_unknown'
    state['record']['invite_state'] = 'sending'
    state['runtime_mode'] = 'standalone'                 # created before a move back to Hermes
    summary.save(tmp_path, state)
    cfg['periodic_summary']['target'] = 'slack:' + state['record']['id']
    monkeypatch.setattr(mcs_util, 'hermes_exe', lambda cfg: 'synthetic-hermes')
    argv = notify_sender.send_argv(cfg, cfg['periodic_summary']['target'], str(tmp_path / 'config.json'),
                                   kind='periodic_summary')
    assert argv[:3] == ['synthetic-hermes', '-p', 'synthetic']
    state['state'], state['reason'] = 'blocked', 'slack_setup_channel_unverified'
    summary.save(tmp_path, state)
    with pytest.raises(notify_sender.SendFailed, match='summary_profile_unverified'):
        notify_sender.send_argv(cfg, cfg['periodic_summary']['target'], str(tmp_path / 'config.json'),
                                kind='periodic_summary')


def test_a_check_that_failed_before_any_write_is_asked_again_from_the_current_config(tmp_path):
    cfg = requested()
    summary.prepare(tmp_path, cfg)
    state = summary.read(tmp_path)
    state.update(state='blocked', reason='slack_setup_identity_changed')   # record still pending: nothing sent
    summary.save(tmp_path, state)
    again = summary.prepare(tmp_path, cfg)
    assert again['state'] == 'pending' and again['request_id'] != state['request_id']


def test_summary_channel_is_created_when_ops_notices_go_to_discord(tmp_path):
    cfg = requested({**config(), 'notify_target': 'slack:C000000001',
                     'notify_system_target': 'discord:1000000000000000001'})
    assert not setup.required(cfg)
    state = summary.prepare(tmp_path, cfg)
    assert state['state'] == 'pending' and state['binding']['application_id'] == 'A000000001'
    assert state['users'] == ['U000000001']


def test_wiring_keeps_the_card_allowlist(monkeypatch):
    import setup_integration
    seen = {}
    monkeypatch.setattr(setup_integration, '_apply_plugin_integration',
                        lambda cfg, args: seen.setdefault('users', args.plugin_user_ids) or True)
    cfg = requested()
    summary._wire(cfg, setup.plan(cfg)['binding'])
    assert seen == {'users': None}


def test_request_needs_the_slack_connection(tmp_path):
    cfg = requested({'notify': {'interactive': 'discord'}, 'notify_target': 'discord:1000000000000000001'})
    with pytest.raises(ValueError, match='slack_setup_identity_required'):
        summary.prepare(tmp_path, cfg)


@pytest.mark.parametrize('field', ['name', 'receipt'])
def test_forged_record_is_refused(tmp_path, field):
    cfg, client = requested(), Client()
    summary.prepare(tmp_path, cfg)
    consume(tmp_path, client, cfg)
    state = json.loads(summary.path(tmp_path).read_text())
    if field == 'name':
        state['record']['name'] = 'general'
    else:
        state['record']['create_receipt']['request_id'] = '00000000-0000-4000-8000-000000000000'
    summary.path(tmp_path).write_text(json.dumps(state))
    with pytest.raises(ValueError, match='slack_setup_state_unverified'):
        summary.read(tmp_path)


def test_timeout_before_any_write_leaves_the_request_pending(tmp_path):
    client = Client()
    saved = finished_channels(tmp_path, client)
    cfg = requested(saved)
    summary.prepare(tmp_path, cfg)

    async def slow(*args, **kwargs):
        await asyncio.sleep(60)
    client.auth_test = slow

    async def run():
        await asyncio.wait_for(provision.consume(tmp_path, client, setup.plan(cfg)['binding']), 0.2)

    with pytest.raises(TimeoutError):
        asyncio.run(run())
    assert summary.read(tmp_path)['state'] == 'pending'


def test_an_unsent_request_follows_the_current_operators(tmp_path):
    cfg = requested()
    first = summary.prepare(tmp_path, cfg)
    cfg['notify']['slack']['allowed_user_ids'] = ['U000000002']
    again = summary.prepare(tmp_path, cfg)
    assert again['users'] == ['U000000002'] and again['request_id'] != first['request_id']
    assert summary.prepare(tmp_path, cfg)['request_id'] == again['request_id']     # unchanged: kept


def test_a_channel_made_by_another_slack_connection_is_not_saved(tmp_path):
    cfg, client = requested(), Client()
    summary.prepare(tmp_path, cfg)
    setup.prepare(tmp_path, cfg)
    consume(tmp_path, client, cfg)
    cfg['notify']['slack']['application_id'] = 'A000000002'
    with pytest.raises(ValueError, match='slack_setup_binding_mismatch'):
        summary.candidate(tmp_path, cfg)


def test_a_create_answer_without_a_channel_is_unknown_not_refused(tmp_path):
    client = Client()
    saved = finished_channels(tmp_path, client)
    cfg = requested(saved)
    summary.prepare(tmp_path, cfg)

    async def no_channel(name, is_private):
        client.created.append(name)
        return {'ok': True}
    client.conversations_create = no_channel
    consume(tmp_path, client, cfg)
    state = summary.read(tmp_path)
    assert state['state'] == 'unknown' and state['record']['state'] == 'unknown'
    assert summary.prepare(tmp_path, cfg)['request_id'] == state['request_id']     # never asked again


def test_the_wizard_asks_for_the_slack_connection_when_only_the_summary_uses_slack():
    import setup_wizard
    cfg = {'notify_target': 'discord:1000000000000000001',
           'periodic_summary': {'enabled': True, 'target': 'slack:new'}}
    assert setup_wizard._slack_connect_on(cfg)
    order = [title for title, _items in setup_wizard.WIZARD]
    assert order.index('まとめ配信（決めた時刻ごとの新着まとめ）') < order.index('Slackの接続先と操作できる人')
    cfg['periodic_summary']['enabled'] = False
    assert not setup_wizard._slack_connect_on(cfg)


def test_a_summary_only_slack_connection_is_created_before_the_first_save(tmp_path, monkeypatch):
    from mcs_config import validate_config
    from adapters.slack import standalone
    cfg = requested({**config(), 'runtime_mode': 'standalone', 'notify_target': 'discord:1000000000000000001',
                     'notify': {'interactive': 'off', 'slack': {
                         'team_id': 'T000000001', 'application_id': 'A000000001',
                         'profile': 'synthetic', 'allowed_user_ids': ['U000000001']}}})
    # the connection lacks the channel ID it needs: only the summary channel can supply it
    assert [e for e in validate_config(cfg)[0] if e.startswith('notify.slack.channel_id')]
    assert not [e for e in setup.preflight_errors(cfg)[0] if e.startswith('notify.slack.channel_id')]
    assert summary.completes_connection(cfg) and not setup.required(cfg)
    client = Client()
    monkeypatch.setattr(standalone, 'setup_channels',
                        lambda root, binding: asyncio.run(provision.consume(root, client, binding)))
    import setup_integration
    asked = []
    monkeypatch.setattr(setup_integration, '_apply_plugin_integration',
                        lambda cfg, args: asked.append(args.yes) or True)
    saved = summary.run_setup(tmp_path, cfg, SimpleNamespace(yes=False))
    assert asked == [False]                     # the Slack token is asked for before anything is created
    channel = saved['periodic_summary']['target'].removeprefix('slack:')
    assert client.created == [summary.NAME] and saved['notify']['slack']['channel_id'] == channel
    assert not [e for e in validate_config(saved)[0] if e.startswith(('notify.slack', 'periodic_summary'))]
    assert not summary.completes_connection(saved)
    summary.applied(tmp_path, saved)
    assert summary.read(tmp_path)['state'] == 'applied' and not summary.requested(saved)


@pytest.mark.parametrize('elsewhere', [
    {'notify_target': 'slack:C000000001', 'notify_system_target': 'slack:C000000002'},
    {'notify_target': 'slack:C000000001', 'notify_system_target': 'discord:1000000000000000001'},
    {'notify_target': 'discord:1000000000000000001'},
])
def test_only_a_summary_only_slack_connection_takes_the_summary_channel_id(elsewhere):
    cfg = requested({**config(), **elsewhere})
    if elsewhere['notify_target'].startswith('discord:'):
        cfg['notify']['interactive'] = 'off'
        assert summary.completes_connection(cfg)
        return
    # Slack also carries patient or card traffic: the card channel is never the summary channel
    assert not summary.completes_connection(cfg)
    if not setup.required(cfg):     # nor does the patient setup supply it: the card channel is asked for
        assert [e for e in setup.preflight_errors(cfg)[0] if e.startswith('notify.slack.channel_id')]


def test_the_summary_wiring_keeps_the_first_setup_interactive(monkeypatch):
    import setup_integration
    seen = []
    monkeypatch.setattr(setup_integration, '_apply_slack_text_bootstrap',
                        lambda cfg, args, binding: seen.append(args.yes) or True)
    cfg = requested({**config(), 'notify_target': 'discord:1000000000000000001'})
    cfg['notify']['interactive'] = 'off'
    binding = summary.prepare.__globals__['channels'].identity(cfg)[0]
    summary._wire(cfg, binding, SimpleNamespace(yes=False))
    summary._wire(cfg, binding)
    assert seen == [False, True]


def test_standalone_asks_for_the_slack_token_of_a_summary_only_connection(monkeypatch):
    import setup_integration
    seen = {}
    monkeypatch.setattr(setup_integration, '_apply_standalone_credentials',
                        lambda args, used, wanted: seen.update(used=used, wanted=wanted) or True)
    cfg = requested({**config(), 'runtime_mode': 'standalone', 'notify_target': 'discord:1000000000000000001'})
    cfg['notify']['interactive'] = 'off'
    assert setup_integration._apply_plugin_integration(cfg, SimpleNamespace(yes=True))
    assert 'slack' in seen['used'] and any('SLACK' in key for key, _label in seen['wanted'])


def consume_summary(root, client):
    """The owner's pass when the patient/system setup has nothing to do: only the summary request is read."""
    asyncio.run(provision.consume(root, client, summary.read(root)['binding']))
    return summary.read(root)


def test_a_failed_members_read_is_checked_again_without_a_second_create(tmp_path):
    cfg, client = requested({**config(), 'notify_target': 'slack:C000000001',
                             'notify_system_target': 'discord:1000000000000000001'}), Client()
    summary.prepare(tmp_path, cfg)
    members = client.conversations_members

    async def unreadable(channel, **kwargs):
        return {'ok': False, 'error': 'ratelimited'}
    client.conversations_members = unreadable
    assert consume_summary(tmp_path, client)['reason'] == 'slack_setup_members_unverified'
    held = summary.read(tmp_path)
    assert held['state'] == 'blocked' and held['record']['id'] and client.created == [summary.NAME]
    # an explicit rerun with other operators leaves it held: the channel was made for the recorded ones
    other = requested({**cfg, 'notify': {**cfg['notify'], 'slack': {
        **cfg['notify']['slack'], 'allowed_user_ids': ['U000000002']}}})
    assert summary.prepare(tmp_path, other)['state'] == 'blocked'
    # the same request reads again: same channel, no second create, operators invited once
    client.conversations_members = members
    again = summary.prepare(tmp_path, cfg)
    assert again['state'] == 'pending' and again['request_id'] == held['request_id']
    assert consume_summary(tmp_path, client)['state'] == 'verified'
    assert client.created == [summary.NAME]
    assert summary.candidate(tmp_path, cfg)['periodic_summary']['target'] == 'slack:' + held['record']['id']


def test_the_summary_channel_never_becomes_the_card_channel(tmp_path):
    # cards on Slack without their channel yet, ops notices on Discord: the patient setup does not run
    cfg = requested({**config(), 'notify_system_target': 'discord:1000000000000000001'})
    cfg['notify']['slack'].pop('channel_id', None)
    assert cfg['notify']['interactive'] == 'slack' and not summary.completes_connection(cfg)
    summary.prepare(tmp_path, cfg)
    assert consume_summary(tmp_path, Client())['state'] == 'verified'
    saved = summary.candidate(tmp_path, cfg)
    assert saved['periodic_summary']['target'].startswith('slack:C')
    assert 'channel_id' not in saved['notify']['slack']


def test_setup_asks_for_the_connection_a_summary_only_destination_needs():
    import mcs_config
    import setup_wizard
    gates = {key: gate for _title, items in setup_wizard.WIZARD for key, _kind, _default, _text, gate in items}
    # standalone sends the summary itself: its transport is asked for like any other text destination
    cfg = {'runtime_mode': 'standalone', 'notify_target': 'local', 'notify': {'interactive': 'off'},
           'periodic_summary': {'enabled': True, 'target': 'discord:1000000000000000001'}}
    assert mcs_config.transport_enabled(cfg, 'discord') and gates['notify.discord.channel_id'](cfg)
    assert not mcs_config.transport_enabled(cfg, 'slack')
    cfg['periodic_summary']['target'] = 'slack:C000000003'
    assert gates['notify.slack.channel_id'](cfg) and gates['notify.slack.profile'](cfg)
    cfg['periodic_summary']['enabled'] = False
    assert not mcs_config.transport_enabled(cfg, 'slack') and not gates['notify.slack.channel_id'](cfg)
    # Hermes sends text itself, so only the Slack connection (and the channel ID its schema needs) is asked
    hermes = {'runtime_mode': 'hermes', 'notify': {'interactive': 'off'}, 'notify_target': 'slack:C000000001',
              'notify_system_target': 'slack:C000000002', 'periodic_summary': {'enabled': True, 'target': 'slack:new'}}
    assert gates['notify.slack.channel_id'](hermes) and not mcs_config.transport_enabled(hermes, 'slack')
    hermes['periodic_summary']['target'] = 'discord:1000000000000000001'
    assert not mcs_config.transport_enabled(hermes, 'discord')

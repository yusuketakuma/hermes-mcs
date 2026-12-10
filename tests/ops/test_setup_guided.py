"""Synthetic checks for the beginner setup path; no live services."""
import lifecycle_io
import setup_wizard
import json

import pytest

import mcs_setup
import mcs_util
import semantic_policy
import cloud_policy
from test_mcs_setup import _init_env


@pytest.mark.parametrize('kind,answer,expected', [
    ('bool', 'はい', True), ('bool', 'いいえ', False), ('bool', '2', False),
    ('choice:hermes,standalone', '2', 'standalone'),
    ('choice:off,slack,discord,lineworks', '2', 'slack'),
])
def test_numbered_and_japanese_answers(kind, answer, expected):
    assert setup_wizard.parse_answer(kind, answer) == (True, expected)


def test_recommended_path_keeps_settings_and_collects_authority(monkeypatch):
    cfg = {'runtime_mode': 'standalone', 'mcs_login_id': 'synthetic-login',
           'notify_target': 'slack:C1234567890', 'trickle_pages': 7,
           'notify': {'interactive': 'slack', 'slack': {'channel_id': 'C1234567890'}}}
    answers = {'notify.slack.profile': 'default', 'notify.slack.application_id': 'A1234567890',
               'notify.slack.team_id': 'T1234567890',
               'notify.slack.allowed_user_ids': 'U1234567890',
               'notify.slack.project_ids': '101', 'drug_map.bundled': 'いいえ'}
    seen = []

    def answer(prompt):
        key = prompt.split('設定項目: ', 1)[1].split()[0].rstrip(':')
        assert key not in seen, f'fixture answer was rejected: {key}'
        seen.append(key)
        return answers.get(key, '')

    monkeypatch.setattr('builtins.input', answer)
    setup_wizard.wizard(cfg)
    assert 'trickle_pages' not in seen and cfg['trickle_pages'] == 7
    assert 'semantic.mode' not in seen and 'mode' not in cfg.get('semantic', {})
    assert semantic_policy.semantic_config(cfg, key_present=False)[0]['mode'] == 'assist'
    assert semantic_policy.semantic_config(cfg, key_present=True)[0]['mode'] == 'assist'
    assert semantic_policy.semantic_config(cfg, key_present=True)[0]['daily_request_budget'] == 10000
    assert 'cloud_llm' not in cfg
    cloud, errors = cloud_policy.cloud_config(cfg, key_present=True)
    assert errors == [] and cloud['mode'] == 'on'
    assert (cloud['daily_cost_limit_usd'], cloud['monthly_cost_limit_usd']) == (40, 360)
    assert cloud_policy.cloud_config(cfg, key_present=False)[0]['mode'] == 'off'
    assert cfg['notify']['slack']['allowed_user_ids'] == ['U1234567890']
    assert cfg['notify']['slack']['project_ids'] == [101]
    assert mcs_setup.validate_config(cfg)[0] == []


def test_standalone_slack_wizard_reprompts_project_ids_when_auto_off(monkeypatch, capsys):
    cfg = {'runtime_mode': 'standalone', 'mcs_login_id': 'synthetic-login',
           'notify_target': 'slack:C1234567890',
           'notify': {'interactive': 'slack', 'slack': {'channel_id': 'C1234567890'}}}
    project_answers = []

    def answer(key, kind, default, desc, cur, present=False, *, allow_back=False):
        if key == 'setup_detail':
            return 'recommended'
        if key == 'notify.slack.project_ids_auto':
            return False
        if key == 'notify.slack.project_ids':
            project_answers.append(True)
            return [] if len(project_answers) == 1 else [101]
        return cur if present else default if default is not None else setup_wizard.UNSET

    monkeypatch.setattr(setup_wizard, 'ask', answer)
    setup_wizard.wizard(cfg)
    assert len(project_answers) == 2
    assert cfg['notify']['slack']['project_ids'] == [101]
    assert '1件以上のプロジェクトIDを入力してください' in capsys.readouterr().out


def test_recommended_path_preserves_explicit_semantic_off(monkeypatch):
    cfg = {'mcs_login_id': 'synthetic-login', 'notify_target': 'local',
           'semantic': {'mode': 'off', 'daily_request_budget': 17}}
    seen = []

    def answer(prompt):
        key = prompt.split('設定項目: ', 1)[1].split()[0].rstrip(':')
        assert key not in seen, f'fixture answer was rejected: {key}'
        seen.append(key)
        return 'いいえ' if key == 'drug_map.bundled' else ''

    monkeypatch.setattr('builtins.input', answer)
    setup_wizard.wizard(cfg)
    assert 'semantic.mode' not in seen
    assert cfg['semantic'] == {'mode': 'off', 'daily_request_budget': 17}
    for key_present in (False, True):
        actual, errors = semantic_policy.semantic_config(cfg, key_present=key_present)
        assert not errors
        assert actual['mode'] == 'off' and actual['daily_request_budget'] == 17


@pytest.mark.parametrize('daily,monthly', [(None, None), (0, 0), (2, 20)])
def test_recommended_path_preserves_explicit_cloud_caps_and_scope(monkeypatch, daily, monthly):
    cloud = {'mode': 'off', 'project_ids': [101], 'exclude_project_ids': [102],
             'daily_cost_limit_usd': daily, 'monthly_cost_limit_usd': monthly}
    cfg = {'mcs_login_id': 'synthetic-login', 'notify_target': 'local', 'cloud_llm': dict(cloud)}
    monkeypatch.setattr('builtins.input', lambda prompt: 'いいえ' if 'drug_map.bundled' in prompt else '')
    setup_wizard.wizard(cfg)
    assert cfg['cloud_llm'] == cloud
    for key_present in (False, True):
        normalized, errors = cloud_policy.cloud_config(cfg, key_present=key_present)
        assert errors == [] and normalized['mode'] == 'off'
        assert (normalized['daily_cost_limit_usd'], normalized['monthly_cost_limit_usd']) == (daily, monthly)
        assert normalized['project_ids'] == [101] and normalized['exclude_project_ids'] == [102]


def test_required_unknown_does_not_invent_an_identifier(monkeypatch, capsys):
    answers = iter(['?', '', 'synthetic-login'])
    monkeypatch.setattr('builtins.input', lambda prompt: next(answers))
    assert setup_wizard.ask('mcs_login_id', 'req', None, 'ログインID', None) == 'synthetic-login'
    output = capsys.readouterr().out
    assert '管理者に確認' in output and '必須項目' in output


@pytest.mark.parametrize('interruption', ['q', EOFError, KeyboardInterrupt])
def test_cancellation_does_not_write_config_or_secrets(monkeypatch, tmp_path, capsys, interruption):
    _init_env(monkeypatch, tmp_path, {'mcs_login_id': 'synthetic-login', 'notify_target': 'slack'})

    def answer(prompt):
        if isinstance(interruption, str):
            return interruption
        raise interruption

    monkeypatch.setattr('builtins.input', answer)
    monkeypatch.setattr(mcs_setup, '_init_store_secrets', lambda *a: pytest.fail('secret write'))
    assert mcs_setup.main(['init']) == 130
    assert json.loads((tmp_path / 'c.json').read_text()) == {
        'mcs_login_id': 'synthetic-login', 'notify_target': 'slack'}
    assert '保存していません' in capsys.readouterr().out


@pytest.mark.parametrize('interruption', [EOFError, KeyboardInterrupt])
@pytest.mark.parametrize('existing', [False, True])
def test_cancellation_during_password_input_does_not_claim_config_saved(
        monkeypatch, tmp_path, capsys, interruption, existing):
    cfg = {'mcs_login_id': 'synthetic-login', 'notify_target': 'slack', 'trickle_pages': 7}
    _init_env(monkeypatch, tmp_path, cfg)
    path = tmp_path / 'c.json'
    original = json.dumps(cfg).encode()
    if existing:
        path.write_bytes(original)
    else:
        path.unlink()
    monkeypatch.setattr(setup_wizard, 'wizard', lambda cfg, **kwargs: cfg.update(trickle_pages=2))
    monkeypatch.setattr(setup_wizard, 'confirm_save', lambda cfg, **kwargs: True)

    def interrupt(prompt):
        raise interruption('synthetic-private-input')

    monkeypatch.setattr(mcs_setup.getpass, 'getpass', interrupt)
    monkeypatch.setattr(lifecycle_io, 'store_keychain', lambda *a: pytest.fail('secret write'))
    monkeypatch.setattr(mcs_setup, '_init_save_config', lambda *a: pytest.fail('config write'))
    assert mcs_setup.main(['init', '--login-id', 'synthetic-login', '--notify-target', 'slack']) == 130
    assert path.exists() is existing
    if existing:
        assert path.read_bytes() == original
    assert not (tmp_path / '.env').exists()
    output = capsys.readouterr().out
    assert '今回の変更は設定ファイルに保存していません' in output
    assert '途中まで保存した設定は残っています' not in output
    assert 'synthetic-private-input' not in output


@pytest.mark.parametrize('interruption', [EOFError, KeyboardInterrupt])
def test_cancellation_after_save_reports_partial_progress(monkeypatch, tmp_path, capsys, interruption):
    _init_env(monkeypatch, tmp_path, {'mcs_login_id': 'synthetic-login', 'notify_target': 'slack'})

    def interrupt(*args):
        raise interruption

    monkeypatch.setattr(mcs_setup, '_apply_plugin_integration', interrupt)
    assert mcs_setup.main(['init', '--yes']) == 130
    assert (tmp_path / 'c.json').exists()
    assert '途中まで保存した設定は残っています' in capsys.readouterr().out


@pytest.mark.parametrize('interruption', [EOFError, KeyboardInterrupt])
@pytest.mark.parametrize('check_status', [0, 1])
def test_reinit_after_saved_cancellation_keeps_choices_and_returns_check_result(
        monkeypatch, tmp_path, capsys, interruption, check_status):
    initial = {'runtime_mode': 'standalone', 'notify_system_target': 'slack:G1234567890',
               'notify': {'slack': {'channel_id': 'C1234567890'}}}
    _init_env(monkeypatch, tmp_path, initial)
    path = tmp_path / 'c.json'
    monkeypatch.setattr(mcs_util, 'load_config', lambda: (
        json.loads(path.read_text()) if path.exists() else dict(initial)))
    monkeypatch.setattr(mcs_setup.getpass, 'getpass', lambda _: '')
    monkeypatch.setattr(lifecycle_io, 'store_keychain', lambda *a: pytest.fail('secret write'))
    answers = {
        'setup.save': 'はい',
        'mcs_login_id': 'synthetic-login', 'notify_target': 'slack:C1234567890',
        'notify.interactive': '2', 'notify.slack.profile': 'synthetic-profile',
        'notify.slack.application_id': 'A1234567890', 'notify.slack.team_id': 'T1234567890',
        'notify.slack.allowed_user_ids': 'U1234567890', 'notify.slack.project_ids': '101',
    }
    seen = set()

    def answer(prompt):
        key = prompt.split('設定項目: ', 1)[1].split()[0].rstrip(':')
        assert key not in seen, f'fixture answer was rejected: {key}'
        seen.add(key)
        return answers.get(key, '')

    def interrupt(*args):
        raise interruption

    monkeypatch.setattr('builtins.input', answer)
    monkeypatch.setattr(mcs_setup, '_apply_plugin_integration', interrupt)
    assert mcs_setup.main(['init']) == 130
    saved = json.loads(path.read_text())
    assert saved['runtime_mode'] == 'standalone'
    assert saved['notify_target'] == 'slack:C1234567890'
    assert saved['notify']['slack']['allowed_user_ids'] == ['U1234567890']
    assert saved['notify']['slack']['project_ids'] == [101]
    assert path.stat().st_mode & 0o777 == 0o600
    assert '途中まで保存した設定は残っています' in capsys.readouterr().out

    answers.clear()
    answers['setup.save'] = 'はい'
    seen.clear()
    integrated, checked = [], []
    monkeypatch.setattr(mcs_setup, '_apply_plugin_integration',
                        lambda cfg, args: integrated.append(cfg) or True)
    monkeypatch.setattr(mcs_setup, '_init_standalone_connectors', lambda *a: True)
    monkeypatch.setattr(mcs_setup, 'cmd_check', lambda args: checked.append(True) or check_status)
    assert mcs_setup.main(['init']) == check_status
    assert integrated == [saved] and checked == [True]
    assert json.loads(path.read_text()) == saved
    assert path.stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / '.env').exists()
    assert ('利用開始に必要な確認が残っています' in capsys.readouterr().out) is bool(check_status)


def test_choices_follow_the_question_and_explain_slack_recommendation(monkeypatch, capsys):
    def answer(prompt):
        output = capsys.readouterr().out
        assert output.index('通知画面の形式') < output.index('1. カードを使わない（文字だけの通知）')
        assert 'Slack のカード通知（通知を使う場合の推奨）' in output
        assert '初期値' in output
        assert '番号を選んでください' in prompt
        return ''

    monkeypatch.setattr('builtins.input', answer)
    assert setup_wizard.ask('notify.interactive', 'choice:off,slack,discord,lineworks',
                         'off', '通知画面の形式', None) == 'off'


def test_notification_target_help_explains_where_to_find_id(monkeypatch, capsys):
    answers = iter(['?', 'slack:C0123456789'])
    monkeypatch.setattr('builtins.input', lambda prompt: next(answers))
    assert setup_wizard.ask('notify_target', 'req', None, '通知先', None) == 'slack:C0123456789'
    output = capsys.readouterr().out
    assert 'チャンネル名 → 詳細の最下部' in output
    assert 'docs/guides/EASY_SETUP.md' in output
    assert 'docs/guides/INSTALLATION.md' in output


def test_wizard_back_returns_one_item_and_restores_prior_value(monkeypatch, capsys):
    monkeypatch.setattr(setup_wizard, "WIZARD", [("確認対象", [
        ("first", "opt", None, "最初", None),
        ("second", "opt", None, "次", None),
    ])])
    answers = iter(["detailed", "wrong", "b", "", "done"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    cfg = {"first": "original"}
    assert setup_wizard.wizard(cfg) == 2
    assert cfg == {"first": "original", "second": "done"}
    assert "1つ前の項目へ戻るときは b" in capsys.readouterr().out


def test_back_at_confirmation_requires_a_boolean_answer(monkeypatch):
    answers = iter(["b", "2"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert setup_wizard.ask("reuse", "bool", True, "再利用", None) is False


def test_back_recounts_sections_when_answer_disables_one(monkeypatch, capsys):
    monkeypatch.setattr(setup_wizard, "WIZARD", [
        ("選択", [("enable", "bool", False, "有効", None)]),
        ("詳細", [("detail", "opt", None, "詳細", lambda cfg: cfg.get("enable"))]),
        ("終了", [("last", "opt", None, "終了", None)]),
    ])
    answers = iter(["detailed", "1", "b", "2", "done"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    cfg = {}
    assert setup_wizard.wizard(cfg) == 3
    assert cfg == {"enable": False, "last": "done"}
    assert "【手順 2】終了（現在の選択では全2段階）" in capsys.readouterr().out


def test_back_from_a_new_block_leaves_no_empty_block_behind(monkeypatch):
    """Fails without the fix: going back left notify.slack = {}, which the save rejects."""
    import copy
    group = next(group for group in setup_wizard.WIZARD if group[0] == 'Slackの接続先と操作できる人')
    monkeypatch.setattr(setup_wizard, 'WIZARD', [group])
    cfg = {'mcs_login_id': 'synthetic', 'notify_target': 'slack:new', 'notify': {'interactive': 'slack'}}
    answers = iter(['recommended', 'ops', 'b', 'ops', 'A1234567890', 'T1234567890', 'U1234567890'])
    seen = []

    def answer(prompt):
        seen.append((prompt, copy.deepcopy(cfg)))
        return next(answers)

    monkeypatch.setattr('builtins.input', answer)
    setup_wizard.wizard(cfg)
    prompt, at_reask = seen[3]
    assert 'notify.slack.profile' in prompt
    assert at_reask == {'mcs_login_id': 'synthetic', 'notify_target': 'slack:new', 'notify': {'interactive': 'slack'}}
    assert cfg['notify']['slack']['profile'] == 'ops'


def test_invalid_answer_reasks_only_that_item_and_keeps_earlier_answers(monkeypatch, capsys):
    """Fails without the fix: 99 was stored and only the final save validation rejected it."""
    monkeypatch.setattr(setup_wizard, 'WIZARD', [('確認対象', [
        ('self_posts', 'bool', False, '自分の投稿', None),
        ('trickle_pages', 'int', 3, '遡るページ数', None),
        ('daily_digest.hour_jst', 'int', 8, '送信時刻', None),
        ('notify_target', 'opt', None, '送り先', None),
    ])])
    answers = iter(['detailed', '1', '99', '0', '5', '24', '9', '', 'local'])
    keys = []

    def answer(prompt):
        keys.append(prompt.split('設定項目: ', 1)[1].split()[0].rstrip(':'))
        return next(answers)

    monkeypatch.setattr('builtins.input', answer)
    cfg = {}
    setup_wizard.wizard(cfg)
    assert keys == ['setup_detail', 'self_posts', 'trickle_pages', 'trickle_pages', 'trickle_pages',
                    'daily_digest.hour_jst', 'daily_digest.hour_jst', 'notify_target', 'notify_target']
    assert cfg == {'self_posts': True, 'trickle_pages': 5, 'daily_digest': {'hour_jst': 9},
                   'notify_target': 'local'}
    output = capsys.readouterr().out
    assert '1から40までの整数' in output and '0から23までの整数' in output and '必須項目です' in output


@pytest.mark.parametrize('interactive,target,accepted', [
    ('slack', '', True), ('slack', 'slack:new', True), ('off', 'slack:new', True),
    ('off', '', False), ('discord', '', False)])
def test_blank_patient_target_is_accepted_only_for_slack_channel_creation(monkeypatch, interactive, target, accepted):
    monkeypatch.setattr(setup_wizard, 'WIZARD', [('送り先', [('notify_target', 'opt', None, '送り先', None)])])
    answers = iter(['detailed', target, 'local'])
    keys = []

    def answer(prompt):
        keys.append(prompt.split('設定項目: ', 1)[1].split()[0].rstrip(':'))
        return next(answers)

    monkeypatch.setattr('builtins.input', answer)
    cfg = {'notify': {'interactive': interactive}}
    setup_wizard.wizard(cfg)
    assert keys == ['setup_detail', 'notify_target'] + ([] if accepted else ['notify_target'])
    assert cfg.get('notify_target') == ((target or None) if accepted else 'local')


@pytest.mark.parametrize('bad', [UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte'), '\udcff'])
def test_undecodable_input_is_asked_again_instead_of_failing(monkeypatch, capsys, bad):
    """Fails without the fix: the decode error escaped as a traceback and a lone surrogate reached the config."""
    answers = iter([bad, 'synthetic-login'])

    def answer(prompt):
        value = next(answers)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr('builtins.input', answer)
    assert setup_wizard.ask('mcs_login_id', 'req', None, 'ログインID', None) == 'synthetic-login'
    assert '読み取れない文字' in capsys.readouterr().out


@pytest.mark.parametrize('key,kind,cfg,bad,good,expected', [
    ('semantic.daily_request_budget', 'int', {}, '-3', '100', 100),
    ('semantic.project_ids', 'intlist', {}, '0', '5', [5]),
    ('notify.slack.project_ids', 'intlist', {'runtime_mode': 'standalone'}, '0', '7', [7]),
    ('notify.discord.project_ids', 'intlist', {'runtime_mode': 'standalone'}, '-1', '7', [7]),
])
def test_items_checked_only_by_a_section_validator_are_reasked(monkeypatch, capsys, key, kind, cfg, bad, good, expected):
    """Fails without the fix: the semantic and scope checks never ran on the probe, so the bad value was stored
    and only the final save validation rejected it, dropping every answer."""
    monkeypatch.setattr(setup_wizard, 'WIZARD', [('確認対象', [(key, kind, None, '確認', None)])])
    answers = iter(['detailed', bad, good])
    keys = []

    def answer(prompt):
        keys.append(prompt.split('設定項目: ', 1)[1].split()[0].rstrip(':'))
        return next(answers)

    monkeypatch.setattr('builtins.input', answer)
    cfg = dict(cfg)
    setup_wizard.wizard(cfg)
    assert keys == ['setup_detail', key, key]
    assert setup_wizard.get_key(cfg, key) == expected


def test_empty_project_list_is_accepted_while_projects_resolve_automatically(monkeypatch):
    monkeypatch.setattr(setup_wizard, 'WIZARD', [('確認対象', [
        ('notify.slack.project_ids_auto', 'bool', False, '自動解決', None),
        ('notify.slack.project_ids', 'intlist', [], '対象', None),
    ])])
    answers = iter(['detailed', 'y', ''])
    keys = []

    def answer(prompt):
        keys.append(prompt.split('設定項目: ', 1)[1].split()[0].rstrip(':'))
        return next(answers)

    monkeypatch.setattr('builtins.input', answer)
    cfg = {'runtime_mode': 'standalone'}
    setup_wizard.wizard(cfg)
    assert keys == ['setup_detail', 'notify.slack.project_ids_auto', 'notify.slack.project_ids']
    assert cfg['notify']['slack'] == {'project_ids_auto': True, 'project_ids': []}


@pytest.mark.parametrize('interactive', ['slack', 'discord', 'lineworks'])
def test_answer_depending_on_the_chosen_notification_format_is_accepted(monkeypatch, interactive):
    """Fails without the fix: the item was judged on an empty config (notify.interactive off), so a valid
    'y' for signals.notify was rejected and the item was asked again."""
    monkeypatch.setattr(setup_wizard, 'WIZARD', [('確認対象', [
        ('signals.notify', 'bool', False, '通知カードに表示', None)])])
    answers = iter(['detailed', 'y', 'n'])
    keys = []

    def answer(prompt):
        keys.append(prompt.split('設定項目: ', 1)[1].split()[0].rstrip(':'))
        return next(answers)

    monkeypatch.setattr('builtins.input', answer)
    cfg = {'notify': {'interactive': interactive}}
    setup_wizard.wizard(cfg)
    assert keys == ['setup_detail', 'signals.notify']
    assert cfg['signals'] == {'notify': True}


def test_signals_notify_is_still_rejected_when_cards_are_off():
    assert setup_wizard.item_problem({'notify': {'interactive': 'off'}}, 'signals.notify', True)
    assert setup_wizard.item_problem({'notify': {'interactive': 'slack'}}, 'signals.notify', True) is None


def test_lineworks_room_must_match_the_target_answered_earlier(monkeypatch, capsys):
    """Fails without the fix: channel_id was judged without notify_target, so room2 was stored and the save
    validation rejected the whole config, dropping every answer."""
    monkeypatch.setattr(setup_wizard, 'WIZARD', [('LINE WORKS', [
        ('notify_target', 'opt', None, '送り先', None),
        ('notify.lineworks.channel_id', 'req', None, 'トークルーム', None)])])
    answers = iter(['detailed', 'lineworks:room1', 'room2', 'room1'])
    keys = []

    def answer(prompt):
        keys.append(prompt.split('設定項目: ', 1)[1].split()[0].rstrip(':'))
        return next(answers)

    monkeypatch.setattr('builtins.input', answer)
    cfg = {'notify': {'interactive': 'lineworks'}}
    setup_wizard.wizard(cfg)
    assert keys == ['setup_detail', 'notify_target', 'notify.lineworks.channel_id', 'notify.lineworks.channel_id']
    assert cfg['notify_target'] == 'lineworks:room1'
    assert cfg['notify']['lineworks']['channel_id'] == 'room1'
    assert 'LINE WORKSの送信先は' in capsys.readouterr().out
    # Changing the target on a re-run is not blocked by the older room: the later item is asked next.
    stale = {'notify': {'interactive': 'lineworks', 'lineworks': {'channel_id': 'room1'}}}
    assert setup_wizard.item_problem(stale, 'notify_target', 'lineworks:room9') is None


def test_discord_role_must_not_be_the_server_id_answered_earlier(monkeypatch, capsys):
    """Fails without the fix: allowed_role_ids was judged without guild_id, so the @everyone role (equal to the
    server id) was stored and the save validation rejected the whole config, dropping every answer."""
    monkeypatch.setattr(setup_wizard, 'WIZARD', [('Discord', [
        ('notify.discord.guild_id', 'req', None, 'サーバー', None),
        ('notify.discord.allowed_role_ids', 'csv', None, 'ロール', None)])])
    answers = iter(['detailed', '111', '111', '222'])
    keys = []

    def answer(prompt):
        keys.append(prompt.split('設定項目: ', 1)[1].split()[0].rstrip(':'))
        return next(answers)

    monkeypatch.setattr('builtins.input', answer)
    cfg = {'runtime_mode': 'standalone', 'notify': {'interactive': 'discord'}}
    setup_wizard.wizard(cfg)
    assert keys == ['setup_detail', 'notify.discord.guild_id',
                    'notify.discord.allowed_role_ids', 'notify.discord.allowed_role_ids']
    assert cfg['notify']['discord']['guild_id'] == '111'
    assert cfg['notify']['discord']['allowed_role_ids'] == ['222']
    assert '@everyone' in capsys.readouterr().out

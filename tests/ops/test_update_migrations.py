"""Synthetic, idempotent pre-merge migration of installation options."""
import json

import install_options
import mcs_config
import pytest
import safe_io
import update_migrations
import cloud_policy
import provider_settings


def put(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)


def test_migration_keeps_legacy_and_unrelated_fields_and_is_idempotent(tmp_path):
    config, legacy = tmp_path / 'config.json', tmp_path / 'install_options.json'
    credential, database = tmp_path / '.env', tmp_path / 'synthetic.db'
    credential.write_text('SYNTHETIC_CREDENTIAL=do-not-output\n')
    database.write_bytes(b'synthetic-only-data')
    put(config, {'mcs_login_id': 'synthetic', 'notify_target': 'local', 'unknown': {'keep': 1}})
    put(legacy, {'v': 1, 'install_args': ['--no-llm']})
    before_legacy = legacy.read_bytes()
    baseline = install_options.inspect(config, legacy)
    stages = []
    assert update_migrations.apply(config, legacy, baseline, lambda: stages.append('pending'))
    assert json.loads(config.read_text()) == {'mcs_login_id': 'synthetic', 'notify_target': 'local',
                                              'unknown': {'keep': 1}, 'install_args': ['--no-llm']}
    assert legacy.read_bytes() == before_legacy and stages == ['pending']
    assert credential.read_text() == 'SYNTHETIC_CREDENTIAL=do-not-output\n'
    assert database.read_bytes() == b'synthetic-only-data'
    before = (config.read_bytes(), config.stat().st_ino)
    assert not update_migrations.apply(config, legacy, install_options.inspect(config, legacy),
                                       lambda: pytest.fail('no-op wrote journal'))
    assert (config.read_bytes(), config.stat().st_ino) == before


def test_migration_stops_on_changed_record_before_journal_or_publication(tmp_path):
    config, legacy = tmp_path / 'config.json', tmp_path / 'install_options.json'
    put(config, {'other': 1})
    put(legacy, {'v': 1, 'install_args': []})
    baseline = install_options.inspect(config, legacy)
    put(legacy, {'v': 1, 'install_args': ['--no-llm']})
    original = config.read_bytes()
    with pytest.raises(update_migrations.MigrationError):
        update_migrations.apply(config, legacy, baseline, lambda: pytest.fail('unexpected journal'))
    assert config.read_bytes() == original
    assert json.loads(legacy.read_text())['install_args'] == ['--no-llm']


def test_interruption_after_publication_is_resumable_without_replacing_user_data(monkeypatch, tmp_path):
    config, legacy = tmp_path / 'config.json', tmp_path / 'install_options.json'
    put(config, {'unknown': {'keep': True}})
    put(legacy, {'v': 1, 'install_args': ['--no-brew']})
    before_legacy = legacy.read_bytes()
    baseline = install_options.inspect(config, legacy)
    monkeypatch.setattr(safe_io, 'fsync_dir', lambda *_a, **_k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(update_migrations.MigrationError, match='publication_unverified'):
        update_migrations.apply(config, legacy, baseline, lambda: None)
    assert json.loads(config.read_text()) == {'unknown': {'keep': True}, 'install_args': ['--no-brew']}
    assert legacy.read_bytes() == before_legacy
    assert not update_migrations.apply(config, legacy, install_options.inspect(config, legacy),
                                       lambda: pytest.fail('duplicate publication'))


def test_older_validator_treats_new_key_as_warning_and_keeps_existing_fields(monkeypatch, tmp_path):
    config, legacy = tmp_path / 'config.json', tmp_path / 'install_options.json'
    put(config, {'mcs_login_id': 'synthetic', 'notify_target': 'local'})
    put(legacy, {'v': 1, 'install_args': []})
    assert update_migrations.apply(config, legacy, install_options.inspect(config, legacy), lambda: None)
    rules = dict(mcs_config.CONFIG_RULES)
    rules.pop('install_args')
    monkeypatch.setattr(mcs_config, 'CONFIG_RULES', rules)
    errors, warnings = mcs_config.validate_config(json.loads(config.read_text()))
    assert not errors
    assert any('install_args' in warning for warning in warnings)
    assert legacy.exists()


def _provider_root(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    (tmp_path / 'data').mkdir(mode=0o700)
    raw = {'mcs_login_id': 'synthetic', 'notify_target': 'local',
           'cloud_llm': {'mode': 'off', 'provider': 'openai', 'model': 'gpt-6-luna',
                         'provider_budgets': {'openai': {'daily_cost_limit_usd': 1,
                                                         'monthly_cost_limit_usd': 10}}},
           'semantic': {'mode': 'off', 'daily_request_budget': 2},
           'unknown': {'keep': [1, None]}}
    put(tmp_path / 'config.json', raw)
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *_args: None)
    return raw


def test_provider_initial_migration_keeps_raw_values_and_split_noop(tmp_path, monkeypatch):
    raw = _provider_root(tmp_path, monkeypatch)
    assert update_migrations.migrate_provider_settings(tmp_path) is True
    common = json.loads((tmp_path / 'config.json').read_text())
    docs = common.pop('provider_settings')
    assert all(not (tmp_path / 'data' / 'provider_settings' / f'{name}.json').exists()
               for name in provider_settings.PROVIDERS)
    assert common['unknown'] == raw['unknown'] and common['cloud_llm'] == {'mode': 'off', 'provider': 'openai'}
    assert common['semantic'] == {'mode': 'off'}
    assert docs['openai'] == {'model': 'gpt-6-luna', 'budget': raw['cloud_llm']['provider_budgets']['openai']}
    assert docs['jev'] == {'daily_request_budget': 2} and docs['anthropic'] == {}
    paths = [tmp_path / 'config.json', tmp_path / 'data' / '.provider-settings-authority.json']
    before = [(p.read_bytes(), p.stat().st_ino) for p in paths]
    assert update_migrations.migrate_provider_settings(tmp_path) is False
    assert [(p.read_bytes(), p.stat().st_ino) for p in paths] == before
    # The migration moves values without changing them; its record says so.
    record, = provider_settings.change_records(tmp_path, 5)['records']
    assert (record['origin'], record['changed']) == ('update_migration', [])
    assert record['limits']['before'] == record['limits']['after']
    assert record['limits']['after']['cloud_llm.provider_budgets.openai.monthly_cost_limit_usd'] == 10
    assert record['limits']['after']['semantic.daily_request_budget'] == 2
    assert not (tmp_path / '.env').exists()


def _budget_legacy_root(tmp_path, monkeypatch, total_daily, total_monthly, budgets):
    _provider_root(tmp_path, monkeypatch)
    path = tmp_path / 'config.json'
    config = json.loads(path.read_text())
    cloud = config['cloud_llm']
    cloud['daily_cost_limit_usd'] = total_daily
    cloud['monthly_cost_limit_usd'] = total_monthly
    cloud['provider_budgets'] = budgets
    put(path, config)
    assert update_migrations.migrate_provider_settings(tmp_path) is True
    return config


def _stored_cloud_budgets(tmp_path):
    config = json.loads((tmp_path / 'config.json').read_text())
    providers = config['provider_settings']
    return (config['cloud_llm'], {name: providers[name].get('budget') for name in ('anthropic', 'openai')})


def _settings_bytes(tmp_path):
    paths = [tmp_path / 'config.json', tmp_path / 'data' / '.provider-settings-authority.json']
    return [(path.read_bytes(), path.stat().st_ino) for path in paths]


def _old_budgets():
    return {name: {'daily_cost_limit_usd': 40, 'monthly_cost_limit_usd': 175}
            for name in ('anthropic', 'openai')}


def test_cloud_budget_migration_moves_exact_old_defaults(tmp_path, monkeypatch):
    _budget_legacy_root(tmp_path, monkeypatch, 80, 350, _old_budgets())
    assert update_migrations.migrate_cloud_budget_defaults(tmp_path) is True
    cloud, budgets = _stored_cloud_budgets(tmp_path)
    assert (cloud['daily_cost_limit_usd'], cloud['monthly_cost_limit_usd']) == (40, 360)
    assert budgets == {name: {'daily_cost_limit_usd': 20, 'monthly_cost_limit_usd': 180}
                       for name in ('anthropic', 'openai')}
    record = provider_settings.change_records(tmp_path, 5)['records'][0]
    assert record['origin'] == 'update_migration'
    assert set(record['changed']) == {
        'cloud_llm.daily_cost_limit_usd', 'cloud_llm.monthly_cost_limit_usd',
        *(f'cloud_llm.provider_budgets.{name}.{field}' for name in ('anthropic', 'openai')
          for field in ('daily_cost_limit_usd', 'monthly_cost_limit_usd'))}


def test_cloud_budget_migration_keeps_custom_values(tmp_path, monkeypatch):
    custom = {'anthropic': {'daily_cost_limit_usd': 30, 'monthly_cost_limit_usd': 170},
              'openai': {'daily_cost_limit_usd': 30, 'monthly_cost_limit_usd': 180}}
    _budget_legacy_root(tmp_path, monkeypatch, 70, 400, custom)
    before = _settings_bytes(tmp_path)
    assert update_migrations.migrate_cloud_budget_defaults(tmp_path) is False
    assert _settings_bytes(tmp_path) == before
    assert _stored_cloud_budgets(tmp_path)[1] == custom


def test_cloud_budget_migration_moves_only_matching_values(tmp_path, monkeypatch):
    mixed = {'anthropic': {'daily_cost_limit_usd': 40, 'monthly_cost_limit_usd': 175},
             'openai': {'daily_cost_limit_usd': 10, 'monthly_cost_limit_usd': 174}}
    _budget_legacy_root(tmp_path, monkeypatch, 80, 400, mixed)
    assert update_migrations.migrate_cloud_budget_defaults(tmp_path) is True
    cloud, budgets = _stored_cloud_budgets(tmp_path)
    assert (cloud['daily_cost_limit_usd'], cloud['monthly_cost_limit_usd']) == (40, 400)
    assert budgets == {'anthropic': {'daily_cost_limit_usd': 20, 'monthly_cost_limit_usd': 180},
                       'openai': {'daily_cost_limit_usd': 10, 'monthly_cost_limit_usd': 174}}


def test_cloud_budget_migration_declines_a_result_rejected_by_validation(tmp_path, monkeypatch):
    _budget_legacy_root(tmp_path, monkeypatch, 80, 355, _old_budgets())
    before = _settings_bytes(tmp_path)
    assert update_migrations.migrate_cloud_budget_defaults(tmp_path) is False
    assert _settings_bytes(tmp_path) == before
    cloud, budgets = _stored_cloud_budgets(tmp_path)
    assert (cloud['daily_cost_limit_usd'], cloud['monthly_cost_limit_usd']) == (80, 355)
    assert budgets == _old_budgets()


def test_cloud_budget_migration_is_idempotent(tmp_path, monkeypatch):
    _budget_legacy_root(tmp_path, monkeypatch, 80, 350, _old_budgets())
    assert update_migrations.migrate_cloud_budget_defaults(tmp_path) is True
    before = _settings_bytes(tmp_path)
    assert update_migrations.migrate_cloud_budget_defaults(tmp_path) is False
    assert _settings_bytes(tmp_path) == before


def test_cloud_budget_migration_leaves_a_non_single_layout_untouched(tmp_path, monkeypatch):
    _provider_root(tmp_path, monkeypatch)
    path = tmp_path / 'config.json'
    config = json.loads(path.read_text())
    cloud = config['cloud_llm']
    cloud['daily_cost_limit_usd'] = 80
    cloud['monthly_cost_limit_usd'] = 350
    cloud['provider_budgets'] = _old_budgets()
    put(path, config)
    before = path.read_bytes(), path.stat().st_ino
    assert update_migrations.migrate_cloud_budget_defaults(tmp_path) is False
    assert (path.read_bytes(), path.stat().st_ino) == before
    assert not (tmp_path / 'data' / '.provider-settings-authority.json').exists()


def test_cloud_budget_migration_refuses_unreadable_settings(tmp_path):
    with pytest.raises(update_migrations.MigrationError, match='cloud_budget_defaults_unverified'):
        update_migrations.migrate_cloud_budget_defaults(tmp_path)


@pytest.mark.parametrize('damage', ['pending', 'authority_missing', 'config_missing'])
def test_provider_initial_migration_refuses_unverified_state(tmp_path, monkeypatch, damage):
    _provider_root(tmp_path, monkeypatch)
    if damage == 'pending':
        put(tmp_path / 'data' / '.provider-settings-pending.json', {'synthetic': True})
    elif damage == 'authority_missing':
        (tmp_path / 'data' / 'provider_settings').mkdir(mode=0o700)
    else:
        (tmp_path / 'config.json').unlink()
    with pytest.raises(update_migrations.MigrationError):
        update_migrations.migrate_provider_settings(tmp_path)
    if damage == 'pending':
        assert (tmp_path / 'data' / '.provider-settings-pending.json').exists()
    assert not (tmp_path / 'data' / '.provider-settings-authority.json').exists()


class _Crash(BaseException):
    """Synthetic hard stop (power loss, SIGKILL) that no in-process cleanup observes."""


def test_provider_initial_migration_keeps_pending_on_interrupted_publication(tmp_path, monkeypatch):
    _provider_root(tmp_path, monkeypatch)
    original = provider_settings._replace
    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise _Crash('synthetic interruption')
    monkeypatch.setattr(provider_settings, '_replace', interrupted)
    with pytest.raises(_Crash):
        update_migrations.migrate_provider_settings(tmp_path)
    assert (tmp_path / 'data' / '.provider-settings-pending.json').exists()
    with pytest.raises(update_migrations.MigrationError):
        update_migrations.migrate_provider_settings(tmp_path)


def test_provider_initial_migration_rejects_postcommit_readback_mismatch(tmp_path, monkeypatch):
    _provider_root(tmp_path, monkeypatch)
    original = provider_settings.consolidate_locked
    def inconsistent(*args, **kwargs):
        result = original(*args, **kwargs)
        return {**result, 'common': {}}
    monkeypatch.setattr(provider_settings, 'consolidate_locked', inconsistent)
    with pytest.raises(update_migrations.MigrationError, match='readback_unverified'):
        update_migrations.migrate_provider_settings(tmp_path)


def test_one_file_commit_retires_verified_options_and_ignores_stale_reappearances(tmp_path, monkeypatch):
    raw = _provider_root(tmp_path, monkeypatch)
    config = tmp_path / 'config.json'
    legacy = tmp_path / 'data' / 'install_options.json'
    put(legacy, {'v': 1, 'install_args': ['--no-llm'], 'future_option': {'retained': False}})
    original = legacy.read_bytes()
    needs_copy, base, options = update_migrations.plan(config, legacy)
    assert needs_copy and options == ['--no-llm']
    assert update_migrations.apply(config, legacy, base, lambda: None)
    assert legacy.read_bytes() == original
    assert update_migrations.migrate_provider_settings(tmp_path)
    archive, = (tmp_path / 'data').glob('.install-options-pre-v3-*/install_options.json')
    assert archive.read_bytes() == original and not legacy.exists()

    token = install_options.inspect(config, legacy)
    legacy.write_text('synthetic obsolete bytes')
    assert install_options.inspect(config, legacy) == token
    assert install_options.selection(config, legacy) == ['--no-llm']
    assert update_migrations.plan(config, legacy) == (False, token, None)
    assert install_options.save(config, legacy, [], token) == 0
    assert json.loads(config.read_text())['install_args'] == []
    assert json.loads(config.read_text())['unknown'] == raw['unknown']
    assert archive.read_bytes() == original and legacy.read_text() == 'synthetic obsolete bytes'
    assert not update_migrations.migrate_provider_settings(tmp_path)
    assert list((tmp_path / 'data').glob('.install-options-pre-v3-*/install_options.json')) == [archive]


@pytest.mark.parametrize('problem', ['not_copied', 'conflict', 'corrupt', 'pending'])
def test_consolidation_cannot_skip_verifying_the_legacy_options(tmp_path, monkeypatch, problem):
    raw = _provider_root(tmp_path, monkeypatch)
    config = tmp_path / 'config.json'
    legacy = tmp_path / 'data' / 'install_options.json'
    put(legacy, {'install_args': ['--no-llm']})
    if problem == 'conflict':
        put(config, {**raw, 'install_args': []})
    elif problem == 'corrupt':
        legacy.write_text('synthetic invalid')
    elif problem == 'pending':
        put(tmp_path / '.install-options-migration.pending', {})
    before = config.read_bytes(), legacy.read_bytes()
    with pytest.raises(update_migrations.MigrationError):
        update_migrations.migrate_provider_settings(tmp_path)
    assert (config.read_bytes(), legacy.read_bytes()) == before
    assert not list((tmp_path / 'data').glob('.install-options-pre-v3-*'))
    assert not (tmp_path / 'data' / '.provider-settings-authority.json').exists()


def test_single_layout_needs_migration_only_for_the_matching_legacy_record(tmp_path, monkeypatch):
    import mcs_util
    import update_preflight

    _provider_root(tmp_path, monkeypatch)
    config = tmp_path / 'config.json'
    legacy = tmp_path / 'data' / 'install_options.json'
    put(legacy, {'v': 1, 'install_args': ['--no-llm']})
    needs_copy, base, _options = update_migrations.plan(config, legacy)
    assert needs_copy and update_migrations.apply(config, legacy, base, lambda: None)
    assert update_migrations.migrate_provider_settings(tmp_path) is True

    monkeypatch.setattr(update_preflight, 'HOME', str(tmp_path))
    monkeypatch.setattr(update_preflight, 'DATA', str(tmp_path / 'data'))
    monkeypatch.setattr(mcs_util, 'CONF_PATH', str(config))
    assert update_preflight._provider_migration_needed() is False

    put(legacy, {'v': 1, 'install_args': ['--no-llm']})
    assert update_preflight._provider_migration_needed() is False

    state_path = tmp_path / 'data' / 'update_state.json'
    monkeypatch.setattr(update_preflight, 'STATE_PATH', str(state_path))
    journal = {'v': 1, 'stages': [], 'applied': [], 'attempts': {}, 'executed': {}, 'applying': {'provider_settings_migration_required': True}}
    import update_journal
    update_journal.save_state(str(state_path), journal)
    assert update_preflight._provider_migration_needed() is True
    assert update_migrations.migrate_provider_settings(tmp_path, allow_legacy_retire=True) is True
    assert not legacy.exists()

    put(legacy, {'v': 1, 'install_args': ['--no-brew']})
    assert update_preflight._provider_migration_needed() is False
    assert json.loads(legacy.read_text())['install_args'] == ['--no-brew']


def test_interruption_after_single_commit_retires_only_the_matching_legacy_record(tmp_path, monkeypatch):
    _provider_root(tmp_path, monkeypatch)
    legacy = tmp_path / 'data' / 'install_options.json'
    put(legacy, {'v': 1, 'install_args': ['--no-llm'], 'future_option': {'retained': False}})
    original = legacy.read_bytes()
    needs_copy, base, _options = update_migrations.plan(tmp_path / 'config.json', legacy)
    assert needs_copy and update_migrations.apply(tmp_path / 'config.json', legacy, base, lambda: None)
    retiring = install_options.retire_legacy

    def interrupted(path, digest):
        raise _Crash('synthetic interruption')

    monkeypatch.setattr(install_options, 'retire_legacy', interrupted)
    with pytest.raises(_Crash):
        update_migrations.migrate_provider_settings(tmp_path)
    assert legacy.read_bytes() == original
    assert (tmp_path / 'data' / '.provider-settings-authority.json').exists()

    monkeypatch.setattr(install_options, 'retire_legacy', retiring)
    import update_journal
    journal = update_journal.default_state()
    journal["applying"] = {"provider_settings_migration_required": True}
    update_journal.save_state(tmp_path / "data" / "update_state.json", journal)
    assert update_migrations.migrate_provider_settings(tmp_path) is False
    assert legacy.read_bytes() == original

    def authority_lost():
        raise ValueError("synthetic changed mode")

    with pytest.raises(update_migrations.MigrationError):
        update_migrations.migrate_provider_settings(tmp_path, before_publication=authority_lost,
                                                   allow_legacy_retire=True)
    assert legacy.read_bytes() == original
    assert update_migrations.migrate_provider_settings(tmp_path, allow_legacy_retire=True) is True
    archive, = (tmp_path / 'data').glob('.install-options-pre-v3-*/install_options.json')
    assert archive.read_bytes() == original and not legacy.exists()
    assert update_migrations.migrate_provider_settings(tmp_path) is False

    put(legacy, {'v': 1, 'install_args': ['--no-brew']})
    assert update_migrations.migrate_provider_settings(tmp_path) is False
    assert json.loads(legacy.read_text())['install_args'] == ['--no-brew']
    assert list((tmp_path / 'data').glob('.install-options-pre-v3-*/install_options.json')) == [archive]

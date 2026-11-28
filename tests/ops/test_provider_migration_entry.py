"""Synthetic legacy post-merge migration through inherited process locks."""
from ops_testkit import patch_lifecycle_lookup
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import textwrap

import pytest

import cloud_policy
import provider_settings
import update_journal
import update_migrations


_SOURCE = Path(__file__).resolve().parents[2]
_REQUIRED = (
    'mcs/core/mcs_util.py', 'mcs/core/provider_settings.py', 'mcs/core/mcs_config.py',
    'mcs/core/safe_io.py', 'mcs/llm/cloud_policy.py', 'mcs/semantic/semantic_jev.py',
)


def _git(repo, *args):
    return subprocess.run(['/usr/bin/git', '-C', str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def legacy_entry(tmp_path, monkeypatch):
    repo = tmp_path / 'checkout'
    repo.mkdir(mode=0o700)
    _git(repo, 'init', '-q')
    _git(repo, 'config', 'user.name', 'Synthetic')
    _git(repo, 'config', 'user.email', 'synthetic@example.invalid')
    for name in _REQUIRED:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('# synthetic source\n')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'synthetic reviewed reader')
    previous = _git(repo, 'rev-parse', 'HEAD')
    (repo / 'mcs/core/synthetic_version.py').write_text('# synthetic target\n')
    (repo / 'mcs/core/provider_settings.py').write_text('SINGLE_FILE_AUTHORITY_VERSION = 3\n')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'synthetic candidate')
    target = _git(repo, 'rev-parse', 'HEAD')
    runtime = tmp_path / 'runtime'
    runtime.mkdir(mode=0o700)
    data = runtime / 'data'
    data.mkdir(mode=0o700)
    config = {'mcs_login_id': 'synthetic', 'notify_target': 'local', 'runtime_mode': 'hermes',
              'cloud_llm': {'mode': 'off', 'provider': 'openai', 'model': 'gpt-6-luna',
                            'provider_budgets': {'openai': {'daily_cost_limit_usd': 1,
                                                            'monthly_cost_limit_usd': 10}}},
              'semantic': {'mode': 'off', 'daily_request_budget': 0},
              'synthetic_unknown': {'null': None, 'zero': 0, 'off': False}}
    conf = runtime / 'config.json'
    conf.write_text(json.dumps(config))
    conf.chmod(0o600)
    credential = runtime / '.env'
    credential.write_text('SYNTHETIC_CREDENTIAL=do-not-output\n')
    credential.chmod(0o600)
    state = update_journal.default_state()
    state['applying'] = {'tag': 'synthetic', 'sha': target, 'prev_sha': previous,
                         'backup_path': None, 'schema_bump': False, 'plugin_changed': False,
                         'provider_settings_migration_required': True}
    state['stages'] = [{'stage': 'post_merge', 'at': 1}]
    update_journal.save_state(data / 'update_state.json', state)
    import writer_lock
    marker = data / writer_lock.UPDATE_MARKER_NAME
    marker.write_text('synthetic hold')
    marker.chmod(0o600)
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *_args, **_kwargs: None)
    return {'repo': repo, 'runtime': runtime, 'data': data, 'marker': marker,
            'previous': previous, 'target': target, 'config': config, 'credential': credential}


_CHILD = r'''
import hashlib,json,os,sys
from pathlib import Path
source,repo,home,case,previous,target=sys.argv[1:]
sys.path.insert(0,source)
sys.path.insert(0,str(Path(source)/'mcs'))
import _mcs_path
import cloud_policy
import mcs_update as update
import update_repository as repository
import update_runtime_migration as migration
cloud_policy.provider_key=lambda *_a,**_k:None
update.REPO=repo
update.HOME=home
update.DATA=str(Path(home)/'data')
update.STATE_PATH=str(Path(update.DATA)/'update_state.json')
update.UPDATE_LOCK=str(Path(update.DATA)/'update.lock')
update.RUN_LOCK=str(Path(update.DATA)/'run.lock')
update.MARKER_PATH=str(Path(update.DATA)/__import__('writer_lock').UPDATE_MARKER_NAME)
update.REPORT_PATH=str(Path(update.DATA)/'recovery_report.json')
update._PROVIDER_PRIOR_SOURCE_WITNESSES=repository._PROVIDER_PRIOR_SOURCE_WITNESSES=frozenset({hashlib.sha256(json.dumps(
    update._split_source_tree(previous),ensure_ascii=True,separators=(',',':')).encode('ascii')).hexdigest()})
repository._SPLIT_PARENT_SOURCE_WITNESSES=(
    repository._PROVIDER_PRIOR_SOURCE_WITNESSES if case.startswith('v2_reviewed') else frozenset())
if case in ('old_reader','already_split','early_old_reader'):
    update._PROVIDER_PRIOR_SOURCE_WITNESSES=repository._PROVIDER_PRIOR_SOURCE_WITNESSES=frozenset()
events=[]
def change_mode():
    path=Path(home)/'config.json'
    config=json.loads(path.read_text())
    config['runtime_mode']=None if case.endswith('_unknown') else 'standalone'
    path.write_text(json.dumps(config)); path.chmod(0o600)
    events.append('mode-changed')
if case.startswith('mode_selected_'):
    original_prior=update._provider_prior_source_verified
    def change_after_selection(*args,**kwargs):
        verified=original_prior(*args,**kwargs)
        change_mode()
        return verified
    update._provider_prior_source_verified=migration._provider_prior_source_verified=change_after_selection
def quiesce(mode):
    events.append('quiesce:'+mode)
    if case in ('reinstall_second_stop_failure','v2_reviewed_second_stop_failure',
                'reinstall_failure_stop_unverified') and events.count('quiesce:'+mode)==2:
        raise update.UpdateError('synthetic second stop failure')
    if case.startswith('mode_quiesced_'):change_mode()
    if case=='stop_unverified':raise update.UpdateError('synthetic stop failure')
    if case=='marker_swap':
        p=Path(update.MARKER_PATH); replacement=p.with_name('synthetic-replacement')
        replacement.write_text('replacement'); replacement.chmod(0o600); os.replace(replacement,p)
    if case=='journal_swap':
        path=Path(update.STATE_PATH); saved=json.loads(path.read_text()); saved['applying']['prev_sha']='f'*40
        path.write_text(json.dumps(saved)); path.chmod(0o600)
    return []
def services():
    saved=json.loads(Path(update.STATE_PATH).read_text())
    if (saved.get('applying') or {}).get('provider_settings_migration_deferred'):
        assert json.loads(Path(home,'data','.provider-settings-authority.json').read_text())['version']==2
        assert json.loads(Path(home,'config.json').read_text()).get('provider_settings') is None
    else:
        assert json.loads(Path(home,'data','.provider-settings-authority.json').read_text())['version']==3
        assert set(json.loads(Path(home,'config.json').read_text())['provider_settings'])=={'anthropic','openai','jev'}
        assert not list((Path(update.DATA)/'provider_settings').glob('*.json'))
    if case in ('service_failure','v2_reviewed_service_failure'):raise update.UpdateError('synthetic service failure')
    events.append('services')
update._quiesce_for_mode=migration._quiesce_for_mode=quiesce
update._plan_runtime_migration=migration._plan_runtime_migration=lambda *_a,**_k:None
update._prepare_run_log=migration._prepare_run_log=lambda **_k:None
update._services_reconcile=migration._services_reconcile=services
update.restart_agents=migration.restart_agents=lambda:events.append('restart') or []
update._postcheck=migration._postcheck=lambda *_a,**_k:[]
update._enqueue_notice=migration._enqueue_notice=lambda *_a,**_k:None
if case.startswith('mode_before_publication_'):
    original_migrate=update.update_migrations.migrate_provider_settings
    def change_before_publication(root,*,before_publication=None,allow_legacy_retire=False):
        def changed_callback():
            change_mode()
            before_publication()
        return original_migrate(root,before_publication=changed_callback,allow_legacy_retire=allow_legacy_retire)
    update.update_migrations.migrate_provider_settings=change_before_publication
if case.startswith('mode_after_publication_'):
    import provider_settings
    original_commit=provider_settings.consolidate_locked
    def change_after_publication(*args,**kwargs):
        saved=original_commit(*args,**kwargs)
        change_mode()
        return saved
    provider_settings.consolidate_locked=change_after_publication
if case in ('reinstall_success','reinstall_second_stop_failure') or case.startswith('reinstall_failure'):
    update._verify_install_options_base=migration._verify_install_options_base=lambda *_a,**_k:events.append('verify-install')
    def plan(state):
        events.append('runtime-plan')
        state['applying']['runtime_migration']={'backup_path':'/synthetic-backup'}
        update.journal(state,'runtime_migration')
    def reinstall(applying):
        events.append('reinstall')
        if case.startswith('reinstall_failure'):
            # install.sh failed: the effect boundary of a pre-settings failure
            path=Path(home)/'config.json'
            if case.endswith('_settings_changed'):
                path.write_text(json.dumps({**json.loads(path.read_text()),'synthetic_changed':1}))
            elif case.endswith('_settings_unreadable'):
                path.write_text('{')
            raise update.UpdateError('install_failed: synthetic installer failure')
        applying['reinstall_done']=True
    update._plan_runtime_migration=migration._plan_runtime_migration=plan
    update._reinstall=migration._reinstall=reinstall
    update._use_migrated_runtime=migration._use_migrated_runtime=lambda *_a,**_k:events.append('use-migrated-runtime')
if case.startswith('early_'):
    def forbidden(*_a,**_k):
        events.append('forbidden-runtime-effect')
        raise RuntimeError('synthetic forbidden runtime effect')
    update._plan_runtime_migration=migration._plan_runtime_migration=forbidden
    update._verify_install_options_base=migration._verify_install_options_base=forbidden
    update._reinstall=migration._reinstall=forbidden
    update._use_migrated_runtime=migration._use_migrated_runtime=forbidden
try:
    result=update.cmd_post_merge()
except Exception as exc:
    result='error:'+type(exc).__name__
print(json.dumps({'result':result,'events':events}))
'''


def _run_child(fixture, case, *, locked=True):
    runtime, data = fixture['runtime'], fixture['data']
    update_path, run_path = data / 'update.lock', data / 'run.lock'
    descriptors = []
    for path in (update_path, run_path):
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        descriptors.append(fd)
        if locked:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    extras = []
    try:
        env = {'HOME': str(runtime), 'MCS_ROOT': str(runtime), 'MCS_UPDATE_REPO': str(fixture['repo']),
               'PATH': os.environ['PATH'], 'MCS_TEST_SANDBOX': '1', 'PYTHONDONTWRITEBYTECODE': '1',
               '_MCS_UPDATE_PM': fixture['target'], 'MCS_UPDATE_LOCK_FD': str(descriptors[0]),
               'MCS_UPDATE_RUN_LOCK_FD': str(descriptors[1])}
        previous = fixture['previous']
        if case in ('already_split', 'missing_required', 'invalid_required') or case.startswith('v2_'):
            path = data / 'update_state.json'
            value = json.loads(path.read_text())
            if case == 'invalid_required':
                value['applying']['provider_settings_migration_required'] = False
            else:
                value['applying'].pop('provider_settings_migration_required')
            update_journal.save_state(path, value)
        if case == 'unrelated_reader':
            previous = _git(fixture['repo'], 'commit-tree', previous + '^{tree}', '-m', 'synthetic unrelated reader')
            path = data / 'update_state.json'
            value = json.loads(path.read_text())
            value['applying']['prev_sha'] = previous
            update_journal.save_state(path, value)
        if case in ('missing_fd', 'early_bad_fd'):
            env.pop('MCS_UPDATE_LOCK_FD')
        elif case == 'wrong_fd':
            extra = os.open(data / 'other.lock', os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(extra, fcntl.LOCK_EX | fcntl.LOCK_NB)
            extras.append(extra)
            env['MCS_UPDATE_LOCK_FD'] = str(extra)
        elif case == 'same_fd':
            env['MCS_UPDATE_RUN_LOCK_FD'] = str(descriptors[0])
        if case == 'missing_marker':
            fixture['marker'].unlink()
        elif case == 'dirty_source':
            (fixture['repo'] / _REQUIRED[0]).write_text('# changed synthetic source\n')
        elif case == 'wrong_target':
            path = data / 'update_state.json'
            value = json.loads(path.read_text())
            value['applying']['sha'] = 'f' * 40
            update_journal.save_state(path, value)
            env['_MCS_UPDATE_PM'] = 'f' * 40
        elif case == 'wrong_stage':
            path = data / 'update_state.json'
            value = json.loads(path.read_text())
            value['stages'] = [{'stage': 'quiesce', 'at': 1}]
            update_journal.save_state(path, value)
        elif case in ('stage_regression', 'stage_unknown'):
            path = data / 'update_state.json'
            value = json.loads(path.read_text())
            stages = ['post_merge', 'services', 'reinstall'] if case == 'stage_regression' else ['post_merge', 'unknown']
            value['stages'] = [{'stage': stage, 'at': 1} for stage in stages]
            update_journal.save_state(path, value)
        if case.startswith('early_'):
            path = data / 'update_state.json'
            value = json.loads(path.read_text())
            value['applying'].update(reinstall=True, reinstall_done=False,
                                     runtime_migration={'venv': '/synthetic', 'backup_path': '/synthetic-backup'})
            stage = {'early_services': 'services', 'early_restart': 'restart',
                     'early_postcheck': 'postcheck', 'early_duplicate': 'post_merge'}.get(case)
            if stage:
                value['stages'].append({'stage': stage, 'at': 2})
            update_journal.save_state(path, value)
        if case in ('reinstall_success', 'reinstall_second_stop_failure') or case.startswith('reinstall_failure'):
            path = data / 'update_state.json'
            value = json.loads(path.read_text())
            value['applying']['reinstall'] = True
            update_journal.save_state(path, value)
        if case == 'active_owner':
            digest = hashlib.sha256(os.fsencode(os.path.realpath(runtime))).hexdigest()
            control = runtime / '.mcs-release-control' / digest
            control.mkdir(mode=0o700, parents=True)
            (control / 'release-owner.json').write_text('{}')
            (control / 'release-owner.json').chmod(0o600)
        result = subprocess.run([sys.executable, '-c', textwrap.dedent(_CHILD), str(_SOURCE),
                                 str(fixture['repo']), str(runtime), case,
                                 previous, fixture['target']],
                                env=env, pass_fds=tuple(descriptors + extras),
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout.splitlines()[-1])
    finally:
        for fd in descriptors + extras:
            os.close(fd)


def test_legacy_entry_migrates_before_services_with_real_inherited_locks(legacy_entry):
    outcome = _run_child(legacy_entry, 'success')
    assert outcome['result'] == 0
    assert outcome['events'] == ['quiesce:hermes', 'quiesce:hermes', 'services', 'restart']
    runtime = legacy_entry['runtime']
    common = json.loads((runtime / 'config.json').read_text())
    assert common['synthetic_unknown'] == legacy_entry['config']['synthetic_unknown']
    assert (runtime / '.env').read_text() == 'SYNTHETIC_CREDENTIAL=do-not-output\n'
    assert (runtime / 'data/.provider-settings-authority.json').is_file()


def _assert_head_and_journal_kept(fixture):
    # An entry refusal proved nothing about this child's hold on the update:
    # it must not reset the tree or rewrite the journal on its way out.
    assert _git(fixture['repo'], 'rev-parse', 'HEAD') == fixture['target']
    applying = update_journal.load_state(fixture['data'] / 'update_state.json')['applying']
    assert 'provider_settings_migration_rewound' not in applying, applying


@pytest.mark.parametrize('case', ['missing_fd', 'wrong_fd', 'same_fd', 'unlocked',
                                  'missing_marker', 'marker_swap', 'stop_unverified',
                                  'old_reader', 'unrelated_reader', 'wrong_target', 'wrong_stage',
                                  'dirty_source', 'journal_swap', 'stage_regression',
                                  'stage_unknown', 'active_owner', 'missing_required', 'invalid_required'])
def test_legacy_entry_refuses_before_initial_publication(legacy_entry, case):
    before = (legacy_entry['runtime'] / 'config.json').read_bytes()
    outcome = _run_child(legacy_entry, case, locked=case != 'unlocked')
    assert outcome['result'] != 0
    assert 'services' not in outcome['events'] and 'restart' not in outcome['events']
    assert (legacy_entry['runtime'] / 'config.json').read_bytes() == before
    assert not (legacy_entry['data'] / '.provider-settings-authority.json').exists()
    assert not (legacy_entry['data'] / 'provider_settings').exists()
    _assert_head_and_journal_kept(legacy_entry)


@pytest.mark.parametrize('case', ['early_bad_fd', 'early_old_reader', 'early_services',
                                  'early_restart', 'early_postcheck', 'early_duplicate'])
def test_legacy_entry_rejects_bad_evidence_before_runtime_effects(legacy_entry, case):
    before = (legacy_entry['runtime'] / 'config.json').read_bytes()
    outcome = _run_child(legacy_entry, case)
    assert outcome['result'] != 0
    assert 'forbidden-runtime-effect' not in outcome['events']
    assert 'services' not in outcome['events'] and 'restart' not in outcome['events']
    assert (legacy_entry['runtime'] / 'config.json').read_bytes() == before
    assert not (legacy_entry['data'] / '.provider-settings-authority.json').exists()
    assert not (legacy_entry['data'] / 'provider_settings').exists()
    _assert_head_and_journal_kept(legacy_entry)


def test_failure_before_settings_returns_the_tree_to_the_previous_version(legacy_entry):
    # install.sh failed inside the guarded post-merge stages, after every entry
    # proof and before any settings write: the child returns HEAD to the parent
    # tree (verified journal, unchanged settings, writers stopped again) so the
    # older parent's exact-tree rollback restores the old version.
    before = (legacy_entry['runtime'] / 'config.json').read_bytes()
    outcome = _run_child(legacy_entry, 'reinstall_failure')
    assert outcome['result'] != 0
    assert outcome['events'] == ['quiesce:hermes', 'verify-install', 'runtime-plan', 'reinstall',
                                 'quiesce:hermes']
    assert _git(legacy_entry['repo'], 'rev-parse', 'HEAD') == legacy_entry['previous']
    applying = update_journal.load_state(legacy_entry['data'] / 'update_state.json')['applying']
    assert 'provider_settings_migration_required' not in applying
    assert applying['provider_settings_migration_rewound'] is True
    assert 'provider_settings_migration_started' not in applying
    assert (legacy_entry['runtime'] / 'config.json').read_bytes() == before
    assert not (legacy_entry['data'] / '.provider-settings-authority.json').exists()
    assert legacy_entry['marker'].is_file()


@pytest.mark.parametrize('case', ['reinstall_failure_settings_changed', 'reinstall_failure_settings_unreadable',
                                  'reinstall_failure_stop_unverified'])
def test_failure_with_unknown_settings_or_stop_keeps_the_tree(legacy_entry, case):
    # The same failure, but the settings no longer equal the entry read (or
    # cannot be read), or the writers cannot be confirmed stopped again: the
    # child must not reset anything and leaves HEAD and the journal as they
    # were. Without the fix the catch-all resets HEAD before reading settings.
    path = legacy_entry['data'] / 'update_state.json'
    outcome = _run_child(legacy_entry, case)
    assert outcome['result'] != 0
    assert 'services' not in outcome['events'] and 'restart' not in outcome['events']
    _assert_head_and_journal_kept(legacy_entry)
    applying = update_journal.load_state(path)['applying']
    assert applying['provider_settings_migration_required'] is True
    assert applying['reinstall_started'] is True and 'reinstall_done' not in applying
    assert not (legacy_entry['data'] / '.provider-settings-authority.json').exists()
    assert legacy_entry['marker'].is_file()


def test_legacy_entry_reinstall_journals_then_migrates_before_services(legacy_entry):
    outcome = _run_child(legacy_entry, 'reinstall_success')
    assert outcome['result'] == 0
    assert outcome['events'] == ['quiesce:hermes', 'verify-install', 'runtime-plan', 'reinstall',
                                 'use-migrated-runtime', 'quiesce:hermes', 'services', 'restart']
    journal = update_journal.load_state(legacy_entry['data'] / 'update_state.json')
    assert [item['stage'] for item in journal['stages']] == [
        'post_merge', 'runtime_migration', 'reinstall', 'services', 'restart', 'postcheck', 'done']
    assert journal['applying'] is None and journal['applied'][-1]['reinstall_done'] is True
    assert (legacy_entry['data'] / '.provider-settings-authority.json').is_file()


def test_legacy_entry_failed_second_stop_keeps_settings_unpublished(legacy_entry):
    # The stop right before the consolidation start fails, so nothing is
    # journaled as started and settings stay unpublished. That is a failure
    # before any settings write: the child confirms the stop once more (the
    # third quiesce, which succeeds here) and returns the tree for the
    # parent's rollback, as for any other never-started failure.
    before = (legacy_entry['runtime'] / 'config.json').read_bytes()
    outcome = _run_child(legacy_entry, 'reinstall_second_stop_failure')
    assert outcome['result'] != 0
    assert outcome['events'] == ['quiesce:hermes', 'verify-install', 'runtime-plan', 'reinstall',
                                 'use-migrated-runtime', 'quiesce:hermes', 'quiesce:hermes']
    assert (legacy_entry['runtime'] / 'config.json').read_bytes() == before
    assert not (legacy_entry['data'] / '.provider-settings-authority.json').exists()
    assert not (legacy_entry['data'] / 'provider_settings').exists()
    assert legacy_entry['marker'].is_file()
    journal = update_journal.load_state(legacy_entry['data'] / 'update_state.json')
    assert journal['applying']['reinstall_done'] is True
    assert [item['stage'] for item in journal['stages']] == ['post_merge', 'runtime_migration', 'reinstall']
    assert 'provider_settings_migration_started' not in journal['applying']
    assert _git(legacy_entry['repo'], 'rev-parse', 'HEAD') == legacy_entry['previous']
    assert 'provider_settings_migration_required' not in journal['applying']
    assert journal['applying']['provider_settings_migration_rewound'] is True


def _pad_past_combined_limit(fixture):
    """Grow config.json to the read limit so it stays readable but cannot take the providers merged in."""
    import semantic_jev
    owners = {model: name for name, model in cloud_policy.PROVIDERS.items()}
    conf = fixture['runtime'] / 'config.json'
    config = json.loads(conf.read_text())
    config['synthetic_unknown'] = {**config['synthetic_unknown'], 'padding': ''}
    limit = provider_settings.CONFIG_MAX_BYTES
    # The installed file still embeds the provider values; it, not the
    # indented common part, is what every reader measures against the limit.
    config['synthetic_unknown']['padding'] = 'x' * (limit - len(json.dumps(config).encode()))
    raw = json.dumps(config).encode()
    assert len(raw) == limit
    common, providers = provider_settings.split_legacy(config, owners, jev_model=semantic_jev.JEV_MODEL)
    provider_settings._json_bytes(common)       # the common part alone fits
    with pytest.raises(ValueError, match='provider_file_too_large'):
        provider_settings._json_bytes({**common, 'provider_settings': providers})
    conf.write_bytes(raw)
    conf.chmod(0o600)
    # readable as installed, so the update reaches the commit's own size check
    assert provider_settings.read(fixture['runtime'], model_owners=owners,
                                  jev_model=semantic_jev.JEV_MODEL).get('layout') != 'single'
    return raw


def test_consolidation_refused_by_combined_size_records_no_start(legacy_entry):
    # The one-file commit refuses on its combined size before any write. That
    # refusal must not journal the consolidation start (which would hold the
    # update for recovery); it is a never-started failure the old tree can
    # take back. Without the fix the start is journaled before the commit's
    # own checks, so 'provider_settings_migration_started' is present and the
    # child leaves HEAD on the target.
    before = _pad_past_combined_limit(legacy_entry)
    outcome = _run_child(legacy_entry, 'success')
    assert outcome['result'] != 0, outcome
    assert 'services' not in outcome['events'] and 'restart' not in outcome['events']
    applying = update_journal.load_state(legacy_entry['data'] / 'update_state.json')['applying']
    assert 'provider_settings_migration_started' not in applying, applying
    assert (legacy_entry['runtime'] / 'config.json').read_bytes() == before
    assert not (legacy_entry['data'] / '.provider-settings-authority.json').exists()
    assert not (legacy_entry['data'] / '.provider-settings-pending.json').exists()
    assert not list(legacy_entry['data'].glob('.provider-settings-stage-*'))
    # nothing touched settings, so the child returns the tree for the parent's rollback
    assert _git(legacy_entry['repo'], 'rev-parse', 'HEAD') == legacy_entry['previous']
    assert applying['provider_settings_migration_rewound'] is True
    assert legacy_entry['marker'].is_file()     # released by the parent, not the child


@pytest.mark.parametrize('phase', ['selected', 'quiesced', 'before_publication', 'after_publication'])
@pytest.mark.parametrize('value', ['changed', 'unknown'])
def test_legacy_entry_mode_change_keeps_services_stopped(legacy_entry, phase, value):
    outcome = _run_child(legacy_entry, f'mode_{phase}_{value}')
    assert outcome['result'] != 0
    assert 'mode-changed' in outcome['events']
    assert ('quiesce:hermes' in outcome['events']) == (phase != 'selected')
    assert 'services' not in outcome['events'] and 'restart' not in outcome['events']
    assert legacy_entry['marker'].is_file()
    journal = update_journal.load_state(legacy_entry['data'] / 'update_state.json')
    assert journal['applying'] is not None
    assert not any(item['stage'] in ('services', 'restart', 'postcheck', 'done') for item in journal['stages'])
    authority = legacy_entry['data'] / '.provider-settings-authority.json'
    assert authority.exists() == (phase == 'after_publication')


def test_legacy_entry_existing_single_is_noop_without_old_reader_witness(legacy_entry):
    root = legacy_entry['runtime']
    assert update_migrations.migrate_provider_settings(root) is True
    files = [root / 'config.json', root / 'data/.provider-settings-authority.json']
    before = [(p.read_bytes(), p.stat().st_ino) for p in files]
    outcome = _run_child(legacy_entry, 'already_split')
    assert outcome['result'] == 0
    assert outcome['events'] == ['quiesce:hermes', 'services', 'restart']
    assert [(p.read_bytes(), p.stat().st_ino) for p in files] == before


def _previous_split(fixture):
    root = fixture['runtime']
    owners = {model: name for name, model in cloud_policy.PROVIDERS.items()}
    current = provider_settings.read(root, model_owners=owners)
    common, providers = provider_settings.split_legacy(current['common'], owners)
    provider_settings.commit(root, current['snapshot'], common, providers, selected_provider='openai',
                             model_owners=owners)
    assert json.loads((fixture['data'] / '.provider-settings-authority.json').read_text())['version'] == 2
    return providers


@pytest.mark.parametrize('reviewed', [False, True])
def test_split_parent_without_requirement_adopted_only_for_reviewed_source(legacy_entry, reviewed):
    _previous_split(legacy_entry)
    outcome = _run_child(legacy_entry, 'v2_reviewed' if reviewed else 'v2_unknown')
    root = legacy_entry['runtime']
    authority = json.loads((legacy_entry['data'] / '.provider-settings-authority.json').read_text())
    state = update_journal.load_state(legacy_entry['data'] / 'update_state.json')
    if reviewed:
        # A v2-generation parent cannot read the v3 authority in its own
        # post-child verification, so the child defers consolidation: the
        # update completes with the split layout intact and the deferral
        # journaled for the completion path.
        assert outcome == {'result': 0, 'events': ['quiesce:hermes', 'services', 'restart']}
        assert authority['version'] == 2 and state['applying'] is None
        assert state['applied'][-1]['provider_settings_migration_deferred'] is True
        assert json.loads((root / 'config.json').read_text()).get('provider_settings') is None
    else:
        assert outcome['result'] != 0 and not outcome['events']
        assert authority['version'] == 2 and 'provider_settings_migration_required' not in state['applying']


def _hermes_without_jobs(fixture):
    # Service retirement lists Hermes cron jobs; the conftest guard-bin hermes
    # exits 97, which recovery rightly escalates as cron_list_unverifiable.
    # A synthetic CLI answering an empty listing lets the real retirement run.
    hermes = fixture['runtime'].parent / 'synthetic-bin' / 'hermes'
    hermes.parent.mkdir(mode=0o700)
    hermes.write_text('#!/bin/sh\n[ "$1 $2" = "cron list" ] || exit 1\n'
                      'echo "No scheduled jobs in profile \'default\'."\n')
    hermes.chmod(0o700)
    conf = fixture['runtime'] / 'config.json'
    conf.write_text(json.dumps({**json.loads(conf.read_text()), 'hermes_bin': str(hermes)}))
    conf.chmod(0o600)


def test_split_parent_service_failure_keeps_requirement_for_recovery(legacy_entry):
    # services runs after the guarded stages: it may already have reloaded
    # writers on the new code, so the child no longer resets the tree there
    # (only failures inside the guard, with writers re-stopped, rewind). The
    # adopted requirement stays, the parent holds, and recovery finishes the
    # deferred consolidation forward on this tree's code.
    _hermes_without_jobs(legacy_entry)
    providers = _previous_split(legacy_entry)
    path = legacy_entry['data'] / 'update_state.json'
    state = update_journal.load_state(path)
    state['stages'].insert(0, {'stage': 'merge', 'at': 0})
    update_journal.save_state(path, state)
    outcome = _run_child(legacy_entry, 'v2_reviewed_service_failure')
    assert outcome['result'] != 0 and 'services' not in outcome['events']
    assert outcome['events'] == ['quiesce:hermes'], outcome
    assert legacy_entry['marker'].is_file()
    assert _git(legacy_entry['repo'], 'rev-parse', 'HEAD') == legacy_entry['target']
    crashing = update_journal.load_state(path)['applying']
    assert crashing['provider_settings_migration_required'] is True
    assert crashing['provider_settings_migration_deferred'] is True
    assert 'provider_settings_migration_rewound' not in crashing
    authority = legacy_entry['data'] / '.provider-settings-authority.json'
    assert json.loads(authority.read_text())['version'] == 2
    assert _run_recovery(legacy_entry, 'v2_reviewed')['result'] == 0
    assert json.loads(authority.read_text())['version'] == 3
    assert json.loads((legacy_entry['runtime'] / 'config.json').read_text())['provider_settings'] == providers
    assert _git(legacy_entry['repo'], 'rev-parse', 'HEAD') == legacy_entry['target']


def test_recover_returns_an_install_left_blocked_by_a_v130_parent(legacy_entry):
    # The v1.3.1 child consolidated the settings into one file, journaled
    # 'done' and restarted the writers; the v1.3.0 parent then rejected the
    # v3 authority in its own verification and exited 1 keeping the marker.
    # Its after-done bail writes nothing more, so what remains is exactly the
    # child's finished journal beside the marker.
    assert update_migrations.migrate_provider_settings(legacy_entry['runtime']) is True
    authority = legacy_entry['data'] / '.provider-settings-authority.json'
    settings = authority.read_bytes()
    assert json.loads(settings)['version'] == 3
    path = legacy_entry['data'] / 'update_state.json'
    state = update_journal.load_state(path)
    applying = state['applying']
    state['applying'] = None
    state['applied'] = [{'tag': applying['tag'], 'sha': applying['sha'], 'prev_sha': applying['prev_sha'],
                         'plugin_changed': False, 'command_id': 'synthetic-approval', 'at': 2}]
    state['stages'] = [{'stage': name, 'at': 1} for name in (
        'quiesce', 'merge', 'post_merge', 'services', 'restart', 'postcheck', 'done')]
    update_journal.save_state(path, state)
    assert legacy_entry['marker'].is_file()
    outcome = _run_recovery(legacy_entry, 'recover')
    # Only the parent's bookkeeping is finished: no stop, no rollback, no
    # second consolidation, and the marker that blocked the writers is gone.
    assert outcome['result'] == 0, outcome
    assert outcome['reports'][-1]['result'] == 'resumed_done', outcome
    assert outcome['notices'] == ['recovery_completed'], outcome
    assert outcome['events'] == ['restart-services'], outcome
    assert not legacy_entry['marker'].exists()
    recovered = update_journal.load_state(path)
    assert recovered['applying'] is None and recovered['stages'] == []
    assert recovered['applied'] == state['applied']
    assert recovered['executed']['synthetic-approval']['result'] == 'applied'
    assert _git(legacy_entry['repo'], 'rev-parse', 'HEAD') == legacy_entry['target']
    assert authority.read_bytes() == settings


@pytest.mark.parametrize('case', ['v2_reviewed', 'v2_unknown', 'default_recovery'])
def test_recover_split_parent_interrupted_before_postmerge(legacy_entry, case):
    _previous_split(legacy_entry)
    path = legacy_entry['data'] / 'update_state.json'
    state = update_journal.load_state(path)
    state['applying'].pop('provider_settings_migration_required')
    state['stages'] = [{'stage': 'merge', 'at': 1}]
    update_journal.save_state(path, state)
    outcome = _run_recovery(legacy_entry, case)
    authority = json.loads((legacy_entry['data'] / '.provider-settings-authority.json').read_text())
    if case == 'v2_reviewed':
        assert outcome['result'] == 0
        assert outcome['events'][-3:] == ['services', 'restart', 'restart-services']
        assert authority['version'] == 3
    else:
        assert outcome['result'] != 0
        assert 'services' not in outcome['events'] and 'restart' not in outcome['events']
        assert legacy_entry['marker'].is_file() and authority['version'] == 2
        assert update_journal.load_state(path) == state


_RECOVER_CHILD = r'''
import fcntl,hashlib,json,os,sys
from pathlib import Path
source,repo,home,case=sys.argv[1:]
sys.path.insert(0,source)
sys.path.insert(0,str(Path(source)/'mcs'))
import _mcs_path
import cloud_policy
import mcs_update as update
import update_repository as repository
import update_runtime_migration as migration
import update_recovery as recovery
cloud_policy.provider_key=lambda *_a,**_k:None
update.REPO=repo
update.HOME=home
update.DATA=str(Path(home)/'data')
update.STATE_PATH=str(Path(update.DATA)/'update_state.json')
update.UPDATE_LOCK=str(Path(update.DATA)/'update.lock')
update.RUN_LOCK=str(Path(update.DATA)/'run.lock')
update.MARKER_PATH=str(Path(update.DATA)/__import__('writer_lock').UPDATE_MARKER_NAME)
update.REPORT_PATH=str(Path(update.DATA)/'recovery_report.json')
saved=json.loads(Path(update.STATE_PATH).read_text())
# a finished child clears applying; its applied record keeps the same prev_sha
previous=(saved['applying'] or saved['applied'][-1])['prev_sha']
update._PROVIDER_PRIOR_SOURCE_WITNESSES=repository._PROVIDER_PRIOR_SOURCE_WITNESSES=frozenset({hashlib.sha256(json.dumps(
    update._split_source_tree(previous),ensure_ascii=True,separators=(',',':')).encode('ascii')).hexdigest()})
repository._SPLIT_PARENT_SOURCE_WITNESSES=(
    repository._PROVIDER_PRIOR_SOURCE_WITNESSES if case.startswith('v2_reviewed') else frozenset())
if case=='bad_witness':update._PROVIDER_PRIOR_SOURCE_WITNESSES=repository._PROVIDER_PRIOR_SOURCE_WITNESSES=frozenset()
events=[]
reports=[]
def locks_held():
    assert type(update._RELEASE_GATE_FD.get()) is int
    for path in (update.UPDATE_LOCK,update.RUN_LOCK):
        fd=os.open(path,os.O_RDWR)
        try:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:continue
            raise AssertionError('synthetic recovery lock not held')
        finally:os.close(fd)
def quiesce(mode):
    locks_held()
    events.append('quiesce:'+mode)
    if case=='stop_unknown':raise update.UpdateError('synthetic unverified stop')
    return []
def services():
    locks_held()
    if case in ('resume','missing_marker','commit_before','commit_after','reinstall_done','runtime_reinstall_done'):
        assert json.loads(Path(home,'data','.provider-settings-authority.json').read_text())['version']==3
        assert not list((Path(update.DATA)/'provider_settings').glob('*.json'))
    events.append('services')
update._quiesce_for_mode=migration._quiesce_for_mode=recovery._quiesce_for_mode=quiesce
update._migrate_log_tail=recovery._migrate_log_tail=lambda:None
update._check_runtime_restore=recovery._check_runtime_restore=lambda *_a:None
update._clean_stale_git_locks=recovery._clean_stale_git_locks=lambda:[]
update._awaiting_consent_marker=recovery._awaiting_consent_marker=lambda:None
update._last_report=recovery._last_report=lambda:{}
update._services_reconcile=recovery._services_reconcile=services
update.restart_agents=recovery.restart_agents=lambda *_a,**_k:events.append('restart') or []
update.restart_services=recovery.restart_services=lambda *_a,**_k:events.append('restart-services')
# _gateway_restart_if_needed reads restart_services from its own module
import update_services
update_services.restart_services=recovery.restart_services
update._postcheck=recovery._postcheck=lambda *_a,**_k:[]
update._enqueue_notice=recovery._enqueue_notice=lambda *_a,**_k:(
    notices.append(str(_k.get('notice_code'))) or notice_ids.append(_k.get('notice_id')) or True)
notices=[]
notice_ids=[]
update._report=recovery._report=lambda result,detail,**extra:reports.append({'result':result,'detail':detail,**extra})
if case=='runtime_reinstall_done':
    update._use_migrated_runtime=recovery._use_migrated_runtime=lambda *_a,**_k:events.append('use-migrated-runtime')
if case=='bad_fd':
    wrong_fd=os.open(str(Path(update.DATA)/'other.lock'),os.O_RDWR|os.O_CREAT,0o600)
    fcntl.flock(wrong_fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    original_guard=update._legacy_provider_migration_guard
    def wrong_recovery_fd(state,**kwargs):
        kwargs['recovery_fds']=(wrong_fd,kwargs['recovery_fds'][1])
        return original_guard(state,**kwargs)
    update._legacy_provider_migration_guard=recovery._legacy_provider_migration_guard=wrong_recovery_fd
if case in ('commit_before','commit_after'):
    import provider_settings
    original_commit=provider_settings.consolidate_locked
    def interrupted_commit(*args,**kwargs):
        if case=='commit_after':original_commit(*args,**kwargs)
        events.append('commit-interrupted')
        raise ValueError('synthetic interrupted commit')
    provider_settings.consolidate_locked=interrupted_commit
try:
    if case=='default_recovery':result=update.recover_interrupted()
    elif case=='stale_recovery':result=update.recover_interrupted(if_stale=True)
    elif case in ('reinstall_done','runtime_reinstall_done'):result=update.main(['reinstall-done'])
    else:result=update.main(['recover'])
except Exception as exc:
    result='error:'+type(exc).__name__
print(json.dumps({'result':result,'events':events,'reports':reports,'notices':notices,
                  'notice_ids':notice_ids}))
'''


def _run_recovery(fixture, case):
    runtime = fixture['runtime']
    db = fixture['data'] / 'ledger.db'
    if not db.exists():
        with sqlite3.connect(db) as connection:
            connection.execute('CREATE TABLE synthetic_records (value TEXT NOT NULL)')
            connection.execute('INSERT INTO synthetic_records VALUES (?)', ('synthetic',))
    before_db = db.read_bytes()
    env = {'HOME': str(runtime), 'MCS_ROOT': str(runtime), 'MCS_UPDATE_REPO': str(fixture['repo']),
           'PATH': os.environ['PATH'], 'MCS_TEST_SANDBOX': '1', 'PYTHONDONTWRITEBYTECODE': '1'}
    result = subprocess.run([sys.executable, '-c', textwrap.dedent(_RECOVER_CHILD), str(_SOURCE),
                             str(fixture['repo']), str(runtime), case],
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert db.read_bytes() == before_db
    return json.loads(result.stdout.splitlines()[-1])


def _set_recovery_required(fixture, value):
    path = fixture['data'] / 'update_state.json'
    state = update_journal.load_state(path)
    state['applying']['provider_settings_migration_required'] = value
    if [entry['stage'] for entry in state['stages']] == ['post_merge']:
        state['stages'].insert(0, {'stage': 'merge', 'at': 0})
    update_journal.save_state(path, state)


@pytest.mark.parametrize('case', ['stop_unknown', 'bad_witness', 'bad_fd', 'invalid_false',
                                  'invalid_null', 'invalid_zero', 'invalid_string'])
def test_forward_recovery_unpublished_provider_settings_remains_held(legacy_entry, case):
    value = {'invalid_false': False, 'invalid_null': None, 'invalid_zero': 0,
             'invalid_string': 'true'}.get(case, True)
    _set_recovery_required(legacy_entry, value)
    before_config = (legacy_entry['runtime'] / 'config.json').read_bytes()
    before_state = (legacy_entry['data'] / 'update_state.json').read_bytes()
    outcome = _run_recovery(legacy_entry, case)
    assert outcome['result'] != 0
    assert 'services' not in outcome['events'] and 'restart' not in outcome['events']
    if case == 'stop_unknown':
        assert outcome['result'] == 1
        assert outcome['reports'][-1]['result'] == 'provider_migration_recovery_blocked'
        assert outcome['reports'][-1]['writers_stopped'] is False
    assert legacy_entry['marker'].is_file()
    assert (legacy_entry['data'] / 'update_state.json').read_bytes() == before_state
    assert (legacy_entry['runtime'] / 'config.json').read_bytes() == before_config
    assert not (legacy_entry['data'] / '.provider-settings-authority.json').exists()
    assert not (legacy_entry['data'] / 'provider_settings').exists()


def test_provider_migration_hold_notice_names_the_stop_and_the_attempt(legacy_entry):
    # The stop is unverified here, so the notice must not claim the writers
    # are stopped, and its id names this attempt: a repeated recovery pass of
    # it is one notice, another attempt at the same target is a new notice.
    # Without the fix the code is provider_migration_blocked ("書込みを止めて
    # います") and the id is the target sha alone, the same for every attempt.
    _set_recovery_required(legacy_entry, True)
    path = legacy_entry['data'] / 'update_state.json'
    state = update_journal.load_state(path)
    state['applying'].update(command_id='synthetic-approval', at=1.5)
    update_journal.save_state(path, state)
    first = _run_recovery(legacy_entry, 'stop_unknown')
    again = _run_recovery(legacy_entry, 'stop_unknown')
    for outcome in (first, again):
        assert outcome['result'] == 1, outcome
        assert outcome['reports'][-1]['result'] == 'provider_migration_recovery_blocked', outcome
        assert outcome['reports'][-1]['writers_stopped'] is False, outcome
        assert outcome['notices'] == ['provider_migration_unstopped'], outcome
    (held,) = first['notice_ids']
    assert again['notice_ids'] == [held]
    assert held.startswith('provider-migration-unstopped-') and legacy_entry['target'][:12] not in held
    state = update_journal.load_state(path)
    state['applying']['at'] = 2.5          # a new apply of the same target journals a new start
    update_journal.save_state(path, state)
    retry = _run_recovery(legacy_entry, 'stop_unknown')
    assert retry['result'] == 1 and retry['notices'] == ['provider_migration_unstopped'], retry
    (other,) = retry['notice_ids']
    assert other.startswith('provider-migration-unstopped-') and other != held
    assert legacy_entry['marker'].is_file()


@pytest.mark.parametrize('stage', ['merge', 'post_merge'])
@pytest.mark.parametrize('missing_marker', [False, True])
def test_forward_recovery_migrates_unpublished_settings_before_services(legacy_entry, stage, missing_marker):
    _set_recovery_required(legacy_entry, True)
    path = legacy_entry['data'] / 'update_state.json'
    state = update_journal.load_state(path)
    state['stages'] = [{'stage': 'merge', 'at': 0}]
    if stage == 'post_merge':
        state['stages'].append({'stage': 'post_merge', 'at': 1})
    update_journal.save_state(path, state)
    if missing_marker:
        legacy_entry['marker'].unlink()
    outcome = _run_recovery(legacy_entry, 'missing_marker' if missing_marker else 'resume')
    assert outcome['result'] == 0
    assert outcome['events'].count('quiesce:hermes') >= 2
    assert outcome['events'][-3:] == ['services', 'restart', 'restart-services']
    assert (legacy_entry['data'] / '.provider-settings-authority.json').is_file()
    state = update_journal.load_state(path)
    assert state['applying'] is None and state['applied'][-1]['sha'] == legacy_entry['target']


@pytest.mark.parametrize('point', ['before', 'after'])
def test_forward_recovery_interrupted_commit_retries_safely(legacy_entry, point):
    _set_recovery_required(legacy_entry, True)
    before = (legacy_entry['data'] / 'update_state.json').read_bytes()
    outcome = _run_recovery(legacy_entry, 'commit_' + point)
    assert outcome['result'] != 0 and 'commit-interrupted' in outcome['events']
    assert 'services' not in outcome['events'] and 'restart' not in outcome['events']
    assert legacy_entry['marker'].is_file()
    # R4: the consolidation start is journaled at the commit's first write, so
    # a commit interrupted after it leaves exactly that record behind, and one
    # interrupted before it (no write yet) leaves the journal as it was.
    before_state = json.loads(before)
    after_state = update_journal.load_state(legacy_entry['data'] / 'update_state.json')
    started = after_state['applying'].pop('provider_settings_migration_started', None)
    assert started is (True if point == 'after' else None) and after_state == before_state
    assert 'provider_migration_blocked' in outcome['notices']
    authority = legacy_entry['data'] / '.provider-settings-authority.json'
    assert authority.exists() == (point == 'after')
    outcome = _run_recovery(legacy_entry, 'resume')
    assert outcome['result'] == 0
    assert outcome['events'][-3:] == ['services', 'restart', 'restart-services']
    assert authority.is_file()
    state = update_journal.load_state(legacy_entry['data'] / 'update_state.json')
    assert state['applying'] is None and state['applied'][-1]['sha'] == legacy_entry['target']


def test_forward_recovery_strict_split_can_resume(legacy_entry):
    assert update_migrations.migrate_provider_settings(legacy_entry['runtime']) is True
    _set_recovery_required(legacy_entry, True)
    authority = legacy_entry['data'] / '.provider-settings-authority.json'
    before = authority.read_bytes()
    outcome = _run_recovery(legacy_entry, 'split')
    assert outcome['result'] == 0
    assert outcome['events'] == ['services', 'restart', 'restart-services']
    assert authority.read_bytes() == before
    state = update_journal.load_state(legacy_entry['data'] / 'update_state.json')
    assert state['applying'] is None and state['applied'][-1]['sha'] == legacy_entry['target']


def test_forward_recovery_invalid_field_holds_even_after_split(legacy_entry):
    assert update_migrations.migrate_provider_settings(legacy_entry['runtime']) is True
    _set_recovery_required(legacy_entry, False)
    authority = legacy_entry['data'] / '.provider-settings-authority.json'
    before = authority.read_bytes()
    before_state = (legacy_entry['data'] / 'update_state.json').read_bytes()
    outcome = _run_recovery(legacy_entry, 'invalid_split')
    assert outcome['result'] != 0
    assert outcome['events'] == ['quiesce:hermes']
    assert outcome['reports'][-1]['writers_stopped'] is True
    assert legacy_entry['marker'].is_file() and authority.read_bytes() == before
    assert (legacy_entry['data'] / 'update_state.json').read_bytes() == before_state


def test_forward_recovery_old_journal_keeps_existing_behavior(legacy_entry):
    path = legacy_entry['data'] / 'update_state.json'
    state = update_journal.load_state(path)
    state['applying'].pop('provider_settings_migration_required')
    update_journal.save_state(path, state)
    outcome = _run_recovery(legacy_entry, 'old_journal')
    assert outcome['result'] == 0
    assert outcome['events'] == ['services', 'restart', 'restart-services']
    assert not (legacy_entry['data'] / '.provider-settings-authority.json').exists()
    state = update_journal.load_state(legacy_entry['data'] / 'update_state.json')
    assert state['applying'] is None and state['applied'][-1]['sha'] == legacy_entry['target']


@pytest.mark.parametrize('case', ['default_recovery', 'stale_recovery'])
def test_forward_recovery_without_manual_intent_keeps_unpublished_hold(legacy_entry, case):
    _set_recovery_required(legacy_entry, True)
    before_state = (legacy_entry['data'] / 'update_state.json').read_bytes()
    before_config = (legacy_entry['runtime'] / 'config.json').read_bytes()
    outcome = _run_recovery(legacy_entry, case)
    assert outcome['result'] == 1
    assert outcome['events'] == ['quiesce:hermes']
    assert outcome['reports'][-1]['result'] == 'provider_migration_recovery_blocked'
    assert outcome['reports'][-1]['writers_stopped'] is True
    assert legacy_entry['marker'].is_file()
    assert (legacy_entry['data'] / 'update_state.json').read_bytes() == before_state
    assert (legacy_entry['runtime'] / 'config.json').read_bytes() == before_config
    assert not (legacy_entry['data'] / '.provider-settings-authority.json').exists()
    assert not (legacy_entry['data'] / 'provider_settings').exists()


def test_reinstall_done_intent_resumes_forward_provider_migration(legacy_entry):
    _set_recovery_required(legacy_entry, True)
    path = legacy_entry['data'] / 'update_state.json'
    state = update_journal.load_state(path)
    state['applying'].update(reinstall=True, reinstall_done=False)
    update_journal.save_state(path, state)
    outcome = _run_recovery(legacy_entry, 'reinstall_done')
    assert outcome['result'] == 0
    assert outcome['events'][-3:] == ['services', 'restart', 'restart-services']
    assert (legacy_entry['data'] / '.provider-settings-authority.json').is_file()
    state = update_journal.load_state(path)
    assert state['applying'] is None and state['applied'][-1]['reinstall_done'] is True


def test_reinstall_done_recovers_after_runtime_journal_before_post_merge(legacy_entry):
    _set_recovery_required(legacy_entry, True)
    path = legacy_entry['data'] / 'update_state.json'
    state = update_journal.load_state(path)
    state['stages'] = [{'stage': 'merge', 'at': 1}, {'stage': 'runtime_migration', 'at': 2}]
    state['applying'].update(reinstall=True, reinstall_done=False,
                             runtime_migration={'backup_path': '/synthetic-backup'})
    update_journal.save_state(path, state)
    outcome = _run_recovery(legacy_entry, 'runtime_reinstall_done')
    assert outcome['result'] == 0
    assert outcome['events'].index('use-migrated-runtime') < outcome['events'].index('services')
    assert outcome['events'][-3:] == ['services', 'restart', 'restart-services']
    assert (legacy_entry['data'] / '.provider-settings-authority.json').is_file()
    state = update_journal.load_state(path)
    assert state['applying'] is None and state['applied'][-1]['reinstall_done'] is True


def test_forward_recovery_pending_provider_settings_stays_held(legacy_entry):
    _set_recovery_required(legacy_entry, True)
    pending = legacy_entry['data'] / '.provider-settings-pending.json'
    pending.write_text('{}')
    pending.chmod(0o600)
    directory = legacy_entry['data'] / 'provider_settings'
    directory.mkdir(mode=0o700)
    partial = directory / 'openai.json'
    partial.write_text('{"synthetic":true}')
    partial.chmod(0o600)
    before_partial = partial.read_bytes()
    before = (legacy_entry['data'] / 'update_state.json').read_bytes()
    outcome = _run_recovery(legacy_entry, 'pending')
    assert outcome['result'] != 0
    assert 'services' not in outcome['events'] and 'restart' not in outcome['events']
    assert legacy_entry['marker'].is_file() and pending.is_file() and partial.read_bytes() == before_partial
    assert (legacy_entry['data'] / 'update_state.json').read_bytes() == before


def test_forward_recovery_rejects_active_release_owner(legacy_entry):
    _set_recovery_required(legacy_entry, True)
    runtime = legacy_entry['runtime']
    digest = hashlib.sha256(os.fsencode(os.path.realpath(runtime))).hexdigest()
    control = runtime / '.mcs-release-control' / digest
    control.mkdir(mode=0o700, parents=True)
    owner = control / 'release-owner.json'
    owner.write_text('{}')
    owner.chmod(0o600)
    before = (legacy_entry['data'] / 'update_state.json').read_bytes()
    outcome = _run_recovery(legacy_entry, 'active_owner')
    assert outcome['result'] != 0 and outcome['events'] == []
    assert legacy_entry['marker'].is_file() and owner.read_text() == '{}'
    assert (legacy_entry['data'] / 'update_state.json').read_bytes() == before
    assert not (legacy_entry['data'] / '.provider-settings-authority.json').exists()


@pytest.mark.parametrize('child_case', ['success', 'v2_options', 'mode_selected_changed', 'mode_selected_unknown',
                                        'service_failure', 'combined_limit'])
def test_candidate_updater_extracted_to_temp_calls_real_parent_and_child(legacy_entry, tmp_path, monkeypatch, child_case):
    """Keep the parent/child FD path real; redirect only child argv to stub effects."""
    import importlib.util
    import shutil
    import local_backup
    import mcs_util
    import update_apply

    repo, runtime, data = legacy_entry['repo'], legacy_entry['runtime'], legacy_entry['data']
    if child_case == 'v2_options':
        config = runtime / 'config.json'
        config.write_text(json.dumps({**legacy_entry['config'], 'install_args': ['--no-llm']}))
        _previous_split(legacy_entry)
        options = data / 'install_options.json'
        options.write_text(json.dumps({'v': 1, 'install_args': ['--no-llm']}))
        options.chmod(0o600)
    # Construct a synthetic installed tree and copy only tracked development source.
    tracked = subprocess.run(['/usr/bin/git', '-C', str(_SOURCE), 'ls-files', '-z', '--', 'mcs/'],
                             check=True, capture_output=True).stdout.split(b'\0')
    for item in tracked:
        if not item:
            continue
        relative = Path(os.fsdecode(item))
        source = _SOURCE / relative
        if source.is_file() and not source.is_symlink():
            destination = repo / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'synthetic target updater source')
    target = _git(repo, 'rev-parse', 'HEAD')
    previous = legacy_entry['previous']
    _git(repo, 'checkout', '--detach', '-q', previous)
    update_journal.save_state(data / 'update_state.json', update_journal.default_state())
    legacy_entry['marker'].unlink()
    original_config = (runtime / 'config.json').read_bytes()
    if child_case == 'combined_limit':
        _pad_past_combined_limit(legacy_entry)
    cases = [child_case]

    # Use the exact candidate extraction routine that launches the target updater.
    spec = importlib.util.spec_from_file_location('synthetic_mcs_upgrade', _SOURCE / 'scripts/mcs_upgrade.py')
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    extracted = tmp_path / 'extracted-target'
    extracted.mkdir(mode=0o700)
    launcher.extract(str(repo), target, str(extracted), local_candidate=True)
    extracted_updater = extracted / 'mcs/ops/mcs_update.py'
    assert extracted_updater.read_bytes() == (_SOURCE / 'mcs/ops/mcs_update.py').read_bytes()
    spec = importlib.util.spec_from_file_location('synthetic_extracted_update', extracted_updater)
    updater = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(updater)
    for name, value in {
        'HOME': runtime, 'REPO': repo, 'DATA': data, 'STATE_PATH': data / 'update_state.json',
        'UPDATE_LOCK': data / 'update.lock', 'RUN_LOCK': data / 'run.lock',
        'MARKER_PATH': legacy_entry['marker'], 'REPORT_PATH': data / 'recovery_report.json',
        'RESTORE_REPORT_PATH': data / 'restore_report.json', 'LEDGER': data / 'synthetic.db',
        'BACKUP_DIR': data / 'backups', 'MANIFEST_PATH': data / 'service_manifest.json',
    }.items():
        patch_lifecycle_lookup(monkeypatch, updater, name, str(value))
    monkeypatch.setenv('HOME', str(runtime))
    monkeypatch.setattr(mcs_util, 'CONF_PATH', str(runtime / 'config.json'))
    monkeypatch.setattr(mcs_util, 'load_config', lambda: json.loads((runtime / 'config.json').read_text()))
    patch_lifecycle_lookup(monkeypatch, updater, '_apply_runtime_gate_errors', lambda *_a, **_k: [])
    patch_lifecycle_lookup(monkeypatch, updater, 'precheck_local', lambda *_a, **_k: [])
    patch_lifecycle_lookup(monkeypatch, updater, 'precheck_tag', lambda *_a, **_k: [])
    patch_lifecycle_lookup(monkeypatch, updater, '_baseline_check', lambda *_a, **_k: [])
    monkeypatch.setattr(update_apply, '_provider_bridge_verified', lambda *_a, **_k: True)
    patch_lifecycle_lookup(monkeypatch, updater, '_plan_runtime_migration', lambda *_a, **_k: None)
    patch_lifecycle_lookup(monkeypatch, updater, 'quiesce', lambda: updater._write_marker())
    patch_lifecycle_lookup(monkeypatch, updater, '_enqueue_notice', lambda *_a, **_k: None)
    parent_effects = []
    patch_lifecycle_lookup(monkeypatch, updater, 'restart_services', lambda *_a, **_k: parent_effects.append('restart-services'))
    patch_lifecycle_lookup(monkeypatch, updater, '_services_reconcile', lambda: None)
    patch_lifecycle_lookup(monkeypatch, updater, 'restart_agents', lambda: parent_effects.append('restart') or [])
    patch_lifecycle_lookup(monkeypatch, updater, '_rollback_tree', lambda *_a, **_k: parent_effects.append('rollback'))
    reports = []
    patch_lifecycle_lookup(monkeypatch, updater, '_report', lambda result, detail, **extra: reports.append((result, extra)))
    monkeypatch.setattr(local_backup, 'preupdate_backup', lambda *_a, **_k: str(data / 'synthetic-backup'))

    # The real _run_post_merge owns spawning and passes its actual locked FDs.
    # Only argv is redirected to the child driver so OS/service effects can be stubbed.
    real_popen = subprocess.Popen
    spawned = []
    child_script = _CHILD.replace('result=update.cmd_post_merge()', "result=update.main(['--post-merge'])")
    child_script = child_script.replace("print(json.dumps({'result':result,'events':events}))",
                                        "Path(home,'synthetic-events.json').write_text(json.dumps(events))\n"
                                        "print(json.dumps({'result':result,'events':events}))\n"
                                        "sys.exit(0 if result == 0 else 1)")
    def run_driver(argv, **kwargs):
        if len(argv) == 3 and argv[1] == str(repo / 'mcs/ops/mcs_update.py') and argv[2] == '--post-merge':
            spawned.append(tuple(kwargs.get('pass_fds', ())))
            applying = update_journal.load_state(data / 'update_state.json')['applying']
            assert applying['provider_settings_migration_required'] is True
            env = dict(kwargs['env'])
            assert {int(env['MCS_UPDATE_LOCK_FD']), int(env['MCS_UPDATE_RUN_LOCK_FD'])}.issubset(spawned[-1])
            env.update(HOME=str(runtime), MCS_ROOT=str(runtime), MCS_UPDATE_REPO=str(repo),
                       MCS_TEST_SANDBOX='1', PYTHONDONTWRITEBYTECODE='1')
            kwargs['env'] = env
            argv = [sys.executable, '-c', textwrap.dedent(child_script), str(repo), str(repo), str(runtime),
                    cases[-1], previous, target]
        return real_popen(argv, **kwargs)
    monkeypatch.setattr(subprocess, 'Popen', run_driver)

    result = updater.apply(None, None, None, candidate_sha=target, base_sha=previous,
                           confirm_human=True, reason='synthetic local validation')
    assert len(spawned) == 1
    final = update_journal.load_state(data / 'update_state.json')
    if child_case == 'service_failure':
        # R4(b): the child journaled the consolidation start and completed the
        # migration before failing, so the parent holds for recovery — writers
        # stay down, no rollback onto code the new layout cannot run.
        assert result == 1
        assert _git(repo, 'rev-parse', 'HEAD') == target
        assert parent_effects == []
        assert legacy_entry['marker'].is_file() and final['applying'] is not None
        assert final['applying']['provider_settings_migration_started'] is True
        assert reports[-1] == ('provider_migration_recovery_blocked', {'writers_stopped': False})
        assert (data / '.provider-settings-authority.json').is_file()
        return
    if child_case == 'combined_limit':
        # The one-file commit refused on its combined size before any write:
        # no start record, so the parent rolls back instead of holding, the
        # child already returned the tree, and the marker is released. Without
        # the fix the start is journaled first and the parent holds.
        assert result == 1
        assert parent_effects == ['rollback', 'restart']
        assert final['applying'] is None and final['stages'] == []
        assert 'provider_settings_migration_started' not in json.dumps(final)
        assert not any(report[0] == 'provider_migration_recovery_blocked' for report in reports)
        assert _git(repo, 'rev-parse', 'HEAD') == previous
        assert not legacy_entry['marker'].exists()
        assert not (data / '.provider-settings-authority.json').exists()
        # Once the operator shrinks the settings, the same update starts again.
        (runtime / 'config.json').write_bytes(original_config)
        cases.append('success')
        result = updater.apply(None, None, None, candidate_sha=target, base_sha=previous,
                               confirm_human=True, reason='synthetic local validation')
        final = update_journal.load_state(data / 'update_state.json')
        assert result == 0, final
        assert len(spawned) == 2
        assert _git(repo, 'rev-parse', 'HEAD') == target
        assert final['applying'] is None and final['applied'][-1]['sha'] == target
        assert json.loads((data / '.provider-settings-authority.json').read_text())['version'] == 3
        return
    if child_case not in ('success', 'v2_options'):
        # R4(a): the child failed before the journaled consolidation start, so
        # settings are untouched and the parent rolls back as before — writers
        # resume instead of a recovery hold. The mode change is an entry
        # refusal of the child, which therefore leaves HEAD alone; the tree
        # reset belongs to the parent's rollback, which is stubbed here.
        assert result == 1
        assert _git(repo, 'rev-parse', 'HEAD') == target
        assert parent_effects == ['rollback', 'restart']
        assert final['applying'] is None
        assert 'provider_settings_migration_started' not in json.dumps(final)
        assert not any(report[0] == 'provider_migration_recovery_blocked' for report in reports)
        assert 'mode-changed' in json.loads((runtime / 'synthetic-events.json').read_text())
        assert not (data / '.provider-settings-authority.json').exists()
        return
    assert result == 0, final
    assert _git(repo, 'rev-parse', 'HEAD') == target
    if child_case == 'v2_options':
        assert not options.exists()
        assert json.loads((runtime / 'config.json').read_text())['install_args'] == ['--no-llm']
    assert json.loads((runtime / 'synthetic-events.json').read_text()) == [
        'quiesce:hermes', 'quiesce:hermes', 'services', 'restart']
    assert set(json.loads((runtime / 'config.json').read_text())['provider_settings']) == {'anthropic', 'openai', 'jev'}
    assert not list((data / 'provider_settings').glob('*.json'))
    assert final['applying'] is None and final['applied'][-1]['sha'] == target


_BRIDGE_REFUSAL = ("provider_update_bridge_required: 現在の版からは設定を移行できることを確認できません。"
                   "一度 v1.3.0 へ更新し、その更新が正常に終わってからこの版へ更新してください"
                   "（詳細は docs/guides/UPGRADE_AGENT.md。変更はありません）")


@pytest.mark.parametrize('layout', ['split', 'single'])
def test_current_behaviour_next_update_from_a_deferred_split_install(legacy_entry, monkeypatch, layout):
    """CURRENT BEHAVIOUR, pending an owner decision: change it deliberately.

    After a v1.3.0 parent applied this version with the consolidation deferred,
    the settings stay split and HEAD is this version's own tree. The installed
    updater (standalone apply, Slack approval, auto-update: this code as the
    parent) then checks the migration source before stopping writers, and no
    tree can carry its own witness hash, so the next update is refused with
    the via-v1.3.0 advice before any backup, stop or merge. The single-layout
    control passes that check and reaches the backup sentinel, so the split
    layout alone decides. Nothing here stubs the bridge check, the migration
    probe or the witness sets.
    """
    import shutil
    import local_backup
    import mcs_update as updater
    import mcs_util
    import update_lifecycle_context
    import update_preflight
    import update_repository

    repo, runtime, data = legacy_entry['repo'], legacy_entry['runtime'], legacy_entry['data']
    roots = update_lifecycle_context._SPLIT_SOURCE_ROOTS
    tracked = subprocess.run(['/usr/bin/git', '-C', str(_SOURCE), 'ls-files', '-z', '--', *roots],
                             check=True, capture_output=True).stdout.split(b'\0')
    for item in filter(None, tracked):
        relative = Path(os.fsdecode(item))
        source = _SOURCE / relative
        if source.is_file() and not source.is_symlink():
            destination = repo / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'synthetic installed candidate tree')
    head = _git(repo, 'rev-parse', 'HEAD')
    (repo / 'mcs/core/synthetic_next.py').write_text('# synthetic next candidate\n')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'synthetic next candidate')
    target = _git(repo, 'rev-parse', 'HEAD')
    _git(repo, 'checkout', '--detach', '-q', head)
    update_journal.save_state(data / 'update_state.json', update_journal.default_state())
    legacy_entry['marker'].unlink()
    if layout == 'split':
        _previous_split(legacy_entry)        # what a deferred update leaves behind
    else:
        assert update_migrations.migrate_provider_settings(runtime) is True
    authority = (data / '.provider-settings-authority.json').read_bytes()

    for name, value in {
        'HOME': runtime, 'REPO': repo, 'DATA': data, 'STATE_PATH': data / 'update_state.json',
        'UPDATE_LOCK': data / 'update.lock', 'RUN_LOCK': data / 'run.lock',
        'MARKER_PATH': legacy_entry['marker'], 'REPORT_PATH': data / 'recovery_report.json',
        'RESTORE_REPORT_PATH': data / 'restore_report.json', 'LEDGER': data / 'synthetic.db',
        'BACKUP_DIR': data / 'backups', 'MANIFEST_PATH': data / 'service_manifest.json',
    }.items():
        patch_lifecycle_lookup(monkeypatch, updater, name, str(value))
    monkeypatch.setenv('HOME', str(runtime))
    monkeypatch.setattr(mcs_util, 'CONF_PATH', str(runtime / 'config.json'))
    monkeypatch.setattr(mcs_util, 'load_config', lambda: json.loads((runtime / 'config.json').read_text()))
    for name in ('_apply_runtime_gate_errors', 'precheck_local', 'precheck_tag', '_baseline_check'):
        patch_lifecycle_lookup(monkeypatch, updater, name, lambda *_a, **_k: [])
    # Sentinels for every effect after the pre-stop check: reaching one is recorded.
    events, notices = [], []

    def backup(*_a, **_k):
        events.append('backup')
        raise local_backup.MaintenanceError('synthetic_sentinel_backup_reached')
    monkeypatch.setattr(local_backup, 'preupdate_backup', backup)
    patch_lifecycle_lookup(monkeypatch, updater, 'quiesce', lambda: events.append('quiesce'))
    patch_lifecycle_lookup(monkeypatch, updater, '_run_post_merge', lambda *_a, **_k: events.append('post-merge'))
    patch_lifecycle_lookup(monkeypatch, updater, '_enqueue_notice',
                           lambda text, *_a, **k: notices.append((k.get('notice_code'), text)) or True)

    # The refused conjunct is the witness of HEAD (REPO is patched above), not the ancestry.
    assert _git(repo, 'merge-base', '--is-ancestor', head, target) == ''
    assert update_repository._provider_prior_source_verified(head) is False
    assert update_repository._provider_prior_source_verified(head, split_parent=True) is False
    assert update_preflight._provider_bridge_verified(head, target) is False

    result = updater.apply(None, None, None, candidate_sha=target, base_sha=head,
                           confirm_human=True, reason='synthetic onward update')
    state = update_journal.load_state(data / 'update_state.json')
    detail = state['attempts']['candidate:' + target]['detail']
    assert result == 1
    assert _git(repo, 'rev-parse', 'HEAD') == head
    assert not legacy_entry['marker'].exists()
    assert (data / '.provider-settings-authority.json').read_bytes() == authority
    assert state['applying'] is None
    if layout == 'split':
        assert detail == _BRIDGE_REFUSAL
        assert events == []
        assert notices == [('aborted', '[MCS] 更新 candidate:' + target + ' を中止しました: ' + _BRIDGE_REFUSAL)]
    else:
        assert detail == 'synthetic_sentinel_backup_reached'
        assert events == ['backup']

"""Nightly setup keeps defaults and explicit settings consistent and diagnostics bounded to safe counts."""
import runtime_inspection
import json
import sqlite3
import sys
from types import SimpleNamespace

import itertools
import time as _time

import pytest

import extract_llm_source_contract
import mcs_setup
import setup_doctor
import patient_context_refresh
import patient_context_refresh_readiness
import patient_context_refresh_state
import patient_context_status
import writer_lock
from common_testkit import make_ledger
from extract_testkit import _message
from inference_version import CURRENT_VERSION, VERSION_KEY


@pytest.mark.parametrize('value', [None, [], True, 'yes', 1,
    {'enabled': 1}, {'publication': 'false'}, {'enabled': None},
    {'publication': []}, {'window': 'all-day'}])
def test_context_refresh_options_reject_invalid_shape_and_values(value):
    errors, _ = mcs_setup.validate_config({'mcs_login_id': 'synthetic',
        'extract': {'patient_context': value}})
    assert any('extract.patient_context' in e for e in errors)


@pytest.mark.parametrize('value', [{}, {'enabled': False, 'publication': False},
    {'enabled': True}, {'enabled': True, 'publication': True}])
def test_context_refresh_options_accept_explicit_booleans(value):
    errors, _ = mcs_setup.validate_config({'mcs_login_id': 'synthetic',
        'extract': {'patient_context': value}})
    assert not any('extract.patient_context' in e for e in errors)


_KEYS = {'status', 'enabled', 'publication', 'counts', 'partial', 'lanes', 'states', 'recorded', 'archived'}


def _healthy_states(total=1):
    return {**patient_context_status._empty(), 'patients_total': total,
            'partition': {**dict.fromkeys(patient_context_status.PARTITION, 0), 'published': total}}


def _refresh(status=None, lanes=None, *, scan=True):
    """Stub the heavy refresh engine; each stub fails loudly unless the test provides it.

    A ``status(db, cfg)`` stub that reports no scan has checked every patient,
    unless ``scan`` is False (the stub's raw value is returned as it is)."""
    def scanned(db, cfg, *, deadline):
        assert isinstance(deadline, (int, float))
        raw = status(db, cfg)
        if scan and isinstance(raw, dict) and 'scan' not in raw:
            raw = {**raw, 'scan': {'checked': 1, 'total': 1, 'complete': True}}
        return raw
    return SimpleNamespace(options=patient_context_refresh.options,
                           status=scanned if status else (lambda *a, **k: pytest.fail('status not expected')),
                           lane_metrics=lanes or (lambda db: {'lanes': None}))


def test_unprobed_diagnostic_does_not_open_database(monkeypatch):
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **k: pytest.fail('DB access'))
    assert setup_doctor._doctor_context_refresh({}, probe=False, home=mcs_setup.HOME) == {
        'status': 'not_checked', 'enabled': True, 'publication': True, 'counts': None,
        'partial': None, 'lanes': None, 'states': None, 'recorded': None, 'archived': None}


@pytest.fixture
def synthetic_database(tmp_path, monkeypatch):
    monkeypatch.setattr(mcs_setup, 'HOME', str(tmp_path))
    (tmp_path / 'data').mkdir()
    path = tmp_path / 'data' / 'ledger.db'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE synthetic (n INTEGER)')
    return path


@pytest.fixture
def healthy_states(monkeypatch):
    monkeypatch.setattr(patient_context_status, 'state_counts', lambda db: _healthy_states())


def test_probe_uses_readonly_connection_and_whitelists_counts(synthetic_database, monkeypatch, healthy_states):
    counts = dict.fromkeys(setup_doctor._CONTEXT_REFRESH_COUNTS, 2)
    def status(db, cfg):
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('INSERT INTO synthetic VALUES (1)')
        return {**counts, 'patient_name': 'synthetic-private-name'}
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(status))
    report = setup_doctor._doctor_context_refresh({'extract': {'patient_context': {
        'enabled': True, 'publication': False}}}, probe=True, home=mcs_setup.HOME)
    assert report == {'status': 'warning', 'enabled': True, 'publication': False,
                      'counts': counts, 'partial': None, 'lanes': None, 'states': _healthy_states(),
                      'recorded': None, 'archived': None}
    assert 'private' not in json.dumps(report)


def test_state_counts_use_readonly_connection(synthetic_database, monkeypatch):
    def state_counts(db):
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('INSERT INTO synthetic VALUES (1)')
        return _healthy_states()
    monkeypatch.setattr(patient_context_status, 'state_counts', state_counts)
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: None))
    assert setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)['states'] == _healthy_states()


def test_probe_passes_only_fixed_lane_codes(synthetic_database, monkeypatch, healthy_states):
    counts = dict.fromkeys(setup_doctor._CONTEXT_REFRESH_COUNTS, 0)
    lanes = {lane: dict.fromkeys(setup_doctor._CONTEXT_REFRESH_LANE_CODES, 1) for lane in 'ABC'}
    lanes['B']['synthetic-private-name'] = 3
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(
        lambda *a: counts, lambda db: {'lanes': lanes}))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['lanes'] == {lane: dict.fromkeys(setup_doctor._CONTEXT_REFRESH_LANE_CODES, 1) for lane in 'ABC'}
    assert 'private' not in json.dumps(report)
    lanes['C']['repair'] = -1                      # malformed is unknown, never zero
    assert setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)['lanes'] is None


@pytest.mark.parametrize('bad', [-1, True, '2', None])
def test_invalid_count_is_unknown_not_zero(synthetic_database, monkeypatch, healthy_states, bad):
    counts = dict.fromkeys(setup_doctor._CONTEXT_REFRESH_COUNTS, 0)
    counts['complete'] = bad
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: counts))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    # healthy state counts do not make a malformed work-queue count fine
    assert report['counts'] is None and report['states'] == _healthy_states()
    assert report['status'] == 'unknown'


def test_missing_state_counts_alone_are_unknown(synthetic_database, monkeypatch):
    counts = dict.fromkeys(setup_doctor._CONTEXT_REFRESH_COUNTS, 0)
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: counts))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    # the real state_counts finds no patients table: states unknown, never zero
    assert report['counts'] == counts and report['states'] is None
    assert report['status'] == 'unknown'


def test_missing_database_remains_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(mcs_setup, 'HOME', str(tmp_path))
    monkeypatch.setattr(patient_context_status, 'state_counts', lambda db: pytest.fail('missing database inspected'))
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(
        lambda *a: pytest.fail('missing database inspected')))
    assert setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)['status'] == 'unknown'
    assert not (tmp_path / 'data').exists()


def test_doctor_respects_explicit_data_probe_and_invalid_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mcs_setup, 'HOME', str(tmp_path))
    monkeypatch.setattr(mcs_setup, 'AGENTS_DIR', str(tmp_path / 'LaunchAgents'))
    cfg = {'mcs_login_id': 'synthetic', 'notify_target': 'local'}
    monkeypatch.setattr(mcs_setup, '_diagnostic_config', lambda: cfg)
    monkeypatch.setattr(mcs_setup, '_config_problem', lambda: None)
    monkeypatch.setattr(runtime_inspection, "probe_python", lambda _: {
        'python': '3.14.8', 'sqlite': '3.51.3', 'packages': {}})
    monkeypatch.setattr(setup_doctor.sqlite3, 'sqlite_version_info', (3, 51, 3))
    calls = []
    def diagnose(cfg, *, probe, home):
        calls.append(probe)
        return {'status': 'not_checked', 'enabled': False, 'publication': False, 'counts': None,
                'partial': None, 'lanes': None, 'states': None}
    monkeypatch.setattr(setup_doctor, '_doctor_context_refresh', diagnose)
    import card_worker_status
    monkeypatch.setattr(card_worker_status, 'diagnose', lambda *a, **k: {
        'state': 'not_applicable', 'reason': 'worker_not_hermes_owned',
        'restore_delivery_held': None})
    for args in [['doctor', '--json'], ['doctor', '--json', '--probe', 'data']]:
        assert mcs_setup.main(args) == 0
        assert 'patient_context' in json.loads(capsys.readouterr().out)
    cfg['extract'] = {'patient_context': {'enabled': 1}}
    assert mcs_setup.main(['doctor', '--json', '--probe', 'data']) == 1
    assert calls == [False, True, False]


def test_every_patient_context_shape_has_the_same_keys(synthetic_database, monkeypatch, capsys):
    assert set(setup_doctor._doctor_context_refresh({}, probe=False, home=mcs_setup.HOME)) == _KEYS
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: None))
    assert set(setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)) == _KEYS          # probe failure
    def unreadable():
        raise mcs_setup._DiagnosticConfigUnreadable('synthetic')
    monkeypatch.setattr(mcs_setup, '_diagnostic_config', unreadable)
    assert mcs_setup.main(['doctor', '--json']) == 1
    assert set(json.loads(capsys.readouterr().out)['patient_context']) == _KEYS     # invalid config


def test_probe_does_not_follow_symlink(synthetic_database, monkeypatch):
    target = synthetic_database.with_name('other.db')
    synthetic_database.rename(target)
    synthetic_database.symlink_to(target)
    monkeypatch.setattr(patient_context_status, 'state_counts', lambda db: pytest.fail('followed symlink'))
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(
        lambda *a: pytest.fail('followed symlink')))
    assert setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)['status'] == 'unknown'


def _slow_clock(monkeypatch):
    ticks = itertools.count(0, 5)               # every reading is past the previous 1-second budget
    monkeypatch.setattr(setup_doctor.time, 'monotonic', lambda: next(ticks))


def test_expensive_sql_is_interrupted(synthetic_database, monkeypatch, healthy_states):
    _slow_clock(monkeypatch)
    def status(db, cfg):
        db.execute('WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL '
                   'SELECT x+1 FROM n WHERE x<1000000) SELECT sum(x) FROM n').fetchone()
        pytest.fail('diagnostic exceeded deadline')
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(status))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    # the slow per-patient scan is cut off; the cheap state counts still stand but are not enough for healthy
    assert report['counts'] is None and report['states'] == _healthy_states()
    assert report['status'] == 'unknown'


def test_real_state_counts_sql_is_interrupted_on_a_large_table(tmp_path, monkeypatch):
    monkeypatch.setattr(mcs_setup, 'HOME', str(tmp_path))
    ledger = make_ledger(tmp_path, data_dir=True)
    ledger.db.executemany("INSERT INTO patients(project_id,patient_name) VALUES (?,'synthetic')",
                          [(pid,) for pid in range(1, 401)])
    ledger.db.executemany("INSERT INTO artifacts(kind,project_id,content,meta,created_at) VALUES (?,?,?,?,0)",
                          [(patient_context_refresh.SCAN, pid, '{}', json.dumps(
                              {VERSION_KEY: CURRENT_VERSION, 'source_key': n})) for pid in range(1, 401)
                           for n in range(10)])
    ledger.db.commit()
    ledger.close()
    _slow_clock(monkeypatch)
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: None))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['states'] is None and report['status'] == 'unknown'


def test_zero_counts_are_distinct_from_missing_status(synthetic_database, monkeypatch, healthy_states):
    counts = dict.fromkeys(setup_doctor._CONTEXT_REFRESH_COUNTS, 0)
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: counts))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['status'] == 'healthy'
    assert report['counts'] == counts


@pytest.mark.parametrize('bucket', ['held', 'failed', 'dependency_gap', 'invalid'])
def test_any_problem_bucket_is_a_warning(synthetic_database, monkeypatch, bucket):
    states = _healthy_states(2)
    states['partition'].update(published=1, **{bucket: 1})
    monkeypatch.setattr(patient_context_status, 'state_counts', lambda db: states)
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: None))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['counts'] is None and report['status'] == 'warning'


def test_retained_loss_records_alone_are_not_a_warning(synthetic_database, monkeypatch):
    states = _healthy_states()
    states['dependency_loss']['patients'] = 1
    monkeypatch.setattr(patient_context_status, 'state_counts', lambda db: states)
    counts = dict.fromkeys(setup_doctor._CONTEXT_REFRESH_COUNTS, 0)
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: counts))
    assert setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)['status'] == 'healthy'


def test_unreadable_rows_alone_are_a_warning(synthetic_database, monkeypatch):
    states = {**_healthy_states(), 'invalid_rows': 1}
    monkeypatch.setattr(patient_context_status, 'state_counts', lambda db: states)
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: None))
    assert setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)['status'] == 'warning'


def test_unreadable_patient_count_alone_is_a_warning(synthetic_database, monkeypatch, healthy_states):
    counts = {**dict.fromkeys(setup_doctor._CONTEXT_REFRESH_COUNTS, 0), 'invalid': 1}
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: counts))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['counts'] == counts and report['status'] == 'warning'
    base = {'status': 'warning', 'enabled': True, 'publication': True, 'lanes': None, 'states': None}
    assert '読めない記録1件' in setup_doctor._context_refresh_lines({**base, 'counts': counts})[0]


def test_malformed_states_are_unknown_not_zero(synthetic_database, monkeypatch):
    states = _healthy_states()
    states['scan_failed']['codes']['synthetic-private-name'] = 1
    monkeypatch.setattr(patient_context_status, 'state_counts', lambda db: states)
    counts = dict.fromkeys(setup_doctor._CONTEXT_REFRESH_COUNTS, 0)
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: counts))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['states'] is None and report['counts'] == counts and report['status'] == 'unknown'
    assert 'private' not in json.dumps(report)


def test_display_never_shows_unobtained_counts_as_zero():
    base = {'status': 'unknown', 'enabled': True, 'publication': True, 'lanes': None}
    lines = setup_doctor._context_refresh_lines({**base, 'counts': None, 'states': None})
    assert all('0件' not in line.split('（')[0] for line in lines)
    assert any('確認できませんでした' in line for line in lines)
    assert setup_doctor._context_refresh_lines({**base, 'status': 'not_checked', 'counts': None, 'states': None}) == []
    states = _healthy_states(3)
    states['partition'].update(published=0, held=1, dependency_gap=1, no_record=1)
    states['dependency_loss']['patients'] = 2
    states['summary_held']['codes'] = {'patient_context_unsplittable_assertion': 1}
    states['invalid_rows'] = 2
    lines = setup_doctor._context_refresh_lines({**base, 'status': 'warning', 'counts': None, 'states': states})
    text = '\n'.join(lines)
    assert '保留1人' in text and '依存の不足が未解消1人' in text
    assert '依存喪失の記録を保持している患者 2人（解除可否は未分類、注意には数えません）' in text
    assert '未着手1人' in text and '読めない行 2件' in text
    assert 'patient_context_unsplittable_assertion 1件' in text


def test_real_counts_hide_names_and_bodies(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mcs_setup, 'HOME', str(tmp_path))
    ledger = make_ledger(tmp_path, data_dir=True)
    ledger.db.execute("INSERT INTO patients(project_id,patient_name) VALUES (1,'合成患者-private-name')")
    ledger.save_messages([_message(mid=11, project_id=1, body='合成本文-private-body')])
    ledger.artifact_add(patient_context_refresh.PROGRESS, json.dumps({'failure': 'patient_context_length_stop'}),
                        project_id=1, meta={VERSION_KEY: CURRENT_VERSION})
    ledger.close()
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: None))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['states']['partition']['failed'] == 1 and report['status'] == 'warning'
    text = json.dumps(report, ensure_ascii=False) + '\n'.join(setup_doctor._context_refresh_lines(report))
    assert 'private' not in text


@pytest.mark.parametrize('settings,expected', [
    ({}, {'enabled': True, 'publication': True}),
    ({'enabled': False}, {'enabled': False, 'publication': True}),
    ({'publication': False}, {'enabled': True, 'publication': False}),
    ({'enabled': False, 'publication': False}, {'enabled': False, 'publication': False}),
    ({'enabled': 'true'}, {'enabled': False, 'publication': False}),
    ({'enabled': True, 'unknown': True}, {'enabled': False, 'publication': False}),
])
def test_doctor_uses_engine_defaults_and_fails_closed(settings, expected):
    result = setup_doctor._doctor_context_refresh({'extract': {'patient_context': settings}}, probe=False, home=mcs_setup.HOME)
    assert {key: result[key] for key in expected} == expected
    assert result['status'] == 'not_checked' and result['counts'] is None


def _partial(checked=2, total=5, **counts):
    return {**dict.fromkeys(setup_doctor._CONTEXT_REFRESH_COUNTS, 0), **counts,
            'scan': {'checked': checked, 'total': total, 'complete': checked == total}}


def test_partial_scan_is_reported_as_partial_and_stays_unknown(synthetic_database, monkeypatch, healthy_states):
    raw = _partial(initial_pending=1, complete=1)
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: raw))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['counts'] is None and report['status'] == 'unknown'
    assert report['partial'] == {'checked': 2, 'total': 5, 'counts': {
        key: raw[key] for key in setup_doctor._CONTEXT_REFRESH_COUNTS}}
    first = setup_doctor._context_refresh_lines(report)[0]
    assert first.startswith('作業待ちの件数: 患者5人のうち2人まで確認')
    assert '確認した範囲の件数' in first and '0件とは扱いません' in first and '初回未生成1件' in first


@pytest.mark.parametrize('code', ['failed', 'invalid'])
def test_partial_scan_problem_is_a_warning(synthetic_database, monkeypatch, healthy_states, code):
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: _partial(**{code: 1})))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['counts'] is None and report['partial'] and report['status'] == 'warning'


@pytest.mark.parametrize('scan', [None, {'checked': 6, 'total': 5, 'complete': False},
                                  {'checked': 2, 'total': 5, 'complete': True},
                                  {'checked': 5, 'total': 5, 'complete': False},
                                  {'checked': '2', 'total': 5, 'complete': False}])
def test_malformed_scan_is_unknown_not_counts(synthetic_database, monkeypatch, healthy_states, scan):
    raw = {**_partial(), 'scan': scan}
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: raw, scan=False))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['counts'] is None and report['partial'] is None and report['status'] == 'unknown'


def test_status_gets_the_same_deadline_as_its_sql_budget(synthetic_database, monkeypatch, healthy_states):
    monkeypatch.setattr(setup_doctor.time, 'monotonic', lambda: 100.0)
    seen = []
    def status(db, cfg, *, deadline):
        seen.append(deadline)
        return _partial(5, 5)
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', SimpleNamespace(
        options=patient_context_refresh.options, status=status, lane_metrics=lambda db: {'lanes': None}))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert seen == [101.0] and report['status'] == 'healthy' and report['partial'] is None


def test_real_scan_past_its_deadline_is_partial_never_totals(tmp_path, monkeypatch):
    monkeypatch.setattr(mcs_setup, 'HOME', str(tmp_path))
    ledger = make_ledger(tmp_path, data_dir=True)
    ledger.db.executemany("INSERT INTO patients(project_id,patient_name) VALUES (?,'synthetic')",
                          [(pid,) for pid in range(1, 4)])
    ledger.db.commit()
    ledger.close()
    monkeypatch.setattr(patient_context_status, 'state_counts', lambda db: _healthy_states(3))
    _slow_clock(monkeypatch)
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['counts'] is None and report['status'] == 'unknown'
    # a scan stopped before its first patient is no reading; otherwise only the checked part
    partial = report['partial']
    assert partial is None or (partial['total'] == 3 and 0 < partial['checked'] < 3)
    if partial is None:
        assert '時間内に確認できませんでした' in setup_doctor._context_refresh_lines(report)[0]


def test_scan_stopped_before_any_patient_is_no_reading(synthetic_database, monkeypatch, healthy_states):
    monkeypatch.setitem(sys.modules, 'patient_context_refresh', _refresh(lambda *a: _partial(0, 5)))
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['counts'] is None and report['partial'] is None and report['status'] == 'unknown'
    assert setup_doctor._context_refresh_lines(report)[0] == '作業待ちの件数: 時間内に確認できませんでした（0件とは扱いません）'


# --- the worker's stored work counts (issue 421) ---------------------------------------------

@pytest.fixture
def stored_ledger(tmp_path, monkeypatch):
    """A real synthetic ledger at HOME whose writer fence is current, like the resident's."""
    monkeypatch.setattr(mcs_setup, 'HOME', str(tmp_path))
    monkeypatch.setattr(writer_lock, 'updater_state', lambda: (False, 123))
    monkeypatch.setattr(extract_llm_source_contract, '_WRITER_STATE', (False, 123))
    ledger = make_ledger(tmp_path, data_dir=True)
    yield ledger
    ledger.close()


def _patients(ledger, active, archived=0):
    ledger.db.executemany("INSERT INTO patients(project_id,patient_name,is_archived) VALUES (?,?,?)",
                          [(pid, 'synthetic-private-name', int(pid > active)) for pid in range(1, active + archived + 1)])
    ledger.db.commit()


class _Clock:
    """The only stub of the worker count: a monotonic clock that moves ``step`` per reading."""

    def __init__(self, wall=None):
        self.mono, self.step, self.wall = 1000.0, 0.0, wall

    def monotonic(self):
        self.mono += self.step
        return self.mono

    def time(self):
        return _time.time() if self.wall is None else self.wall


def _past_startup(ledger, monkeypatch, clock):
    """Install ``clock`` and let this worker run one interval, after which it may count."""
    monkeypatch.setattr(patient_context_refresh_state, 'time', clock)
    assert patient_context_refresh.record_status(ledger, {}, deadline=clock.mono + 600) == 'waiting'
    clock.mono += patient_context_refresh.STATUS_RECORD_INTERVAL_S


def _record(ledger, monkeypatch, *, wall=None):
    clock = _Clock(wall)
    _past_startup(ledger, monkeypatch, clock)
    code = patient_context_refresh.record_status(ledger, {}, deadline=clock.mono + 600)
    monkeypatch.setattr(patient_context_refresh_state, 'time', _time)
    return code


def _live_scan_cannot_finish(monkeypatch):
    # every per-patient read of a live scan starts past its deadline
    monkeypatch.setattr(patient_context_refresh_state, 'time', SimpleNamespace(
        time=_time.time, monotonic=lambda: 1e12))


def _stored_rows(ledger):
    return [json.loads(row[0]) for row in ledger.db.execute(
        'SELECT content FROM artifacts WHERE kind=? AND project_id=0', (patient_context_refresh_state.WORK_COUNTS,))]


def test_doctor_reads_the_worker_count_when_a_live_scan_cannot_finish(stored_ledger, monkeypatch):
    _patients(stored_ledger, 30, archived=2)
    assert _record(stored_ledger, monkeypatch) == 'recorded'
    [stored] = _stored_rows(stored_ledger)
    assert stored['patients'] == 30 and stored['archived']['patients'] == 2
    _live_scan_cannot_finish(monkeypatch)
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    # without the stored count the bounded live scan stops before any patient: counts None
    assert report['counts'] == stored['counts'] and report['partial'] is None
    assert report['archived'] == stored['archived']
    assert report['recorded']['state'] == 'fresh' and report['recorded']['age_s'] < 120
    lines = setup_doctor._context_refresh_lines(report)
    assert lines[0].startswith('作業待ちの件数（1分以内に作成の処理が数えた値）: 初回未生成')
    assert lines[1].startswith('終了済みの患者2人（公開の対象外のため、上の件数に含めません）: ')


def test_archived_patients_are_counted_apart_from_publishable_work(stored_ledger, monkeypatch):
    _patients(stored_ledger, 1, archived=1)
    assert _record(stored_ledger, monkeypatch) == 'recorded'
    [stored] = _stored_rows(stored_ledger)
    archived = {key: n for key, n in stored['archived'].items() if key != 'patients'}
    # the same bare patient once active and once archived: equal blocks, never summed together
    assert stored['counts'] == archived and sum(archived.values()) > 0
    assert set(stored) == {'counts', 'archived', 'patients', 'computed_at'}
    assert 'private' not in json.dumps(stored)


def test_stale_stored_count_shows_its_age_and_is_never_healthy(stored_ledger, monkeypatch):
    _patients(stored_ledger, 1)
    assert _record(stored_ledger, monkeypatch, wall=_time.time() - 3 * 3600) == 'recorded'
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['recorded']['state'] == 'stale' and report['counts'] is not None
    assert report['recorded']['age_s'] >= 3 * 3600 - 60 and report['status'] != 'healthy'
    assert '約3時間前に作成の処理が数えた値。古い値のため、今の状態とは限りません）' in \
        setup_doctor._context_refresh_lines(report)[0]


def test_stored_zero_counts_are_a_real_zero(stored_ledger, monkeypatch):
    assert _record(stored_ledger, monkeypatch) == 'recorded'      # no patients at all
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['counts'] == dict.fromkeys(setup_doctor._CONTEXT_REFRESH_COUNTS, 0)
    assert report['recorded']['state'] == 'fresh' and report['status'] == 'healthy'


def test_no_stored_count_yet_is_unknown_not_zero(stored_ledger, monkeypatch):
    _patients(stored_ledger, 1)
    _live_scan_cannot_finish(monkeypatch)
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['recorded'] == {'state': 'missing', 'computed_at': None, 'age_s': None}
    assert report['counts'] is None and report['status'] == 'unknown'
    assert setup_doctor._context_refresh_lines(report)[0] == (
        '作業待ちの件数: 時間内に確認できませんでした（作成の処理が数えた値もまだありません。0件とは扱いません）')


@pytest.mark.parametrize('content', [
    {'counts': {}, 'archived': {}, 'patients': 0, 'computed_at': 0},
    'not-an-object',
    'future',
    'negative',
])
def test_malformed_stored_count_is_unknown_not_zero(stored_ledger, monkeypatch, content):
    _patients(stored_ledger, 1)
    if content in ('future', 'negative'):
        assert _record(stored_ledger, monkeypatch,
                       wall=_time.time() + 3600 if content == 'future' else None) == 'recorded'
        if content == 'negative':
            stored_ledger.db.execute("UPDATE artifacts SET content=json_set(content,'$.counts.failed',-1) "
                                     "WHERE kind=?", (patient_context_refresh_state.WORK_COUNTS,))
            stored_ledger.db.commit()
    else:
        stored_ledger.artifact_add(patient_context_refresh_state.WORK_COUNTS, json.dumps(content),
                                   project_id=0, meta={VERSION_KEY: CURRENT_VERSION})
    _live_scan_cannot_finish(monkeypatch)
    report = setup_doctor._doctor_context_refresh({}, probe=True, home=mcs_setup.HOME)
    assert report['recorded']['state'] == 'invalid' and report['counts'] is None
    assert report['status'] in ('unknown', 'warning') and report['archived'] is None
    assert '作成の処理が保存した値も読めません' in setup_doctor._context_refresh_lines(report)[0]


def test_a_count_too_long_for_one_unit_finishes_over_later_units(stored_ledger, monkeypatch):
    _patients(stored_ledger, 24, archived=3)
    whole = patient_context_refresh_readiness.status(stored_ledger.db, {})
    clock = _Clock()
    _past_startup(stored_ledger, monkeypatch, clock)
    clock.step = 1.0   # every clock reading costs a second: one slice covers a few patients
    codes = []
    for _ in range(60):
        # each unit leaves the count only a few seconds before its commit margin
        deadline = clock.mono + patient_context_refresh_state.COMMIT_MARGIN + 20
        codes.append(patient_context_refresh.record_status(stored_ledger, {}, deadline=deadline))
        if codes[-1] == 'recorded':
            break
    # without slices the first short unit's count is dropped and none is stored for an interval
    assert codes[0] == 'counting' and codes[-1] == 'recorded' and set(codes[:-1]) == {'counting'}
    [stored] = _stored_rows(stored_ledger)
    # resumed slices count every patient exactly once, like one unbounded pass
    assert stored['counts'] == {key: whole[key] for key in setup_doctor._CONTEXT_REFRESH_COUNTS}
    assert stored['archived'] == whole['archived'] and stored['patients'] == 24
    # the age is that of the count's start, its oldest reading
    assert stored['computed_at'] <= _time.time()


def test_a_count_that_took_longer_than_an_interval_is_not_started_again_at_once(stored_ledger, monkeypatch):
    _patients(stored_ledger, 2)
    clock = _Clock(wall=_time.time())
    _past_startup(stored_ledger, monkeypatch, clock)
    assert patient_context_refresh.record_status(stored_ledger, {}, deadline=clock.mono + 600) == 'recorded'
    # the stored count dates from its start: a long count is already older than an interval
    clock.wall += 2 * patient_context_refresh.STATUS_RECORD_INTERVAL_S
    clock.mono += 60
    monkeypatch.setattr(patient_context_refresh_readiness, 'count_status', lambda *a, **k: pytest.fail('recounted'))
    # without waiting from the time it was stored, every unit would spend a slice again
    assert patient_context_refresh.record_status(stored_ledger, {}, deadline=clock.mono + 600) == 'waiting'


def test_a_finished_count_whose_write_is_busy_is_stored_by_the_next_unit(stored_ledger, monkeypatch):
    _patients(stored_ledger, 3)
    clock = _Clock()
    _past_startup(stored_ledger, monkeypatch, clock)
    [path] = [row[2] for row in stored_ledger.db.execute('PRAGMA database_list') if row[1] == 'main']
    other = sqlite3.connect(path)
    try:
        other.execute('BEGIN IMMEDIATE')   # another writer holds the database
        deadline = clock.mono + patient_context_refresh_state.COMMIT_MARGIN + 0.2
        assert patient_context_refresh.record_status(stored_ledger, {}, deadline=deadline) == 'busy'
        other.rollback()
    finally:
        other.close()
    assert _stored_rows(stored_ledger) == []
    # the finished count is written as it is, without counting again
    monkeypatch.setattr(patient_context_refresh_readiness, 'count_status',
                        lambda *a, **k: pytest.fail('recounted'))
    assert patient_context_refresh.record_status(stored_ledger, {}, deadline=clock.mono + 600) == 'recorded'
    [stored] = _stored_rows(stored_ledger)
    assert stored['patients'] == 3


def test_a_fresh_stored_count_is_not_recounted(stored_ledger, monkeypatch):
    _patients(stored_ledger, 1)
    assert _record(stored_ledger, monkeypatch) == 'recorded'
    stored_ledger.__dict__.pop(patient_context_refresh._STATUS_COUNT)   # another worker process
    clock = _Clock()
    _past_startup(stored_ledger, monkeypatch, clock)
    monkeypatch.setattr(patient_context_refresh_readiness, 'count_status', lambda *a, **k: pytest.fail('recounted'))
    assert patient_context_refresh.record_status(stored_ledger, {}, deadline=clock.mono + 600) == 'fresh'
    assert len(_stored_rows(stored_ledger)) == 1


def test_a_new_worker_does_not_count_before_it_has_run_an_interval(stored_ledger, monkeypatch):
    _patients(stored_ledger, 1)
    clock = _Clock()
    monkeypatch.setattr(patient_context_refresh_state, 'time', clock)
    monkeypatch.setattr(patient_context_refresh_readiness, 'count_status', lambda *a, **k: pytest.fail('counted'))
    for _ in range(3):
        assert patient_context_refresh.record_status(stored_ledger, {}, deadline=clock.mono + 600) == 'waiting'
        clock.mono += patient_context_refresh.STATUS_RECORD_INTERVAL_S / 4
    assert _stored_rows(stored_ledger) == []

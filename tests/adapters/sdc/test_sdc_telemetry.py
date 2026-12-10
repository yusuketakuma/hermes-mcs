"""Synthetic-only checks for fixed telemetry collectors and the report envelope."""
import json
from types import SimpleNamespace

from adapters.sdc.telemetry import (LOG_WINDOW_SECONDS, MAX_LOG_ENTRIES, MAX_REPORT_BYTES,
                                    SECTIONS, build_report, collect_errors, collect_hardware, collect_logs,
                                    collect_mcs, collect_operations, collect_performance, collect_sections,
                                    latest_error_at)

NOW = 1792713600.0


def test_collect_sections_emit_only_contract_shaped_sections(tmp_path):
    data = tmp_path / 'data'
    data.mkdir()
    (data / 'health.json').write_text(json.dumps({
        'overall': 'degraded', 'run_status': 'partial',
        'state_reasons': ['semantic_backlog_stalled', 'Bad Reason!', 'x' * 100],
        'backup': {'local': {'state': 'verified'}}, 'last_ok_at': NOW - 60,
        'disk_free_mb': 8192, 'ledger_bytes': 1048576, 'ledger_free_bytes': 4096,
        'ledger_wal_bytes': 2048, 'snapshot_age_s': 300, 'manual_backup_bytes': 999,
        'semantic_jobs': {'pending': 3, 'oldest_age_s': 90},
        'extract_qc_jobs': {'pending': 2, 'oldest_age_s': 80},
        'cards': {'pending': 4, 'oldest_pending_age_s': 70, 'renders_queued': 5,
                  'renders_unknown': 1, 'attempts_unsettled': 2}}), encoding='utf-8')
    (data / 'mcs.log').write_bytes(b'\n'.join([
        json.dumps({'event': 'extract_loop_error', 'ts': NOW - 30, 'detail': 'must not leak'}).encode(),
        json.dumps({'event': 'nightly', 'ts': NOW - 20}).encode(),
        b'not json at all',
        json.dumps({'event': 'Bad Event!', 'ts': NOW - 10}).encode(),
        json.dumps({'event': 'too_old', 'ts': NOW - LOG_WINDOW_SECONDS - 10}).encode(),
    ]) + b'\n')
    sections = collect_sections({'mode': 'standalone', 'mcs_process': 'running'},
                                {'state': 'active'}, data_dir=str(data), clock=lambda: NOW)
    assert set(sections) == set(SECTIONS)
    logs = sections['logs']
    assert logs['schema_version'] == 'sdc.telemetry.logs.v1' and logs['window_seconds'] == LOG_WINDOW_SECONDS
    assert [entry['source'] for entry in logs['entries']] == ['extract_loop_error', 'nightly']
    assert logs['entries'][0]['level'] == 'error' and logs['entries'][1]['level'] == 'info'
    assert all(set(entry) == {'at', 'level', 'source'} for entry in logs['entries'])
    mcs = sections['mcs']
    assert mcs['health_overall'] == 'degraded' and mcs['run_status'] == 'partial'
    assert mcs['state_reasons'] == ['semantic_backlog_stalled']
    assert mcs['backup_state'] == 'verified' and mcs['last_ok_age_seconds'] == 60
    operations = sections['operations']
    assert {'name': 'mcs', 'state': 'running'} in operations['services']
    assert {'name': 'sdc', 'state': 'running'} in operations['services']
    errors = sections['errors']
    assert errors['total'] == 1 and errors['by_source'] == [{'source': 'extract_loop_error', 'count': 1}]
    performance = sections['performance']
    assert performance['disk_free_mb'] == 8192 and performance['ledger_wal_bytes'] == 2048
    jobs = sections['jobs']
    assert jobs['semantic_pending'] == 3 and jobs['notification_unsettled_attempts'] == 2
    assert sections['release'] is None or sections['release']['schema_version'] == 'sdc.telemetry.release.v1'
    assert 'message' not in json.dumps(logs)


def test_collect_logs_bounds_entries_and_survives_missing_file(tmp_path):
    missing = tmp_path / 'absent.log'
    section = collect_logs(str(missing), now=NOW)
    assert section['entries'] == [] and section['dropped'] == 0
    path = tmp_path / 'mcs.log'
    lines = [json.dumps({'event': f'event_{index:03d}', 'ts': NOW - index}).encode() for index in range(MAX_LOG_ENTRIES + 10)]
    path.write_bytes(b'\n'.join(lines) + b'\n')
    section = collect_logs(str(path), now=NOW)
    assert len(section['entries']) == MAX_LOG_ENTRIES and section['dropped'] == 10
    assert section['entries'][-1]['source'] == 'event_000'



def test_error_collection_uses_full_bounded_window_before_log_display_cap(tmp_path):
    path = tmp_path / 'mcs.log'
    error_at = NOW - 120
    lines = [json.dumps({'event': 'extract_loop_error', 'ts': error_at}).encode()]
    lines += [json.dumps({'event': f'event_{index:03d}', 'ts': NOW - index}).encode() for index in range(MAX_LOG_ENTRIES + 10)]
    path.write_bytes(b'\n'.join(lines) + b'\n')
    logs = collect_logs(str(path), now=NOW)
    errors = collect_errors(str(path), now=NOW)
    assert len(logs['entries']) == MAX_LOG_ENTRIES
    assert 'extract_loop_error' not in {entry['source'] for entry in logs['entries']}
    assert errors['total'] == 1 and errors['by_source'] == [{'source': 'extract_loop_error', 'count': 1}]
    assert latest_error_at(str(path), now=NOW) == int(error_at * 1000)

def test_collect_mcs_rejects_malformed_health(tmp_path):
    bad = tmp_path / 'health.json'
    bad.write_text('{"overall":"degraded","state_reasons":"not-a-list"}', encoding='utf-8')
    section = collect_mcs(str(bad), now=NOW)
    assert section['health_overall'] == 'degraded' and 'state_reasons' not in section
    bad.write_text('not json', encoding='utf-8')
    assert collect_mcs(str(bad), now=NOW) is None
    assert collect_mcs(str(tmp_path / 'missing.json'), now=NOW) is None


def test_build_report_envelope_is_bounded_and_deterministic(tmp_path):
    data = tmp_path / 'data'
    data.mkdir()
    (data / 'health.json').write_text(json.dumps({'overall': 'ok', 'run_status': 'ok'}), encoding='utf-8')
    (data / 'mcs.log').write_bytes(b'')
    sections = collect_sections({'mode': 'hermes', 'mcs_process': 'stopped'}, {'state': 'suspended'},
                                data_dir=str(data), clock=lambda: NOW)
    built = build_report(sections, sequence=3, clock=lambda: NOW)
    assert built is not None
    report, raw = built
    assert report['schema_version'] == 'sdc.device-telemetry.v1' and report['sequence'] == 3
    assert report['observed_at'] == int(NOW * 1000)
    assert len(raw) <= MAX_REPORT_BYTES
    assert set(report['sections']) <= set(SECTIONS)
    # Consent-scoped sections are filtered by the sender, not the collector.
    assert build_report({}, sequence=1, clock=lambda: NOW) is None


def test_collect_hardware_and_operations_never_guess():
    hardware = collect_hardware()
    if hardware is not None:
        assert hardware['schema_version'] == 'sdc.telemetry.hardware.v1'
        assert set(hardware) <= {'schema_version', 'chip', 'model', 'memory_bytes', 'os_name',
                                 'os_version', 'disk_total_bytes', 'disk_free_bytes'}
    section = collect_operations({'mode': 'unknown', 'mcs_process': 'unknown'}, {}, boot_time=None)
    assert section is None or set(section) <= {'schema_version', 'uptime_seconds', 'boot_id', 'services'}


def _stub_hardware_inputs(monkeypatch, mac_ver):
    monkeypatch.setattr('adapters.sdc.telemetry._sysctl', lambda *args, **kwargs: None)
    monkeypatch.setattr('platform.mac_ver', lambda: mac_ver)


def test_collect_hardware_macos_release_is_string(tmp_path, monkeypatch):
    _stub_hardware_inputs(monkeypatch, ('15.3', ('', '', ''), 'arm64'))
    hardware = collect_hardware()
    assert hardware['os_name'] == 'macOS' and hardware['os_version'] == '15.3'
    sections = collect_sections({'mode': 'standalone', 'mcs_process': 'running'}, {'state': 'active'},
                                data_dir=str(tmp_path), clock=lambda: NOW)
    assert isinstance(sections['hardware']['os_version'], str)
    built = build_report(sections, sequence=1, clock=lambda: NOW)
    assert built is not None
    assert json.loads(built[1])['sections']['hardware']['os_version'] == '15.3'


def test_collect_hardware_macos_release_missing_or_overlong(monkeypatch):
    _stub_hardware_inputs(monkeypatch, ('', ('', '', ''), 'arm64'))
    hardware = collect_hardware()
    assert 'os_name' not in hardware and 'os_version' not in hardware
    _stub_hardware_inputs(monkeypatch, ('x' * 33, ('', '', ''), 'arm64'))
    hardware = collect_hardware()
    assert 'os_name' not in hardware and 'os_version' not in hardware
    _stub_hardware_inputs(monkeypatch, ('15.3\nextra', ('', '', ''), 'arm64'))
    hardware = collect_hardware()
    assert hardware['os_name'] == 'macOS' and 'os_version' not in hardware
    _stub_hardware_inputs(monkeypatch, (('not', 'a', 'str'), ('', '', ''), 'arm64'))
    hardware = collect_hardware()
    assert 'os_name' not in hardware and 'os_version' not in hardware

def test_collect_release_uses_fixed_version_facts():
    from adapters.sdc.telemetry import collect_release
    section = collect_release({'mode': 'standalone', 'mcs_commit': 'a1b2c3', 'loaded_commit': 'd4e5f6',
                               'python_version': '3.13.7', 'macos_version': '15.3'})
    assert section == {'schema_version': 'sdc.telemetry.release.v1', 'runtime_mode': 'standalone',
                       'installed_commit': 'a1b2c3', 'loaded_commit': 'd4e5f6',
                       'python_version': '3.13.7', 'macos_version': '15.3'}
    assert collect_release({'mode': 'unknown'}) is None


def test_collect_operations_keeps_non_active_sdc_states(monkeypatch):
    monkeypatch.setattr('adapters.sdc.telemetry._sysctl', lambda *args, **kwargs: None)
    for state in ('suspended', 'revoked', 'pending'):
        section = collect_operations({}, {'state': state}, boot_time=None)
        assert section['services'] == [{'name': 'sdc', 'state': state}]


def test_log_collection_skips_only_overflowing_timestamps(tmp_path):
    path = tmp_path / 'mcs.log'
    error_at = NOW - 60
    lines = [json.dumps({'event': 'extract_loop_error', 'ts': 1e308}).encode(),
             json.dumps({'event': 'extract_loop_error', 'ts': 10 ** 307}).encode(),
             b'{"event": "extract_loop_error", "ts": ' + b'9' * 310 + b'}',
             json.dumps({'event': 'extract_loop_error', 'ts': error_at}).encode()]
    path.write_bytes(b'\n'.join(lines) + b'\n')
    logs = collect_logs(str(path), now=NOW)
    assert [entry['at'] for entry in logs['entries']] == [int(error_at * 1000)]
    assert collect_errors(str(path), now=NOW)['total'] == 1
    assert latest_error_at(str(path), now=NOW) == int(error_at * 1000)


def test_json_recursion_is_treated_as_malformed_input(tmp_path, monkeypatch):
    log = tmp_path / 'mcs.log'
    log.write_bytes(json.dumps({'event': 'extract_loop_error', 'ts': NOW - 60}).encode() + b'\n')
    health = tmp_path / 'health.json'
    health.write_text(json.dumps({'overall': 'ok', 'disk_free_mb': 10}), encoding='utf-8')

    def deep(*args, **kwargs):
        raise RecursionError('maximum recursion depth exceeded')

    monkeypatch.setattr('adapters.sdc.telemetry.json', SimpleNamespace(loads=deep, dumps=json.dumps))
    assert collect_logs(str(log), now=NOW)['entries'] == []
    assert collect_mcs(str(health), now=NOW) is None
    assert collect_performance(str(health)) is None


def test_log_entry_in_the_current_millisecond_is_kept(tmp_path):
    path = tmp_path / 'mcs.log'
    path.write_bytes(json.dumps({'event': 'extract_loop_error', 'ts': NOW + 0.0008}).encode() + b'\n')
    assert [entry['at'] for entry in collect_logs(str(path), now=NOW)['entries']] == [int(NOW * 1000)]


def test_huge_integers_never_break_other_sections(tmp_path, monkeypatch):
    monkeypatch.setattr('adapters.sdc.telemetry._sysctl', lambda *args, **kwargs: None)
    data = tmp_path / 'data'
    data.mkdir()
    huge = '9' * 310
    (data / 'mcs.log').write_bytes(b'{"event": "extract_loop_error", "ts": ' + huge.encode() + b'}\n')
    (data / 'health.json').write_text('{"overall": "ok", "last_ok_at": ' + huge + ', "disk_free_mb": ' + huge
                                      + ', "ledger_bytes": 10}', encoding='utf-8')
    sections = collect_sections({'mode': 'hermes', 'mcs_process': 'running'}, {'state': 'active'},
                                data_dir=str(data), clock=lambda: NOW)
    assert sections['logs']['entries'] == [] and sections['errors']['total'] == 0
    assert sections['mcs']['health_overall'] == 'ok' and 'last_ok_age_seconds' not in sections['mcs']
    assert sections['performance'] == {'schema_version': 'sdc.telemetry.performance.v1', 'ledger_bytes': 10}
    assert sections['operations']['services'] == [{'name': 'mcs', 'state': 'running'}, {'name': 'sdc', 'state': 'running'}]
    assert collect_operations({}, {}, boot_time=10 ** 310) is None

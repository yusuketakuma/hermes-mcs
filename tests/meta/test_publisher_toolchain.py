"""publisher_toolchain.py (M9/W12) の実測lock生成・照合を合成toolで検証。

実git/ghの能力確認・ネットワークには触れない。tmp_pathの偽実行ファイルで
PATHを差し替え、version/digest/capabilityの各分岐を確認する。
pythonは実行中のinterpreterを実測対象とする(ローカル・外部通信なし)。
"""
import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "scripts" / "development" / "publisher_toolchain.py"
_spec = importlib.util.spec_from_file_location('publisher_toolchain', CLI)
MODULE = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(MODULE)


def _run(*args):
    return subprocess.run([sys.executable, str(CLI), *args],
                          capture_output=True, text=True, timeout=30,
                          env=dict(os.environ))


def _fake_tool(directory, name, version='9.9.9', caps=True):
    path = directory / name
    if name == 'gh':
        body = ('#!/bin/sh\n'
                'if [ "$1" = "--version" ]; then\n'
                f'  echo "gh version {version}"\n  exit 0\nfi\n'
                'if [ "$1" = "release" ] && [ "$3" = "--help" ]; then\n'
                + ('  exit 0\n' if caps else '  exit 1\n')
                + 'fi\nexit 1\n')
    else:
        body = f'#!/bin/sh\necho "{name} version {version}"\n'
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP
               | stat.S_IXOTH)
    return path


@pytest.fixture
def fake_bin(tmp_path, monkeypatch):
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    for name in ('git', 'gh'):
        _fake_tool(bindir, name)
    monkeypatch.setenv('PATH', str(bindir))
    return bindir


def test_measure_writes_lock_with_real_digests(fake_bin, tmp_path):
    out = tmp_path / 'lock.json'
    proc = _run('measure', '--output', str(out))
    assert proc.returncode == 0, proc.stderr
    lock = json.loads(out.read_text())
    assert lock['schema_version'] == 'mcs.publisher-toolchain.v1'
    assert set(lock['tools']) == {'git', 'gh', 'python'}
    for tool in lock['tools'].values():
        assert tool['path']
        assert tool['version']
        assert len(tool['sha256']) == 64
    assert lock['gh_capabilities'] == {
        'release_verify': True, 'release_verify_asset': True}
    printed = json.loads(proc.stdout)
    assert printed['ok'] is True


def test_measure_refuses_existing_lock(fake_bin, tmp_path):
    out = tmp_path / 'lock.json'
    out.write_text('{}')
    proc = _run('measure', '--output', str(out))
    assert proc.returncode == 2
    assert json.loads(proc.stdout)['code'] == 'LOCK_EXISTS'


def test_measure_fails_closed_without_gh_capability(fake_bin, tmp_path):
    _fake_tool(fake_bin, 'gh', caps=False)
    out = tmp_path / 'l.json'
    proc = _run('measure', '--output', str(out))
    assert proc.returncode == 2
    result = json.loads(proc.stdout)
    assert result['code'] == 'TOOLCHAIN_UNAVAILABLE'
    assert 'verify-capability' in result['detail']
    assert not out.exists()


def test_measure_fails_closed_on_missing_tool(fake_bin, tmp_path):
    (fake_bin / 'git').unlink()
    proc = _run('measure', '--output', str(tmp_path / 'l.json'))
    assert proc.returncode == 2
    assert json.loads(proc.stdout)['code'] == 'TOOLCHAIN_UNAVAILABLE'


def test_check_passes_on_matching_lock(fake_bin, tmp_path):
    lock_path = tmp_path / 'lock.json'
    assert _run('measure', '--output', str(lock_path)).returncode == 0
    proc = _run('check', '--lock', str(lock_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout)['ok'] is True


def test_check_detects_toolchain_drift(fake_bin, tmp_path):
    lock_path = tmp_path / 'lock.json'
    assert _run('measure', '--output', str(lock_path)).returncode == 0
    _fake_tool(fake_bin, 'git', version='1.0.0-drift')
    proc = _run('check', '--lock', str(lock_path))
    assert proc.returncode == 2
    result = json.loads(proc.stdout)
    assert result['code'] == 'TOOLCHAIN_MISMATCH'
    assert 'tools' in result['detail']


def test_check_rejects_bad_lock(fake_bin, tmp_path):
    bad = tmp_path / 'bad.json'
    bad.write_text('{"schema_version": "other"}')
    proc = _run('check', '--lock', str(bad))
    assert proc.returncode == 2
    assert json.loads(proc.stdout)['code'] == 'LOCK_SCHEMA'


def _shape_docs():
    recorded = {'tools': {
        'git': {'path': '/usr/bin/git'},
        'gh': {'path': '/usr/bin/gh'},
        'python': {'path': '/opt/hostedtoolcache/Python/3.14.10/x64/bin/python3'},
    }}
    current = {'tools': {
        'git': {'path': '/usr/bin/git', 'version': 'git version 2.56.1'},
        'gh': {'path': '/usr/bin/gh', 'version': 'gh version 2.106.0 (2026-12-01)'},
        'python': {'path': '/opt/hostedtoolcache/Python/3.14.11/x64/bin/python3',
                   'version': 'Python 3.14.11'},
    }, 'gh_capabilities': {'release_verify': True, 'release_verify_asset': True}}
    return current, recorded


def test_hosted_runner_shape_accepts_only_constrained_patch_drift():
    current, recorded = _shape_docs()
    assert MODULE._hosted_runner_shape(current, recorded)
    for name, path in (('git', '/opt/git'), ('gh', '/opt/gh')):
        drift = json.loads(json.dumps(current))
        drift['tools'][name]['path'] = path
        assert not MODULE._hosted_runner_shape(drift, recorded)
    drift = json.loads(json.dumps(current))
    drift['tools']['python']['path'] = '/usr/bin/python3'
    assert not MODULE._hosted_runner_shape(drift, recorded)
    drift = json.loads(json.dumps(current))
    drift['tools']['python']['version'] = 'Python 3.15.0'
    assert not MODULE._hosted_runner_shape(drift, recorded)
    drift = json.loads(json.dumps(current))
    drift['gh_capabilities']['release_verify_asset'] = False
    assert not MODULE._hosted_runner_shape(drift, recorded)


def test_release_publish_uses_bounded_runner_drift_mode():
    workflow = (ROOT / '.github/workflows/release-publish.yml').read_text()
    checks = workflow.split('python3 ')[1:]
    toolchain = [part.split('\n', 1)[0] for part in checks
                 if 'publisher_toolchain.py check' in part.split('\n', 1)[0]]
    assert len(toolchain) == 5
    assert workflow.count('--allow-runner-drift') == 5
    assert '--measured-output publisher-toolchain-measured.json' in workflow
    assert 'publisher-toolchain-measured.json' in workflow.split('name: build-request', 1)[1]


def test_check_with_drift_mode_still_refuses_a_toolchain_outside_the_hosted_shape(fake_bin, tmp_path):
    """drift許容は GitHub hosted runner の形に限る。合成tool(pythonは実行中のinterpreter)は
    その形ではないので、flagがあってもdigestの違いは通らず、実測fileも書かない。"""
    lock_path, measured = tmp_path / 'lock.json', tmp_path / 'measured.json'
    assert _run('measure', '--output', str(lock_path)).returncode == 0
    _fake_tool(fake_bin, 'git', version='1.0.0-drift')
    proc = _run('check', '--lock', str(lock_path), '--allow-runner-drift', '--measured-output', str(measured))
    assert proc.returncode == 2
    assert json.loads(proc.stdout) == {'ok': False, 'code': 'TOOLCHAIN_MISMATCH', 'detail': 'shape:tools'}
    assert not measured.exists()


def test_check_writes_the_measurement_and_reports_no_drift_on_an_exact_match(fake_bin, tmp_path):
    lock_path, measured = tmp_path / 'lock.json', tmp_path / 'measured.json'
    assert _run('measure', '--output', str(lock_path)).returncode == 0
    proc = _run('check', '--lock', str(lock_path), '--allow-runner-drift', '--measured-output', str(measured))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout) == {'ok': True, 'lock': str(lock_path), 'drift': False,
                                       'measured_output': str(measured)}
    lock, seen = json.loads(lock_path.read_text()), json.loads(measured.read_text())
    assert seen['tools'] == lock['tools'] and seen['gh_capabilities'] == lock['gh_capabilities']


def test_accepted_runner_drift_is_reported_and_the_measurement_kept(tmp_path, monkeypatch, capsys):
    """形の条件を満たすdigest差は drift=true として通り、lockではなく実測値が残る。"""
    current, recorded = _shape_docs()
    for doc, digest in ((current, 'b' * 64), (recorded, 'a' * 64)):
        doc['schema_version'] = MODULE.LOCK_SCHEMA
        for tool in doc['tools'].values():
            tool['sha256'] = digest
    recorded['gh_capabilities'] = dict(current['gh_capabilities'])
    for name, tool in recorded['tools'].items():
        tool['version'] = current['tools'][name]['version']
    lock_path, measured = tmp_path / 'lock.json', tmp_path / 'measured.json'
    lock_path.write_text(json.dumps(recorded))
    monkeypatch.setattr(MODULE, 'measure', lambda: json.loads(json.dumps(current)))
    assert MODULE.main(['check', '--lock', str(lock_path)]) == 2
    assert json.loads(capsys.readouterr().out)['code'] == 'TOOLCHAIN_MISMATCH'
    assert MODULE.main(['check', '--lock', str(lock_path), '--allow-runner-drift',
                        '--measured-output', str(measured)]) == 0
    assert json.loads(capsys.readouterr().out)['drift'] is True
    assert json.loads(measured.read_text())['tools']['git']['sha256'] == 'b' * 64
    # 実測fileを書けないときは通さない。
    assert MODULE.main(['check', '--lock', str(lock_path), '--allow-runner-drift',
                        '--measured-output', str(tmp_path / 'missing' / 'measured.json')]) == 2
    assert json.loads(capsys.readouterr().out)['code'] == 'WRITE_FAILED'

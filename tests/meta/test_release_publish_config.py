"""release-publish開始前の設定検査を合成envで検証。"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts' / 'development' / 'check_release_publish_config.py'

VALID = {
    'MCS_PUBLISH_API_BASE': 'https://central.example.test',
    'MCS_RELEASE_POLICY_SHA256': 'a' * 64,
    'MCS_VERIFIER_CLOSURE_SHA256': 'b' * 64,
    'MCS_PUBLISH_TOOLCHAIN_SHA256': 'c' * 64,
}


def _run(env):
    return subprocess.run([sys.executable, str(SCRIPT)],
                          capture_output=True, text=True, timeout=10,
                          env={**os.environ, **env})


def test_valid_publication_config_passes():
    result = _run(VALID)
    assert result.returncode == 0
    assert 'release-publish config: ok' in result.stdout


def test_missing_config_names_every_required_value_without_leaking_values():
    result = _run({name: '' for name in VALID})
    assert result.returncode == 1
    for name in VALID:
        assert name in result.stdout
    assert 'https://central.example.test' not in result.stdout
    assert 'a' * 64 not in result.stdout


def test_rejects_malformed_hash_and_non_https_api_base():
    env = dict(VALID)
    env['MCS_PUBLISH_API_BASE'] = 'http://central.example.test'
    env['MCS_RELEASE_POLICY_SHA256'] = 'A' * 64
    result = _run(env)
    assert result.returncode == 1
    assert 'MCS_PUBLISH_API_BASE' in result.stdout
    assert 'MCS_RELEASE_POLICY_SHA256' in result.stdout
    assert 'MCS_VERIFIER_CLOSURE_SHA256' not in result.stdout


def _script_module():
    spec = importlib.util.spec_from_file_location('check_release_publish_config', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _step_envs_invoking(workflow_text, needle):
    steps = []
    current = None
    in_steps = False
    for line in workflow_text.splitlines():
        if line == '    steps:':
            in_steps = True
            continue
        if not in_steps:
            continue
        if line.strip() and not line.startswith('      '):
            in_steps = False
            if current is not None:
                steps.append(current)
            current = None
            continue
        if line.startswith('      - '):
            if current is not None:
                steps.append(current)
            current = [line]
        elif current is not None:
            current.append(line)
    if current is not None:
        steps.append(current)

    envs = []
    for step in steps:
        text = '\n'.join(step)
        if needle not in text:
            continue
        env = {}
        for index, line in enumerate(step):
            if line != '        env:':
                continue
            for entry in step[index + 1:]:
                indent = len(entry) - len(entry.lstrip(' '))
                if entry.strip() and indent <= 8:
                    break
                if indent != 10:
                    continue
                name, separator, value = entry.strip().partition(':')
                if separator:
                    env[name] = value.strip()
        envs.append(env)
    return envs


def test_release_publish_workflow_passes_every_required_config_value_to_check_step():
    module = _script_module()
    workflow = (ROOT / '.github' / 'workflows' / 'release-publish.yml').read_text()
    envs = _step_envs_invoking(workflow, 'scripts/development/check_release_publish_config.py')

    assert envs, 'workflowがcheck_release_publish_config.pyを実行していません'
    for env in envs:
        for name in module.REQUIRED_VARS:
            assert name in env
            assert env[name] == '${{ vars.' + name + ' || secrets.' + name + ' }}'

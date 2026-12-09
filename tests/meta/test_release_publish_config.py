"""release-publish開始前の設定検査を合成envで検証。"""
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

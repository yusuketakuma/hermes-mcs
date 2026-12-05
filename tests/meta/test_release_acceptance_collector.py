"""release acceptance collector/中央取得経路の合成検証。"""
import base64
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts' / 'development'))
sys.path.insert(0, str(ROOT / 'mcs'))

import collect_release_acceptance as collector  # noqa: E402
import fetch_release_acceptance as fetcher  # noqa: E402
from adapters.sdc import release_auto_contract as contract  # noqa: E402

COMMIT = 'd' * 40
TAG_OID = COMMIT
RUN_ID = 42
ATTEMPT = 2
LANES = collector.LANES


class FakeResponse:
    status = 200

    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, limit=-1):
        return self.payload


def _json_response(value):
    return FakeResponse(json.dumps(value).encode())


def github_opener(calls, *, broken_lane=None):
    def open_fn(req, timeout=None):
        url = req.full_url
        calls.append(url)
        suffix = '/repos/synthetic/repo'
        assert url.startswith('https://api.github.com' + suffix)
        path = url[len('https://api.github.com' + suffix):]
        if path == '/git/ref/tags/v1.2.3':
            return _json_response({'object': {'sha': TAG_OID, 'type': 'commit'}})
        if path == '/actions/runs/42/attempts/2':
            return _json_response({'id': RUN_ID, 'status': 'completed',
                                   'conclusion': 'success', 'event': 'push',
                                   'head_sha': COMMIT, 'run_attempt': ATTEMPT,
                                   'workflow_id': 123})
        if path == '/actions/runs/42/attempts/2/jobs?per_page=100':
            jobs = []
            for index, lane in enumerate(LANES, 1):
                conclusion = 'failure' if lane == broken_lane else 'success'
                jobs.append({'id': index, 'name': lane, 'run_id': RUN_ID,
                             'run_attempt': ATTEMPT, 'head_sha': COMMIT,
                             'status': 'completed', 'conclusion': conclusion,
                             'labels': ['ubuntu-latest'],
                             'runner_name': 'synthetic-runner',
                             'runner_group_name': 'github-hosted',
                             'workflow_name': 'ci'})
            return _json_response({'total_count': len(jobs), 'jobs': jobs})
        if path == '/contents/.github/workflows/ci.yml?ref=' + COMMIT:
            return _json_response({'encoding': 'base64',
                                   'content': base64.b64encode(b'name: ci\n').decode()})
        if path == '/branches/main':
            return _json_response({'commit': {'sha': 'e' * 40}})
        raise AssertionError(path)
    return open_fn


def test_collect_acceptance_from_successful_tag_ci():
    calls = []
    acceptance = collector.build_acceptance(
        'synthetic/repo', 'v1.2.3', RUN_ID, ATTEMPT, 12345, 777,
        'f' * 64, 'token', opener=github_opener(calls), now_ms=1700000000000)
    assert acceptance['schema_version'] == 'mcs.release-acceptance.v3'
    assert acceptance['mode'] == 'full_run'
    assert acceptance['source'] == {
        'repository_id': 12345, 'repository_owner_id': 777,
        'tag': 'v1.2.3', 'tag_oid': TAG_OID, 'commit': COMMIT,
        'main_snapshot_sha': 'e' * 40}
    assert [lane['lane'] for lane in acceptance['lanes']] == list(LANES)
    assert all(lane['coverage'] == 'executed'
               and lane['measured_result'] == 'success'
               and lane['job_ref']['run_id'] == RUN_ID
               and lane['job_ref']['run_attempt'] == ATTEMPT
               for lane in acceptance['lanes'])
    contract.parse_document(json.dumps(acceptance).encode(),
                            'ReleaseAcceptance', max_bytes=1048576)
    assert any('/actions/runs/42/attempts/2/jobs' in url for url in calls)


def test_collect_acceptance_fails_closed_when_lane_failed():
    with pytest.raises(SystemExit, match='CI_LANE_NOT_SUCCESS:macos'):
        collector.build_acceptance(
            'synthetic/repo', 'v1.2.3', RUN_ID, ATTEMPT, 12345, 777,
            'f' * 64, 'token', opener=github_opener([], broken_lane='macos'),
            now_ms=1700000000000)


def _central_opener(calls, payload):
    def open_fn(req, timeout=None):
        calls.append((req.full_url, req.get_header('Authorization')))
        assert req.full_url.endswith('/v3/mcs/publications/acceptances/read')
        return FakeResponse(payload)
    return open_fn


def test_fetch_acceptance_validates_central_receipt_and_writes_document(tmp_path, monkeypatch):
    example = json.loads((ROOT / 'adapters/sdc/contracts/mcs-auto/v3/examples/acceptance-full.json').read_text())['data']
    acceptance_id = example['acceptance_id']
    receipt = {'schema_version': 'mcs.acceptance-read-receipt.v3',
               'request_id': 'recovery-1', 'acceptance_id': acceptance_id,
               'acceptance_sha256': contract.hash_v3('release-acceptance', example),
               'acceptance': example, 'envelope': {'alg': 'PS256'}}
    calls = []
    (tmp_path / 'pins.json').write_text('[]')
    monkeypatch.setenv('MCS_PUBLISH_API_BASE', 'https://central.example')
    monkeypatch.setattr(fetcher._api, 'oidc_token', lambda env=None, *, opener=None: 'oidc')
    monkeypatch.setattr(fetcher._sig, 'verify_v3_envelope', lambda raw, **kw: example)
    out = tmp_path / 'acceptance.json'
    result = fetcher.fetch_acceptance(
        acceptance_id, 'recovery-1', str(tmp_path / 'pins.json'), str(out),
        opener=_central_opener(calls, json.dumps(receipt).encode()),
        now_ms=1700000000000)
    assert result == example
    assert json.loads(out.read_text()) == example
    assert calls == [('https://central.example/v3/mcs/publications/acceptances/read',
                      'Bearer oidc')]


def test_fetch_acceptance_rejects_signed_payload_mismatch(tmp_path, monkeypatch):
    example = json.loads((ROOT / 'adapters/sdc/contracts/mcs-auto/v3/examples/acceptance-full.json').read_text())['data']
    acceptance_id = example['acceptance_id']
    other = dict(example, approved_actor='other')
    receipt = {'acceptance_id': acceptance_id,
               'acceptance_sha256': contract.hash_v3('release-acceptance', example),
               'acceptance': example, 'envelope': {'alg': 'PS256'}}
    (tmp_path / 'pins.json').write_text('[]')
    monkeypatch.setenv('MCS_PUBLISH_API_BASE', 'https://central.example')
    monkeypatch.setattr(fetcher._api, 'oidc_token', lambda env=None, *, opener=None: 'oidc')
    monkeypatch.setattr(fetcher._sig, 'verify_v3_envelope', lambda raw, **kw: other)
    with pytest.raises(SystemExit, match='ACCEPTANCE_SIGNATURE_MISMATCH'):
        fetcher.fetch_acceptance(
            acceptance_id, 'recovery-1', str(tmp_path / 'pins.json'),
            str(tmp_path / 'acceptance.json'),
            opener=_central_opener([], json.dumps(receipt).encode()))

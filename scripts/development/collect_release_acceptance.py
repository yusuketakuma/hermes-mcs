#!/usr/bin/env python3
"""tag CIの実行記録からfull_run ReleaseAcceptanceを生成・登録する。"""
import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'mcs'))
import _mcs_path  # noqa: E402,F401
import build_request as _build_request  # noqa: E402
import release_publish_api as _api  # noqa: E402
from adapters.sdc import release_auto_contract as _contract  # noqa: E402

LANES = ('lint-test', 'hygiene', 'standalone-sdk', 'incident-gates',
         'macos', 'hermes-integration')
ACTOR = 'github-actions-release-acceptance-collector'


def _fail(code):
    raise SystemExit('collect_release_acceptance: ' + code)


def _get(repo, path, token, *, opener=None):
    status, doc = _api._github_call(
        'GET', _api.GITHUB_API + '/repos/' + repo + path, token,
        opener=opener)
    return doc


def _sha_text(data):
    return hashlib.sha256(data).hexdigest()


def _workflow_sha256(repo, commit, token, *, opener=None):
    doc = _get(repo, '/contents/.github/workflows/ci.yml?ref=' + commit,
               token, opener=opener)
    content = doc.get('content') if isinstance(doc, dict) else None
    encoding = doc.get('encoding') if isinstance(doc, dict) else None
    if not isinstance(content, str) or encoding != 'base64':
        _fail('CI_WORKFLOW_READ_INVALID')
    import base64
    try:
        return _sha_text(base64.b64decode(''.join(content.split()), validate=True))
    except Exception:
        _fail('CI_WORKFLOW_READ_INVALID')


def _job_ref(job, workflow_id, run_id, run_attempt):
    return {'workflow_id': workflow_id, 'run_id': run_id,
            'run_attempt': run_attempt, 'job_id': job['id'],
            'artifact_id': None}


def build_acceptance(repo, tag, run_id, run_attempt, repository_id,
                     repository_owner_id, policy_sha256, token,
                     *, opener=None, now_ms=None):
    """GitHub APIの成功記録だけからfull_run受入票を組み立てる。"""
    if not (isinstance(policy_sha256, str)
            and len(policy_sha256) == 64
            and all(c in '0123456789abcdef' for c in policy_sha256)):
        _fail('ROLLOUT_POLICY_SHA_INVALID')
    tag_oid, commit = _build_request._peel_tag(repo, tag, token,
                                               opener=opener)
    run = _get(repo, '/actions/runs/%d/attempts/%d' % (run_id, run_attempt),
               token, opener=opener)
    if not isinstance(run, dict) or run.get('id') != run_id \
            or run.get('status') != 'completed' \
            or run.get('conclusion') != 'success' \
            or run.get('event') != 'push' \
            or run.get('head_sha') != commit \
            or run.get('run_attempt') != run_attempt:
        _fail('UPSTREAM_RUN_MISMATCH')
    workflow_id = run.get('workflow_id')
    if not isinstance(workflow_id, int):
        _fail('UPSTREAM_RUN_MISMATCH')
    jobs_doc = _get(repo, '/actions/runs/%d/attempts/%d/jobs?per_page=100'
                    % (run_id, run_attempt), token, opener=opener)
    jobs = jobs_doc.get('jobs') if isinstance(jobs_doc, dict) else None
    if not isinstance(jobs, list) or jobs_doc.get('total_count') != len(jobs) \
            or len(jobs) > 100:
        _fail('CI_JOBS_READ_INVALID')
    by_name = {}
    for job in jobs:
        name = job.get('name') if isinstance(job, dict) else None
        if name in LANES:
            if name in by_name:
                _fail('CI_LANE_AMBIGUOUS')
            by_name[name] = job
    workflow_sha = _workflow_sha256(repo, commit, token, opener=opener)
    lanes = []
    for lane_name in LANES:
        job = by_name.get(lane_name)
        if job is None or job.get('run_id') != run_id \
                or job.get('run_attempt') != run_attempt \
                or job.get('head_sha') != commit \
                or job.get('status') != 'completed' \
                or job.get('conclusion') != 'success' \
                or not isinstance(job.get('id'), int):
            _fail('CI_LANE_NOT_SUCCESS:' + lane_name)
        suite_material = {'lane': lane_name,
                          'workflow_sha256': workflow_sha}
        environment_material = {
            'labels': job.get('labels') if isinstance(job.get('labels'), list) else [],
            'runner_name': job.get('runner_name'),
            'runner_group_name': job.get('runner_group_name'),
            'runner_environment': job.get('runner_environment')}
        evidence_material = {
            'check_run_url': job.get('check_run_url'), 'completed_at': job.get('completed_at'),
            'conclusion': job.get('conclusion'), 'head_sha': job.get('head_sha'),
            'html_url': job.get('html_url'), 'id': job.get('id'),
            'name': job.get('name'), 'run_attempt': job.get('run_attempt'),
            'run_id': job.get('run_id'), 'started_at': job.get('started_at'),
            'status': job.get('status'), 'workflow_name': job.get('workflow_name')}
        lanes.append({
            'lane': lane_name,
            'source_commit': commit,
            'environment_digest': _contract.hash_v3('acceptance-environment', environment_material),
            'suite_digest': _contract.hash_v3('acceptance-suite', suite_material),
            'evidence_sha256': _contract.hash_v3('acceptance-evidence', evidence_material),
            'measured_result': 'success',
            'coverage': 'executed',
            'reused_from_commit': None,
            'impact_review_sha256': None,
            'resolution_evidence_sha256': None,
            'job_ref': _job_ref(job, workflow_id, run_id, run_attempt),
            'unexecuted_reason': None,
        })
    main = _get(repo, '/branches/main', token, opener=opener)
    main_commit = main.get('commit') if isinstance(main, dict) else None
    main_sha = main_commit.get('sha') if isinstance(main_commit, dict) else None
    if not isinstance(main_sha, str) or len(main_sha) != 40:
        _fail('MAIN_SNAPSHOT_INVALID')
    source = {'repository_id': repository_id,
              'repository_owner_id': repository_owner_id,
              'tag': tag, 'tag_oid': tag_oid, 'commit': commit,
              'main_snapshot_sha': main_sha}
    checks_material = [{'lane': lane['lane'],
                        'environment_digest': lane['environment_digest'],
                        'suite_digest': lane['suite_digest'],
                        'evidence_sha256': lane['evidence_sha256']}
                       for lane in lanes]
    acceptance = {
        'schema_version': 'mcs.release-acceptance.v3',
        'acceptance_id': str(uuid.uuid4()),
        'source': source,
        'mode': 'full_run',
        'policy_sha256': policy_sha256,
        'lanes': lanes,
        'release_checks_digest': _contract.hash_v3('release-checks', checks_material),
        'unresolved_product_failures': [],
        'accepted': True,
        'accepted_at': int(time.time() * 1000) if now_ms is None else now_ms,
        'approved_actor': ACTOR,
    }
    try:
        _contract.parse_document(json.dumps(acceptance).encode(),
                                 'ReleaseAcceptance', max_bytes=1048576)
    except Exception:
        _fail('ACCEPTANCE_INVALID')
    return acceptance


def write_json(path, value):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                 separators=(',', ':')) + '\n')


def register_acceptance(acceptance, *, opener=None):
    base = _api.api_base()
    body = {'request_id': 'acceptance-registration-' + acceptance['acceptance_id'],
            'acceptance': acceptance}
    raw = _api.api_request('POST', base + '/v3/mcs/publications/acceptances/register',
                           token=_api.oidc_token, body=body, opener=opener)
    try:
        doc = json.loads(raw)
    except Exception:
        raise _api.PublishApiError('RESPONSE_INVALID') from None
    if doc.get('acceptance_id') != acceptance['acceptance_id'] \
            or doc.get('acceptance_sha256') != _contract.hash_v3('release-acceptance', acceptance):
        raise _api.PublishApiError('ACCEPTANCE_REGISTER_MISMATCH')
    return doc


def main(argv=None):
    parser = argparse.ArgumentParser(prog='collect_release_acceptance')
    parser.add_argument('--tag', required=True)
    parser.add_argument('--run-id', required=True, type=int)
    parser.add_argument('--run-attempt', required=True, type=int)
    parser.add_argument('--repository-id', required=True, type=int)
    parser.add_argument('--repository-owner-id', required=True, type=int)
    parser.add_argument('--policy-sha256', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--register', action='store_true')
    args = parser.parse_args(argv)
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if not token:
        _fail('GITHUB_TOKEN_MISSING')
    repo = _api.github_repo_slug()
    acceptance = build_acceptance(repo, args.tag, args.run_id,
                                  args.run_attempt, args.repository_id,
                                  args.repository_owner_id,
                                  args.policy_sha256, token)
    write_json(args.output, acceptance)
    if args.register:
        write_json('acceptance-register-receipt.json',
                   register_acceptance(acceptance))


if __name__ == '__main__':
    main()

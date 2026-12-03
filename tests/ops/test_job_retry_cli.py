"""Synthetic diagnosis-bound retries use existing receipts and safety checks."""
import json
import time
import uuid

import pytest

import cloud_cli
import job_cli
import job_diagnostics
import mcs_cli
import mcs_requests
import mcs_util
from inference_version import CURRENT_VERSION, VERSION_KEY
from ledger import Ledger
from mcs_util import payload_hash


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path
    (root / 'data').mkdir()
    ledger = Ledger(str(root / 'data/ledger.db'))
    ledger.ensure_patient(1)
    ledger.db.execute("INSERT INTO messages(message_id,project_id,body_text,body_state) VALUES(42,1,'synthetic-private','full')")
    payload = {VERSION_KEY: CURRENT_VERSION, 'generation': 'g1', 'targets': [42]}
    job = ledger.job_add('semantic', 1, 42, payload=payload)
    ledger.db.execute("UPDATE fetch_jobs SET state='failed',attempts=6 WHERE job_id=?", (job,))
    ledger.db.commit()
    cfg = {'mcs_login_id': 'synthetic', 'notify_target': 'slack:#synthetic',
           'semantic': {'mode': 'assist', 'project_ids': [1]}}
    monkeypatch.setattr(mcs_util, 'HOME', str(root))
    monkeypatch.setattr(mcs_util, 'load_config_checked', lambda: cfg)
    yield ledger, job, payload, cfg
    ledger.close()


def request(world):
    ledger, job, payload, cfg = world
    ledger.db.execute('BEGIN')
    report = job_diagnostics.diagnose_job(ledger.db, cfg, job)
    ledger.db.rollback()
    return {'version': 1, 'cmd': 'ops.retry', 'command_id': str(uuid.uuid4()),
            'actor': 'synthetic-operator', 'human_confirmed': True, 'project_id': 1,
            'job_id': job, 'expected_payload_hash': payload_hash(payload),
            'diagnosis_hash': report['diagnosis_hash'], 'remediation': report['remediation_code'],
            'additional_attempts': 1, 'reason': 'synthetic investigation and corrective action'}


@pytest.mark.parametrize("witness", ["restored", "corrupt", "journal"])
def test_retry_restore_hold_precedes_writer_under_the_lock(world, monkeypatch, witness):
    from pathlib import Path
    import ledger as ledger_module
    import notify_spool
    import update_journal
    import writer_lock

    ledger, _, _, _ = world
    req = request(world)
    data = Path(mcs_util.HOME) / "data"
    if witness == "journal":
        state = update_journal.default_state()
        state["applying"] = {"restore_incomplete": True}
        (data / "update_state.json").write_text(json.dumps(state))
    else:
        (data / "restore_pending.json").write_text("{invalid" if witness == "corrupt" else
            json.dumps({"by": "mcs_recover", "phase": "restored"}))
    before = ledger.db.total_changes
    gate = notify_spool.restore_writer_hold
    observed = []

    def locked_gate(destination):
        assert writer_lock.acquire_run_lock(str(data / "run.lock")) is None
        observed.append(True)
        return gate(destination)

    monkeypatch.setattr(notify_spool, "restore_writer_hold", locked_gate)
    monkeypatch.setattr(ledger_module, "Ledger", lambda *a, **k: pytest.fail("restore-held retry opened a writer"))
    assert job_cli.main([
        "retry", "--job-id", str(req["job_id"]), "--diagnosis-hash", req["diagnosis_hash"],
        "--expected-payload-hash", req["expected_payload_hash"], "--remediation", req["remediation"],
        "--additional-attempts", "1", "--confirm-human", "--reason", req["reason"],
    ]) == 1
    assert observed == [True] and ledger.db.total_changes == before


def test_retry_unknown_reason_after_human_investigation_preserves_history_and_receipt(world):
    ledger, job, payload, cfg = world
    req = request(world)
    first = mcs_requests.apply_command(ledger, req, cfg=cfg)
    assert first['outcome'] == 'applied'
    assert mcs_requests.apply_command(ledger, req, cfg=cfg) == first
    row = ledger.db.execute('SELECT state,attempts,payload FROM fetch_jobs WHERE job_id=?', (job,)).fetchone()
    assert row['state'] == 'pending' and row['attempts'] == 6
    actual = json.loads(row['payload'])
    assert actual['generation'] == payload['generation'] and actual['manual_attempt_limit'] == 7


@pytest.mark.parametrize('change,error', [('source', 'diagnosis_changed'), ('scope', 'diagnosis_changed'),
                                          ('remediation', 'remediation_mismatch')])
def test_retry_rechecks_diagnosis_in_receipt_transaction(world, change, error):
    ledger, job, payload, cfg = world
    req = request(world)
    if change == 'source':
        ledger.db.execute("UPDATE messages SET body_text='synthetic-changed' WHERE message_id=42")
        ledger.db.commit()
    elif change == 'scope':
        cfg['semantic']['project_ids'] = [2]
    else:
        req['remediation'] = 'budget'
    assert mcs_requests.apply_command(ledger, req, cfg=cfg)['error'] == error
    assert ledger.db.execute('SELECT state FROM fetch_jobs WHERE job_id=?', (job,)).fetchone()[0] == 'failed'


def test_retry_validation_requires_human_reason_and_paired_fields(world):
    req = request(world)
    for changes in ({'human_confirmed': False}, {'reason': ''}, {'diagnosis_hash': 'bad'}, {'remediation': 'arbitrary'}):
        assert mcs_requests.validate({**req, **changes}) is not None


def test_cli_unconfirmed_retry_never_opens_reader(monkeypatch, capsys):
    monkeypatch.setattr(mcs_util, 'load_config', lambda: {})
    monkeypatch.setattr(cloud_cli, '_reader', lambda: pytest.fail('unconfirmed read'))
    assert job_cli.main(['retry', '--job-id', '1', '--diagnosis-hash', '0'*64,
                         '--expected-payload-hash', '0'*64, '--remediation', 'investigate']) == 1
    assert '--confirm-human' in capsys.readouterr().out


def test_cli_failed_list_is_content_free_and_public_route_works(world, monkeypatch, capsys):
    monkeypatch.setenv('MCS_LIFECYCLE_PINNED', '1')
    assert mcs_cli.main(['jobs', 'failed']) == 0
    text = capsys.readouterr().out
    assert 'synthetic-private' not in text and 'project_id' not in text
    report = json.loads(text)
    assert report['jobs'][0]['reason_code'] == 'unknown'


def test_cli_retry_uses_writer_lock_and_identical_command_is_replayable(world, monkeypatch, capsys):
    import writer_lock
    ledger, job, payload, cfg = world
    req = request(world)
    calls = []
    real = writer_lock.acquire_run_lock
    monkeypatch.setattr(writer_lock, 'acquire_run_lock', lambda path: calls.append(path) or real(path))
    args = ['retry', '--job-id', str(job), '--diagnosis-hash', req['diagnosis_hash'],
            '--expected-payload-hash', req['expected_payload_hash'], '--remediation', req['remediation'],
            '--additional-attempts', '1', '--confirm-human', '--reason', req['reason'], '--command-id', req['command_id']]
    assert job_cli.main(args) == 0
    first = json.loads(capsys.readouterr().out)
    assert job_cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == first
    assert len(calls) == 2


@pytest.mark.parametrize('block', ['off', 'legacy'])
def test_matching_diagnosis_cannot_override_blockers(world, block):
    ledger, job, payload, cfg = world
    if block == 'off':
        cfg['semantic']['mode'] = 'off'
    else:
        from inference_version import LEGACY_VERSION
        payload[VERSION_KEY] = LEGACY_VERSION
        ledger.db.execute('UPDATE fetch_jobs SET payload=? WHERE job_id=?', (json.dumps(payload), job))
        ledger.db.commit()
    req = request(world)
    receipt = mcs_requests.apply_command(ledger, req, cfg=cfg)
    assert receipt['error'] == 'retry_blocked'
    assert ledger.db.execute('SELECT state FROM fetch_jobs WHERE job_id=?', (job,)).fetchone()[0] == 'failed'


def test_retry_below_limit_does_not_extend_attempts(world):
    ledger, job, payload, cfg = world
    ledger.db.execute('UPDATE fetch_jobs SET attempts=2 WHERE job_id=?', (job,))
    ledger.db.commit()
    req = request(world)
    req.pop('additional_attempts')
    assert mcs_requests.apply_command(ledger, req, cfg=cfg)['outcome'] == 'applied'
    row = ledger.db.execute('SELECT attempts,payload FROM fetch_jobs WHERE job_id=?', (job,)).fetchone()
    assert row[0] == 2 and 'manual_attempt_limit' not in json.loads(row[1])


@pytest.mark.parametrize('invalid', [None, {}, {'mcs_login_id': 123}])
def test_cli_invalid_config_never_opens_reader(world, monkeypatch, invalid):
    monkeypatch.setattr(mcs_util, 'load_config_checked', lambda: invalid)
    monkeypatch.setattr(cloud_cli, '_reader', lambda: pytest.fail('invalid config read'))
    assert job_cli.main(['failed']) == 1


def test_config_becomes_unreadable_under_writer_lock_changes_nothing(world, monkeypatch):
    ledger, job, payload, cfg = world
    req = request(world)
    configs = iter([cfg, None])
    monkeypatch.setattr(mcs_util, 'load_config_checked', lambda: next(configs))
    before = ledger.db.total_changes
    args = ['retry', '--job-id', str(job), '--diagnosis-hash', req['diagnosis_hash'],
            '--expected-payload-hash', req['expected_payload_hash'], '--remediation', req['remediation'],
            '--additional-attempts', '1', '--confirm-human', '--reason', req['reason'], '--command-id', req['command_id']]
    assert job_cli.main(args) == 1
    assert ledger.db.total_changes == before
    assert ledger.db.execute('SELECT count(*) FROM command_receipts').fetchone()[0] == 0
    assert ledger.db.execute('SELECT state FROM fetch_jobs WHERE job_id=?', (job,)).fetchone()[0] == 'failed'


@pytest.mark.parametrize('cfg', [None, {}])
def test_direct_diagnosed_retry_requires_valid_config(world, cfg):
    ledger, job, payload, _ = world
    req = request(world)
    assert mcs_requests.apply_command(ledger, req, cfg=cfg)['error'] == 'config_invalid'
    assert ledger.db.execute('SELECT state FROM fetch_jobs WHERE job_id=?', (job,)).fetchone()[0] == 'failed'


def retire_request(world, **extra):
    ledger, job, payload, cfg = world
    req = {'version': 1, 'cmd': 'ops.semantic_retire', 'command_id': str(uuid.uuid4()),
           'actor': 'synthetic-operator', 'human_confirmed': True, 'project_id': 1,
           'job_id': job, 'expected_payload_hash': payload_hash(payload),
           'min_age_days': 30, 'reason': 'synthetic stale unverified job retirement'}
    req.update(extra)
    return req


def prepare_retirable(world):
    ledger, job, payload, cfg = world
    ledger.db.execute("UPDATE fetch_jobs SET state='pending',attempts=0,created_at=1,updated_at=1 WHERE job_id=?", (job,))
    ledger.db.commit()
    return ledger, job, payload, cfg


def test_semantic_retire_marks_old_unstarted_job_failed_replayably(world):
    ledger, job, payload, cfg = prepare_retirable(world)
    req = retire_request(world)
    first = mcs_requests.apply_command(ledger, req, cfg=cfg)
    assert first['outcome'] == 'applied'
    assert mcs_requests.apply_command(ledger, req, cfg=cfg) == first
    row = ledger.db.execute('SELECT state,attempts,reason_code,next_try,payload FROM fetch_jobs WHERE job_id=?', (job,)).fetchone()
    assert row['state'] == 'failed' and row['attempts'] == 0
    assert row['reason_code'] == 'semantic_retired' and row['next_try'] == 0
    assert json.loads(row['payload']) == payload


@pytest.mark.parametrize('change,error', [
    ('young', 'retire_age_unverified'), ('attempted', 'retire_attempted'),
    ('failed', 'retire_not_pending'), ('payload', 'payload_changed')])
def test_semantic_retire_refuses_unproven_or_changed_job(world, change, error):
    ledger, job, payload, cfg = prepare_retirable(world)
    if change == 'young':
        ledger.db.execute('UPDATE fetch_jobs SET created_at=? WHERE job_id=?', (time.time(), job))
    elif change == 'attempted':
        ledger.db.execute('UPDATE fetch_jobs SET attempts=1 WHERE job_id=?', (job,))
    elif change == 'failed':
        ledger.db.execute("UPDATE fetch_jobs SET state='failed' WHERE job_id=?", (job,))
    ledger.db.commit()
    req = retire_request(world)
    if change == 'payload':
        req['expected_payload_hash'] = '0' * 64
    receipt = mcs_requests.apply_command(ledger, req, cfg=cfg)
    assert receipt['error'] == error
    if change != 'failed':
        assert ledger.db.execute('SELECT state FROM fetch_jobs WHERE job_id=?', (job,)).fetchone()[0] == 'pending'


def test_semantic_retire_validation_requires_human_reason_age_and_hash(world):
    req = retire_request(world)
    for changes in ({'human_confirmed': False}, {'reason': ''}, {'min_age_days': 0}, {'expected_payload_hash': 'bad'}):
        assert mcs_requests.validate({**req, **changes}) is not None


def test_cli_unconfirmed_retire_never_opens_reader(monkeypatch, capsys):
    monkeypatch.setattr(mcs_util, 'load_config', lambda: {})
    monkeypatch.setattr(cloud_cli, '_reader', lambda: pytest.fail('unconfirmed read'))
    assert job_cli.main(['retire', '--job-id', '1', '--expected-payload-hash', '0'*64]) == 1
    assert '--confirm-human' in capsys.readouterr().out


def test_cli_retirable_lists_content_free_hash_for_old_unstarted_jobs(world, capsys):
    ledger, job, payload, cfg = prepare_retirable(world)
    assert job_cli.main(['retirable', '--min-age-days', '30']) == 0
    text = capsys.readouterr().out
    assert 'synthetic-private' not in text and 'project_id' not in text and 'targets' not in text
    report = json.loads(text)
    assert report['jobs'] == [{'job_id': job, 'expected_payload_hash': payload_hash(payload), 'age_days': report['jobs'][0]['age_days']}]
    assert report['jobs'][0]['age_days'] > 30


def test_semantic_retire_rejects_reseeded_or_partially_started_job(world):
    ledger, job, payload, cfg = prepare_retirable(world)
    req = retire_request(world)
    ledger.db.execute('UPDATE fetch_jobs SET updated_at=created_at+1 WHERE job_id=?', (job,))
    ledger.db.commit()
    assert mcs_requests.apply_command(ledger, req, cfg=cfg)['error'] == 'retire_age_unverified'
    ledger.db.execute('UPDATE fetch_jobs SET updated_at=created_at WHERE job_id=?', (job,))
    ledger.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) VALUES('semantic_summary',1,42,'{}','{}',1)")
    ledger.db.commit()
    req = retire_request(world)
    assert mcs_requests.apply_command(ledger, req, cfg=cfg)['error'] == 'retire_progress_unverified'
    assert ledger.db.execute('SELECT state FROM fetch_jobs WHERE job_id=?', (job,)).fetchone()[0] == 'pending'


def test_semantic_retired_job_is_not_automatically_revived(world):
    ledger, job, payload, cfg = prepare_retirable(world)
    req = retire_request(world)
    assert mcs_requests.apply_command(ledger, req, cfg=cfg)['outcome'] == 'applied'
    ledger.db.execute('UPDATE fetch_jobs SET updated_at=1 WHERE job_id=?', (job,))
    ledger.db.commit()
    import semantic_drain
    assert semantic_drain.revive_failed(ledger, now=time.time(), cfg=cfg)['revived'] == 0
    assert ledger.db.execute('SELECT state FROM fetch_jobs WHERE job_id=?', (job,)).fetchone()[0] == 'failed'


def test_cli_retirable_skips_rows_with_progress_before_the_display_limit(world, capsys):
    ledger, job, payload, cfg = prepare_retirable(world)
    # Fill the first page with rows that already have semantic output; the one
    # untouched job after them must still be shown.
    for n in range(3):
        mid = 100 + n
        ledger.db.execute("INSERT INTO fetch_jobs(kind,project_id,message_id,payload,state,next_try,created_at,updated_at) "
                          "VALUES('semantic',1,?,?,'pending',0,1,1)",
                          (mid, json.dumps({**payload, 'targets': [mid]}, sort_keys=True)))
        ledger.db.execute("INSERT INTO messages(message_id,project_id,body_text,body_state) VALUES(?,1,'synthetic-private','full')", (mid,))
        ledger.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) "
                          "VALUES('semantic_summary',1,?,'{}','{}',1)", (mid,))
    ledger.db.commit()
    assert job_cli.main(['retirable', '--min-age-days', '30', '--limit', '1']) == 0
    out = json.loads(capsys.readouterr().out)
    assert [item['job_id'] for item in out['jobs']] == [job]
    assert out['truncated'] is False


def test_cli_retirable_skips_malformed_payload_json(world, capsys):
    ledger, job, payload, cfg = prepare_retirable(world)
    ledger.db.execute("INSERT INTO messages(message_id,project_id,body_text,body_state) VALUES(43,1,'synthetic-private','full')")
    ledger.db.execute("INSERT INTO fetch_jobs(kind,project_id,message_id,payload,state,next_try,created_at,updated_at) "
                      "VALUES('semantic',1,43,'{invalid','pending',0,0,0)")
    ledger.db.commit()
    assert job_cli.main(['retirable', '--min-age-days', '30']) == 0
    out = json.loads(capsys.readouterr().out)
    assert [item['job_id'] for item in out['jobs']] == [job]


def test_retired_job_is_diagnosed_as_retired_not_as_an_unknown_failure(world):
    ledger, job, payload, cfg = prepare_retirable(world)
    assert mcs_requests.apply_command(ledger, retire_request(world), cfg=cfg)['outcome'] == 'applied'
    ledger.db.execute('BEGIN')
    report = job_diagnostics.diagnose_job(ledger.db, cfg, job)
    ledger.db.rollback()
    assert report['reason_code'] == 'semantic_retired'
    assert report['remediation_code'] == 'retired' and 'retired' in report['blockers']
    assert 'reason_unverified' not in report['warnings']


@pytest.mark.parametrize('kind', ['semantic_facts_v4', 'semantic_extraction_chunk_v2', 'semantic_coverage'])
def test_current_semantic_outputs_prove_progress_for_retire_and_retirable(world, capsys, kind):
    ledger, job, payload, cfg = prepare_retirable(world)
    ledger.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) VALUES(?,1,42,'{}','{}',1)",
                      (kind,))
    ledger.db.commit()
    assert job_cli.main(['retirable', '--min-age-days', '30']) == 0
    assert json.loads(capsys.readouterr().out)['jobs'] == []
    assert mcs_requests.apply_command(ledger, retire_request(world), cfg=cfg)['error'] == 'retire_progress_unverified'


def test_usage_reserved_by_a_failed_attempt_does_not_block_retire(world):
    ledger, job, payload, cfg = prepare_retirable(world)
    ledger.db.execute("INSERT INTO artifacts(kind,project_id,message_id,content,meta,created_at) "
                      "VALUES('semantic_usage',1,42,'{}','{}',1)")
    ledger.db.commit()
    assert mcs_requests.apply_command(ledger, retire_request(world), cfg=cfg)['outcome'] == 'applied'

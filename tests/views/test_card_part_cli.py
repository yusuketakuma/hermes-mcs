"""Local operator CLI plans and enqueues only synthetic sealed recovery envelopes."""
import io
import json

import pytest

import ledger
import mcs_view
import notify_card_resolve
from notify_testkit import CFG, NOW, SCOPE, _uuid, led as led
from test_card_part_resolve import prepare

pytestmark = pytest.mark.usefixtures("v1_thread_bodies")


def snapshot(store, tmp_path):
    store.db.commit()
    path = store.db.execute('PRAGMA database_list').fetchone()[2]
    return ledger.publish_snapshot(path, str(tmp_path / 'snapshots'))


def stdin(monkeypatch, value):
    monkeypatch.setattr(mcs_view.sys, 'stdin', io.TextIOWrapper(io.BytesIO(json.dumps(value).encode())))


def envelope(req):
    return {k: v for k, v in req.items() if k not in ('cmd', 'version', 'human_confirmed')}


def test_cli_plan_readonly_then_enqueue(led, tmp_path, monkeypatch, capsys):
    req = prepare(led)
    snap = snapshot(led, tmp_path)
    inbox = tmp_path / 'cmd'
    inbox.mkdir()
    common = ['--snapshot', snap, '--cmd-dir', str(inbox)]
    before = led.db.total_changes
    assert mcs_view.main(common + ['card_part_plan', '--delivery-id', req['delivery_id'],
                                   '--part-id', req['part_id']]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan['cmd'] == 'ops.card_part_resolve'
    assert plan['manifest_sha256'] == req['manifest_sha256']
    assert plan['payload_sha256'] == req['payload_sha256']
    assert not set(plan) & {'body', 'text', 'human_confirmed', 'reason', 'result'}
    assert led.db.total_changes == before and not list(inbox.iterdir())
    stdin(monkeypatch, envelope(req))
    assert mcs_view.main(common + ['control', 'card_part_resolve', '--confirm-human']) == 0
    assert json.loads(capsys.readouterr().out)['outcome'] == 'queued'
    queued = json.loads(next(inbox.glob('*.json')).read_text())
    assert queued == req
    assert 'project_id' not in queued
    assert led.db.total_changes == before


@pytest.mark.parametrize('failure', ['confirmation', 'reason', 'worker', 'envelope'])
def test_cli_does_not_bypass_recovery_validator(led, tmp_path, monkeypatch, capsys, failure):
    req = prepare(led)
    snap = snapshot(led, tmp_path)
    inbox = tmp_path / 'cmd'
    inbox.mkdir()
    command = ['--snapshot', snap, '--cmd-dir', str(inbox), 'control', 'card_part_resolve']
    body = envelope(req)
    if failure != 'confirmation':
        command.append('--confirm-human')
    if failure == 'reason':
        del body['reason']
    elif failure == 'worker':
        body['evidence']['worker_stopped'] = False
    elif failure == 'envelope':
        body['human_confirmed'] = True
    stdin(monkeypatch, body)
    if failure == 'confirmation':
        with pytest.raises(SystemExit) as exc:
            mcs_view.main(command)
        assert exc.value.code == 2
    else:
        assert mcs_view.main(command) == 1
    assert not list(inbox.iterdir())


def test_existing_card_resolve_still_requires_no_project(led, tmp_path, monkeypatch, capsys):
    req = prepare(led)
    snap = snapshot(led, tmp_path)
    inbox = tmp_path / 'cmd'
    inbox.mkdir()
    body = {'command_id': _uuid(990), 'actor': 'synthetic-operator', 'reason': 'synthetic remote check',
            'delivery_id': req['delivery_id'], 'attempt_id': req['attempt_id'],
            'result': 'mark_delivered', 'message_id': 'synthetic-post', **SCOPE,
            'evidence': {'method': 'remote_check', 'ref': 'synthetic-proof'}}
    stdin(monkeypatch, body)
    assert mcs_view.main(['--snapshot', snap, '--cmd-dir', str(inbox), 'control',
                          'card_resolve', '--confirm-human']) == 0
    assert json.loads(capsys.readouterr().out)['outcome'] == 'queued'
    queued = json.loads(next(inbox.glob('*.json')).read_text())
    assert queued['cmd'] == 'ops.card_resolve' and 'project_id' not in queued


def card_body(req, transport=None):
    body = {'command_id': _uuid(991), 'actor': 'synthetic-operator', 'reason': 'synthetic remote check',
            'delivery_id': req['delivery_id'], 'attempt_id': req['attempt_id'],
            'result': 'mark_delivered', 'message_id': 'synthetic-post', **SCOPE,
            'evidence': {'method': 'remote_check', 'ref': 'synthetic-proof', 'worker_stopped': True}}
    if transport is not None:
        body.update(transport=transport, team_id='synthetic-team')
        del body['guild_id']
    return body


@pytest.mark.parametrize('transport,version', [(None, 1), ('slack', 2), ('lineworks', 3)])
def test_card_resolve_selects_transport_version_without_requiring_render(led, tmp_path, monkeypatch, capsys,
                                                                      transport, version):
    req = prepare(led)
    snap = snapshot(led, tmp_path)
    inbox = tmp_path / 'cmd'
    inbox.mkdir()
    body = card_body(req, transport)
    body['delivery_id'] = _uuid(992)  # A restore may have lost the render; apply owns that check.
    stdin(monkeypatch, body)
    before = led.db.total_changes
    assert mcs_view.main(['--snapshot', snap, '--cmd-dir', str(inbox), 'control',
                          'card_resolve', '--confirm-human']) == 0
    assert json.loads(capsys.readouterr().out)['outcome'] == 'queued'
    queued = json.loads(next(inbox.glob('*.json')).read_text())
    assert queued == {**body, 'version': version, 'cmd': 'ops.card_resolve', 'human_confirmed': True}
    assert led.db.total_changes == before


@pytest.mark.parametrize('transport', ['other', '', None, True, 1, [], {}])
def test_card_resolve_rejects_unknown_or_non_string_transport(led, tmp_path, monkeypatch, capsys, transport):
    req = prepare(led)
    snap = snapshot(led, tmp_path)
    inbox = tmp_path / 'cmd'
    inbox.mkdir()
    body = card_body(req, 'slack')
    body['transport'] = transport
    stdin(monkeypatch, body)
    assert mcs_view.main(['--snapshot', snap, '--cmd-dir', str(inbox), 'control',
                          'card_resolve', '--confirm-human']) == 1
    assert json.loads(capsys.readouterr().out)['error'] == 'bad_transport'
    assert not list(inbox.iterdir())


@pytest.mark.parametrize('failure', ['confirmation', 'reason', 'evidence', 'worker', 'version'])
def test_card_transport_version_does_not_bypass_approval(led, tmp_path, monkeypatch, capsys, failure):
    req = prepare(led)
    snap = snapshot(led, tmp_path)
    inbox = tmp_path / 'cmd'
    inbox.mkdir()
    body = card_body(req, 'slack')
    body['result'] = 'mark_not_sent'
    body.pop('message_id')
    body['evidence']['proof'] = 'remote_absent'
    if failure in ('reason', 'evidence'):
        del body[failure]
    elif failure == 'worker':
        body['evidence']['worker_stopped'] = False
    elif failure == 'version':
        body['version'] = 2
    stdin(monkeypatch, body)
    command = ['--snapshot', snap, '--cmd-dir', str(inbox), 'control', 'card_resolve']
    if failure == 'confirmation':
        with pytest.raises(SystemExit) as exc:
            mcs_view.main(command)
        assert exc.value.code == 2
    else:
        assert mcs_view.main(command + ['--confirm-human']) == 1
    assert not list(inbox.iterdir())


@pytest.mark.parametrize('transport', ['slack', 'lineworks'])
def test_queued_transport_scope_is_still_rejected_against_stored_attempt(led, tmp_path, monkeypatch, capsys,
                                                                     transport):
    req = prepare(led)
    snap = snapshot(led, tmp_path)
    inbox = tmp_path / 'cmd'
    inbox.mkdir()
    body = card_body(req, transport)
    body['attempt_id'] = led.db.execute(
        'SELECT attempt_id FROM notification_delivery_attempts WHERE delivery_id=?',
        (req['delivery_id'],)).fetchone()[0]
    stdin(monkeypatch, body)
    assert mcs_view.main(['--snapshot', snap, '--cmd-dir', str(inbox), 'control',
                          'card_resolve', '--confirm-human']) == 0
    capsys.readouterr()
    queued = json.loads(next(inbox.glob('*.json')).read_text())
    before = dict(led.db.execute('SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?',
                                (req['delivery_id'], req['part_id'])).fetchone())
    result = notify_card_resolve.apply_card_resolve(led, queued, CFG, NOW + 1)
    assert result['outcome'] == 'rejected' and result['error'] == 'scope_mismatch'
    assert dict(led.db.execute('SELECT * FROM notification_render_parts WHERE delivery_id=? AND part_id=?',
                              (req['delivery_id'], req['part_id'])).fetchone()) == before


def test_unavailable_plan_has_nonzero_exit_and_not_a_chat_view(led, tmp_path, capsys):
    req = prepare(led)
    snap = snapshot(led, tmp_path)
    assert mcs_view.main(['--snapshot', snap, 'card_part_plan', '--delivery-id', req['delivery_id'],
                          '--part-id', 'missing']) == 1
    assert json.loads(capsys.readouterr().out)['error'] == 'unknown_part'
    view = mcs_view.View(snap)
    try:
        with pytest.raises(ValueError, match='unknown_view'):
            view.read('card_part_plan', project=1)
    finally:
        view.close()


def test_cli_recovery_parts_and_card_part_check(led, tmp_path, capsys):
    req = prepare(led)
    snap = snapshot(led, tmp_path)
    inbox = tmp_path / 'cmd'
    inbox.mkdir()
    common = ['--snapshot', snap, '--cmd-dir', str(inbox)]
    assert mcs_view.main(common + ['recovery_parts']) == 0
    page = json.loads(capsys.readouterr().out)
    assert page['limit'] == 20 and page['offset'] == 0
    assert isinstance(page['total'], int) and isinstance(page['items'], list)
    assert mcs_view.main(common + ['recovery_parts', '--limit=-1']) == 1
    assert json.loads(capsys.readouterr().out)['error'] == 'bad_page'
    assert mcs_view.main(common + ['card_part_check', '--delivery-id', req['delivery_id'],
                                   '--part-id', req['part_id'],
                                   '--data-dir', str(tmp_path / 'absent')]) == 1
    check = json.loads(capsys.readouterr().out)
    assert check['journal_check'] == 'unknown' and check['journal']['state'] == 'unreadable'
    assert check['journal_checks']['remote_absent'] == 'unknown'
    assert 'error' not in check


def test_lineworks_absence_keeps_duplicate_risk_gate(led, tmp_path, monkeypatch, capsys):
    req = prepare(led)
    snap = snapshot(led, tmp_path)
    inbox = tmp_path / 'cmd'
    inbox.mkdir()
    body = envelope(req)
    body.update(transport='lineworks', team_id='synthetic-team', result='mark_not_sent')
    del body['guild_id']
    body['evidence']['proof'] = 'remote_absent'
    stdin(monkeypatch, body)
    assert mcs_view.main(['--snapshot', snap, '--cmd-dir', str(inbox), 'control',
                          'card_part_resolve', '--confirm-human']) == 1
    assert json.loads(capsys.readouterr().out)['error'] == 'duplicate_risk_acknowledgement_required'
    assert not list(inbox.iterdir())


def _control_actions():
    parser = mcs_view._parser()
    kinds = next(a for a in parser._actions if a.dest == 'kind').choices
    return set(next(a for a in kinds['control']._actions if a.dest == 'action').choices)


def test_recovery_parts_summary_is_read_only_and_page_independent(led, tmp_path, monkeypatch, capsys):
    import hashlib
    import mcs_util
    monkeypatch.setattr(mcs_util, 'load_config_checked', lambda: CFG)
    req = prepare(led)
    snap = snapshot(led, tmp_path)
    inbox = tmp_path / 'cmd'
    inbox.mkdir()
    common = ['--snapshot', snap, '--cmd-dir', str(inbox)]
    digest = hashlib.sha256(open(snap, 'rb').read()).hexdigest()
    actions = _control_actions()
    assert mcs_view.main(common + ['recovery_parts']) == 0
    first = json.loads(capsys.readouterr().out)
    assert mcs_view.main(common + ['recovery_parts', '--offset', '5']) == 0
    second = json.loads(capsys.readouterr().out)
    assert {'total', 'offset', 'limit', 'truncated', 'items', 'summary'} == set(first)
    for key in ('status', 'active', 'population', 'note'):
        assert key in first['summary']
    assert first['summary']['active']['by_state']['unknown'] >= 1
    assert first['summary']['population']['status'] == 'recorded'
    assert any(item['delivery_id'] == req['delivery_id'] for item in first['items'])
    assert first['summary'] == second['summary']
    assert hashlib.sha256(open(snap, 'rb').read()).hexdigest() == digest
    assert not list(inbox.iterdir())
    # the breakdown adds no write action: approval stays one human-confirmed command
    assert actions == _control_actions() == {
        'scan', 'retry', 'pause', 'resume', 'adopt_summary', 'signal_dismiss', 'signal_policy',
        'refstat_approve', 'card_resolve', 'card_part_resolve', 'card_part_tracking_ack',
        'attachment_identity_confirm', 'patient_notify_level_set'}


def test_recovery_parts_summary_is_unknown_when_tracking_receipts_overflow(led, tmp_path, monkeypatch, capsys):
    import mcs_util
    import notify_tracking_ack
    monkeypatch.setattr(mcs_util, 'load_config_checked', lambda: CFG)
    prepare(led)
    snap = snapshot(led, tmp_path)

    def overflow(db):
        raise ValueError('tracking_ack_observation_incomplete')

    monkeypatch.setattr(notify_tracking_ack, 'receipt_targets', overflow)
    assert mcs_view.main(['--snapshot', snap, 'recovery_parts']) == 0
    page = json.loads(capsys.readouterr().out)
    assert page['summary'] == {'status': 'unknown', 'reason': 'tracking_ack_observation_incomplete',
                               'note': 'plan_eligibility_only_not_delivery_proof'}
    assert isinstance(page['items'], list) and page['total'] >= 1

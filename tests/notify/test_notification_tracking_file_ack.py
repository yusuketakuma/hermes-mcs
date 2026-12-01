"""Historical file non-deliveries require their exact original approval and a successor."""
import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import notify_cards
import notify_card_maintenance
import notify_recovery
import notify_attachment_confirm
import notify_scope
import notify_delivery_health
import notify_tracking_ack as tracking
import notify_transport
import notify_part_receipts
import present_slack
from adapters.common import envelopes
from notify_testkit import NOW, _latest_render, _uuid, led as led
from slack_testkit import ROOT_TS, SLACK
from test_card_preflight_file_groups import group_unknown
from test_file_group_dependency_refusal import _confirm_stage, _refused, _request
from test_notification_tracking_ack import originals

__all__ = ['led']


@pytest.fixture
def history(led, monkeypatch, request, tmp_path):
    monkeypatch.setattr(present_slack, 'BODY_ON_FACE', False)
    original_state = getattr(request, 'param', 'pending')
    if original_state == 'not_sent':
        _, old, _, stage, _ = _refused(led, tmp_path, monkeypatch)
        _confirm_stage(led, old, stage)
        req = _request(notify_recovery.card_part_resolve_plan(led, old['delivery_id'], 'file_group'))
    else:
        req, old, _ = group_unknown(led)
    if original_state == 'pending':
        with led.db:
            led.db.execute(
                "UPDATE notification_render_parts SET state='pending',attempt_id=NULL,error_code=NULL "
                "WHERE delivery_id=? AND part_id='file_group'",
                (old['delivery_id'],))
    plan = notify_recovery.card_part_resolve_plan(led, old['delivery_id'], 'file_group')
    resolve = {**req, **plan, 'result': 'mark_not_sent', 'evidence': {
        **req['evidence'], 'proof': 'dependency_rejected' if original_state == 'not_sent' else 'no_journal_started'}}
    resolve.pop('remote_id', None)
    receipt = notify_recovery.apply_card_part_resolve(led, resolve, SLACK, NOW + 1)
    assert receipt['outcome'] == 'applied', receipt.get('error')
    if original_state == 'not_sent':
        assert led.db.execute("SELECT error_code FROM notification_render_parts WHERE delivery_id=? "
                              "AND part_id='file_group'", (old['delivery_id'],)).fetchone()[0] == 'stage_receipt_missing'
    # A new source file changes the next group; no later exact-payload
    # receipt can falsely stand in for the old undelivered group.
    with led.db:
        led.db.execute(
            "INSERT INTO attachments(message_id,file_id,name,local_path,bytes,sha256,state,downloaded_at,created_at) "
            "VALUES(100,'synthetic-third','synthetic-third.pdf','/tmp/fake-third.txt',10,?,'downloaded',?,?)",
            ('ab' * 32, NOW, NOW))
    # The resolver's retry holds until every unattested collected upload
    # identity is approved through the real ops.attachment_identity_confirm
    # chain; each applied receipt re-seals the held update to edit_only reuse.
    held = _latest_render(led)
    if held['state'] == 'held':
        for n, row in enumerate(led.db.execute(
                "SELECT part_id FROM notification_render_parts WHERE delivery_id=? "
                "AND kind='attachment_part' AND state='held' AND attempt_id IS NULL "
                "AND error_code='attachment_upload_identity_unverified' ORDER BY idx",
                (held['delivery_id'],))):
            plan = notify_attachment_confirm.attachment_identity_confirm_plan(
                led.db, held['delivery_id'], row['part_id'])
            assert 'error' not in plan, plan
            confirm = {**plan, 'command_id': _uuid(950 + n), 'actor': 'synthetic-operator',
                       'human_confirmed': True, 'reason': '合成の添付同一性確認',
                       'evidence': {'method': 'synthetic_remote_check', 'ref': 'synthetic',
                                    'worker_stopped': True}}
            receipt = notify_attachment_confirm.apply_attachment_identity_confirm(led, confirm)
            assert receipt['outcome'] == 'applied', receipt.get('error')
    with led.db:
        queued = _latest_render(led)
        if queued['delivery_id'] != old['delivery_id']:
            # The resolver already issued an unclaimed retry. Supersede it
            # through normal cancellation before modeling the later file set.
            assert queued['state'] == 'queued'
            assert led.db.execute(
                'SELECT 1 FROM notification_delivery_attempts WHERE delivery_id=?',
                (queued['delivery_id'],)).fetchone() is None
            notify_cards._cancel_render(led.db, queued['delivery_id'], NOW + 2)
        assert notify_cards.issue_render(led.db, old['card_id'], SLACK, NOW + 2, [], force=True)
    successor = _latest_render(led)
    spec = json.loads(successor['spec_json'])
    claim = {'spec': spec, 'attempt_id': 'd' * 16, 'worker_id': 'e' * 16,
             'payload_hash': successor['payload_hash']}
    assert notify_transport.apply_transport_begin(led, envelopes.transport_begin(claim), SLACK, now=NOW + 3)['granted']
    assert notify_transport.apply_transport_receipt(
        led, envelopes.transport_receipt(claim, 'delivered', message_id=ROOT_TS), SLACK, now=NOW + 3)['applied']
    for part in spec['parts']['manifest'][1:]:
        remote = part.get('prior_remote_id') or (
            ROOT_TS if part['kind'] in ('thread', 'file_group') else
            'F_SYNTHETIC_' + str(part['attachment_id']) if part['kind'] == 'attachment_part' else
            f"1790000001.{part['index']:06d}")
        assert notify_part_receipts.apply_part_receipt(
            led, envelopes.part_receipt(claim, part, 'delivered', remote_id=remote), SLACK, now=NOW + 3)['applied']
    plan = tracking.build_plan(led.db, old['delivery_id'], 'file_group', cfg=SLACK)
    assert 'error' not in plan, plan
    ack = {**plan, 'command_id': _uuid(940), 'actor': 'synthetic-operator', 'human_confirmed': True,
           'reason': '過去の未配送事実を残して追跡を終了。'}
    return SimpleNamespace(ledger=led, db=led.db, old=old, successor=successor,
                           resolution=resolve, ack=ack)


@pytest.mark.parametrize('history', ['unknown', 'pending', 'not_sent'], indirect=True)
def test_exact_original_negative_approval_allows_only_receipt_closure(history, monkeypatch):
    item = history.ack['targets'][0]
    assert item['resolution_command_id'] == history.resolution['command_id']
    before = originals(history.db)
    raw = notify_delivery_health.incomplete_parts_health(history.db, NOW + 4, SLACK)
    assert raw['active_total'] >= 1
    for _module in (notify_cards, notify_card_maintenance):
        monkeypatch.setattr(_module, 'issue_render', lambda *args, **kwargs: pytest.fail('tracking attempted resend'))
    receipt = tracking.apply(history.ledger, history.ack, SLACK, NOW + 4)
    assert receipt['outcome'] == 'applied'
    assert receipt['delivery_outcome'] == 'not_sent' and receipt['residual'] == 'unrecovered'
    assert originals(history.db) == before
    after = notify_delivery_health.incomplete_parts_health(history.db, NOW + 5, SLACK)
    assert after['total'] == raw['total']
    assert after['active_total'] == raw['active_total'] - 1
    assert after['acknowledged_unresolved_total'] == 1
    assert tracking.apply(history.ledger, history.ack, SLACK, NOW + 6) == receipt
    with history.db:
        history.db.execute('UPDATE notification_renders SET spec_json=NULL')
    assert notify_delivery_health.incomplete_parts_health(history.db, NOW + 7, SLACK)['acknowledged_unresolved_total'] == 1


def test_auto_ack_closes_only_file_history_with_original_negative_approval(history):
    req = {**history.ack, 'cmd': tracking.AUTO_COMMAND, 'command_id': _uuid(931),
           'actor': tracking.AUTO_ACTOR, 'reason': tracking.AUTO_REASON,
           'human_confirmed': False}
    before = originals(history.db)
    receipt = tracking.apply(history.ledger, req, SLACK, NOW + 4)
    assert receipt['outcome'] == 'applied' and receipt['kind'] == tracking.AUTO_COMMAND
    assert receipt['actor'] == tracking.AUTO_ACTOR and receipt['human_confirmed'] is False
    assert originals(history.db) == before
    health = notify_delivery_health.incomplete_parts_health(history.db, NOW + 5, SLACK)
    assert health['acknowledged_unresolved_total'] == 1


def test_auto_repair_pass_closes_file_history_once_without_operator_input(history):
    import notify_auto_repair
    db_path = history.db.execute('PRAGMA database_list').fetchone()[2]
    home = str(Path(db_path).parent.parent)
    result = notify_auto_repair.run(home, SLACK, NOW + 4, min_interval_s=0)
    assert result['enabled'] is True and result['last_result']['applied'] == 1
    assert result['last_result']['errors'] == {}
    assert notify_delivery_health.incomplete_parts_health(history.db, NOW + 5, SLACK)['acknowledged_unresolved_total'] == 1
    second = notify_auto_repair.run(home, SLACK, NOW + 5, min_interval_s=0)
    assert second['last_result']['applied'] == 0
    assert history.db.execute("SELECT COUNT(*) FROM command_receipts WHERE outcome='applied' "
                              "AND json_extract(receipt_json,'$.kind')=?",
                              (tracking.AUTO_COMMAND,)).fetchone()[0] == 1


def test_auto_repair_uses_the_shared_writer_lock(history, monkeypatch):
    import notify_auto_repair
    import writer_lock
    paths = []
    monkeypatch.setattr(writer_lock, 'acquire_run_lock', lambda path=None: paths.append(path) or None)
    db_path = history.db.execute('PRAGMA database_list').fetchone()[2]
    home = str(Path(db_path).parent.parent)
    result = notify_auto_repair.run(home, SLACK, NOW + 4, min_interval_s=0)
    assert result['reason'] == 'writer_busy'
    assert paths == [os.path.join(home, 'data', 'run.lock')]


def test_auto_repair_uses_remaining_receipt_budget(history, monkeypatch):
    import notify_auto_repair
    monkeypatch.setattr(tracking, 'applied_receipt_count', lambda db, kind: notify_auto_repair.AUTO_RECEIPT_BUDGET - 19)
    db_path = history.db.execute('PRAGMA database_list').fetchone()[2]
    home = str(Path(db_path).parent.parent)
    result = notify_auto_repair.run(home, SLACK, NOW + 4, min_interval_s=0)
    assert result['last_result']['applied'] == 1
    assert result['last_result']['errors'] == {}


def test_auto_repair_caps_targets_at_remaining_receipt_budget(monkeypatch):
    import notify_auto_repair
    rows = [{'delivery_id': _uuid(980), 'part_id': 'one', 'oldest': 1},
            {'delivery_id': _uuid(981), 'part_id': 'two', 'oldest': 2}]
    monkeypatch.setattr(tracking, 'applied_receipt_count', lambda db, kind: notify_auto_repair.AUTO_RECEIPT_BUDGET - 1)
    monkeypatch.setattr(notify_auto_repair, '_candidate_rows', lambda db, cfg: rows)
    monkeypatch.setattr(tracking, 'receipt_targets', lambda db: {})
    monkeypatch.setattr(tracking, 'acknowledged', lambda db, row, receipts, cfg: False)
    monkeypatch.setattr(tracking, 'target', lambda db, delivery_id, part_id, cfg: {
        'delivery_id': delivery_id, 'part_id': part_id, 'successor_id': _uuid(982), 'proof': 'a' * 64})
    batches = []
    monkeypatch.setattr(notify_auto_repair, '_apply_chunk',
                        lambda db, cfg, targets, now: batches.append(targets) or (len(targets), {}))
    result, _cursor = notify_auto_repair._drain(None, SLACK, NOW, {'cursor': 0})
    assert len(batches) == 1 and len(batches[0]) == 1
    assert result['scanned'] == 1 and result['eligible'] == 1 and result['applied'] == 1


def test_auto_repair_stops_before_receipt_observation_budget(history, monkeypatch):
    import notify_auto_repair
    monkeypatch.setattr(tracking, 'applied_receipt_count', lambda db, kind: notify_auto_repair.AUTO_RECEIPT_BUDGET)
    db_path = history.db.execute('PRAGMA database_list').fetchone()[2]
    home = str(Path(db_path).parent.parent)
    result = notify_auto_repair.run(home, SLACK, NOW + 4, min_interval_s=0)
    assert result['last_result']['applied'] == 0
    assert result['last_result']['errors'] == {'auto_receipt_budget_exceeded': 1}
    assert history.db.execute("SELECT COUNT(*) FROM command_receipts WHERE outcome='applied' "
                              "AND json_extract(receipt_json,'$.kind')=?",
                              (tracking.AUTO_COMMAND,)).fetchone()[0] == 0


@pytest.mark.parametrize('fault', ['missing', 'receipt', 'digest', 'part', 'attempt', 'scope',
                                   'scope_result', 'part_state', 'successor', 'resolution_id'])
def test_changed_original_proof_or_scope_cannot_close_history(history, fault):
    req = copy.deepcopy(history.ack)
    with history.db:
        if fault == 'missing':
            history.db.execute('DELETE FROM command_receipts WHERE command_id=?', (history.resolution['command_id'],))
        elif fault == 'receipt':
            row = history.db.execute('SELECT receipt_json FROM command_receipts WHERE command_id=?',
                                     (history.resolution['command_id'],)).fetchone()
            receipt = json.loads(row[0])
            receipt['actor'] = 'synthetic-forged'
            history.db.execute('UPDATE command_receipts SET receipt_json=? WHERE command_id=?',
                               (json.dumps(receipt), history.resolution['command_id']))
        elif fault == 'scope_result':
            row = history.db.execute('SELECT receipt_json FROM command_receipts WHERE command_id=?',
                                     (history.resolution['command_id'],)).fetchone()
            receipt = json.loads(row[0])
            receipt['scope'] = {**receipt['scope'], 'result': 'mark_delivered', 'remote_id': 'FORGED'}
            history.db.execute('UPDATE command_receipts SET receipt_json=? WHERE command_id=?',
                               (json.dumps(receipt), history.resolution['command_id']))
        elif fault == 'part_state':
            row = history.db.execute('SELECT receipt_json FROM command_receipts WHERE command_id=?',
                                     (history.resolution['command_id'],)).fetchone()
            receipt = json.loads(row[0])
            receipt['part_state'] = 'delivered'
            history.db.execute('UPDATE command_receipts SET receipt_json=? WHERE command_id=?',
                               (json.dumps(receipt), history.resolution['command_id']))
        elif fault == 'digest':
            history.db.execute('UPDATE command_receipts SET payload_hash=? WHERE command_id=?',
                               ('b' * 64, history.resolution['command_id']))
        elif fault == 'part':
            history.db.execute("UPDATE notification_render_parts SET payload_sha256=? "
                               "WHERE delivery_id=? AND part_id='file_group'", ('c' * 64, history.old['delivery_id']))
        elif fault == 'attempt':
            history.db.execute("UPDATE notification_delivery_attempts SET state='unknown' WHERE delivery_id=?",
                               (history.old['delivery_id'],))
        elif fault == 'scope':
            history.db.execute("UPDATE notification_cards SET channel_id='C_OTHER_SYNTHETIC'")
        elif fault == 'successor':
            history.db.execute("UPDATE notification_renders SET state='cancelled' WHERE delivery_id=?",
                               (history.successor['delivery_id'],))
        else:
            req['targets'][0]['resolution_command_id'] = _uuid(999)
    before = originals(history.db)
    result = tracking.apply(history.ledger, req, SLACK, NOW + 4)
    assert result['outcome'] == 'rejected' and result['error'] == 'tracking_ack_stale_plan'
    assert originals(history.db) == before


def test_scope_keys_reject_request_fields():
    slack = {'transport': 'slack', 'profile': 'P', 'application_id': 'A',
             'team_id': 'T', 'channel_id': 'C'}
    assert notify_scope.scope_keys_allowed(slack)
    assert notify_scope.scope_keys_allowed({'profile': 'P', 'application_id': 'A',
                                            'guild_id': 'G', 'channel_id': 'C'})
    for polluted in ({**slack, 'result': 'mark_delivered'},
                     {**slack, 'remote_id': 'x'},
                     {'transport': 'slack', 'result': 'mark_not_sent'},
                     {'profile': 'P', 'remote_id': 'x'},
                     {'transport': 'bogus', 'team_id': 'T'},
                     {'transport': 'discord', 'team_id': 'T', 'channel_id': 'C'},
                     'not-a-dict', None):
        assert not notify_scope.scope_keys_allowed(polluted)


def test_polluted_scope_cannot_replay_delivered_digest_as_not_sent():
    """P2 RED: a receipt claiming not_sent whose scope smuggles the original
    mark_delivered result/remote_id must not reconstruct the stored digest.
    The pre-fix ordering let scope override `result`, so the same fields hash
    to the original approval — pin that the new guard rejects up front."""
    from notify_attachment_identity import _part_resolution_request
    from mcs_util import payload_hash
    command_id, delivery_id = _uuid(970), _uuid(971)
    scope = {'transport': 'slack', 'profile': 'P', 'application_id': 'A',
             'team_id': 'T', 'channel_id': 'C'}
    fields = {'command_id': command_id, 'actor': 'op', 'reason': 'r',
              'delivery_id': delivery_id, 'part_id': 'part', 'attempt_id': 'att',
              'manifest_sha256': 'a' * 64, 'payload_sha256': 'b' * 64,
              'evidence': {'method': 'm', 'ref': 'r', 'worker_stopped': True}}
    original = {'version': 1, 'cmd': 'ops.card_part_resolve', 'human_confirmed': True,
                **scope, **fields, 'expected_state': 'unknown',
                'result': 'mark_delivered', 'remote_id': 'R1'}
    assert notify_recovery.validate_card_part_resolve(original) is None
    saved = {'command_id': command_id, 'payload_hash': payload_hash(original)}
    receipt = {'kind': 'ops.card_part_resolve', 'outcome': 'applied',
               'part_state': 'not_sent', 'command_id': command_id,
               'actor': 'op', 'reason': 'r', 'delivery_id': delivery_id,
               'part_id': 'part', 'attempt_id': 'att',
               'manifest_sha256': 'a' * 64, 'payload_sha256': 'b' * 64,
               'evidence': {'method': 'm', 'ref': 'r', 'worker_stopped': True},
               'scope': {**scope, 'result': 'mark_delivered', 'remote_id': 'R1'}}
    row = {'part_attempt': 'att', 'payload_hash': 'a' * 64, 'payload_sha256': 'b' * 64,
           'delivery_id': delivery_id, 'part_id': 'part', 'remote_id': 'R1',
           'transport': 'slack', 'profile': 'P', 'application_id': 'A',
           'team_id': 'T', 'channel_id': 'C'}
    # Pre-fix ordering put `result` before **scope, so the smuggled fields
    # rebuild the original approved request byte-for-byte (vulnerability proof).
    legacy_base = {'version': 1, 'cmd': 'ops.card_part_resolve', 'human_confirmed': True,
                   'result': 'mark_not_sent', **receipt['scope'], **fields}
    assert payload_hash({**legacy_base, 'expected_state': 'unknown'}) == saved['payload_hash']
    assert _part_resolution_request(saved, receipt, row, part_state='not_sent') is None


def test_current_or_non_operator_file_failure_never_becomes_history_ack(history):
    with history.db:
        history.db.execute('DELETE FROM command_receipts WHERE command_id=?', (history.resolution['command_id'],))
        history.db.execute("UPDATE notification_render_parts SET error_code='stage_receipt_missing' "
                           "WHERE delivery_id=? AND part_id='file_group'", (history.old['delivery_id'],))
    assert 'error' in tracking.build_plan(history.db, history.old['delivery_id'], 'file_group', cfg=SLACK)
    assert 'error' in tracking.build_plan(history.db, history.successor['delivery_id'], 'file_group', cfg=SLACK)

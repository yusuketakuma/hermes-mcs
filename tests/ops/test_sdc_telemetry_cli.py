"""Drive telemetry consent changes through the CLI with synthetic private state."""
import sys

import pytest

import sdc_telemetry_cli
from adapters.sdc.protocol import strict_json
from adapters.sdc.storage import Store
from adapters.sdc.telemetry_sender import TelemetrySender
from adapters.sdc.transport import TransportError

NOW = 1792713600
CONFIG = {'origin': 'https://ingest.invalid', 'audience': 'sdc:synthetic', 'environment': 'synthetic'}
DEVICE = '11111111-1111-4111-8111-111111111111'
KEY_ID = '22222222-2222-4222-8222-222222222222'
REQUEST_ID = '44444444-4444-4444-8444-444444444444'
FACTS = {'mode': 'standalone', 'mcs_process': 'running'}


class Peer:
    def __init__(self):
        self.sent, self.error = [], None

    def send(self, path, raw, headers):
        report = strict_json(raw)
        self.sent.append(report['report_id'])
        if self.error:
            raise self.error
        return {'code': 'accepted', 'request_id': REQUEST_ID, 'report_id': report['report_id'],
                'sections': sorted(report['sections'])}


def collector(facts, state, *, data_dir, clock, only=None):
    return {name: {'schema_version': f'sdc.telemetry.{name}.v1', 'sentinel': name}
            for name in only if name != 'logs'} | (
        {'logs': {'schema_version': 'sdc.telemetry.logs.v1', 'window_seconds': 3600, 'entries': [], 'dropped': 0}}
        if 'logs' in only else {})


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / 'private'
    cfg = {'runtime_mode': 'standalone', 'sdc': {'state_root': str(root)}}
    monkeypatch.setattr(sdc_telemetry_cli.mcs_util, 'load_config', lambda: cfg)
    monkeypatch.setattr(sdc_telemetry_cli.mcs_runtime, 'python_executable', lambda _: sys.executable)
    monkeypatch.setattr('builtins.input', lambda _: '1')
    with Store(root, create=True) as store:
        store.write('endpoint.json', CONFIG)
        store.write('credential', {'key': 'a1' * 32, 'key_id': KEY_ID})
        store.write('state.json', {'state': 'active', 'enabled': True, 'device_id': DEVICE, 'key_id': KEY_ID,
                                   'clock_status': 'ok', 'clock_checked_at': NOW, 'sequence': 7})
    peer = Peer()

    def tick():
        with Store(root) as store, store.lock():
            sender = TelemetrySender(store, peer, clock=lambda: NOW, data_dir=str(tmp_path / 'data'),
                                     collector=collector)
            return sender.tick(FACTS)

    def outbox_ids():
        with Store(root) as store:
            return [entry['report']['report_id'] for entry in store.read('telemetry-outbox.json')['entries']]

    return peer, tick, outbox_ids


def queue_unsent_report(peer, tick, outbox_ids):
    assert sdc_telemetry_cli.main(['enable']) == 0
    peer.error = TransportError(503, 'SDC_STORAGE_UNAVAILABLE', 30)
    assert tick() == 'SDC_TELEMETRY_RETRY_LATER'
    queued = outbox_ids()
    assert len(queued) == 1
    peer.error = None
    return queued[0]


def test_reconsent_after_disable_never_sends_report_collected_before_revoke(world):
    peer, tick, outbox_ids = world
    before_revoke = queue_unsent_report(peer, tick, outbox_ids)

    assert sdc_telemetry_cli.main(['disable']) == 0
    assert outbox_ids() == []

    assert sdc_telemetry_cli.main(['enable']) == 0
    assert tick() == 'SDC_TELEMETRY_ACCEPTED'
    assert peer.sent[-1] != before_revoke
    assert peer.sent.count(before_revoke) == 1


def test_reconsent_while_enabled_drops_reports_of_prior_consent(world):
    peer, tick, outbox_ids = world
    prior_consent = queue_unsent_report(peer, tick, outbox_ids)

    assert sdc_telemetry_cli.main(['enable']) == 0
    assert outbox_ids() == []
    assert tick() == 'SDC_TELEMETRY_ACCEPTED'
    assert peer.sent[-1] != prior_consent


def test_declined_reconsent_keeps_current_consent_outbox(world, monkeypatch):
    peer, tick, outbox_ids = world
    queued = queue_unsent_report(peer, tick, outbox_ids)
    monkeypatch.setattr('builtins.input', lambda _: '2')

    assert sdc_telemetry_cli.main(['enable']) == 0
    assert outbox_ids() == [queued]


def _break_outbox_attributes(root):
    import os
    os.chmod(root / 'telemetry-outbox.json', 0o644)


def test_disable_revokes_consent_even_when_outbox_cannot_be_cleared(world, tmp_path, capsys):
    peer, tick, outbox_ids = world
    queue_unsent_report(peer, tick, outbox_ids)
    root = tmp_path / 'private'
    _break_outbox_attributes(root)

    assert sdc_telemetry_cli.main(['disable']) == 0
    with Store(root) as store:
        assert store.read('telemetry-policy.json')['enabled'] is False
    assert 'SDC_TELEMETRY_OUTBOX_CLEAR_PENDING' in capsys.readouterr().err

    # Re-consent retries the purge and refuses while unsent reports may remain.
    assert sdc_telemetry_cli.main(['enable']) == 1
    with Store(root) as store:
        assert store.read('telemetry-policy.json')['enabled'] is False

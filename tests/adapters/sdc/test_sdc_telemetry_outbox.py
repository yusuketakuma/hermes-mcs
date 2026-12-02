"""Synthetic durable telemetry outbox checks."""
from adapters.sdc.storage import Store
from adapters.sdc.telemetry_outbox import MAX_ENTRIES, clear, enqueue, prune, read, remove


def report(number):
    return {'schema_version': 'sdc.device-telemetry.v1', 'report_id': f'{number:08d}-1111-4111-8111-111111111111',
            'sequence': number, 'observed_at': 1, 'sections': {'errors': {'schema_version': 'sdc.telemetry.errors.v1'}}}


def test_outbox_is_bounded_and_drops_oldest(tmp_path):
    with Store(tmp_path / 'private', create=True) as store:
        for number in range(1, MAX_ENTRIES + 3):
            enqueue(store, report(number), enqueued_at=number)
        outbox = read(store)
        assert len(outbox['entries']) == MAX_ENTRIES
        assert [entry['report']['sequence'] for entry in outbox['entries']] == list(range(3, MAX_ENTRIES + 3))
        assert outbox['dropped'] == 2
        remove(store, report(3)['report_id'])
        assert len(read(store)['entries']) == MAX_ENTRIES - 1
        clear(store)
        assert read(store)['entries'] == []


def test_prune_drops_expired_and_consent_revoked_entries(tmp_path):
    with Store(tmp_path / 'private', create=True) as store:
        enqueue(store, report(1), enqueued_at=1)
        other = report(2)
        other['sections'] = {'mcs': {'schema_version': 'sdc.telemetry.mcs.v1'}}
        enqueue(store, other, enqueued_at=10**12)
        outbox = prune(store, now_ms=10**12 + 1000, allowed_sections=['mcs'])
        assert len(outbox['entries']) == 1
        assert set(outbox['entries'][0]['report']['sections']) == {'mcs'}
        assert outbox['dropped'] == 1


def test_outbox_rejects_duplicate_report_id(tmp_path):
    with Store(tmp_path / 'private', create=True) as store:
        enqueue(store, report(1), enqueued_at=1)
        enqueue(store, report(1), enqueued_at=2)
        assert len(read(store)['entries']) == 1


def test_outbox_overflow_evicts_oldest_regular_before_priority(tmp_path):
    with Store(tmp_path / 'private', create=True) as store:
        enqueue(store, report(1), enqueued_at=1, priority=True)
        for number in range(2, MAX_ENTRIES + 1):
            enqueue(store, report(number), enqueued_at=number)
        enqueue(store, report(MAX_ENTRIES + 1), enqueued_at=MAX_ENTRIES + 1)
        outbox = read(store)
        sequences = [entry['report']['sequence'] for entry in outbox['entries']]
        assert 1 in sequences and len(sequences) == MAX_ENTRIES
        assert 2 not in sequences

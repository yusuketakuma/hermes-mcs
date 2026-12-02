"""Durable bounded outbox for consent-scoped telemetry reports."""
import time

SCHEMA = 'sdc.telemetry.outbox.v1'
MAX_ENTRIES = 8
MAX_ENTRY_AGE_MS = 7 * 86400000


def empty():
    return {'schema_version': SCHEMA, 'entries': [], 'dropped': 0}


def _report_valid(report):
    return (isinstance(report, dict)
            and set(report) == {'schema_version', 'report_id', 'sequence', 'observed_at', 'sections'}
            and report['schema_version'] == 'sdc.device-telemetry.v1'
            and isinstance(report['report_id'], str)
            and type(report['sequence']) is int and report['sequence'] >= 1
            and type(report['observed_at']) is int and report['observed_at'] >= 0
            and isinstance(report['sections'], dict) and report['sections'])


def validate(value):
    if (not isinstance(value, dict) or set(value) != {'schema_version', 'entries', 'dropped'}
            or value['schema_version'] != SCHEMA or type(value['dropped']) is not int
            or value['dropped'] < 0 or not isinstance(value['entries'], list)
            or len(value['entries']) > MAX_ENTRIES):
        raise ValueError('SDC_TELEMETRY_OUTBOX_INVALID')
    seen = set()
    for entry in value['entries']:
        if (not isinstance(entry, dict) or set(entry) != {'report', 'enqueued_at', 'attempts', 'priority'}
                or not _report_valid(entry['report'])
                or type(entry['enqueued_at']) is not int or entry['enqueued_at'] < 0
                or type(entry['attempts']) is not int or entry['attempts'] < 0
                or type(entry['priority']) is not bool
                or entry['report']['report_id'] in seen):
            raise ValueError('SDC_TELEMETRY_OUTBOX_INVALID')
        seen.add(entry['report']['report_id'])
    return value


def read(store):
    value = store.read('telemetry-outbox.json')
    return empty() if value is None else validate(value)


def write(store, outbox):
    validate(outbox)
    store.write('telemetry-outbox.json', outbox)
    return outbox


def clear(store):
    return write(store, empty())


def prune(store, *, now_ms=None, allowed_sections=None):
    outbox = read(store)
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    entries = []
    dropped = outbox['dropped']
    for entry in outbox['entries']:
        sections = set(entry['report']['sections'])
        expired = now_ms - entry['enqueued_at'] > MAX_ENTRY_AGE_MS
        consent_revoked = allowed_sections is not None and not sections <= set(allowed_sections)
        if expired or consent_revoked:
            dropped += 1
        else:
            entries.append(entry)
    while len(entries) > MAX_ENTRIES:
        ordinary = [index for index, item in enumerate(entries) if not item['priority']]
        index = min(ordinary or range(len(entries)), key=lambda item: entries[item]['enqueued_at'])
        entries.pop(index)
        dropped += 1
    return write(store, {'schema_version': SCHEMA, 'entries': entries, 'dropped': dropped})


def enqueue(store, report, *, enqueued_at, priority=False):
    outbox = read(store)
    if any(entry['report']['report_id'] == report['report_id'] for entry in outbox['entries']):
        return outbox
    entries = list(outbox['entries'])
    dropped = outbox['dropped']
    while len(entries) >= MAX_ENTRIES:
        ordinary = [index for index, item in enumerate(entries) if not item['priority']]
        index = min(ordinary or range(len(entries)), key=lambda item: entries[item]['enqueued_at'])
        entries.pop(index)
        dropped += 1
    entry = {'report': report, 'enqueued_at': enqueued_at, 'attempts': 0, 'priority': priority}
    entries.insert(0 if priority else len(entries), entry)
    return write(store, {'schema_version': SCHEMA, 'entries': entries, 'dropped': dropped})


def mark_attempt(store, report_id):
    outbox = read(store)
    entries = []
    for entry in outbox['entries']:
        if entry['report']['report_id'] == report_id:
            entry = {**entry, 'attempts': entry['attempts'] + 1}
        entries.append(entry)
    return write(store, {**outbox, 'entries': entries})


def remove(store, report_id):
    outbox = read(store)
    entries = [entry for entry in outbox['entries'] if entry['report']['report_id'] != report_id]
    return write(store, {**outbox, 'entries': entries})

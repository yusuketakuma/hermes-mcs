"""A local source repair cites no paid receipt, so retention neither pins nor holds one for it (#851 LP2)."""
import json
import time

import pytest

import history_retention
from test_maintenance_retention_cleanup import _expire_repair_accounting, _ledger, _repair_accounting

HEADER = 'patient_context_source_quality_repair_v1'
SLOT = 'patient_context_source_quality_repair_candidate_v1'
RECEIPTS = ('reserve', 'result', 'disposition')


def _local_repair(db, pid, *, slot, mark='local', header_phase='scanning'):
    """One local repair of source 1: its header, and one stored part when ``slot``."""
    origin = {'project_id': pid, 'repair_input_key': '9' * 64, 'source_key': 1, 'repair_backend': mark}
    db.artifact_add(HEADER, json.dumps({'phase': header_phase, 'cursor': 0, 'split': 0, 'attempts': 1}),
                    project_id=pid, meta=origin)
    if slot:
        db.artifact_add(SLOT, json.dumps({'phase': 'complete', 'chunk_span': [0, 4], 'part': 0, 'parts': 1,
                                          'facts': []}), project_id=pid, message_id=1, model='synthetic-local',
                        meta={**origin, 'unit_key': '8' * 64,
                              'provenance': {'backend': 'local', 'model': 'synthetic-local', 'profile': None}})


def _remaining(db, now):
    _expire_repair_accounting(db, now)
    history_retention.prune_history(db.db, now=now)
    return {row[0] for row in db.db.execute('SELECT artifact_id FROM artifacts')}


@pytest.mark.parametrize('stored', ['parts', 'header_only', 'held_header'])
def test_a_local_repair_holds_none_of_its_patients_receipts(tmp_path, stored):
    """Before LP2 the retention read a part without a reservation, or a header without a part,
    as a damaged paid repair and kept every receipt of the patient."""
    db = _ledger(tmp_path)
    try:
        now = time.time()
        unrelated = _repair_accounting(db, 1, 'b', header=False, slot=False)
        _local_repair(db, 1, slot=stored == 'parts', header_phase='held' if stored == 'held_header' else 'scanning')
        # The paid repair of another patient keeps its exact receipts as before.
        linked = _repair_accounting(db, 2, 'a')
        remaining = _remaining(db, now)
        assert not {unrelated[key] for key in RECEIPTS} & remaining
        assert {linked[key] for key in (*RECEIPTS, 'header', 'slot')} <= remaining
    finally:
        db.close()


def test_a_damaged_local_mark_still_holds_its_patients_receipts(tmp_path):
    db = _ledger(tmp_path)
    try:
        now = time.time()
        unrelated = _repair_accounting(db, 1, 'b', header=False, slot=False)
        _local_repair(db, 1, slot=True, mark='cloud')
        assert {unrelated[key] for key in RECEIPTS} <= _remaining(db, now)
    finally:
        db.close()

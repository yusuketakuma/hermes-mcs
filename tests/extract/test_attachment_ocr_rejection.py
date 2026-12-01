"""Policy exclusion retains failures, requires acquisition proof, and never fabricates OCR text."""
import copy
import json
import hashlib

import pytest

import attachment_ocr as ocr
import attachment_ocr_ack as ack
import attachment_report_reader
import ocr_health
import health_watch
import mcs_queries
import ocr_document_reader
from test_ocr_failure_ack import case as case, originals, request
from test_attachment_ocr_health import CFG, _status, _health
import ocr_failure_ack as operator


def configured():
    cfg = copy.deepcopy(CFG)
    cfg['attachment_ocr']['reject_uncertain'] = True
    return cfg


def bind(case, aid=1, *, reason='output_schema_table_overlap', attempts=3):
    if aid != 1:
        with case.db:
            case.db.execute("INSERT INTO attachments(attachment_id,message_id,state,sha256,bytes,downloaded_at) "
                            "VALUES(?,1,'downloaded',?,32,1)", (aid, 'a' * 64))
    source = ocr._source(case.db, aid)
    doc = {**case.doc, 'attachment_id': aid, 'reason': reason, 'attempts': attempts,
           'input_occurrence': ocr._source_occurrence(case.db, source)}
    meta = {'attachment_id': aid, 'input_occurrence': doc['input_occurrence']}
    if aid == 1:
        with case.db:
            case.db.execute('UPDATE artifacts SET content=?,meta=? WHERE artifact_id=?',
                            (json.dumps(doc), json.dumps(meta), case.artifact))
        return case.artifact
    return case.ledger.artifact_add(ocr.KIND, json.dumps(doc), project_id=1, message_id=1, meta=meta)


def observed(case, cfg):
    case.db.execute('BEGIN')
    try:
        return ack.failure_counts(case.db, cfg=cfg)
    finally:
        case.db.rollback()


@pytest.mark.parametrize("attempts", [1, 2, 3])
def test_explicit_policy_is_readonly_reversible_and_keeps_original_references(case, attempts):
    bind(case, attempts=attempts)
    cfg = configured()
    before, changes = originals(case), case.db.total_changes
    case.db.execute('PRAGMA query_only=ON')
    assert ocr.view(case.db, 1)['state'] == 'failed'
    excluded = ocr.view(case.db, 1, project_id=1, cfg=cfg)
    assert excluded['state'] == 'rejected_by_policy' and excluded['page_count'] == 0
    assert excluded['artifact_id'] == case.artifact and excluded['attachment_id'] == 1
    assert excluded['original_project_url'].endswith('/1')
    assert excluded['clinical_review'] == 'not_proven' and excluded['source_coverage'] == 'unrecovered'
    assert ocr.current(case.db, 1) is None
    core = mcs_queries.attachment_ocr_coverage(case.db, 1, cfg)
    assert core['complete'] and core['excluded'] == core['policy_rejected'] == 1
    docs = ocr_document_reader.read(case.db, 1, cfg=cfg)
    assert docs['coverage']['complete'] and docs['coverage']['policy_rejected'] == 1
    assert docs['documents'] == [] and docs['excluded_documents'] == [excluded]
    cfg['attachment_ocr']['reject_uncertain'] = False
    assert ocr.view(case.db, 1, cfg=cfg)['state'] == 'failed'
    off = mcs_queries.attachment_ocr_coverage(case.db, 1, cfg)
    assert not off['complete'] and off['pending'] == 1 and off['signature'] != core['signature']
    assert originals(case) == before and case.db.total_changes == changes


@pytest.mark.parametrize('field,value', [('attempts', 0), ('attempts', 4), ('attempts', True),
    ('attempts', 3.0), ('reason', 'timeout'), ('reason', 'engine_load_failed'),
    ('reason', 'synthetic_unknown'), ('state', 'unavailable'), ('input_occurrence', None),
    ('input_occurrence', 'b' * 64)])
def test_unproven_or_nonstructural_failure_is_never_excluded(case, field, value):
    bind(case)
    doc = json.loads(case.db.execute('SELECT content FROM artifacts WHERE artifact_id=?',
                                  (case.artifact,)).fetchone()[0])
    doc[field] = value
    with case.db:
        case.db.execute('UPDATE artifacts SET content=? WHERE artifact_id=?', (json.dumps(doc), case.artifact))
    assert ocr.view(case.db, 1, cfg=configured())['state'] != 'rejected_by_policy'


@pytest.mark.parametrize('fault', ['legacy', 'new_acquisition', 'bad_meta', 'corrupt_latest'])
def test_old_or_damaged_failure_cannot_be_rebound_to_current_source(case, fault):
    if fault != 'legacy':
        bind(case)
    with case.db:
        if fault == 'new_acquisition':
            case.db.execute('UPDATE attachments SET downloaded_at=2 WHERE attachment_id=1')
        elif fault == 'bad_meta':
            case.db.execute("UPDATE artifacts SET meta=json_set(meta,'$.input_occurrence',?) WHERE artifact_id=?",
                            ('b' * 64, case.artifact))
        elif fault == 'corrupt_latest':
            case.db.execute("UPDATE artifacts SET content=? WHERE artifact_id=?", ('{bad', case.artifact))
    assert ocr.view(case.db, 1, cfg=configured())['state'] != 'rejected_by_policy'
    assert observed(case, configured())['queue_status'] == 'partial'


def test_ack_and_policy_intersection_does_not_hide_another_timeout(case, monkeypatch):
    bind(case)
    cfg = configured()
    monkeypatch.setattr(ocr, 'load_config', lambda: cfg)
    assert operator.apply(case.root, request(case))['outcome'] == 'applied'
    bind(case, 2, reason='timeout')
    counts = observed(case, cfg)
    assert counts['pending_failed'] == 2 and counts['acknowledged_exhausted'] == 1
    assert counts['policy_rejected_exhausted'] == 1 and counts['policy_rejected_unacknowledged'] == 0
    assert counts['unacknowledged_pending_failed'] == 1
    _status(case.data, **counts)
    assert ocr_health.attachment_ocr_health(str(case.data), cfg, 1000)['reason'] == 'attachment_ocr_processing_failed'


def test_policy_quiet_requires_live_settings_and_current_bounded_proof(case, monkeypatch):
    bind(case)
    cfg = configured()
    live = copy.deepcopy(cfg)
    monkeypatch.setattr(ocr, 'load_config', lambda: live)
    counts = observed(case, cfg)
    _status(case.data, **counts)
    result = ocr_health.attachment_ocr_health(str(case.data), cfg, 1000)
    assert result['reason'] == 'attachment_ocr_policy_excluded' and result['alert_required'] is False
    assert result['source_coverage'] == 'unrecovered' and result['clinical_review'] == 'not_proven'
    live['attachment_ocr']['reject_uncertain'] = False
    stale = ocr_health.attachment_ocr_health(str(case.data), cfg, 1000)
    assert stale['state'] == 'unknown' and stale.get('alert_required') is not False
    live['attachment_ocr']['reject_uncertain'] = True
    with case.db:
        case.db.execute('UPDATE attachments SET downloaded_at=2 WHERE attachment_id=1')
    assert ocr_health.attachment_ocr_health(str(case.data), cfg, 1000)['state'] == 'unknown'


def test_rejected_only_report_pages_advance_both_directions_and_pin_policy(case):
    bind(case)
    bind(case, 2)
    cfg = configured()
    first = attachment_report_reader.read_page(case.db, 1, [1], cfg=cfg, limit=1)
    assert first['sources'] == [] and [d['attachment_id'] for d in first['excluded_documents']] == [1]
    assert first['next_cursor'] and first['next_cursor']['policy_binding'] == ocr.rejection_policy(cfg)
    second = attachment_report_reader.read_page(case.db, 1, [1], cfg=cfg, cursor=first['next_cursor'], limit=1)
    assert [d['attachment_id'] for d in second['excluded_documents']] == [2]
    back = attachment_report_reader.read_page(case.db, 1, [1], cfg=cfg, cursor=second['prev_cursor'], limit=1)
    assert [d['attachment_id'] for d in back['excluded_documents']] == [1]
    cfg['attachment_ocr']['reject_uncertain'] = False
    with pytest.raises(ValueError, match='attachment_report_cursor_invalid'):
        attachment_report_reader.read_page(case.db, 1, [1], cfg=cfg, cursor=first['next_cursor'], limit=1)


@pytest.mark.parametrize('value', [None, 0, 1, 'true'])
def test_policy_setting_requires_an_exact_boolean(value):
    cfg = configured()
    cfg['attachment_ocr']['reject_uncertain'] = value
    assert ocr.config_error(cfg) == 'attachment_ocr_reject_uncertain'
    assert ocr.rejection_policy(cfg) is None


def test_broken_ack_receipt_cannot_be_hidden_by_policy(case, monkeypatch):
    bind(case)
    cfg = configured()
    monkeypatch.setattr(ocr, 'load_config', lambda: cfg)
    assert operator.apply(case.root, request(case))['outcome'] == 'applied'
    with case.db:
        case.db.execute('UPDATE artifacts SET content=? WHERE kind=?', ('{bad', ack.KIND))
    counts = observed(case, cfg)
    assert counts['policy_rejected_exhausted'] == 1 and counts['queue_status'] == 'partial'
    _status(case.data, **counts)
    assert ocr_health.attachment_ocr_health(str(case.data), cfg, 1000).get('alert_required') is not False


def test_partial_cohort_and_new_run_failure_are_never_quieted(case, monkeypatch):
    bind(case)
    cfg = configured()
    monkeypatch.setattr(ocr, 'load_config', lambda: cfg)
    counts = observed(case, cfg)
    _status(case.data, failed=1, **counts)
    assert ocr_health.attachment_ocr_health(str(case.data), cfg, 1000)['reason'] == 'attachment_ocr_processing_failed'
    with case.db:
        case.db.executemany("INSERT INTO attachments(attachment_id,message_id,state,sha256,bytes,downloaded_at) "
                            "VALUES(?,1,'downloaded',?,32,1)", [(aid, 'a' * 64) for aid in range(2, 258)])
    counts = observed(case, cfg)
    assert counts['queue_status'] == 'partial'
    _status(case.data, **counts)
    assert ocr_health.attachment_ocr_health(str(case.data), cfg, 1000).get('alert_required') is not False


def test_policy_only_gap_does_not_alert_but_other_failures_still_do(case, monkeypatch):
    bind(case)
    cfg = configured()
    monkeypatch.setattr(ocr, 'load_config', lambda: cfg)
    _status(case.data, **observed(case, cfg))
    _health(case.root)
    report = health_watch.evaluate(str(case.root), 1000, cfg=cfg)
    assert report['state_reasons'] == ['attachment_ocr_policy_excluded']
    assert report['alert'] is False
    _status(case.data, failed=1, **observed(case, cfg))
    report = health_watch.evaluate(str(case.root), 1001, cfg=cfg)
    assert report['attachment_ocr']['reason'] == 'attachment_ocr_processing_failed'
    assert report['alert'] is True


@pytest.mark.parametrize('attempts', [1, 2])
def test_initial_policy_exclusion_does_not_reclassify_exhaustion_or_grant_ack(case, monkeypatch, attempts):
    bind(case, attempts=attempts)
    cfg = configured()
    monkeypatch.setattr(ocr, 'load_config', lambda: cfg)
    counts = observed(case, cfg)
    assert counts['pending_failed'] == counts['policy_rejected_failed'] == 1
    assert counts['exhausted_failed'] == counts['policy_rejected_exhausted'] == counts['acknowledged_exhausted'] == 0
    assert counts['policy_rejected_unacknowledged'] == counts['unacknowledged_pending_failed'] == 1
    case.db.execute('BEGIN')
    try:
        with pytest.raises(ValueError, match='ocr_ack_target_invalid'):
            ack.build_plan(case.db, [case.artifact])
    finally:
        case.db.rollback()
    _status(case.data, **counts)
    quiet = ocr_health.attachment_ocr_health(str(case.data), cfg, 1000)
    assert quiet['reason'] == 'attachment_ocr_policy_excluded' and quiet['alert_required'] is False
    _status(case.data, failed=1, **counts)
    assert ocr_health.attachment_ocr_health(str(case.data), cfg, 1000)['reason'] == 'attachment_ocr_processing_failed'


def _runnable(case, monkeypatch, cfg, clock):
    """Let run_pending reach a stub runtime for attachment 1 with a fully synthetic original."""
    monkeypatch.setattr(ocr.time, 'time', lambda: clock[0])
    monkeypatch.setattr(ocr, 'load_config', lambda: cfg)
    monkeypatch.setattr(ocr, '_settings_current', lambda settings: settings == cfg['attachment_ocr'])
    monkeypatch.setattr(ocr.writer_lock, 'updater_state', lambda: (False, 1))
    monkeypatch.setattr(ocr.os.path, 'isfile', lambda path: True)
    monkeypatch.setattr(ocr.os, 'access', lambda *args: True)
    import extract_llm
    monkeypatch.setattr(extract_llm, '_context_memory_available', lambda: True)
    blob = b'\x89PNG\r\n\x1a\nfully synthetic image'
    folder = case.data / 'attachments'
    folder.mkdir()
    image = folder / '1'
    image.write_bytes(blob)
    image.chmod(0o600)
    digest = hashlib.sha256(blob).hexdigest()
    with case.db:
        case.db.execute('UPDATE attachments SET sha256=?,bytes=?,local_path=? WHERE attachment_id=1',
                        (digest, len(blob), str(image)))
    case.doc.update(input_sha256=digest, input_bytes=len(blob))


def _stuck(case, clock, *, attempts=3, reason='output_schema_table_overlap'):
    """A recorded failure whose ordinary retry is still days away at the current clock."""
    bind(case, attempts=attempts, reason=reason)
    with case.db:
        case.db.execute("UPDATE artifacts SET created_at=?,content=json_set(content,'$.next_try',?) "
                        'WHERE artifact_id=?', (clock[0] - 1, clock[0] + 10 * ocr.FAILURE_RETRY_S, case.artifact))
    return ocr._latest(case.db, ocr._source(case.db, 1))


def _drain(case, cfg):
    """Give both selection cursors a bounded turn; return the summed counts."""
    total = {}
    for _ in range(3):
        for key, value in ocr.run_pending(case.ledger, cfg).items():
            if type(value) is int:
                total[key] = total.get(key, 0) + value
    return total


def _complete_runtime(calls, text='完全合成の回復済み資料。'):
    def runtime(*args):
        calls.append(1)
        return [{'page': 1, 'engine': 'yomitoku', 'text': text, 'text_hash': ocr._hash(text)}]
    return runtime


@pytest.mark.parametrize('attempts,acknowledged,policy', [
    (1, False, True), (2, False, False), (3, False, True), (3, True, True), (3, True, False)])
def test_recorded_overlap_failure_is_rerun_once_whatever_its_schedule_policy_or_ack(
        case, monkeypatch, attempts, acknowledged, policy):
    cfg = configured()
    cfg['attachment_ocr']['reject_uncertain'] = policy
    clock = [10 ** 9]
    _runnable(case, monkeypatch, cfg, clock)
    prior = _stuck(case, clock, attempts=attempts)
    if acknowledged:
        assert operator.apply(case.root, request(case))['outcome'] == 'applied'
    # Until the re-run the old record keeps its existing presentation.
    assert ocr.view(case.db, 1, cfg=cfg)['state'] == ('rejected_by_policy' if policy else 'failed')
    # The original stays retained for the re-run, even while policy excludes it.
    assert ocr.awaiting_result(case.db, 1)
    assert ocr._due(prior, ocr._source(case.db, 1))
    before = originals(case)
    calls = []
    monkeypatch.setattr(ocr, '_runtime', _complete_runtime(calls))
    assert _drain(case, cfg)['complete'] == 1 and len(calls) == 1
    assert originals(case)[:-1] == before
    assert ocr.view(case.db, 1, cfg=cfg)['state'] == 'complete'
    assert not ocr.awaiting_result(case.db, 1)
    # The new record is complete: nothing repeats, now or after the daily window.
    clock[0] += 3 * ocr.FAILURE_RETRY_S
    assert _drain(case, cfg).get('complete', 0) == 0 and len(calls) == 1


@pytest.mark.parametrize('attempts,expected_attempts,wait', [
    (1, 2, 3600), (3, 3, ocr.FAILURE_RETRY_S)])
def test_rerun_that_fails_otherwise_keeps_bounded_attempts_and_ordinary_retry(
        case, monkeypatch, attempts, expected_attempts, wait):
    cfg = configured()
    clock = [10 ** 9]
    _runnable(case, monkeypatch, cfg, clock)
    _stuck(case, clock, attempts=attempts)
    calls = []

    def fail(*args):
        calls.append(clock[0])
        raise ValueError('engine_inference_failed')
    monkeypatch.setattr(ocr, '_runtime', fail)
    assert _drain(case, cfg)['failed'] == 1 and len(calls) == 1
    latest = ocr._latest(case.db, ocr._source(case.db, 1))
    assert latest['reason'] == 'engine_inference_failed' and latest['attempts'] == expected_attempts
    assert latest['next_try'] == clock[0] + wait
    # Not a policy target any more: ordinary pending failure, ordinary timing.
    assert ocr.view(case.db, 1, cfg=cfg)['state'] == 'failed'
    clock[0] += wait - 1
    assert _drain(case, cfg).get('failed', 0) == 0 and len(calls) == 1
    clock[0] += 1
    assert _drain(case, cfg)['failed'] == 1 and len(calls) == 2
    assert ocr._latest(case.db, ocr._source(case.db, 1))['attempts'] == min(expected_attempts + 1, 3)


def test_rerun_of_an_overlapping_table_only_page_is_empty_with_the_table_counted(case, monkeypatch):
    cfg = configured()
    clock = [10 ** 9]
    _runnable(case, monkeypatch, cfg, clock)
    _stuck(case, clock)
    overlapping = {'cells': [{'row': 0, 'col': 0, 'col_span': 2, 'contents': '合成A'},
                             {'row': 0, 'col': 1, 'contents': '合成B'}]}
    raw = json.dumps({'engine_version': ocr.ENGINE_VERSION, 'pages': [
        {'page': 1, 'engine': 'yomitoku', 'document': {'paragraphs': [], 'tables': [overlapping]}}]})
    monkeypatch.setattr(ocr, '_runtime', lambda *args: ocr._parse_output(raw))
    assert _drain(case, cfg)['empty'] == 1
    document = ocr.current(case.db, 1)
    assert document['state'] == 'empty' and document['pages'][0]['text'] == ''
    assert document['pages'][0]['tables_unrecovered'] == 1
    view = ocr.view(case.db, 1, cfg=cfg)
    assert view['state'] == 'empty' and view['tables_unrecovered'] == 1
    coverage = mcs_queries.attachment_ocr_coverage(case.db, 1, cfg)
    # The patient-context coverage is part of the scan contract: it stays unchanged here.
    assert 'tables_unrecovered' not in coverage and coverage['ocr_complete'] == 1
    assert ocr_document_reader.read(case.db, 1, cfg=cfg)['coverage']['tables_unrecovered'] == 1
    assert attachment_report_reader.read_page(case.db, 1, [1], cfg=cfg)['tables_unrecovered'] == 1
    # The empty document is not shown as having nothing in it: the unread table is counted.
    import notify_views
    report = notify_views.attachment_report_view(case.db, 1, [1], cfg=cfg)
    assert report['items'] == []
    assert any('読み取れなかった表 1件' in note for note in report['notes'])
    assert '合成A' not in json.dumps(document, ensure_ascii=False)


@pytest.mark.parametrize('reason', ['timeout', 'engine_load_failed', 'output_schema', 'local_processing_failed'])
@pytest.mark.parametrize('attempts', [1, 3])
def test_other_failures_keep_ordinary_retry_timing(case, monkeypatch, reason, attempts):
    cfg = configured()
    clock = [10 ** 9]
    _runnable(case, monkeypatch, cfg, clock)
    prior = _stuck(case, clock, attempts=attempts, reason=reason)
    source = ocr._source(case.db, 1)
    assert not ocr._due(prior, source)
    clock[0] = prior['next_try']
    assert ocr._due(prior, source)
    calls = []
    monkeypatch.setattr(ocr, '_runtime', _complete_runtime(calls))
    clock[0] = prior['next_try'] - 1
    assert _drain(case, cfg).get('complete', 0) == 0 and calls == []


@pytest.mark.parametrize('reason,state', [('output_schema_table_overlap', 'original_pruned'),
                                          ('timeout', 'unavailable')])
def test_pruned_original_with_overlap_failure_is_settled_not_pending(case, monkeypatch, reason, state):
    bind(case, reason=reason)
    cfg = configured()
    monkeypatch.setattr(ocr, 'load_config', lambda: cfg)
    monkeypatch.setattr(ocr.writer_lock, 'updater_state', lambda: (False, 1))
    monkeypatch.setattr(ocr.os.path, 'isfile', lambda path: True)
    monkeypatch.setattr(ocr.os, 'access', lambda *a: True)
    monkeypatch.setattr(ocr, '_runtime', lambda *a: pytest.fail('a pruned original ran OCR'))
    with case.db:
        case.db.execute("UPDATE attachments SET state='pruned' WHERE attachment_id=1")
    before = originals(case)
    view = ocr.view(case.db, 1, cfg=cfg)
    assert view == {'state': state, 'page_count': 0, 'original_available': False}
    assert not ocr.awaiting_result(case.db, 1)
    coverage = mcs_queries.attachment_ocr_coverage(case.db, 1, cfg)
    docs = ocr_document_reader.read(case.db, 1, cfg=cfg)['coverage']
    if state == 'original_pruned':
        # Settled as not obtained (no run can replace it), never as reviewed or pending.
        assert coverage['complete'] and coverage['excluded'] == coverage['original_pruned'] == 1
        assert docs['complete'] and docs['original_pruned'] == 1 and docs['pending'] == 0
    else:
        assert not coverage['complete'] and coverage['pending'] == 1
    for _ in range(3):
        result = ocr.run_pending(case.ledger, cfg)
        assert result['failed'] == result['complete'] == 0 and result['pending_failed'] == 0
    assert originals(case) == before


def test_competing_newer_failure_is_rechecked_before_settle(case, monkeypatch):
    cfg = configured()
    clock = [10 ** 9]
    monkeypatch.setattr(ocr.time, 'time', lambda: clock[0])
    monkeypatch.setattr(ocr, 'load_config', lambda: cfg)
    monkeypatch.setattr(ocr.writer_lock, 'updater_state', lambda: (False, 1))
    prior = _stuck(case, clock)
    source = ocr._source(case.db, 1)
    assert ocr._due(prior, source)
    # A competing writer records an ordinary exhausted failure while this run's OCR is in flight.
    newer = {**case.doc, 'reason': 'timeout', 'attempts': 3, 'next_try': clock[0] + ocr.FAILURE_RETRY_S,
             'input_occurrence': ocr._source_occurrence(case.db, source)}
    case.ledger.artifact_add(ocr.KIND, json.dumps(newer), project_id=1, message_id=1,
                             meta={'attachment_id': 1, 'input_occurrence': newer['input_occurrence']})
    before = originals(case)
    proposed = {**prior, 'attempts': 3, 'input_occurrence': newer['input_occurrence']}
    assert not ocr._settle(case.ledger, source, proposed, case.data, (False, 1), cfg['attachment_ocr'])
    assert originals(case) == before

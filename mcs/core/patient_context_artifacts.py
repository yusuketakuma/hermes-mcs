"""Read and verify sealed patient-context artifacts on the borrowed connection."""
from contextlib import closing
import hashlib
import json
import math
import time

from clinical_chunking import PLAN_VERSION
import patient_context_plan as context_plan
import original_source_keys
import patient_context_scan as context_scan
import re

from cloud_policy import reservation_evidence_batch

from inference_version import CURRENT_VERSION, VERSION_KEY, current_meta_pred, is_current, read_version
from mcs_util import loads_dict, payload_hash, strict_json, valid_hash

SCAN_KIND = 'patient_context_scan_v1'
ORIGINAL_KIND = 'patient_context_scan_chunk_v1'
REPAIR_KIND = 'patient_context_source_quality_repair_v1'
CANDIDATE_KIND = 'patient_context_source_quality_repair_candidate_v1'
CHUNK = ORIGINAL_KIND
QUALITY = "patient_context_summary_quality_v1"
QUALITY_FAIL = "patient_context_summary_quality_fail_v1"
QUALITY_PASS = "patient_context_summary_quality_pass_v1"
QUALITY_RETRY = "patient_context_summary_quality_retry_v1"
QUALITY_SKIP = "patient_context_summary_quality_skipped_v1"
_INTERNAL_PROOF = "__mcs_internal_proof_v1"
_digest = context_plan.source_digest


def _invalid():
    return ValueError('patient_context_artifact_invalid')


def _key(pid, source_key):
    if type(pid) is not int or not 0 < pid < 2**63:
        raise _invalid()
    if type(source_key) is int and 0 < source_key < 2**63:
        return source_key
    if original_source_keys.valid(source_key):
        return source_key
    raise _invalid()


def decode_document(raw, *, metadata=False):
    if not isinstance(raw, str) or metadata and len(raw) > 32768:
        raise _invalid()
    try:
        value = strict_json(raw)
    except (TypeError, ValueError, UnicodeError, RecursionError, OverflowError):
        raise _invalid() from None
    if not isinstance(value, dict):
        raise _invalid()
    return value


def _occurrence(pid, value, source_binding):
    if (not isinstance(value, dict) or set(value) != {'source_binding', 'first_seen', 'scope'}
            or value['source_binding'] != source_binding or not valid_hash(source_binding)
            or value['first_seen'] is not None and type(value['first_seen']) not in (int, float)
            or not isinstance(value['scope'], dict)
            or set(value['scope']) != {'project_id', 'project_type', 'karte_id', 'is_archived'}):
        raise _invalid()
    scope = value['scope']
    if (type(scope['project_id']) is not int or scope['project_id'] != pid
            or scope['project_type'] is not None and not isinstance(scope['project_type'], str)
            or scope['karte_id'] is not None and (type(scope['karte_id']) is not int or not 0 < scope['karte_id'] < 2**63)
            or scope['is_archived'] is not None and (type(scope['is_archived']) is not int or scope['is_archived'] not in (0, 1))):
        raise _invalid()
    return value


def _rows(db, query, params):
    with closing(db.execute(query, params)) as cursor:
        names = [item[0] for item in cursor.description]
        return [dict(zip(names, row)) for row in cursor]


def _fence(db):
    return db.execute('PRAGMA data_version').fetchone()[0], db.total_changes


def _unchanged(db, before):
    if _fence(db) != before:
        raise ValueError('patient_context_artifact_changed')


def _check_metadata(db, kind, pid, *, repair=False):
    repair_check = (" OR json_type(meta,'$.repair_input_key') IS NOT 'text' "
                    "OR length(json_extract(meta,'$.repair_input_key'))!=64 "
                    "OR json_extract(meta,'$.repair_input_key') GLOB '*[^0-9a-f]*'") if repair else ''
    if db.execute("SELECT 1 FROM artifacts INDEXED BY idx_artifacts_lookup WHERE kind=? AND project_id=? AND CASE "
                  "WHEN typeof(meta)!='text' OR length(meta)>32768 OR NOT json_valid(meta) THEN 1 "
                  "WHEN json_type(meta)!='object' THEN 1 "
                  "WHEN EXISTS (SELECT 1 FROM json_tree(meta) WHERE key IS NOT NULL "
                  "GROUP BY parent,key HAVING COUNT(*)>1) THEN 1 "
                  "WHEN EXISTS (SELECT 1 FROM json_tree(meta) WHERE type='real' AND abs(value)>1.7976931348623157e308) THEN 1 "
                  'ELSE 0' + repair_check + ' END LIMIT 1', (kind, pid)).fetchone():
        raise _invalid()


def selected_scan(db, pid, source_key):
    """Return the newest current live SCAN for one physical source, rejecting malformed metadata."""
    source_key = _key(pid, source_key)
    before = _fence(db)
    _check_metadata(db, SCAN_KIND, pid)
    selected = None
    with closing(db.execute("SELECT artifact_id,message_id,meta FROM artifacts INDEXED BY idx_artifacts_lookup WHERE kind=? AND project_id=? "
            "AND CASE WHEN json_valid(meta) THEN COALESCE(json_extract(meta,'$.source_key'),message_id)=? END "
            'ORDER BY artifact_id DESC', (SCAN_KIND, pid, source_key))) as rows:
        for artifact_id, message_id, raw in rows:
            meta = decode_document(raw, metadata=True)
            if read_version(meta) is None:
                raise _invalid()
            if not is_current(meta) or meta.get('invalidated') not in (None, False, 0):
                continue
            if 'source_key' in meta and (type(meta['source_key']) is not type(source_key) or meta['source_key'] != source_key):
                raise _invalid()
            if message_id not in ((source_key,) if type(source_key) is int else (None, 0)):
                raise _invalid()
            selected = _rows(db, 'SELECT * FROM artifacts WHERE artifact_id=?', (artifact_id,))[0]
            break
    _unchanged(db, before)
    return selected


def candidate_rows(db, pid, source_key, candidate_ref, *, source_sig=None, source_binding=None,
                   source_occurrence=None, binding=None, body_size=None):
    """Return exact sealed stage rows, including empty split slots, after complete storage-membership checks."""
    source_key = _key(pid, source_key)
    if (not isinstance(candidate_ref, dict) or set(candidate_ref) != {
            'repair_artifact_id', 'repair_input_key', 'candidate_key', 'chunks_sig'}
            or type(candidate_ref['repair_artifact_id']) is not int or not 0 < candidate_ref['repair_artifact_id'] < 2**63
            or any(not valid_hash(candidate_ref[key]) for key in ('repair_input_key', 'candidate_key', 'chunks_sig'))
            or source_sig is not None and not valid_hash(source_sig)
            or source_binding is not None and not valid_hash(source_binding)
            or binding is not None and not isinstance(binding, dict)):
        raise _invalid()
    before = _fence(db)
    if body_size is None and type(source_key) is int:
        row = db.execute('SELECT length(body_text) FROM messages WHERE project_id=? AND message_id=?', (pid, source_key)).fetchone()
        body_size = row[0] if row else None
    if type(body_size) is not int or body_size <= 0:
        raise _invalid()
    _check_metadata(db, REPAIR_KIND, pid, repair=True)
    headers = _rows(db, "SELECT * FROM artifacts INDEXED BY idx_artifacts_lookup WHERE kind=? AND project_id=? AND json_extract(meta,'$.repair_input_key')=? "
                    'ORDER BY artifact_id LIMIT 2', (REPAIR_KIND, pid, candidate_ref['repair_input_key']))
    if len(headers) != 1 or headers[0]['artifact_id'] != candidate_ref['repair_artifact_id']:
        raise _invalid()
    header = headers[0]
    origin, seal = decode_document(header['meta'], metadata=True), decode_document(header['content'], metadata=True)
    if (not is_current(origin) or origin.get('invalidated') not in (None, False, 0)
            or type(origin.get('source_occurrence_version')) is not int or origin['source_occurrence_version'] != 1
            or type(origin.get('source_key')) is not type(source_key) or origin.get('source_key') != source_key
            or not valid_hash(origin.get('source_sig'))
            or not valid_hash(origin.get('source_binding'))
            or not isinstance(origin.get('contract'), dict)
            or source_sig is not None and origin['source_sig'] != source_sig
            or source_binding is not None and origin['source_binding'] != source_binding
            or binding is not None and quality_binding(origin) != binding
            or seal.get('phase') != 'ready' or any(seal.get(key) != candidate_ref[key] for key in ('candidate_key', 'chunks_sig'))):
        raise _invalid()
    saved_occurrence = _occurrence(pid, origin.get('source_occurrence'), origin['source_binding'])
    if source_occurrence is not None:
        _occurrence(pid, source_occurrence, origin['source_binding'])
    if (type(origin.get('body_length')) is not int or origin['body_length'] != body_size
            or source_occurrence is not None and payload_hash(saved_occurrence) != payload_hash(source_occurrence)):
        raise _invalid()
    rows = staged_rows(db, pid, source_key, candidate_ref['repair_input_key'],
        source_sig=origin['source_sig'], binding=quality_binding(origin), source_binding=origin['source_binding'],
        source_occurrence=saved_occurrence, body_size=body_size, repair_provider=origin.get('repair_provider'),
        repair_backend=repair_backend(origin))
    if (origin.get('model') != (origin.get('provider') or {}).get('model')
            or payload_hash([[row['artifact_id'], row['content'], row['meta']] for row in rows]) != candidate_ref['chunks_sig']):
        raise _invalid()
    _unchanged(db, before)
    return rows


def staged_rows(db, pid, source_key, repair_input_key, *, source_sig, binding, source_binding,
                source_occurrence=None, body_size, require_complete=True, repair_provider=None,
                repair_backend=None):
    """Validate stored unit parts and origin; incomplete ranges are allowed only for explicit staging reads.

    ``repair_backend`` is the header's (``repair_backend(header meta)``): every part must carry
    the same mark. A local part holds no reservation or answer evidence and names its own model."""
    source_key = _key(pid, source_key)
    if (not valid_hash(repair_input_key) or not valid_hash(source_sig) or not valid_hash(source_binding)
            or not isinstance(binding, dict) or not isinstance(binding.get('contract'), dict)
            or type(body_size) is not int or body_size <= 0 or type(require_complete) is not bool
            or repair_backend not in (None, LOCAL_REPAIR)
            or repair_backend is not None and repair_provider is not None):
        raise _invalid()
    local = repair_backend == LOCAL_REPAIR
    before = _fence(db)
    contract, provider = binding['contract'], binding.get('provider')
    if provider is not None and not isinstance(provider, dict):
        raise _invalid()
    model = provider.get('model') if provider is not None else None
    if repair_provider is not None:
        import cloud_inference
        if not cloud_inference.is_supported_cloud_contract(repair_provider):
            raise _invalid()
    repair_model = repair_provider.get('model') if repair_provider is not None else model
    expected = {'repair_input_key': repair_input_key, 'source_key': source_key, 'source_sig': source_sig,
                'source_binding': source_binding, 'contract': contract, 'provider': provider, 'model': model,
                'body_length': body_size}
    if repair_provider is not None:
        expected['repair_provider'] = repair_provider
    if local:
        expected['repair_backend'] = LOCAL_REPAIR
    if source_occurrence is not None:
        expected['source_occurrence'] = _occurrence(pid, source_occurrence, source_binding)
    _check_metadata(db, CANDIDATE_KIND, pid, repair=True)
    rows = _rows(db, "SELECT * FROM artifacts WHERE kind=? AND project_id=? AND json_extract(meta,'$.repair_input_key')=? "
                 'ORDER BY artifact_id', (CANDIDATE_KIND, pid, repair_input_key))
    if not local:
        receipt_ids = [decode_document(row['meta'], metadata=True).get('reservation_artifact_id') for row in rows]
        evidence_by_id = reservation_evidence_batch(db, receipt_ids)
    units, spans = {}, []
    for row in rows:
        meta, doc = decode_document(row['meta'], metadata=True), decode_document(row['content'])
        if ('repair_response' in doc
                or doc.get('part') != 0 and '__mcs_internal_proof_v1' in doc):
            raise _invalid()
        saved_occurrence = _occurrence(pid, meta.get('source_occurrence'), source_binding)
        if 'source_occurrence' not in expected:
            expected['source_occurrence'] = saved_occurrence
        if (row['project_id'] != pid or row['message_id'] != (source_key if type(source_key) is int else None)
                or not is_current(meta) or meta.get('invalidated') not in (None, False, 0)
                or type(meta.get('source_occurrence_version')) is not int or meta['source_occurrence_version'] != 1
                or any(payload_hash(meta.get(key)) != payload_hash(value) for key, value in expected.items())
                or not valid_hash(meta.get('unit_key'))
                or repair_provider is None and 'repair_provider' in meta
                or doc.get('phase') not in ('complete', 'split')
                or (_local_slot_invalid(row, meta, doc) if local else
                    row['model'] != repair_model or 'repair_backend' in meta
                    or type(meta.get('reservation_artifact_id')) is not int or not 0 < meta['reservation_artifact_id'] < 2**63
                    or not isinstance(meta.get('reservation_id'), str) or re.fullmatch('[0-9a-f]{32}', meta['reservation_id']) is None
                    or not valid_hash(meta.get('request_fp')) or not valid_hash(doc.get('receipt_sig')))):
            raise _invalid()
        span, part, parts, facts = (doc.get(key) for key in ('chunk_span', 'part', 'parts', 'facts'))
        if (not isinstance(span, list) or len(span) != 2 or any(type(n) is not int for n in span)
                or not 0 <= span[0] < span[1] <= body_size or type(part) is not int or type(parts) is not int
                or not 0 <= part < parts <= body_size or not isinstance(facts, list)
                or doc['phase'] == 'split' and (part != 0 or parts != 1 or facts)):
            raise _invalid()
        if local:
            # A local unit is bound by its plan and its model; nothing was reserved or paid.
            binding = (doc['phase'], span, parts, row['model'])
        else:
            binding = (doc['phase'], span, parts, meta['reservation_artifact_id'], meta['reservation_id'], meta['request_fp'], doc['receipt_sig'])
        unit = units.get(meta['unit_key'])
        if unit is None and not local:
            evidence = evidence_by_id[meta['reservation_artifact_id']]
            reservation = evidence['reservation']
            if (reservation['reservation_id'] != meta['reservation_id'] or reservation['request_fp'] != meta['request_fp']
                    or reservation['route'] != 'patient_context' or reservation['project_id'] != pid
                    or reservation['message_id'] != (source_key if type(source_key) is int else None)
                    or reservation['unit_key'] != meta['unit_key'] or reservation['model'] != repair_model
                    or reservation.get('owner') != {'repair_input_key': repair_input_key, 'unit_key': meta['unit_key']}
                    or evidence['witness'] != doc['receipt_sig']):
                raise _invalid()
            if repair_provider is None and provider is not None:
                import cloud_inference
                if reservation.get('profile') is not None:
                    raise _invalid()
                effort = reservation.get('effort')
                if 'effort' not in reservation:
                    import provider_registry
                    effort = provider_registry.original_effort(provider.get('backend'))
                try:
                    actual = cloud_inference.cloud_provider_contract(selection={'provider':provider.get('backend'),
                        'model':reservation['model'], 'effort':effort})
                except (cloud_inference.CloudFallback, KeyError, TypeError):
                    raise _invalid() from None
                if actual != provider:
                    raise _invalid()
        if unit is None:
            unit = units[meta['unit_key']] = {'binding': binding, 'seen': set()}
        if unit['binding'] != binding or part in unit['seen']:
            raise _invalid()
        unit['seen'].add(part)
        if doc['phase'] == 'complete' and part == 0:
            spans.append(span)
    if any(len(unit['seen']) != unit['binding'][2] for unit in units.values()):
        raise _invalid()
    stop = 0
    for start, end in sorted(spans):
        if require_complete and start > stop:
            raise _invalid()
        stop = max(stop, end)
    if require_complete and stop != body_size:
        raise _invalid()
    if repair_provider is not None:
        headers = _rows(db, "SELECT meta FROM artifacts WHERE kind=? AND project_id=? "
                        "AND json_extract(meta,'$.repair_input_key')=? LIMIT 2", (REPAIR_KIND, pid, repair_input_key))
        if len(headers) != 1:
            raise _invalid()
        verify_source_repair_rows(db, pid, source_key, decode_document(headers[0]['meta'], metadata=True), rows)
    _unchanged(db, before)
    return rows


def _repair_trace(db, pid, source_key, source_binding, source_sig, source_occurrence):
    for kind in (REPAIR_KIND, CANDIDATE_KIND):
        _check_metadata(db, kind, pid, repair=True)
        with closing(db.execute("SELECT meta FROM artifacts WHERE kind=? AND project_id=? "
                "AND json_extract(meta,'$.source_key')=? ORDER BY artifact_id", (kind, pid, source_key))) as rows:
            for (raw,) in rows:
                meta = decode_document(raw, metadata=True)
                if not valid_hash(meta.get('source_binding')) or not valid_hash(meta.get('source_sig')):
                    raise _invalid()
                if type(meta.get('source_occurrence_version')) is not int or meta['source_occurrence_version'] != 1:
                    raise _invalid()
                if (is_current(meta) and meta.get('invalidated') in (None, False, 0)
                        and (source_binding is None or meta['source_binding'] == source_binding)
                        and (source_sig is None or meta['source_sig'] == source_sig)
                        and (source_occurrence is None or payload_hash(
                            _occurrence(pid, meta.get('source_occurrence'), meta['source_binding'])) == payload_hash(source_occurrence))):
                    return True
    return False


def other_repair_spent(db, pid, source_key, repair_input_key, *, source_sig, source_occurrence, body_size):
    """Keep a raw occurrence's spent repair when its model contract changes."""
    source_key = _key(pid, source_key)
    if (not valid_hash(repair_input_key) or not valid_hash(source_sig)
            or not isinstance(source_occurrence, dict) or type(body_size) is not int or body_size <= 0):
        raise _invalid()
    occurrence = _occurrence(pid, source_occurrence, source_occurrence.get('source_binding'))
    for kind in (REPAIR_KIND, CANDIDATE_KIND):
        _check_metadata(db, kind, pid, repair=True)
        with closing(db.execute("SELECT meta FROM artifacts WHERE kind=? AND project_id=? ORDER BY artifact_id",
                                (kind, pid))) as rows:
            for (raw,) in rows:
                meta = decode_document(raw, metadata=True)
                saved_key = _key(pid, meta.get('source_key'))
                if type(saved_key) is not type(source_key) or saved_key != source_key:
                    continue
                if meta.get('repair_input_key') == repair_input_key:
                    continue
                if (not valid_hash(meta.get('source_sig')) or not valid_hash(meta.get('source_binding'))
                        or type(meta.get('source_occurrence_version')) is not int
                        or meta['source_occurrence_version'] != 1
                        or type(meta.get('body_length')) is not int or meta['body_length'] <= 0):
                    raise _invalid()
                previous = _occurrence(pid, meta.get('source_occurrence'), meta['source_binding'])
                if (meta['source_sig'] == source_sig and meta['body_length'] == body_size
                        and payload_hash(previous) == payload_hash(occurrence)):
                    return True
    return False


def original_rows(db, pid, source_key, scan_meta, scan_content, *, artifact_ids=None, body_size=None,
                  source_occurrence=None, current_only=False):
    """Read only original chunks belonging to one checkpoint occurrence, with complete new-format unit proofs."""
    source_key = _key(pid, source_key)
    if not isinstance(scan_meta, dict) or not isinstance(scan_content, dict):
        raise _invalid()
    if source_occurrence is not None:
        _occurrence(pid, source_occurrence, source_occurrence.get('source_binding') if isinstance(source_occurrence, dict) else None)
    before = _fence(db)
    marked = 'source_occurrence_version' in scan_content or 'source_occurrence' in scan_content
    if marked:
        if type(scan_content.get('source_occurrence_version')) is not int or scan_content['source_occurrence_version'] != 1:
            raise _invalid()
        occurrence = _occurrence(pid, scan_content.get('source_occurrence'),
                                 (scan_content.get('source_occurrence') or {}).get('source_binding')
                                 if isinstance(scan_content.get('source_occurrence'), dict) else None)
        if (source_occurrence is not None and payload_hash(source_occurrence) != payload_hash(occurrence)
                or 'complete' in scan_content and type(scan_content['complete']) is not bool
                or not valid_hash(scan_meta.get('source_sig')) or not isinstance(scan_meta.get('contract'), dict)):
            raise _invalid()
    else:
        occurrence = None
    if type(source_key) is int:
        condition = ("(project_id=? OR project_id IS NULL) AND (message_id=? OR (project_id=? "
                     "AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.source_key')=? END))")
        params = (pid, source_key, pid, source_key)
    else:
        condition = "project_id=? AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.source_key')=? END"
        params = (pid, source_key)
    if current_only:
        condition = "project_id=? AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.source_key')=? END AND " + current_meta_pred("meta", target=CURRENT_VERSION)
        params = (pid, source_key)
    ids = []
    with closing(db.execute('SELECT artifact_id,project_id,message_id,meta FROM artifacts INDEXED BY idx_artifacts_lookup WHERE kind=? AND '
                            + condition + ' ORDER BY artifact_id', (ORIGINAL_KIND, *params))) as cursor:
        for artifact_id, project_id, message_id, raw in cursor:
            meta = loads_dict(raw)
            if meta is None:
                raise _invalid()
            new = 'source_occurrence_version' in meta or 'source_occurrence' in meta
            if new:
                meta = decode_document(raw, metadata=True)
                if type(meta.get('source_occurrence_version')) is not int or meta['source_occurrence_version'] != 1:
                    raise _invalid()
                member_occurrence = _occurrence(pid, meta.get('source_occurrence'), meta.get('source_binding'))
                if not is_current(meta) or meta.get('invalidated') not in (None, False, 0):
                    continue
                if not marked:
                    if source_occurrence is None or payload_hash(member_occurrence) == payload_hash(source_occurrence):
                        raise _invalid()
                    continue
                if (payload_hash(member_occurrence) != payload_hash(occurrence)
                        or meta.get('source_sig') != scan_meta['source_sig']
                        or payload_hash(backend_binding(meta)) != payload_hash(backend_binding(scan_meta))):
                    continue
                if (project_id != pid or message_id != (source_key if type(source_key) is int else 0)
                        and not (type(source_key) is str and message_id is None)
                        or type(meta.get('source_key')) is not type(source_key) or meta['source_key'] != source_key):
                    raise _invalid()
            elif marked:
                continue
            ids.append(artifact_id)
    selected = None if artifact_ids is None else set(artifact_ids)
    if selected is not None and any(type(artifact_id) is not int or not 0 < artifact_id < 2**63 for artifact_id in selected):
        raise _invalid()
    if not marked and selected is not None:
        ids = [artifact_id for artifact_id in ids if artifact_id in selected]
    import json
    rows = _rows(db, 'SELECT * FROM artifacts WHERE artifact_id IN (SELECT value FROM json_each(?)) ORDER BY artifact_id',
                 (json.dumps(ids),))
    if marked:
        if body_size is None and type(source_key) is int:
            found = db.execute('SELECT length(body_text) FROM messages WHERE project_id=? AND message_id=?', (pid, source_key)).fetchone()
            body_size = found[0] if found else None
        if type(body_size) is not int or body_size <= 0:
            raise _invalid()
        units, spans = {}, []
        for row in rows:
            meta, doc = decode_document(row['meta'], metadata=True), decode_document(row['content'])
            span, part, count, facts = (doc.get(key) for key in ('chunk_span', 'part', 'parts', 'facts'))
            if (not valid_hash(meta.get('unit_key')) or not valid_hash(meta.get('chunk_key'))
                    or not isinstance(span, list) or len(span) != 2 or any(type(n) is not int for n in span)
                    or not 0 <= span[0] < span[1] <= body_size or type(part) is not int or type(count) is not int
                    or not 0 <= part < count <= body_size or not isinstance(facts, list)):
                raise _invalid()
            unit = units.setdefault(meta['unit_key'], {'span': span, 'count': count, 'seen': set()})
            if unit['span'] != span or unit['count'] != count or part in unit['seen']:
                raise _invalid()
            unit['seen'].add(part)
            if part == 0:
                spans.append(span)
        if any(len(unit['seen']) != unit['count'] for unit in units.values()):
            raise _invalid()
        stop = 0
        for start, end in sorted(spans):
            if scan_content.get('complete') is True and start > stop:
                raise _invalid()
            stop = max(stop, end)
        if scan_content.get('complete') is True and stop != body_size:
            raise _invalid()
        if selected is not None:
            rows = [row for row in rows if row['artifact_id'] in selected]
    _unchanged(db, before)
    return rows


def selected_rows(db, pid, source_key, *, artifact_ids=None, source_binding=None,
                  source_occurrence=None, body_size=None):
    """Select the accepted candidate or original chunks; an invalid accepted reference never falls back."""
    source_key = _key(pid, source_key)
    if source_occurrence is not None:
        _occurrence(pid, source_occurrence, source_occurrence.get('source_binding') if isinstance(source_occurrence, dict) else None)
        if source_binding is not None and source_occurrence['source_binding'] != source_binding:
            raise _invalid()
    before = _fence(db)
    selected = None if artifact_ids is None else set(artifact_ids)
    if selected is not None and any(type(artifact_id) is not int or not 0 < artifact_id < 2**63 for artifact_id in selected):
        raise _invalid()
    scan = selected_scan(db, pid, source_key)
    if scan is not None and decode_document(scan['content']).get('accepted_candidate_ref') is not None:
        meta, doc = decode_document(scan['meta'], metadata=True), decode_document(scan['content'])
        if not valid_hash(meta.get('source_sig')) or not isinstance(meta.get('contract'), dict):
            raise _invalid()
        if type(meta.get('source_key')) is not type(source_key) or meta['source_key'] != source_key:
            raise _invalid()
        occurrence = doc.get('source_occurrence')
        if (type(doc.get('source_occurrence_version')) is not int or doc['source_occurrence_version'] != 1
                or occurrence is None or not isinstance(occurrence, dict)):
            raise _invalid()
        _occurrence(pid, occurrence, occurrence.get('source_binding'))
        rows = candidate_rows(db, pid, source_key, doc['accepted_candidate_ref'], source_sig=meta.get('source_sig'),
                              source_binding=occurrence['source_binding'], source_occurrence=occurrence,
                              binding=quality_binding(meta), body_size=body_size)
        if (source_binding is not None and occurrence['source_binding'] != source_binding
                or source_occurrence is not None and payload_hash(occurrence) != payload_hash(source_occurrence)):
            raise _invalid()
        rows = rows if selected is None else [row for row in rows if row['artifact_id'] in selected]
    else:
        source_sig = decode_document(scan['meta'], metadata=True).get('source_sig') if scan is not None else None
        if _repair_trace(db, pid, source_key, source_binding, source_sig if valid_hash(source_sig) else None, source_occurrence):
            raise _invalid()
        rows = original_rows(db, pid, source_key, decode_document(scan['meta'], metadata=True) if scan is not None else {},
                             decode_document(scan['content']) if scan is not None else {}, artifact_ids=selected,
                             body_size=body_size, source_occurrence=source_occurrence)
    _unchanged(db, before)
    return rows


def original_quality_rows(db, pid, source_key, scan, source_sig, binding, occurrence, body_size):
    """Select a complete original scan proof; malformed membership is never silently accepted."""
    from patient_context_plan import MAX_SOURCE_FACTS, ranges_complete, source_digest
    if (not db.in_transaction or not isinstance(scan, dict) or not valid_hash(source_sig)
            or not isinstance(binding, dict) or not isinstance(binding.get('contract'), dict)
            or type(body_size) is not int or body_size <= 0):
        raise _invalid()
    meta = decode_document(scan['meta'], metadata=True)
    content = decode_document(scan['content'])
    rows = original_rows(db, pid, source_key, meta, content, body_size=body_size,
                         source_occurrence=occurrence, current_only=True)
    proofs, units, selected = [], {}, []
    header = backend_binding(meta)
    for row in rows:
        origin, doc = decode_document(row['meta'], metadata=True), decode_document(row['content'])
        if (provenance(origin) is None or quality_binding(origin) != binding
                or origin.get('invalidated') not in (None,False,0) or origin.get('source_key') != source_key
                or origin.get('source_sig') != source_sig
                or backend_binding(origin) != header):
            continue
        marked = 'source_occurrence_version' in content or 'source_occurrence' in content
        candidate = 'source_occurrence_version' in origin or 'source_occurrence' in origin
        if (marked != candidate or marked and (origin.get('source_occurrence_version') != 1
                or payload_hash(origin.get('source_occurrence')) != payload_hash(content.get('source_occurrence')))):
            continue
        span, part, count, facts = (doc.get(k) for k in ('chunk_span','part','parts','facts'))
        unit_key = origin.get('unit_key')
        if (not isinstance(unit_key, str) or not isinstance(facts, list) or len(facts) > MAX_SOURCE_FACTS
                or type(part) is not int or type(count) is not int or not 0 <= part < count <= max(1,body_size)):
            raise _invalid()
        unit = units.setdefault(unit_key, {'span':span, 'count':count, 'seen':set()})
        if unit['span'] != span or unit['count'] != count or part in unit['seen']:
            raise _invalid()
        unit['seen'].add(part)
        proofs.append(source_digest([origin.get('chunk_key'), row['content']]))
        selected.append(row)
    if (any(len(unit['seen']) != unit['count'] for unit in units.values())
            or not ranges_complete([unit['span'] for unit in units.values()], body_size)
            or source_digest(sorted(proofs)) != content.get('audited_chunks_sig')):
        raise _invalid()
    return selected


def quality_kind(kind, identity):
    """Select the existing receipt family for one explicitly bound purpose."""
    purpose = identity.get("purpose", "summary")
    if purpose == "summary":
        return kind
    if purpose == "source" and kind in (QUALITY, QUALITY_FAIL, QUALITY_PASS, QUALITY_RETRY, QUALITY_SKIP):
        return kind.replace("patient_context_summary_quality", "patient_context_source_quality", 1)
    raise ValueError("patient_summary_quality_purpose_invalid")


def facts_signature(facts):
    return context_scan.facts_signature(facts)


# Backend identity shared by a scan header and every one of its chunks.
BINDING_KEYS = ('contract', 'provider', 'route_provider', 'provenance')


def backend_binding(meta):
    """The backend identity of a row: BINDING_KEYS, plus the stand-in provider when one answered."""
    binding = {key: meta.get(key) for key in BINDING_KEYS}
    if meta.get('sent_provider') is not None:
        binding['sent_provider'] = meta['sent_provider']
    return binding


def provenance(meta):
    """Validate and return the stored {backend, model, profile} of the producing backend."""
    value = meta.get('provenance') if isinstance(meta, dict) else None
    if (not isinstance(value, dict) or set(value) != {'backend', 'model', 'profile'}
            or not isinstance(meta.get('contract'), dict)
            or not isinstance(value['model'], str) or not value['model'] or meta.get('model') != value['model']):
        return None
    provider, route_provider = meta.get('provider'), meta.get('route_provider')
    # A stand-in provider answered for the route's stopped one; it is the producing backend.
    stand_in = meta.get('sent_provider')
    sent = provider if stand_in is None else stand_in
    if provider is not None:
        if (not isinstance(provider, dict) or not isinstance(sent, dict) or 'route_provider' in meta
                or meta.get('local_fallback') is True
                or stand_in is not None and sent.get('backend') == provider.get('backend')
                or value['backend'] != sent.get('backend') or value['backend'] == 'local'
                or value['profile'] is not None and not isinstance(value['profile'], str)):
            return None
    elif (value['backend'] != 'local' or value['profile'] is not None or meta.get('sent_provider') is not None
            or 'route_provider' in meta and not isinstance(route_provider, dict)
            or (meta.get('local_fallback') is True) != isinstance(route_provider, dict)):
        return None
    return value


def route_accepts(route, meta):
    """Accept an artifact produced for this scan contract by an accepted backend.

    A cloud artifact is matched by its provider contract alone; the local model
    only decides locally produced rows. A snapshot reader without settings
    passes ``local_model_pinned=False`` instead of a resolved model value."""
    value = provenance(meta)
    if value is None or not isinstance(route, dict) or meta['contract'] != route.get('contract'):
        return False
    if meta.get('provider') is not None:
        return route.get('provider') is not None and meta['provider'] == route['provider']
    if meta.get('route_provider') != route.get('provider'):
        return False
    return route.get('local_model_pinned') is False or value['model'] == route.get('local_model')


def cloud_requested(meta):
    """A row produced, or kept as a local fallback, under a cloud route."""
    return bool(meta.get('provider') or meta.get('route_provider'))


def quality_binding(value):
    """Source-QA and repair identity of a route, scan row or repair origin; never a local model."""
    return {'contract': value.get('contract'), 'provider': value.get('provider') or value.get('route_provider')}


# The mark of a source repair the local model makes. Its header and parts share the cloud
# repair's kinds and origin, and carry none of the keys below, which only a reserved and
# paid cloud repair has: its reservation, and its answer's proof against the audit.
LOCAL_REPAIR = 'local'
CLOUD_REPAIR_KEYS = ('reservation_artifact_id', 'reservation_id', 'request_fp',
                     'repair_provider', 'quality_assessment', 'quality_threshold', 'source_question_format')


def repair_backend(meta):
    """``LOCAL_REPAIR`` for a source-repair row the local model made, None for a cloud one.

    Any other mark, or cloud evidence on a marked row, is invalid."""
    if not isinstance(meta, dict) or 'repair_backend' not in meta:
        return None
    if meta['repair_backend'] != LOCAL_REPAIR or any(key in meta for key in CLOUD_REPAIR_KEYS):
        raise _invalid()
    return LOCAL_REPAIR


def _local_slot_invalid(row, meta, doc):
    """A local part must name the local model that answered it and hold no paid evidence."""
    value = meta.get('provenance')
    return (repair_backend(meta) != LOCAL_REPAIR or 'receipt_sig' in doc or _INTERNAL_PROOF in doc
            or not isinstance(value, dict) or set(value) != {'backend', 'model', 'profile'}
            or value['backend'] != LOCAL_REPAIR or value['profile'] is not None
            or not isinstance(value['model'], str) or not value['model'] or row['model'] != value['model'])


def repair_origin(source, occurrence, binding, *, repair_input_key, audit_key, failure_key, chunks_sig,
                  protected_sig, receipts_sig, local=False):
    """The origin of one source repair, which its header and every part carry.

    ``binding`` is ``quality_binding`` of the scan being repaired, so the repair keeps the
    identity of its audit whichever backend made the scan. A local repair is marked; the
    cloud adds its own answer evidence to an unmarked origin."""
    origin = {VERSION_KEY: CURRENT_VERSION, 'repair_input_key': repair_input_key,
              'source_key': context_plan.source_key(source), 'source_sig': context_plan.source_signature(source),
              'original_source_sig': context_plan.original_source_signature(source),
              'source_binding': occurrence['source_binding'], 'source_occurrence_version': 1,
              'source_occurrence': occurrence, 'body_length': source['body_length'],
              'contract': binding['contract'], 'original_audit_key': audit_key, 'original_failure_key': failure_key,
              'original_chunks_sig': chunks_sig, 'protected_sig': protected_sig,
              'original_receipts_sig': receipts_sig, 'plan': PLAN_VERSION}
    if binding['provider']:
        origin.update(provider=binding['provider'], model=binding['provider']['model'])
    if local:
        origin['repair_backend'] = LOCAL_REPAIR
    return origin


def local_repair_unit_key(repair_input_key, span, split):
    """The key of one local repair unit, apart from every cloud unit key (``source-repair-unit/1``)."""
    return _digest(['source-repair-unit/local/1', repair_input_key, span, split, PLAN_VERSION])


def local_repair_slot_meta(origin, unit_key, model):
    """The metadata of one part of a local repair unit: its origin, its unit and the local model."""
    if repair_backend(origin) != LOCAL_REPAIR or not isinstance(model, str) or not model:
        raise _invalid()
    return {**origin, 'unit_key': unit_key, 'provenance': {'backend': LOCAL_REPAIR, 'model': model, 'profile': None}}


def quality_failed(db, pid, identity):
    return db.execute("SELECT 1 FROM artifacts WHERE kind=? AND project_id=? AND "
                      + current_meta_pred("meta", target=CURRENT_VERSION)
                      + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.failure_key') END=? LIMIT 1",
                      (quality_kind(QUALITY_FAIL, identity), pid, identity["failure_key"])).fetchone() is not None


def quality_refused(db, pid, identity):
    """A stored refusal of these candidate facts of this input that no later pass has answered.

    ``quality_failed`` answers for one assessment. Whether refused facts may be shown asks
    more: a changed policy or judging code makes a new audit possible, not the old refusal
    void. A pass of the same facts saved after the refusal answers it, under any assessment,
    so the next change of the assessment does not bring the old refusal back."""
    failed, passed = quality_kind(QUALITY_FAIL, identity), quality_kind(QUALITY_PASS, identity)
    return bool(db.execute(
        "SELECT COALESCE(MAX(CASE WHEN kind=? THEN artifact_id END),0)"
        ">COALESCE(MAX(CASE WHEN kind=? THEN artifact_id END),0) "
        "FROM artifacts WHERE kind IN (?,?) AND project_id=? AND "
        + current_meta_pred("meta", target=CURRENT_VERSION)
        + " AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.input_key')=? "
        "AND json_extract(meta,'$.candidate_key')=? END",
        (failed, passed, failed, passed, pid, identity["input_key"], identity["candidate_key"])).fetchone()[0])


def repair_response(content):
    """Read the protected versioned proof from an internal candidate."""
    if not isinstance(content, dict) or 'repair_response' in content:
        raise ValueError('patient_repair_evidence_invalid')
    return content.get(_INTERNAL_PROOF)


def source_occurrence(db, pid, source):
    """Read exact raw occurrence fields without changing the v2 input-key formula."""
    import inference_dependency_loss as dependency_loss
    import mcs_queries as context_queries
    scope = context_queries.patient_context_scope(db, pid)
    binding = (dependency_loss.source_binding_from_row(source)
               if source.get("source") == "chat" and "_source_revision" in source else
               dependency_loss.source_binding(db, pid, source["message_id"],
                   **({"source_key":context_plan.source_key(source)} if isinstance(context_plan.source_key(source), str) else {})))
    if not scope or not valid_hash(binding):
        raise ValueError("patient_context_source_repair_changed")
    return {"source_binding":binding, "first_seen":source.get("first_seen"),
            "scope":{key:scope.get(key) for key in ("project_id","project_type","karte_id","is_archived")}}


# Bump when repair evidence or resumption rules change: it is part of the
# source quality hold key, so every held source is re-evaluated once.
# 4 (#851 LP2, #874): a repair is bound to the QA identity of the scan it repairs, not the
# route, so a cloud repair with every part saved is adopted with the cloud off, and the local
# model repairs where the cloud has no work. Each held source passes lane C once and settles
# from its stored answers and repair rows, without asking Jev again or calling the local model;
# only a ready cloud repair never checked as a candidate gets that check.
SOURCE_REPAIR_RULE = 4


def source_repair_inputs(db, pid, captured, threshold):
    """Return the protected facts, finding codes and evidence digest of one explicit source FAIL.

    A negative answer names a finding at any confidence, as it already records the FAIL;
    confidence only decides which supported facts the repair keeps. A supported fact
    below the threshold is re-extracted and audited again like any other new fact. An
    ambiguous answer names no finding and holds the source."""
    import semantic_runtime
    identity, protected, codes = captured['identity'], {}, set()
    by_id = {fact['id']:fact for fact in captured['facts']}
    evidence_hash = hashlib.sha256()
    for offset in range(0, len(identity['fact_ids']), 12):
        ids = identity['fact_ids'][offset:offset + 12]
        evidence = semantic_runtime.patient_source_question_evidence(db, pid, identity, ids)
        if evidence['problems'] or set(evidence['answers']) != set(ids) or set(evidence['references']) != set(ids):
            raise ValueError('patient_context_source_repair_unresolved')
        for fid in ids:
            answer = evidence['answers'][fid]
            if answer['choice'] == 'ambiguous':
                raise ValueError('patient_context_source_repair_unresolved')
            evidence_hash.update(bytes.fromhex(_digest([fid, evidence['references'][fid]])))
            if fid in by_id and answer['choice'] == 'supports':
                if answer['confidence'] >= threshold:
                    protected[fid] = by_id[fid]
            elif fid in by_id and answer['choice'] in ('not_supported','contradicts'):
                codes.add(answer['choice'])
            elif fid not in by_id and answer['choice'] == 'missing':
                codes.add('missing')
            elif answer['choice'] != identity['passing_choices'][fid]:
                raise ValueError('patient_context_source_repair_unresolved')
    if not codes or not quality_failed(db, pid, identity):
        raise ValueError('patient_context_source_repair_unresolved')
    return list(protected.values()), sorted(codes), evidence_hash.hexdigest()


def verify_source_repair_rows(db, pid, source_key, origin, rows):
    import cloud_inference
    import semantic_audit
    import mcs_queries as context_queries
    assessment, threshold = origin.get('quality_assessment'), origin.get('quality_threshold')
    # A repair accepted before the format was recorded was judged with format-1 questions.
    question_format = origin.get('source_question_format', 1)
    if (type(question_format) is not int or question_format not in (1, semantic_audit.PATIENT_SOURCE_QUESTION_FORMAT)
            or not isinstance(assessment, dict) or set(assessment) != {'code', 'policy'}
            or any(not valid_hash(value) for value in assessment.values())
            or not valid_hash(origin.get('source_sig'))
            or type(threshold) not in (int, float) or not math.isfinite(threshold) or not 0 <= threshold <= 1
            or not cloud_inference.is_supported_cloud_contract(origin.get('repair_provider'))):
        raise ValueError('patient_context_source_repair_invalid')
    db.execute('SAVEPOINT source_repair_replay')
    try:
        if isinstance(source_key, str) and 'original_source_sig' in origin:
            import original_source_keys
            source = original_source_keys.source(db, pid, source_key)
        else:
            source = context_queries.patient_context_source(db, pid, source_key)
        if source is None:
            raise ValueError('patient_context_source_repair_invalid')
        source = {**source, 'items': []}
        occurrence = source_occurrence(db, pid, source)
        expected = (context_plan.original_source_signature(source) if 'original_source_sig' in origin
                    else context_plan.source_signature(source, legacy=True))
        if (_digest(occurrence) != _digest(origin['source_occurrence'])
                or origin.get('original_source_sig', origin['source_sig']) != expected
                or source['body_length'] != origin['body_length']):
            raise ValueError('patient_context_source_repair_invalid')
        bindings = {}
        for (raw,) in db.execute("SELECT meta FROM artifacts WHERE kind=? AND project_id=? "
                                 "AND CASE WHEN json_valid(meta) THEN json_extract(meta,'$.source_key') END=? "
                                 "AND COALESCE(json_extract(meta,'$.invalidated'),0)=0",
                                 (CHUNK, pid, source_key)):
            meta = loads_dict(raw)
            if (not isinstance(meta, dict) or meta.get('source_sig') != origin['source_sig']
                    or _digest(meta.get('source_occurrence')) != _digest(occurrence)
                    or provenance(meta) is None or quality_binding(meta) != quality_binding(origin)):
                continue
            binding = backend_binding(meta)
            bindings[_digest(binding)] = binding
        if len(bindings) != 1:
            raise ValueError('patient_context_source_repair_invalid')
        scan_meta = {'source_sig':origin['source_sig'], **next(iter(bindings.values()))}
        scan_content = {'complete':True, 'source_occurrence_version':1, 'source_occurrence':occurrence,
                        'audited_chunks_sig':origin['original_chunks_sig']}
        original_rows = original_quality_rows(db, pid, source_key,
            {'meta':json.dumps(scan_meta), 'content':json.dumps(scan_content)}, origin['source_sig'],
            quality_binding(origin), occurrence, origin['body_length'])
        facts = {}
        for row in original_rows:
            document = loads_dict(row['content'])
            values = document.get('facts') if isinstance(document, dict) else None
            if not isinstance(values, list) or len(context_plan.validated_source_facts(source, values)) != len(values):
                raise ValueError('patient_context_source_repair_invalid')
            for fact in values:
                if fact['id'] in facts and facts_signature([facts[fact['id']]]) != facts_signature([fact]):
                    raise ValueError('patient_context_source_repair_invalid')
                facts[fact['id']] = fact
        identity, _ = semantic_audit.patient_source_quality_identity(source, list(facts.values()), occurrence,
            quality_binding(origin), origin['original_chunks_sig'], assessment, question_format=question_format)
        if (identity['source_input_key'] != origin['repair_input_key']
                or identity['audit_key'] != origin['original_audit_key']
                or identity['failure_key'] != origin['original_failure_key']):
            raise ValueError('patient_context_source_repair_invalid')
        protected, codes, receipts = source_repair_inputs(db, pid, {'identity':identity, 'facts':list(facts.values())}, threshold)
        if (receipts != origin['original_receipts_sig']
                or facts_signature(sorted(protected, key=lambda fact:fact['id'])) != origin['protected_sig']):
            raise ValueError('patient_context_source_repair_invalid')
        groups = {}
        for row in rows:
            meta, doc = strict_json(row['meta']), strict_json(row['content'])
            groups.setdefault(meta['unit_key'], []).append((row, meta, doc))
        for unit_key, parts in groups.items():
            parts.sort(key=lambda part: part[2]['part'])
            row, meta, first = parts[0]
            proof = repair_response(first)
            workday_key = 'workday_id' if isinstance(proof, dict) and 'workday_id' in proof else 'night_id'
            if (not isinstance(proof, dict)
                    or set(proof) != {'version','answer_text','cursor','split',workday_key,'receipt_sig','finish_reason'}
                    or type(proof['version']) is not int or proof['version'] != 1
                    or type(proof['cursor']) is not int or type(proof['split']) is not int
                    or not isinstance(proof[workday_key], str) or not valid_hash(proof['receipt_sig'])
                    or proof['finish_reason'] not in ('stop', 'length')
                    or any(_INTERNAL_PROOF in part[2] or 'repair_response' in part[2] for part in parts[1:])):
                raise ValueError('patient_context_source_repair_invalid')
            planned, cursor, normalized, _ = context_plan.scan_plan(
                source, {'cursor':proof['cursor'], 'split':proof['split']})
            start = sum(map(len, planned[:cursor]))
            span = [start, start + len(planned[cursor])]
            if (cursor != proof['cursor'] or normalized.get('split', 0) != proof['split']
                    or first['chunk_span'] != span
                    or unit_key != _digest(['source-repair-unit/1', origin['repair_input_key'], span,
                                             proof['split'], PLAN_VERSION])):
                raise ValueError('patient_context_source_repair_invalid')
            def replay(payload):
                evidence = cloud_inference.verify_cloud_repair_evidence(db,
                    reservation_artifact_id=meta['reservation_artifact_id'], reservation_id=meta['reservation_id'],
                    route='patient_context', project_id=pid, message_id=source['message_id'] or None,
                    unit_key=unit_key, owner={'repair_input_key':origin['repair_input_key'],'unit_key':unit_key},
                    prompt=json.dumps(payload, ensure_ascii=False), answer_text=proof['answer_text'],
                    contract=origin['repair_provider'], finish_reason=proof['finish_reason'])
                if (evidence['witness'] != proof['receipt_sig'] or evidence['witness'] != first['receipt_sig']
                        or evidence['result'].get('answer_finish_reason_v1') != proof['finish_reason']):
                    raise ValueError('patient_context_source_repair_invalid')
                if proof['finish_reason'] == 'length':
                    raise ValueError('patient_context_length_stop')
                return strict_json(proof['answer_text'])
            result = context_scan.scan_source(source, {'cursor':proof['cursor'], 'split':proof['split']}, proof[workday_key],
                answer_for=replay, clock=time.time, source_repair={'codes':codes, 'protected':protected,
                    'historical_by_id':{fid:{'historical':fact['historical']} if 'historical' in fact else {}
                                        for fid, fact in facts.items()}})
            saved_facts = [fact for _row, _meta, doc in parts for fact in doc['facts']]
            def replay_facts(values):
                return [{key:value for key,value in fact.items() if key != 'found_at'} for fact in values]
            if ((first['phase'] == 'split') != (result.get('chunk_span') is None)
                    or first['phase'] == 'complete' and (result.get('chunk_span') != first['chunk_span']
                        or replay_facts(result['facts']) != replay_facts(saved_facts)
                        or any(type(fact.get('found_at')) not in (int, float)
                               or not math.isfinite(fact['found_at']) for fact in saved_facts))):
                raise ValueError('patient_context_source_repair_invalid')
    finally:
        db.execute('RELEASE source_repair_replay')

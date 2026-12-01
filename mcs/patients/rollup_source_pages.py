"""患者ロールアップの元データ（抽出結果・測定の出典・空本文の証明・取得状況）を一つの読取りスナップショットから頁単位で読む。"""
import contextlib
import hashlib
import json
import sqlite3
import time

import history_walk
import inference_dependency_loss as dependency_loss
import initial_import_state
from drug_map import KIND as REF_KIND
from mcs_queries import (EXTRACTION_KINDS_SQL, current_extract_pred, current_fact_pred, decode_current_extractions,
                         extraction_consumer_content)
from mcs_util import html_to_text, loads_dict


_MAX_EMPTY_HTML_CHARS = 80000


@contextlib.contextmanager
def _freshness_snapshot(db):
    """Borrow a consistent read snapshot without committing a caller transaction."""
    db.execute("SAVEPOINT rollup_freshness_read")
    try:
        yield
    except BaseException:
        try:
            db.execute("RELEASE rollup_freshness_read")
        except sqlite3.Error:
            pass  # Preserve the original read error if SQLite closed the savepoint.
        raise
    else:
        db.execute("RELEASE rollup_freshness_read")


def _acquisition_state(db, project_id):
    """Compute exactly the acquisition evidence used by measurement coverage."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(patients)")}
    required = {"fetch_state", "fetch_reason", "history_floor", "initial_import"}
    patient = (db.execute("SELECT fetch_state,fetch_reason,history_floor FROM patients WHERE project_id=?",
                          (project_id,)).fetchone() if required <= columns else None)
    status = (patient[0] if patient and patient[0] in
              ("complete", "incomplete", "failed", "pending", "forbidden") else "unknown")
    history = "unknown"
    pending = None
    complete = bool(patient and patient[0] == "complete" and patient[1] in (None, "")
                    and patient[2] == -1)
    if complete:
        try:
            capture = initial_import_state.progress(db, project_id)
            complete = bool(capture is None or capture.get("capture_phase") == "complete"
                            and history_walk.capture_proof(capture.get("capture_proof"), project_id,
                                                           capture["cohort_id"]))
            if complete:
                history = "legacy_floor" if capture is None else "complete_cohort"
                pending = db.execute("SELECT COUNT(*) FROM fetch_jobs WHERE project_id=? "
                                     "AND kind IN ('history','thread','reply') AND state IS NOT 'done'",
                                     (project_id,)).fetchone()[0]
                complete = pending == 0
            elif capture and capture.get("capture_phase") in ("capturing", "held"):
                history = capture["capture_phase"]
        except sqlite3.OperationalError as error:
            if dependency_loss.fatal_read_error(error):
                raise
            complete = False
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            complete = False
    return complete, status, history, pending


def _attachment_count(db, project_id):
    """Return None when the attachment schema cannot establish coverage."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(attachments)")}
    if "message_id" not in columns:
        return None
    return db.execute("SELECT COUNT(*) FROM attachments a JOIN messages m ON m.message_id=a.message_id "
                      "WHERE m.project_id=?", (project_id,)).fetchone()[0]


def _empty_body_proofs(db, project_id, *, html_available, message_ids=None, discard=False, deadline=None):
    """Stream bounded empty-body HTML and retain only per-message proof results."""
    proofs = {}
    with contextlib.closing(_empty_body_proof_rows(
            db, project_id, html_available=html_available, message_ids=message_ids, deadline=deadline)) as rows:
        for mid, valid in rows:
            if not discard:
                proofs[mid] = valid
    return proofs


def _empty_body_proof_rows(db, project_id, *, html_available, message_ids=None, ordered=False, deadline=None):
    """Yield bounded source proofs, optionally in the rollup message order."""
    if not html_available:
        return
    scope = " AND message_id IN (SELECT value FROM json_each(?))" if message_ids is not None else ""
    params = (_MAX_EMPTY_HTML_CHARS, project_id, json.dumps(message_ids)) if message_ids is not None else (
        _MAX_EMPTY_HTML_CHARS, project_id)
    cursor = db.execute("SELECT message_id,content_hash,CASE WHEN typeof(body_html)='text' "
                        "AND length(body_html)<=? AND instr(body_html,char(0))=0 THEN body_html END "
                        "FROM messages WHERE project_id=? AND body_state='full' AND body_text=''" + scope
                        + (" ORDER BY posted_at_ts DESC,message_id DESC" if ordered else ""),
                        params)
    try:
        for mid, content_hash, source_html in cursor:
            _check_deadline(deadline)
            valid = False
            if isinstance(source_html, str) and isinstance(content_hash, str):
                try:
                    valid = (hashlib.sha256(source_html.encode()).hexdigest() == content_hash
                             and html_to_text(source_html) == "")
                except (UnicodeError, ValueError):
                    pass
            yield mid, valid
    except BaseException:
        try:
            cursor.close()
        except sqlite3.Error:
            pass  # Preserve the original SQLite failure.
        raise
    else:
        cursor.close()


_no_artifact_fence = object()


_unresolved_model = object()


def _measurement_source_bound(db, m, kind, cfg, *, artifact_ref=_no_artifact_fence,
                              expected_model=_unresolved_model):
    """Require current model and complete extraction in the borrowed snapshot."""
    if kind != "extract_llm" or not isinstance(cfg, dict):
        return False  # No policy proof for canonical projections or absent config.
    row = db.execute(
        "SELECT a.artifact_id,a.meta,a.model FROM artifacts a JOIN messages m ON m.message_id=a.message_id "
        "WHERE a.kind=? AND m.project_id=? AND m.message_id=? "
        + (current_fact_pred("a", "m") if kind in ("semantic_facts_v4", "canonical_projection")
           else current_extract_pred("a", "m"))
        + " ORDER BY a.artifact_id DESC LIMIT 1", (kind, m["project_id"], m["message_id"])).fetchone()
    if artifact_ref is not _no_artifact_fence and (row is None or row['artifact_id'] != artifact_ref):
        return False
    meta = loads_dict(row['meta']) if row else None
    if not isinstance(meta, dict) or not isinstance(meta.get("source_binding"), str):
        return False
    try:
        import extract_llm
        if expected_model is _unresolved_model:
            expected_model = extract_llm.resolved_model(cfg)
        model = meta.get("actual_model")
        source = db.execute("SELECT * FROM messages WHERE project_id=? AND message_id=?",
                            (m["project_id"], m["message_id"])).fetchone()
        # The local model may change without invalidating a stored extraction.
        return (isinstance(model, str) and bool(model) and model == row["model"]
                and isinstance(expected_model, str) and bool(expected_model)
                and meta["source_binding"] == dependency_loss.source_binding(db, m["project_id"], m["message_id"])
                and source is not None
                and extract_llm.progress_for_message(db, source, model=model).get("state") == "complete")
    except sqlite3.OperationalError as error:
        if dependency_loss.fatal_read_error(error):
            raise
        return False


def _measurement_sources_bound(db, messages, kinds, refs, cfg, *, expected_model=_unresolved_model):
    """Check ordered source rows in bounded pages on the caller's snapshot."""
    result = [False] * len(messages)
    if not isinstance(cfg, dict):
        return result
    if expected_model is _unresolved_model:
        import extract_llm
        expected_model = extract_llm.resolved_model(cfg)
    if type(expected_model) is not str or not expected_model:
        return result
    for offset in range(0, len(messages), 64):
        page = messages[offset:offset + 64]
        page_kinds = kinds[offset:offset + 64]
        try:
            page_result = _measurement_source_page(db, page, page_kinds, refs, expected_model)
        except Exception as error:
            if not dependency_loss.retryable_batch_read_error(error):
                raise
            # A batch error may belong to a later row. Replay the page in
            # original order so an earlier single-row error is not hidden.
            page_result = [_measurement_source_bound(db, row, kind, cfg,
                                                    artifact_ref=refs.get((row['message_id'], 'extract_llm')),
                                                    expected_model=expected_model)
                           if row['body_state'] == 'full' and row['body_text'] else False
                           for row, kind in zip(page, page_kinds)]
        result[offset:offset + len(page)] = page_result
    return result


def _rollup_inputs(db, messages, arts, refs, cfg, *, expected_model=_unresolved_model):
    """Decode one bounded page once and retain the same source ordering."""
    if expected_model is _unresolved_model:
        expected_model = None
        if isinstance(cfg, dict):
            import extract_llm
            expected_model = extract_llm.resolved_model(cfg)
    for offset in range(0, len(messages), 64):
        page = messages[offset:offset + 64]
        blobs = [arts.get(row['message_id'], {}) for row in page]
        decoded = [decode_current_extractions(item) for item in blobs]
        kinds = [next((kind for kind in ('semantic_facts_v4', 'canonical_projection', 'extract_llm')
                       if kind in item), None) if value[3]
                 else ('extract_v1' if 'extract_v1' in item else None)
                 for item, value in zip(blobs, decoded)]
        bound = _measurement_sources_bound(db, page, kinds, refs, cfg, expected_model=expected_model)
        yield from zip(page, blobs, decoded, kinds, bound)


def _current_extraction_page(db, project_id, message_ids):
    """Read current extractions for a message page in the original artifact order."""
    arts = {}
    for row in db.execute(f"""
        SELECT a.message_id,a.kind,a.content FROM artifacts a
        JOIN messages m ON m.message_id=a.message_id
        WHERE m.project_id=? AND m.message_id IN (SELECT value FROM json_each(?))
          AND a.kind IN ({EXTRACTION_KINDS_SQL}) {current_extract_pred()}
          AND (a.kind IN ('extract_v1','extract_llm') OR (1=1 {current_fact_pred()}))
        ORDER BY a.artifact_id
    """, (project_id, json.dumps(message_ids))):
        arts.setdefault(row['message_id'], {})[row['kind']] = row['content']
    return arts


def _rollup_source_pages(db, project_id, cursor, first_page, cfg, *, html_available, deadline=None):
    """Consume one source page at a time on the caller's existing snapshot."""
    expected_model = None
    if isinstance(cfg, dict):
        import extract_llm
        expected_model = extract_llm.resolved_model(cfg)
    with contextlib.closing(_empty_body_proof_rows(
            db, project_id, html_available=html_available, ordered=True, deadline=deadline)) as proof_rows:
        page = first_page
        while page:
            _check_deadline(deadline)
            ids = [row['message_id'] for row in page]
            arts = _current_extraction_page(db, project_id, ids)
            refs = _clinical_artifact_refs(db, project_id, arts, ids)
            ref_mids = {row[0] for row in db.execute(
                "SELECT DISTINCT a.message_id FROM artifacts a JOIN messages m ON m.message_id=a.message_id "
                "WHERE a.kind=? AND m.project_id=? AND m.message_id IN (SELECT value FROM json_each(?))",
                (REF_KIND, project_id, json.dumps(ids)))}
            empty_proofs = {}
            if html_available:
                for row in page:
                    if row['body_state'] == 'full' and row['body_text'] == '':
                        proof = next(proof_rows, None)
                        if proof is None or proof[0] != row['message_id']:
                            raise sqlite3.OperationalError('rollup_empty_proof_order_changed')
                        empty_proofs[proof[0]] = proof[1]
            for item in _rollup_inputs(db, page, arts, refs, cfg, expected_model=expected_model):
                yield (*item, refs, ref_mids, empty_proofs)
            page = cursor.fetchmany(64)
        if next(proof_rows, None) is not None:
            raise sqlite3.OperationalError('rollup_empty_proof_order_changed')


def _measurement_source_page(db, page, kinds, refs, expected_model):
    import extract_llm
    result = [False] * len(page)
    selected = [(i, row, refs.get((row['message_id'], 'extract_llm')))
                for i, (row, kind) in enumerate(zip(page, kinds))
                if kind == 'extract_llm' and row['body_state'] == 'full' and row['body_text']]
    ids = list(dict.fromkeys(artifact_id for _, _, artifact_id in selected if artifact_id is not None))
    if not ids:
        return result
    params = ','.join('?' for _ in ids)
    metadata = {row['artifact_id']: row for row in db.execute(
        f'SELECT a.artifact_id,a.project_id,a.message_id,a.kind,a.meta,a.model '
        f'FROM artifacts a JOIN messages m ON m.message_id=a.message_id '
        f'WHERE a.artifact_id IN ({params}) AND a.kind=\'extract_llm\' '
        + current_extract_pred('a', 'm')
        + " AND a.artifact_id=(SELECT b.artifact_id FROM artifacts b WHERE b.kind='extract_llm' "
        + "AND b.message_id=m.message_id " + current_extract_pred('b', 'm')
        + ' ORDER BY b.artifact_id DESC LIMIT 1)', ids)}
    candidates = []
    for i, row, artifact_id in selected:
        artifact = metadata.get(artifact_id)
        if (artifact is None or artifact['kind'] != 'extract_llm'
                or artifact['message_id'] != row['message_id']
                or artifact['project_id'] not in (None, row['project_id'])):
            continue
        meta = loads_dict(artifact['meta'])
        if (not isinstance(meta, dict) or not isinstance(meta.get('source_binding'), str)
                or not isinstance(meta.get('actual_model'), str) or not meta['actual_model']
                or artifact['model'] != meta['actual_model']):
            continue
        candidates.append((i, row, meta['source_binding'], meta['actual_model']))
    bindings = dependency_loss.source_bindings(
        db, [(row['project_id'], row['message_id']) for _, row, _, _ in candidates])
    # A stored extraction keeps the model it was made with (same as the single-row path).
    ready = {}
    for (i, row, expected, model), actual in zip(candidates, bindings):
        if expected == actual:
            ready.setdefault(model, []).append((i, row))
    for model, items in ready.items():
        progress = extract_llm.progress_for_messages(db, [row for _, row in items], model=model)
        for (i, _), state in zip(items, progress):
            result[i] = state.get('state') == 'complete'
    return result


class RollupDeadlineExceeded(TimeoutError):
    pass


def _check_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise RollupDeadlineExceeded("rollup_deadline_exceeded")


def _clinical_artifact_refs(db, project_id, blobs, message_ids=None):
    """Read current source identities once for the same borrowed snapshot as the DTO blobs."""
    scope = " AND m.message_id IN (SELECT value FROM json_each(?))" if message_ids is not None else ""
    params = (project_id, json.dumps(message_ids)) if message_ids is not None else (project_id,)
    return {(row["message_id"], row["kind"]): row["artifact_id"] for row in db.execute(f"""
        SELECT a.artifact_id,a.message_id,a.kind,a.content FROM artifacts a JOIN messages m ON m.message_id=a.message_id
        WHERE m.project_id=? AND a.kind IN ('extract_v1','extract_llm','canonical_projection','semantic_facts_v4')
        {current_extract_pred()}
        AND (a.kind IN ('extract_v1','extract_llm') OR (1=1 {current_fact_pred()}))
        {scope} ORDER BY a.artifact_id""", params)
    # raw bytes first — the consumer-form comparison only rescues a blob
    # already stripped of internal proof keys; it must not re-decode.
    if (row["content"] == blobs.get(row["message_id"], {}).get(row["kind"])
            or extraction_consumer_content(row["content"]) == extraction_consumer_content(
                blobs.get(row["message_id"], {}).get(row["kind"])))}

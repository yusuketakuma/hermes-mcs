"""患者ロールアップの元になった投稿・抽出・公開状態の署名を作り、変化を検出する。"""
import codecs
import contextlib
import hashlib
import json
import re
import sqlite3

import inference_dependency_loss as dependency_loss
import rollup_builder
import rollup_source_pages


# derive replaces med_ref by DELETE+INSERT, so any rewrite raises MAX(id)
# and any removal lowers COUNT: together they change on every edit (M5).
_REF_SIG_SQL = ("SELECT COUNT(*) || ':' || IFNULL(MAX(artifact_id), '') "
                "FROM artifacts WHERE kind=? AND project_id={pid}")


def _has_projection(db, project_id) -> bool:
    """Whether this patient's cached clinical values may depend on canonical projections."""
    return db.execute("SELECT 1 FROM artifacts WHERE project_id=? "
                      "AND kind IN ('canonical_projection','semantic_facts_v4') LIMIT 1",
                      (project_id,)).fetchone() is not None


def _newest_source_ts(db, project_id: int) -> float:
    """Newest source stamp dirty_projects compares to generated_at."""
    return db.execute(
        "SELECT MAX(IFNULL((SELECT MAX(created_at) FROM artifacts"
        " WHERE (project_id=:p AND kind IN ('extract_v1','extract_llm',"
        "'canonical_projection','semantic_facts_v4','karte_summary','project_metadata_v1',"
        "'loop_candidate','loop_event')) OR kind='semantic_policy'), 0),"
        " IFNULL((SELECT MAX(updated_seen) FROM messages"
        " WHERE project_id=:p), 0))", {"p": project_id}).fetchone()[0]


def _message_source_signature(db, project_id, now, *, deadline=None):
    """Rollup inputs and deletion heuristic, excluding mere message observation time."""
    rollup_source_pages._check_deadline(deadline)
    with rollup_source_pages._freshness_snapshot(db):
        try:
            value = _message_source_signature_snapshot(db, project_id, now, deadline=deadline)
            rollup_source_pages._check_deadline(deadline)
            return value
        except sqlite3.Error as error:
            if rollup_builder._invalid_sqlite_text(error):
                raise rollup_builder.RollupSourceUnverified('rollup_source_utf8_unverified') from None
            raise


def _extraction_source_signature(db, project_id, *, deadline=None):
    """Bind extraction rows without materializing large TEXT/BLOB columns."""
    # Incremental blobs address SQLite rowids, so reject an unexpected schema
    # rather than hash a different occurrence. Preserve the existing TEXT
    # conversion contract for the supported sqlite3 text factories.
    def schema_text(value):
        try:
            return value.decode('utf-8') if isinstance(value, bytes) else value
        except UnicodeError:
            raise rollup_builder.RollupSourceUnverified('rollup_artifact_schema_unverified') from None

    encoding = db.execute('PRAGMA encoding').fetchone()
    if (not encoding or not isinstance(schema_text(encoding[0]), str)
            or schema_text(encoding[0]).upper() != 'UTF-8'):
        raise rollup_builder.RollupSourceUnverified('rollup_encoding_unverified')
    columns = {schema_text(row[1]): row for row in db.execute('PRAGMA table_info(artifacts)')}
    if (not {'artifact_id', 'content', 'model', 'meta'} <= columns.keys() or '_rowid_' in columns
            or schema_text(columns['artifact_id'][2]).upper() != 'INTEGER'
            or columns['artifact_id'][5] != 1
            or sum(bool(row[5]) for row in columns.values()) != 1):
        raise rollup_builder.RollupSourceUnverified('rollup_artifact_schema_unverified')
    schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='artifacts'").fetchone()
    definition = schema_text(schema[0]) if schema else None
    if (not isinstance(definition, str)
            or re.search(r'\bWITHOUT\s+ROWID\b', definition, re.IGNORECASE)):
        raise rollup_builder.RollupSourceUnverified('rollup_artifact_rowid_unverified')
    if getattr(db, 'text_factory', str) not in (str, bytes):
        raise rollup_builder.RollupSourceUnverified('rollup_text_factory_unverified')
    digest = hashlib.sha256()
    fields = ('content', 'model', 'meta')
    selected = ','.join(
        f"typeof(a.{field}),octet_length(a.{field}),"
        f"CASE WHEN typeof(a.{field}) NOT IN ('text','blob') THEN a.{field} END"
        for field in fields)
    # CROSS JOIN fixes the order (the patient's messages first): left to the
    # planner, every patient walked all extraction rows of the whole ledger.
    for row in db.execute(f"""
        SELECT a.artifact_id,a.message_id,a.project_id,a.kind,{selected},a._rowid_
        FROM messages m CROSS JOIN artifacts a ON a.message_id=m.message_id
        WHERE m.project_id=? AND a.kind IN
          ('extract_v1','extract_llm','canonical_projection','semantic_facts_v4')
        ORDER BY a.artifact_id
    """, (project_id,)):
        rollup_source_pages._check_deadline(deadline)
        if type(row[0]) is not int or row[0] != row[-1]:
            raise rollup_builder.RollupSourceUnverified('rollup_artifact_rowid_unverified')
        for value in row[:4]:
            if value is None:
                tag, encoded = b'n', b''
            elif isinstance(value, bytes):
                tag, encoded = b'b', value
            elif isinstance(value, str):
                tag, encoded = b's', value.encode('utf-8', 'surrogatepass')
            else:
                tag, encoded = b'v', repr(value).encode('ascii')
            digest.update(tag)
            digest.update(len(encoded).to_bytes(8, 'big'))
            digest.update(encoded)
        for offset, field in enumerate(fields):
            kind, size, value = row[4 + 3 * offset:7 + 3 * offset]
            if isinstance(kind, bytes):
                kind = kind.decode('ascii')
            if kind in ('text', 'blob'):
                if (type(size) is not int or size < 0
                        or not callable(getattr(db, 'blobopen', None))):
                    raise rollup_builder.RollupSourceUnverified('rollup_artifact_blob_unavailable')
                tag = b'b' if kind == 'blob' or db.text_factory is bytes else b's'
                digest.update(tag)
                digest.update(size.to_bytes(8, 'big'))
                decoder = codecs.getincrementaldecoder('utf-8')('strict') if tag == b's' else None
                remaining = size
                try:
                    with db.blobopen('artifacts', field, row[0], readonly=True) as blob:
                        while remaining:
                            rollup_source_pages._check_deadline(deadline)
                            chunk = blob.read(min(32768, remaining))
                            if not chunk or len(chunk) > remaining:
                                raise rollup_builder.RollupSourceUnverified('rollup_artifact_blob_truncated')
                            if decoder is not None:
                                decoder.decode(chunk, final=False)
                            digest.update(chunk)
                            remaining -= len(chunk)
                        if decoder is not None:
                            decoder.decode(b'', final=True)
                except UnicodeError:
                    raise rollup_builder.RollupSourceUnverified('rollup_artifact_encoding_unverified') from None
            else:
                tag, encoded = ((b'n', b'') if value is None else
                                (b'v', repr(value).encode('ascii')))
                digest.update(tag)
                digest.update(len(encoded).to_bytes(8, 'big'))
                digest.update(encoded)
    return digest.hexdigest()


def _body_source_fingerprint(db, rowid, body_type, *, deadline=None):
    """Hash one SQLite body in bounded byte chunks on the borrowed snapshot."""
    digest = hashlib.sha256()
    if body_type == 'null':
        digest.update(b'n')
    elif body_type == 'text':
        digest.update(b's')
        if not callable(getattr(db, 'blobopen', None)):
            raise rollup_builder.RollupSourceUnverified('rollup_blob_read_unavailable')
        decoder = codecs.getincrementaldecoder('utf-8')('strict')
        try:
            with db.blobopen('messages', 'body_text', rowid, readonly=True) as body:
                while chunk := body.read(32768):
                    rollup_source_pages._check_deadline(deadline)
                    decoder.decode(chunk, final=False)
                    digest.update(chunk)
                decoder.decode(b'', final=True)
        except UnicodeError:
            raise rollup_builder.RollupSourceUnverified('rollup_body_encoding_unverified') from None
    else:
        raise rollup_builder.RollupSourceUnverified('rollup_body_type_unverified')
    return digest.hexdigest()


def _message_source_signature_snapshot(db, project_id, now, *, deadline=None):
    from registered_data import registered_data
    if db.execute('PRAGMA encoding').fetchone()[0].upper() != 'UTF-8':
        raise rollup_builder.RollupSourceUnverified('rollup_encoding_unverified')
    message_columns = {row[1] for row in db.execute('PRAGMA table_info(messages)')}
    revision_columns = {row[1] for row in db.execute('PRAGMA table_info(message_revisions)')}
    required = {'message_id', 'project_id', 'posted_at', 'posted_at_ts', 'content_hash', 'body_text',
                'sender_id', 'sender_name', 'sender_type', 'profession', 'organization', 'parent_id',
                'body_state', 'updated_seen'}
    if not required <= message_columns or not {'message_id', 'seq'} <= revision_columns:
        raise rollup_builder.RollupSourceUnverified('rollup_source_schema_unverified')
    if '_rowid_' in message_columns:
        raise rollup_builder.RollupSourceUnverified('rollup_rowid_unverified')
    schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='messages'").fetchone()
    if (schema is None or not isinstance(schema[0], str)
            or re.search(r'\bWITHOUT\s+ROWID\b', schema[0], re.IGNORECASE)):
        raise rollup_builder.RollupSourceUnverified('rollup_rowid_unverified')
    patient = db.execute("SELECT patient_name,karte_id,project_type FROM patients WHERE project_id=?",
                         (project_id,)).fetchone()
    context = db.execute("SELECT artifact_id,kind,meta FROM artifacts WHERE (project_id=? "
                         "AND kind IN ('karte_summary','project_metadata_v1','loop_candidate','loop_event')) "
                         "OR kind='semantic_policy' ORDER BY artifact_id",
                         (project_id,)).fetchall()
    rows = []
    for row in db.execute("""
      SELECT m.message_id, m.posted_at, m.posted_at_ts, m.content_hash, m._rowid_,
        m.sender_id, m.sender_name, m.sender_type, m.profession, m.organization,
        m.parent_id, m.body_state, typeof(m.body_text),
        CASE WHEN m.body_text='' THEN 1 ELSE 0 END,
        (SELECT COALESCE(MAX(r.seq),1) FROM message_revisions r WHERE r.message_id=m.message_id),
        m.updated_seen
      FROM messages m WHERE m.project_id=? ORDER BY m.posted_at_ts DESC, m.message_id DESC
    """, (project_id,)):
        rollup_source_pages._check_deadline(deadline)
        rows.append((*row[:4], _body_source_fingerprint(db, row[4], row[12], deadline=deadline), *row[5:]))
    html_available = any(row[1] == "body_html" for row in db.execute("PRAGMA table_info(messages)"))
    empty_proofs = rollup_source_pages._empty_body_proofs(db, project_id, html_available=html_available, deadline=deadline)
    empty_sources = [(r[0], empty_proofs.get(r[0], False))
                     for r in rows if r[11] == "full" and r[13] == 1]
    payload = (tuple(patient) if patient else None, rollup_source_pages._acquisition_state(db, project_id), [tuple(a) for a in context],
               _extraction_source_signature(db, project_id, deadline=deadline),
               registered_data(db, "aggregate", project_id, None),
               [tuple(r[:-1]) for r in rows],
               rollup_source_pages._attachment_count(db, project_id), empty_sources,
               rollup_builder._unrefreshed_ids([(r[0], r[-1]) for r in rows], now),
               dependency_loss.read(db, project_id)["signature"])
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def _publication_source_signature(db, project_id, *, deadline=None):
    """Bind patient rows and shared policies without retaining their source text."""
    def schema_text(value):
        return value.decode('utf-8') if isinstance(value, bytes) else value

    # Conservatively include unused patient rows: indirect progress/Loop readers
    # also depend on chunks, frozen context, attachments and withdrawal proofs.
    members = 'message_id IN (SELECT message_id FROM messages WHERE project_id=?)'
    scopes = (('patients', 'project_id=?', (project_id,)),
              ('messages', 'project_id=?', (project_id,)),
              ('message_revisions', members, (project_id,)),
              ('attachments', members, (project_id,)),
              # Worker leases do not feed rollup readers; capture/semantic and
              # unknown job kinds remain witnessed, including the table schema.
              ('fetch_jobs', "kind IS NOT 'extract_claim' AND (project_id=? OR " + members + ')',
               (project_id, project_id)),
              ('requests', 'project_id=?', (project_id,)),
              # Keep kind values in SQLite; CROSS JOIN orders message lookup before artifacts.
              ('artifacts', """_rowid_ IN (
                  WITH kinds(kind) AS (SELECT DISTINCT kind FROM artifacts), chosen(rid) AS (
                      SELECT a._rowid_ FROM kinds AS k JOIN artifacts AS a ON a.kind IS k.kind
                       WHERE a.project_id=?
                      UNION
                      SELECT a._rowid_ FROM kinds AS k
                      CROSS JOIN messages AS m
                      CROSS JOIN artifacts AS a ON a.kind IS k.kind AND a.message_id=m.message_id
                       WHERE m.project_id=?
                      UNION
                      SELECT _rowid_ FROM artifacts WHERE kind IN ('semantic_policy','med_ref_progress')
                  ) SELECT rid FROM chosen
              )""", (project_id, project_id)),
              ('snapshot_meta', '1=1', ()))
    if (schema_text(db.execute('PRAGMA encoding').fetchone()[0]) != 'UTF-8'
            or getattr(db, 'text_factory', str) not in (str, bytes)):
        raise rollup_builder.RollupSourceUnverified('rollup_encoding_unverified')
    digest = hashlib.sha256()
    for table, scope, params in scopes:
        rollup_source_pages._check_deadline(deadline)
        schema = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        digest.update(table.encode('ascii') + b'\0')
        if schema is None:
            if table != 'snapshot_meta':
                raise rollup_builder.RollupSourceUnverified('rollup_publication_schema_unverified')
            digest.update(b'missing\0')
            continue
        definition = schema_text(schema[0])
        columns = [schema_text(row[1]) for row in db.execute('PRAGMA table_info(' + table + ')')]
        if (not isinstance(definition, str) or re.search(r'\bWITHOUT\s+ROWID\b', definition, re.IGNORECASE)
                or not columns or any(not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', field)
                                      or field.lower() in ('rowid', 'oid', '_rowid_') for field in columns)):
            raise rollup_builder.RollupSourceUnverified('rollup_publication_schema_unverified')
        digest.update(definition.encode('utf-8') + b'\0')
        selected = ','.join(f'typeof("{field}"),octet_length("{field}"),'
                            f'CASE WHEN typeof("{field}") NOT IN (\'text\',\'blob\') THEN "{field}" END'
                            for field in columns)
        with contextlib.closing(db.execute(
                f'SELECT _rowid_,{selected} FROM {table} WHERE {scope} ORDER BY _rowid_', params)) as rows:
            for row in rows:
                rollup_source_pages._check_deadline(deadline)
                if type(row[0]) is not int:
                    raise rollup_builder.RollupSourceUnverified('rollup_publication_rowid_unverified')
                digest.update(b'row\0' + str(row[0]).encode('ascii') + b'\0')
                for offset, field in enumerate(columns):
                    kind, size, value = row[1 + 3 * offset:4 + 3 * offset]
                    kind = schema_text(kind)
                    digest.update(kind.encode('ascii') + b'\0')
                    if kind not in ('text', 'blob'):
                        encoded = repr(value).encode('ascii')
                        digest.update(len(encoded).to_bytes(8, 'big') + encoded)
                        continue
                    if (type(size) is not int or size < 0 or not callable(getattr(db, 'blobopen', None))):
                        raise rollup_builder.RollupSourceUnverified('rollup_publication_blob_unavailable')
                    digest.update(size.to_bytes(8, 'big'))
                    decoder = codecs.getincrementaldecoder('utf-8')('strict') if kind == 'text' else None
                    with db.blobopen(table, field, row[0], readonly=True) as blob:
                        remaining = size
                        while remaining:
                            rollup_source_pages._check_deadline(deadline)
                            chunk = blob.read(min(32768, remaining))
                            if not chunk or len(chunk) > remaining:
                                raise rollup_builder.RollupSourceUnverified('rollup_publication_blob_truncated')
                            if decoder is not None:
                                decoder.decode(chunk, final=False)
                            digest.update(chunk)
                            remaining -= len(chunk)
                        if decoder is not None:
                            decoder.decode(b'', final=True)
        digest.update(b'end\0')
    rollup_source_pages._check_deadline(deadline)
    return digest.hexdigest()

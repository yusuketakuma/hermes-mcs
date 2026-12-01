"""失敗で保存できなかった intake の印（未保管マーカー）を記録・観測する。"""
from __future__ import annotations

import json
import sqlite3
import time

UNSTORED_KIND = 'semantic_intake_unstored_v1'
UNSTORED_EPOCH_KIND = 'semantic_intake_unstored_epoch_v1'
UNSTORED_ROOT_KIND = 'semantic_intake_unstored_root_v1'
_MAX_FAILURE_MESSAGES = 512
_MAX_FAILURE_ROOTS = 128


def unstored_unique_index(db):
    for index in db.execute('PRAGMA main.index_list(fetch_jobs)'):
        if not index[2] or index[4]:
            continue
        name = index[1].replace('"', '""')
        keys = [row for row in db.execute(f'PRAGMA main.index_xinfo("{name}")') if row[5]]
        if ([row[2] for row in keys] == ['kind', 'project_id', 'message_id']
                and all(row[4] == 'BINARY' for row in keys)):
            return name
    raise sqlite3.DatabaseError('semantic_intake_unstored_index_unverified')


def _failure_scope(messages, project_id):
    """Identify a bounded input scope, or return None if it cannot be proved."""
    if not isinstance(messages, (list, tuple)):
        return None
    pending = list(messages[:_MAX_FAILURE_MESSAGES + 1])
    if len(pending) > _MAX_FAILURE_MESSAGES:
        return None
    seen, roots, message_ids = 0, set(), set()
    try:
        while pending:
            message = pending.pop()
            seen += 1
            mid = message.message_id
            pid = message.project_id
            parent = message.parent_id
            if (seen > _MAX_FAILURE_MESSAGES or type(pid) is not int or pid != project_id
                    or type(mid) is not int or not 0 < mid < 2**63
                    or parent is not None and (type(parent) is not int or not 0 < parent < 2**63)):
                return None
            roots.add(parent if parent is not None else mid)
            message_ids.add(mid)
            if len(roots) > _MAX_FAILURE_ROOTS:
                return None
            replies = message.replies
            if not isinstance(replies, (list, tuple)) or len(pending) + len(replies) + seen > _MAX_FAILURE_MESSAGES:
                return None
            pending.extend(replies)
    except (AttributeError, TypeError):
        return None
    return (sorted(roots), sorted(message_ids)) if roots else None


def record_unstored(ledger, project_id, *, roots=None, observed_ids=None):
    """Record that a rolled-back intake could not be preserved; never clear it automatically."""
    if type(project_id) is not int or not 0 < project_id < 2**63:
        raise ValueError('semantic_intake_project_unverified')
    if ledger.db.in_transaction:
        raise sqlite3.DatabaseError('semantic_intake_transaction_unverified')
    with ledger.db:
        unstored_unique_index(ledger.db)
        for schema in ('main', 'temp'):
            if ledger.db.execute(
                    f"SELECT 1 FROM {schema}.sqlite_schema WHERE type='trigger' "
                    "AND lower(tbl_name) IN ('fetch_jobs','patients') LIMIT 1").fetchone():
                raise sqlite3.DatabaseError('semantic_intake_diagnostic_unverified')
        now = time.time()
        ledger.db.execute(
            "INSERT OR IGNORE INTO main.fetch_jobs(kind,project_id,message_id,payload,state,"
            "attempts,next_try,created_at,updated_at) VALUES(?,0,0,'{}','done',0,0,?,?)",
            (UNSTORED_EPOCH_KIND, now, now))
        updated = ledger.db.execute(
            "UPDATE main.fetch_jobs SET attempts=attempts+1,updated_at=MAX(updated_at,?) "
            "WHERE kind=? AND project_id=0 AND message_id=0 AND state='done' "
            "AND payload='{}' COLLATE BINARY AND reason_code IS NULL "
            "AND typeof(attempts)='integer' AND attempts>=0 AND attempts<?",
            (now, UNSTORED_EPOCH_KIND, 2**63 - 1))
        if updated.rowcount != 1:
            raise sqlite3.DatabaseError('semantic_intake_unstored_epoch_unverified')
        ledger.db.execute(
            "INSERT OR IGNORE INTO main.fetch_jobs(kind,project_id,message_id,payload,state,"
            "attempts,next_try,created_at,updated_at) VALUES(?,?,0,'{}','pending',0,0,?,?)",
            (UNSTORED_KIND, project_id, now, now))
        updated = ledger.db.execute(
            "UPDATE main.fetch_jobs SET attempts=attempts+1,updated_at=MAX(updated_at,?) "
            "WHERE kind=? AND project_id=? AND message_id=0 AND state='pending' "
            "AND payload='{}' COLLATE BINARY AND reason_code IS NULL "
            "AND typeof(attempts)='integer' AND attempts>=0 AND attempts<?",
            (now, UNSTORED_KIND, project_id, 2**63 - 1))
        if updated.rowcount != 1:
            raise sqlite3.DatabaseError('semantic_intake_diagnostic_unpersisted')
        if roots is not None and observed_ids is not None:
            if (not isinstance(observed_ids, list) or len(observed_ids) > _MAX_FAILURE_MESSAGES
                    or any(type(mid) is not int or not 0 < mid < 2**63 for mid in observed_ids)
                    or not rowid_primary_key(ledger.db, 'messages', 'message_id')):
                roots = None
            else:
                existing = ledger.db.execute(
                    'SELECT message_id,project_id,parent_id FROM main.messages '
                    'WHERE message_id IN (SELECT value FROM json_each(?)) LIMIT ?',
                    (json.dumps(observed_ids), _MAX_FAILURE_MESSAGES + 1)).fetchall()
                expanded = set(roots)
                for row in existing:
                    parent = row['parent_id']
                    if (row['project_id'] != project_id or parent is not None
                            and (type(parent) is not int or not 0 < parent < 2**63)):
                        roots = None
                        break
                    expanded.add(parent if parent is not None else row['message_id'])
                if roots is not None:
                    roots = sorted(expanded) if len(expanded) <= _MAX_FAILURE_ROOTS else None
        if roots is None:
            roots = [0]  # the affected scope could not be proven
        elif (not isinstance(roots, list) or not roots or len(roots) > _MAX_FAILURE_ROOTS
              or any(type(root) is not int or not 0 < root < 2**63 for root in roots)):
            raise ValueError('semantic_intake_scope_unverified')
        for root in roots:
            ledger.db.execute(
                "INSERT OR IGNORE INTO main.fetch_jobs(kind,project_id,message_id,payload,state,"
                "attempts,next_try,created_at,updated_at) VALUES(?,?,?,'{}','pending',0,0,?,?)",
                (UNSTORED_ROOT_KIND, project_id, root, now, now))
            if not ledger.db.execute(
                    "SELECT 1 FROM main.fetch_jobs WHERE kind=? AND project_id=? AND message_id=? LIMIT 1",
                    (UNSTORED_ROOT_KIND, project_id, root)).fetchone():
                raise sqlite3.DatabaseError('semantic_intake_scope_unverified')
        ledger.db.execute(
            "UPDATE main.patients SET fetch_state='incomplete',fetch_reason=CASE "
            "WHEN fetch_reason IS NULL OR fetch_reason='' THEN 'semantic_intake_unstored' "
            "ELSE fetch_reason END "
            "WHERE project_id=? AND fetch_state IS NOT 'forbidden'", (project_id,))


def has_unstored(db, project_id):
    name = unstored_unique_index(db)
    return db.execute(
        f'SELECT 1 FROM main.fetch_jobs INDEXED BY "{name}" '
        'WHERE kind=? AND project_id=? AND message_id=0 LIMIT 1',
        (UNSTORED_KIND, project_id)).fetchone() is not None


def has_unstored_root(db, project_id, root):
    """Hold a known affected root, or all roots when scope cannot be proven."""
    name = unstored_unique_index(db)
    query = f'SELECT 1 FROM main.fetch_jobs INDEXED BY "{name}" '
    if db.execute(query + 'WHERE kind=? AND project_id=? AND message_id IN (0,?) LIMIT 1',
                  (UNSTORED_ROOT_KIND, project_id, root)).fetchone():
        return True
    if not unstored_project_epoch(db, project_id):
        return False
    return db.execute(query + 'WHERE kind=? AND project_id=? LIMIT 1',
                      (UNSTORED_ROOT_KIND, project_id)).fetchone() is None


def unstored_project_epoch(db, project_id):
    """Observe one patient's failure count for last-moment presentation guards."""
    name = unstored_unique_index(db)
    row = db.execute(
        f"SELECT state,attempts,payload='{{}}' COLLATE BINARY AND reason_code IS NULL "
        f'FROM main.fetch_jobs INDEXED BY "{name}" '
        'WHERE kind=? AND project_id=? AND message_id=0 LIMIT 1',
        (UNSTORED_KIND, project_id)).fetchone()
    if row is None:
        return 0
    if row[0] != 'pending' or type(row[1]) is not int or not 0 < row[1] < 2**63 or row[2] != 1:
        raise sqlite3.DatabaseError('semantic_intake_unstored_unverified')
    return row[1]


def unstored_epoch(db):
    """Read the monotonic failure generation and validate the bounded marker index."""
    name = 'idx_semantic_intake_unstored_epoch'
    index = next((row for row in db.execute('PRAGMA main.index_list(fetch_jobs)')
                  if row[1] == name), None)
    keys = [row[2] for row in db.execute(f'PRAGMA main.index_xinfo({name})') if row[5]]
    ddl = db.execute("SELECT sql FROM main.sqlite_schema WHERE type='index' AND name=?",
                     (name,)).fetchone()
    normalized = ' '.join(ddl[0].lower().split()) if ddl and isinstance(ddl[0], str) else ''
    if (index is None or index[4] != 1 or keys != ['job_id']
            or normalized != "create index idx_semantic_intake_unstored_epoch on fetch_jobs(job_id) where kind='semantic_intake_unstored_v1'"):
        raise sqlite3.DatabaseError('semantic_intake_unstored_index_unverified')
    marker = db.execute(
        "SELECT job_id FROM main.fetch_jobs INDEXED BY idx_semantic_intake_unstored_epoch "
        "WHERE kind='semantic_intake_unstored_v1' ORDER BY job_id DESC LIMIT 1").fetchone()
    unique = unstored_unique_index(db)
    row = db.execute(
        f"SELECT state,attempts,payload='{{}}' COLLATE BINARY AND reason_code IS NULL "
        f'FROM main.fetch_jobs INDEXED BY "{unique}" '
        'WHERE kind=? AND project_id=0 AND message_id=0 LIMIT 2',
        (UNSTORED_EPOCH_KIND,)).fetchall()
    if not row:
        if marker:
            raise sqlite3.DatabaseError('semantic_intake_unstored_epoch_unverified')
        return 0
    if (len(row) != 1 or row[0][0] != 'done' or row[0][2] != 1 or type(row[0][1]) is not int
            or not 0 < row[0][1] < 2**63):
        raise sqlite3.DatabaseError('semantic_intake_unstored_epoch_unverified')
    return row[0][1]


def report_write_failure(ledger, result, project_id, exc, ack_exclusions=None, job_id=None, messages=None):
    """Report a rolled-back hold write, leaving unclassified failures to the caller."""
    code = getattr(exc, 'sqlite_errorcode', None)
    storage_error = type(code) is int and code & 0xff in (
        sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_NOMEM,
        sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN)
    if not (getattr(exc, 'semantic_intake_hold_write_failed', False) or storage_error):
        return False
    if ack_exclusions is not None:
        ack_exclusions.add(project_id)
    incomplete = result.setdefault('incomplete', [])
    if project_id not in incomplete:
        incomplete.append(project_id)
    result['errors'].append(f'project {project_id}: semantic_intake_unstored')
    recorded = False
    try:
        scope = _failure_scope(messages, project_id)
        record_unstored(ledger, project_id, roots=scope[0] if scope else None,
                        observed_ids=scope[1] if scope else None)
        recorded = True
    except Exception:
        result['errors'].append(f'project {project_id}: semantic_intake_diagnostic_unpersisted')
    if job_id is not None and recorded:
        try:
            with ledger.db:
                ledger.db.execute('BEGIN IMMEDIATE')
                for schema in ('main', 'temp'):
                    if ledger.db.execute(
                            f"SELECT 1 FROM {schema}.sqlite_schema WHERE type='trigger' "
                            "AND lower(tbl_name)='fetch_jobs' LIMIT 1").fetchone():
                        raise sqlite3.DatabaseError('semantic_intake_retry_unverified')
                before = ledger.db.total_changes
                updated = ledger.db.execute(
                    "UPDATE main.fetch_jobs SET next_try=?,updated_at=? WHERE job_id=? AND state='pending'",
                    (time.time() + 300, time.time(), job_id))
                if updated.rowcount != 1 or ledger.db.total_changes != before + 1:
                    raise sqlite3.DatabaseError('semantic_intake_retry_unverified')
        except sqlite3.Error:
            result['errors'].append(f'project {project_id}: semantic_intake_retry_unpersisted')
    elif job_id is not None:
        result['errors'].append(f'project {project_id}: semantic_intake_retry_unpersisted')
    return True


def rowid_primary_key(db, table, key):
    if table not in ('fetch_jobs', 'artifacts', 'notify_outbox', 'messages'):
        return False
    fields = list(db.execute(f'PRAGMA main.table_xinfo({table})'))
    pk = [row for row in fields if row[5]]
    names = {row[1].lower() for row in fields}
    indexes = list(db.execute(f'PRAGMA main.index_list({table})'))
    info = next((row for row in db.execute(f'PRAGMA main.table_list({table})')
                 if row[0] == 'main' and row[1] == table and row[2] == 'table'), None)
    return (info is not None and info[4] == 0 and len(pk) == 1
            and pk[0][1].lower() == key and pk[0][2].upper() == 'INTEGER'
            and not any(row[3] == 'pk' for row in indexes)
            and not names.intersection({'rowid', '_rowid_', 'oid'}))

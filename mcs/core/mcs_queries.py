"""Shared ledger and extraction read contracts on borrowed connections.

mcs_stats (read-only statistics) and mcs_signals (prospective review
candidates) must agree on which artifact counts as the *current*
extraction of a message: valid JSON, hash-matched to the message body,
and — where the schema marks failures — not an error record. Both
readers used to carry private copies of these predicates; this module
keeps one definition so they cannot drift.

SQL fragments and bounded reads borrow the caller's connection. Read scopes
hold no connection or memo after the caller's synchronous operation returns.
The current-artifact SQL predicates live in extraction_predicates, the
medication readers in medication_queries and the 連携サマリー readers in
karte_summary_queries.
"""
import json
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from zoneinfo import ZoneInfo

from mcs_util import loads_dict, payload_hash, search_fold, strict_json, valid_hash
import fetch_job_kinds
from inference_version import (CURRENT_VERSION, current_meta_pred, is_current, read_version,  # noqa: F401 - extraction_audit
                               valid_meta_pred)
from patient_context import merged_context
from semantic_projection import PROJECTION_VERSION
from extraction_predicates import (EXTRACT_FEEDBACK_KIND, FACT_KINDS_SQL, _newer_marked_extract,
                                   current_extract_pred, current_fact_pred, current_v4_id, json_or_null)
from karte_summary_queries import karte_source_record, karte_summary_bound
from medication_queries import item_unverified

# One-release re-exports: callers and running processes that loaded an older
# module may still look these moved names up on mcs_queries.
from extraction_predicates import (  # noqa: F401
    CANONICAL_PROJECTION_KIND, ELIGIBLE_MESSAGE, HOLD_PROGRESS_SET, V4_PROJECTION_KIND, current_projection_id,
    current_projection_pred, current_qc_pred, current_v4_pred, json_object_or_null, qc_source_id,
    source_extract_pred)
from karte_summary_queries import karte_summary_block, karte_summary_current, karte_summary_row  # noqa: F401
from medication_queries import (  # noqa: F401
    CHANGE_ACTIONS, CHANGE_ACTIONS_SQL, ITEM_CONFIRMED_SQL, JSON_OBJECT_SQL, MED_ACTIONS, MED_CAPABILITY_PATTERNS,
    MED_NOT_CAPABILITY_SQL, MED_PATIENT_CURRENT_SQL, TRANSITION_EVENTS_SQL, iter_period_ends,
    med_capability_evidence, med_is_patient_current, med_period_artifacts, transition_cooccurrences)

JST = ZoneInfo("Asia/Tokyo")
DAY_S = 86400
UNKNOWN_TIME = -(2**63)
_proof_read_active = ContextVar('mcs_proof_read_active', default=False)
_INTERNAL_PROOF = '__mcs_internal_proof_v1'
_INTERNAL_LEAF_CLAIMS = '__mcs_leaf_claims_v1'
_message_reads = ContextVar('mcs_current_message_reads', default=None)
_MESSAGE_CACHE_ENTRIES = 128
_MESSAGE_CACHE_BYTES = 256 * 1024


def _message_read_stamp(db):
    cursor = db.execute('SELECT data_version,schema_version '
                        'FROM pragma_data_version,pragma_schema_version')
    try:
        row = cursor.fetchone()
        return (db.total_changes, db.in_transaction, row[0], row[1])
    finally:
        cursor.close()


class _MessageReads:
    def __init__(self, db):
        self.db = db
        self.stamp = _message_read_stamp(db)
        self.cache = {}
        self.bytes = 0

    def clear(self):
        self.db = None
        self.stamp = None
        self.cache.clear()
        self.bytes = 0

    def current(self):
        if self.stamp is None:
            return False
        try:
            stamp = _message_read_stamp(self.db)
        except BaseException:
            self.clear()
            raise
        if stamp != self.stamp:
            # A caller write, rollback/new view or DDL ends memo use for this
            # entire call. A later equal stamp never revives an older proof.
            self.clear()
            return False
        return True

    def remember(self, key, raw):
        if raw is not None and type(raw) not in (str, bytes):
            return
        values = (*key[1], raw)
        cost = sum(4 * len(value) if type(value) is str else len(value)
                   if type(value) is bytes else 0 for value in values)
        if len(self.cache) < _MESSAGE_CACHE_ENTRIES and self.bytes + cost <= _MESSAGE_CACHE_BYTES:
            self.cache[key] = raw
            self.bytes += cost


@contextmanager
def current_message_read_scope(db):
    """Share current documents only within one borrowed, bounded read snapshot."""
    if not isinstance(db, sqlite3.Connection) or _proof_read_active.get():
        yield
        return
    # Leave a row pending even for an empty table. Closing this statement ends
    # only our read anchor, never a caller transaction or progress handler.
    anchor = db.execute('SELECT message_id FROM (SELECT message_id FROM messages LIMIT 1) '
                        'UNION ALL SELECT NULL UNION ALL SELECT NULL')
    try:
        anchor.fetchone()
        scope = _MessageReads(db)
        token = _message_reads.set(scope)
        try:
            yield
        finally:
            scope.clear()
            _message_reads.reset(token)
    except BaseException:
        try:
            anchor.close()
        except sqlite3.Error:
            pass  # Preserve the original read/body failure.
        raise
    else:
        anchor.close()


def selected_artifact_proof_valid(db, artifact_id, *, inference_target=CURRENT_VERSION,
                                  material=False, adverse_review=True, allow_partial=False):
    """Check a marked extraction against its exact retained progress witness.

    ``material`` is the patient-context adoption contract: unmarked rows are
    verified too (source binding, frame references, clinical validation), and
    the witness is the material proof — thin or upgrade scheduling alone never
    invalidates it, while actionable QC and human reports still do. The
    default checks marked rows against the strict progress-complete witness
    and accepts unmarked rows without a proof (the reading before adoption
    proofs) unless a newer marked extraction exists."""
    if type(artifact_id) is not int or artifact_id <= 0:
        return False
    db.execute('SAVEPOINT selected_artifact_proof')
    try:
        row = db.execute("SELECT kind, CASE WHEN kind='extract_llm' AND ("
            "CASE WHEN json_valid(content) THEN json_type(content,'$.__mcs_internal_proof_v1') IS NOT NULL ELSE 0 END "
            "OR CASE WHEN json_valid(meta) THEN json_type(meta,'$.internal_proof_version') IS NOT NULL "
            "OR json_type(meta,'$.internal_proof_hash') IS NOT NULL ELSE 0 END) THEN 1 ELSE 0 END marked "
            "FROM artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
        if row is None:
            return False
        if row['kind'] == 'extract_llm':
            newer = _newer_marked_extract('a', 'm', inference_target)
            blocked = db.execute('SELECT 1 FROM artifacts a JOIN messages m ON m.message_id=a.message_id '
                'AND (a.project_id IS NULL OR a.project_id=m.project_id) WHERE a.artifact_id=? '
                f'AND EXISTS ({newer})', (artifact_id,)).fetchone()
            if blocked:
                return False
        if not row['marked'] and not material:
            return True
        if _proof_read_active.get():
            return False
        selected = db.execute('SELECT a.content,a.meta,a.model,m.* FROM artifacts a JOIN messages m '
            'ON a.message_id=m.message_id AND (a.project_id IS NULL OR a.project_id=m.project_id) '
            'WHERE a.artifact_id=? AND a.kind=\'extract_llm\'', (artifact_id,)).fetchone()
        if selected is None:
            return False
        content, meta = strict_json(selected['content']), strict_json(selected['meta'])
        if not isinstance(content, dict) or not isinstance(meta, dict):
            return False
        if row['marked'] and (not isinstance(content.get(_INTERNAL_PROOF), dict)
                or type(meta.get('internal_proof_version')) is not int or meta['internal_proof_version'] != 1
                or not valid_hash(meta.get('internal_proof_hash'))):
            return False
        if not isinstance(selected['model'], str) or not selected['model']:
            return False
        import extract_llm
        token = _proof_read_active.set(True)
        try:
            # The partial witness keyword is only passed when requested so
            # older proof callables (and test doubles) without it still bind.
            partial_kw = {'allow_partial': True} if allow_partial else {}
            if material:
                result = extract_llm.material_proof_for_message(
                    db, selected, model=selected['model'], expected_artifact_id=artifact_id,
                    adverse_review=adverse_review, **partial_kw)
            else:
                result = extract_llm.progress_for_message(
                    db, selected, model=selected['model'], expected_artifact_id=artifact_id,
                    **partial_kw)
            return (isinstance(result, dict) and (result.get('state') == 'complete'
                    or allow_partial and result.get('partial_verified') is True))
        finally:
            _proof_read_active.reset(token)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        return False
    finally:
        db.execute('RELEASE selected_artifact_proof')

def iter_artifacts(db, kind: str, project_id: int = None,
                   message_id: int = None, *, descending: bool = False):
    """Read artifact history incrementally in the requested ID order."""
    q = "SELECT * FROM artifacts WHERE kind=?"
    params: list = [kind]
    if project_id is not None:
        q += " AND project_id=?"
        params.append(project_id)
    if message_id is not None:
        q += " AND message_id=?"
        params.append(message_id)
    order = " DESC" if descending else ""
    return db.execute(q + " ORDER BY artifact_id" + order, params)


def latest_artifact(db, kind):
    """(artifact_id, content dict) of the newest artifact of kind; (None, None) when absent, content None when unreadable."""
    row = db.execute("SELECT artifact_id, content FROM artifacts WHERE kind=? "
                     "ORDER BY artifact_id DESC LIMIT 1", (kind,)).fetchone()
    return (row["artifact_id"], loads_dict(row["content"])) if row else (None, None)


SEMANTIC_CONTROL_KIND = "semantic_control"


def paused(db, project_id: int) -> bool:
    """Return the latest semantic control state, failing closed on corruption."""
    connection = getattr(db, "db", db)
    row = connection.execute(
        "SELECT content FROM artifacts WHERE kind=? AND project_id=? "
        "ORDER BY artifact_id DESC LIMIT 1",
        (SEMANTIC_CONTROL_KIND, project_id),
    ).fetchone()
    if row is None:
        return False
    return row["content"] != "running"


def staff_directory(db, project_id=None):
    """Name -> facility directory of senders observed in MCS posts.

    One row per (sender_name, organization) pair — a person posting
    from several facilities appears once per facility, and pharmacy
    staff surface under their pharmacy name in ``organization`` (the
    sender's MCS ``stations`` list), which is what links them to the
    facility they serve. `project_id` scopes the directory to one
    patient's room; None covers every project."""
    where = "sender_name IS NOT NULL AND sender_name != ''"
    params = []
    if project_id is not None:
        where += " AND project_id=?"
        params.append(project_id)
    return db.execute(
        f"""SELECT sender_name, profession, organization,
                   COUNT(*) messages, COUNT(DISTINCT project_id) projects,
                   MIN(posted_at) first_seen, MAX(posted_at) last_seen
            FROM messages WHERE {where}
            GROUP BY sender_name, organization
            ORDER BY last_seen DESC""", params).fetchall()


def feedback_current(h: str = "h") -> str:
    """EXISTS predicate: the extract_feedback_v1 row ``h`` still pins
    its message's current extract_llm extraction — no newer extraction
    replaced it and no v4 read model became current. The card's ⚠ mark
    and the report listing share this one definition."""
    return f"""EXISTS (SELECT 1 FROM artifacts a
                   JOIN messages m ON m.message_id=a.message_id
                   WHERE a.kind='extract_llm'
                     AND a.message_id={h}.message_id
                     AND a.artifact_id=json_extract(
                       {json_or_null(h + '.content')},'$.artifact_id')
                     {current_extract_pred('a', 'm')}
                     AND {current_v4_id('m')} IS NULL)"""


def extract_feedback(db, project_id=None, limit=100):
    """Human ⚠ extraction reports, newest first — each pins the
    extract_llm artifact it judged (content: message_id, artifact_id,
    hash, field, note, actor, at). ``current`` is 1 while that artifact
    is still the message's extraction (the report awaits its one
    re-extract), 0 once a newer extraction replaced it."""
    where, params = "", []
    if project_id is not None:
        where, params = " AND h.project_id=?", [project_id]
    return db.execute(
        f"""SELECT h.artifact_id, h.project_id, h.message_id, h.content,
                   h.created_at, {feedback_current('h')} AS current
            FROM artifacts h WHERE h.kind='{EXTRACT_FEEDBACK_KIND}'{where}
            ORDER BY h.artifact_id DESC LIMIT ?""",
        [*params, limit]).fetchall()


# Incomplete thread root over alias m: the thread job's criterion (full or
# tombstoned replies), shared by the view, backup inventory and repair plan;
# not a claim about what the API's reply_count means.
REPLY_GAP = """m.parent_id IS NULL AND m.reply_count >
    (SELECT COUNT(*) FROM messages r WHERE r.project_id=m.project_id
     AND r.parent_id=m.message_id AND r.body_state IN ('full','deleted'))"""


def incomplete_reply_roots(db, project_id) -> int:
    """Thread roots whose reported reply_count exceeds the stored full or
    tombstoned replies — the thread job's criterion, not a completeness claim."""
    return db.execute(
        f"SELECT COUNT(*) FROM messages m WHERE m.project_id=? AND {REPLY_GAP}",
        (project_id,)).fetchone()[0]


def thread_reply_pairs(db, *, since=None, until=None, as_of, project_id=None):
    """One root and its earliest observed full reply, including coverage gaps.

    Root posting time defines the half-open cohort; replies are observed through
    as_of, not until. Unplaceable roots remain explicitly unplaced. A missing
    reply time sorts first so a later timed reply cannot fabricate first latency.
    IDs and raw professions are internal evidence, never aggregate output.
    """
    valid = "typeof(m.posted_at_ts)='integer' AND m.posted_at_ts>0 AND m.posted_at_ts<=253402300799"
    where, params = "m.posted_at_ts<=?", [as_of]
    if since is not None:
        where += " AND m.posted_at_ts>=?"
        params.append(since)
    if until is not None:
        where += " AND m.posted_at_ts<?"
        params.append(until)
    project = ""
    if project_id is not None:
        project = " AND m.project_id=?"
        params.append(project_id)
    return db.execute(f"""
        SELECT m.project_id, m.message_id root_id, m.sender_id root_actor,
               m.sender_type root_actor_type,
               m.profession root_profession, m.posted_at_ts root_ts,
               m.body_state root_state, m.reply_count,
               r.message_id reply_id, r.sender_id reply_actor,
               r.sender_type reply_actor_type,
               r.profession reply_profession, r.posted_at_ts reply_ts,
               (SELECT COUNT(*) FROM messages f
                WHERE f.project_id=m.project_id AND f.parent_id=m.message_id
                  AND f.body_state='full') stored_full_replies
        FROM messages m LEFT JOIN messages r ON r.message_id=(
            SELECT x.message_id FROM messages x
            WHERE x.project_id=m.project_id AND x.parent_id=m.message_id
              AND x.body_state='full'
              AND (typeof(x.posted_at_ts)!='integer' OR x.posted_at_ts<=0
                   OR x.posted_at_ts>253402300799 OR x.posted_at_ts<=?)
            ORDER BY CASE WHEN typeof(x.posted_at_ts)='integer'
                               AND x.posted_at_ts>0 AND x.posted_at_ts<=253402300799
                          THEN 1 ELSE 0 END,
                     x.posted_at_ts, x.message_id LIMIT 1)
        WHERE m.parent_id IS NULL AND m.body_state IS NOT 'deleted'
          AND (NOT ({valid}) OR m.posted_at_ts IS NULL OR ({where}))
          {project}
        ORDER BY m.message_id
        """, [as_of, *params]).fetchall()


def coverage_gaps(db) -> dict:
    """Ledger-wide fetch coverage as RECORDED — rooms marked incomplete
    (with their reason code), waiting/failed fetch jobs by kind, stored
    messages without a full body, thread roots missing replies. Empty
    lists/zeros mean nothing was recorded as incomplete, never that the
    history is gapless. Archived rooms are left out."""
    live = "SELECT project_id FROM patients WHERE COALESCE(is_archived,0)=0"
    rooms = [(r["project_id"], r["fetch_reason"] or "unrecorded")
             for r in db.execute(
                 "SELECT project_id, fetch_reason FROM patients "
                 "WHERE fetch_state='incomplete' AND COALESCE(is_archived,0)=0 "
                 "ORDER BY project_id")]
    lease_marks = ','.join('?' for _ in fetch_job_kinds.LEASE_KINDS)
    jobs = {r["kind"]: r["n"] for r in db.execute(
        f"SELECT kind, count(*) n FROM fetch_jobs WHERE state IN "
        f"('pending','failed') AND kind NOT IN ({lease_marks}) AND project_id IN ({live}) GROUP BY kind "
        "ORDER BY kind", fetch_job_kinds.LEASE_KINDS)}
    partial = db.execute(
        f"SELECT count(*) FROM messages WHERE COALESCE(body_state,'') NOT IN "
        f"('full','deleted') AND project_id IN ({live})").fetchone()[0]
    reply_gaps = db.execute(
        f"SELECT COUNT(*) FROM messages m WHERE m.project_id IN ({live}) "
        f"AND {REPLY_GAP}").fetchone()[0]
    return {"incomplete_rooms": rooms, "jobs": jobs,
            "partial_bodies": partial, "reply_gaps": reply_gaps}


def resolve_staff(db, name, project_id=None):
    """Canonical ``name（facility）`` for a free-text staff reference.

    The link materializes only when the directory resolves the name to
    exactly one facility within the scope — an ambiguous or unknown
    name is returned unchanged rather than guessing. A name already
    carrying a ``（…）`` annotation is treated as resolved so re-saves
    stay idempotent."""
    base = (name or "").strip()
    if not base or "（" in base:
        return base or None
    orgs = {r["organization"].strip() for r in staff_directory(db, project_id)
            if r["sender_name"].strip() == base and r["organization"]}
    if len(orgs) == 1:
        return f"{base}（{next(iter(orgs))}）"
    return base


def posted_epoch(posted_at: str) -> int | None:
    """Epoch seconds of a source timestamp, or None when it is unparseable."""
    if not posted_at:
        return None
    try:
        return int(datetime.fromisoformat(posted_at).timestamp())
    except (ValueError, TypeError, OverflowError):
        return None


def register_search_fold(db) -> None:
    """Make ``mcs_fold(text)`` (``search_fold``) callable in SQL on this
    connection — read-only connections included; registered once."""
    try:
        db.execute("SELECT mcs_fold('')").fetchone()
    except sqlite3.OperationalError:
        db.create_function("mcs_fold", 1, search_fold, deterministic=True)


EXTRACTION_KINDS = ("extract_v1", "extract_llm", "canonical_projection", "semantic_facts_v4")
EXTRACTION_KINDS_SQL = ",".join(f"'{kind}'" for kind in EXTRACTION_KINDS)
_LEGACY_UNSCOPED_KINDS = ("extract_v1", "extract_llm")
_CONTEXT_KINDS_IN = ",".join("?" * len(EXTRACTION_KINDS))
_CONTEXT_LEGACY_IN = ",".join("?" * len(_LEGACY_UNSCOPED_KINDS))


def _canonical_shape(content: dict) -> bool:
    for key, fields in (
            ("canonical_facts", ("fact_id", "kind", "validation_status",
                                 "workflow_status", "statement", "evidence_quote")),
            ("canonical_relations", ("left_fact_id", "right_fact_id", "type", "kind"))):
        items = content.get(key, [])
        if not isinstance(items, list):
            return False
        for item in items:
            if not isinstance(item, dict) or any(
                    item.get(field) is not None and not isinstance(item[field], str)
                    for field in fields):
                return False
            if key == "canonical_facts":
                ids = item.get("evidence_ids", [])
                if not isinstance(ids, list) or any(not isinstance(i, str) for i in ids):
                    return False
    return True



def _kind_state(rows, content_hash: str, *, engine_version=None,
                canonical=False, inference_target: str = CURRENT_VERSION) -> dict:
    """Classify one message's artifacts of one extraction kind.
    `rows` = artifact rows (newest-first) as mappings; the first valid
    hash-current non-invalidated row wins. Source invalidation is sticky:
    matching an earlier hash again never restores an invalidated result.
    Returns {"state", "artifact_id", "last_error"}."""
    saw_rows = saw_stale = saw_error = False
    current_id = None
    current_meta = None
    for r in rows:
        saw_rows = True
        try:
            meta = json.loads(r["meta"]) if isinstance(
                r["meta"], str) else r["meta"]
            content = json.loads(r["content"]) if isinstance(
                r["content"], str) else r["content"]
        except (ValueError, TypeError, RecursionError):
            continue
        if not isinstance(meta, dict) or not isinstance(content, dict):
            continue
        if canonical and not _canonical_shape(content):
            continue
        if meta.get("invalidated") not in (None, False, 0):
            saw_stale = True
            continue
        if read_version(meta) is None:
            continue
        if not is_current(meta, target=inference_target):
            saw_stale = True
            continue
        if (meta.get("error") not in (None, False, 0)
                or content.get("_error") not in (None, False, 0)):
            saw_error = True
            continue
        if engine_version is not None and meta.get("engine_version") != engine_version:
            continue
        if canonical and meta.get("projection_version") != PROJECTION_VERSION:
            saw_stale = True
            continue
        if content_hash is not None \
                and meta.get("hash") == content_hash \
                and meta.get("invalidated") in (None, False, 0):
            current_id = r["artifact_id"]
            current_meta = meta
            break
        saw_stale = True
    if current_id is not None:
        state = "current"
    elif saw_stale:
        state = "stale"
    elif not saw_rows:
        state = "pending"
    else:
        # rows exist but nothing classified — parse failures or
        # error-only results are reported as unknown, never as a
        # pretend-current read
        state = "unknown"
    return {"state": state, "artifact_id": current_id,
            "last_error": saw_error, "current_meta": current_meta}



def _artifact_proof(db, artifact_id, *, material, inference_target=CURRENT_VERSION,
                    proof_cache=None, allow_partial=False):
    """Run one exact proof, shared by the reads of the same message when a cache is given."""
    if proof_cache is None:
        return selected_artifact_proof_valid(db, artifact_id, inference_target=inference_target,
                                             material=material, allow_partial=allow_partial)
    key = (artifact_id, inference_target, material, allow_partial)
    if key not in proof_cache:
        # An interrupted proof raises before the store and is never memoized.
        proof_cache[key] = selected_artifact_proof_valid(
            db, artifact_id, inference_target=inference_target, material=material,
            allow_partial=allow_partial)
    return proof_cache[key]


def extraction_kind_map(art_rows, content_hash, *,
                        inference_target: str = CURRENT_VERSION, db=None,
                        material: bool = False, proof_cache=None, allow_partial=False) -> dict:
    by_kind: dict = {}
    for kind in EXTRACTION_KINDS:
        kind_rows = [r for r in art_rows if r["kind"] == kind]
        st = _kind_state(kind_rows, content_hash,
                         inference_target=inference_target,
                         engine_version=4 if kind == "semantic_facts_v4" else None,
                         canonical=kind in ("canonical_projection", "semantic_facts_v4"))
        entry = {"state": st["state"],
                 "artifact_id": st["artifact_id"]}
        if (db is not None and kind == 'extract_llm' and entry['state'] == 'current'
                and not _artifact_proof(db, entry['artifact_id'],
                                        inference_target=inference_target,
                                        material=material, proof_cache=proof_cache,
                                        allow_partial=allow_partial)):
            entry.update(state='unknown', artifact_id=None, _proof_unverified=True)
        if st["last_error"]:
            entry["last_error"] = True
        cm = st.get("current_meta") or {}
        if kind == "extract_llm" and entry.get("state") == "current":
            import extract_quality
            partial = extract_quality.completeness_repair_exhausted(cm)
            if partial is not None:
                entry["partial"] = partial
        if cm.get("engine_version") is not None:
            # T18: version-pinned readers can tell a v4 PASS row
            # from a legacy current without parsing content
            entry["engine_version"] = cm["engine_version"]
        by_kind[kind] = entry
    return by_kind



def _context_inputs(db, message, *, by_kind=None, art_rows=None, material=False,
                    allow_partial=False):
    """(art_rows, by_kind, body) for a full-body message, or None when it has no body."""
    if message.get("body_state") not in (None, "full"):
        return None
    if art_rows is None:
        art_rows = db.execute(
            "SELECT artifact_id,kind,content,meta FROM artifacts "
            "WHERE (project_id=? OR (project_id IS NULL AND kind IN (" + _CONTEXT_LEGACY_IN + ")))"
            " AND message_id=? AND kind IN (" + _CONTEXT_KINDS_IN + ") "
            "ORDER BY artifact_id DESC",
            (message["project_id"], *_LEGACY_UNSCOPED_KINDS, message["message_id"],
             *EXTRACTION_KINDS)).fetchall()
    if by_kind is None:
        by_kind = extraction_kind_map(art_rows, message["content_hash"], db=db,
                                      material=material, allow_partial=allow_partial)
    body = message.get("body_text")
    if body is None:
        row = db.execute("SELECT body_text FROM messages WHERE project_id=? AND message_id=?",
                         (message["project_id"], message["message_id"])).fetchone()
        body = row[0] if row else None
    if not isinstance(body, str) or not body:
        return None
    return art_rows, by_kind, body


def _selected_context_documents(art_rows, by_kind):
    """The stored context documents a source reads: extract_v1, extract_llm and one audited addition."""
    def document(artifact_id):
        row = next((r for r in art_rows if r["artifact_id"] == artifact_id), None)
        return json.loads(row["content"]) if row is not None else None

    documents = [document(by_kind[kind]["artifact_id"]) for kind in ("extract_v1", "extract_llm")]
    # A v4 worker fences legacy LLM writes; read its audited additive context.
    for kind in ("semantic_facts_v4", "canonical_projection"):
        entry = by_kind.get(kind, {})
        if entry.get("state") == "current":
            documents.append(document(entry["artifact_id"]))
            break
    else:
        documents.append(None)
    return documents


def source_patient_context(db, message, *, by_kind=None, art_rows=None,
                           material=False, allow_partial=False):
    """Read source-bound context independently of canonical extraction precedence."""
    inputs = _context_inputs(db, message, by_kind=by_kind, art_rows=art_rows,
                             material=material, allow_partial=allow_partial)
    if inputs is None:
        return []
    art_rows, by_kind, body = inputs
    v1, llm, addition = _selected_context_documents(art_rows, by_kind)
    items = merged_context(v1, llm, body)
    if addition is not None:
        items = merged_context({"patient_context": items}, addition, body)
    return items


def _scan_item(item):
    detail_keys = ("key", "value", "evidence", "refers_to")
    value = {key: item.get(key) for key in ("category", "text", "evidence", "subject")}
    if item.get("origin") == "explicit_heading":
        value["origin"] = "explicit_heading"
    details = item.get("details")
    if details:
        # Detail order reaches the scan's fact assertions, so it is kept.
        value["details"] = ([{key: d.get(key) for key in detail_keys if key in d}
                             if isinstance(d, dict) else d for d in details]
                            if isinstance(details, list) else details)
    return value


def context_items_signature(groups):
    """Bind the context items a scan reads, never the artifact, model or version that stored them.

    ``groups`` lists item lists in reading order (a missing document is
    ``None``). Each item is reduced to the fields the scan and its fact
    projection read, so retry bookkeeping or extra model fields never move it."""
    from patient_context_plan import source_digest
    return source_digest(["patient-context-scan-items/1", [
        [_scan_item(item) for item in (group if isinstance(group, list) else []) if isinstance(item, dict)]
        for group in groups]])


def derived_summaries_signature(summaries):
    """Bind the supplemental summaries by the kind and text the scan sends, not by artifact."""
    from patient_context_plan import source_digest
    return source_digest(["patient-context-scan-summaries/1",
                          [[summary["kind"], summary["text"]] for summary in summaries]])


def extraction_input_signature(content, meta, model="") -> str:
    """Bind adopted content and its contract without retry bookkeeping;
    the ``integrity`` record stays inside the signed input."""
    document = loads_dict(content) if isinstance(content, str) else content
    metadata = loads_dict(meta) if isinstance(meta, str) else meta
    if not isinstance(document, dict) or not isinstance(metadata, dict):
        raise ValueError("extraction_input_invalid")
    volatile = {"attempts", "auto_retry", "next_try", "config_generation",
                "generated_at", "fetched_at", "upgrade", "reprojected_from"}
    return payload_hash([document, model,
                         {key: value for key, value in metadata.items() if key not in volatile}])


def extraction_consumer_content(content):
    """Hide internal extraction proofs while retaining the stored clinical content."""
    document = loads_dict(content)
    if document is not None and (_INTERNAL_PROOF in document or _INTERNAL_LEAF_CLAIMS in document):
        document.pop(_INTERNAL_PROOF, None)
        document.pop(_INTERNAL_LEAF_CLAIMS, None)
        return json.dumps(document, ensure_ascii=False)
    return content


def current_extraction_blobs(db, project_id: int) -> dict:
    """Read all current per-message extraction blobs for one project on borrowed db.

    No connection, transaction or display limit is owned here. Missing artifacts
    remain absent; projection/current predicates preserve source binding.
    """
    db.execute('SAVEPOINT current_extraction_blobs')
    try:
        candidates = {}
        for a in db.execute(f"""
          SELECT a.message_id, a.kind, a.content, a.artifact_id FROM artifacts a
          JOIN messages m ON m.message_id=a.message_id
          WHERE m.project_id=? AND a.kind IN ({EXTRACTION_KINDS_SQL})
            {current_extract_pred()}
            AND (a.kind IN ('extract_v1','extract_llm')
                 OR (1=1 {current_fact_pred()}))
          ORDER BY a.artifact_id
        """, (project_id,)):
            candidates.setdefault(a['message_id'], {})[a['kind']] = (a['artifact_id'], a['content'])
        arts = {}
        for mid, kinds in candidates.items():
            for kind, (artifact_id, content) in kinds.items():
                if kind == 'extract_llm' and not selected_artifact_proof_valid(db, artifact_id):
                    continue
                arts.setdefault(mid, {})[kind] = extraction_consumer_content(content)
        return arts
    finally:
        db.execute('RELEASE current_extraction_blobs')


def decode_current_extractions(blobs: dict):
    """(v1, lm, llm, has_fact_source) for one message's current artifacts.

    semantic_facts_v4 (T18) shadows canonical_projection, which shadows
    extract_llm for the same message (a hash-current extract_llm row is
    kept in blobs only so its reply can be read below)."""
    llm_blob = blobs.get("extract_llm")
    has_fact_source = False
    llm = None
    try:
        v1 = json.loads(blobs["extract_v1"]) \
            if "extract_v1" in blobs else {}
        lm_blob = blobs.get("semantic_facts_v4") \
            or blobs.get("canonical_projection") \
            or llm_blob
        lm = json.loads(lm_blob) if lm_blob else {}
        has_fact_source = (lm_blob is not None and isinstance(lm, dict)
                           and not lm.get("_error"))
        if lm_blob is not None and lm_blob is llm_blob:
            llm = lm    # one decode per unshadowed extract_llm row
    except (ValueError, TypeError, RecursionError):
        v1 = lm = {}
    if not isinstance(v1, dict):
        v1 = {}
    if not isinstance(lm, dict):
        lm = {}
    if lm.get("_error"):
        lm = {}
    if not isinstance(llm, dict):
        llm = loads_dict(llm_blob) or {}
    return v1, lm, llm, has_fact_source



def source_patient_mentions(db, project_id: int) -> list[dict]:
    """Read as-written medication/symptom mentions without display decoration.

    Uses the caller's same snapshot/TX with no cap, writes or close. Rules only
    supplement names absent from the chosen fact generation and stay unverified;
    an empty result proves no clinical absence or acquisition completeness.
    """
    from mcs_util import locate_quote_span
    arts = current_extraction_blobs(db, project_id)
    posts = {r[0]: (r[1], r[2], r[3]) for r in db.execute(
        "SELECT message_id, posted_at_ts, content_hash, body_text FROM messages WHERE project_id=? AND (body_state IS NULL OR body_state='full')",
        (project_id,))}

    def dicts(value):
        return [item for item in value if isinstance(item, dict)] \
            if isinstance(value, list) else []

    out = []
    for mid, blobs in arts.items():
        if mid not in posts:
            continue
        v1, lm, _, _ = decode_current_extractions(blobs)
        rows = [("medications", x.get("name"), x) for x in dicts(lm.get("meds"))]
        rows += [("symptoms", x.get("text"), x) for x in dicts(lm.get("symptoms"))]
        named = {text for _, text, _ in rows}
        rows += [("medications", x.get("name"), {**x, "unverified": True})
                 for x in dicts(v1.get("medications")) if x.get("name") not in named]
        rows += [("symptoms", x, {"unverified": True}) for x in v1.get("symptoms") or []
                 if isinstance(x, str) and x not in named]
        for category, text, item in rows:
            if not isinstance(text, str) or not text:
                continue
            body = posts[mid][2] or ""
            quote = item.get("evidence")
            span = item.get("evidence_span")
            if isinstance(item.get("span"), dict):
                span = [item["span"].get("start"), item["span"].get("end")]
            explicit = span is not None
            if explicit:
                if (not isinstance(span, (tuple, list)) or len(span) != 2
                        or any(type(n) is not int for n in span) or not isinstance(quote, str)
                        or not 0 <= span[0] < span[1] <= len(body) or body[span[0]:span[1]] != quote):
                    span = None
            elif isinstance(quote, str) and quote:
                span = locate_quote_span(body, quote)
            else:
                # A name mention is not proof of dose/status. Keep the
                # candidate and source context, without borrowing the body
                # as evidence for every different fact in the post.
                quote = text
                span = locate_quote_span(body, text)
            mention = {k: item[k] for k in ("dose", "freq", "route", "prn", "action", "status", "negated",
                        "unverified", "onset", "duration", "severity", "time_text", "measured_on", "condition", "refers_to") if k in item}
            if span is None or not isinstance(item.get("evidence"), str):
                mention["unverified"] = True
            out.append({"category": category, "text": text, "quote": quote if span is not None else "",
                        "evidence": quote if span is not None else "", "evidence_span": list(span) if span is not None else None,
                        "reference_context": {"text": body, "span": [0, len(body)]},
                        "subject": item.get("subject") or "unspecified", "mention": mention,
                        "message_id": mid, "content_hash": posts[mid][1], "posted_at_ts": posts[mid][0]})
    return out


def current_message_artifact_query(*, facts=False, mid="?", field="content"):
    """Build the shared per-message current extraction/fact content read."""
    if field not in ('content', 'artifact_id'):
        raise ValueError('current_artifact_field_invalid')
    if facts:
        where = (
            f"a.message_id={mid} AND a.kind IN ({FACT_KINDS_SQL}) "
            "AND m.body_state IS NOT 'deleted' "
            "AND CASE WHEN json_valid(a.content) THEN "
            "json_type(a.content)='object' ELSE 0 END "
            f"{current_fact_pred('a', 'm')}")
    else:
        where = f"a.kind=? AND a.message_id={mid} {current_extract_pred()}"
    return (f"SELECT a.{field} FROM artifacts a JOIN messages m "
            "ON m.message_id=a.message_id WHERE " + where +
            " ORDER BY a.artifact_id DESC LIMIT 1")



def current_message_extract_meta(db, kind: str, mid: int) -> dict | None:
    """Read metadata for the same current extraction artifact current_message_extract selects."""
    row = db.execute(current_message_artifact_query(facts=False, field='artifact_id'),
                     (kind, mid)).fetchone()
    if row is None or not selected_artifact_proof_valid(db, row[0]):
        return None
    selected = db.execute('SELECT meta FROM artifacts WHERE artifact_id=?', (row[0],)).fetchone()
    return loads_dict(selected[0]) if selected else None


def current_message_extract_version(db, kind: str, mid: int) -> int | None:
    """The integer extraction generation of the current extraction artifact, when recorded."""
    meta = current_message_extract_meta(db, kind, mid)
    return meta.get('extract_version') if isinstance(meta, dict) and type(meta.get('extract_version')) is int else None


def current_message_extract(db, kind: str, mid: int) -> dict | None:
    """Read one current message extraction document, distinct from global latest IDs."""
    return _current_message_document(db, (kind, mid), facts=False)


def _current_message_document(db, params, *, facts):
    scope = _message_reads.get()
    if (scope is not None and scope.db is db and not _proof_read_active.get()
            and ((facts and len(params) == 1 and type(params[0]) is int)
                 or (not facts and len(params) == 2
                     and type(params[0]) is str and type(params[1]) is int))
            and scope.current()):
        key = (facts, params)
        try:
            if key in scope.cache:
                return _message_document(scope.cache[key])
            raw = _current_message_content(db, params, facts=facts)
            document = _message_document(raw)
            if scope.current():
                scope.remember(key, raw if document is not None else None)
            return document
        except BaseException:
            scope.clear()
            raise
    try:
        db.execute('SAVEPOINT current_message_document')
        try:
            return _message_document(_current_message_content(db, params, facts=facts))
        finally:
            db.execute('RELEASE current_message_document')
    except BaseException:
        if scope is not None and scope.db is db:
            scope.clear()
        raise


def _current_message_content(db, params, *, facts):
    row = db.execute(current_message_artifact_query(facts=facts, field='artifact_id'), params).fetchone()
    if row is None or not selected_artifact_proof_valid(db, row[0]):
        return None
    selected = db.execute('SELECT content FROM artifacts WHERE artifact_id=?', (row[0],)).fetchone()
    return selected['content'] if selected else None


def _message_document(raw):
    document = loads_dict(raw) if raw is not None else None
    if document is not None:
        document.pop(_INTERNAL_PROOF, None)
        document.pop(_INTERNAL_LEAF_CLAIMS, None)
    return document



def current_message_facts(db, mid: int) -> dict | None:
    """Newest usable fact artifact for a message — a hash-current
    ``canonical_projection`` shadows ``extract_llm`` (the same
    ``current_fact_pred`` shadow rule every consumer shares); when the
    projection is stale, invalidated, or absent the legacy extraction
    is read instead — never the other way around."""
    return _current_message_document(db, (mid,), facts=True)



def message_urgency_source(db, mid: int):
    """Read body state and patient identity on the caller's same connection."""
    columns = {column[1] for column in db.execute("PRAGMA table_info(patients)")}
    name = "p.patient_name" if "patient_name" in columns else "NULL"
    kind = "p.project_type" if "project_type" in columns else "NULL"
    return db.execute(f"SELECT m.body_text,m.body_state,{name} patient_name,{kind} project_type FROM messages m "
                     "LEFT JOIN patients p ON p.project_id=m.project_id WHERE m.message_id=?", (mid,)).fetchone()



def current_message_urgency_qc(db, mid: int):
    """Read newest source-bound urgency audit without owning a transaction."""
    row = db.execute(
        "SELECT q.content FROM artifacts q"
        " JOIN messages m ON m.message_id=q.message_id"
        " WHERE q.kind='extract_qc' AND q.message_id=?"
        f" {current_extract_pred('q', 'm')}"
        f" AND json_extract({json_or_null('q.meta')},"
        "'$.source_artifact_id')="
        "  (SELECT MAX(a.artifact_id) FROM artifacts a"
        "   JOIN messages m2 ON m2.message_id=a.message_id"
        "   WHERE a.kind='extract_llm' AND a.message_id=q.message_id"
        f"   {current_extract_pred('a', 'm2')})"
        " ORDER BY q.artifact_id DESC LIMIT 1", (mid,)).fetchone()
    return loads_dict(row["content"]) if row else None


def patient_context_scope(db, pid):
    """Read the patient's nonsecret source scope on a borrowed connection."""
    row = db.execute("SELECT project_id,project_type,karte_id,is_archived,fetch_state,fetch_reason "
                     "FROM patients WHERE project_id=?", (pid,)).fetchone()
    return dict(row) if row else None


def attachment_context_items(document, source):
    """Seed context with separately validated clinical mentions and their exact source quotes."""
    from attachment_observation_seeds import seeds as observation_seeds
    from patient_context_projection import clinical_state_fact

    body = source["body_text"]
    seeds = observation_seeds(document, source)
    for field, category, target in (("meds", "medications", "medication_management"),
                                    ("symptoms", "symptoms", "symptoms")):
        entries = document.get(field)
        if not isinstance(entries, list):
            continue
        for item in entries:
            if (not isinstance(item, dict) or item_unverified(item)
                    or item.get("subject") not in ("patient", "family", "other")):
                continue
            fact = clinical_state_fact(source, item, category, source="attachment_ocr")
            if not fact or not fact.get("evidence_span") or fact["temporal"].get("unknown"):
                continue
            seeds.append({"category": target, "text": fact["evidence"], "evidence": fact["evidence"],
                          "subject": item["subject"], "details": fact["details"]})
    return merged_context(document, {"patient_context": seeds}, body)


def _attachment_ocr_keys(db, pid, mid):
    from attachment_ocr import current

    params = (pid, mid) if mid is not None else (pid,)
    for row in db.execute(
            "SELECT a.attachment_id FROM attachments a JOIN messages m ON m.message_id=a.message_id "
            "WHERE m.project_id=? " + ("AND m.message_id=? " if mid is not None else "")
            + "ORDER BY m.message_id,a.attachment_id", params):
        document = current(db, row["attachment_id"], project_id=pid)
        if document is not None:
            for page in document["pages"]:
                yield f"attachment_ocr:{document['artifact_id']}:{page['page']}"


def attachment_ocr_sources(db, pid, *, mid=None, hydrate=True, cfg=None):
    """Read current attachment pages as distinct sources without attributing them to a sender."""
    import original_source_keys
    import attachment_extraction
    from snapshot_access import table_exists

    if (cfg is not None and not (isinstance(cfg.get("attachment_ocr"), dict)
            and cfg["attachment_ocr"].get("enabled") is True)):
        return
    if not table_exists(db, "attachments"):
        return
    external = isinstance(mid, str)
    if external and (not original_source_keys.valid(mid)
                     or original_source_keys.parse(mid)[0] != "attachment_ocr"):
        return
    keys = (mid,) if external else _attachment_ocr_keys(db, pid, mid)
    for key in keys:
        record = original_source_keys.source(db, pid, key)
        if record is None:
            continue
        analysis = (None if record["empty"] else
                    attachment_extraction.current(db, pid, key, **({"cfg": cfg} if cfg is not None else {})))
        ready = bool(analysis and analysis.get("ready") is True)
        # Readiness is signed on its own: ready with no items differs from pending.
        record["extraction_ready"] = record["empty"] or ready
        summaries, items = [], []
        if ready:
            text = analysis["document"].get("summary")
            if isinstance(text, str) and text.strip():
                summaries.append({"kind": "attachment_extract_" + analysis["stage"],
                                  "artifact_id": analysis["artifact_id"], "text": text})
            items = attachment_context_items(analysis["document"], record)
        # The scan reads these items and summaries; a re-inference that
        # reproduces them keeps the source signature.
        record["extraction_sig"] = context_items_signature([items])
        record["derived_summaries"] = summaries if hydrate else []
        record["derived_summary_chars"] = sum(len(summary["text"]) for summary in summaries)
        record["derived_summary_sig"] = derived_summaries_signature(summaries)
        record["items"] = items if hydrate else []
        if not hydrate:
            record.pop("body_text")
        yield record


def attachment_ocr_coverage(db, pid, cfg, *, mid=None, message_ids=None):
    """Distinguish excluded attachment formats from unknown or unfinished OCR work."""
    import attachment_ocr
    from snapshot_access import table_exists
    if mid is not None and (type(mid) is not int or mid <= 0):
        raise ValueError('attachment_message_invalid')
    if message_ids is not None and (mid is not None or not isinstance(message_ids, (list, tuple))
            or any(type(value) is not int or value <= 0 for value in message_ids)):
        raise ValueError('attachment_message_invalid')

    result = {"complete": True, "mode": "off", "total": 0, "eligible": 0, "excluded": 0,
              "ocr_complete": 0, "clinical_pending": 0, "pending": 0}
    if attachment_ocr.config_error(cfg):
        result.update(complete=False, mode="invalid")
    elif cfg.get("attachment_ocr", {}).get("enabled") is True:
        result["mode"] = "on"
    policy = attachment_ocr.rejection_policy(cfg)
    if policy:
        result.update(policy_binding=policy, policy_rejected=0, clinical_review="not_proven")
    identities = []
    unrecovered = 0
    if result["mode"] == "on" and table_exists(db, "attachments"):
        import attachment_extraction
        import original_source_keys
        for row in db.execute("SELECT a.attachment_id,a.state,a.sha256,a.bytes,a.downloaded_at "
                "FROM attachments a JOIN messages m ON m.message_id=a.message_id "
                "WHERE m.project_id=? AND a.state IS NOT 'withdrawn' "
                + ('AND m.message_id=? ' if mid is not None else '')
                + ('AND m.message_id IN (SELECT value FROM json_each(?)) ' if message_ids is not None else '')
                + "ORDER BY a.attachment_id",
                (pid, mid) if mid is not None else (pid, json.dumps(message_ids)) if message_ids is not None else (pid,)):
            result["total"] += 1
            document = attachment_ocr.current(db, row["attachment_id"], project_id=pid)
            status = attachment_ocr.view(db, row["attachment_id"], project_id=pid, cfg=cfg)
            state = status["state"]
            identity = [row["attachment_id"], "retained" if row["state"] in ("downloaded", "pruned") else row["state"],
                        row["sha256"], row["bytes"], row["downloaded_at"], state]
            if state in attachment_ocr.EXCLUDED_STATES:
                result["excluded"] += 1
                if state == "original_pruned":
                    # Present only when counted, so other patients keep their signature.
                    result["original_pruned"] = result.get("original_pruned", 0) + 1
                if state == "rejected_by_policy":
                    result["policy_rejected"] += 1
                    identity.extend([status["artifact_id"], status["proof"], policy])
            else:
                result["eligible"] += 1
                if document is None:
                    result["pending"] += 1
                else:
                    result["ocr_complete"] += 1
                    unrecovered += attachment_ocr.tables_unrecovered(document["pages"])
                    ready = True
                    for page in document["pages"]:
                        key = f"attachment_ocr:{document['artifact_id']}:{page['page']}"
                        analysis = None if not page["text"].strip() else attachment_extraction.current(db, pid, key, cfg=cfg)
                        page_ready = not page["text"].strip() or bool(analysis and analysis.get("ready") is True)
                        ready = ready and page_ready
                        identity.append([key, original_source_keys.binding(db, pid, key), page_ready,
                                         analysis.get("result_hash") if analysis else None])
                    result["clinical_pending"] += int(not ready)
            identities.append(identity)
        result["complete"] = not (result["pending"] or result["clinical_pending"])
    result["signature"] = payload_hash([result, identities])
    if unrecovered:
        # Shown, never signed: the count follows from the OCR document each page key already
        # binds, so it cannot reopen the patient's context scan.
        result["tables_unrecovered"] = unrecovered
    return result


def _derived_summary_proof_valid(db, row, fresh, *, material=False, proof_cache=None,
                                 allow_partial=False):
    content, meta = (loads_dict(row[3]), loads_dict(row[5])) if fresh else (None, None)
    if (not material and isinstance(content, dict) and isinstance(meta, dict)
            and _INTERNAL_PROOF not in content
            and "internal_proof_version" not in meta
            and "internal_proof_hash" not in meta):
        # The aggregate's newer-marked exclusion already proved this unmarked row.
        return True
    return _artifact_proof(db, row[1], material=material, proof_cache=proof_cache,
                           allow_partial=allow_partial)


def _context_derived_summaries(db, message, rows, cfg, *, proof_state=None,
                               material=False, proof_cache=None, allow_partial=False):
    summaries = []
    fresh = False
    fresh_checked = False
    for row in sorted(rows, key=lambda row: (row[2], row[1])):
        if row[2] not in ("extract_v1", "extract_llm"):
            continue
        if row[2] == "extract_llm":
            if not fresh_checked:
                fresh_checked = True
                if proof_state is not None and proof_state[0] is not None:
                    try:
                        fresh = _message_read_stamp(db) == proof_state[0]
                    except sqlite3.Error:
                        fresh = False
                    if not fresh:
                        # A changed, rolled-back or failed read disables the aggregate's
                        # exclusion for the rest of this generator; it never revives.
                        proof_state[0] = None
            meta = loads_dict(row[5]) or {}
            import extract_quality
            # A partially accepted extraction never contributes prose: its summary
            # may mention items the incomplete completeness proof could not confirm.
            if (allow_partial and not extract_quality.completeness_resolved(meta)
                    or not _derived_summary_proof_valid(
                        db, row, fresh, material=material, proof_cache=proof_cache,
                        allow_partial=allow_partial)):
                continue
        text = (loads_dict(row[3]) or {}).get("summary")
        if not isinstance(text, str) or not text.strip():
            continue
        summaries.append({"kind": row[2], "artifact_id": row[1], "text": text})
    if cfg is not None:
        import semantic_policy
        import semantic_send_gate
        import semantic_store
        import semantic_transport

        # An omitted mode must not resolve credentials during this borrowed read.
        scfg, errors = semantic_policy.semantic_config(cfg)
        pid, mid = message["project_id"], message["message_id"]
        root = message["parent_id"] or mid
        if (not errors and semantic_send_gate.enforce_block_reason(db, scfg, pid) is None
                and not semantic_send_gate.intake_root_held(db, pid, root)):
            with semantic_transport.config_model_scope(cfg):
                summary = semantic_send_gate.current_summary(db, pid, mid,
                    lambda: semantic_store.thread_bundle(db, pid, root, [mid]),
                    semantic_policy.policy_fingerprint(scfg))
            if summary is not None:
                text = json.dumps(summary["content"], ensure_ascii=False, sort_keys=True)
                summaries.append({"kind": "semantic_summary", "artifact_id": summary["artifact_id"], "text": text})
    return summaries, derived_summaries_signature(summaries)


def patient_context_sources(db, pid, *, hydrate=True, mid=None, cfg=None,
                            material=True, allow_partial=None):
    """Read original records with current derived summaries as supplemental inputs.

    ``material`` (default) applies the adoption proof: an exact selected
    extraction stays usable while only thin or upgrade work is scheduled.
    ``material=False`` checks marked rows against the progress-complete
    witness and accepts unmarked rows without a proof."""
    from patient_context import context_items, extract_context, project_context_items
    allow_partial = material if allow_partial is None else bool(allow_partial)
    extractions = {}
    seen = set()
    try:
        # Recording must observe each proof query; the stamp's schema PRAGMA
        # is intentionally outside its authorizer contract.
        proof_state = [_message_read_stamp(db) if db.in_transaction
                       and getattr(db, "read_witness", None) is None else None]
    except sqlite3.Error:
        proof_state = [None]
    for row in db.execute(
            "SELECT a.message_id,a.artifact_id,a.kind,a.content,a.model,a.meta FROM artifacts a "
            "JOIN messages m ON m.message_id=a.message_id WHERE m.project_id=? "
            "AND (a.project_id=? OR (a.project_id IS NULL AND a.kind IN ('extract_v1','extract_llm'))) AND a.kind IN "
            f"({EXTRACTION_KINDS_SQL}) "
            + current_extract_pred("a", "m")
            + " AND (a.kind IN ('extract_v1','extract_llm') OR (1=1 " + current_fact_pred("a", "m") + ")) "
            + ("AND m.message_id=? " if mid is not None else "")
            + "ORDER BY a.artifact_id DESC", (pid, pid, mid) if mid is not None else (pid, pid)):
        if (row[0], row[2]) in seen:
            continue
        seen.add((row[0], row[2]))
        extractions.setdefault(row[0], []).append(row)
    # The aggregate already applied current_extract_pred's newer-marked
    # exclusion; reuse it only while this connection provably sees the
    # same committed state it had before the aggregate ran.
    if proof_state[0] is not None:
        try:
            if _message_read_stamp(db) != proof_state[0]:
                proof_state[0] = None
        except sqlite3.Error:
            proof_state[0] = None
    columns = ("m.*" if hydrate else "m.message_id,m.project_id,m.content_hash,m.body_state,"
               "m.posted_at,m.posted_at_ts,m.sender_id,m.sender_name,m.parent_id,m.first_seen")
    for row in db.execute(f"SELECT {columns},length(m.body_text) AS body_length FROM messages m "
                          "WHERE project_id=? " + ("AND message_id=? " if mid is not None else "")
                          + "ORDER BY message_id", (pid, mid) if mid is not None else (pid,)):
        message = dict(row)
        rows = extractions.get(message["message_id"], [])
        # One exact proof per artifact serves both the summary and the item read.
        proof_cache = {}
        derived, derived_sig = _context_derived_summaries(db, message, rows, cfg,
                                                          proof_state=proof_state,
                                                          material=material,
                                                          proof_cache=proof_cache,
                                                          allow_partial=allow_partial)
        message["derived_summaries"] = derived if hydrate else []
        message["derived_summary_sig"] = derived_sig
        message["derived_summary_chars"] = sum(len(summary["text"]) for summary in derived)
        art_rows = list(reversed(rows))
        by_kind, documents = None, [None, None, None]
        if message.get("body_state") in (None, "full") and (message.get("body_length") or 0) > 0:
            by_kind = extraction_kind_map(art_rows, message["content_hash"], db=db,
                                          material=material, proof_cache=proof_cache,
                                          allow_partial=allow_partial)
            documents = _selected_context_documents(art_rows, by_kind)
        # The stored items the scan input is derived from; the body is bound by
        # content_hash and the derivation code by the contract's context version,
        # so the shallow read signs them without re-deriving the items.
        message["extraction_sig"] = context_items_signature(
            [(document or {}).get("patient_context") for document in documents])
        items = source_patient_context(db, message, by_kind=by_kind, art_rows=art_rows,
                                       material=material, allow_partial=allow_partial) if hydrate and by_kind is not None else []
        source = {key: message.get(key) for key in
                  ("project_id", "message_id", "content_hash", "posted_at_ts")}
        items = project_context_items(items, "detail", source)
        # Explicit headings remain usable before the ordinary extractor runs.
        items = context_items({"patient_context": items + (extract_context(message.get("body_text")) if hydrate else [])},
                              message.get("body_text"))
        extraction_partial = (by_kind or {}).get("extract_llm", {}).get("partial")
        yield {**message, "source": "chat", "items": items,
               **({"extraction_partial": extraction_partial} if isinstance(extraction_partial, dict) else {}),
               "canonical_context": any(row[2] in ("canonical_projection", "semantic_facts_v4") for row in rows)}
    if cfg is None or (isinstance(cfg.get("attachment_ocr"), dict) and cfg["attachment_ocr"].get("enabled") is True):
        yield from attachment_ocr_sources(db, pid, mid=mid, hydrate=hydrate, cfg=cfg)
    if mid not in (None, 0) and not (isinstance(mid, str) and mid.startswith("karte:")):
        return
    scope = patient_context_scope(db, pid)
    rows = db.execute("SELECT artifact_id,content,meta FROM artifacts WHERE kind='karte_summary' "
                      "AND project_id=? ORDER BY artifact_id DESC", (pid,))
    latest = True
    for row in rows:
        meta = loads_dict(row[2]) or {}
        if not scope or not karte_summary_bound(meta, scope["karte_id"]):
            continue
        source_key = "karte:" + str(row[0])
        current_record, latest = latest, False
        if isinstance(mid, str) and mid != source_key:
            continue
        source = karte_source_record(row, pid, historical=not current_record)
        yield {**source, "items": extract_context(source["body_text"]) if hydrate else []}


def patient_context_source(db, pid, key, *, cfg=None, hydrate=True):
    """Select one exact original source, distinct from its related attachment pages."""
    from patient_context_plan import source_key
    return next((source for source in patient_context_sources(db, pid, mid=key, cfg=cfg, hydrate=hydrate)
                 if source_key(source) == key), None)

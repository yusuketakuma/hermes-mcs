"""Read current extraction artifacts and feedback eligibility without adopting results."""
import hashlib
import json
import sqlite3
import sys
import time
from types import SimpleNamespace
import semantic_store
import inference_version as inference
import cloud_backlog_codes
import cloud_usage_accounting
import extract_quality
from extraction_provenance import (
    provider_strict_dict as _provider_strict_dict,
)
import extraction_refresh
import mcs_queries
import mcs_util
from mcs_queries import (ELIGIBLE_MESSAGE, EXTRACT_FEEDBACK_KIND, V4_PROJECTION_KIND,
                         current_extract_pred,
                         current_qc_pred,
                         current_v4_id, json_or_null, qc_source_id)
from mcs_util import load_config, loads_dict

from extract_llm_source_contract import (
    CLOUD_ATTEMPT_KIND,
    EXTRACT_VERSION,
    KIND,
    PATIENT_CONTEXT_VERSION,
    UPGRADE_KIND,
    _INFERENCE_VERSION,
    HOLD_EPOCH,
)

_AUTO_RETRY_SQL = ("(CASE WHEN json_type(meta,'$.auto_retry')='integer' "
                   "THEN json_extract(meta,'$.auto_retry') ELSE 0 END)")


def _current(ledger, mid: int, content_hash: str) -> bool:
    """True if a non-error artifact of the CURRENT schema version for
    this exact body already exists — guards per-write locking against a
    tick processing the same message between this process's LLM call and
    its write. Readers and writers require the exact public generation
    and source hash together."""
    return ledger.db.execute(
        f"SELECT 1 FROM artifacts a JOIN messages m ON m.message_id=a.message_id "
        f"WHERE a.kind=? AND m.message_id=? {current_extract_pred()} "
        "AND m.content_hash=? "
        f"AND json_extract({json_or_null('a.meta')},'$.extract_version')=? "
        "LIMIT 1",
        (KIND, mid, content_hash, EXTRACT_VERSION)).fetchone() is not None


def _generation(version):
    """The extraction generation a predicate reads as current (default: the running one)."""
    version = EXTRACT_VERSION if version is None else version
    if type(version) is not int or version < 0:
        raise ValueError("extract_version_invalid")
    return version


def _hold_contract(inference_version, extract_version, patient_context_version, epoch) -> str:
    return hashlib.sha256(json.dumps(
        [inference_version, extract_version, patient_context_version, epoch]).encode()).hexdigest()


def _upgrade_contract() -> str:
    """Identity an automatic hold stays valid under: the versions and the hand-raised HOLD_EPOCH."""
    return _hold_contract(_INFERENCE_VERSION, EXTRACT_VERSION, PATIENT_CONTEXT_VERSION, HOLD_EPOCH)


# Until HOLD_EPOCH alone released holds, the identity also hashed source files, so the stored
# holds carry one sha256 token per production update. All were written under these versions
# and this epoch: they stay valid while that identity is current, and end with it.
_SOURCE_HASH_ERA = _hold_contract("1.0", 11, 4, 1)
_SHA256_SQL = "length({0})=64 AND {0} NOT GLOB '*[^0-9a-f]*'"


def _hold_contract_sql(released):
    """Whether receipt ``u`` was written under the current hold identity, or (released) an older one."""
    current, stored = _upgrade_contract(), "json_extract(u.content,'$.contract')"
    if current != _SOURCE_HASH_ERA:
        return f"{stored}{'<>' if released else '='}'{current}'"
    era = "typeof({0})='text' AND ".format(stored) + _SHA256_SQL.format(stored)
    return f"({stored}<>'{current}' AND NOT ({era}))" if released else f"({stored}='{current}' OR ({era}))"


def _prior_extract(db, r):
    return db.execute(
        "SELECT a.* FROM artifacts a JOIN messages m ON a.message_id=m.message_id "
        f"WHERE a.kind=? AND m.message_id=? AND m.project_id=? AND m.content_hash=? {mcs_queries.source_extract_pred()} "
        "AND (m.body_state IS NULL OR m.body_state='full') AND length(m.body_text)>0 "
        f"AND COALESCE(json_extract({json_or_null('a.content')},'$._error'),0)=0 "
        "ORDER BY a.artifact_id DESC LIMIT 1",
        (KIND, r["message_id"], r["project_id"], r["content_hash"])).fetchone()


def _prior_identity(prior):
    return tuple(prior[key] for key in ("artifact_id", "project_id", "message_id", "content", "model", "meta"))


def _prior_matches(db, r, expected):
    """Match a caller-pinned prior artifact before dispatch or a guarded write."""
    if expected is None:
        return True
    prior = _prior_extract(db, r)
    return prior is not None and _prior_identity(prior) == expected


_PROTECTED_PRIOR_FIELDS = ("artifact_id", "kind", "project_id", "message_id",
                           "content", "model", "meta")


def _protected_prior_reference(prior, source_binding):
    """Strict reference to the pinned protected prior; not authorization."""
    if (not isinstance(prior, dict) or type(prior.get("artifact_id")) is not int
            or prior["artifact_id"] <= 0 or prior.get("kind") != KIND
            or not mcs_util.valid_hash(source_binding)):
        return None
    record = {name: prior.get(name) for name in _PROTECTED_PRIOR_FIELDS}
    return {"version": 1, "artifact_id": prior["artifact_id"],
            "identity_sha256": mcs_util.payload_hash(record),
            "source_binding": source_binding}


def _resolve_protected_prior_reference(db, r, reference):
    """Resolve a stored reference to the exact prior row, or None."""
    if (not isinstance(reference, dict)
            or set(reference) != {"version", "artifact_id", "identity_sha256", "source_binding"}
            or reference.get("version") != 1
            or type(reference.get("artifact_id")) is not int or reference["artifact_id"] <= 0
            or not mcs_util.valid_hash(reference.get("identity_sha256"))
            or not mcs_util.valid_hash(reference.get("source_binding"))
            or reference["source_binding"] != r.get("_source_binding")):
        return None
    row = db.execute(
        "SELECT * FROM artifacts WHERE artifact_id=? AND kind=? "
        "AND project_id=? AND message_id=?",
        (reference["artifact_id"], KIND, r["project_id"], r["message_id"])).fetchone()
    if row is None:
        return None
    record = {name: row[name] for name in _PROTECTED_PRIOR_FIELDS}
    meta = mcs_util.loads_dict(row["meta"])
    content = mcs_util.loads_dict(row["content"])
    body = r.get("body_text")
    if (mcs_util.payload_hash(record) != reference["identity_sha256"]
            or not isinstance(meta, dict) or meta.get("hash") != r.get("content_hash")
            or not isinstance(content, dict) or not isinstance(body, str)
            or not extract_quality.protected_assertions(content, body)):
        return None
    return row


def _protected_prior_current(db, r):
    """The pinned protected prior still resolves under the live source."""
    ref = r.get("_protected_prior_ref")
    return ref is None or _resolve_protected_prior_reference(db, r, ref) is not None


def _hold_sql(*, human=False, released=False, version=None, include_protected=True):
    """Source-bound private receipts; a fresh human report bypasses automatic holds.
    ``released`` matches the same receipt minted under an older hold identity;
    ``version`` changes only the target generation, not the running code's contract."""
    version = _generation(version)
    prior = ("c.artifact_id" if human else "(SELECT p.artifact_id FROM artifacts p "
        "JOIN messages pm ON pm.message_id=p.message_id "
        f"WHERE p.kind='{KIND}' AND pm.message_id=m.message_id "
        + mcs_queries.source_extract_pred("p", "pm")
        + " AND (pm.body_state IS NULL OR pm.body_state='full') AND length(pm.body_text)>0 "
        + f"AND COALESCE(json_extract({json_or_null('p.content')},'$._error'),0)=0 "
        + "ORDER BY p.artifact_id DESC LIMIT 1)")
    reason = ("json_extract(u.content,'$.reason')='human_failed' "
              "AND json_extract(u.content,'$.feedback_id')=h.artifact_id" if human else
              ("json_extract(u.content,'$.reason') IN ('protected_loss','qc_failed')" if include_protected
               else "json_extract(u.content,'$.reason')='qc_failed'"))
    return f"""SELECT 1 FROM artifacts u WHERE u.kind='{UPGRADE_KIND}'
        AND u.project_id=m.project_id AND u.message_id=m.message_id
        AND CASE WHEN json_valid(u.content) AND json_valid(u.meta) THEN
            json_extract(u.content,'$.state')='held_prior'
            AND json_extract(u.content,'$.hash')=m.content_hash
            AND json_type(u.content,'$.prior_artifact_id')='integer'
            AND json_extract(u.content,'$.prior_artifact_id')={prior}
            AND json_extract(u.content,'$.target_version')={version}
            AND {_hold_contract_sql(released)}
            AND {inference.current_meta_pred('u.meta', target=_INFERENCE_VERSION)}
            AND COALESCE(json_extract(u.meta,'$.invalidated'),0)=0
            AND {reason} ELSE 0 END"""


def _verify_created_artifact_tx(db, artifact_id, *, kind, project_id, message_id,
                                content, model, meta, created_at):
    """Verify the new row on the borrowed writer transaction after triggers."""
    if (not db.in_transaction or type(artifact_id) is not int or db.execute(
            "SELECT 1 FROM artifacts WHERE artifact_id=? AND kind IS ? AND project_id IS ? "
            "AND message_id IS ? AND content IS ? AND model IS ? AND meta IS ? AND created_at IS ?",
            (artifact_id, kind, project_id, message_id, content, model, meta, created_at)).fetchone() is None):
        raise RuntimeError("extract_insert_unverified")


def _commit_rejected(r, reason):
    """Return the unchanged rejection outcome while retaining only a fixed diagnostic."""
    if isinstance(r, dict):
        if reason == "completeness":
            detail = r.get("_completeness_reject_reason")
            if type(detail) is str and detail in cloud_backlog_codes._COMPLETENESS_REJECTION_REASONS:
                reason = detail
        r["_commit_reject_reason"] = ("commit_" + reason
            if type(reason) is str and reason in cloud_backlog_codes._COMMIT_REJECTION_REASONS else "commit_rejected")
    return "rejected"


def _rerender_cards(ledger, project_id, message_id) -> None:
    """Queue the current extraction or progress on its existing source-bound card."""
    db = getattr(ledger, "db", None)
    try:
        if semantic_store.refresh_cards_allowed(db, project_id, message_id):
            extraction_refresh.refresh_extraction_cards(ledger, project_id, message_id, cfg=load_config())
    except Exception as error:
        if db is None or getattr(db, "in_transaction", True):
            raise
        # The extraction is committed and the card sweep retries its presentation.
        print(json.dumps({"event": "card_rerender_failed", "error": type(error).__name__}), file=sys.stderr)


def _thin_fact_count(raw):
    """Count with the Python thinness rules; invalid shapes get one repair."""
    document = loads_dict(raw)
    if document is None:
        return 0
    try:
        return extract_quality.thin_fact_count(document)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        # Existing SQL treated invalid shapes as zero: request at most the
        # existing single quality repair, never claim quality passed.
        return 0


def _thin_fact_count_capped(raw, limit):
    """``min(thin_fact_count, limit)`` for the pending test, which only compares below the cap."""
    document = loads_dict(raw)
    if document is None:
        return 0
    try:
        return extract_quality.thin_fact_count_capped(document, max(0, int(limit or 0)))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return 0


def _register_thin_fact_count(db):
    """Register once on a borrowed connection without changing its transaction."""
    try:
        db.execute("SELECT mcs_thin_fact_count(NULL,0)").fetchone()
    except sqlite3.OperationalError as error:
        # Missing entirely, or only the exact-count arity: (re)registering both is idempotent.
        if not ("no such function: mcs_thin_fact_count" in str(error)
                or "wrong number of arguments" in str(error)):
            raise
        db.create_function("mcs_thin_fact_count", 1, _thin_fact_count, deterministic=True)
        db.create_function("mcs_thin_fact_count", 2, _thin_fact_count_capped, deterministic=True)


# Quality re-extractions (thin and completeness alike: both write the same
# meta.thin_retried mark) stored since JST midnight, after which no further
# completeness retry is queued that day. Thin retries keep their own,
# unbounded arm; this cap only paces the completeness backlog.
_COMPLETENESS_RETRY_DAILY_MAX = 100


def _completeness_retry_sql(meta: str, artifact_id: str) -> str:
    """A locally produced artifact's ``meta`` records an unresolved completeness check while today's cap is open.

    Only an explicit per-leaf ``unresolved`` entry qualifies (dispatch_unknown
    and skipped_budget are not verification gaps). A cloud-produced result
    (meta.backend) is never replaced by a local retry. A held-prior receipt
    pinned to this artifact (``artifact_id``), under any code contract, means
    a re-extraction of it already ran and was held: the hold writes no new
    artifact, so without this test a released hold would queue it again.
    The daily count is uncorrelated and comes last: SQLite evaluates it at
    most once per statement, and only in a statement that reaches such an
    unresolved row. It walks today's rows of this kind through
    idx_artifacts_kind_created
    (tests/extract/llm/test_completeness_retry.py pins the once-per-statement cost)."""
    day = int(semantic_store._jst_day_start(time.time()))
    done = json_or_null("d.meta")
    return f"""json_extract({meta},'$.backend') IS NULL
              AND EXISTS (SELECT 1 FROM json_each({meta},'$.integrity.completeness') qe
                          WHERE json_extract(CASE WHEN qe.type='object' THEN qe.value END,'$.state')='unresolved')
              AND NOT EXISTS (SELECT 1 FROM artifacts u WHERE u.kind='{UPGRADE_KIND}'
                       AND u.message_id=m.message_id AND u.project_id=m.project_id
                       AND CASE WHEN json_valid(u.content) THEN
                           json_extract(u.content,'$.state')='held_prior'
                           AND json_type(u.content,'$.prior_artifact_id')='integer'
                           AND json_extract(u.content,'$.prior_artifact_id')={artifact_id} ELSE 0 END)
              AND (SELECT COUNT(*) FROM (SELECT 1 FROM artifacts d
                       WHERE d.kind='{KIND}' AND d.created_at >= {day}
                         AND json_extract({done},'$.thin_retried') IS NOT NULL
                       LIMIT {_COMPLETENESS_RETRY_DAILY_MAX})) < {_COMPLETENESS_RETRY_DAILY_MAX}"""


def _thin_pending_sql(db, *, version: int | None = None) -> str:
    """A current, valid, same-version artifact that needs its ONE quality re-extract.

    Two arms share the single retry: under-extraction (<2 clinical
    assertions on a >=300-char body), and a locally produced result whose
    completeness check stayed unresolved (a verification drop or a missed
    source candidate), paced by ``_COMPLETENESS_RETRY_DAILY_MAX``. Thinness
    is recomputed from content shape so artifacts written before meta.thin
    existed qualify without a backfill. Prefilter markers are excluded: a
    no-signal row is honest, not thin. The new row carries
    meta.thin_retried so a retry that is still thin or unresolved settles
    permanently. A retry that ends held writes no new row; the completeness
    arm also treats the hold receipt as its spent retry, while the thin arm
    keeps re-running a held row once a code update releases the hold."""
    version = _generation(version)
    _register_thin_fact_count(db)
    meta = json_or_null("t.meta")
    return f"""SELECT t.artifact_id FROM artifacts t
        WHERE t.kind='{KIND}' AND t.message_id=m.message_id
          AND json_extract({meta},'$.extract_version')={version}
          AND json_extract({meta},'$.prefilter') IS NULL
          AND json_extract({meta},'$.thin_retried') IS NULL
          AND json_extract({meta},'$.human_fix') IS NULL
          AND ((length(m.body_text) >= {extract_quality._THIN_BODY_MIN}
                AND mcs_thin_fact_count(t.content, {extract_quality._THIN_FACTS_MIN}) < {extract_quality._THIN_FACTS_MIN})
               OR ({_completeness_retry_sql(meta, 't.artifact_id')}))
          {current_extract_pred('t')}
          ORDER BY t.artifact_id DESC LIMIT 1"""


def _thin_retry_content(ledger, row) -> str | None:
    """Read the pinned thin source under its message, project and hash scope."""
    source = ledger.db.execute(
        "SELECT content FROM artifacts WHERE artifact_id=? "
        "AND kind=? AND message_id=? "
        "AND (project_id=? OR project_id IS NULL) "
        "AND " + inference.current_meta_pred("meta", target=_INFERENCE_VERSION)
        + " AND json_valid(meta) AND json_extract(meta,'$.hash')=?",
        (row["thin_src"], KIND, row["message_id"], row["project_id"],
         row["content_hash"])).fetchone()
    return source["content"] if source is not None else None


def _human_flagged_sql(val: str = "h.artifact_id", *, version: int | None = None) -> str:
    """A human ⚠ report (extract_feedback_v1, card button) pinned to the
    message's CURRENT extract artifact re-pends it for exactly one
    re-extract, bypassing the no-signal prefilter. Success or failure
    replaces the current row (meta.human_fix: feedback_id, applied), so
    the report no longer pins the current row and the loop ends; a
    human_fix row is never thin-retried. Parallel to the QC
    single-retry, never gated by it."""
    return f"""SELECT {val} FROM artifacts h
        JOIN artifacts c ON c.artifact_id=json_extract(
               {json_or_null('h.content')},'$.artifact_id')
        WHERE h.kind='{EXTRACT_FEEDBACK_KIND}'
          AND h.message_id=m.message_id
          AND c.kind='{KIND}' AND c.message_id=m.message_id
          {current_extract_pred('c')}
          AND NOT EXISTS ({_hold_sql(human=True, version=version)})
        ORDER BY h.artifact_id DESC LIMIT 1"""


def _has_kind(kind: str, alias: str, project: bool = False) -> str:
    """Index-only (kind, message_id) existence probe — no JSON parsed."""
    scope = f" AND {alias}.project_id=m.project_id" if project else ""
    return (f"EXISTS (SELECT 1 FROM artifacts {alias} WHERE {alias}.kind='{kind}'"
            f" AND {alias}.message_id=m.message_id{scope})")


def pending_pred(db, *, include_thin: bool = True, version: int | None = None,
                 include_projection: bool = True, include_protected_holds: bool = True,
                 include_cloud_followup: bool = False) -> str:
    """Shared body-current extraction and quality-retry eligibility.

    Evaluated per stored message, so the JSON-heavy subqueries sit behind
    exact, index-only guards (M5): each guarded subquery itself requires
    an artifact of the probed kind for the message, so a missing guard row
    already decides it. The quality-retry subquery has no body-length
    guard: its completeness arm applies to short bodies too, so a short
    settled message reads its current artifact twice (the missing-extraction
    clause and this subquery) where it used to read it once.
    The qc_fix test runs after the settle test, which is false for most
    of a mature corpus. Boolean results are identical to the unguarded
    composition (tests/extract/llm/test_stab_pending_pred.py).

    ``include_thin=False`` is the patient-context material variant: a
    scheduled thin-quality retry does not invalidate the current
    artifact, so it must not read as pending material. Every other
    clause — missing current extraction, actionable QC flag, human
    report, held upgrade — is unchanged.

    ``version`` reads another extraction generation as the current one
    (default: the running ``EXTRACT_VERSION``, with an identical string).
    ``include_projection=False`` keeps every legacy extraction gate but does
    not let an already published v4 projection close the row.
    ``include_protected_holds=False`` likewise ignores only a protected-loss
    retention hold; adverse human/QC review stays closed. Only an explicit
    human-approved rebuild uses those variants."""
    version = _generation(version)
    thin = f"EXISTS ({_thin_pending_sql(db, version=version)})" if include_thin else "0"
    projection = (f"(NOT {_has_kind(V4_PROJECTION_KIND, 'v0', project=True)}"
                  f" OR {current_v4_id()} IS NULL)") if include_projection else "1=1"
    upgrade_gate = (f"(NOT {_has_kind(UPGRADE_KIND, 'u0', project=True)}"
                    f" OR NOT EXISTS ({_hold_sql(version=version, include_protected=include_protected_holds)}))")
    # Only an existing reservation is a cloud unit LP4 may end. The shared
    # second attempt itself may run locally without one; this arm exists only
    # to reach an open cloud attempt's replacement guard.
    cloud_owned = """EXISTS (SELECT 1 FROM artifacts cr
        WHERE cr.kind='cloud_usage_reserve'
          AND cr.message_id=m.message_id AND cr.project_id=m.project_id
          AND COALESCE(CASE WHEN json_valid(cr.meta) THEN json_extract(cr.meta,'$.route') END,
                       'reextract')='reextract')"""
    cloud_followup = (f"OR (({_qc_followup_sql(version=version, include_open=True)}) IS NOT NULL AND {cloud_owned} AND {upgrade_gate})"
                      if include_cloud_followup else "")
    return f"""{ELIGIBLE_MESSAGE}
        AND {projection}
        AND (((NOT EXISTS (SELECT 1 FROM artifacts a
                        WHERE a.kind='{KIND}' AND a.message_id=m.message_id
                          {current_extract_pred()}
                          AND json_extract({json_or_null('a.meta')},'$.extract_version')={version})
             OR ({_has_kind('extract_qc', 'q0')}
                 AND EXISTS ({_qc_flagged_sql(val="1", version=version)}))
             OR {thin})
        AND (NOT EXISTS ({_qc_fixed_sql(version=version)})
             OR EXISTS ({_qc_followup_sql(val="1", version=version)}))
        AND {upgrade_gate})
             {cloud_followup}
             OR ({_has_kind(EXTRACT_FEEDBACK_KIND, 'h0')}
                 AND EXISTS ({_human_flagged_sql(val="1", version=version)})))"""


def qc_actionable_sql(alias: str = "q") -> str:
    """Whether the audit row ``alias`` still reports unsupported items or an urgency mismatch."""
    return f"""CASE WHEN json_valid({alias}.content) THEN
           (json_type({alias}.content,'$.items')='array'
            AND EXISTS (SELECT 1 FROM json_each({alias}.content,'$.items') qi
                        WHERE qi.type='object'
                          AND json_extract(qi.value,'$.verdict')
                              ='NO_MATCH'))
           OR (json_type({alias}.content,'$.urgency')='object'
               AND json_extract({alias}.content,'$.urgency.jev') IS NOT NULL
               AND json_extract({alias}.content,'$.urgency.jev') IS NOT
                   json_extract({alias}.content,'$.urgency.extracted'))
           ELSE 0 END"""


_QC_ACTIONABLE_SQL = qc_actionable_sql("q")


def qc_fix_attempt_sql(meta: str) -> str:
    """Automatic QC re-extractions an extraction's ``meta`` records: 0, 1, 2, or NULL when unreadable.

    The first (local) feedback re-extract wrote ``qc_fix`` without an attempt,
    so a missing attempt reads as 1; either lane's second attempt records 2."""
    doc = json_or_null(meta)
    return f"""(CASE WHEN json_extract({doc},'$.qc_fix') IS NULL THEN 0
           WHEN json_type({doc},'$.qc_fix')<>'object' THEN NULL
           WHEN json_type({doc},'$.qc_fix.attempt') IS NULL THEN 1
           WHEN json_type({doc},'$.qc_fix.attempt')='integer'
                AND json_extract({doc},'$.qc_fix.attempt') IN (1,2)
             THEN json_extract({doc},'$.qc_fix.attempt') END)"""


def _qc_fixed_sql(*, version: int | None = None) -> str:
    """Rows: a current extraction of this generation that already carries a QC settle marker."""
    version = _generation(version)
    return f"""SELECT 1 FROM artifacts f
                        WHERE f.kind='{KIND}' AND f.message_id=m.message_id
                          {current_extract_pred('f')}
                          AND json_extract({json_or_null('f.meta')},'$.extract_version')={version}
                          AND json_extract({json_or_null('f.meta')},'$.qc_fix') IS NOT NULL"""


def _qc_flagged_sql(msg: str = "m", val: str = "a.artifact_id", *, version: int | None = None) -> str:
    """Scalar subquery: the extract artifact whose current Jev QC audit
    flagged unsupported items (NO_MATCH verdicts) or an urgency
    mismatch. The source pin lands on the NEWEST current extraction —
    a verdict on a superseded artifact never flags."""
    version = _generation(version)
    src = qc_source_id(msg, version=version)
    return f"""SELECT {val} FROM artifacts a
        JOIN artifacts q ON q.message_id=a.message_id
         AND q.kind='extract_qc'
         {current_qc_pred('q', msg, version=version)}
         AND q.artifact_id=(SELECT MAX(q2.artifact_id) FROM artifacts q2
             WHERE q2.kind='extract_qc'
               AND q2.message_id={msg}.message_id
               {current_qc_pred('q2', msg, version=version)})
         AND json_extract({json_or_null('q.meta')},'$.source_artifact_id')
             =a.artifact_id
         AND json_extract({json_or_null('q.content')},'$.qc')='done'
         AND ({_QC_ACTIONABLE_SQL})
        WHERE a.kind='{KIND}' AND a.artifact_id={src}
        ORDER BY q.artifact_id DESC LIMIT 1"""


def source_revision_sql(msg: str = "m") -> str:
    """The message's newest recorded source revision number (0 before any revision)."""
    return f"COALESCE((SELECT MAX(rv.seq) FROM message_revisions rv WHERE rv.message_id={msg}.message_id),0)"


def _body_at_sql(msg: str, at: str) -> str:
    """The message's body (content hash) at time ``at``: its newest revision observed by then, else NULL.

    A message without revisions had its current body from ``first_seen`` on."""
    return f"""COALESCE((SELECT rv.content_hash FROM message_revisions rv
            WHERE rv.message_id={msg}.message_id AND rv.observed_at <= {at} ORDER BY rv.seq DESC LIMIT 1),
        CASE WHEN NOT EXISTS (SELECT 1 FROM message_revisions rv WHERE rv.message_id={msg}.message_id)
                  AND {at} >= COALESCE({msg}.first_seen, 0) THEN {msg}.content_hash END)"""


def cloud_attempt_spent_sql(msg: str = "m", src: str = "qf.artifact_id") -> str:
    """Whether a stored-post cloud re-extraction already spent the message's current body.

    The limit is one attempt per post body (content hash), not one request: an
    attempt's chunks and repairs are its own requests. Every attempt record of
    the body counts (``CLOUD_ATTEMPT_KIND``, never pruned), except a QC second
    attempt still open for the flagged extraction ``src`` at the unchanged
    source revision: that one resumes its unfinished requests, and the shared
    accounting never re-sends a completed or unknown-outcome request. A
    metadata-only revision keeps the body but ends such an open attempt; an
    open record whose binding is missing, unreadable or not an integer never
    resumes. A QC
    second attempt records each of its paid requests in the request's own
    reservation transaction; any other stored-post reservation made while
    the message had this body (a send no attempt record names; an earlier
    interval of the same body counts after an edit and its revert) counts as
    well, and so does an unreadable record (one without a text hash
    included) or reservation; a readable hash of another body never counts."""
    content = json_or_null("ca.content")
    return f"""(EXISTS (SELECT 1 FROM artifacts ca
        WHERE ca.kind='{CLOUD_ATTEMPT_KIND}' AND ca.message_id={msg}.message_id
          AND (ca.project_id IS NULL OR ca.project_id={msg}.project_id)
          AND (json_type({content}) IS NOT 'object'
               OR json_type({content},'$.hash') IS NOT 'text'
               OR json_extract({content},'$.hash')={msg}.content_hash
                  AND NOT COALESCE(json_extract({content},'$.state')='open'
                           AND json_type({content},'$.source_artifact_id')='integer'
                           AND json_extract({content},'$.source_artifact_id')={src}
                           AND json_type({content},'$.revision')='integer'
                           AND json_extract({content},'$.revision')={source_revision_sql(msg)}, 0)))
      OR EXISTS (SELECT 1 FROM artifacts cr
        WHERE cr.kind='{cloud_usage_accounting.KINDS[0]}' AND cr.message_id={msg}.message_id
          AND (cr.project_id IS NULL OR cr.project_id={msg}.project_id)
          AND COALESCE(json_extract({json_or_null('cr.meta')},'$.route'),'reextract')='reextract'
          AND {_body_at_sql(msg, 'cr.created_at')}={msg}.content_hash
          AND NOT EXISTS (SELECT 1 FROM artifacts co
                WHERE co.kind='{CLOUD_ATTEMPT_KIND}' AND co.message_id={msg}.message_id
                  AND json_extract({json_or_null('co.content')},'$.reservation_id')
                      =json_extract({json_or_null('cr.meta')},'$.reservation_id'))))"""


def _open_attempt_values(db, r, path: str) -> list:
    """One field (JSON ``path``) of each open record of the row's resumable QC second attempt, oldest first.

    The record must name the row's flagged extraction and the current source
    revision as integers, so a boolean or text value never matches."""
    content = json_or_null("ca.content")
    rows = db.execute(
        f"""SELECT json_extract({content},?) FROM artifacts ca JOIN messages m ON m.message_id=ca.message_id
            WHERE ca.kind=? AND ca.project_id=? AND ca.message_id=? AND m.content_hash=?
              AND json_extract({content},'$.hash')=m.content_hash
              AND json_extract({content},'$.state')='open'
              AND json_type({content},'$.source_artifact_id')='integer'
              AND json_extract({content},'$.source_artifact_id')=?
              AND json_type({content},'$.revision')='integer'
              AND json_extract({content},'$.revision')={source_revision_sql()}
            ORDER BY ca.artifact_id""",
        (path, CLOUD_ATTEMPT_KIND, r["project_id"], r["message_id"], r["content_hash"], r.get("qc_cloud"))).fetchall()
    return [row[0] for row in rows]


def _open_attempt_contracts(db, r) -> list:
    """Pinned contracts of the row's resumable QC second attempt, one per paid request, oldest first (empty before its first).

    An open record without a readable contract reads as None."""
    return [loads_dict(value) if isinstance(value, str) else None
            for value in _open_attempt_values(db, r, "$.contract")]


def _qc_notes_digest(qc) -> str | None:
    """Digest of a flagged audit's feedback notes (``_qc_feedback``), which a QC second attempt's prompts carry."""
    if not isinstance(qc, dict) or not isinstance(qc.get("notes"), list):
        return None
    return hashlib.sha256(json.dumps(qc["notes"], ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _qc_attempt_notes_current(db, r, qc) -> bool:
    """Bind the row's QC second attempt to ``qc``'s notes (``r["_qc_notes"]``) -> whether its open records carry them.

    A saved paid answer is proven against the prompt it was sent with, which
    holds the audit notes; once a newer audit changes them, the attempt can
    neither prove its saved requests nor continue as the same attempt, so it
    sends nothing more and the extraction pass ends it (確認候補)."""
    notes = _qc_notes_digest(qc)
    r["_qc_notes"] = notes
    return notes is not None and all(value == notes for value in _open_attempt_values(db, r, "$.notes"))


def _qc_attempt_superseded(ledger, r) -> bool:
    """Whether the newest audit's notes differ from those the row's open QC second attempt started under."""
    current = _qc_notes_digest(_qc_feedback(ledger, r["qc_cloud"]))
    return current is not None and any(value != current for value in _open_attempt_values(ledger.db, r, "$.notes"))


def qc_second_terminal_sql(msg: str = "m", src: str = "qf.artifact_id") -> str:
    """Whether the body's QC second cloud attempt already reached its terminal evidence.

    A closed record is terminal whatever its outcome, except a close that only
    records replacement by local work: that close is the handoff to the shared
    second attempt, not evidence that the extraction finished. An open record is
    terminal too when it cannot resume this extraction at the current source
    revision (missing/unreadable binding included); only the matching open
    attempt is still unfinished. Records without a readable ``purpose`` never
    decide the free local second attempt."""
    content = json_or_null("ca.content")
    return f"""EXISTS (SELECT 1 FROM artifacts ca
        WHERE ca.kind='{CLOUD_ATTEMPT_KIND}' AND ca.message_id={msg}.message_id
          AND (ca.project_id IS NULL OR ca.project_id={msg}.project_id)
          AND json_extract({content},'$.purpose')='qc'
          AND json_extract({content},'$.hash')={msg}.content_hash
          AND COALESCE(json_extract({content},'$.superseded_local'),0)!=1
          AND (json_extract({content},'$.state')='closed'
               OR NOT COALESCE(json_extract({content},'$.state')='open'
                       AND json_type({content},'$.source_artifact_id')='integer'
                       AND json_extract({content},'$.source_artifact_id')={src}
                       AND json_type({content},'$.revision')='integer'
                       AND json_extract({content},'$.revision')={source_revision_sql(msg)}, 0)))"""


def qc_second_open_sql(msg: str = "m", src: str = "qf.artifact_id") -> str:
    """Whether the body's QC second cloud attempt is still open for this extraction and revision.

    Attempt records are append-only, so a close row of the same body ends the
    matching open row rather than editing it."""
    content = json_or_null("ca.content")
    closed = json_or_null("cc.content")
    return f"""EXISTS (SELECT 1 FROM artifacts ca
        WHERE ca.kind='{CLOUD_ATTEMPT_KIND}' AND ca.message_id={msg}.message_id
          AND (ca.project_id IS NULL OR ca.project_id={msg}.project_id)
          AND json_extract({content},'$.purpose')='qc'
          AND json_extract({content},'$.hash')={msg}.content_hash
          AND json_extract({content},'$.state')='open'
          AND json_type({content},'$.source_artifact_id')='integer'
          AND json_extract({content},'$.source_artifact_id')={src}
          AND json_type({content},'$.revision')='integer'
          AND json_extract({content},'$.revision')={source_revision_sql(msg)}
          AND NOT EXISTS (SELECT 1 FROM artifacts cc
              WHERE cc.kind='{CLOUD_ATTEMPT_KIND}' AND cc.message_id={msg}.message_id
                AND (cc.project_id IS NULL OR cc.project_id={msg}.project_id)
                AND json_extract({closed},'$.purpose')='qc'
                AND json_extract({closed},'$.hash')={msg}.content_hash
                AND json_extract({closed},'$.state')='closed'))"""


def _qc_followup_pred(src: str = "qf.artifact_id", *, include_open: bool = True) -> str:
    """The shared second-attempt predicate over the flagged extraction row ``qf``."""
    open_clause = "" if include_open else f"\n          AND NOT {qc_second_open_sql(src=src)}"
    return f"""{qc_fix_attempt_sql('qf.meta')}=1
          AND NOT EXISTS ({_human_flagged_sql(val="1")})
          AND NOT {qc_second_terminal_sql(src=src)}{open_clause}"""


def _qc_followup_sql(val: str = "qf.artifact_id", *, version: int | None = None,
                     include_open: bool = False) -> str:
    """Scalar subquery: the current extraction its newest audit still flags after the first QC re-extract.

    The second attempt is common work: either processing lane may perform it.
    It starts while no terminal evidence of the body's QC cloud attempt exists;
    a plain cloud send of the body does not consume this free local-capable
    attempt. A source not yet re-audited is not flagged, and an attempt-2
    marker ends the sequence. ``include_open`` only names an open cloud attempt;
    it is for the terminal-loss replacement path, never for ordinary local takeover."""
    return f"""SELECT {val} FROM artifacts qf
        WHERE qf.artifact_id=({_qc_flagged_sql(version=version)})
          AND {_qc_followup_pred(include_open=include_open)}"""


def _qc_cloud_followup_sql(val: str = "qf.artifact_id", *, version: int | None = None) -> str:
    """Scalar subquery: second-attempt rows the cloud lane may pay for.

    In addition to the shared predicate, no cloud re-extraction of this body
    may have been spent already (``cloud_attempt_spent_sql``); that per-body
    paid limit applies only at the point of a cloud send. The open second
    attempt of this extraction itself remains eligible so the cloud lane can
    resume it."""
    return f"""SELECT {val} FROM artifacts qf
        WHERE qf.artifact_id=({_qc_flagged_sql(version=version)})
          AND {_qc_followup_pred()}
          AND NOT {cloud_attempt_spent_sql()}"""


def cloud_attempt_spent_for_row(db, r, src) -> bool:
    """Whether a cloud send for row ``r`` would violate the body's paid-attempt cap."""
    if type(src) is not int:
        return True
    row = db.execute(
        f"SELECT {cloud_attempt_spent_sql('m', str(src))} FROM messages m "
        "WHERE m.message_id=? AND m.project_id IS ? AND m.content_hash=?",
        (r["message_id"], r["project_id"], r["content_hash"])).fetchone()
    return row is None or bool(row[0])


def _qc_feedback(ledger, src_artifact_id):
    """Flagged QC audit for a current extraction -> {src, qc, notes}
    for a feedback re-extract, or None when nothing actionable remains
    (the artifact vanished, or the newest audit is clean)."""
    # Same audit row _qc_flagged_sql pinned: the newest CURRENT QC of
    # this extraction generation — never an older/stale audit.
    row = ledger.db.execute(
        f"""SELECT q.artifact_id, q.content FROM artifacts q
           JOIN artifacts a ON a.artifact_id=?
           JOIN messages m ON m.message_id=a.message_id
           WHERE q.kind='extract_qc' AND q.message_id=a.message_id
             AND (q.project_id IS NULL OR q.project_id=a.project_id)
             {current_qc_pred('q', 'm', version=EXTRACT_VERSION)}
             AND CASE WHEN json_valid(q.meta) AND json_valid(q.content)
                 THEN json_type(q.content)='object'
                  AND json_extract(q.meta,'$.source_artifact_id')=a.artifact_id
                  AND json_extract(q.content,'$.qc')='done' ELSE 0 END
           ORDER BY q.artifact_id DESC LIMIT 1""",
        (src_artifact_id,)).fetchone()
    if row is None:
        return None
    try:
        c = json.loads(row["content"] or "{}")
    except (ValueError, TypeError, RecursionError):
        return None
    notes = _qc_notes(c)
    if not notes:
        return None
    return {"src": src_artifact_id, "qc": row["artifact_id"], "notes": notes}


def _qc_notes(c):
    """Derive the same bounded feedback from a checked QC document."""
    notes = []
    items = c.get("items")
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or it.get("verdict") != "NO_MATCH":
            continue
        item = it.get("item")
        if isinstance(item, dict):
            label = item.get("name") or item.get("text")
            if label is None and isinstance(item.get("vitals"), dict):
                label = ",".join(f"{vk}={vv}"
                                 for vk, vv in item["vitals"].items())
            if label is None:
                label = json.dumps(item, ensure_ascii=False)
        else:
            label = str(item)
        notes.append(f"{it.get('section')}項目「{str(label)[:80]}」"
                     "は本文に裏付けがありません")
    urg = c.get("urgency")
    if isinstance(urg, dict) and urg.get("jev") is not None \
            and urg.get("jev") != urg.get("extracted"):
        notes.append(f"緊急度は「{urg.get('jev')}」が妥当と監査されています"
                     f"(前回の抽出: {urg.get('extracted')})")
    return notes[:6]


def _compact_qc_feedback(content):
    """Keep only the audit elements that generated the bounded feedback."""
    items = []
    for item in content.get("items", []) if isinstance(content.get("items"), list) else []:
        if not isinstance(item, dict) or item.get("verdict") != "NO_MATCH":
            continue
        # Use the existing formatter to preserve its exact label semantics
        # without retaining unrelated audit fields or an unbounded item.
        note = _qc_notes({"items": [item]})[0]
        section = str(item.get("section"))
        prefix = section + "項目「"
        suffix = "」は本文に裏付けがありません"
        if not note.startswith(prefix) or not note.endswith(suffix):
            raise ValueError("extract_proof_qc_invalid")
        items.append({"section": section, "verdict": "NO_MATCH", "item": note[len(prefix):-len(suffix)]})
        if len(items) == 6:
            break
    compact = {"qc": "done", "items": items}
    urgency = content.get("urgency")
    if len(items) < 6 and isinstance(urgency, dict) and urgency.get("jev") is not None:
        compact["urgency"] = {"jev": urgency.get("jev"), "extracted": urgency.get("extracted")}
    if _qc_notes(compact) != _qc_notes(content):
        raise ValueError("extract_proof_qc_invalid")
    return compact


def _snapshot_repair_qc(db, r):
    """Freeze the selected current audit before its source is replaced."""
    src = r.get("qc_src")
    if src is None:
        return None
    prior = _prior_extract(db, r)
    qc = _qc_feedback(SimpleNamespace(db=db), src)
    if prior is None or prior["artifact_id"] != src or qc is None:
        raise ValueError("extract_proof_qc_changed")
    row = db.execute("SELECT * FROM artifacts WHERE artifact_id=? AND kind='extract_qc'",
                     (qc["qc"],)).fetchone()
    if row is None or row["message_id"] != r["message_id"] or row["project_id"] not in (None, r["project_id"]):
        raise ValueError("extract_proof_qc_changed")
    source_meta, audit_meta, audit = (_provider_strict_dict(prior["meta"]),
                                      _provider_strict_dict(row["meta"]), _provider_strict_dict(row["content"]))
    if source_meta is None or audit_meta is None or audit is None:
        raise ValueError("extract_proof_qc_invalid")
    result = {"source_id": src, "source_binding": r["_source_binding"], "source_project_id": prior["project_id"],
              "source_message_id": prior["message_id"], "source_model": prior["model"],
              "source_content_hash": mcs_util.payload_hash(prior["content"]),
              "source_meta": {key: source_meta.get(key) for key in ("hash", "extract_version", inference.VERSION_KEY)},
              "audit_id": row["artifact_id"], "audit_project_id": row["project_id"],
              "audit_message_id": row["message_id"], "audit_content": _compact_qc_feedback(audit),
              "audit_meta": {key: audit_meta.get(key) for key in
                             ("hash", "extract_version", inference.VERSION_KEY, "source_artifact_id")}}
    if _repair_qc_snapshot_feedback(r, result) != qc:
        raise ValueError("extract_proof_qc_invalid")
    return result


def _repair_qc_snapshot_feedback(r, snapshot):
    try:
        keys = {"source_id", "source_binding", "source_project_id", "source_message_id", "source_model", "source_content_hash",
                "source_meta", "audit_id", "audit_project_id", "audit_message_id", "audit_content", "audit_meta"}
        if not isinstance(snapshot, dict) or set(snapshot) != keys:
            return None
        sm, qm, content = snapshot["source_meta"], snapshot["audit_meta"], snapshot["audit_content"]
        if (type(snapshot["source_id"]) is not int or type(snapshot["audit_id"]) is not int
                or snapshot["source_id"] <= 0 or snapshot["audit_id"] <= snapshot["source_id"]
                or not isinstance(r.get("_source_binding"), str) or snapshot["source_binding"] != r["_source_binding"]
                or snapshot["source_project_id"] not in (None, r["project_id"])
                or snapshot["audit_project_id"] not in (None, r["project_id"])
                or snapshot["source_message_id"] != r["message_id"] or snapshot["audit_message_id"] != r["message_id"]
                or not isinstance(snapshot["source_model"], str) or not mcs_util.valid_hash(snapshot["source_content_hash"])
                or not isinstance(sm, dict) or not isinstance(qm, dict) or not isinstance(content, dict)
                or sm.get("hash") != r["content_hash"] or qm.get("hash") != r["content_hash"]
                or sm.get("extract_version") != EXTRACT_VERSION or qm.get("extract_version") != EXTRACT_VERSION
                or not inference.is_current(sm, target=_INFERENCE_VERSION)
                or not inference.is_current(qm, target=_INFERENCE_VERSION)
                or qm.get("source_artifact_id") != snapshot["source_id"] or content.get("qc") != "done"):
            return None
        notes = _qc_notes(content)
        return {"src": snapshot["source_id"], "qc": snapshot["audit_id"], "notes": notes} if notes else None
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return None


# KIND and EXTRACT_VERSION are inlined, not bound: artifacts has partial
# indexes on kind, so a bound kind makes SQLite re-prepare the (very large)
# selection statement on every execution.
_ERROR_ROWS_SQL = f"""FROM artifacts e WHERE e.message_id=m.message_id AND e.kind='{KIND}'
        AND {inference.current_meta_pred("e.meta", target=_INFERENCE_VERSION)}
        AND CASE WHEN json_valid(e.meta)
                 THEN json_extract(e.meta,'$.error')=1
                  AND COALESCE(json_extract(e.meta,'$.invalidated'),0)=0
                  AND COALESCE(json_extract(e.meta,'$.extract_version'),0)={EXTRACT_VERSION}
                  AND json_extract(e.meta,'$.hash')=m.content_hash
                  AND (e.project_id IS NULL OR e.project_id=m.project_id)
                  AND m.body_state IS NOT 'deleted'
                  AND (json_type(e.meta,'$.attempts') IS NULL OR
                    (json_type(e.meta,'$.attempts')='integer' AND json_extract(e.meta,'$.attempts')>=0))
                 ELSE 0 END"""


def _retry_budget_sql() -> str:
    """Shared selection/progress boundary; waiting does not mean exhausted."""
    return f"""NOT EXISTS (SELECT 1 FROM artifacts e WHERE e.kind='{KIND}' AND e.message_id=m.message_id
          AND {inference.current_meta_pred('e.meta', target=_INFERENCE_VERSION)}
          AND CASE WHEN json_valid(e.meta) THEN json_extract(e.meta,'$.error')=1
            AND COALESCE(json_extract(e.meta,'$.invalidated'),0)=0
            AND COALESCE(json_extract(e.meta,'$.extract_version'),0)={EXTRACT_VERSION}
            AND json_extract(e.meta,'$.hash')=m.content_hash
            AND (e.project_id IS NULL OR e.project_id=m.project_id)
            AND m.body_state IS NOT 'deleted'
            AND json_type(e.meta,'$.attempts')='integer'
            AND json_extract(e.meta,'$.attempts')>=5 ELSE 0 END)"""

"""Project authorized patient timelines from an existing published local snapshot."""
import base64
import binascii
import json
import math
import re
import sqlite3
import threading
import time

from mcs_contract import project_url
from mcs_queries import UNKNOWN_TIME, register_search_fold
from mcs_util import search_fold
from message_metadata import flags
from notify_render import (PROCESSING_STATUS_LABELS, SUMMARY_EMPTY_LABELS, URGENCY_PLAIN, patient_heading,
                           project_identity, summary_empty_state)
from self_identity import is_self_message
from snapshot_access import table_exists
from stamp_contract import STAMP_EMOJI
from stamp_format import self_stamps, stamp_counts, thread_stamp_line
from stamp_read import reaction_actor_summaries
from structured_view import URGENCY_REVIEW_LINE, URGENT_REQUEST_LINE, tiered_summary
from patient_context_view import SECTION_LABELS, observed_revisions
from patient_context import extract_context
import notify_views

# The patient views the chat cards open, minus the Slack-only measurement page.
PANEL_LABELS = {"summary": "記録のまとめ", **{
    key: label for key, label in notify_views.CONTEXT_SECTIONS.items() if key != "measurements"},
    "signals": "未解消のシグナル"}
CONTEXT_PANELS = frozenset(PANEL_LABELS) - {"summary", "signals"}


def require_project(project, allowed):
    if type(project) is not int or project <= 0 or allowed is not None and project not in allowed:
        raise ValueError("project_not_allowed")


# A collector reason code as stored; anything else is not shown verbatim.
_REASON_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# The patient-list item shape: these columns plus identity, freshness and open-signal counts.
_PATIENT_COLUMNS = ("project_id", "patient_name", "fetch_state", "history_floor", "is_archived",
                    "message_count", "latest_at")


def _current_reply_rows(view, project_ids, digest):
    """Stored rows, empty when reading a snapshot from before this table existed."""
    import patient_list_stats
    try:
        return patient_list_stats.current_reply_rows(view.db, project_ids, digest)
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error):
            raise
        return {}


def _preload_reply_rows(view, project_ids, cfg):
    """Read one page's valid reply-count rows with one query."""
    if cfg is None:
        return
    store = _generation_store(view)
    import patient_list_stats
    digest = patient_list_stats.settings_digest(cfg)
    ids = [pid for pid in project_ids if ("reply-stats", pid, digest) not in store]
    if not ids:
        return
    rows = _current_reply_rows(view, ids, digest)
    for pid in ids:
        store[("reply-stats", pid, digest)] = rows.get(pid)


def patients(view, allowed, *, query="", cursor=None, sort="activity", filters=None, station=""):
    """The launch scope's patients, sorted before paging by activity, waiting work, or name."""
    if not isinstance(query, str) or len(query) > 200:
        raise ValueError("bad_query")
    if sort not in ("activity", "waiting", "name"):
        raise ValueError("bad_arguments")
    filters = set(filters or ())
    if not filters <= {"waiting", "mine", "unlinked", "summary_missing", "summary_stale"} or len(station) > 120:
        raise ValueError("bad_arguments")
    settings = _settings()
    columns = {row[1] for row in view.db.execute("PRAGMA table_info(patients)")}
    optional = ", ".join(f"p.{name}" if name in columns else f"NULL AS {name}" for name in (
        "fetch_reason", "last_complete_fetch", "project_type", "station_name", "disease", "initial_import"))
    has_message_stats = table_exists(view.db, "patient_message_stats")
    count_sql = ("COALESCE(ms.message_count,0)" if has_message_stats else
                 "(SELECT count(*) FROM messages m WHERE m.project_id=p.project_id)")
    latest_sql = ("ms.latest_at" if has_message_stats else
                  "(SELECT max(posted_at_ts) FROM messages m WHERE m.project_id=p.project_id)")
    message_join = (" LEFT JOIN patient_message_stats ms ON ms.project_id=p.project_id"
                    if has_message_stats else "")
    params = []
    store = _generation_store(view)
    if "reply-stats-table" not in store:
        store["reply-stats-table"] = table_exists(view.db, "patient_list_stats")
    stats_joins = ""
    summary_seen_sql = "0"
    summary_current_sql = "0"
    # A count is known only from a row the patient's own heading counts would also read (``_replies``
    # and ``_signal_counts``); anything else stays NULL, so it never sorts as a confirmed 0.
    reply_sources = []
    now = time.time()
    needs_waiting = sort == "waiting" or "waiting" in filters
    scope_ids = _waiting_candidate_ids(view, allowed, query) if needs_waiting else []
    if needs_waiting and settings[0] is not None and _live_waiting_reply_table(view, scope_ids, settings, now):
        stats_joins += " LEFT JOIN live_reply_waiting lw ON lw.project_id=p.project_id"
        reply_sources.append("WHEN lw.project_id IS NOT NULL THEN lw.waiting")
    if settings[0] is not None and store["reply-stats-table"]:
        import patient_list_stats
        params.extend([patient_list_stats.SCHEMA_VERSION, patient_list_stats.settings_digest(settings[0]), now])
        proof = patient_list_stats.current_proof_sql("proof")
        count_sql = ("COALESCE(CASE WHEN proof.artifact_id IS NOT NULL THEN ls.message_count END,"
                     + count_sql + ")")
        latest_sql = ("COALESCE(CASE WHEN proof.artifact_id IS NOT NULL THEN ls.latest_at END,"
                      + latest_sql + ")")
        stats_joins += f"""
        LEFT JOIN patient_list_stats ls ON ls.project_id=p.project_id
          AND ls.schema_version=? AND ls.settings_digest=?
        LEFT JOIN artifacts proof ON proof.artifact_id=ls.rollup_artifact_id
          AND proof.project_id=p.project_id AND {proof}"""
        reply_sources.append("WHEN proof.artifact_id IS NOT NULL THEN ls.not_found+ls.unknown")
        summary_current_sql = "CASE WHEN proof.artifact_id IS NOT NULL THEN 1 ELSE 0 END"
    if needs_waiting and _reply_counts_expire(view):
        params.append(now)
        stats_joins += """
        LEFT JOIN patient_reply_counts rc ON rc.project_id=p.project_id AND rc.valid_until>?"""
        reply_sources.append("WHEN rc.project_id IS NOT NULL THEN rc.not_found+rc.unknown")
    reply_waiting = f"CASE {' '.join(reply_sources)} END" if reply_sources else "NULL"
    # A stats row is deleted when new posts arrive, but that means the saved rollup is stale,
    # not absent.  Existence of any rollup artifact distinguishes the two filters.
    summary_seen_sql = ("EXISTS(SELECT 1 FROM artifacts summary_any "
                        "WHERE summary_any.project_id=p.project_id AND summary_any.kind='patient_rollup')")
    signal_count = "NULL"
    if needs_waiting and settings[0] is not None and table_exists(view.db, "patient_signal_stats"):
        import signal_list_stats
        import mcs_signals
        try:
            complete_eval_at = mcs_signals.complete_eval_at(view.db)
            signal_digest = signal_list_stats.settings_digest(view.db, settings[0])
        except (sqlite3.Error, ValueError, TypeError, KeyError):
            complete_eval_at = None
        if complete_eval_at is not None:
            params.extend([signal_list_stats.SCHEMA_VERSION, complete_eval_at, signal_digest])
            stats_joins += """
        LEFT JOIN patient_signal_stats ss ON ss.project_id=p.project_id
          AND ss.schema_version=? AND ss.complete_eval_at=? AND ss.settings_digest=?"""
            signal_count = "ss.open_count"
    # Patients with both counts known sort first by their total; the rest follow by what is known of it.
    waiting_sql = (f"({reply_waiting}+{signal_count}) IS NOT NULL AS _waiting_known,"
                   f"COALESCE({reply_waiting},0)+COALESCE({signal_count},0)")
    sql = f"""SELECT p.project_id,p.patient_name,p.fetch_state,
        p.history_floor,p.is_archived,{optional},
        {count_sql} AS message_count,
        {latest_sql} AS latest_at,
        {waiting_sql} AS _waiting,
        {summary_seen_sql} AS _summary_seen,
        {summary_current_sql} AS _summary_current,
        COALESCE(mcs_fold(p.patient_name),'') AS _name_key
        FROM patients p{message_join}{stats_joins}
        WHERE 1=1"""
    scope = None if allowed is None else sorted(allowed)
    if allowed is not None:
        import scope_temp
        sql += " AND p.project_id IN (SELECT project_id FROM " + scope_temp.project_table(view.db, scope) + ")"
    register_search_fold(view.db)
    for term in query.split():
        sql += " AND (instr(mcs_fold(p.patient_name),?)>0 OR CAST(p.project_id AS TEXT)=?)"
        params.extend((search_fold(term), term))
    # A patient with no dated post sorts after every dated one.
    sql = (f"SELECT * FROM (SELECT *,COALESCE(latest_at,{UNKNOWN_TIME}) AS _activity,project_id AS _key "
           f"FROM ({sql})) WHERE 1=1")
    if "waiting" in filters:
        sql += " AND _waiting_known=1 AND _waiting>0"
    if "summary_missing" in filters:
        sql += " AND _summary_seen=0"
    if "summary_stale" in filters:
        sql += " AND _summary_seen=1 AND _summary_current=0"
    if station:
        sql += " AND instr(COALESCE(station_name,''),?)>0"
        params.append(station)
    if sort == "name":
        columns, key_fields, ascending = ["_name_key", "_key"], ("_name_key", "_key"), True
    elif sort == "waiting":
        columns = ["_waiting_known", "_waiting", "_activity", "_key"]
        key_fields, ascending = ("_waiting_known", "_waiting", "_activity", "_key"), False
    else:
        columns, key_fields, ascending = ["_activity", "_key"], ("_activity", "_key"), False
    page = view._page(sql, params, columns, ["local-chat-patients", sort, scope, query, sorted(filters), station],
                      60, cursor, key_fields=key_fields, ascending=ascending)
    ids = [row["project_id"] for row in page["items"]]
    if not has_message_stats:
        counts = dict(view.db.execute(
            "SELECT project_id,count(*) FROM messages WHERE project_id IN ("
            + ",".join("?" for _ in ids) + ") GROUP BY project_id", ids)) if ids else {}
        for row in page["items"]:
            row["message_count"] = counts.get(row["project_id"], 0)
    signals, settings = _signal_counts(view), _settings()
    _preload_reply_rows(view, ids, settings[0])
    page["items"] = [_patient(view, row, signals, settings) for row in page["items"]]
    return {"snapshot": view.meta, **page}


def _reply_counts_expire(view):
    """Whether this snapshot's publish-time reply counts carry their expiry (older ones are not used)."""
    store = _generation_store(view)
    if "reply-counts-expire" not in store:
        store["reply-counts-expire"] = any(
            row[1] == "valid_until" for row in view.db.execute("PRAGMA table_info(patient_reply_counts)"))
    return store["reply-counts-expire"]


def _chunked(ids, size=500):
    for start in range(0, len(ids), size):
        yield ids[start:start + size]


def _valid_waiting_reply_projects(view, ids, digest, now):
    """Projects whose reply waiting count the waiting sort can already read from stored rows."""
    valid = set()
    if table_exists(view.db, "patient_list_stats"):
        import patient_list_stats
        for chunk in _chunked(ids):
            valid.update(patient_list_stats.current_reply_rows(view.db, chunk, digest))
    if _reply_counts_expire(view):
        for chunk in _chunked(ids):
            marks = ",".join("?" for _ in chunk)
            valid.update(row[0] for row in view.db.execute(
                f"SELECT project_id FROM patient_reply_counts WHERE project_id IN ({marks}) AND valid_until>?",
                (*chunk, now)))
    return valid


def _waiting_candidate_ids(view, allowed, query):
    """Patient ids the waiting list's scope and search terms keep, without loading their rows."""
    params = []
    sql = "SELECT p.project_id FROM patients p WHERE 1=1"
    if allowed is not None:
        import scope_temp
        sql += " AND p.project_id IN (SELECT project_id FROM " + scope_temp.project_table(view.db, sorted(allowed)) + ")"
    register_search_fold(view.db)
    for term in query.split():
        sql += " AND (instr(mcs_fold(p.patient_name),?)>0 OR CAST(p.project_id AS TEXT)=?)"
        params.extend((search_fold(term), term))
    return [row[0] for row in view.db.execute(sql, params)]


def _live_waiting_reply_table(view, ids, settings, now):
    """One-call temp table of live reply waiting counts for patients without usable stored rows.

    The waiting sort is wrong when a row is displayed with a live count but ordered as unknown.
    Building only the missing rows keeps the derived-row path cheap, while the transitional
    fallback still orders by the same number the row is about to show."""
    if not ids:
        return False
    import patient_list_stats
    digest = patient_list_stats.settings_digest(settings[0])
    missing = sorted(set(ids) - _valid_waiting_reply_projects(view, ids, digest, now))
    if not missing:
        return False
    rows = []
    for project in missing:
        replies = _replies(view, project, settings)
        if type(replies.get("not_found")) is int and type(replies.get("unknown")) is int:
            rows.append((project, replies["not_found"] + replies["unknown"]))
    view.db.execute("DROP TABLE IF EXISTS live_reply_waiting")
    view.db.execute("CREATE TEMP TABLE live_reply_waiting(project_id INTEGER PRIMARY KEY,waiting INTEGER NOT NULL)")
    view.db.executemany("INSERT INTO live_reply_waiting(project_id,waiting) VALUES(?,?)", rows)
    return True


def _fetch_reason(reason):
    """``(code, label)`` of a stored fetch reason; a spelling this version does not know is shown as undetermined."""
    code = None if reason is None else reason if isinstance(reason, str) and _REASON_CODE.fullmatch(reason) else "other"
    return code, None if code is None else "理由を判別できません" if code == "other" else notify_views.fetch_reason_ja(code)


def followups(view, allowed, *, cursor=None, kinds=None):
    """One page of open machine-computed follow-up rows in the caller's scope, with the uncounted patients.

    The first page also lists the in-scope patients whose fetch is not complete, labelled like the patient
    list, because their follow-ups may simply not have been read yet. ``computed`` is False on a snapshot
    published before the follow-up table existed, so the screen says "not computed yet" rather than "none"."""
    import followup_items
    page = followup_items.page(view, allowed, cursor=cursor, kinds=kinds)
    uncounted = []
    if not cursor:
        for row in followup_items.not_counted(view, allowed):
            label = _fetch_reason(row.pop("fetch_reason"))[1]  # the stored spelling itself is not returned
            uncounted.append({**row, "fetch_reason_label": label})
    return {"snapshot": view.meta, **page, "counts": followup_items.counts(view, allowed),
            "not_counted": uncounted}


def _patient(view, row, signals, settings):
    import initial_import_state

    db, pid = view.db, row["project_id"]
    result = {key: row[key] for key in _PATIENT_COLUMNS}
    heading, identity = _identity(view, pid)
    code, label = _fetch_reason(row["fetch_reason"])
    try:
        capture = initial_import_state.load(db, pid) if row["initial_import"] is not None else None
        phase = None if capture is None else capture["capture_phase"]
    except ValueError:
        phase = "unknown"
    result.update(
        heading=heading, project_type=_text(row["project_type"], 32),
        is_group=identity["group"], group_name=identity["group_name"] or None,
        station_name=_text(row["station_name"], 200), disease=_text(row["disease"], 500),
        # The medical-room page only: a group room's address is not derived from its ID.
        mcs_url=None if identity["group"] else project_url(pid),
        fetch_reason=code, fetch_reason_label=label,
        last_complete_fetch=row["last_complete_fetch"] if type(row["last_complete_fetch"]) in (int, float) else None,
        initial_import=phase,
        open_signals=_open_signals(signals, pid), replies=_replies(view, pid, settings))
    return result


def _snapshot_table_exists(view, name):
    """Table existence on an immutable snapshot, read once per generation instead of per patient."""
    store = _generation_store(view)
    key = ("table_exists", name)
    if key not in store:
        store[key] = table_exists(view.db, name)
    return store[key]


def _identity(view, pid):
    """(heading, identity) of one room, read once per snapshot generation."""
    store = _generation_store(view)
    key = ("identity", pid)
    if key not in store:
        row = (view.db.execute("SELECT heading,is_group,group_name FROM patient_list_identity WHERE project_id=?",
                               (pid,)).fetchone()
               if _snapshot_table_exists(view, "patient_list_identity") else None)
        if row is not None:
            store[key] = (row[0], {"group": bool(row[1]), "group_name": row[2]})
        else:
            store[key] = (patient_heading(view.db, pid),
                          project_identity(view.db, pid) or {"group": False, "group_name": ""})
    return store[key]


def _text(value, cap):
    return value.strip() if isinstance(value, str) and value.strip() and len(value) <= cap else None


# Values derived from one published snapshot alone (open signals, reply checks, room headings), kept for the
# latest generation read only: a new snapshot starts empty. Failed reads are not kept.
_CACHE = {}
_CACHE_LOCK = threading.Lock()


def _generation_store(view):
    generation = view.meta["generation_id"]
    with _CACHE_LOCK:
        if generation not in _CACHE:
            _CACHE.clear()
            _CACHE[generation] = {}
        return _CACHE[generation]


def _signal_counts(view):
    """``({project_id: open signals}, reason)`` of this snapshot, reason None when every detector finished a
    run and every stored state is readable, else "unreadable" or "pending"; ``(None, None)`` when unreadable."""
    import mcs_signals
    store = _generation_store(view)
    cfg = _settings()[0]
    table = _snapshot_table_exists(view, "patient_signal_stats")
    complete = None
    digest = "unreadable"
    if cfg is not None and table:
        import signal_list_stats
        try:
            digest = signal_list_stats.settings_digest(view.db, cfg)
            complete = mcs_signals.complete_eval_at(view.db)
        except (sqlite3.Error, ValueError, TypeError, KeyError):
            return None, None      # not kept: a later request may read it
    key = ("signals", table, digest, complete)
    if key in store:
        return store[key]
    stored = None
    if cfg is not None and table:
        try:
            stored = signal_list_stats.current_open_counts(view.db, cfg, complete)
        except (sqlite3.Error, ValueError, TypeError, KeyError):
            return None, None      # not kept: a later request may read it
    if stored is not None:
        cached = (stored, None)
        store[key] = cached
        return cached
    try:
        found = mcs_signals.current_open(view.db, limit=2**31)
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return None, None      # not kept: a later request may read it
    counts = {}
    for signal in found["items"]:
        counts[signal["project_id"]] = counts.get(signal["project_id"], 0) + 1
    reason = "unreadable" if found["errors"] else "pending" if found["pipeline_last_run_at"] is None else None
    cached = (counts, reason)
    store[key] = cached
    return cached


def _open_signals(signals, project):
    """One patient's open-signal count: confirmed only after a complete readable run of every detector."""
    counts, reason = signals
    if counts is None:
        return {"count": None, "state": "failed", "reason": None}
    return {"count": counts.get(project, 0), "state": "partial" if reason else "confirmed", "reason": reason}


def patient_names(view, allowed):
    """Every MCS room in the launch scope by name, for suggesting links to pharmacy patients."""
    rows = view.db.execute("SELECT project_id,patient_name,project_type,fetch_state FROM patients ORDER BY project_id")
    return [dict(row) for row in rows if allowed is None or row["project_id"] in allowed]


def read(view, allowed, kind, project, *, query="", cursor=None, message_id=None):
    require_project(project, allowed)
    if kind == "context":
        if query or cursor or message_id is not None:
            raise ValueError("bad_arguments")
        data = view.read("patient_context", project=project, view="background")
        # Allergies lead the strip: the header shows only its first groups, and a long record must not
        # push them out of sight (the rest keep the fixed category order).
        ordered = sorted(data["sections"], key=lambda section: section["category"] != "allergies")
        return {"snapshot": view.meta, "sections": [
            {"key": section["category"],
             "label": SECTION_LABELS.get(section["category"], (section["category"],))[0],
             "items": [_context_item(item, section["category"]) for item in section["items"]]}
            for section in ordered],
            "summary": [{"text": sentence["text"]} for sentence in data.get("summary") or []
                        if isinstance(sentence, dict) and isinstance(sentence.get("text"), str)],
            "as_of": data.get("as_of") if type(data.get("as_of")) in (int, float) else None,
            "status": notify_views.context_status_lines(view.db, project, data, now=view.meta["generated_at"]),
            "karte_summary": notify_views.karte_summary_status(view.db, project)}
    if kind not in ("timeline", "search", "thread", "senders", "attachments", "evidence"):
        raise ValueError("unknown_view")
    if kind == "attachments" and view._require_message(project, message_id)["body_state"] == "deleted":
        return {"snapshot": view.meta, "items": [], "next_cursor": None}
    result = view.read(kind, project=project, query=query, cursor=cursor,
                       message_id=message_id, limit=50)
    if kind in ("timeline", "search", "thread", "senders"):
        reads = _PageReads(view, project, result["items"])
        result["items"] = [_message(view, row, reads) for row in result["items"]]
    elif kind == "evidence":
        result["message"] = _message(view, result["message"], _PageReads(view, project, [result["message"]]))
    elif kind == "attachments":
        for item in result["items"]:
            item["ocr"] = _ocr(item["ocr"])
    return result


# A policy-rejected OCR result names its proof and policy binding; the workspace needs the state and the room.
_OCR_KEYS = ("state", "page_count", "artifact_id", "original_available", "pages", "medical",
             "reason", "original_project_url", "tables_unrecovered")


def _ocr(ocr):
    return {key: ocr[key] for key in _OCR_KEYS if key in ocr}


def _context_item(item, category):
    result = {key: item.get(key) for key in (
        "message_id", "subject", "reported_subject", "text", "posted_at_ts", "details")}
    evidence = item.get("evidence") or item.get("quote") or ""
    quote = item.get("quote") or evidence
    text = item.get("text") or ""
    result["evidence"] = evidence
    if quote != evidence:
        result.update(source_evidence=quote, scope_note="周辺文を含む原文あり")
    if len(text.splitlines()) > 1:
        result.update(text="複数行の記録（分類範囲は未確認）", details=[],
                      source_evidence=quote, scope_note="原文の分類範囲は未確認")
    lines = evidence.strip().splitlines()
    if len(lines) > 1:
        section = extract_context(evidence)
        # Only an unchanged, unassigned whole section may use its own heading as a display boundary.
        whole_section = (len(section) == 1 and section[0]["category"] == category
                         and section[0]["text"] == item.get("text")
                         and section[0]["subject"] == item.get("subject")
                         and section[0]["evidence"] == evidence.strip()
                         and item.get("reported_subject") in (None, "unspecified") and quote == evidence)
        heading = extract_context(lines[0]) if whole_section else []
        bounded = len(heading) == 1 and heading[0]["category"] == category
        if whole_section:
            result.update(text=lines[0] if bounded else "複数行の記録（分類範囲は未確認）", details=[])
        result.update(evidence=lines[0] if bounded else None, source_evidence=quote, details=[],
                      scope_note="続きあり・分類範囲は未確認" if bounded else "原文の分類範囲は未確認")
    if result["text"] != text and text not in quote:
        result["record_text"] = text
    return result


# summary_state when the rule cannot be evaluated (the settings it reads are unreadable)
SUMMARY_UNKNOWN_LABEL = "要約 " + PROCESSING_STATUS_LABELS["unknown"]


class _PageReads:
    """The per-post reads of one page done once for all its posts: senders, parents present, newest replies,
    observed edits, who pressed each stamp, attachment OCR states and the settings the summary state reads."""

    def __init__(self, view, project, rows):
        db = view.db
        ids = [row["message_id"] for row in rows]
        marks = ",".join("?" * len(ids))
        self.senders = {r[0]: (r[1], r[2]) for r in db.execute(
            f"SELECT message_id,profession,organization FROM messages WHERE message_id IN ({marks})", ids)}
        parents = sorted({row["parent_id"] for row in rows if row.get("parent_id")})
        self.parents = {r[0] for r in db.execute(
            f"SELECT message_id FROM messages WHERE project_id=? AND message_id IN ({','.join('?' * len(parents))})",
            [project, *parents])} if parents else set()
        roots = [row["message_id"] for row in rows if not row.get("parent_id")]
        root_marks = ",".join("?" * len(roots))
        self.replies = {r["parent_id"]: r for r in db.execute(
            "SELECT * FROM (SELECT parent_id,sender_id,sender_name,profession,organization,posted_at,posted_at_ts,"
            "ROW_NUMBER() OVER (PARTITION BY parent_id ORDER BY posted_at_ts IS NULL,posted_at_ts DESC,"
            f"message_id DESC) AS _n FROM messages WHERE project_id=? AND parent_id IN ({root_marks}) "
            "AND body_state IS NOT 'deleted') WHERE _n=1", [project, *roots])} if roots else {}
        self.undated = {r[0] for r in db.execute(
            f"SELECT DISTINCT parent_id FROM messages WHERE project_id=? AND parent_id IN ({root_marks}) "
            "AND posted_at_ts IS NULL", [project, *roots])} if roots else set()
        self.revisions = (observed_revisions(db, project, message_ids=ids)
                          if ids and table_exists(db, "message_revisions") else {})
        # The same batched actor read supplies both the stamp display and confirmation evidence.
        self.actors = reaction_actor_summaries(db, ids, now=view.meta["generated_at"])
        import confirmation_view
        self.confirmations = confirmation_view.confirmation_states(
            db, ids, as_of=view.meta["generated_at"],
            stamp_states={mid: self.actors[mid]["state"] for mid in ids})
        self.files = {}
        for r in db.execute(f"SELECT attachment_id,message_id FROM attachments WHERE message_id IN ({marks}) "
                            "ORDER BY attachment_id", ids):
            self.files.setdefault(r[1], []).append(r[0])
        self._cfg = None
        self._db = db
        self._progress_ids = ids
        self._progress_rows = None
        self._progresses = None

    def cfg(self):
        """The settings the chat cards read (None when unreadable), loaded on first need."""
        if self._cfg is None:
            self._cfg = _settings()
        return self._cfg[0]

    def progress_state(self, mid):
        """The post's extraction progress, evaluated for the page at once on first use."""
        if self._progresses is None:
            import extraction_progress
            if self._progress_rows is None:
                marks = ",".join("?" * len(self._progress_ids))
                self._progress_rows = {r["message_id"]: r for r in self._db.execute(
                    f"SELECT * FROM messages WHERE message_id IN ({marks})", self._progress_ids)} if self._progress_ids else {}
            rows = [self._progress_rows[mid] for mid in self._progress_ids if mid in self._progress_rows]
            self._progresses = extraction_progress.message_progresses(
                self._db, rows, cfg=self.cfg())
        return self._progresses.get(mid)


def _summary_zones(zones, body):
    """The tiered summary's zones for the screen. Each item lists where the shown body words it,
    as UTF-16 offsets (the unit of a JavaScript string); a quote the body does not hold at that place is left out."""
    def spans(item):
        merged = []
        for start, end in sorted({(ref.start, ref.end) for row in item.rows for ref in row.evidence_refs
                                  if ref.start is not None and body[ref.start:ref.end] == ref.quote}):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        return [[len(body[:start].encode("utf-16-le")) // 2, len(body[:end].encode("utf-16-le")) // 2]
                for start, end in merged]
    return [{"key": zone.key, "label": zone.label, "more": zone.more,
             "total": zone.total if zone.total is not None else len(zone.items) + zone.more,
             "items": [{"text": item.text, "inline": item.inline, "spans": spans(item)} for item in zone.items]}
            for zone in zones]


def _message(view, row, reads):
    keys = ("message_id", "project_id", "parent_id", "sender_name", "posted_at",
            "posted_at_ts", "body_state", "body_complete", "reply_count", "stored_replies",
            "attachments", "metadata_flags", "reaction_actors", "physician_viewed",
            "patient_context")
    db, mid, deleted = view.db, row["message_id"], row.get("body_state") == "deleted"
    result = {key: row.get(key) for key in keys}
    result["patient_context"] = [_context_item(item, item["category"])
                                 for item in row.get("patient_context") or []]
    result["parent_available"] = not row.get("parent_id") or row["parent_id"] in reads.parents
    result["body_text"] = None if deleted else row.get("body_text")
    summary_lines, urgency, zones = tiered_summary(db, mid, drug_candidates=False, clarity=True)
    result["summary_lines"] = [part for line in summary_lines for part in line.splitlines()]
    result["summary_zones"] = _summary_zones(zones, result["body_text"] or "")
    sender = reads.senders[mid]
    result.update(profession=sender[0], organization=sender[1],
                  sender_self=row["is_self_sender"], sender_own_station=row["is_own_station_sender"])
    own = row["is_self_sender"]
    metadata = {**row["message_metadata"], "own_post": own}
    # Who pressed each stamp, for every post as on the chat thread (one's own post counts others only).
    actors = row.get("reaction_actors") or reads.actors[mid]
    result["stamp_line"] = (thread_stamp_line(metadata, actors)
                            if stamp_counts(metadata) != {} or metadata["last_error"] else "")
    result["stamps"] = _stamps(metadata, actors)
    result["flags"] = flags(metadata, view._identity()[0])
    result["summary_state"] = "done" if result["summary_lines"] else _summary_state(db, mid, reads)
    confirmation_state = reads.confirmations.get(mid, {})
    result["confirmations"] = confirmation_state.get("confirmations", [])
    result["confirmation_indeterminate"] = confirmation_state.get("indeterminate", False)
    result["urgency"] = _urgency(urgency)
    result["last_reply"] = None if row.get("parent_id") else _last_reply(view, row, reads)
    result["attachments_ocr"] = _attachments_ocr(db, row["project_id"], [] if deleted else reads.files.get(mid, []),
                                                 reads)
    revision = reads.revisions.get(mid)
    result["change_observed_at"] = revision[1] if revision and revision[0] == "full" else None
    result["deleted_observed_at"] = revision[1] if revision and revision[0] == "deleted" else None
    if deleted:
        result.update(summary_lines=[], summary_zones=[], stamp_line="", patient_context=[], attachments=[],
                      attachments_ocr=[], stamps=None, flags=None, summary_state=None, urgency=None)
    result["summary_state_label"] = (None if result["summary_state"] in (None, "done") else
                                     SUMMARY_UNKNOWN_LABEL if result["summary_state"] == "unknown"
                                     else "要約 " + SUMMARY_EMPTY_LABELS[result["summary_state"]])
    return result


def _summary_state(db, mid, reads):
    """Why a post has no summary, by the chat card's rule (failed, attention, pending), or "unknown" when the
    settings that rule reads cannot be read."""
    cfg = reads.cfg()
    return "unknown" if cfg is None else summary_empty_state(db, mid, reads.progress_state(mid))


def _attachments_ocr(db, project, attachment_ids, reads):
    """``[{state, count}]`` of the post's attachments' OCR states, or None when the settings that decide a
    policy exclusion cannot be read. A state whose documents left tables unrecovered also carries
    ``tables_unrecovered``."""
    from attachment_ocr import view as ocr_view

    if not attachment_ids:
        return []
    cfg = reads.cfg()
    if cfg is None:
        return None
    groups = {}
    for attachment_id in attachment_ids:
        status = ocr_view(db, attachment_id, project_id=project, cfg=cfg)
        group = groups.setdefault(status["state"], {"state": status["state"], "count": 0})
        group["count"] += 1
        if status.get("tables_unrecovered"):
            group["tables_unrecovered"] = group.get("tables_unrecovered", 0) + status["tables_unrecovered"]
    return list(groups.values())


def _stamps(metadata, actors):
    """Stamp counts (others only on one's own post), one's own presses and who pressed, each with its state."""
    counts = stamp_counts(metadata)
    observed = metadata["reactions_status"] == "observed"
    actors = actors or {}
    complete_at = actors.get("complete_at")
    return {"state": metadata["reactions_status"], "refresh_failed": bool(metadata["last_error"]),
            "observed_at": metadata["reactions_observed_at"],
            "counts": None if counts is None else [{"emoji": emoji, "count": n} for emoji, n in counts.items()],
            "self": self_stamps(metadata) if observed else None,
            "actors": {"state": actors.get("state") or "not_fetched",
                       "observed_at": complete_at if type(complete_at) in (int, float) else None,
                       "items": [{"emoji": STAMP_EMOJI.get(actor.get("reaction_type"), "❔"),
                                  "name": actor.get("name") if isinstance(actor.get("name"), str) else None,
                                  "profession": actor.get("profession") if isinstance(actor.get("profession"), str)
                                  else None, "self": actor.get("self") is True}
                                 for actor in actors.get("actors") or []]
                       if type(complete_at) in (int, float) else []}}


def _urgency(details):
    """The urgency the post's summary words (tiered_summary's reading), as fields."""
    if details is None:
        return None
    level = {"llm": "high", "rule": "flag"}.get(details["source"])
    review = ("urgent_request" if details["kind"] == "request" else
              "subject_unconfirmed" if details["held"] else None)
    if level is None and review is None:
        return None
    return {"level": level, "label": URGENCY_PLAIN.get(details["source"]),
            "reasons": list(details["reasons"]) if level else [],
            "qc_note": details["qc_note"] if level == "high" else "",
            "review": review, "review_label": {"urgent_request": URGENT_REQUEST_LINE,
                                               "subject_unconfirmed": URGENCY_REVIEW_LINE}.get(review)}


def _last_reply(view, row, reads):
    """The newest stored reply of a root post, and whether every reply is stored and dated."""
    reply = reads.replies.get(row["message_id"])
    if reply is None:
        return None
    undated = row["message_id"] in reads.undated
    total = row.get("reply_count")
    return {"sender_name": reply["sender_name"], "profession": reply["profession"],
            "organization": reply["organization"], "posted_at": reply["posted_at"],
            "posted_at_ts": reply["posted_at_ts"],
            "self": is_self_message(view.db, reply["sender_id"], self_id=view._identity()[0]),
            "complete": type(total) is int and row.get("stored_replies", 0) >= total and not undated}


DRUG_FIELDS = ("code", "code_system", "name", "generic_name", "unit")


def drugs(query):
    """Products in the approved medicine dictionary for a prescription line, and why there may be none."""
    from mcs_util import load_config
    import drug_catalog

    cfg = load_config()
    items = drug_catalog.search(cfg, query, limit=20)
    return {"status": drug_catalog.status(cfg), "items": [{key: item[key] for key in DRUG_FIELDS} for item in items]}


def sections():
    return {"items": [{"key": key, "label": label} for key, label in PANEL_LABELS.items()]}


def panel(view, allowed, project, section, *, page=0, role="", message_id=None, since=None):
    """One patient view rendered by the same notify_views projection the chat cards use.

    ``since`` (a visit sheet's last visit) is for the patient-context sections only."""
    from mcs_util import load_config
    import patient_brief

    require_project(project, allowed)
    if type(page) is not int or not 0 <= page <= 100000 or role not in notify_views.CONTEXT_ROLES:
        raise ValueError("bad_arguments")
    if (section == "meds") != (message_id is not None) or since is not None and section not in CONTEXT_PANELS:
        raise ValueError("bad_arguments")
    cfg, now = load_config(), view.meta["generated_at"]
    if section == "meds":
        view._require_message(project, message_id)
        result = notify_views.meds_view(view.db, project, message_id, page=page, cfg=cfg)
    elif section == "summary":
        title, body = notify_views.patient_summary_text(view.db, project, cfg=cfg, now=now)
        result = {"title": title, "body": body}
    elif section == "signals":
        result = _signals(view, project)
    elif section in CONTEXT_PANELS:
        # Without a visit to count from, changes compare against the first-view baseline.
        result = patient_brief.section(view.db, project, section, cfg=cfg, now=now, since=since, role=role, page=page)
    else:
        raise ValueError("unknown_view")
    items = [{key: item.get(key) for key in patient_brief.ITEM_KEYS}
             for item in result.get("items") or [] if item.get("project_id", project) == project]
    return {"snapshot": view.meta, "section": section, "panel": {
        **{key: result.get(key) for key in ("title", "body", "head", "empty", "more", "notes", "page", "pages")},
        "items": items}}


def brief(view, allowed, project, *, since=None):
    """The MCS part of a visit sheet: the patient's visit-time views and open signals since the last visit."""
    from mcs_util import load_config
    import patient_brief

    require_project(project, allowed)
    result = patient_brief.visit_brief(view, project, cfg=load_config(), since=since)
    return {"snapshot": result["snapshot"], "since": result["since"],
            "sections": [*result["sections"], result["signals"]]}


def _signals(view, project):
    import patient_brief

    return patient_brief.open_signals(view.db, project)


def counts(view, allowed, project):
    """Heading counts of one patient: open signals and request replies, each with whether it is confirmed."""
    require_project(project, allowed)
    return {"snapshot": view.meta, "open_signals": _open_signals(_signal_counts(view), project),
            "replies": _replies(view, project, _settings())}


def _settings():
    """``(settings, signature)`` the chat cards read: the defaults when config.json is missing, ``None`` when
    it is unreadable; the signature tells one reading of the settings from another."""
    from mcs_util import config_read_state

    cfg, state = config_read_state()
    if state == "unreadable":
        return None, "unreadable"
    from mcs_util import coverage_cfg_fingerprint
    return cfg, coverage_cfg_fingerprint(cfg)


def _stored_reply_row(view, project, cfg):
    """The valid stored count row for this settings reading, once per snapshot generation."""
    if cfg is None:
        return None
    import patient_list_stats
    digest = patient_list_stats.settings_digest(cfg)
    store = _generation_store(view)
    key = ("reply-stats", project, digest)
    if key not in store:
        store[key] = _current_reply_rows(view, [project], digest).get(project)
    row = store[key]
    # The generation can outlive the row's expiry; an expired row is not a count.
    return row if row is not None and time.time() < row["valid_until"] else None


def _replies(view, project, settings):
    """One patient's request-reply counts, read from the derived rows when current and otherwise
    built once per snapshot generation and reading of the settings."""
    store = _generation_store(view)
    key = ("replies", project, settings[1])
    # Reply matching depends on the clock, so a kept result lasts until its evaluation expires.
    if key in store and time.time() < store[key][1]:
        return store[key][0]
    replies, kept, valid_until = _build_replies(view, project, settings[0])
    if kept:
        store[key] = (replies, valid_until)
    return replies


def _stored_reply_counts(view, project, cfg):
    """``(requests, not_found, unknown, valid_until)`` built ahead of the request, or None: the derive
    step's proof-bound row first, then the snapshot's publish-time row (unused when it has no expiry)."""
    stored = _stored_reply_row(view, project, cfg)
    if stored is not None:
        return stored["requests"], stored["not_found"], stored["unknown"], stored["valid_until"]
    if not _reply_counts_expire(view):
        return None
    row = view.db.execute("SELECT requests,not_found,unknown,valid_until FROM patient_reply_counts "
                          "WHERE project_id=? AND valid_until>?", (project, time.time())).fetchone()
    return tuple(row) if row is not None else None


def _build_replies(view, project, cfg):
    """``(counts, whether every read succeeded, when the evaluation expires)`` of the 連絡・返答の確認
    card's requests; without readable settings (``cfg`` None) completeness cannot be judged and the
    counts stay a lower bound."""
    import patient_context_view as pcv

    counts = _stored_reply_counts(view, project, cfg)
    if counts is not None:
        requests_total, not_found, unknown, valid_until = counts
    else:
        try:
            talk = pcv.replies(view.db, project)
        except sqlite3.OperationalError:
            # Possibly transient (busy/locked): retry on the next read instead of caching.
            return {"requests": None, "not_found": None, "unknown": None, "state": "failed"}, False, None
        except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
            # Deterministic on one immutable snapshot: cache the failure instead of
            # rescanning every message of a broken patient on every list redraw.
            return {"requests": None, "not_found": None, "unknown": None, "state": "failed"}, True, math.inf
        waiting = pcv._open_requests(talk)
        requests_total, not_found, unknown = len(talk["items"]), len(waiting["unanswered"]), len(waiting["reply_unknown"])
        valid_until = talk.get("valid_until")
        if type(valid_until) not in (int, float):
            valid_until = -math.inf      # an evaluation without a known expiry is not kept
    # While analysis is unfinished a request may not be recognised yet: the counts are a lower bound,
    # as the 連絡・返答の確認 card says.
    try:
        if cfg is None:
            pending, kept = True, True
        else:
            import patient_context_refresh
            inference = patient_context_refresh.inference_coverage(view.db, project, cfg)
            pending, kept = notify_views.analysis_incomplete({"coverage": {"inference": inference}}), True
    except sqlite3.OperationalError:
        pending, kept = True, False
    except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
        # Deterministic on one immutable snapshot: cache the lower-bound state.
        pending, kept = True, True
    return {"requests": requests_total, "not_found": not_found,
            "unknown": unknown, "state": "partial" if pending else "observed"}, kept, valid_until


# Rows shown per registered dataset; rows_total says how many the record holds.
REGISTERED_ROWS = 200


def registered(view, allowed, project):
    """MCS registered clinical data (medication periods, observation items and values), a record kept
    apart from chat: every dataset with its acquisition state; the care team is not included."""
    from mcs_util import config_read_state
    from project_metadata_contract import REFERENCE_FIELDS
    from registered_data import registered_data

    require_project(project, allowed)
    # The collector runs without a config.json on the defaults (collection off); an unreadable one says nothing.
    cfg, config_state = config_read_state()
    config = {"collection_enabled": (cfg.get("clinical_metadata") is True if config_state == "read" else
                                     False if config_state == "missing" else None),
              "collection_reason": "config_missing" if config_state == "missing" else None,
              "config_state": config_state}
    data = registered_data(view.db, "detail", project, None, unfetched_items=True)
    if data is None:
        return {"snapshot": view.meta, "state": "unavailable", **config, "datasets": []}
    datasets = []
    for record in data["records"]:
        definition = record.get("definition") or {}
        lab = definition.get("lab_test_item") or {}
        rows = record.get("rows") or []
        datasets.append({
            "dataset": record["dataset"], "label": notify_views.REGISTERED_NAMES[record["dataset"]],
            "state": record["state"], "state_label": notify_views.REGISTERED_STATES.get(record["state"], "未確認"),
            "reason": record.get("reason"), "last_complete_at": record.get("last_complete_at"),
            "attempted_at": record.get("attempted_at"), "historical": record.get("historical") is True,
            "item": ({"name": lab.get("name"), "unit": lab.get("unit"),
                      "reference": {key: definition[key] for key in REFERENCE_FIELDS
                                    if definition.get(key) is not None}}
                     if record["dataset"] == "observation_values" else None),
            "rows_total": len(rows), "rows": [_registered_row(record["dataset"], row)
                                              for row in rows[:REGISTERED_ROWS]]})
    return {"snapshot": view.meta, "state": "listed" if datasets else "not_linked", **config,
            "datasets": datasets}


def _registered_row(dataset, row):
    """A registered row without MCS internal IDs."""
    from project_metadata_contract import REFERENCE_FIELDS

    if dataset == "medication_periods":
        return {"begin_date": row.get("begin_date"), "end_date": row.get("end_date"),
                "medicines": [m.get("name") for m in row.get("medicine_informations") or []]}
    if dataset == "observation_items":
        lab = row.get("lab_test_item") or {}
        return {"name": lab.get("name"), "unit": lab.get("unit"),
                "reference": {key: row[key] for key in REFERENCE_FIELDS if row.get(key) is not None}}
    return {"issued_at": row.get("observation_issued_at"),
            **{key: row.get(key) for key in ("scalar", "max", "min", "left", "right")}}


# The longest query the search views read (patient_search.parse_query and the server's own check).
QUERY_LIMIT = 500
# What one search range leaves unsearched: attachments without finished OCR, sources without a readable body,
# and matches whose category cannot be judged before analysis.
SKIPPED_KEYS = ("ocr_pending", "body_unavailable", "unclassified")


def source_search(view, allowed, project, query, *, cursor=None):
    """Search the patient's stored posts and attachment OCR text with the chat cards' 🔎 projection,
    saying what was not searched (unscanned range, pending OCR, unavailable bodies, OCR disabled)."""
    require_project(project, allowed)
    position = None
    if cursor:
        try:
            position = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        except (ValueError, UnicodeError, binascii.Error, RecursionError):
            raise ValueError("search_cursor_invalid") from None
    group = (project_identity(view.db, project) or {}).get("group") is True
    try:
        # A group room's MCS address is not derived from its ID, so its head line carries no link.
        cfg = _settings()[0]
        result = notify_views.patient_search_view(view.db, project, query, cfg=cfg or {}, cursor=position,
                                                  keep_message_id=True, room_link=not group,
                                                  settings_unreadable=cfg is None)
    except ValueError as exc:
        # parse_query's bad_query is a query that is not text, is too long, or has no search word left:
        # only the last (blank, punctuation, filters only) is an empty search.
        if str(exc) == "bad_query" and isinstance(query, str) and len(query) <= QUERY_LIMIT:
            raise ValueError("search_query_empty") from None
        if str(exc) != "patient_scope_unavailable":
            raise
        # Original sources of an archived or no-longer-permitted room are not read for search.
        return {"snapshot": view.meta, "state": "unavailable", "title": None, "head": [], "items": [], "notes": [],
                "empty": notify_views.SEARCH_SCOPE_UNAVAILABLE,
                "range_complete": False, "next_cursor": None}
    next_cursor = result["next_cursor"]
    return {"snapshot": view.meta, "state": "searched", "title": result["title"], "head": result["head"],
            "items": [{key: item[key] for key in ("text", "message_id", "source", "page")}
                      for item in result["items"]],
            # this range's unsearched material by kind, for adding up across 「続きを検索」 ranges
            "skipped": {key: result["skipped"][key] for key in SKIPPED_KEYS},
            "notes": result["notes"], "empty": result["empty"], "range_complete": result["range_complete"],
            "next_cursor": None if next_cursor is None else base64.urlsafe_b64encode(
                json.dumps(next_cursor, separators=(",", ":")).encode()).decode()}

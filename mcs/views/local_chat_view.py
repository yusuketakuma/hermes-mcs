"""Project authorized patient timelines from an existing published local snapshot."""
import base64
import binascii
import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import time

from mcs_contract import project_url
import generation_store
from mcs_queries import UNKNOWN_TIME, message_extraction_candidates, register_search_fold
from message_metadata import flags, mentions_own_station
from notify_render import (PROCESSING_STATUS_LABELS, SUMMARY_EMPTY_LABELS, URGENCY_PLAIN, patient_heading,
                           project_identity, summary_empty_state)
from notify_render_ocr import original_post_text
import patient_channels
import patient_channel_view
from self_identity import is_self_message, own_station_ids
from snapshot_access import table_exists
from stamp_contract import STAMP_EMOJI
from stamp_format import self_stamps, stamp_counts, thread_stamp_line
from stamp_read import reaction_actor_summaries
from structured_view import URGENCY_REVIEW_LINE, URGENT_REQUEST_LINE, source_rows, tiered_summary
from patient_context_view import SECTION_LABELS, observed_revisions
from patient_context import extract_context
import notify_views
import original_source_keys

# The patient views the chat cards open, including the source-bound measurement view.
PANEL_LABELS = {"summary": "記録のまとめ", **notify_views.CONTEXT_SECTIONS,
                "signals": "未解消のシグナル"}
CONTEXT_PANELS = frozenset(PANEL_LABELS) - {"summary", "signals"}


def require_project(project, allowed):
    if type(project) is not int or project <= 0 or allowed is not None and project not in allowed:
        raise ValueError("project_not_allowed")


# A chats row's unit kind, from its room's MCS type: a facility room is shared, a patient's room is not.
_UNIT_KINDS = {"group": "shared", "medical": "patient", "patient": "patient"}


def unit_kind(row):
    """``shared``, ``patient`` or None (no type column, a NULL type or any other value) for a ``patients`` row."""
    return _UNIT_KINDS.get((row or {}).get("project_type"))


def _channel(view, allowed, project):
    """One patient channel as a column reads it: its rooms in unit order and the ``patients`` rows they came
    from. The same single read and pairing as ``patient_channels.view_projects``."""
    rows = patient_channels.rooms(view.db, allowed, project=project)
    projects = patient_channels.pairs(rows, separate=getattr(view, "separate_projects", ())).get(project, (project,))
    return projects, rows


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


_MISSING = object()
_MAX_IDENTITY_ENTRIES = 512
_MAX_REPLY_STATS_ENTRIES = 512
_MAX_REPLIES_ENTRIES = 512


def _preload_reply_rows(view, project_ids, cfg):
    """Read one page's valid reply-count rows with one query."""
    if cfg is None:
        return
    gen = _generation_id(view)
    import patient_list_stats
    digest = patient_list_stats.settings_digest(cfg)
    ids = [pid for pid in project_ids
           if generation_store.get(gen, ("reply-stats", pid, digest), _MISSING) is _MISSING]
    if not ids:
        return
    rows = _current_reply_rows(view, ids, digest)

    def _put_all(bucket):
        for pid in ids:
            key = ("reply-stats", pid, digest)
            value = rows.get(pid)
            if key in bucket:
                bucket.pop(key)
            bucket[key] = value
        group_keys = [k for k in bucket if type(k) is tuple and k[:1] == ("reply-stats",)]
        for old in group_keys[:max(0, len(group_keys) - _MAX_REPLY_STATS_ENTRIES)]:
            bucket.pop(old, None)

    generation_store.update(gen, _put_all)


class ReadDeadline(Exception):
    """A read stopped at its deadline; nothing it read so far is answered."""


def validate_patient_filters(sort, filters, station):
    """Both patient lists use the same MCS ordering and filters."""
    if sort not in ("activity", "waiting", "name") or len(station) > 120:
        raise ValueError("bad_arguments")
    if not set(filters) <= {"waiting", "mine", "unlinked", "summary_missing", "summary_stale"}:
        raise ValueError("bad_arguments")


def _patient_query(view, scope, rooms, pairs, settings, sort, filters, station, matched=None):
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
    has_reply_stats_table = generation_store.get_or_set(
        _generation_id(view), "reply-stats-table", lambda: table_exists(view.db, "patient_list_stats"))
    stats_joins = ""
    summary_seen_sql = "0"
    summary_current_sql = "0"
    # A count is known only from a row the patient's own heading counts would also read (``_replies``
    # and ``_signal_counts``); anything else stays NULL, so it never sorts as a confirmed 0.
    reply_sources = []
    now = time.time()
    needs_waiting = sort == "waiting" or "waiting" in filters
    scope_ids = matched
    if needs_waiting and scope_ids is None:
        scope_ids = [row["project_id"] for row in rooms]
    if needs_waiting and settings[0] is not None and _live_waiting_reply_table(view, scope_ids, settings, now):
        stats_joins += " LEFT JOIN live_reply_waiting lw ON lw.project_id=p.project_id"
        reply_sources.append("WHEN lw.project_id IS NOT NULL THEN lw.waiting")
    if settings[0] is not None and has_reply_stats_table:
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
    register_search_fold(view.db)
    if scope is not None:
        import scope_temp
        sql += " AND p.project_id IN (SELECT project_id FROM " + scope_temp.project_table(view.db, scope) + ")"
    if matched is not None:
        sql += " AND p.project_id IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(matched))
    if pairs:
        sql = patient_channel_view.paired_list(view.db, sql, pairs)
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
    return sql, params, has_message_stats


def _patient_order(sort):
    if sort == "name":
        return ("_name_key", "_key"), True
    if sort == "waiting":
        return ("_waiting_known", "_waiting", "_activity", "_key"), False
    return ("_activity", "_key"), False


def directory_activity(view, allowed, rooms, pairs, *, sort, filters, station):
    """Rank authorized channels once for the directory, without opening or paging their full records."""
    scope = None if allowed is None else sorted(allowed)
    sql, params, _ = _patient_query(view, scope, rooms, pairs, _settings(), sort, filters, station)
    fields, ascending = _patient_order(sort)
    order = ",".join(key + (" ASC" if ascending else " DESC") for key in fields)
    columns = "project_id,latest_at,message_count,_waiting_known,_waiting"
    return view.db.execute(f"SELECT {columns} FROM ({sql}) ORDER BY {order}", params)


def patients(view, allowed, *, query="", cursor=None, sort="activity", filters=None, station="", focus=None,
             homecare_db=None, partial_id=False, deadline=None):
    """The launch scope's patients, sorted before paging by activity, waiting work, or name.

    With a monotonic ``deadline`` the read's statements are interrupted once it passes and the whole read
    raises ReadDeadline: an interrupted row may have degraded to a failed state, so no part of it is answered.
    Failed reads are never kept for the generation, so a later read starts again."""
    if deadline is None:
        return _patients(view, allowed, query=query, cursor=cursor, sort=sort, filters=filters, station=station,
                         focus=focus, homecare_db=homecare_db, partial_id=partial_id)
    import sql_deadline
    sql_deadline.stop_at(view.db, deadline, clock=time.monotonic)
    try:
        result = _patients(view, allowed, query=query, cursor=cursor, sort=sort, filters=filters, station=station,
                           focus=focus, homecare_db=homecare_db, partial_id=partial_id)
    except sqlite3.OperationalError:
        if time.monotonic() >= deadline:
            raise ReadDeadline() from None
        raise
    finally:
        sql_deadline.release(view.db)
    if time.monotonic() >= deadline:
        raise ReadDeadline()
    return result


def _patients(view, allowed, *, query, cursor, sort, filters, station, focus, homecare_db, partial_id):
    if not isinstance(query, str) or len(query) > 200:
        raise ValueError("bad_query")
    filters = set(filters or ())
    if focus is not None:
        require_project(focus, allowed)
        if query or cursor or filters or station or partial_id:
            raise ValueError("bad_arguments")
    validate_patient_filters(sort, filters, station)
    settings = _settings()
    rooms = patient_channels.rooms(view.db, allowed)
    if homecare_db is not None:
        import homecare_links
        _, _, pairs = homecare_links.snapshot_pairs(homecare_db, rooms, allowed=allowed)
    else:
        pairs = patient_channels.pairs(rooms, separate=getattr(view, "separate_projects", ()))
    # Decide pairs on the entire authorized scope, then narrow both the waiting counts and list
    # to matching channels. Two terms can match different sides of the same channel.
    matched = None
    if query.strip():
        matched = patient_channel_view.matching_projects(rooms, pairs, query, partial_id=partial_id)
        pairs = {pid: pairs[pid] for pid in matched if pid in pairs}
    scope = None if allowed is None else sorted(allowed)
    sql, params, has_message_stats = _patient_query(view, scope, rooms, pairs, settings, sort, filters, station, matched)
    key_fields, ascending = _patient_order(sort)
    binding = ["local-chat-patients", sort, scope, query, sorted(filters), station]
    if partial_id:
        binding.append("partial_id")
    page = view._page(sql, params, list(key_fields), binding,
                      60, cursor, key_fields=key_fields, ascending=ascending)
    # A direct jump can target a room beyond page one. Reuse this scope and projection without
    # inserting a row into the sorted result or changing its cursor.
    rows, pinned = page["items"], None
    if focus is not None and page["next_cursor"]:
        key = pairs.get(focus, (focus,))[0]
        if all(row["project_id"] != key for row in rows):
            extra = view.db.execute(sql + " AND _key=?", [*params, key]).fetchone()
            if extra is not None:
                pinned = dict(extra)
                rows = [*rows, pinned]
    ids = [pid for row in rows for pid in pairs.get(row["project_id"], (row["project_id"],))]
    if not has_message_stats:
        counts = dict(view.db.execute(
            "SELECT project_id,count(*) FROM messages WHERE project_id IN ("
            + ",".join("?" for _ in ids) + ") GROUP BY project_id", ids)) if ids else {}
        for row in rows:
            row["message_count"] = sum(counts.get(pid, 0) for pid in pairs.get(row["project_id"], (row["project_id"],)))
    signals = _signal_counts(view)
    _preload_reply_rows(view, ids, settings[0])
    page["items"] = [_patient(view, row, signals, settings, pairs) for row in page["items"]]
    if focus is not None:
        page["focused"] = _patient(view, pinned, signals, settings, pairs) if pinned is not None else None
    return {"snapshot": view.meta, **page}


def _reply_counts_expire(view):
    """Whether this snapshot's publish-time reply counts carry their expiry (older ones are not used)."""
    return generation_store.get_or_set(
        _generation_id(view), "reply-counts-expire",
        lambda: any(row[1] == "valid_until" for row in view.db.execute("PRAGMA table_info(patient_reply_counts)")))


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
        replies = _replies(view, project, settings, judge_analysis=False)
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


def _patient(view, row, signals, settings, pairs):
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
        **_channel_counts(view, pairs.get(pid, (pid,)), signals, settings, judge_analysis=False))
    return result


def _snapshot_table_exists(view, name):
    """Table existence on an immutable snapshot, read once per generation instead of per patient."""
    return generation_store.get_or_set(
        _generation_id(view), ("table_exists", name), lambda: table_exists(view.db, name))


def _identity(view, pid):
    """(heading, identity) of one room, read once per snapshot generation."""
    gen = _generation_id(view)
    key = ("identity", pid)
    cached = generation_store.get(gen, key, _MISSING)
    if cached is not _MISSING:
        return cached
    row = (view.db.execute("SELECT heading,is_group,group_name FROM patient_list_identity WHERE project_id=?",
                           (pid,)).fetchone()
           if _snapshot_table_exists(view, "patient_list_identity") else None)
    if row is not None:
        value = (row[0], {"group": bool(row[1]), "group_name": row[2]})
    else:
        value = (patient_heading(view.db, pid),
                 project_identity(view.db, pid) or {"group": False, "group_name": ""})
    return generation_store.set_bounded(gen, key, value, group="identity", limit=_MAX_IDENTITY_ENTRIES)


def _text(value, cap):
    return value.strip() if isinstance(value, str) and value.strip() and len(value) <= cap else None


# Values derived from one published snapshot alone (open signals, reply checks, room headings), kept for the
# latest generations read only: a new snapshot starts empty. Failed reads are not kept. The store is shared
# with the patient-context evidence read (generation_store), so one reset clears both.
_CACHE = generation_store._CACHE


def _generation_id(view):
    return view.meta["generation_id"]


def _signal_counts(view):
    """``({project_id: open signals}, reason)`` of this snapshot, reason None when every detector finished a
    run and every stored state is readable, else "unreadable" or "pending"; ``(None, None)`` when unreadable."""
    import mcs_signals
    gen = _generation_id(view)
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
    cached = generation_store.get(gen, key, _MISSING)
    if cached is not _MISSING:
        return cached
    stored = None
    if cfg is not None and table:
        try:
            stored = signal_list_stats.current_open_counts(view.db, cfg, complete)
        except (sqlite3.Error, ValueError, TypeError, KeyError):
            return None, None      # not kept: a later request may read it
    if stored is not None:
        return generation_store.set(gen, key, (stored, None))
    try:
        found = mcs_signals.current_open(view.db, limit=2**31)
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return None, None      # not kept: a later request may read it
    counts = {}
    for signal in found["items"]:
        counts[signal["project_id"]] = counts.get(signal["project_id"], 0) + 1
    reason = "unreadable" if found["errors"] else "pending" if found["pipeline_last_run_at"] is None else None
    return generation_store.set(gen, key, (counts, reason))


def _open_signals(signals, project):
    """One patient's open-signal count: confirmed only after a complete readable run of every detector."""
    counts, reason = signals
    if counts is None:
        return {"count": None, "state": "failed", "reason": None}
    return {"count": counts.get(project, 0), "state": "partial" if reason else "confirmed", "reason": reason}


def patient_names(view, allowed):
    """Scoped room identities for matching. Only the reviewed display fields go to the browser."""
    return patient_channels.rooms(view.db, allowed)


def review_posts(view, allowed, project, messages):
    """Original text for a single-room round. A sibling room cannot supply a missing post."""
    require_project(project, allowed)
    parts = messages.split(",")
    if not 1 <= len(parts) <= 100 or any(not value.isascii() or not value.isdigit() or len(value) > 19
                                        or value.startswith("0") for value in parts):
        raise ValueError("bad_arguments")
    ids = [int(value) for value in parts]
    if len(set(ids)) != len(ids) or any(mid >= 2**63 for mid in ids):
        raise ValueError("bad_arguments")
    marks = ",".join("?" for _ in ids)
    rows = view.db.execute(
        "SELECT project_id,message_id,posted_at_ts,sender_name,body_text,body_state FROM messages "
        f"WHERE project_id=? AND message_id IN ({marks}) AND body_state='full'", (project, *ids))
    found = {row["message_id"]: dict(row) for row in rows}
    if len(found) != len(ids):
        raise ValueError("item_not_found")
    return {"snapshot": view.meta, "project_id": project,
            "items": [{**found[mid], "body_complete": True, "body_text": _post_text(view.db, found[mid])}
                      for mid in ids]}


def read(view, allowed, kind, project, *, query="", cursor=None, message_id=None, side=False):
    require_project(project, allowed)
    if side and kind != "context":
        raise ValueError("bad_arguments")
    if kind == "context":
        if query or cursor or message_id is not None:
            raise ValueError("bad_arguments")
        projects = patient_channels.view_projects(view, allowed, project)
        records, statuses = [], {}
        for pid in projects:
            background = view.read("patient_context", project=pid, view="background")
            records.append(_context(view, pid, background))
            if side:
                statuses[pid] = {key: background[key] for key in ("coverage", "as_of")}
        result = records[0] if len(projects) == 1 else patient_channel_view.combined_context(projects, records)
        if side:
            result["side"] = _side_panels(view, projects, statuses)
        return result
    if kind not in ("timeline", "search", "thread", "senders", "attachments", "evidence"):
        raise ValueError("unknown_view")
    projects = patient_channels.view_projects(view, allowed, project)
    if kind in ("attachments", "evidence", "thread"):
        project = patient_channels.message_project(view.db, projects, project, message_id)
    if kind == "attachments" and view._require_message(project, message_id)["body_state"] == "deleted":
        return {"snapshot": view.meta, "project_id": project, "items": [], "next_cursor": None}
    combined = len(projects) > 1 and kind in ("timeline", "search", "senders")
    options = {"channel_projects": projects} if combined else {}
    if kind in ("timeline", "search", "senders", "thread"):
        options["chat_page"] = True
    result = view.read(kind, project=project, query=query, cursor=cursor, message_id=message_id, limit=50, **options)
    if kind in ("timeline", "search", "thread", "senders", "evidence"):
        rows = [result["message"]] if kind == "evidence" else result["items"]
        reads = _PageReads(view, rows)
        messages = []
        for row in rows:
            pid = row["project_id"]
            message = _message(view, row, reads)
            if len(projects) > 1:
                message["room_kind"] = patient_channels.ROOM_TYPES[projects.index(pid)]
            messages.append(message)
        if kind == "evidence":
            result["message"], = messages
        else:
            result["items"] = messages
    elif kind == "attachments":
        # Every attachment points back to its MCS room so an original that is missing here (not fetched,
        # failed, past retention) can still be checked there. A group room's address is not derived from its ID.
        room = None if _identity(view, project)[1]["group"] else project_url(project)
        for item in result["items"]:
            item["ocr"] = _ocr(item["ocr"])
            if room is None:
                # The OCR exclusion record builds its link from the ID too; a group room shows none.
                item["ocr"].pop("original_project_url", None)
            item["mcs_url"] = room
    return result


def _context(view, project, data):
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
        "analysis_incomplete": notify_views.analysis_incomplete(data),
        "status": notify_views.context_status_lines(view.db, project, data, now=view.meta["generated_at"]),
        "karte_summary": notify_views.karte_summary_status(view.db, project)}


def _side_panels(view, projects, statuses):
    """First five rows of each rail card. A failed card never becomes a confirmed empty result."""
    from mcs_util import load_config
    cfg, now = load_config(), view.meta["generated_at"]
    result = {}
    for section in ("signals", "replies"):
        try:
            panels = [_panel(view, pid, section, 0, "", None, None, cfg, now,
                             reply_statuses=statuses if section == "replies" else None)
                      for pid in projects]
            card = _combined_panel(projects, panels, section, 0)
            items = card.get("items") or []
            result[section] = {"items": items[:5], "notes": card.get("notes"), "empty": card.get("empty"),
                               "more": len(items) > 5 or bool(card.get("more")) or (card.get("pages") or 1) > 1}
        except (sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, RecursionError):
            result[section] = None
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
    """The per-post reads of one page done once for all its posts, whichever rooms they come from: senders,
    parents present, newest replies, observed edits, who pressed each stamp, attachment OCR states and the
    settings the summary state reads. Parents and replies stay bound to the post's own room."""

    def __init__(self, view, rows):
        db = view.db
        ids = [row["message_id"] for row in rows]
        marks = ",".join("?" * len(ids))
        projects = sorted({row["project_id"] for row in rows})
        room_marks = ",".join("?" * len(projects))
        self.senders = {r[0]: (r[1], r[2], r[3]) for r in db.execute(
            f"SELECT message_id,profession,organization,sender_id FROM messages WHERE message_id IN ({marks})", ids)}
        parents = sorted({row["parent_id"] for row in rows if row.get("parent_id")})
        # (room, message) of each parent that is stored in that room
        self.parents = {(r[0], r[1]) for r in db.execute(
            f"SELECT project_id,message_id FROM messages WHERE project_id IN ({room_marks}) "
            f"AND message_id IN ({','.join('?' * len(parents))})", [*projects, *parents])} if parents else set()
        roots = [row["message_id"] for row in rows if not row.get("parent_id")]
        root_marks = ",".join("?" * len(roots))
        # (room, root) -> the root's newest stored reply in the same room
        self.replies = {(r["project_id"], r["parent_id"]): r for r in db.execute(
            "SELECT * FROM (SELECT project_id,parent_id,sender_id,sender_name,profession,organization,posted_at,"
            "posted_at_ts,ROW_NUMBER() OVER (PARTITION BY parent_id,project_id ORDER BY posted_at_ts IS NULL,"
            f"posted_at_ts DESC,message_id DESC) AS _n FROM messages WHERE project_id IN ({room_marks}) "
            f"AND parent_id IN ({root_marks}) AND body_state IS NOT 'deleted') WHERE _n=1",
            [*projects, *roots])} if roots else {}
        self.undated = {(r[0], r[1]) for r in db.execute(
            f"SELECT DISTINCT project_id,parent_id FROM messages WHERE project_id IN ({room_marks}) "
            f"AND parent_id IN ({root_marks}) AND posted_at_ts IS NULL", [*projects, *roots])} if roots else set()
        self.revisions = (observed_revisions(db, tuple(projects), message_ids=ids)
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
        # The own office's station IDs (empty when unknown), for the 自事業所宛て condition.
        self.stations = own_station_ids(db)
        # Check every available summary through the normal proof path. Only rows without
        # displayable lines need the much more expensive progress checks.
        visible = [row["message_id"] for row in rows if row.get("body_state") != "deleted"]
        candidates = message_extraction_candidates(db, visible) if len(visible) > 1 else set(visible)
        sources = source_rows(db, [mid for mid in visible if mid in candidates])
        self.summaries = {}
        self._progress_ids = []
        for mid in visible:
            lines, urgency, zones = (tiered_summary(db, mid, drug_candidates=False, clarity=True, source=sources[mid])
                                     if mid in candidates else ([], None, ()))
            parts = [part for line in lines for part in line.splitlines()]
            self.summaries[mid] = parts, urgency, zones
            if not parts:
                self._progress_ids.append(mid)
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
            marks = ",".join("?" * len(self._progress_ids))
            found = {r["message_id"]: r for r in self._db.execute(
                f"SELECT * FROM messages WHERE message_id IN ({marks})", self._progress_ids)}
            rows = [found[mid] for mid in self._progress_ids if mid in found]
            self._progresses = extraction_progress.message_progresses(self._db, rows, cfg=self.cfg())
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


def _post_text(db, row):
    """Keep the exact chat text, including missing and empty states. Attachments require a separate read."""
    body = None if row.get("body_state") == "deleted" else row.get("body_text")
    return original_post_text(db, row["message_id"], row, include_attachments=False) if body else body


def _message(view, row, reads):
    keys = ("message_id", "project_id", "parent_id", "sender_name", "posted_at",
            "posted_at_ts", "body_state", "body_complete", "reply_count", "stored_replies",
            "attachments", "metadata_flags", "reaction_actors", "physician_viewed",
            "patient_context")
    db, mid, deleted = view.db, row["message_id"], row.get("body_state") == "deleted"
    result = {key: row.get(key) for key in keys}
    result["patient_context"] = [_context_item(item, item["category"])
                                 for item in row.get("patient_context") or []]
    result["parent_available"] = not row.get("parent_id") or (row["project_id"], row["parent_id"]) in reads.parents
    result["body_text"] = _post_text(db, row)
    result["summary_lines"], urgency, zones = reads.summaries.pop(mid, ([], None, ()))
    result["summary_zones"] = _summary_zones(zones, result["body_text"] or "")
    sender = reads.senders[mid]
    result.update(profession=sender[0], organization=sender[1], sender_key=_sender_key(sender[2]),
                  sender_self=row["is_self_sender"], sender_own_station=row["is_own_station_sender"])
    own = row["is_self_sender"]
    metadata = {**row["message_metadata"], "own_post": own}
    # Who pressed each stamp, for every post as on the chat thread (one's own post counts others only).
    actors = row.get("reaction_actors") or reads.actors[mid]
    result["stamp_line"] = (thread_stamp_line(metadata, actors)
                            if stamp_counts(metadata) != {} or metadata["last_error"] else "")
    result["stamps"] = _stamps(metadata, actors)
    result["flags"] = flags(metadata, view._identity()[0])
    # True / False only on observed mentions and known own stations; None is "cannot tell", never "no".
    result["mention_own_station"] = mentions_own_station(metadata, reads.stations)
    result["summary_state"] = None if deleted else "done" if result["summary_lines"] else _summary_state(db, mid, reads)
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
                      attachments_ocr=[], stamps=None, flags=None, summary_state=None, urgency=None,
                      mention_own_station=None)
    result["summary_state_label"] = (None if result["summary_state"] in (None, "done") else
                                     SUMMARY_UNKNOWN_LABEL if result["summary_state"] == "unknown"
                                     else "要約 " + SUMMARY_EMPTY_LABELS[result["summary_state"]])
    return result


# Keyed per server process: a poster's key cannot be recomputed from the staff ID outside it.
_SENDER_KEY_SECRET = secrets.token_bytes(32)


def _sender_key(sender_id):
    """An opaque key that is equal for the same poster within this process (for grouping consecutive
    posts), or None when the poster is unknown; never the staff ID or name."""
    if sender_id is None:
        return None
    return hmac.new(_SENDER_KEY_SECRET, str(sender_id).encode(), hashlib.sha256).hexdigest()[:16]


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
    key = (row["project_id"], row["message_id"])
    reply = reads.replies.get(key)
    if reply is None:
        return None
    undated = key in reads.undated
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

    require_project(project, allowed)
    if type(page) is not int or not 0 <= page <= 100000 or role not in notify_views.CONTEXT_ROLES:
        raise ValueError("bad_arguments")
    if (section == "meds") != (message_id is not None) or since is not None and section not in CONTEXT_PANELS:
        raise ValueError("bad_arguments")
    cfg, now = load_config(), view.meta["generated_at"]
    projects, rows = _channel(view, allowed, project)
    extra = {}
    if section == "changes":
        extra["unit_kind"] = unit_kind(next((row for row in rows if row["project_id"] == projects[0]), None))
    if section == "meds":
        project = patient_channels.message_project(view.db, projects, project, message_id)
        projects = (project,)
        extra["project_id"] = project
    panels = [_panel(view, pid, section, page, role, message_id, since, cfg, now) for pid in projects]
    if len(panels) > 1:
        extra["project_ids"] = list(projects)
    data = _combined_panel(projects, panels, section, page)
    return {"snapshot": view.meta, "section": section, "panel": data, **extra}


def _combined_panel(projects, panels, section, page):
    if len(panels) == 1:
        return panels[0]
    return patient_channel_view.combined_panel(projects, panels, PANEL_LABELS[section], page)


def _panel(view, project, section, page, role, message_id, since, cfg, now, *, reply_statuses=None):
    import patient_brief

    if section == "meds":
        view._require_message(project, message_id)
        result = notify_views.meds_view(view.db, project, message_id, page=page, cfg=cfg)
    elif section == "summary":
        title, body = notify_views.patient_summary_text(view.db, project, cfg=cfg, now=now)
        result = {"title": title, "body": body}
    elif section == "signals":
        result = _signals(view, project)
    elif section == "measurements":
        result = _measurements_panel(view, project, page, cfg)
    elif section in CONTEXT_PANELS:
        # Without a visit to count from, changes compare against the first-view baseline.
        result = patient_brief.section(view.db, project, section, cfg=cfg, now=now, since=since, role=role, page=page,
                                       reply_statuses=reply_statuses)
    else:
        raise ValueError("unknown_view")
    items = [{key: item.get(key) for key in patient_brief.ITEM_KEYS}
             for item in result.get("items") or [] if item.get("project_id", project) == project]
    return {
        **{key: result.get(key) for key in ("title", "body", "head", "empty", "more", "notes", "page", "pages")},
        **({"measurements": result["measurements"]} if "measurements" in result else {}),
        "items": items}


def brief(view, allowed, project, *, since=None):
    """The MCS part of a visit sheet: the patient's visit-time views and open signals since the last visit."""
    from mcs_util import load_config
    import patient_brief

    require_project(project, allowed)
    projects = patient_channels.view_projects(view, allowed, project)
    cfg = load_config()
    records = [patient_brief.visit_brief(view, pid, cfg=cfg, since=since) for pid in projects]
    sections = [[*record["sections"], record["signals"]] for record in records]
    if len(projects) == 1:
        return {"snapshot": view.meta, "since": since, "sections": sections[0]}
    return {"snapshot": view.meta, "since": since, "project_ids": list(projects),
            "sections": [{"key": a["key"], "label": a["label"],
                          **patient_channel_view.combined_panel(projects, (a, b), a["label"])}
                         for a, b in zip(*sections, strict=True)]}


def _signals(view, project):
    import patient_brief

    return patient_brief.open_signals(view.db, project)


def counts(view, allowed, project):
    """Heading counts of one patient: open signals and request replies, each with whether it is confirmed."""
    require_project(project, allowed)
    projects = patient_channels.view_projects(view, allowed, project)
    return {"snapshot": view.meta, **_channel_counts(view, projects, _signal_counts(view), _settings())}


def _channel_counts(view, projects, signals, settings, *, judge_analysis=True):
    if len(projects) == 1:
        return {"open_signals": _open_signals(signals, projects[0]),
                "replies": _replies(view, projects[0], settings, judge_analysis=judge_analysis)}
    combined = patient_channel_view.combined_counts(
        [_open_signals(signals, pid) for pid in projects],
        [_replies(view, pid, settings, judge_analysis=judge_analysis) for pid in projects])
    return {"project_ids": list(projects), **combined}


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
    gen = _generation_id(view)
    key = ("reply-stats", project, digest)
    row = generation_store.get(gen, key, _MISSING)
    if row is _MISSING:
        row = _current_reply_rows(view, [project], digest).get(project)
        generation_store.set_bounded(gen, key, row, group="reply-stats", limit=_MAX_REPLY_STATS_ENTRIES)
    # The generation can outlive the row's expiry; an expired row is not a count.
    return row if row is not None and time.time() < row["valid_until"] else None


def _replies(view, project, settings, *, judge_analysis=True):
    """One patient's request-reply counts, read from the derived rows when current and otherwise
    built once per snapshot generation and reading of the settings.

    The patient list passes ``judge_analysis=False``: proving the analysis complete is a per-patient
    scan of the room's sources that no derived row carries, so a list row keeps its counts as a lower
    bound (``partial``) until the room is opened in this generation, then shows the opened reading."""
    gen = _generation_id(view)
    key = ("replies", project, settings[1])
    # Reply matching depends on the clock, so a kept result lasts until its evaluation expires.
    cached_replies = generation_store.get(gen, key)
    if cached_replies is not None and time.time() < cached_replies[1]:
        return cached_replies[0]
    counted = ("reply-counts", project, settings[1])
    cached_counts = generation_store.get(gen, counted)
    if cached_counts is not None and time.time() < cached_counts[1]:
        counts, valid_until = cached_counts
    else:
        counts, kept, valid_until = _count_replies(view, project, settings[0])
        if not kept:
            return counts
        generation_store.set_bounded(gen, counted, (counts, valid_until),
                                     group="reply-counts", limit=_MAX_REPLIES_ENTRIES)
    if counts["state"] == "failed" or not judge_analysis:
        return counts
    pending, kept = _analysis_pending(view, project, settings[0])
    replies = {**counts, "state": "partial" if pending else "observed"}
    if kept:
        generation_store.set_bounded(gen, key, (replies, valid_until),
                                     group="replies", limit=_MAX_REPLIES_ENTRIES)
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


def _count_replies(view, project, cfg):
    """``(counts, whether every read succeeded, when the evaluation expires)`` of the 連絡・返答の確認
    card's requests, ``state`` ``partial`` (a lower bound until the analysis is judged) or ``failed``."""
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
    return ({"requests": requests_total, "not_found": not_found, "unknown": unknown, "state": "partial"},
            True, valid_until)


def _build_replies(view, project, cfg):
    """``(counts, whether every read succeeded, when the evaluation expires)`` with the analysis judged:
    what the patient's heading and opened room read."""
    counts, kept, valid_until = _count_replies(view, project, cfg)
    if counts["state"] == "failed":
        return counts, kept, valid_until
    pending, judged = _analysis_pending(view, project, cfg)
    return {**counts, "state": "partial" if pending else "observed"}, kept and judged, valid_until


def _analysis_pending(view, project, cfg):
    """``(whether the analysis is unfinished, whether that judgment can be kept)``: while it is unfinished a
    request may not be recognised yet, so the counts are a lower bound, as the 連絡・返答の確認 card says.
    Without readable settings (``cfg`` None) completeness cannot be judged."""
    try:
        if cfg is None:
            return True, True
        import patient_context_refresh
        inference = patient_context_refresh.inference_coverage(view.db, project, cfg)
        return notify_views.analysis_incomplete({"coverage": {"inference": inference}}), True
    except sqlite3.OperationalError:
        return True, False
    except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
        # Deterministic on one immutable snapshot: cache the lower-bound state.
        return True, True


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
    # Only the authorized medical room has chart-level datasets.
    projects = patient_channels.view_projects(view, allowed, project)
    if len(projects) > 1:
        config["project_id"] = projects[0]
    data = registered_data(view.db, "detail", projects[0], None, unfetched_items=True)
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


def _search_hit(item, projects=()):
    """Keep the display range and the same OCR record id exposed by the scoped attachments view."""
    hit = {key: item[key] for key in ("text", "message_id", "source", "page", "byline",
                                      "original_available", "excerpt")}
    if len(projects) > 1:
        hit.update(project_id=item["project_id"], room_kind=patient_channels.ROOM_TYPES[projects.index(item["project_id"])])
    if item.get("source_span"):
        hit["source_span"] = item["source_span"]
    # Different files on the same post often share a name and page number.
    # Never forward the internal reference, source binding or document text here.
    if item["source"] == "attachment_ocr":
        kind, artifact, page = original_source_keys.parse(item["source_ref"]["key"])
        if kind == "attachment_ocr" and page == item["page"]:
            hit["artifact_id"] = artifact
    return hit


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
    projects = patient_channels.view_projects(view, allowed, project)
    channel = {"project_ids": list(projects)} if len(projects) > 1 else {}
    group = (project_identity(view.db, project) or {}).get("group") is True
    try:
        # A group room's MCS address is not derived from its ID, so its head line carries no link.
        cfg = _settings()[0]
        result = notify_views.patient_search_view(view.db, project, query, cfg=cfg or {}, cursor=position,
                                                  keep_message_id=True, room_link=not group,
                                                  settings_unreadable=cfg is None,
                                                  **({"channel_projects": projects} if channel else {}))
    except ValueError as exc:
        # parse_query's bad_query is a query that is not text, is too long, or has no search word left:
        # only the last (blank, punctuation, filters only) is an empty search.
        if str(exc) == "bad_query" and isinstance(query, str) and len(query) <= QUERY_LIMIT:
            raise ValueError("search_query_empty") from None
        if str(exc) != "patient_scope_unavailable":
            raise
        # Original sources of an archived or no-longer-permitted room are not read for search.
        return {"snapshot": view.meta, **channel, "state": "unavailable", "title": None, "head": [], "items": [], "notes": [],
                "empty": notify_views.SEARCH_SCOPE_UNAVAILABLE,
                "range_complete": False, "next_cursor": None}
    next_cursor = result["next_cursor"]
    return {"snapshot": view.meta, **channel, "state": "searched", "title": result["title"], "head": result["head"],
            "query_note": result["query_note"],
            "items": [_search_hit(item, projects) for item in result["items"]],
            # this range's unsearched material by kind, for adding up across 「続きを検索」 ranges
            "skipped": {key: result["skipped"][key] for key in SKIPPED_KEYS},
            "notes": result["notes"], "empty": result["empty"], "range_complete": result["range_complete"],
            "next_cursor": None if next_cursor is None else base64.urlsafe_b64encode(
                json.dumps(next_cursor, separators=(",", ":")).encode()).decode()}


_MEASUREMENT_PAGE_SIZE = 20
SEARCH_ALL_LIMIT = 100
SEARCH_ALL_SECONDS = 2.0
SEARCH_ALL_COVERAGE_SECONDS = 0.5


def _measurements_panel(view, project, page, cfg):
    """Source-bound measurement view for one authorized patient."""
    import measurement_reader

    now = view.meta["generated_at"]
    if not measurement_reader.patient_scope_valid(view.db, project):
        return notify_views.patient_context_list(
            view.db, project, "measurements", cfg=cfg or {}, since=None, now=now, measurement={})
    raw = measurement_reader.read_measurements(view.db, project, cfg=cfg or {})
    coverage = raw.get("coverage") or {}
    proj_cov = raw.get("projection_coverage") or {}
    if coverage.get("reader_state") != "bounded" or coverage.get("scope_state") != "observed":
        reason = coverage.get("reader_state")
        measurement = {"project_id": project, "items": [], "reason": reason}
    elif (coverage.get("deleted") or coverage.get("incomplete") or coverage.get("truncated")
          or coverage.get("correction_candidates") or coverage.get("invalid_items")
          or proj_cov.get("invalid_count")):
        measurement = {"project_id": project, "items": [], "reason": "source_relation_unconfirmed"}
    else:
        verified = [
            {key: item.get(key) for key in (
                "project_id", "message_id", "state", "kind", "key", "name", "value", "unit", "condition",
                "measured_on", "posted_at")}
            for item in raw.get("records") or []
            if (item.get("state") in ("observed", "history")
                and item.get("subject") == "patient"
                and item.get("verification") == "quote_supported")
        ]
        measurement = ({"project_id": project, "items": verified}
                       if verified else {"project_id": project, "items": [], "reason": "observations_unavailable"})
    rendered = notify_views.patient_context_list(
        view.db, project, "measurements", cfg=cfg or {}, since=None, now=now, measurement=measurement)
    all_items = rendered.get("items") or []
    src_items = measurement.get("items") or []
    for rendered_row, src_row in zip(all_items, src_items):
        if src_row.get("message_id") is not None:
            rendered_row["message_id"] = src_row["message_id"]
    total = len(all_items)
    pages = max(1, (total + _MEASUREMENT_PAGE_SIZE - 1) // _MEASUREMENT_PAGE_SIZE)
    cur = min(page, pages - 1)
    start = cur * _MEASUREMENT_PAGE_SIZE
    end = start + _MEASUREMENT_PAGE_SIZE
    return {**rendered, "items": all_items[start:end], "measurements": src_items[start:end],
            "page": cur, "pages": pages, "more": max(0, total - end)}


def _fold_indexed(text):
    """The whitespace-stripped casefold of ``text`` with, for each folded character, its index
    in the original: folding removes and expands characters, so a match position in the folded
    string is not a position in the display string without this map."""
    import unicodedata

    parts = []
    positions = []
    for idx, ch in enumerate(text):
        for sub in unicodedata.normalize("NFKC", ch).casefold():
            if sub.isspace():
                continue
            parts.append(sub)
            positions.append(idx)
    return "".join(parts), positions


def _excerpt(text, terms, *, width=160):
    """Build a bounded plain-text excerpt around the first matched term."""
    clean = " ".join((text or "").split())
    if len(clean) <= width:
        return clean
    folded, positions = _fold_indexed(clean)
    pos = -1
    for term in terms:
        idx = folded.find(term)
        if idx >= 0 and (pos < 0 or idx < pos):
            pos = idx
    if pos < 0:
        return clean[:width] + "…"
    # The match position belongs to the folded string; slice the display string at the
    # mapped display position or the excerpt can miss the term it advertises.
    display_pos = positions[pos]
    start = max(0, display_pos - width // 3)
    end = min(len(clean), start + width)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    return prefix + clean[start:end] + suffix


def _ocr_match_page(pages, terms):
    """Return (page_number, text) of the first validated OCR page holding every term."""
    from mcs_util import search_fold

    for entry in pages:
        folded = search_fold(entry["text"])
        if all(term in folded for term in terms):
            return entry["page"], entry["text"]
    return None, ""


def search_all(view, allowed, query, *, limit=50):
    """Search across the authorized scope within one bounded statement time.

    A scan that reaches its deadline is not a zero-match answer: it returns no unverified
    rows and marks the scan interrupted so the screen can say the search did not finish."""
    deadline = time.monotonic() + SEARCH_ALL_SECONDS
    import sql_deadline
    sql_deadline.stop_at(view.db, deadline, steps=1000, clock=time.monotonic)
    try:
        return _search_all(view, allowed, query, limit=limit, deadline=deadline)
    except sqlite3.OperationalError as error:
        if "interrupted" not in str(error).lower() or time.monotonic() < deadline:
            raise
    finally:
        sql_deadline.release(view.db)
    trimmed = query.strip() if isinstance(query, str) and len(query) <= QUERY_LIMIT else ""
    answered_limit = limit if type(limit) is int and 1 <= limit <= SEARCH_ALL_LIMIT else SEARCH_ALL_LIMIT
    coverage = {"range_complete": False, "rooms_incomplete": 0, "body_unavailable": 0,
                "ocr_pending": 0, "scan_interrupted": True}
    return {"snapshot": view.meta, "query": trimmed, "limit": answered_limit, "truncated": True,
            "scan_interrupted": True, "items": [], "coverage": coverage}


def _search_all_coverage(view, patient_sql, scope_sql, ocr_enabled):
    """Best-effort counts of material the cross-patient search could not inspect."""
    import attachment_ocr
    patient_columns = {row[1] for row in view.db.execute("PRAGMA table_info(patients)")}
    history_sql = " OR COALESCE(p.history_floor, 0) != -1" if "history_floor" in patient_columns else ""
    rooms_incomplete = view.db.execute(
        f"SELECT count(*) FROM patients p WHERE {patient_sql}"
        f" AND (COALESCE(p.fetch_state, '') != 'complete'{history_sql}){scope_sql}").fetchone()[0]
    body_unavailable = view.db.execute(
        "SELECT count(*) FROM messages m JOIN patients p ON p.project_id = m.project_id "
        "WHERE m.body_state IS NOT 'deleted' "
        "AND (m.body_state IS NOT 'full' OR m.body_text IS NULL) "
        f"AND {patient_sql}"
        f"{scope_sql}").fetchone()[0]
    ocr_pending = 0
    if ocr_enabled and table_exists(view.db, "artifacts") and table_exists(view.db, "attachments"):
        ocr_pending = view.db.execute(
            "SELECT count(*) FROM attachments att "
            "JOIN messages m ON m.message_id = att.message_id "
            "JOIN patients p ON p.project_id = m.project_id "
            "WHERE att.state IN ('downloaded', 'pruned') AND m.body_state IS NOT 'deleted' "
            f"AND {patient_sql}"
            f"{scope_sql} "
            "AND NOT EXISTS (SELECT 1 FROM artifacts a WHERE a.kind = ? "
            "AND a.project_id = m.project_id AND a.message_id = m.message_id AND json_valid(a.meta) "
            "AND json_extract(a.meta, '$.attachment_id') = att.attachment_id "
            "AND json_extract(a.content, '$.input_sha256') = att.sha256 "
            "AND json_extract(a.content, '$.input_bytes') = att.bytes "
            "AND json_extract(a.content, '$.schema') = ? "
            "AND json_extract(a.content, '$.runtime_contract') = ? "
            "AND json_extract(a.content, '$.state') IN ('complete', 'empty') "
            "AND NOT EXISTS (SELECT 1 FROM artifacts newer WHERE newer.kind = a.kind "
            "AND newer.project_id = a.project_id AND newer.message_id = a.message_id "
            "AND newer.artifact_id > a.artifact_id AND json_valid(newer.meta) "
            "AND json_extract(newer.meta, '$.attachment_id') = att.attachment_id))",
            [attachment_ocr.KIND, attachment_ocr.SCHEMA, attachment_ocr.RUNTIME_CONTRACT]).fetchone()[0]
    return {"range_complete": not (rooms_incomplete or body_unavailable or ocr_pending),
            "rooms_incomplete": rooms_incomplete, "body_unavailable": body_unavailable,
            "ocr_pending": ocr_pending}


def _search_all(view, allowed, query, *, limit=50, deadline=None):
    """Uncapped cross-patient search body; ``search_all`` owns its statement deadline."""
    from mcs_util import search_fold

    if not isinstance(query, str) or len(query) > QUERY_LIMIT:
        raise ValueError("bad_query")
    if type(limit) is not int or not 1 <= limit <= SEARCH_ALL_LIMIT:
        raise ValueError("bad_arguments")
    trimmed = query.strip()
    terms = [search_fold(word) for word in trimmed.split() if search_fold(word)]
    if not terms:
        raise ValueError("search_query_empty")
    empty_coverage = {"range_complete": True, "rooms_incomplete": 0, "body_unavailable": 0, "ocr_pending": 0}
    if allowed is not None and not allowed:
        return {"snapshot": view.meta, "query": trimmed, "limit": limit, "truncated": False, "items": [],
                "coverage": empty_coverage}
    register_search_fold(view.db)
    from patient_read_scope import patient_available_sql
    patient_sql = patient_available_sql("p")
    cfg = _settings()[0] or {}
    import attachment_ocr
    ocr_enabled = (isinstance(cfg.get("attachment_ocr"), dict)
                   and cfg["attachment_ocr"].get("enabled") is True and not attachment_ocr.config_error(cfg))
    scope_sql = ""
    if allowed is not None:
        import scope_temp
        scope_sql = " AND p.project_id IN (SELECT project_id FROM " + scope_temp.project_table(
            view.db, sorted(allowed)) + ")"
    chat_conds = " AND ".join("instr(mcs_fold(m.body_text), ?) > 0" for _ in terms)
    chat_rows = view.db.execute(
        "SELECT m.project_id, m.message_id, m.sender_name, m.posted_at, m.posted_at_ts, "
        "m.body_text, p.patient_name "
        "FROM messages m JOIN patients p ON p.project_id = m.project_id "
        "WHERE m.body_state = 'full' AND m.body_text IS NOT NULL AND m.body_text != '' "
        f"AND {patient_sql} "
        f"{scope_sql} AND {chat_conds} "
        f"ORDER BY COALESCE(m.posted_at_ts, {UNKNOWN_TIME}) DESC, m.message_id DESC LIMIT ?",
        [*terms, limit + 1],
    ).fetchall()
    chat_truncated = len(chat_rows) > limit
    hits = []
    for row in chat_rows[:limit]:
        hits.append({
            "source": "chat",
            "project_id": row["project_id"],
            "patient_name": row["patient_name"],
            "message_id": row["message_id"],
            "sender_name": row["sender_name"],
            "posted_at": row["posted_at"],
            "posted_at_ts": row["posted_at_ts"],
            "excerpt": _excerpt(row["body_text"], terms),
            "page": None,
            "artifact_id": None,
        })
    ocr_truncated = False
    if ocr_enabled and table_exists(view.db, "artifacts") and table_exists(view.db, "attachments"):
        # Each term must hit the text of one page (as _ocr_match_page reads it), never the artifact
        # JSON around it: a term found only in a hash or a byte count would otherwise use up the
        # candidate limit before the artifacts whose text really matches.
        page_conds = " AND ".join("instr(mcs_fold(json_extract(pg.value, '$.text')), ?) > 0" for _ in terms)
        # Currency is the reader's condition (attachment_ocr.current): the attachment still holds or
        # held its text, only its newest artifact counts, and only a completed one. A stale complete
        # artifact behind a newer failed one, or of a withdrawn attachment, must not be returned.
        ocr_rows = view.db.execute(
            "SELECT a.artifact_id, a.project_id, a.message_id, att.attachment_id, "
            "m.sender_name, m.posted_at, m.posted_at_ts, p.patient_name "
            "FROM artifacts a "
            "JOIN messages m ON m.message_id = a.message_id AND m.project_id = a.project_id "
            "JOIN patients p ON p.project_id = a.project_id "
            "JOIN attachments att ON att.attachment_id = json_extract(a.content, '$.attachment_id') "
            "AND att.message_id = a.message_id "
            "AND json_extract(a.content, '$.input_sha256') = att.sha256 "
            "AND json_extract(a.content, '$.input_bytes') = att.bytes "
            "WHERE a.kind = ? AND json_valid(a.meta) "
            "AND json_extract(a.meta, '$.attachment_id') = att.attachment_id "
            "AND NOT EXISTS (SELECT 1 FROM artifacts newer WHERE newer.kind = a.kind "
            "AND newer.project_id = a.project_id AND newer.message_id = a.message_id "
            "AND newer.artifact_id > a.artifact_id AND json_valid(newer.meta) "
            "AND json_extract(newer.meta, '$.attachment_id') = att.attachment_id) "
            "AND att.state IN ('downloaded', 'pruned') "
            "AND json_extract(a.content, '$.schema') = ? "
            "AND json_extract(a.content, '$.runtime_contract') = ? "
            "AND json_extract(a.content, '$.state') IN ('complete', 'empty') "
            "AND m.body_state IS NOT 'deleted' "
            f"AND {patient_sql} "
            f"{scope_sql} AND EXISTS (SELECT 1 FROM json_each(a.content, '$.pages') pg WHERE {page_conds}) "
            # Tie-breaks mirror the final ordering (message id first): a truncated candidate set
            # must keep the rows the merged result would have preferred.
            f"ORDER BY COALESCE(m.posted_at_ts, {UNKNOWN_TIME}) DESC, m.message_id DESC, a.artifact_id DESC LIMIT ?",
            [attachment_ocr.KIND, attachment_ocr.SCHEMA, attachment_ocr.RUNTIME_CONTRACT, *terms, limit + 1],
        ).fetchall()
        ocr_truncated = len(ocr_rows) > limit
        for row in ocr_rows[:limit]:
            # The reader's own check settles validity (engine, page hashes, patient scope).
            document = attachment_ocr.current(view.db, row["attachment_id"], row["project_id"])
            if document is None or document["artifact_id"] != row["artifact_id"]:
                continue
            page_num, page_text = _ocr_match_page(document["pages"], terms)
            if not page_text:
                continue
            hits.append({
                "source": "attachment_ocr",
                "project_id": row["project_id"],
                "patient_name": row["patient_name"],
                "message_id": row["message_id"],
                "sender_name": row["sender_name"],
                "posted_at": row["posted_at"],
                "posted_at_ts": row["posted_at_ts"],
                "excerpt": _excerpt(page_text, terms),
                "page": page_num,
                "artifact_id": row["artifact_id"],
            })
    hits.sort(key=lambda item: (item["posted_at_ts"] if type(item["posted_at_ts"]) in (int, float) else UNKNOWN_TIME,
                                item["message_id"] or 0), reverse=True)
    truncated = chat_truncated or ocr_truncated or len(hits) > limit
    coverage_deadline = time.monotonic() + SEARCH_ALL_COVERAGE_SECONDS
    if deadline is not None:
        coverage_deadline = min(coverage_deadline, deadline)
    import sql_deadline
    sql_deadline.stop_at(view.db, coverage_deadline, steps=1000, clock=time.monotonic)
    try:
        coverage = _search_all_coverage(view, patient_sql, scope_sql, ocr_enabled)
    except sqlite3.OperationalError as error:
        if "interrupted" not in str(error).lower():
            raise
        coverage = {"range_complete": False, "rooms_incomplete": 0, "body_unavailable": 0,
                    "ocr_pending": 0, "scan_interrupted": True}
    return {"snapshot": view.meta, "query": trimmed, "limit": limit, "truncated": truncated,
            "items": hits[:limit], "coverage": coverage}


CHATS_LIMIT = 50
CHATS_REPLIES_LIMIT = 30


def chats(view, allowed, *, project=None, cursor=None, replies_cursor=None):
    """Newest-first feed of processed posts across the caller's scope, or one patient's rooms.

    The same per-post processing as the room timeline applies (summaries, stamps, urgency), so the
    workspace renders these rows with the unchanged post cards. Roots and replies page separately:
    ``cursor`` continues the roots only, ``replies_cursor`` the replies only (bound to the same scope,
    room set and generation as the first page)."""
    if cursor is not None and replies_cursor is not None:
        raise ValueError("bad_arguments")
    rooms, column = None, {}
    if project is not None:
        require_project(project, allowed)
        projects, rooms = _channel(view, allowed, project)
    elif allowed is not None:
        projects = sorted(allowed)
    else:
        from patient_read_scope import patient_available_sql
        projects = [row["project_id"] for row in view.db.execute(
            "SELECT project_id FROM patients WHERE " + patient_available_sql() + " ORDER BY project_id")]
    if projects:
        # Scope selection names rooms directly: a revoked room never reads through any branch. An archived
        # room stays out of every feed, while a directly opened column keeps its already collected history.
        excluded = {row[0] for row in view.db.execute(
            "SELECT project_id FROM patients WHERE (fetch_state = 'forbidden' OR COALESCE(fetch_reason, '') IN "
            "('forbidden', 'permission_denied', 'access_revoked') OR (? IS NULL AND is_archived != 0))"
            " AND project_id IN (" + ",".join("?" for _ in projects) + ")",
            (project, *projects))}
        projects = [pid for pid in projects if pid not in excluded]
    if project is not None:
        # The column names the rooms it reads; empty only when every room was closed to it. A room the
        # snapshot's patients do not list is read as before and said apart from a closed one.
        column = {"project_ids": list(projects),
                  "column_state": "unknown_room" if not rooms else "ok" if projects else "no_access"}
    if not projects:
        return {"snapshot": view.meta, "items": [], "next_cursor": None, "replies": [], "replies_truncated": False,
                "replies_next_cursor": None, **column}
    rows, next_cursor = [], None
    if replies_cursor is None:
        page = view._messages("timeline", projects[0], CHATS_LIMIT, cursor, None, None, None, None,
                              projects=tuple(projects), chat_page=True)
        rows, next_cursor = page["items"], page["next_cursor"]
    # Late answers to old roots never enter the roots-only feed, so the first page carries
    # the scope's newest replies independently and ``replies_next_cursor`` continues them.
    # They merge into the column by their own posted time; paging older roots does not re-read them.
    reply_rows, replies_next_cursor = [], None
    if cursor is None:
        reply_page = view._messages("replies", projects[0], CHATS_REPLIES_LIMIT, replies_cursor, None, None, None,
                                    None, projects=tuple(projects), chat_page=True)
        reply_rows, replies_next_cursor = reply_page["items"], reply_page["next_cursor"]
    both = rows + reply_rows
    # One read of the page's per-post details for every room on it, not one per room.
    reads = _PageReads(view, both)
    # Names, units and kinds come from the rooms read once: the column's own rooms, or for the feed the
    # scope's rooms paired once per page, so a feed row's unit is the first room of its own column.
    if project is not None:
        units = dict.fromkeys(projects, (projects[0],))
    elif both:
        rooms = patient_channels.rooms(view.db, allowed)
        units = patient_channels.pairs(rooms, separate=getattr(view, "separate_projects", ()))
    else:
        rooms, units = [], {}
    by_room = {row["project_id"]: row for row in rooms or ()}

    def build(row):
        pid = row["project_id"]
        message = _message(view, row, reads)
        room = by_room.get(pid)
        message["patient_name"] = room and room["patient_name"]
        message["unit_id"] = units.get(pid, (pid,))[0]
        message["unit_kind"] = unit_kind(room)
        if project is not None and len(projects) > 1:
            message["room_kind"] = patient_channels.ROOM_TYPES[projects.index(pid)]
        return message

    messages = [build(row) for row in rows]
    replies = [build(row) for row in reply_rows]
    excerpts = _reply_parent_excerpts(view.db, reply_rows)
    for row, message in zip(reply_rows, replies):
        message["reply_card"] = excerpts.get((row["project_id"], row["parent_id"]))
    return {"snapshot": view.meta, "items": messages, "next_cursor": next_cursor,
            "replies": replies, "replies_truncated": replies_next_cursor is not None,
            "replies_next_cursor": replies_next_cursor, **column}


def _reply_parent_excerpts(db, reply_rows):
    """One quoted line of context for a feed reply card: the root's author, time, opening text and
    ``body_state``. A deleted root keeps its state but never quotes its retained text; a root the
    collection never stored has no card (the reply's ``parent_available`` is false)."""
    # (room, root) of each reply; one read for every room on the page, bound back to each reply's own room.
    pairs = {(row["project_id"], row["parent_id"]) for row in reply_rows if row.get("parent_id") is not None}
    if not pairs:
        return {}
    projects, ids = sorted({pid for pid, _ in pairs}), sorted({mid for _, mid in pairs})
    excerpts = {}
    for r in db.execute(
            "SELECT project_id,message_id,sender_name,posted_at,posted_at_ts,substr(COALESCE(body_text,''),1,120),"
            f"body_state FROM messages WHERE project_id IN ({','.join('?' * len(projects))}) "
            f"AND message_id IN ({','.join('?' * len(ids))})", [*projects, *ids]):
        if (r[0], r[1]) in pairs:
            excerpts[(r[0], r[1])] = {
                "parent_id": r[1], "sender_name": r[2], "posted_at": r[3], "posted_at_ts": r[4],
                "snippet": None if r[6] == "deleted" else r[5], "body_state": r[6]}
    return excerpts


def digest(view, allowed, *, days=1, actor=None):
    """Cross-patient digest over 1-7 days within the caller's authorized scope (/mcs-summary equivalent)."""
    import notify_digest

    if type(days) is not int or not 1 <= days <= notify_digest.MAX_DAYS:
        raise ValueError("bad_arguments")
    cfg = _settings()[0] or {}
    result = notify_digest.view(view.db, cfg, f"days:{days}", allowed=allowed,
                                now=view.meta["generated_at"], names=True, actor=actor)
    if "error" in result:
        raise ValueError("bad_arguments")
    return {"snapshot": view.meta, "days": days,
            "parts": result["parts"], "project_ids": result["project_ids"]}


def drug_search(view, query):
    """Search the active approved drug dictionary, falling back to the bundled drug catalog."""
    import notify_drug_views

    if not isinstance(query, str) or len(query) > QUERY_LIMIT:
        raise ValueError("bad_query")
    trimmed = query.strip()
    if not trimmed:
        return {"query": "", "source": "none", "head": [], "items": [], "more": 0,
                "empty": "検索する薬名を入力してください。"}
    cfg = _settings()[0] or {}
    res = notify_drug_views.drug_search_view(view.db, cfg, 0, trimmed)
    if res.get("head"):
        return {
            "query": trimmed,
            "source": "dictionary",
            "title": res.get("title"),
            "head": res.get("head") or [],
            "items": [{"text": item["text"]} for item in res.get("items") or []],
            "more": res.get("more", 0),
            "empty": res.get("empty"),
        }
    try:
        cat = drugs(trimmed)
    except ValueError:
        return {"query": trimmed, "source": "none", "head": [], "items": [], "more": 0,
                "empty": "検索する薬名を入力してください。"}
    head = []
    if res.get("empty"):
        head.append(f"薬剤辞書の状態: {res['empty']}この検索は医薬品マスター側を使いました。")
    catalog_state = {
        "active": "医薬品マスター: 承認済み辞書を使用しています。",
        "unconfigured": "医薬品マスター: 設定されていないため、候補はありません。",
        "unapproved": "医薬品マスター: 未承認のため、候補は表示できません。",
        "invalid": "医薬品マスター: 読み込めないため、候補は表示できません。",
    }.get(cat["status"])
    if catalog_state:
        head.append(catalog_state)
    return {
        "query": trimmed,
        "source": "catalog",
        "status": cat["status"],
        "head": head,
        "items": cat["items"],
        "more": 0,
        "empty": "一致する候補はありません。一般名・製品名など別の表記でも試してください。",
    }

"""Build a source-bound patient rollup from a single borrowed snapshot."""
import contextlib
from datetime import date, datetime, timedelta
import json
import re
import sqlite3
import sys
import clinical_scope
from clinical_values import patient_item_scope, patient_current_vitals
from clinical_medication_text import fold_surface
from clinical_labs import lab_analyte, lab_candidate
import patient_context
import patient_context_projection as context_state
import inference_version as inference
import inference_dependency_loss as dependency_loss
from patient_context import context_items, extract_context, merged_context
from mcs_queries import JST, karte_summary_current, karte_summary_block, item_unverified, decode_current_extractions
from mcs_util import locate_quote_span
from self_identity import normalize_sender_id
from drug_map import current_refs
import rollup_source_pages
from rollup_source_pages import (_acquisition_state, _attachment_count, _check_deadline, _empty_body_proofs,
                                 _rollup_source_pages)
from rollup_vitals import (_dated_vitals, _has_patient_vital, _noncurrent_vital_reference, _note_post_day,
                           _posted_measurement_day)
from rollup_request_replies import _match_request_replies


KIND = "patient_rollup"


STALE_DAYS = 21          # message unseen this long while siblings refresh


# Bump when persisted rollup content changes shape, or when a scope/guard
# change alters what build_rollup keeps: dirty_projects() and completion
# caches invalidate rows stamped with another version
# (10: source-bound pharmacy reports; 11: vital owners
# written without a particle and oxygen flows are not patient readings;
# 12: per-request, current Loop evidence replaces thread-wide reply inference;
# 13: retain every accepted reply relation and its source in posting-time order;
# 14: measurement order requires source-bound measurement time and coverage;
# 15: re-evaluate clinical assertions under the updated scope rules;
# 16: attachment coverage and missing message bodies are checked;
# 17: adjacent source retractions cannot confirm a vital value;
# 18: recheck stored medication dose uncertainty and self/other owners).
# Rebuilds rewrite artifacts; automatic card rendering does not read patient_rollup.
PERIOD_CHECK_VERSION = 18


# Pre-9 rollup keys; readers map them to the current names until rebuilt.
_LEGACY_KEYS = {"current_med_period": "med_period_candidate",
                "possibly_deleted": "unrefreshed_message_ids"}


PHARMACY_STATE_LIMIT = 100


MEASUREMENT_REPORT_LIMIT = 100


def _dicts(value) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] \
        if isinstance(value, list) else []


# Requests kept in a cached rollup; the patient-context reply view rebuilds without a limit.
REQUEST_LIMIT = 15


def _collect_requests(m, v1, lm, root, ts, sender_id, requests, req_thread, request_limit):
    """Append one message's v1/llm request rows to the rollup lists."""
    for rq in _dicts(v1.get("requests")):
        row = {"kind": rq.get("kind"), "ctx": rq.get("ctx"),
               "at": m["posted_at"], "mid": m["message_id"]}
        requests.append(row)
        # Rule-only requests share the LLM rows' reply scan and cap, so an
        # unevaluated thread reply is never shown as 記録なし.
        if request_limit is None or len(requests) <= request_limit:
            req_thread.append((row, root, ts, sender_id))
    # negated/speculative/ungrounded requests stay flagged for the
    # readers; any flag other than a literal False fails closed
    for rq in _dicts(lm.get("requests")):
        row = {"kind": rq.get("to"), "ctx": rq.get("action"),
               "at": m["posted_at"], "mid": m["message_id"],
               "unverified": item_unverified(rq)}
        # #20 request kind/condition/due_text under NEW keys — "kind"
        # already means the addressee for mcs-read-model/1 readers
        for src, dst in (("kind", "req_kind"), ("condition", "condition"),
                         ("due_text", "due_text")):
            if isinstance(rq.get(src), str) and rq[src]:
                row[dst] = rq[src]
        requests.append(row)
        # Only returned requests need a reply scan. The ordinary rollup
        # keeps its cap; an explicit full read checks every request.
        if request_limit is None or len(requests) <= request_limit:
            req_thread.append((row, root, ts, sender_id))


def _stored_lab_ok(r) -> bool:
    """A stored lab report whose fields have the types lab_candidate reads."""
    value = r.get("value", "")
    return (type(value) in (str, int, float)
            and all(r.get(k) is None or isinstance(r.get(k), str) for k in ("unit", "evidence", "measured_on")))


_NEGATED_CANCEL = re.compile(r"(?:で|に|と)?(?:は|も)?(?:なら|あり|し|なり|され)?(?:ない|なく|ません|ず)|(?:では|じゃ)")

# A predicate that already ended a clause before a comma marks a different
# matter: 「9/15の測定値は正常です、訪問は9/22に延期」 does not move the 9/15 visit.
_CLAUSE_PREDICATE_COMMA = re.compile(
    r"(?:です|ます|した|だ|である|いる|ある|なる|おく|もらう|あげる|くれる|"
    r"ください|ましょう|ません|ない|ぬ|んだ|のだ|という|ました|でした|"
    r"ませんでした|なかった|でない|じゃない|でしょう|だろう|はず|べき|たい|"
    r"らしい|ようだ|みたい)[ \t　]*[、,]")


def _track_next_planned(state, m, v1, patient_name, as_of):
    """Advance the newest-first next-plan scan by one message.

    ``state`` is ``[next_planned, closed, cancelled]``: a later cancellation of
    a date hides that older plan, and a past or cancelled newest plan supersedes
    every older one."""
    next_planned, closed, cancelled = state
    if next_planned is not None or closed:
        return
    if m["body_state"] in (None, "full") and isinstance(m["body_text"], str):
        cancelled |= _cancelled_visit_dates(m["body_text"], patient_name, reference_ts=m["posted_at_ts"])
    planned = v1.get("next_planned")
    if isinstance(planned, str) and planned:
        try:
            day = date.fromisoformat(planned[:10])
        except ValueError:
            day = None
        if day is None or (day >= as_of and (day.month, day.day) not in cancelled
                           and day.isoformat() not in cancelled):
            state[0] = planned
        else:
            state[1] = True


def _cancelled_visit_dates(body, patient_name=None, reference_ts=None):
    """Visit dates this post marks cancelled, postponed or undecided: (month, day) or ISO when a year is written.

    A yearless date is bound to its nearest occurrence on or after the post's own
    date when ``reference_ts`` is known, so a cancellation written in one year
    no longer hides a plan dated the same month-day of every later year."""
    from rules_message import _NEXT_CANCELLED  # shortcut: reuses the rule extractor's cancel cue without a RULE_VERSION bump
    reference = None
    if type(reference_ts) in (int, float):
        reference = datetime.fromtimestamp(reference_ts, JST).date()
    out, previous = set(), None
    for match in re.finditer(r"(?<!\d)(?:(\d{4})[-－/／年])?(\d{1,2})[-－/／月](\d{1,2})(?!\d)日?", body):
        year, month, day = (int(v) if v else None for v in match.groups())
        try:
            parsed = date(year if year is not None else 2000, month, day)
        except ValueError:
            key = None
        else:
            if year is not None:
                key = parsed.isoformat()
            elif reference is not None:
                bound_year = reference.year if (month, day) >= (reference.month, reference.day) else reference.year + 1
                try:
                    key = date(bound_year, month, day).isoformat()
                except ValueError:
                    key = (month, day)
            else:
                key = (month, day)
        after = body[match.end():]
        postponed = re.match(r"[ \t　]*[にへ][ \t　]*延期", after)
        if postponed is not None:
            # 「AはBに延期」: B is the new date; A, earlier in the same clause, is the cancelled one
            middle = body[previous[2]:match.start()] if previous is not None else ""
            if (previous is not None and key is not None
                    and not re.search(r"[。！？!?\n]", middle)
                    and not _CLAUSE_PREDICATE_COMMA.search(middle)):
                tail = after[postponed.end():]
                scope = clinical_scope.patient_source_scope(
                    body, previous[1], match.end() + postponed.end(),
                    patient_name=patient_name, provider_fields=True)
                # the patient's own, affirmative postponement only (same scope gate as the extractor)
                if scope not in ("family", "other", "unknown", "conditional") and not _NEGATED_CANCEL.match(tail):
                    out.add(previous[0])
        elif key is not None and (cue := _NEXT_CANCELLED.match(after)):
            tail = after[cue.end():]
            scope = clinical_scope.patient_source_scope(body, match.start(), match.end() + cue.end(),
                                                        patient_name=patient_name, provider_fields=True)
            # the patient's own, affirmative, unconditional cancellation only (same scope gate as the extractor)
            if scope not in ("family", "other", "unknown", "conditional") and not _NEGATED_CANCEL.match(tail):
                out.add(key)
        previous = (key, match.start(), match.end()) if key is not None else None
    return out


def request_valid_until(generated_at, posted_ts) -> float:
    """First clock boundary after which a request rollup evaluated at ``generated_at``
    no longer equals a fresh one: the next JST day (next-planned resolution and reply
    windows are day-granular) or the first post whose timestamp was still ahead
    (reply matching admits a reply only once its timestamp has arrived)."""
    day = datetime.fromtimestamp(generated_at, JST).date() + timedelta(days=1)
    bounds = [datetime.combine(day, datetime.min.time(), JST).timestamp()]
    bounds.extend(ts for ts in posted_ts if type(ts) in (int, float) and ts > generated_at)
    return min(bounds)


def materialized_time_fresh(payload) -> bool:
    """A materialized read-model row freezes time-dependent evaluation when it was
    computed, so it reflects a fresh computation only until its ``valid_until``.
    A row from before that key was stored lasts for its JST day."""
    generated = payload.get("generated_at") if isinstance(payload, dict) else None
    if type(generated) not in (int, float) or not 0 < generated < 1e13:
        return False
    now = rollup_source_pages.time.time()
    if "valid_until" in payload:
        until = payload["valid_until"]
        return type(until) in (int, float) and generated <= now < until
    return datetime.fromtimestamp(generated, JST).date() == datetime.fromtimestamp(now, JST).date()


def build_request_rollup(db, project_id: int, *, cfg=None, deadline=None) -> dict:
    """The request/reply and next-planned rows of build_rollup, without its clinical aggregation."""
    _check_deadline(deadline)
    try:
        row = db.execute("SELECT payload FROM patient_request_rollup WHERE project_id=?",
                         (project_id,)).fetchone()
    except sqlite3.OperationalError as error:
        if "no such table" not in str(error):
            raise
        row = None
    if row is not None:
        try:
            payload = json.loads(row[0])
        except (ValueError, TypeError):
            payload = None
        if isinstance(payload, dict) and materialized_time_fresh(payload):
            return payload
    db.execute('SAVEPOINT rollup_request_read')
    try:
        result = _build_request_rollup(db, project_id, cfg=cfg, deadline=deadline)
        _check_deadline(deadline)
    except BaseException as error:
        try:
            db.execute('RELEASE rollup_request_read')
        except sqlite3.Error:
            pass  # SQLite may already have rolled back the savepoint.
        if _invalid_sqlite_text(error):
            raise RollupSourceUnverified('rollup_source_utf8_unverified') from None
        raise
    else:
        db.execute('RELEASE rollup_request_read')
        return result


def _build_request_rollup(db, project_id: int, *, cfg=None, deadline=None) -> dict:
    """Reproduce build_rollup's request collection exactly, reading only what requests need."""
    patient = db.execute("SELECT patient_name FROM patients WHERE project_id=?", (project_id,)).fetchone()
    patient_name = patient[0] if patient else None
    message_sql = """
      SELECT message_id, posted_at, posted_at_ts, body_text, sender_id, parent_id, body_state
      FROM messages WHERE project_id=? ORDER BY posted_at_ts DESC, message_id DESC
    """
    # Same as-of boundary as build_rollup: captured only after every source
    # row has been fetched, so a first pass consumes the rows before the second
    # decodes their artifacts. Both passes observe this one borrowed snapshot.
    msg_count = 0
    with contextlib.ExitStack() as initial_read:
        initial_cursor = db.execute(message_sql, (project_id,))
        initial_read.callback(_close_rollup_cursor, initial_cursor)
        while page := initial_cursor.fetchmany(64):
            _check_deadline(deadline)
            msg_count += len(page)
    generated_at = rollup_source_pages.time.time()
    if not msg_count:
        return {"generated_at": generated_at, "valid_until": request_valid_until(generated_at, ())}
    as_of = datetime.fromtimestamp(generated_at, JST).date()
    requests = []
    req_thread = []
    msgs = []
    plan = [None, False, set()]
    cursor = db.execute(message_sql, (project_id,))
    try:
        while page := cursor.fetchmany(64):
            _check_deadline(deadline)
            ids = [row["message_id"] for row in page]
            arts = rollup_source_pages._current_extraction_page(db, project_id, ids)
            for m in page:
                msgs.append({key: m[key] for key in ("message_id", "posted_at", "posted_at_ts",
                                                     "sender_id", "parent_id", "body_state")})
                ts = m["posted_at_ts"] or 0
                sender_id = normalize_sender_id(m["sender_id"])
                v1, lm, _llm, _has_fact_source = decode_current_extractions(arts.get(m["message_id"], {}))
                root = m["parent_id"] or m["message_id"]
                _collect_requests(m, v1, lm, root, ts, sender_id, requests, req_thread, None)
                _track_next_planned(plan, m, v1, patient_name, as_of)
    finally:
        _close_rollup_cursor(cursor)
    next_planned = plan[0]
    # generated_at and valid_until ride along even when empty: a materialized
    # row's freshness is judged against when it was computed.
    out = {"generated_at": generated_at,
           "valid_until": request_valid_until(generated_at, (m["posted_at_ts"] for m in msgs))}
    _match_request_replies(db, project_id, req_thread, requests, msgs, generated_at, cfg=cfg)
    if requests:
        out["recent_requests"] = requests
    if next_planned:
        out["next_planned"] = next_planned
    return out


def _close_rollup_cursor(cursor):
    """Close an owned cursor without masking an already active failure."""
    active_error = sys.exc_info()[0] is not None
    try:
        cursor.close()
    except sqlite3.Error:
        if not active_error:
            raise


def build_rollup(db, project_id: int, *, request_limit: int | None = REQUEST_LIMIT, cfg=None, deadline=None,
                 count_all_requests=False) -> dict:
    # All source, artifact and progress checks must observe the same snapshot.
    # Releasing a nested savepoint leaves the caller's transaction untouched.
    _check_deadline(deadline)
    db.execute('SAVEPOINT rollup_build_read')
    try:
        with contextlib.ExitStack() as resources:
            result = _build_rollup(db, project_id, request_limit=request_limit, cfg=cfg, resources=resources, deadline=deadline,
                                count_all_requests=count_all_requests)
            _check_deadline(deadline)
    except BaseException as error:
        try:
            db.execute('RELEASE rollup_build_read')
        except sqlite3.Error:
            pass  # SQLite may already have rolled back the savepoint.
        if _invalid_sqlite_text(error):
            raise RollupSourceUnverified('rollup_source_utf8_unverified') from None
        raise
    else:
        db.execute('RELEASE rollup_build_read')
        return result


def _build_rollup(db, project_id: int, *, request_limit: int | None = REQUEST_LIMIT, cfg=None, resources, deadline=None,
                  count_all_requests=False) -> dict:
    patient = db.execute("SELECT patient_name FROM patients WHERE project_id=?", (project_id,)).fetchone()
    patient_name = patient[0] if patient else None
    measurement_complete, fetch_status, history_status, pending_jobs = _acquisition_state(db, project_id)
    attachments = _attachment_count(db, project_id)
    measurement_complete = measurement_complete and attachments == 0
    # Legacy read-only snapshots may lack observation time; NULL stays unknown.
    message_columns = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
    refreshed = "updated_seen" if "updated_seen" in message_columns else "NULL"
    # The original snapshot checked empty-body proofs before reading source
    # rows and choosing generated_at. Repeat that order without retaining the
    # patient-wide proof map; the later page read supplies per-message proofs.
    _empty_body_proofs(db, project_id, html_available="body_html" in message_columns, discard=True, deadline=deadline)
    message_sql = f"""
      SELECT message_id, project_id, posted_at, posted_at_ts, body_text, sender_id, sender_name, sender_type,
             parent_id, {refreshed} AS updated_seen, body_state, content_hash
      FROM messages WHERE project_id=? ORDER BY posted_at_ts DESC, message_id DESC
    """
    # Preserve the old as-of boundary: it was captured only after every
    # source row had been fetched. The first pass is bounded in memory;
    # the second consumes the same rows on this same borrowed snapshot.
    msg_count = reply_count = 0
    newest_at = newest_ts = None
    with contextlib.ExitStack() as initial_read:
        initial_cursor = db.execute(message_sql, (project_id,))
        initial_read.callback(_close_rollup_cursor, initial_cursor)
        while page := initial_cursor.fetchmany(64):
            _check_deadline(deadline)
            if not msg_count:
                newest_at, newest_ts = page[0]['posted_at'], page[0]['posted_at_ts']
            msg_count += len(page)
            reply_count += sum(1 for row in page if row['parent_id'])
    generated_at = rollup_source_pages.time.time()
    out: dict = {"project_id": project_id, "generated_at": generated_at,
                 inference.VERSION_KEY: inference.CURRENT_VERSION,
                 "msg_count": msg_count, "reply_count": reply_count}
    cursor = db.execute(message_sql, (project_id,)) if msg_count else None
    if cursor is not None:
        resources.callback(_close_rollup_cursor, cursor)
        first_page = cursor.fetchmany(64)
        if not first_page:
            raise RollupSourceUnverified('rollup_source_page_unavailable')
    else:
        first_page = []
    # 連携サマリー (#21): the newest karte_summary artifact, or None when
    # never fetched — 空 (fetched, nothing registered) stays distinct.
    ks = karte_summary_current(db, project_id)
    out["karte_summary"] = None if ks is None else {
        **karte_summary_block(ks), "fetched_at": ks.get("fetched_at")}
    context = {}
    if ks and isinstance(ks.get("comment"), str):
        for item in context_items({"patient_context": extract_context(ks["comment"])}, ks["comment"]):
            context.setdefault(item["category"], []).append({
                **item, "source": "karte_summary", "updated_at": ks.get("updated_at"),
                "fetched_at": ks.get("fetched_at")})
    out["patient_context"] = {"memo": context, "chat": {}}
    out["pharmacy_state"] = {"items": [], "total": 0, "truncated": False, "source": "chat"}
    from registered_data import registered_data
    registered = registered_data(db, "aggregate", project_id, None)
    if registered is not None and registered["total"]:
        out["registered_data"] = registered
    if not first_page:
        out["measurement_coverage"] = {"complete": False, "fetch_state": fetch_status,
                                       "history_state": history_status, "pending_fetch_jobs": pending_jobs,
                                       "incomplete_sources": 0, "unbound_sources": 0, "unparsed_sources": 0,
                                       "attachment_count": attachments,
                                       "undated_vital_panels": 0, "unverified_lab_reports": 0}
        out["measurement_reports"] = {"items": [], "total": 0, "truncated": False}
        if count_all_requests:
            out["_request_reply_counts"] = {"requests": 0, "not_found": 0, "unknown": 0}
        return out
    out["last_activity"] = newest_at
    out["last_activity_ts"] = newest_ts

    vital_panels = []
    lab_reports = {}
    measurement_reports = []
    report_count = 0
    incomplete_sources = 0
    unbound_sources = 0
    unparsed_sources = 0
    med_period = None
    as_of = datetime.fromtimestamp(out["generated_at"], JST).date()
    next_period_check = None
    med_state = {}
    symptom_facts = {}
    # fact_id -> carried canonical fact: newest generation wins per id
    # (msgs iterate newest-first), evidence/statement/kind ride along so
    # slot-less canonical categories stay enumerable in the read model.
    canonical = {}
    requests = []
    # Request rows retain source/thread identity for grounded Loop matching.
    req_thread = []
    plan = [None, False, set()]
    senders = {}
    summary = None
    # Retain only fields needed later for reply matching and observation age;
    # source bodies and extraction blobs remain in their current page.
    msgs = []
    pages = _rollup_source_pages(db, project_id, cursor, first_page, cfg,
                                 html_available="body_html" in message_columns,
                                 **({"deadline": deadline} if deadline is not None else {}))
    with contextlib.closing(pages):
        for m, blobs, decoded, selected_kind, bound_source, artifact_refs, ref_mids, empty_proofs in pages:
            _check_deadline(deadline)
            msgs.append({key: m[key] for key in ("message_id", "posted_at", "posted_at_ts", "sender_id",
                                                 "parent_id", "body_state", "updated_seen")})
            ts = m["posted_at_ts"] or 0
            sender_id = normalize_sender_id(m["sender_id"])
            senders[m["sender_name"] or "?"] = \
                senders.get(m["sender_name"] or "?", 0) + 1
            v1, lm, llm, has_fact_source = decoded
            # Context is additive to canonical facts, never a diagnosis or a
            # confirmed current state. Keep every item from the newest report
            # per category; the detail read model retains all prior reports.
            context_doc = {"patient_context": merged_context(llm, lm, m["body_text"] or "")}
            message_context = {}
            reported_context = (merged_context(v1, context_doc, m["body_text"] or "")
                                if m["body_state"] in (None, "full") else [])
            for item in reported_context:
                message_context.setdefault(item["category"], []).append({
                    **item, "message_id": m["message_id"], "posted_at": m["posted_at"],
                    "content_hash": m["content_hash"], "source": "chat", "state": "reported"})
            for category, items in message_context.items():
                out["patient_context"]["chat"].setdefault(category, items)
            state = out["pharmacy_state"]
            for report in patient_context.pharmacy_state_items({"patient_context": reported_context}, m):
                state["total"] += 1
                if len(state["items"]) < PHARMACY_STATE_LIMIT:
                    state["items"].append(report)
            state["truncated"] = state["total"] > len(state["items"])
            if summary is None and isinstance(lm.get("summary"), str) \
                    and lm["summary"]:
                summary = {"text": lm["summary"], "at": m["posted_at"]}
            # A current artifact with an occurrence fence is required even when
            # no value was found; an unparsed source cannot establish an absence.
            if m["body_state"] != "full" or not isinstance(m["body_text"], str):
                measurement_complete = False
                incomplete_sources += 1
            elif not m["body_text"] and not empty_proofs.get(m["message_id"], False):
                measurement_complete = False
                incomplete_sources += 1
            elif m["body_text"]:
                if not bound_source:
                    measurement_complete = False
                    unbound_sources += 1
                elif selected_kind == "extract_v1":
                    measurement_complete = False
                    unparsed_sources += 1
            raw_vit = lm.get("vitals") if has_fact_source else v1.get("vitals")
            noncurrent = _noncurrent_vital_reference(m["body_text"], raw_vit)
            vit = patient_current_vitals(raw_vit, m["body_text"], patient_name=patient_name)
            if noncurrent == "historical_unknown":
                # Do not promote an earlier stated observation over a later posting,
                # nor discard the source if its event time cannot be bound to the value.
                vital_panels.append((None, _note_post_day(m), {}))
                if bound_source:
                    report_count += 1
                    if len(measurement_reports) < MEASUREMENT_REPORT_LIMIT:
                        measurement_reports.append({"kind": "vitals", "message_id": m["message_id"],
                            "content_hash": m["content_hash"], "posted_at": m["posted_at"],
                            "measured_on": None, "state": "unconfirmed"})
            elif noncurrent in ("other", "planned"):
                pass  # Explicitly another person's measurement or an unperformed plan.
            elif vit:
                grounded, day = _dated_vitals(m, vit, patient_name)
                vital_panels.append((day if grounded else None, _note_post_day(m),
                                     {"at": m["posted_at"], **vit}))
                if grounded and bound_source:
                    report_count += 1
                    if len(measurement_reports) < MEASUREMENT_REPORT_LIMIT:
                        measurement_reports.append({"kind": "vitals", "message_id": m["message_id"],
                            "content_hash": m["content_hash"], "posted_at": m["posted_at"],
                            "measured_on": day, "values": vit, "state": "reported"})
            elif _has_patient_vital(m["body_text"], patient_name):
                # An extracted omission is not proof that a written reading is absent.
                vital_panels.append((None, _note_post_day(m), {}))
            for lb in _dicts(lm.get("labs")):
                if not isinstance(lb.get("name"), str) or not lb["name"].strip():
                    measurement_complete = False
                    continue
                key = lab_analyte(lb["name"]) or fold_surface(lb["name"])
                scope = patient_item_scope(lb, m["body_text"], patient_name=patient_name,
                                           surface=lb["name"])
                if scope in ("family", "other") or noncurrent == "other":
                    continue
                if (lb.get("subject") in ("family", "other") or lb.get("status") in ("past", "planned")
                        or scope in ("past", "planned")):
                    # Without a source-bound event, other-person, planned or
                    # historic model labels cannot establish which value is latest.
                    lab_reports.setdefault(key, []).append(None)
                    if bound_source:
                        report_count += 1
                        if len(measurement_reports) < MEASUREMENT_REPORT_LIMIT:
                            measurement_reports.append({"kind": "lab", "message_id": m["message_id"],
                                "content_hash": m["content_hash"], "posted_at": m["posted_at"],
                                "measured_on": None, "state": "unconfirmed"})
                    continue
                if (scope != "patient" or lb.get("condition")
                        or lb.get("negated") is not None and lb.get("negated") is not False):
                    lab_reports.setdefault(key, []).append(None)
                    continue
                report = None
                if (_stored_lab_ok(lb) and not item_unverified(lb) and isinstance(m["body_text"], str)
                        and isinstance(lb.get("evidence"), str)
                        and locate_quote_span(m["body_text"], lb["evidence"]) is not None):
                    import measurement_sources
                    checked, invalid = measurement_sources._labs(dict(m), {"labs": [lb]}, 1,
                                                                  patient_name, bound_source)
                    span = locate_quote_span(m["body_text"], lb["evidence"])
                    left = max((m["body_text"].rfind(mark, 0, span[0]) for mark in "。！？!?;；\n"), default=-1) + 1
                    right = re.search(r"[。！？!?;；\n]", m["body_text"][span[1]:])
                    sentence = m["body_text"][left:span[1] + right.start() if right else len(m["body_text"])]
                    verified = (not invalid and len(checked) == 1
                                and checked[0].get("verification") == "quote_supported"
                                and not context_state.paired_date_conflict(sentence, m["posted_at_ts"]))
                    candidate = lab_candidate(lb["name"], lb.get("value", ""), lb.get("unit"), lb["evidence"],
                                              measured_on=lb.get("measured_on"), subject=lb.get("subject"),
                                              status=lb.get("status"), patient_name=patient_name)
                    day = _posted_measurement_day(m, candidate["measured_on"])
                    if candidate["confirmation"] == "quote_supported" and verified:
                        report_count += 1
                        if len(measurement_reports) < MEASUREMENT_REPORT_LIMIT:
                            measurement_reports.append({"kind": "lab", "message_id": m["message_id"],
                                "content_hash": m["content_hash"], "posted_at": m["posted_at"],
                                "measured_on": day, "name": lb["name"], "value": candidate["value"],
                                "unit": candidate["unit"], "state": "reported"})
                    if candidate["confirmation"] == "quote_supported" and verified and day is not None:
                        report = (day, (candidate["value"], candidate["unit"]), {"at": m["posted_at"], **lb})
                lab_reports.setdefault(key, []).append(report)
            per, chk = _period_candidates(m, v1, as_of, patient_name=patient_name)
            if med_period is None:
                med_period = per
            if chk is not None \
                    and (next_period_check is None or chk < next_period_check):
                next_period_check = chk
            # Annotate the exact source index without changing surface-name state.
            for ref in (current_refs(db, m["message_id"])
                        if m["message_id"] in ref_mids else ()):
                container, key = ((v1, "medications") if ref["source_kind"] == "extract_v1"
                                  else (lm, "meds"))
                meds = container.get(key)
                i = ref["i"]
                if (isinstance(meds, list) and i < len(meds)
                        and isinstance(meds[i], dict)
                        and meds[i].get("name") == ref["name"]):
                    meds[i] = {**meds[i], "ref": ref}
            source_kind = next((kind for kind in ("semantic_facts_v4", "canonical_projection", "extract_llm")
                                if kind in blobs), "extract_llm")
            _med_states(m, v1, lm, med_state, patient_name=patient_name,
                        source_kind=source_kind, artifact_refs=artifact_refs)
            _symptom_ts(m, v1, lm, symptom_facts, patient_name=patient_name,
                        source_kind=source_kind, artifact_refs=artifact_refs)
            root = m["parent_id"] or m["message_id"]
            _collect_requests(m, v1, lm, root, ts, sender_id, requests, req_thread,
                              None if count_all_requests else request_limit)
            for f in _dicts(lm.get("canonical_facts")):
                fid = f.get("fact_id")
                if isinstance(fid, str) and fid and fid not in canonical:
                    canonical[fid] = {
                        "fact_id": fid, "kind": f.get("kind"),
                        "statement": f.get("statement"),
                        "subject": f.get("subject"),
                        "importance": f.get("importance"),
                        "evidence": f.get("evidence_quote"),
                        "last": m["posted_at"], "mid": m["message_id"]}
            _track_next_planned(plan, m, v1, patient_name, as_of)

    clinical_facts = dependency_loss.bind_facts(db, [*med_state.values(), *symptom_facts.values()])
    dependencies = dependency_loss.read(db, project_id)
    clinical = context_state.project(clinical_facts, dependency_losses=dependencies["losses"])
    out["clinical_state"] = {**clinical, "facts": [_clinical_reference(fact) for fact in clinical_facts],
        "dependencies": {key: dependencies[key] for key in ("complete", "gaps", "signature", "coverage")}}
    groups = {fid: group for group, ids in clinical["groups"].items() for fid in ids}
    measurement_complete = measurement_complete and dependencies["complete"]
    out["measurement_coverage"] = {"complete": bool(measurement_complete),
                                   "fetch_state": fetch_status, "history_state": history_status,
                                   "pending_fetch_jobs": pending_jobs,
                                   "incomplete_sources": incomplete_sources, "unbound_sources": unbound_sources,
                                   "unparsed_sources": unparsed_sources,
                                   "attachment_count": attachments,
                                   "undated_vital_panels": sum(day is None for day, _, _ in vital_panels),
                                   "unverified_lab_reports": sum(report is None for reports in lab_reports.values()
                                                                 for report in reports)}
    out["measurement_reports"] = {"items": measurement_reports, "total": report_count,
                                  "truncated": report_count > len(measurement_reports)}
    dated_panels = [(day, panel) for day, _, panel in vital_panels if day is not None]
    if measurement_complete and dated_panels:
        latest_day = max(day for day, _ in dated_panels)
        # 未確認の読み値は投稿日より後の測定を伝えられない。投稿日が最新の測定日
        # より前なら新しい可能性がないので「最新」の確定を保留させない。
        withheld = any(day is None and (post_day or latest_day) >= latest_day
                       for day, post_day, _ in vital_panels)
        latest = [panel for day, panel in dated_panels if day == latest_day]
        values = [{key: value for key, value in panel.items() if key != "at"} for panel in latest]
        if not withheld and all(value == values[0] for value in values):
            out["latest_vitals"] = latest[0]
    latest_labs = []
    if measurement_complete:
        for reports in lab_reports.values():
            if any(report is None for report in reports):
                continue
            latest_day = max(report[0] for report in reports)
            latest = [report for report in reports if report[0] == latest_day]
            if all(report[1] == latest[0][1] for report in latest):
                latest_labs.append(latest[0][2])
    if latest_labs:
        out["recent_labs"] = latest_labs[:15]
    if med_period:
        out["med_period_candidate"] = med_period
    if next_period_check is not None:
        out["_next_med_period_check"] = next_period_check
    for bucket, key, cap in (("current", "medications", 20),
                             ("unverified", "unverified_medications", 20),
                             ("planned", "planned_medications", 10)):
        rows = [{"name": fact["reported"]["name"], "dose": fact["reported"].get("dose"),
                 "last": fact["posted_at"],
                 **{f: fact["reported"][f] for f in ("route", "freq", "prn", "ref") if f in fact["reported"]}}
                for fact in med_state.values() if _med_bucket(fact, groups[fact["id"]]) == bucket][:cap]
        if rows:
            out[key] = rows
    symptoms = [{"symptom": fact["reported"]["text"], "last": fact["posted_at"]}
                for fact in symptom_facts.values() if groups[fact["id"]] == "current"
                and not fact["temporal"].get("unknown")
                and fact["temporal"].get("symptom_state") == "present"]
    if symptoms:
        out["recent_symptoms"] = symptoms[:20]
    _match_request_replies(db, project_id, req_thread, requests, msgs, out["generated_at"], cfg=cfg)
    if count_all_requests:
        live = {m["message_id"] for m in msgs if m["body_state"] in (None, "full")}
        visible = [r for r in requests if r.get("mid") in live]
        open_rows = [r for r in visible if r.get("reply_state") is None and not item_unverified(r)]
        out["_request_reply_counts"] = {
            "requests": len(visible),
            "not_found": sum(1 for r in open_rows if r.get("reply_evaluation") != "unavailable"),
            "unknown": sum(1 for r in open_rows if r.get("reply_evaluation") == "unavailable")}
    if requests:
        out["recent_requests"] = requests[:request_limit]
    if canonical:
        out["canonical_facts"] = list(canonical.values())
    next_planned = plan[0]
    if next_planned:
        out["next_planned"] = next_planned
    if summary:
        out["summary"] = summary
    out["top_senders"] = sorted(senders.items(), key=lambda x: -x[1])[:8]

    out["unrefreshed_message_ids"] = _unrefreshed_ids(
        [(m["message_id"], m["updated_seen"]) for m in msgs], rollup_source_pages.time.time())
    return out


def _unrefreshed_ids(rows, now) -> list:
    """Newest-first (message_id, updated_seen) rows the server stopped refreshing while siblings were seen.

    A staleness heuristic only: it is not evidence of deletion (tombstones are
    body_state='deleted') and includes legacy rows whose updated_seen is NULL.
    """
    cutoff = ((rows[0][1] or now) if rows else now) - STALE_DAYS * 86400
    return [mid for mid, seen in rows if (seen or 0) < cutoff][:20]


def _period_candidates(m, v1: dict, as_of, *, patient_name=None):
    """(med_period, next_boundary_ts) contributed by one message —
    undated/invalid periods are evidence, not current use."""
    best = None
    earliest = None
    for period in reversed(_dicts(v1.get("med_periods"))):
        if patient_item_scope(period, m["body_text"], patient_name=patient_name,
                              surface=period.get("raw")) != "patient":
            continue
        try:
            start = date.fromisoformat(period["start"])
            end = date.fromisoformat(period["end"])
        except (KeyError, TypeError, ValueError):
            continue  # undated or invalid is evidence, not current
        raw = period.get("raw")
        context = ""
        if isinstance(raw, str) and m["body_text"]:
            pos = m["body_text"].find(raw)
            if pos >= 0:
                context = m["body_text"][
                    max(0, pos - 16):pos + len(raw) + 16]
        if re.search(r"予定|検討", context):
            continue  # a dated plan is not evidence of current use
        if start > as_of:
            boundary = start
        elif start <= as_of <= end:
            if best is None:
                best = period
            boundary = end + timedelta(days=1) if end < date.max else None
        else:
            boundary = None
        if boundary is not None:
            at = datetime.combine(boundary, datetime.min.time(), JST).timestamp()
            if earliest is None or at < earliest:
                earliest = at
    return best, earliest


def _med_states(m, v1: dict, lm: dict, med_state: dict, *, patient_name=None,
                source_kind="extract_llm", artifact_refs=None):
    """Collect every distinct medication report for the common source-time projection."""
    for source, field, values in ((source_kind, "meds", lm.get("meds")), ("extract_v1", "medications", v1.get("medications"))):
        for index, item in enumerate(values if isinstance(values, list) else []):
            if not isinstance(item, dict):
                continue
            fact = context_state.clinical_state_fact(m, item, "medications", source)
            if fact is not None:
                fact["source_ref"] = {"kind": source, "field": field, "index": index,
                    "artifact_id": (artifact_refs or {}).get((m["message_id"], source)) if "message_id" in m.keys() else None}
                if artifact_refs is not None and fact["source_ref"]["artifact_id"] is None:
                    fact["temporal"]["unknown"] = True
                med_state.setdefault(fact["id"], fact)


def _symptom_ts(m, v1: dict, lm: dict, facts: dict, *, patient_name=None,
                source_kind="extract_llm", artifact_refs=None):
    """Collect symptom reports without turning posting order into resolution evidence."""
    for index, s in enumerate(v1.get("symptoms") if isinstance(v1.get("symptoms"), list) else []):
        if isinstance(s, str) and s:
            fact = context_state.clinical_state_fact(m, {"text": s}, "symptoms", "extract_v1")
            if fact is not None:
                fact["source_ref"] = {"kind": "extract_v1", "field": "symptoms", "index": index,
                    "artifact_id": (artifact_refs or {}).get((m["message_id"], "extract_v1")) if "message_id" in m.keys() else None}
                if artifact_refs is not None and fact["source_ref"]["artifact_id"] is None:
                    fact["temporal"]["unknown"] = True
                facts.setdefault(fact["id"], fact)
    for index, item in enumerate(lm.get("symptoms") if isinstance(lm.get("symptoms"), list) else []):
        if not isinstance(item, dict):
            continue
        fact = context_state.clinical_state_fact(m, item, "symptoms", source_kind)
        if fact is not None:
            fact["source_ref"] = {"kind": source_kind, "field": "symptoms", "index": index,
                "artifact_id": (artifact_refs or {}).get((m["message_id"], source_kind)) if "message_id" in m.keys() else None}
            if artifact_refs is not None and fact["source_ref"]["artifact_id"] is None:
                fact["temporal"]["unknown"] = True
            facts.setdefault(fact["id"], fact)


def _med_bucket(fact, group):
    temporal = fact["temporal"]
    if temporal.get("subject") in ("family", "other") or group == "history":
        return "history"
    if temporal.get("unknown") or group in ("unknown", "conflict"):
        return "unverified"
    if group == "plan":
        return "planned"
    if group == "current" and temporal.get("use_state") == "using":
        return "current"
    if group == "current" and temporal.get("use_state") in ("stopped", "held"):
        return "suppressed"
    return "unverified"


def _clinical_axes(fact):
    temporal = fact.get("temporal") or {}
    return {**{key: fact.get(key) for key in ("id", "project_id", "message_id", "content_hash", "category", "source_ref", "dependency_origin")},
        "details": [{"key": d["key"], "value": d["value"]} for d in fact.get("details", [])
                    if isinstance(d, dict) and d.get("key") in ("drug_name", "symptom", "unit", "condition", "body_site", "actual_dose", "actual_frequency")
                    and isinstance(d.get("value"), str)],
        "temporal": {key: temporal.get(key) for key in
                     ("subject", "period", "event_day", "as_of_day", "state_day", "posted_day", "posted_at_ts", "ongoing", "use_state", "symptom_state",
                      "action", "negated", "resolution", "unknown", "current_cue")}}


def _clinical_reference(fact):
    """Persist compact source references and normalized values, not another copy of the quote."""
    return {**_clinical_axes(fact), "posted_at": fact.get("posted_at"),
            "attributes": {key: fact["reported"][key] for key in
                ("name", "text", "dose", "freq", "route", "prn", "subject", "status", "action", "negated", "unverified", "onset", "duration")
                if key in fact["reported"]}}


class RollupSourceUnverified(ValueError):
    """A source cannot be safely read for a rollup freshness witness."""


def _invalid_sqlite_text(error):
    """Recognize only CPython SQLite's invalid TEXT decoding failure."""
    return (isinstance(error, sqlite3.OperationalError)
            and getattr(error, 'sqlite_errorcode', None) is None
            and str(error).startswith('Could not decode to UTF-8 column '))


class RollupSourceChanged(sqlite3.OperationalError):
    """A rollup was discarded because its source changed while it was built."""

#!/usr/bin/env python3
"""Local snapshot queries and explicit human-approved inbox commands (JSON CLI)."""
import base64
import json
import math
import os
import sqlite3
import sys
import time

# flat-import bootstrap: put mcs/ root on sys.path, then _mcs_path
# registers every directory under mcs/ that holds .py files, at any depth
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
import _mcs_path  # noqa: F401
import semantic_store
import semantic_transport

from ledger import LedgerReader
from stamp_read import reaction_actor_summaries, reaction_actor_summary
from project_metadata_contract import CLINICAL_DATASETS
from project_metadata_view import physician_viewed_status
from mcs_contract import project_url
import self_identity
from self_identity import is_own_station_message
from mcs_util import (canonical, loads_dict, payload_hash, positive,
                      safe_error_code, search_fold, valid_hash, valid_text,
                      valid_uuid)
from mcs_queries import register_search_fold
from snapshot_access import READABLE_SCHEMA_VERSIONS, snapshot_meta
from read_model import message_patient_context
from message_metadata import flag_lines, is_self_sender
from message_observations import get_message_metadata, get_metadata_shadow_status
import mcs_requests as requests
import mcs_view_args
import view_qc
import view_status
from view_qc import _artifact_json
from view_status import _reason

from mcs_queries import UNKNOWN_TIME
WARNINGS = ["history_completeness_unverified", "snapshot_may_lag_live_state"]
def _attachment_reason(value):
    """An attachment fetch failure: the collector records an HTTP failure with its status (``http_404``)."""
    if isinstance(value, str) and len(value) == 8 and value.startswith("http_") and value[5:].isascii() \
            and value[5:].isdigit():
        return value
    return _reason(value)


class View:
    def __init__(self, path):
        self.reader = LedgerReader(str(path))
        self.db = self.reader.db
        try:
            self.db.execute("BEGIN")
            # reader declares the schema generations it understands —
            # v6 added patients.is_archived, v7 messages.notified_at
            # v8 adds capture/shadow message metadata (read-compatible)
            # v9 adds bounded acquisition job reasons (read-compatible)
            # v10 adds initial-import state and a card kind (read-compatible)
            # v11 widens the render-part kind CHECK for file_group
            # v12 adds nullable remote_file_id; both are read-compatible.
            if self.db.execute("PRAGMA user_version").fetchone()[0] \
                    not in READABLE_SCHEMA_VERSIONS:
                raise ValueError("snapshot_upgrade_required")
            if self.db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise ValueError("published_snapshot_required")
            meta = snapshot_meta(self.db)
            if not meta["published"]:
                raise ValueError("published_snapshot_required")
            self.meta = {key: meta[key] for key in ("generation_id", "generated_at")}
        except Exception:
            self.close()
            raise

    def _current_policy(self):
        """Content of the newest semantic_policy artifact, or None."""
        from request_loops import latest_policy
        return latest_policy(self.db)

    def close(self):
        self.reader.close()

    def local_link_hints(self, *, limit=200, cursor=None):
        """Page local patient link hints in this view's existing snapshot transaction."""
        return self._page(
            """SELECT p.project_id AS _key, p.project_id, p.patient_name,
               (SELECT MAX(m.posted_at_ts) FROM messages m
                WHERE m.project_id=p.project_id) AS last_message_at
               FROM patients p WHERE 1=1""",
            [], ("p.project_id",), ["link-hints"], limit, cursor)

    def _page(self, sql, params, columns, scope, limit, cursor, *, key_fields=None, ascending=False):
        """One keyset page in ``columns`` order (descending unless ``ascending``); ``key_fields``
        names the row fields that hold those column values when they are not the message or ``_key`` columns."""
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("bad_limit")
        binding = payload_hash([self.meta["generation_id"], scope])
        if cursor:
            try:
                if not isinstance(cursor, str) or len(cursor) > 2048:
                    raise ValueError
                decoded = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
                key = decoded["key"]
                if decoded["binding"] != binding or not isinstance(key, list) \
                        or len(key) != len(columns) \
                        or any((type(k) is not int or not -(2**63) <= k < 2**63)
                               and not (type(k) is float and math.isfinite(k))
                               and not (type(k) is str and len(k) <= 200) for k in key):
                    raise ValueError
            except (ValueError, TypeError, KeyError, RecursionError):
                raise ValueError("cursor_scope_or_generation_changed") from None
            left = "(" + ",".join(columns) + ")" if len(columns) > 1 else columns[0]
            right = "(" + ",".join("?" for _ in columns) + ")" if len(columns) > 1 else "?"
            sql += f" AND {left} {'>' if ascending else '<'} {right}"
            params += key
        direction = "ASC" if ascending else "DESC"
        sql += " ORDER BY " + ",".join(c + " " + direction for c in columns) + " LIMIT ?"
        rows = [dict(r) for r in self.db.execute(sql, (*params, limit + 1))]
        more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = None
        if more:
            last = rows[-1]
            key = ([last[field] for field in key_fields] if key_fields else
                   [last["posted_at_ts"] if last["posted_at_ts"] is not None else UNKNOWN_TIME,
                    last["message_id"]] if len(columns) == 2 else [last["_key"]])
            next_cursor = base64.urlsafe_b64encode(canonical({"binding": binding, "key": key})).decode()
        for row in rows:
            for field in ("_key", *(key_fields or ())):
                row.pop(field, None)
        return {"items": rows, "next_cursor": next_cursor}

    def _require_message(self, pid, mid):
        """The message row in this project, or ``bad_message_id``/``message_not_found`` (no decoration)."""
        if not positive(mid):
            raise ValueError("bad_message_id")
        row = self.db.execute("""
          SELECT m.message_id,m.project_id,m.parent_id,m.sender_id,m.sender_name,m.posted_at,
            m.posted_at_ts,m.body_text,m.body_state,m.content_hash,m.reply_count,
            m.first_seen,m.updated_seen,p.url AS source_url
          FROM messages m LEFT JOIN patients p ON p.project_id=m.project_id
          WHERE m.project_id=? AND m.message_id=?
        """, (pid, mid)).fetchone()
        if row is None:
            raise ValueError("message_not_found")
        return row

    def _message(self, pid, mid):
        return self._evidence(dict(self._require_message(pid, mid)))

    def _identity(self):
        """(self_sender_id, own_sender_ids) of this view's one snapshot, read on first use."""
        cached = getattr(self, "_identity_cache", None)
        if cached is None:
            cached = self._identity_cache = (self_identity.self_sender_id(self.db),
                                             self_identity.own_sender_ids(self.db))
        return cached

    def _evidence(self, row, page=None):
        """Decorate one message row; ``page`` is ``_page_counts`` of the rows it belongs to plus their
        reaction_actor_summaries."""
        pid, mid = row["project_id"], row["message_id"]
        # Only return the known project URL, never an upstream signed URL or guessed deep link.
        if row.get("source_url") != project_url(pid):
            row["source_url"] = None
        replies, files, actors = page or (*self._page_counts(pid, [mid]), None)
        row["stored_replies"] = replies.get(mid, 0)
        row["attachments"] = files.get(mid, [])
        row["body_complete"] = row["body_state"] == "full"
        sender_id = row.pop("sender_id", None)
        self_id, own = self._identity()
        row["is_self_sender"] = is_self_sender(self.db, sender_id, self_id=self_id)
        row["is_own_station_sender"] = is_own_station_message(self.db, sender_id, own=own)
        row["message_metadata"] = get_message_metadata(
            self.db, mid, as_of=self.meta["generated_at"], self_id=self_id)
        row["metadata_flags"] = flag_lines(self.db, row["message_metadata"], self_id=self_id)
        row["metadata_shadow"] = get_metadata_shadow_status(
            self.db, mid, as_of=self.meta["generated_at"])
        row["patient_context"] = message_patient_context(self.db, row)
        # 22-F: who pressed each stamp on one's own posts (names since #22-D2, no actor IDs);
        # 'stale'/'failed' are past sets
        row["reaction_actors"] = (None if not row["is_self_sender"] else actors[mid] if actors is not None
                                  else reaction_actor_summary(self.db, mid, now=self.meta["generated_at"]))
        # #24 x 22-F: care-team physicians whose 見ました is not observed
        row["physician_viewed"] = (physician_viewed_status(
            self.db, pid, mid, now=self.meta["generated_at"])
            if row["is_self_sender"] else None)
        return row

    def _page_counts(self, pid, mids):
        """({message_id: stored replies}, {message_id: [{state, count}] of its attachments}) for these posts."""
        if not mids:
            return {}, {}
        marks = ",".join("?" * len(mids))
        replies = dict(self.db.execute(
            f"SELECT parent_id,count(*) FROM messages WHERE project_id=? AND parent_id IN ({marks}) "
            "GROUP BY parent_id", [pid, *mids]).fetchall())
        files = {}
        for r in self.db.execute(f"SELECT message_id,state,count(*) AS count FROM attachments "
                                 f"WHERE message_id IN ({marks}) GROUP BY message_id,state "
                                 "ORDER BY message_id,state", mids):
            files.setdefault(r["message_id"], []).append({"state": r["state"], "count": r["count"]})
        return replies, files

    def _messages(self, kind, pid, limit, cursor, query, message_id, since, until):
        params = [pid]
        sql = """SELECT m.message_id,m.project_id,m.parent_id,m.sender_id,m.sender_name,m.posted_at,
          m.posted_at_ts,m.body_text,m.body_state,m.content_hash,m.reply_count,
          m.first_seen,m.updated_seen,p.url AS source_url
          FROM messages m LEFT JOIN patients p ON p.project_id=m.project_id WHERE m.project_id=?"""
        if kind == "timeline":
            sql += " AND m.parent_id IS NULL"
        if kind == "thread":
            self._require_message(pid, message_id)
            sql += " AND m.parent_id=?"
            params.append(message_id)
        if kind == "senders":
            # the poster's name only, with the same folding as search
            terms = list(filter(None, map(search_fold, query.split()))) if isinstance(query, str) else []
            if not terms or len(query) > 500:
                raise ValueError("bad_query")
            register_search_fold(self.db)
            for term in terms:
                sql += " AND instr(mcs_fold(m.sender_name),?)>0"
                params.append(term)
        if kind == "search":
            if not isinstance(query, str) or not query.strip() or len(query) > 500:
                raise ValueError("bad_query")
            # NFKC + casefold + whitespace-free on both sides (mcs_fold),
            # so width variants (ﾛｷｿﾆﾝ / ロキソニン, ＢＳ / bs) match
            register_search_fold(self.db)
            for term in filter(None, map(search_fold, query.split())):
                sql += " AND (instr(mcs_fold(m.body_text),?)>0" \
                       " OR instr(mcs_fold(m.sender_name),?)>0)"
                params += [term, term]
        for value, operator in ((since, ">="), (until, "<=")):
            if value is not None:
                if type(value) is not int or not 0 <= value < 2**63:
                    raise ValueError("bad_time_range")
                sql += f" AND m.posted_at_ts {operator} ?"
                params.append(value)
        if since is not None and until is not None and since > until:
            raise ValueError("bad_time_range")
        page = self._page(sql, params, [f"COALESCE(m.posted_at_ts,{UNKNOWN_TIME})", "m.message_id"],
                          [kind, pid, query, message_id, since, until], limit, cursor)
        page["scope"] = "roots_only" if kind == "timeline" else "stored_messages"
        counts = self._page_counts(pid, [row["message_id"] for row in page["items"]])
        self_id = self._identity()[0]
        # who pressed each stamp on one's own posts, read for the page at once
        actors = reaction_actor_summaries(self.db, [
            row["message_id"] for row in page["items"]
            if is_self_sender(self.db, row.get("sender_id"), self_id=self_id)], now=self.meta["generated_at"])
        for row in page["items"]:
            self._evidence(row, (*counts, actors))
            if kind == "candidates":
                row["candidates"] = requests.candidates(self.db, row)
        return page

    def _status(self, pid, limit, cursor):
        return view_status.status(self, pid, limit, cursor)

    def _karte_summary_state(self, pid):
        return view_status.karte_summary_state(self, pid)

    def _operations(self, pid, limit, cursor):
        return view_status.operations(self, pid, limit, cursor)

    def _qc(self, pid, mid, limit, cursor, needs_confirmation=False):
        return view_qc.qc(self, pid, mid, limit, cursor, needs_confirmation)

    def _requests(self, pid, request_id, status, limit, cursor):
        if status is not None and status not in requests.STATUSES:
            raise ValueError("bad_status")
        sql = """SELECT r.request_id AS _key,r.*,m.content_hash AS current_source_hash,
          CASE WHEN m.message_id IS NULL THEN 'source_missing'
            WHEN m.content_hash IS NOT r.source_hash THEN 'stale' ELSE 'unchanged' END AS source_state
          FROM requests r LEFT JOIN messages m ON m.message_id=r.source_message_id AND m.project_id=r.project_id
          WHERE r.project_id=?"""
        params = [pid]
        if request_id is not None:
            if not positive(request_id):
                raise ValueError("bad_request_id")
            sql += " AND r.request_id=?"
            params.append(request_id)
        if status is not None:
            sql += " AND r.status=?"
            params.append(status)
        result = self._page(sql, params, ["r.request_id"], ["requests", pid, request_id, status], limit, cursor)
        for row in result["items"]:
            row["loop_links"] = self._loop_links(pid, request_id=row["request_id"])
        return result

    def _loop_links(self, pid, *, request_id=None, loop_id=None):
        from request_loops import loop_links
        return loop_links(self.db, pid, request_id=request_id, loop_id=loop_id)

    def _attachments(self, project, message_id, limit, cursor):
        from attachment_ocr import view as ocr_view
        from mcs_util import config_read_state

        self._require_message(project, message_id)
        # The OCR exclusion policy is configuration: without it a policy-rejected file reads as failed. A
        # config.json that cannot be read leaves every OCR state unknown (and no text that policy might exclude).
        cfg, config_state = config_read_state()
        result = self._page("""SELECT attachment_id AS _key,attachment_id,message_id,name,state,
              downloaded_at,created_at,bytes,sha256,error FROM attachments WHERE message_id=?""",
                            [message_id], ["attachment_id"], ["attachments", project, message_id], limit, cursor)
        for item in result["items"]:
            item["error"] = _attachment_reason(item["error"])
            item["ocr"] = ({"state": "unknown", "reason": "config_unreadable"} if config_state == "unreadable"
                           else ocr_view(self.db, item["attachment_id"], project_id=project,
                                         include_text=True, cfg=cfg))
        return result

    @semantic_transport.with_local_model_scope
    def _semantic(self, pid, mid):
        """Phase-J artifacts for one message: bundle, proposition
        verdicts, verified fact candidates, audited summary, notify
        plan. Preserve history but label its validity against the source
        generation in this snapshot, including same-thread context."""


        row = self._require_message(pid, mid)
        keys = [mid] + ([row["parent_id"]] if row and row["parent_id"]
                        else [])
        bundle = semantic_store.thread_bundle(self.db, pid, row["parent_id"] or mid)
        fingerprint = bundle["source_fingerprint"] if bundle else None
        policy = self._current_policy()
        out = {}
        for kind in ("semantic_bundle", "semantic_assess",
                     "semantic_facts", "semantic_summary",
                     "semantic_audit", "semantic_coverage", "notify_plan",
                     "semantic_facts_v2", "semantic_facts_audit",
                     "semantic_facts_repair", "canonical_projection",
                     "semantic_source_manifest", "semantic_facts_v4",
                     "v4_stage", "v4_diagnostic"):
            marks = ",".join("?" * len(keys))
            items = []
            for r in self.db.execute(
                    f"SELECT artifact_id,message_id,content,model,meta,"
                    f"created_at FROM artifacts WHERE kind=? AND "
                    f"message_id IN ({marks}) AND project_id=? "
                    f"ORDER BY artifact_id DESC LIMIT 5",
                    (kind, *keys, pid)):
                meta, content = _artifact_json(r)
                fp_key = meta.get("fingerprint") \
                    or meta.get("source_fingerprint")
                current = bool(fingerprint and fp_key == fingerprint
                               and not meta.get("invalidated")
                               and not meta.get("error"))
                if kind in ("semantic_assess", "semantic_summary",
                            "semantic_audit", "semantic_coverage",
                            "semantic_facts_v2", "semantic_facts_audit",
                            "semantic_facts_repair",
                            "canonical_projection", "semantic_facts_v4",
                            "v4_stage", "v4_diagnostic"):
                    current = current and bool(
                        policy
                        and meta.get("policy_fingerprint") == policy)
                current = current and semantic_store.producer_current(
                    kind, r["model"], meta)
                effective = (meta.get("audit_status") or meta.get("technical_status")) \
                    if current else "STALE"
                items.append({"artifact_id": r["artifact_id"],
                              "message_id": r["message_id"],
                              "model": r["model"], "meta": meta,
                              "content": content,
                              "current": current, "effective_status": effective,
                              "created_at": r["created_at"]})
            out[kind] = items
        return {"semantic": out}

    def _comparison(self, pid, mid):
        from summary_review import comparison
        self._require_message(pid, mid)
        return comparison(self.db, pid, mid)

    def _staff(self, pid, limit):
        """Name -> facility directory for this room — pharmacy staff
        link by their pharmacy name in ``organization``."""
        from mcs_queries import staff_directory
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("bad_limit")
        rows = staff_directory(self.db, pid)
        return {"items": [dict(r) for r in rows[:limit]]}

    def _read_model(self, pid, scope, limit):
        """The T15 versioned machine read model over THIS snapshot
        connection — provenance + validity states + coverage, bound to
        this view's generation. Aggregate scope strips all raw patient
        content (bodies, names, statements, quotes, file names)."""
        import read_model
        return read_model.read_model(self.db, scope=scope,
                                     project_id=pid, limit=limit)

    def _patient_context(self, pid, view, since, query, role, cursor=None):
        """Source-grounded patient context projections over this snapshot."""
        import patient_context_view as pcv
        from mcs_util import load_config
        if view == "search":
            import patient_search
            patient_search.parse_query(query)
            if cursor is not None:
                try:
                    if not isinstance(cursor, str) or len(cursor) > 2048:
                        raise ValueError
                    cursor = json.loads(cursor)
                except (ValueError, TypeError, RecursionError):
                    raise ValueError('search_cursor_invalid') from None
            return pcv.search(self.db, pid, query, cfg=load_config(), cursor=cursor)
        if view == "replies":
            return pcv.replies(self.db, pid)
        if view == "care_events":
            return pcv.care_events(self.db, pid, cfg=load_config())
        # current publication settings gate the published context, not the flag stored at generation
        cfg = load_config()
        ev = pcv.evidence(self.db, pid, cfg=cfg)
        now = self.meta["generated_at"]
        care = pcv.care_events(self.db, pid, cfg=cfg) if view in (
            "background", "timeline", "previsit") else None
        if view == "timeline":
            documents, pumps = pcv.document_timelines(self.db, pid, cfg=cfg)
            return pcv.timeline(ev, documents=documents, pumps=pumps, care=care)
        return {
            "background": lambda: pcv.role_order(pcv.background(ev, care=care), role),
            "participants": lambda: pcv.participants(self.db, pid),
            "changes": lambda: pcv.changes(self.db, ev, since if since is not None else pcv.first_changes_baseline(now)),
            "previsit": lambda: pcv.previsit(self.db, ev, now, care=care),
            "observations": lambda: pcv.observations(self.db, ev, cfg=cfg),
            "discrepancies": lambda: pcv.discrepancies(ev, posters=pcv.participants(self.db, pid)["items"]),
            "handoff": lambda: pcv.handoff(self.db, ev),
            "transition_course": lambda: pcv.transition_course(ev, db=self.db),
        }[view]()

    def _loops(self, pid, limit):
        """Open-Loop candidates and relations; only human-confirmed operations create requests."""
        from request_loops import effective_loop_states

        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("bad_limit")
        policy = self._current_policy()
        rows = self.db.execute(
                "SELECT artifact_id,project_id,message_id,content,meta,created_at "
                "FROM artifacts WHERE kind='loop_candidate' "
                "AND project_id=? ORDER BY artifact_id DESC LIMIT ?", (pid, limit))
        items = effective_loop_states(self.db, rows, policy=policy)
        return {"items": items, "scope": "loop_candidates"}

    def _receipt(self, project, command_id, payload_hash):
        if not valid_uuid(command_id) or not valid_hash(payload_hash):
            raise ValueError("bad_receipt_identity")
        identity = self.db.execute("SELECT payload_hash FROM command_receipts WHERE command_id=?",
                                   (command_id,)).fetchone()
        if identity is not None and identity["payload_hash"] != payload_hash:
            return {"outcome": "rejected", "error": "command_id_conflict"}
        row = self.db.execute("SELECT * FROM command_receipts WHERE command_id=? AND project_id=?",
                              (command_id, project)).fetchone()
        if row is None:
            return {"outcome": "not_processed_or_not_in_snapshot"}
        receipt = loads_dict(row["receipt_json"])
        if receipt is None:
            return {"outcome": "rejected", "error": "receipt_corrupt"}
        return receipt

    def notification_receipt(self, command_id, payload_hash=None,
                             context=None):
        """Receipts for the interactive-notification channel — separate
        from _receipt because notification command_ids are composite
        ('<token>:<actor_hash>') and digest/notice rows legitimately
        carry project_id NULL. Snapshot lag is reported as
        not_processed, never as failure. context=None is the local
        operator CLI; a plugin context {actor, application_id,
        channel_id, projects, operator} narrows what may be seen."""
        if not isinstance(command_id, str) \
                or not (0 < len(command_id) <= 200):
            raise ValueError("bad_receipt_identity")
        if payload_hash is not None \
                and not valid_hash(payload_hash):
            raise ValueError("bad_receipt_identity")
        row = self.db.execute(
            "SELECT payload_hash,receipt_json FROM command_receipts "
            "WHERE command_id=?", (command_id,)).fetchone()
        if row is None:
            return {"outcome": "not_processed_or_not_in_snapshot",
                    "snapshot_generated_at": self.meta["generated_at"]}
        if payload_hash is not None \
                and row["payload_hash"] != payload_hash:
            return {"outcome": "rejected", "error": "command_id_conflict"}
        receipt = loads_dict(row["receipt_json"])
        if receipt is None:
            return {"outcome": "rejected", "error": "receipt_corrupt"}
        if context is None:
            return receipt
        return self._scope_notification_receipt(receipt, context)

    @staticmethod
    def _scope_notification_receipt(receipt: dict, context: dict) -> dict:
        """Plugin-side scope enforcement: a viewer sees only receipts
        for their own actor inside their own channel/application, and
        only projects they are authorized for; operator-only results
        (card_resolve) are withheld entirely."""
        if receipt.get("kind") not in ("notification", "refresh", "ops.card_resolve",
                                       "ops.card_part_resolve", "ops.attachment_identity_confirm"):
            # Ordinary request receipts carry full before/after records
            # and use project_id, not the card channel's projects list.
            # They must stay behind the project-scoped receipt reader.
            return {"outcome": "rejected", "error": "receipt_kind_mismatch"}
        if receipt.get("kind") in ("ops.card_resolve", "ops.card_part_resolve",
                                 "ops.attachment_identity_confirm") \
                and context.get("operator") is not True:
            return {"outcome": "rejected", "error": "operator_only"}
        actor = receipt.get("actor")
        if not isinstance(actor, str) or not actor.strip() or actor != context.get("actor"):
            return {"outcome": "rejected", "error": "actor_mismatch"}
        scope = receipt.get("origin", receipt.get("scope"))
        if not isinstance(scope, dict) or any(
                not isinstance(scope.get(key), str) or not scope[key].strip()
                for key in ("application_id", "channel_id")):
            return {"outcome": "rejected", "error": "scope_mismatch"}
        for key in ("application_id", "channel_id", "guild_id",
                    "profile", "team_id"):
            if scope.get(key) and scope[key] != context.get(key):
                return {"outcome": "rejected", "error": "scope_mismatch"}
        allowed = context.get("projects", [])
        want = receipt.get("projects", [])
        if (not isinstance(allowed, (list, tuple, set, frozenset))
                or not isinstance(want, list)
                or not all(positive(pid) for pid in (*allowed, *want))):
            return {"outcome": "rejected", "error": "project_scope_mismatch"}
        allowed, want = set(allowed), set(want)
        if receipt.get("project_id") is not None:
            if not positive(receipt["project_id"]):
                return {"outcome": "rejected", "error": "project_scope_mismatch"}
            want.add(receipt["project_id"])
        if want and not want <= allowed:
            return {"outcome": "rejected",
                    "error": "project_scope_mismatch"}
        return receipt

    def stats(self, args: dict) -> dict:
        """Cross-project statistics — same snapshot generation, read-only
        (MCS-STAT-PROSPECTIVE §A-3: entry lives in mcs_view, the math in
        mcs_stats; no own connections, no writes)."""
        import mcs_stats
        result = mcs_stats.run_stats(self.db, self.meta["generated_at"], args)
        return {"snapshot": self.meta,
                "snapshot_age_s": max(0, time.time() - self.meta["generated_at"]),
                "warnings": WARNINGS,
                "query": {k: args.get(k) for k in
                          ("stat", "preset", "list", "since", "until",
                           "as_of", "project", "limit")},
                **result}

    def signals(self, args: dict) -> dict:
        """Open review-candidate signals (signal_v1 artifacts) — ids and
        extracted evidence only; candidates are prompts for human review
        of the source records, never proof of missed work."""
        import mcs_signals
        try:
            limit = min(max(int(args.get("limit") or 50), 1), 200)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("bad_limit") from None
        result = mcs_signals.current_open(
            self.db, project_id=args.get("project"), limit=limit)
        return {"snapshot": self.meta,
                "snapshot_age_s": max(0, time.time() - self.meta["generated_at"]),
                "warnings": WARNINGS,
                "candidates": result,
                # 🚫 dismissals per type and reason code (all projects);
                # counts only — no actor or free text
                "dismissals": mcs_signals.dismiss_reason_counts(self.db, args.get("project")),
                "note": "候補は原記録の人による確認を求める提示です。"
                        "却下件数は人が付けた区分で、候補が誤りだった"
                        "ことの証明ではありません。"
                        "記録の欠如は対応の欠如を意味しません。"
                        "検出対象は本文取得済みかつ抽出済みの記録に限り"
                        "ます — 未抽出・未取得の記録は候補に現れません。"
                        "pipeline_last_run_at が古い場合は未評価です"}

    def read(self, kind, project=None, limit=50, cursor=None, query=None,
             message_id=None, request_id=None, status=None, command_id=None,
             payload_hash=None, since=None, until=None, scope="aggregate",
             dataset=None, item_id=None, publication=False, unread_only=False,
             include_chat=False, max_age_s=None, view=None, role=None,
             needs_confirmation=False):
        projectless = ("status", "read_model", "cross_lists", "response_observations")
        if (project is not None and not positive(project)) \
                or (kind not in projectless and project is None):
            raise ValueError("project_required")
        if (type(include_chat) is not bool
                or include_chat and (kind != "project_metadata"
                                     or dataset not in CLINICAL_DATASETS)):
            raise ValueError("bad_comparison_scope")
        if (type(needs_confirmation) is not bool
                or needs_confirmation and (kind != "qc" or message_id is not None)):
            raise ValueError("bad_needs_confirmation")
        if kind == "response_observations":
            if type(publication) is not bool:
                raise ValueError("bad_publication")
            from response_observation_view import get_response_observation_list
            result = get_response_observation_list(
                self.db, enabled=publication,
                projects=None if project is None else [project],
                limit=limit, cursor=cursor, max_age_s=max_age_s)
            return {"snapshot": self.meta, "project_id": project, **result,
                    "warnings": list(dict.fromkeys(WARNINGS + result["warnings"]))}
        if kind in ("project_metadata", "cross_lists"):
            if not isinstance(dataset, str):
                raise ValueError("bad_dataset")
            if type(publication) is not bool or type(unread_only) is not bool:
                raise ValueError("bad_publication")
            if not publication:
                result = {"state": "publication_disabled", "rows": []}
            elif kind == "project_metadata":
                if not isinstance(project, int):
                    raise ValueError("project_required")
                from project_metadata_contract import DATASETS
                from project_metadata_view import get_project_metadata
                if dataset not in DATASETS:
                    raise ValueError("bad_dataset")
                result = get_project_metadata(
                    self.db, project, dataset, item_id=item_id,
                    include_chat=include_chat,
                    now=self.meta["generated_at"])
            else:
                from cross_lists_view import get_cross_list
                if dataset not in ("mentioned", "bookmarked") or project is not None:
                    raise ValueError("bad_cross_list_scope")
                result = get_cross_list(
                    self.db, dataset, enabled=True, unread_only=unread_only,
                    now=self.meta["generated_at"])
            return {"snapshot": self.meta, "warnings": WARNINGS,
                    "project_id": project, "dataset": dataset, **result}
        if kind == "patient_context":
            return {"snapshot": self.meta, "warnings": WARNINGS,
                    **self._patient_context(project, view, since, query, role, cursor)}
        handlers = {
            **dict.fromkeys(("search", "senders", "timeline", "thread", "candidates"),
                            lambda: self._messages(kind, project, limit, cursor, query, message_id, since, until)),
            "status": lambda: self._status(project, limit, cursor),
            "evidence": lambda: {"message": self._message(project, message_id)},
            "attachments": lambda: self._attachments(project, message_id, limit, cursor),
            "requests": lambda: self._requests(project, request_id, status, limit, cursor),
            "staff": lambda: self._staff(project, limit),
            "qc": lambda: self._qc(project, message_id, limit, cursor, needs_confirmation),
            "receipt": lambda: self._receipt(project, command_id, payload_hash),
            "semantic": lambda: self._semantic(project, message_id),
            "comparison": lambda: self._comparison(project, message_id),
            # T15: the versioned machine read model — aggregate scope
            # (ids/states/coverage only) unless scope=detail is asked
            "read_model": lambda: self._read_model(project, scope, limit),
            "loops": lambda: self._loops(project, limit),
            "operations": lambda: self._operations(project, limit, cursor),
        }
        if kind not in handlers:
            raise ValueError("unknown_view")
        result = handlers[kind]()
        return {"snapshot": self.meta, "snapshot_age_s": max(0, time.time() - self.meta["generated_at"]),
                "warnings": WARNINGS, "project_id": project,
                "query": {"kind": kind, "text": query, "since": since, "until": until,
                          "message_id": message_id, "request_id": request_id, "status": status}, **result}


def _parser():
    return mcs_view_args.build_parser(__doc__)


def main(argv=None):
    args = vars(_parser().parse_args(argv))
    snapshot, cmd_dir = args.pop("snapshot"), args.pop("cmd_dir")
    action = args.pop("action", None)
    confirmed = args.pop("confirm_human", False)
    view = None
    try:
        if args["kind"] == "local_measurements":
            # Local operator only; remote transports need separate actor and revocation checks.
            from measurement_local_view import read_snapshot
            from mcs_util import load_config_checked
            result = read_snapshot(snapshot, args["project"], cfg=load_config_checked(), cursor=args["cursor"])
            print(json.dumps(result, ensure_ascii=False, allow_nan=False))
            return 1 if result["outcome"] == "unknown" else 0
        view = View(snapshot)  # Gate commands on an upgraded, published snapshot; never open the live writer DB.
        if args["kind"] == "card_part_plan":
            if (not valid_uuid(args["delivery_id"])
                    or not valid_text(args["part_id"], 64)):
                raise ValueError("bad_part_identity")
            from notify_recovery import card_part_resolve_plan
            result = card_part_resolve_plan(view.db, args["delivery_id"], args["part_id"],
                                            include_related=args["include_related"])
        elif args["kind"] == "card_part_tracking_plan":
            from mcs_util import load_config_checked
            from notify_tracking_ack import build_plan
            result = build_plan(view.db, args["delivery_id"], args["part_id"], cfg=load_config_checked())
        elif args["kind"] == "attachment_identity_plan":
            if (not valid_uuid(args["delivery_id"])
                    or not valid_text(args["part_id"], 64)):
                raise ValueError("bad_part_identity")
            from notify_recovery import attachment_identity_confirm_plan
            result = attachment_identity_confirm_plan(view.db, args["delivery_id"], args["part_id"])
        elif args["kind"] == "recovery_parts":
            from mcs_util import load_config_checked
            from notify_recovery import recovery_worklist
            from notify_recovery_breakdown import recovery_summary
            cfg = load_config_checked()
            result = recovery_worklist(view.db, cfg, limit=args["limit"], offset=args["offset"])
            result["summary"] = recovery_summary(view.db, cfg)
        elif args["kind"] == "card_part_check":
            if (not valid_uuid(args["delivery_id"])
                    or not valid_text(args["part_id"], 64)):
                raise ValueError("bad_part_identity")
            from notify_recovery import card_part_check
            result = card_part_check(view.db, str(args["data_dir"]),
                                     args["delivery_id"], args["part_id"])
        elif action in ("create", "update") or args["kind"] == "control":
            req = requests.parse_command(sys.stdin.buffer.read(requests.MAX_COMMAND_BYTES + 1))
            if not isinstance(req, dict) or req.keys() & {"cmd", "version", "project_id", "human_confirmed"}:
                raise ValueError("bad_command_envelope")
            command = ("ops." if args["kind"] == "control" else "request.") + action
            if command.startswith("request.") and "reason" not in req:
                raise ValueError("reason_required")
            version = 1
            if action == "card_resolve":
                from notify_scope import TRANSPORT_VERSIONS
                transport = req.get("transport", "discord")
                if not isinstance(transport, str) or transport not in TRANSPORT_VERSIONS:
                    raise ValueError("bad_transport")
                version = TRANSPORT_VERSIONS[transport]
            req = {**req, "cmd": command, "version": version,
                   "human_confirmed": confirmed}
            if action not in ("card_resolve", "card_part_resolve", "card_part_tracking_ack", "attachment_identity_confirm"):
                req["project_id"] = args["project"]
            result = requests.enqueue(req, cmd_dir)
        elif args["kind"] == "notification_receipt":
            result = {"snapshot": view.meta,
                      "snapshot_age_s": max(
                          0, time.time() - view.meta["generated_at"]),
                      **view.notification_receipt(
                          args["command_id"], args["payload_hash"])}
        elif args["kind"] == "stats":
            result = view.stats(args)
        elif args["kind"] == "signals":
            result = view.signals(args)
        else:
            result = view.read(**args)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 1 if (result.get("outcome") == "unknown" or
                     (args["kind"] in ("card_part_plan", "card_part_tracking_plan", "attachment_identity_plan",
                                       "card_part_check") and "error" in result) or
                     (args["kind"] == "card_part_check"
                      and result.get("journal_check") == "unknown")) else 0
    except (ValueError, OSError, sqlite3.Error, RecursionError) as error:
        # User text/SQL/paths must never be interpolated into error logs.
        code = safe_error_code(error)
        print(json.dumps({"ok": False, "error": code}))
        return 1
    finally:
        if view is not None:
            view.close()


if __name__ == "__main__":
    sys.exit(main())

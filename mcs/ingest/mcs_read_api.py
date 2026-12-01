"""MCS の読取りAPI（未読・履歴・スレッド・一覧・連携サマリー・自分の所属）をGETのみで正規化する。"""
from __future__ import annotations

from datetime import datetime

from mcs_contract import (MCSError, SessionExpired, SchemaError, Message, UnreadPatient, UnreadSnapshot,
                          MessageBatch, ReplyBatch, project_url, valid_id)
from mcs_payload import (text_field, sender_name, profession, page_has_next, patient_name_info, patient_name_karte,
                         unread_patient, normalize_message, normalize_root, normalize_threads)
from mcs_reaction_actors import walk_reaction_actors

# The MCS unread screen (and its unread=1 route) lists at most this many
# messages per project — owner-confirmed 2026-09-30. Reaching it means
# older unread rows may be invisible to the unread walk.
UNREAD_SCREEN_CAP = 80

# 連携サマリー is a 150-char field on the MCS side; 600 bounds a misbehaving
# response without ever truncating a legitimate one
KARTE_SUMMARY_MAX_CHARS = 600


def _thread_has_next(r) -> bool:
    """Thread page continuation: no ``paginate`` means the last page; a non-object one is a schema error."""
    if "paginate" not in r:
        return False
    if not isinstance(r["paginate"], dict):
        raise SchemaError("thread: paginate invalid")
    return page_has_next(r["paginate"], "thread")


def _recent_projects(patients):
    """Keep the newest observation of projects that moved across page boundaries."""
    seen = {}
    for patient in patients:
        previous = seen.get(patient.project_id)
        if previous is None or patient.last_activity > previous.last_activity or (
                patient.last_activity == previous.last_activity and patient.last_message_id is not None):
            seen[patient.project_id] = patient
    return sorted(seen.values(), key=lambda p: p.last_activity, reverse=True)

def thread_page_budget(reply_count: int) -> dict:
    """fetch_thread kwargs that cover a thread of reply_count replies (10 per page)."""
    # fetch_thread's default 10 pages already covers 100 replies
    return {"max_pages": (reply_count + 9) // 10} if reply_count > 100 else {}


class MCSReadMixin:
    """GET-only reads over the adapter's ``_get``; the adapter owns transport, session and writes."""

    def self_profile(self) -> dict:
        """The logged-in user's own profile — sender id, display name,
        specialist professions, and station names — the signal engine's
        default self identity (config signals.self_* overrides it).
        Accepts a bare user object or a {"user": {...}} envelope.
        Raises MCSError(kind='self_profile_unavailable') when the
        endpoint does not serve a usable profile."""
        try:
            d = self._get("/users/self", extend_session=False)
        except SessionExpired:
            raise          # an expired session is its own signal —
                           # never relabel it as a missing endpoint
        except MCSError as e:
            raise MCSError("self_profile_unavailable",
                           f"{e.kind}: {e.detail}",
                           status=e.status) from e
        u = d.get("user") if isinstance(d.get("user"), dict) else d
        if not isinstance(u, dict):
            raise SchemaError("self_profile: user invalid")
        cats = u.get("specialist_categories") or []
        sts = u.get("stations") or []
        if (not isinstance(cats, list) or not isinstance(sts, list)
                or any(not isinstance(c, dict) for c in cats)
                or any(not isinstance(s, dict) for s in sts)):
            raise SchemaError("self_profile: profile fields invalid")
        profs = [n for n in (text_field(c.get("name"),
                                   "self_profile: specialist name")
                           for c in cats) if n]
        orgs = [n for n in (text_field(s.get("name"),
                                  "self_profile: station name")
                          for s in sts) if n]
        name = sender_name(u)
        if not (name or profs or orgs):
            raise SchemaError("self_profile: empty profile")
        sid = u.get("id")
        # station ids feed station_staffs(); record_self_profile keeps
        # only the identity fields, so the stored artifact is unchanged
        stations = [{"id": s["id"], "name": text_field(s.get("name"),
                                                  "self_profile: station name")}
                    for s in sts if valid_id(s.get("id"))]
        return {"sender_id": sid if type(sid) in (int, str) else None,
                "name": name,
                "professions": profs, "organizations": orgs,
                "stations": stations}

    def fetch_message_metadata(self, project_id: int, message_id: int, *,
                               parent_id: int | None = None) -> Message:
        """Read one exact post with read/session preservation for shadow refresh."""
        if not valid_id(project_id) or not valid_id(message_id):
            raise SchemaError("metadata: invalid id")
        if parent_id is not None and (not valid_id(parent_id) or parent_id == message_id):
            raise SchemaError("metadata: invalid parent id")
        path = f"/projects/{project_id}/messages"
        if parent_id is not None:
            path += f"/{parent_id}/messages"
        r = self._get(path, {
            "message_id": message_id, "per_page": 1, "keep_read_status": 1},
            extend_session=False)
        items = r.get("messages")
        if (not isinstance(items, list) or len(items) != 1
                or not isinstance(items[0], dict) or not valid_id(items[0].get("id"))
                or not valid_id(items[0].get("project_id", project_id))
                or items[0].get("id") != message_id
                or items[0].get("project_id", project_id) != project_id):
            raise SchemaError("metadata: target mismatch")
        return normalize_message(items[0], project_id, parent_id=parent_id)

    def fetch_reaction_actors(self, project_id: int, message_id: int, *,
                              max_pages: int = 10, per_page: int = 50) -> dict:
        """GET-only walk of every reaction actor on one post (see walk_reaction_actors)."""
        return walk_reaction_actors(self._get, project_id, message_id,
                                    max_pages=max_pages, per_page=per_page)

    def station_staffs(self, stations: list, per_page: int = 100,
                       max_pages: int = 10, *, strict_self: bool = False) -> list:
        """The pharmacy's own member roster: GET /stations/{id}/staffs
        for each own station (from /users/self), paginated. Shared
        facility accounts (is_station_account) are skipped. Returns
        [{staff_id, name, professions, station, is_self}] in MCS order.
        Raises MCSError(kind='station_staffs_unavailable') on failure —
        an expired session stays SessionExpired. strict_self (identity
        proof for a write) raises SchemaError instead of skipping an
        is_self row that is unusable, so a dropped second self cannot
        make the remaining one look unique."""
        out = []
        for st in stations:
            sid, sname = st.get("id"), st.get("name") or ""
            if not valid_id(sid):
                continue
            for page in range(1, max_pages + 1):
                try:
                    r = self._get(f"/stations/{sid}/staffs",
                                  {"per_page": per_page, "page": page},
                                  extend_session=False)
                except SessionExpired:
                    raise
                except MCSError as e:
                    raise MCSError("station_staffs_unavailable",
                                   f"{e.kind}: {e.detail}",
                                   status=e.status) from e
                users, pag = r.get("users"), r.get("paginate")
                if not isinstance(users, list) or not isinstance(pag, dict) \
                        or any(not isinstance(u, dict) for u in users):
                    raise SchemaError("staffs: page invalid")
                for u in users:
                    if u.get("is_station_account") is True \
                            or not valid_id(u.get("id")):
                        if strict_self and u.get("is_self") is True:
                            raise SchemaError("staffs: self row unusable")
                        continue
                    name = sender_name(u)
                    if not name:
                        if strict_self and u.get("is_self") is True:
                            raise SchemaError("staffs: self row unusable")
                        continue
                    out.append({"staff_id": u["id"], "name": name,
                                "professions": [p for p in profession(u)
                                                .split(", ") if p],
                                "station": sname,
                                "is_self": u.get("is_self") is True})
                if not page_has_next(pag, "staffs"):
                    break
            else:
                raise MCSError("pages_exceeded", "station staffs",
                               retryable=True)
        return out

    def fetch_memo_summary(self, karte_id: int) -> dict | None:
        """Read the patient's 連携サマリー (memo_summary); None when none is registered.

        GET only — the POST routes (update, read_status) are never called,
        so other viewers' 更新 badges stay untouched. An unregistered
        summary carries no comment/user/updated_at at all. Unknown keys
        are dropped; comment is capped at KARTE_SUMMARY_MAX_CHARS."""
        r = self._get(f"/kartes/{karte_id}/memo_summary")
        ms = r.get("memo_summary")
        if not isinstance(ms, dict):
            raise SchemaError("memo_summary: object missing")
        for key in ("is_editable", "is_read"):
            if type(ms.get(key)) is not bool:
                raise SchemaError(f"memo_summary: {key} invalid")
        if not isinstance(ms.get("read_style"), str):
            raise SchemaError("memo_summary: read_style invalid")
        comment = ms.get("comment")
        if comment is None:
            return None
        if not isinstance(comment, str):
            raise SchemaError("memo_summary: comment invalid")
        user = ms.get("user") or {}
        if not isinstance(user, dict):
            raise SchemaError("memo_summary: user invalid")
        return {
            "comment": comment[:KARTE_SUMMARY_MAX_CHARS],
            "updated_at": text_field(ms.get("updated_at"),
                                "memo_summary: updated_at"),
            "is_editable": ms["is_editable"],
            "user": {
                "profession": text_field(user.get("profession"),
                                    "memo_summary: user profession"),
                "name": text_field(user.get("name"), "memo_summary: user name")},
        }

    def list_unread(self, per_page: int = 100,
                    max_pages: int = 50) -> UnreadSnapshot:
        """Unread projects enumerated via /projects?include_meta=1 filtered
        by the per-project is_unread flag — the dedicated /projects/unread
        route went 403 server-side (every sibling stayed 200) and the web
        app itself lists unread through include_meta.

        paginate.timestamp is a per-request server clock on this route, not
        a shared snapshot cursor — consecutive pages legitimately differ,
        so the old page-drift restart no longer applies. snapshot_ts takes
        the MINIMUM observed timestamp (the walk's start): mark_as_read(ts)
        then can never cover a message posted after the walk began — such a
        message stays unread for the next tick."""
        patients: list[UnreadPatient] = []
        listed_patients: list[UnreadPatient] = []
        ts = None
        prev_page_ids: set[int] | None = None
        for page in range(1, max_pages + 1):
            r = self._get("/projects", {
                "per_page": per_page, "page": page,
                "include_meta": 1, "include_paginate_totals": 0})
            pag = r.get("paginate")
            if not isinstance(pag, dict):
                raise SchemaError("unread: paginate missing")
            projs = r.get("projects")
            if not isinstance(projs, list):
                raise SchemaError("unread: projects missing")
            page_ts = pag.get("timestamp")
            if not valid_id(page_ts):
                raise SchemaError("unread: paginate.timestamp invalid")
            ts = page_ts if ts is None else min(ts, page_ts)
            ids = set()
            for p in projs:
                if not isinstance(p, dict) or not valid_id(p.get("id")):
                    raise SchemaError("unread: invalid project id")
                ids.add(p["id"])
                if type(p.get("is_unread")) is not bool:
                    raise SchemaError("unread: is_unread missing/invalid")
                patient = unread_patient(p, "unread")
                listed_patients.append(patient)
                if not p["is_unread"]:
                    continue
                patients.append(patient)
            if prev_page_ids is not None and ids and ids <= prev_page_ids:
                raise SchemaError("unread: pagination not advancing")
            prev_page_ids = ids
            if not page_has_next(pag, "unread"):
                break
        else:
            raise MCSError("pages_exceeded", "unread list > 50 pages",
                           retryable=True)
        return UnreadSnapshot(timestamp=ts, patients=_recent_projects(patients),
                              listed_patients=_recent_projects(listed_patients))

    def fetch_unread_messages(self, project_id: int, timestamp: int,
                              per_page: int = 10,
                              max_pages: int = 20) -> MessageBatch:
        """Partial-page resilience: if a mid-walk page fails, already-fetched
        completed pages and any terminal error are returned together so the
        caller can save them and mark the patient incomplete (Oracle B04).

        The unread screen lists at most UNREAD_SCREEN_CAP messages (owner
        confirmed 2026-09-30); the route reports has_next=false at that
        point even when older unread rows exist. A walk that ends on the
        cap, or returns fewer rows than paginate.total_entries, is flagged
        ``capped`` — the caller keeps the patient incomplete until the
        history walk has stored everything down to the oldest unread."""
        msgs: list[Message] = []
        pages = 0
        reached = False
        error = None
        total = None
        for page in range(1, max_pages + 1):
            try:
                r = self._get(f"/projects/{project_id}/messages", {
                    "unread": 1, "timestamp": timestamp,
                    "keep_read_status": 1, "include_meta": 1,
                    "exclude_terminated_ex_application": 1,
                    "include_paginate_totals": 1,
                    "per_page": per_page, "page": page})
                items = r.get("messages")
                pag = r.get("paginate")
                if not isinstance(items, list) or not isinstance(pag, dict):
                    raise SchemaError(
                        f"messages[{project_id}]: page schema invalid")
                has_next = page_has_next(pag, f"messages[{project_id}]")
                if type(pag.get("total_entries")) is int:
                    total = pag["total_entries"]
                page_messages = []
                for m in items:
                    page_messages.append(normalize_root(m, project_id, f"messages[{project_id}]"))
            except MCSError as e:
                error = e
                break
            msgs.extend(page_messages)
            pages += 1
            if not has_next:
                reached = True
                break
        else:
            error = MCSError(
                "pages_exceeded", f"messages[{project_id}]", retryable=True)
        capped = error is None and reached and (
            len(msgs) >= UNREAD_SCREEN_CAP
            or (total is not None and total > len(msgs)))
        return MessageBatch(msgs, pages, reached, error, capped)

    def _project_detail(self, project_id: int) -> tuple[dict, dict | None]:
        """(raw envelope, project object or None) of the project detail.
        The object must carry a bool is_archived — a permanent detail
        field — so an empty/malformed object never reads as a valid
        detail; each caller decides what an invalid one means."""
        r = self._get(f"/projects/{project_id}", {})
        proj = r.get("project")
        if proj is None and isinstance(r.get("data"), dict):
            proj = r["data"].get("project")
        if not isinstance(proj, dict) \
                or type(proj.get("is_archived")) is not bool:
            proj = None
        return r, proj

    def oldest_unread_id(self, project_id: int) -> int | None:
        """``oldest_unread_message.id`` from the project detail — the
        anchor an unread-capped patient must be walked down to before it
        may be acknowledged. None when the server reports no unread; a
        malformed detail is a SchemaError (never silently 'none')."""
        _, proj = self._project_detail(project_id)
        if proj is None:
            raise SchemaError(f"project[{project_id}]: detail invalid")
        oldest = proj.get("oldest_unread_message")
        if oldest is None:
            return None
        if not isinstance(oldest, dict) or not valid_id(oldest.get("id")):
            raise SchemaError(f"project[{project_id}]: oldest_unread invalid")
        return oldest["id"]

    def _thread_page(self, project_id: int, message_id: int,
                     page: int) -> tuple[list[Message], bool]:
        r = self._get(
            f"/projects/{project_id}/messages/{message_id}/messages",
            {"keep_read_status": 1, "page": page})
        has_next = _thread_has_next(r)
        return (normalize_threads(r.get("messages"), project_id,
                              message_id), has_next)

    def fetch_thread(self, project_id: int, message_id: int,
                     max_pages: int = 10) -> list[Message]:
        """All replies in the thread — the endpoint paginates (10/page)
        and page 1 alone truncated any thread beyond that, leaving
        reply jobs to burn out permanently. A thread still reporting
        has_next after max_pages raises thread_incomplete rather than
        certify a truncated result — callers keep their durable retry."""
        batch = self.fetch_thread_window(project_id, message_id, max_pages=max_pages)
        if batch.error is not None:
            raise batch.error
        if not batch.reached:
            raise MCSError("thread_incomplete", retryable=True)
        return batch.messages

    def fetch_thread_window(self, project_id: int, message_id: int,
                            start_page: int = 1,
                            max_pages: int = 10
                            ) -> MessageBatch:
        """Return completed thread pages with any later-page error so
        callers can save progress before retrying or recovering auth."""
        out: list[Message] = []
        seen: set[int] = set()
        pages = 0
        for page in range(start_page, start_page + max_pages):
            try:
                msgs, has_next = self._thread_page(project_id, message_id, page)
            except MCSError as error:
                return MessageBatch(out, pages=pages, reached=False, error=error)
            for m in msgs:
                if m.message_id not in seen:
                    seen.add(m.message_id)
                    out.append(m)
            pages += 1
            if not has_next:
                return MessageBatch(out, pages=pages, reached=True)
        return MessageBatch(out, pages=pages, reached=False)

    def fetch_unread_replies(self, msg: Message) -> ReplyBatch:
        """Full bodies for replies flagged is_unread (list gives snippets only).
        Merges in place; returns fetched full replies. Replies absent from
        the thread response are returned in ReplyBatch.missing so the caller
        can queue a durable refetch job instead of falsely passing the patient
        as complete (Oracle B05)."""
        if not any(t.is_unread for t in msg.replies):
            return ReplyBatch([], [])
        full = self.fetch_thread(msg.project_id, msg.message_id,
                                 **thread_page_budget(msg.reply_count))
        got_ids = {m.message_id for m in full
                   if m.body_state in ("full", "deleted")}
        unread_ids = {t.message_id for t in msg.replies if t.is_unread}
        merged = {t.message_id: t for t in msg.replies}
        for m in full:
            if m.message_id in unread_ids:
                m.is_unread = True
                merged[m.message_id] = m
        msg.replies = list(merged.values())
        missing = sorted(unread_ids - got_ids)
        return ReplyBatch([merged[i] for i in unread_ids if i in merged],
                          missing)

    def list_projects(self, per_page: int = 50,
                      max_pages: int = 20) -> list[UnreadPatient]:
        """All projects, ordered by last_message recency (verified newest-first).
        Returns UnreadPatient with last_activity (epoch) attached."""
        out: list[UnreadPatient] = []
        for page in range(1, max_pages + 1):
            r = self._get("/projects", {
                "per_page": per_page, "page": page,
                "include_paginate_totals": 0})
            projs = r.get("projects")
            pag = r.get("paginate")
            if not isinstance(projs, list) or not isinstance(pag, dict):
                raise SchemaError("projects: page invalid")
            for p in projs:
                out.append(unread_patient(p, "projects"))
            if not page_has_next(pag, "projects"):
                break
        else:
            raise MCSError("pages_exceeded", "projects inventory",
                           retryable=True)
        return _recent_projects(out)

    def list_archived_kartes(self, per_page: int = 50,
                             max_pages: int = 20) -> list[UnreadPatient]:
        """Archived (保管・削除) kartes -> their linked medical_project ids.

        Verified endpoint: GET /kartes?is_archived=1 — the ONLY params sent
        are the ones exercised live (per_page/page/is_archived/
        include_paginate_totals). Kartes without a medical_project are
        skipped (nothing is fetchable); a present-but-malformed one raises
        SchemaError rather than silently dropping a record (Oracle F10).
        Project ids are deduplicated across pages."""
        out: list[UnreadPatient] = []
        seen: set[int] = set()
        for page in range(1, max_pages + 1):
            r = self._get("/kartes", {
                "per_page": per_page, "page": page,
                "is_archived": 1, "include_paginate_totals": 0})
            kartes = r.get("kartes")
            pag = r.get("paginate")
            if not isinstance(kartes, list) or not isinstance(pag, dict):
                raise SchemaError("kartes: page invalid")
            for k in kartes:
                if not isinstance(k, dict):
                    raise SchemaError("kartes: karte invalid")
                proj = k.get("medical_project")
                if proj is None:
                    continue
                if not isinstance(proj, dict) \
                        or not valid_id(proj.get("id")):
                    raise SchemaError("kartes: medical_project invalid")
                pid = proj["id"]
                if pid in seen:
                    continue
                seen.add(pid)
                station = k.get("station") or {}
                if not isinstance(station, dict):
                    raise SchemaError("kartes: station invalid")
                patient_name, name_presence = patient_name_info(k, "kartes")
                name_karte_id, name_karte_state = patient_name_karte(k)
                out.append(UnreadPatient(
                    # medical_project.id joins the same /projects/medical
                    # namespace — the join itself is the type
                    project_id=pid,
                    project_type="medical",
                    patient_name=patient_name,
                    disease=text_field(k.get("disease"), "kartes: disease"),
                    station_name=text_field(station.get("name"),
                                       "kartes: station name"),
                    url=project_url(pid), patient_name_presence=name_presence,
                    patient_name_karte_id=name_karte_id, patient_name_karte_state=name_karte_state))
            if not page_has_next(pag, "kartes"):
                break
        else:
            raise MCSError("pages_exceeded", "archived kartes inventory",
                           retryable=True)
        return out

    def fetch_history(self, project_id: int, since_ts: int,
                      max_pages: int = 10, per_page: int = 10,
                      start_page: int = 1) -> MessageBatch:
        """Watermark backfill: walk timeline pages until created_at <= since_ts.
        Catches posts the unread API misses (e.g. read by another human).
        MessageBatch.reached reports the natural end only — under
        sort=pinned a below-cutoff item never certifies the tail — and
        pages reports pages consumed by this call for durable resume
        cursors.
        start_page lets deep imports continue from a stored cursor."""
        out: list[Message] = []
        reached = False
        pages = 0
        error = None
        observations = []
        for page in range(start_page, start_page + max_pages):
            try:
                r = self._get(f"/projects/{project_id}/messages", {
                    "exclude_terminated_ex_application": 1,
                    "keep_read_status": 1,
                    "sort": "pinned", "per_page": per_page, "page": page})
                items = r.get("messages")
                pag = r.get("paginate")
                if not isinstance(items, list) or not isinstance(pag, dict):
                    raise SchemaError(f"history[{project_id}]: page invalid")
                has_next = page_has_next(pag, f"history[{project_id}]")
                page_messages = []
                root_ids = []
                for m in items:
                    nm = normalize_root(m, project_id, f"history[{project_id}]")
                    root_ids.append(nm.message_id)
                    if since_ts and nm.posted_at:
                        try:
                            parent_ts = datetime.fromisoformat(
                                nm.posted_at).timestamp()
                        except ValueError as e:
                            raise SchemaError("history: created_at invalid") from e
                        newest = parent_ts
                        for t in nm.replies:
                            if not t.posted_at:
                                # an undated reply may be newer than since —
                                # keep the parent, like an undated parent
                                newest = float("inf")
                                break
                            try:
                                newest = max(newest, datetime.fromisoformat(
                                    t.posted_at).timestamp())
                            except (ValueError, TypeError) as e:
                                raise SchemaError(
                                    "history: reply created_at invalid") from e
                        if newest <= since_ts:
                            # sort=pinned interleaves old pinned messages
                            # among newer ones: a below-cutoff item is
                            # skipped but NEVER certifies the tail — not
                            # even at page end, since the next page may
                            # resume above the cutoff.  Termination is
                            # certified only by has_next (FIX-AD1).
                            continue
                    page_messages.append(nm)
            except MCSError as e:
                error = e
                break
            out.extend(page_messages)
            import history_walk
            observations.append(history_walk.observation(project_id, since_ts, page, per_page, has_next, root_ids))
            pages += 1
            if not has_next:
                reached = True
                break
        return MessageBatch(out, pages, reached, error, page_observations=observations)

    def fetch_latest(self, project_id: int) -> dict:
        """Latest-activity probe for one project — sees posts the unread
        set structurally cannot: the operator's own posts (never unread
        for their author) and posts another human already read. The probe
        only decides WHETHER a history fetch is warranted; message content
        is always re-fetched through fetch_history, so a latest-shaped
        object is never persisted directly.
        The endpoint always returns the newest message identity — it does
        not honor an `after` filter — so freshness is decided by comparing
        the returned id against the ledger, not server-side.
        Returns {"message_id": int|None, "is_self_only": bool} —
        message_id is the server's newest message id (None when the
        project has none)."""
        r = self._get(f"/projects/{project_id}/messages/latest")
        self_only = r.get("is_self_only")
        if self_only is not None and type(self_only) is not bool:
            raise SchemaError(f"latest[{project_id}]: is_self_only invalid")
        msg = r.get("message")
        if msg is None or msg == {}:
            # null/empty message object = no messages on the project
            return {"message_id": None, "is_self_only": bool(self_only)}
        if not isinstance(msg, dict) or not valid_id(msg.get("id")):
            raise SchemaError(f"latest[{project_id}]: message invalid")
        return {"message_id": msg["id"],
                "is_self_only": bool(self_only)}

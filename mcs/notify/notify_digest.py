"""MCS summary (#31) — the daily digest card and its on-demand view.

One display model (``parts``: heading + text sections + footer) feeds the
once-per-JST-day relayed notice and the clicker-only 📊 view on every
transport; ``notify_render.parts_text``/``fit_parts`` absorb each chat's
format and size limits. Counts, ids and (opt-in / private view only)
patient names — never bodies or summaries. Recorded fetch gaps are
always shown. A scope narrows the patients: ``all`` / ``mine`` (open
tasks assigned to the clicker, as recorded) / ``station:<name>`` /
``project:<id,...>`` / ``facility:<id>`` / ``unit:<id>`` / ``home`` / ``days:<1-7>``. Off unless
``daily_digest.enabled``; the ``notify_outbox`` row is the durable
once-per-day marker (``payload.date``).
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import unicodedata
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _mcs_path  # noqa: F401,E402  CLI entry: registers every subdir
from local_chat_vocabulary import ACQUISITION_STATES  # noqa: E402

import signal_store  # noqa: E402
import notify_homecare
import notify_morning_brief
import self_identity
import signal_policy  # noqa: E402
import structured_view  # noqa: E402
from mcs_queries import JST, coverage_gaps  # noqa: E402
from message_observations import get_message_metadata  # noqa: E402
from notify_render import fit_parts, parts_text  # noqa: E402
from notify_signal_text import SIGNAL_TYPE_LABEL  # noqa: E402
from notify_card_identity import plain_notice, project_display_name  # noqa: E402
from notify_task_views import assignee_matches  # noqa: E402
from stamp_contract import STAMP_EMOJI, reaction_label  # noqa: E402
import followup_queue  # noqa: E402

KIND = "daily_digest"
MAX_LIST = 10
DAY_S = 86400
MAX_DAYS = 7
STALE_ALERT_D = 3        # an open alert first detected longer ago
                         # than this and never acked is re-surfaced
NOTICE_BUDGET = 1900     # relayed text notice (one chat message)
# request/deadline-type signals are the task block's business, not the
# candidate count's (design #13: 期限・予定・依頼は含めない)
EXCLUDED_SIGNALS = frozenset({"request_overdue", "request_aging",
                              "rx_period_expiry", "rx_period_lapsed"})
SCOPE_HELP = "全体 / 担当 / 職員:ID / 施設:名前 / facility:ID / unit:ID / home / 患者:ID,ID / 日数:1-7（空白区切りで組合せ）"


def settings(cfg) -> dict | None:
    """Digest settings from config, or None when the digest is off."""
    d = (cfg or {}).get("daily_digest")
    if not isinstance(d, dict) or d.get("enabled") is not True:
        return None
    hour = d.get("hour_jst", 8)
    scope = d.get("scope", "all")
    def flag(key):
        value = d.get(key, True)
        return value if type(value) is bool else True
    return {"hour_jst": hour if type(hour) is int and 0 <= hour <= 23 else 8,
            "include_names": d.get("include_names") is True,
            "compact_with_periodic": flag("compact_with_periodic"),
            "skip_when_quiet": flag("skip_when_quiet"),
            "homecare_notices": d.get("homecare_notices") is True,
            "scope": scope if isinstance(scope, str) else "all"}


_FULLWIDTH_NUM = str.maketrans("０１２３４５６７８９，", "0123456789,")


def _scope_token(tok):
    cut = min((i for i in (tok.find(":"), tok.find("：")) if i >= 0), default=len(tok))
    # Normalize the key only; station names after the first colon stay as typed.
    return unicodedata.normalize("NFKC", tok[:cut]).lower(), tok[cut + 1:]


def parse_scope(text) -> dict | str:
    """``all mine station:X project:1,2 days:3`` -> filter dict, or a JA
    error string. Kinds combine with AND; repeated station/project OR."""
    out = {"mine": False, "stations": [], "projects": [], "days": 1, "homecare": []}
    for tok in str(text or "").split():
        key, val = _scope_token(tok)
        # only full-width digits and comma: NFKC would also turn ² into 2
        num = val.translate(_FULLWIDTH_NUM)
        if key in ("all", "全体") and not val:
            continue
        if key in ("mine", "担当") and not val:
            out["mine"] = True
        elif key in ("station", "施設") and val:
            out["stations"].append(val[:60])
        elif key in ("home", "個人宅") and not val:
            out["homecare"].append("home")
        elif (key in ("facility", "unit") and num.isascii() and num.isdigit()
                and len(num) <= 15 and int(num) > 0):
            out["homecare"].append(f"{key}:{int(num)}")
        elif key in ("staff", "職員") and num.isascii() and num.isdigit() and len(num) <= 15 and int(num) > 0:
            out["staff"] = int(num)
        elif key in ("project", "患者") and val:
            try:
                ids = [int(v) for v in num.split(",")
                       if v.isascii() and v.isdigit()]
            except ValueError:
                return f"患者指定が不正（患者IDは数字）: {tok[:40]}"
            if not ids or len(ids) != len(num.split(",")):
                return f"患者指定が不正（患者IDは数字）: {tok[:40]}"
            out["projects"] += ids
        elif key in ("days", "日数") and num.isascii() and num.isdigit():
            try:
                days = int(num)
            except ValueError:
                days = 0
            if not 1 <= days <= MAX_DAYS:
                return f"絞込み不明: {tok[:40]}（{SCOPE_HELP}）"
            out["days"] = days
        else:
            return f"絞込み不明: {tok[:40]}（{SCOPE_HELP}）"
    if len(out["homecare"]) > 1:
        return "facility・unit・homeは1つだけ。"
    return out


def _scope_label(flt, name, meta=None) -> str:
    parts = []
    if flt["mine"]:
        kind = "受け持ち" if (meta or {}).get("mine_authoritative") else "記録上"
        parts.append(f"担当（{kind}: {plain_notice(name, 30) or '不明'}）")
    if flt.get("staff"):
        parts.append(f"職員ID {flt['staff']}の受け持ち")
    if flt["stations"]:
        parts.append("施設 " + "・".join(plain_notice(s, 30)
                                         for s in flt["stations"]))
    if flt.get("homecare"):
        scope = flt["homecare"][0]
        kind, _, value = scope.partition(":")
        parts.append({"home": "個人宅", "facility": "施設ID " + value, "unit": "ユニットID " + value}[kind])
    if flt["projects"]:
        parts.append("患者ID " + ",".join(map(str, flt["projects"][:5]))
                     + ("…" if len(flt["projects"]) > 5 else ""))
    label = " / ".join(parts) or "全患者"
    meta = meta or {}
    if meta.get("homecare_state") == "missing":
        label += "（在宅台帳なし）"
    elif meta.get("homecare_state") == "unreadable":
        label += "（在宅台帳不明）"
    elif meta.get("unlinked_mcs"):
        label += f"（範囲未確認 {meta['unlinked_mcs']}件）"
    return label


def _staff_details_for_actor(actor):
    """Verified active home-care staff ``(id, name)`` for a chat actor, or None."""
    return _staff_lookup(actor)[0]


def _staff_lookup(actor):
    """``(details, ledger_state)``: the staff ``(id, name)`` or None, and how the ledger read."""
    if not actor:
        return None, "ok"
    def query(hc):
        import homecare_identities
        staff_id = homecare_identities.staff_for_actor(hc, actor)
        if staff_id is None:
            return None
        row = hc.execute("SELECT name FROM staff WHERE staff_id=?", (staff_id,)).fetchone()
        return None if row is None else (staff_id, row["name"])

    return notify_homecare.read_with_state(query)


def scope_projects(db, flt, name=None, allowed=None, *, scope_meta=None, actor=None) -> set | None:
    """Live project ids the filter keeps (None = unrestricted). ``allowed``
    is the caller's project scope and always applies."""
    keep = None if allowed is None else set(allowed)

    def narrow(ids):
        nonlocal keep
        keep = set(ids) if keep is None else keep & set(ids)

    if flt["mine"]:
        details, ledger_state = _staff_lookup(actor)
        staff_id = None if details is None else details[0]
        if staff_id is None:
            if ledger_state == "unreadable" and scope_meta is not None:
                # the identity could not be checked: say so rather than pass the name scope off as the caseload
                scope_meta["homecare_state"] = ledger_state
            # Before an identity is registered, keep the legacy display-name task scope.
            mine = {r["project_id"] for r in db.execute(
                "SELECT project_id, assignee FROM requests "
                "WHERE status IN ('open','in_progress')")
                if assignee_matches(r["assignee"], name)}
        else:
            mine = set()
            if scope_meta is not None:
                scope_meta["mine_authoritative"] = True
            candidates = keep if keep is not None else {
                row[0] for row in db.execute("SELECT project_id FROM patients")}
            hc, state = notify_homecare.open_readonly()
            if hc is not None:
                try:
                    import homecare_scope
                    mine = set(homecare_scope.scope_projects(
                        hc, "mine", actor=staff_id, mcs_projects=candidates)["projects"])
                except notify_homecare.READ_ERRORS:
                    state = "unreadable"
                finally:
                    hc.close()
            if state != "ok" and scope_meta is not None:
                # an unread ledger is not "no patients of mine": say so, as the home-care scope does
                scope_meta["homecare_state"] = state
        narrow(mine)
    if flt.get("staff"):
        candidates = keep if keep is not None else {
            row[0] for row in db.execute("SELECT project_id FROM patients")}
        hc, state = notify_homecare.open_readonly()
        if hc is None:
            narrow([])
            if scope_meta is not None:
                scope_meta["homecare_state"] = state
        else:
            try:
                import homecare_scope
                try:
                    resolved = homecare_scope.scope_projects(
                        hc, "mine", actor=flt["staff"], mcs_projects=candidates)
                except notify_homecare.READ_ERRORS:
                    narrow([])
                    if scope_meta is not None:
                        scope_meta["homecare_state"] = "unreadable"
                else:
                    narrow(resolved["projects"])
                    if scope_meta is not None:
                        scope_meta["unlinked_mcs"] = resolved["unlinked_mcs"]
                        scope_meta.setdefault("homecare_state", "ok")
            finally:
                hc.close()
    if flt["stations"]:
        narrow(r["project_id"] for r in db.execute(
            "SELECT project_id, station_name FROM patients")
            if any(s in (r["station_name"] or "") for s in flt["stations"]))
    if flt["projects"]:
        narrow(flt["projects"])
    if flt.get("homecare"):
        hc, state = notify_homecare.open_readonly()
        if hc is None:
            narrow([])
            if scope_meta is not None:
                scope_meta["homecare_state"] = state
        else:
            try:
                import homecare_scope
                candidates = keep if keep is not None else {
                    row[0] for row in db.execute("SELECT project_id FROM patients")}
                try:
                    resolved = homecare_scope.scope_projects(
                        hc, flt["homecare"][0], mcs_projects=candidates)
                except notify_homecare.READ_ERRORS:
                    narrow([])
                    if scope_meta is not None:
                        scope_meta["homecare_state"] = "unreadable"
                else:
                    narrow(resolved["projects"])
                    if scope_meta is not None:
                        # a staff lookup that could not read the ledger (mine) stays reported
                        scope_meta["unlinked_mcs"] = resolved["unlinked_mcs"]
                        scope_meta.setdefault("homecare_state", "ok")
            finally:
                hc.close()
    return keep


def _ids(pairs, fmt) -> str:
    shown = ", ".join(fmt(p) for p in pairs[:MAX_LIST])
    return shown + (f" 他{len(pairs) - MAX_LIST}件" if len(pairs) > MAX_LIST
                    else "")


def _self_reaction_count(db, since, until, keep=None) -> tuple:
    posts, by_type = followup_queue.self_reaction_counts(db, since, until, keep)
    by_label = {}
    for reaction_type, message_ids in by_type.items():
        label = STAMP_EMOJI.get(reaction_type, "❔") + reaction_label(reaction_type)
        by_label.setdefault(label, set()).update(message_ids)
    return posts, {label: len(message_ids) for label, message_ids in by_label.items()}


OWN_POST_DAYS = 7

def _ago(seconds) -> str:
    return (f"{int(seconds // DAY_S)}日経過" if seconds >= DAY_S
            else f"{int(seconds // 3600)}時間経過" if seconds >= 3600
            else "1時間未満")


def _observed(meta) -> str:
    return (f"観測 {datetime.fromtimestamp(meta['reactions_observed_at'], JST):%m-%d %H:%M}"
            if meta["reactions"] is not None else
            "スタンプ記録不明" if meta["reactions_status"] == "invalid"
            else "スタンプ" + ACQUISITION_STATES["not_fetched"])


def _listed(rows) -> list:
    return rows[:MAX_LIST] + ([f"・…他{len(rows) - MAX_LIST}件"]
                              if len(rows) > MAX_LIST else [])


def _own_unreacted(db, until, ok, room, self_id) -> list:
    """本人のroot投稿で他者の反応が観測されていないもの。未取得・不正は別に数える。"""
    found = followup_queue.own_unreacted_rows(db, until, ok, self_id)
    if found["self_id_missing"]:
        return ["本人ID不明のため未判定。"]
    rows = [(f"・{room(r['project_id'])} "
             f"{_ago(until - r['posted_at_ts'])}・{_observed(r['metadata'])}",
             {r["project_id"]}) for r in found["rows"]]
    head = [f"反応なし {len(rows)}投稿"]
    if found["unfetched"] or found["invalid"]:
        head.append(_stamp_gaps(found["unfetched"], found["invalid"]))
    return head + _listed(rows)


def _response_state_text(state) -> str:
    reply, stamp = state
    reply_text = {"reply_present": "あり", "reply_unknown": "判定不可（本人ID・時刻不明）",
                  "reply_absent": "観測なし"}[reply]
    stamp_text = {"reaction_invalid": "記録不明", "reaction_failed": "再" + ACQUISITION_STATES["fetch_failed"],
                  "reaction_missing": ACQUISITION_STATES["not_fetched"], "reaction_present": "あり",
                  "reaction_absent": "観測なし"}[stamp]
    stamp_text = "本人スタンプ" + stamp_text
    return f"自分の返信{reply_text}・{stamp_text}"


_UNREAD = followup_queue.UNREAD  # an omitted latest-signal read; {} is a real (empty) read


def _addressed_unanswered(db, until, ok, room, self_id, signals_on,
                          archived=frozenset(), *, latest=_UNREAD) -> list:
    """自分宛で応答未観測: 既存シグナルと、本人userメンション後の返信・本人反応なし。
    アーカイブ済み患者の行はアクティブ患者の後に並べる。"""
    found = followup_queue.addressed_unanswered_rows(
        db, until, ok, self_id, signals_on, archived,
        latest=latest)
    rows = []
    for r in found["rows"]:
        state = "本人ID不明" if self_id is None else _response_state_text(r["state"])
        if r["kind"] == "signal":
            text = f"・{room(r['project_id'])} 薬剤師宛の依頼に返信記録なし・{state}"
        else:
            target = {"station": "自事業所宛", "staff": "自事業所の職員宛"}.get(
                r.get("addressed_kind"), "自分宛")
            text = (f"・{room(r['project_id'])} {target}・"
                    f"{_ago(until - r['posted_at_ts'])}・{state}")
        rows.append((r["project_id"], text))
    rows = [(t, {pid}) for pid, t in rows]
    notes = []
    if self_id is None:
        notes.append("本人ID不明のため本人宛・返信は未判定。"
                     if found.get("own_identity_known") else
                     "本人ID不明のためメンションは未判定。")
    if found.get("station_own"):
        notes.append(f"自事業所宛: {found['station_own']}投稿")
    if found.get("station_other"):
        notes.append(f"他の施設宛: {found['station_other']}投稿")
    if found["unknown"]:
        notes.append(f"宛先不明: {found['unknown']}投稿")
    if not rows and not found["station"] and not found["unknown"] and not (
            self_id is None and found["scanned"]):
        return []
    undetermined = "（メンション未判定）" if self_id is None else ""
    return [f"{len(rows)}件{undetermined}",
            *notes, *_listed(rows)]


def _stale_open_unacked(db, now: float, *, latest=_UNREAD) -> list:
    """[(key, latest content)] — open stale alert keys no live acknowledgement covers."""
    return followup_queue.stale_unacked(
        db, now, latest=latest)


def build(db, cfg, since: float, until: float, flt=None, *,
          names: bool = False, name: str | None = None,
          allowed=None, private: bool = False, shown: set | None = None,
          scope_state: dict | None = None, actor=None, snapshot_data=None,
          previous_metrics=None, window_note: str | None = None) -> dict:
    """The summary display model for [since, until). ``flt`` is a
    parse_scope dict (None = all); ``names`` shows patient names next to
    project ids; ``allowed`` is the caller's project scope; ``shown``
    collects the projects whose source rows survive into the final model, for
    the access record (rows cut by the list or size limits are not shown);
    ``window_note`` is a footer line explaining how the window was chosen."""
    import notify_task_views
    import notify_patient_summary
    flt = flt or parse_scope("")
    scope_meta = {}
    keep = scope_projects(db, flt, name, allowed, scope_meta=scope_meta, actor=actor)
    if scope_state is not None:
        scope_state.update(scope_meta)
    live = {r[0] for r in db.execute(
        "SELECT project_id FROM patients WHERE COALESCE(is_archived,0)=0")}
    # archived patients stay listed, after the active ones and marked;
    # stamp-based sections keep them out (their stamps are never fetched)
    archived = {r[0] for r in db.execute(
        "SELECT project_id FROM patients WHERE is_archived=1")}

    def ok(pid) -> bool:
        return keep is None or pid in keep

    def room(pid) -> str:
        name_ = plain_notice(project_display_name(db, pid), 60) if names else ""
        # staff read names; the internal id only identifies a room when
        # names are off or missing
        label = (name_ or f"project {pid}") \
            + (notify_task_views.ARCHIVED_MARK if pid in archived else "")
        return label

    start = datetime.fromtimestamp(since, JST)
    end = datetime.fromtimestamp(until, JST)
    span = (f"直近{round((until - since) / DAY_S)}日"
            if until - since > DAY_S * 1.5 else
            f"{start:%m-%d %H:%M}〜{end:%m-%d %H:%M}")
    title = ("📊 MCS サマリー" if private else "🌅 MCS 日次サマリー") \
        + f"（{end:%m-%d %H:%M} JST）"
    max_age = cfg.get("notify_max_age_h")
    # history imports land with first_seen in the window but an old post
    # time; measured from the window start so days:N keeps its N days
    floor = (min(until - float(max_age) * 3600, since)
             if type(max_age) in (int, float) and max_age > 0 else None)
    rows = followup_queue.new_message_rows(db, since, until, ok, floor)
    urgent = followup_queue.urgent_rows(db, since, until, ok, floor, rows=rows)
    if snapshot_data is None:
        snapshot_data = notify_morning_brief.snapshot(
            db, cfg, since, until, ok=ok, previous_metrics=previous_metrics)
    if scope_state is not None:
        scope_state["morning_snapshot"] = snapshot_data

    today = end.date().isoformat()
    # A verified home-care identity makes ``mine`` a patient scope; only the legacy fallback filters tasks by name.
    task_name = name if flt["mine"] and not scope_meta.get("mine_authoritative") else None
    tasks = followup_queue.task_due_rows(db, today, ok, task_name)
    late = [t["project_id"] for t in tasks
            if t["due_date"] and t["due_date"] < today]
    due = [t["project_id"] for t in tasks if t["due_date"] == today]

    sig = cfg.get("signals")
    signals_on = isinstance(sig, dict) and sig.get("notify") is True
    # per type, split active (False) / archived (True) so archived alerts
    # are counted in the total but listed after active ones, marked
    by_type: dict = {False: {}, True: {}}
    stale_by: dict = {False: {}, True: {}}
    # one read of the signal history serves every digest section
    latest = signal_store.latest_signal_states(db) if signals_on else _UNREAD
    if signals_on:
        by_type = followup_queue.open_signal_counts(latest, ok, archived, EXCLUDED_SIGNALS)
        for _key, c in _stale_open_unacked(db, until, latest=latest):
            if ok(c["project_id"]):
                part = stale_by[c["project_id"] in archived]
                part[c["type"]] = part.get(c["type"], 0) + 1

    def by_class(counts) -> list:
        """[(suffix, {type: n})] — active first, then archived, non-empty."""
        return [(notify_task_views.ARCHIVED_MARK if is_archived else "", counts[is_archived])
                for is_archived in (False, True) if counts[is_archived]]

    patients = len(live if keep is None else live & keep)
    summary = (f"新着 {len(rows)}件・緊急度高 {len(urgent)}件"
               + (f"・アラート {sum(n for d in by_type.values() for n in d.values())}件"
                  if signals_on else "")
               + f"・未完了タスク {len(tasks)}件" + _nonzero(
                   (("期限切れ", len(late)), ("本日期限", len(due)))))
    delta = snapshot_data.get("delta") or {}
    if delta:
        labels = {"open_tasks": "未完了", "late_tasks": "期限切れ", "stale_alerts": "滞留",
                  "urgent": "緊急", "ocr_unacked": "OCR失敗"}
        summary += " / 前日比 " + "・".join(
            f"{labels[key]} {delta[key]:+d}" for key in labels if key in delta)
    bridge = snapshot_data.get("periodic_bridge") or {}
    s_cfg = settings(cfg) or {}
    compact = not private and s_cfg.get("compact_with_periodic", True) is True and bridge.get("enabled") is True
    if compact and bridge.get("total_listed"):
        labels = {"med_change": "🔄 処方変更", "adherence": "📋 服薬", "pharmacy": "💊 薬局",
                  "own": "🏠 自事業所", "admission": "🏥 入院", "discharge": "🚪 退院・転院",
                  "eol": "🕊 逝去・看取り", "unsummarized": "⏳ 要約待ち"}
        counts = bridge.get("counts") or {}
        summary += "\nまとめ配信: " + "・".join(
            f"{labels[key]} {counts[key]}" for key in labels if counts.get(key)) + "（詳細はまとめ配信）"
    containers = [
        {"type": "heading", "text": title},
        {"type": "text", "text": f"対象: {_scope_label(flt, name, scope_meta)} {patients}人・{span}"
                                 f"\n{summary}"}]

    line_projects = {}

    def text_container(lines, fold=False):
        texts, refs = [], []
        for line in lines:
            text, pids = line if isinstance(line, tuple) else (line, set())
            texts.append(text)
            refs.extend([pids] * len(text.split("\n")))
        line_projects[len(containers)] = refs
        containers.append({"type": "text", "fold": fold, "text": "\n".join(texts)})

    def section(head, lines, fold=False):
        if lines:
            text_container([f"■ {head}", *lines], fold)

    self_id = self_identity.self_sender_id(db)
    todo = []
    for label, pids in (("期限切れタスク", late), ("本日期限タスク", due)):
        if pids:
            rooms_ = sorted(dict.fromkeys(pids), key=lambda p: p in archived)
            todo.append((f"・{label} {len(pids)}件（{len(rooms_)}人）: "
                         + _ids(rooms_, room), set(rooms_[:MAX_LIST])))
    for mark, counts in by_class(stale_by):
        todo.append(f"・滞留アラート（{STALE_ALERT_D}日超・未確認）{mark}"
                    f"{sum(counts.values())}件: " + "・".join(
                        f"{_signal_ja(k)} {n}" for k, n in sorted(counts.items())))
    section("要対応", todo)
    notice_lines = _homecare_notice_lines(cfg, flt, actor)
    if notice_lines:
        section("台帳のお知らせ", notice_lines, fold=True)
    section(f"緊急度高 {len(urgent)}件", [
        (f"・{room(p)} {_posted_hhmm(db, m)}" + (
            " 🚨" + structured_view.urgency_qc_suffix(db, m)
            if u == "llm" else " 🚨"), {p})
        for p, m, u in urgent], fold=True)
    section(f"自分宛返信記録なし（直近{OWN_POST_DAYS}日）",
            _addressed_unanswered(db, until, ok, room, self_id, signals_on,
                                  archived, latest=latest), fold=True)

    visits = (snapshot_data.get("today_visits") or {}).get("items") or []
    if visits:
        lines = []
        for item in visits[:MAX_LIST]:
            pid = item["project_id"]
            counts = item.get("counts") or {}
            flags = []
            if counts.get("late"):
                flags.append(f"期限切れタスク {counts['late']}")
            if counts.get("due"):
                flags.append(f"本日期限タスク {counts['due']}")
            if counts.get("urgent"):
                flags.append(f"緊急度高 {counts['urgent']}")
            if item.get("absence_kind"):
                flags.append({"hospital": "入院中", "overnight": "外泊中", "short_stay": "短期入所中"}.get(
                    item["absence_kind"], "不在"))
            if not flags and counts.get("recent"):
                flags.append("新着あり")
            lines.append((f"・{item['visit_time']} {room(pid)}: " + "・".join(flags or ["要確認"]), {pid}))
        if len(visits) > MAX_LIST:
            lines.append(f"・…他{len(visits) - MAX_LIST}件")
        section(f"本日訪問・要確認（{len(visits)}人）", lines)

    per: dict = {}
    for r in rows:
        prof = per.setdefault(r["project_id"], {})
        key = plain_notice(r["profession"], 60) or "職種不明"
        prof[key] = prof.get(key, 0) + 1
    ranked = sorted(per.items(), key=lambda kv: (kv[0] in archived,
                                                 -sum(kv[1].values()), kv[0]))
    if not compact:
        section(f"新着（患者別 {len(per)}人）", [
            (f"・{room(pid)} {sum(p.values())}件（" + "・".join(
                f"{k} {n}" for k, n in sorted(p.items(), key=lambda x: -x[1]))
            + "）", {pid}) for pid, p in ranked], fold=True)

    section("確認待ちのアラート", [
        "・" + "・".join(f"{_signal_ja(k)} {n}" for k, n in sorted(counts.items())) + mark
        for mark, counts in by_class(by_type)])

    # The detector's own horizon, so the heading never claims days it did not check.
    ahead = signal_policy.resolved_thresholds(db)["expiry_ahead_days"]
    section(f"処方期限の記録（{ahead}日以内・期限後）", _rx_period_lines(
        latest if signals_on else {}, ok, room, archived, end.date(), ahead), fold=True)

    loop_lines = _loop_candidate_lines(db, ok, room, archived)
    section(f"採用を確認するLoop候補 {len(loop_lines)}件", loop_lines, fold=True)

    reacted, reaction_counts = _self_reaction_count(db, since, until, keep)
    # an observed zero is omitted; unfetched stamps are counted in 取得状況
    section(f"MCS 本人スタンプ: {reacted}投稿", [
        "・" + "・".join(f"{label} {count}" for label, count in
                        sorted(reaction_counts.items()))] if reaction_counts else [])
    if cfg.get("metadata_refresh_publish") is True:
        section(f"反応がない自分の投稿（直近{OWN_POST_DAYS}日）",
                _own_unreacted(db, until, ok, room, self_id), fold=True)

    import notify_levels
    try:
        due_review = [pid for pid, _deadline in notify_levels.review_due(db, until) if ok(pid)]
    except sqlite3.OperationalError:
        # pre-v13 snapshots carry no patient_notify_levels table — the section is simply absent
        due_review = []
    section(f"通知レベルの見直し {len(due_review)}件", [
        (f"・{room(pid)}", {pid}) for pid in due_review], fold=True)

    # 連携サマリー (#21): artifacts stored in the window that change an
    # earlier stored summary (a room's first fetch/backfill is not an
    # update) into a registered one; the comment never leaves the ledger
    summaries = []
    for r in db.execute(
            "SELECT project_id, content FROM artifacts a WHERE "
            "kind='karte_summary' AND created_at>=? AND created_at<? "
            "AND EXISTS (SELECT 1 FROM artifacts b WHERE "
            "b.kind='karte_summary' AND b.project_id=a.project_id "
            "AND b.artifact_id<a.artifact_id) "
            "ORDER BY artifact_id", (since, until)):
        try:
            c = json.loads(r["content"])
        except (ValueError, TypeError):
            continue
        if isinstance(c, dict) and c.get("empty") is not True \
                and ok(r["project_id"]):
            summaries.append(r["project_id"])
    # count rooms, not artifacts — one room refetched twice is one update
    updated = sorted(dict.fromkeys(summaries), key=lambda p: p in archived)
    section("連携サマリー更新", [(f"・{len(updated)}件: " + _ids(updated, room),
                              set(updated[:MAX_LIST]))]
            if updated else [])

    gaps = coverage_gaps(db)
    cov = []
    incomplete = [r for r in gaps["incomplete_rooms"] if ok(r[0])]
    if incomplete:
        cov.append((f"・取得未完了のルーム {len(incomplete)}件: " + _ids(
            incomplete, lambda r: f"{room(r[0])}（{notify_patient_summary.fetch_reason_ja(r[1])}）"),
            {r[0] for r in incomplete[:MAX_LIST]}))
    else:
        cov.append("・未完了として記録されたルーム: なし")
    scoped = "（全体）" if keep is not None else ""
    if gaps["jobs"]:
        cov.append(f"・処理待ち・失敗{scoped}: " + "・".join(
            f"{_JOB_JA.get(k, plain_notice(k, 60))} {n}" for k, n in gaps["jobs"].items()))
    if gaps["partial_bodies"]:
        cov.append(f"・本文未取得の投稿{scoped}: {gaps['partial_bodies']}件")
    if gaps["reply_gaps"]:
        cov.append(f"・返信の取得未完了スレッド{scoped}: {gaps['reply_gaps']}件")
    stamp_states = [get_message_metadata(db, r["message_id"])["reactions_status"]
                    for r in rows if r["project_id"] not in archived]
    if "not_fetched" in stamp_states or "invalid" in stamp_states:
        cov.append("・" + _stamp_gaps(stamp_states.count("not_fetched"),
                                      stamp_states.count("invalid")))
    ocr = (snapshot_data.get("health") or {}).get("ocr") or {}
    if ocr.get("unacknowledged_failed"):
        partial = "（上限到達・一部未確認）" if ocr.get("queue_status") == "partial" else ""
        cov.append(f"・未確認OCR失敗: {ocr['unacknowledged_failed']}件{partial}")
    elif ocr.get("state") == "unreadable":
        cov.append("・OCR失敗件数: 確認できず")
    held = db.execute("SELECT count(*) FROM notify_outbox WHERE "
                      "state='failed' AND next_try IS NULL").fetchone()[0]
    if held:
        cov.append(f"・送信保留の通知（全体）: {held}件")
    text_container(["■ 取得状況", *cov])
    footer = [window_note] if window_note else []
    if flt["mine"]:
        footer.append("※ 担当: 在宅台帳の受け持ち患者" if scope_meta.get("mine_authoritative")
                      else "※ 担当: 担当者欄が入力名と一致する未完了タスク")
    retained = {}
    model = fit_parts({"containers": containers,
                       "footer": [{"type": "text", "text": t} for t in footer]},
                      retained_lines=retained)
    if shown is not None:
        for i, refs in line_projects.items():
            for n in retained.get(i, []):
                shown.update(pid for pid in refs[n] if type(pid) is int)
    return model



def _loop_candidate_lines(db, ok, room, archived):
    """Adoption-eligible Loop candidates, using the same effective-state read as the inbox."""
    try:
        import followup_items
        from request_loops import effective_loop_states
        rows = db.execute(
            "SELECT artifact_id,project_id,message_id,content,meta,created_at FROM artifacts "
            "WHERE kind='loop_candidate' ORDER BY artifact_id DESC LIMIT 500").fetchall()
        candidates = effective_loop_states(db, rows, eligible_only=True)
        handled_loops = followup_items.external_handled_targets(db)[1]
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        return []
    lines = []
    for candidate in candidates:
        pid = candidate["project_id"]
        if ok(pid) and candidate["artifact_id"] not in handled_loops:
            lines.append((f"・{room(pid)} Loop候補", {pid}))
    lines.sort(key=lambda line: next(iter(line[1])) in archived)
    return lines


def _homecare_notice_lines(cfg, flt, actor):
    """「台帳のお知らせ」节 lines: per-rule counts only, no patient or medicine names (#686).

    ``None`` when the section must not appear at all (off, a narrowed scope, or no ledger file);
    a one-line "unreadable" section when the ledger cannot be read in time, so zero never looks like unreadable.
    """
    s = settings(cfg) or {}
    if s.get("homecare_notices") is not True:
        return None
    narrowed = flt["stations"] or flt["projects"] or flt["homecare"] or flt.get("staff")
    if narrowed:
        return None
    staff_id = None
    if flt["mine"]:
        details = _staff_details_for_actor(actor)
        if details is None:
            return None
        staff_id = details[0]

    def query(hc):
        import homecare_catalog
        import homecare_notices
        registry = homecare_catalog.registry(homecare_catalog.configured(cfg))
        today = datetime.now(JST).date().isoformat()
        return homecare_notices.counts(hc, registry, today, staff_id=staff_id)

    counted, state = notify_homecare.read_with_state(query)
    if state == "missing":
        return None  # an installation without the ledger shows nothing
    if state != "ok" or counted is None:
        return ["・台帳のお知らせ: 取得できませんでした"]
    if not counted:
        return None  # every rule at zero: no section at all
    weight = {"high": 0, "normal": 1}
    counted = sorted(counted, key=lambda row: (weight.get(row["priority"], 2), row["rule"]))
    return [f"・{row['label']} {row['count']}件" for row in counted]


def _rx_period_lines(latest, ok, room, archived, today, ahead) -> list:
    """Open period-expression signals per patient, by end date — the
    week's dispensing plan at a glance; never a verified prescription."""
    ends = followup_queue.rx_period_rows(latest, ok, archived, today, ahead)
    lines = [(f"・{end_d:%m/%d} {room(pid)}（"
              + (f"あと{(end_d - today).days}日" if end_d >= today else f"{(today - end_d).days}日経過")
              + "）", {pid}) for _, end_d, pid in ends[:MAX_LIST]]
    if len(ends) > MAX_LIST:
        lines.append(f"  他{len(ends) - MAX_LIST}件")
    if lines:
        lines.append("※ 期間表現の終了日。処方継続・切れは原記録確認")
    return lines


def _nonzero(parts) -> str:
    shown = "・".join(f"{k} {n}" for k, n in parts if n)
    return f"（{shown}）" if shown else ""


def _stamp_gaps(unfetched, invalid) -> str:
    return "・".join(t for t, n in ((f"スタンプ{ACQUISITION_STATES['not_fetched']} {unfetched}投稿", unfetched),
                                    (f"スタンプ記録不明 {invalid}投稿", invalid)) if n)


_JOB_JA = {"extract_claim": "抽出準備", "extract_qc": "抽出監査",
           "history_head": "履歴取得", "reconcile": "突合", "semantic": "意味解析"}


def _signal_ja(kind) -> str:
    return SIGNAL_TYPE_LABEL.get(kind, plain_notice(kind, 60))


def _posted_hhmm(db, mid) -> str:
    row = db.execute("SELECT posted_at FROM messages WHERE message_id=?", (mid,)).fetchone()
    posted = row["posted_at"] if row else None
    return (f"{posted[5:10]} {posted[11:16]}"
            if isinstance(posted, str) and len(posted) >= 16 else "")


def _daily_since(cfg, since, until):
    scope = (settings(cfg) or {}).get("scope", "all")
    flt = parse_scope(scope)
    if not isinstance(flt, str) and any(
            _scope_token(tok)[0] in ("days", "日数")
            for tok in scope.split()):
        return until - flt["days"] * DAY_S
    return since


def daily_parts(db, cfg, since: float, until: float, *, scope_state: dict | None = None,
                previous_metrics=None) -> dict:
    """The daily summary's display model (the card notice). Names only
    when ``include_names``; scope from ``daily_digest.scope``."""
    s = settings(cfg) or {}
    flt = parse_scope(s.get("scope", "all"))
    if isinstance(flt, str) or flt["mine"]:
        flt = parse_scope("")          # mine needs a clicker; validated in setup
    return build(db, cfg, _daily_since(cfg, since, until), until, flt,
                 names=s.get("include_names") is True, scope_state=scope_state,
                 previous_metrics=previous_metrics)


def _actor_refs_for_staff(staff_id):
    """Canonical actor strings that a home-care staff member may have written confirmations as."""
    refs = {f"homecare:{staff_id}"}
    hc, state = notify_homecare.open_readonly()
    if hc is not None:
        try:
            for row in hc.execute(
                    "SELECT kind,external_id FROM staff_identities WHERE staff_id=? AND ended_at IS NULL",
                    (staff_id,)):
                prefix = {"slack_user": "slack", "discord_user": "discord",
                          "lineworks_user": "lineworks"}.get(row["kind"])
                if prefix:
                    refs.add(f"{prefix}:{row['external_id']}")
        except notify_homecare.READ_ERRORS:
            pass
        finally:
            hc.close()
    return sorted(refs)


def _shift_since(db, staff_id, now):
    """``(since, readable)``: the newest attributable confirmation or office closing, at most MAX_DAYS back.

    Absent records use one day; an unreadable source also uses one day but reports ``readable=False``.
    """
    refs = _actor_refs_for_staff(staff_id)
    marks = ",".join("?" for _ in refs)
    latest = 0.0
    readable = True
    for sql, column in (
            ("SELECT max(at) FROM round_confirmations WHERE withdrawn_at IS NULL AND actor IN (" + marks + ")", None),
            ("SELECT max(at) FROM daily_closings WHERE actor IN (" + marks + ")", None),
            ("SELECT max(created_at) FROM notification_acknowledgements WHERE withdrawn_at IS NULL AND actor IN (" + marks + ")", None),
            ("SELECT max(updated_at) FROM notification_triage WHERE state='assigned' AND owner IN (" + marks + ")", None)):
        try:
            row = db.execute(sql, refs).fetchone()
        except sqlite3.OperationalError:
            readable = False
            continue
        if row and isinstance(row[0], (int, float)) and 0 < row[0] < now:
            latest = max(latest, row[0])
    if not readable:
        return now - DAY_S, False
    return (max(latest, now - MAX_DAYS * DAY_S) if latest else now - DAY_S), True


def view(db, cfg, scope_text, *, name=None, allowed=None, now=None,
         names: bool = True, actor=None) -> dict:
    """The clicker-only 📊 view: the scope's window ending now, patient
    names shown unless ``names`` is False (an entry whose answer is not
    proven private), caller scope enforced."""
    flt = parse_scope(scope_text)
    if isinstance(flt, str):
        return {"error": flt}
    staff = _staff_details_for_actor(actor) if flt["mine"] else None
    effective_name = " ".join(str(name or "").split()) or (staff[1] if staff else "")
    if flt["mine"] and not effective_name:
        return {"error": "担当絞込みには名前が必要。"}
    now = time.time() if now is None else now
    shown: set = set()
    since, window_note = now - flt["days"] * DAY_S, None
    if flt.get("staff"):
        since, readable = _shift_since(db, flt["staff"], now)
        if not readable:
            window_note = "※ 前回の確認時刻を読み取れなかったため、直近24時間を表示"
    parts = build(db, cfg, since, now, flt, names=names, name=effective_name, allowed=allowed,
                  private=True, shown=shown, actor=actor, window_note=window_note)
    return {"parts": parts, "project_ids": sorted(shown)}


def maybe_enqueue(ledger, cfg, now=None) -> int:
    """Queue today's digest once, at or after hour_jst. The window
    starts where the previous digest ended (24h back the first time)."""
    import notify_scope
    s = settings(cfg)
    import notify_sender
    cards_on = notify_scope.interactive_enabled(cfg or {}) \
        and notify_scope.delivery_scope(cfg or {}) is not None
    if s is None or not (cards_on or notify_sender.target(cfg or {}, "daily_digest") is not None):
        return 0
    now = time.time() if now is None else now
    local = datetime.fromtimestamp(now, JST)
    if local.hour < s["hour_jst"]:
        return 0
    day = local.date().isoformat()
    db = ledger.db

    def last_digest():
        prev = db.execute(
            "SELECT event_id, payload FROM notify_outbox WHERE kind=? "
            "ORDER BY event_id DESC LIMIT 1", (KIND,)).fetchone()
        try:
            last = json.loads(prev["payload"]) if prev else {}
        except (ValueError, TypeError):
            last = {}
        return (prev["event_id"] if prev else None,
                last if isinstance(last, dict) else {})

    seen, last = last_digest()
    if last.get("date") == day:
        return 0
    since = last.get("until")
    if type(since) not in (int, float) or not 0 < since < now:
        since = now - 86400
    since = _daily_since(cfg, since, now)
    # the read-heavy body is built outside the write lock; the insert
    # re-checks that no other writer queued a digest meanwhile
    scope_state = {}
    parts = daily_parts(db, cfg, since, now, scope_state=scope_state,
                          previous_metrics=last.get("metrics"))
    if scope_state.get("homecare_state") in ("missing", "unreadable"):
        return 0
    snap = scope_state.get("morning_snapshot") or {}
    metrics = snap.get("metrics") if isinstance(snap.get("metrics"), dict) else {}
    brief_suppressed = False
    try:
        import notify_periodic_summary
        import summary_schedule
        periodic = summary_schedule.settings(cfg)
        brief_suppressed = bool(
            periodic and periodic.get("morning_brief") is True
            and periodic.get("morning_brief_suppress_digest") is True
            and notify_periodic_summary.morning_brief_committed(db, day))
    except Exception:
        brief_suppressed = False
    quiet_suppressed = s["skip_when_quiet"] and snap.get("quiet_morning") is True
    periodic_block = (cfg or {}).get("periodic_summary")
    periodic_expected = isinstance(periodic_block, dict) and periodic_block.get("enabled") is True
    if (quiet_suppressed and periodic_expected and snap.get("new_posts_24h")
            and not brief_suppressed):
        # With the brief enabled, ordinary new posts do not count against a quiet
        # morning because the brief carries them. If that brief is not committed,
        # they are not carried anywhere yet, so the digest must fall back instead
        # of treating the morning as quiet.
        quiet_suppressed = False
    suppress = brief_suppressed or quiet_suppressed
    with db:
        db.execute("BEGIN IMMEDIATE")
        if last_digest()[0] != seen:
            return 0
        # both forms frozen: parts for the card notice, text for the
        # text route and the card kill switch
        payload = {"text": parts_text(fit_parts(parts, NOTICE_BUDGET), "plain"),
                   "parts": parts, "date": day, "since": since, "until": now,
                   "metrics": metrics}
        event_id = ledger.outbox_add_tx(KIND, None, payload,
            # a card notice only while cards are on — off, the text route
            # never waits on (or rolls back into) the card pipeline
            route="interactive" if cards_on else "text")
        if suppress:
            db.execute("UPDATE notify_outbox SET state='suppressed',next_try=NULL,updated_at=? "
                       "WHERE event_id=?", (now, event_id))
    return 0 if suppress else 1


def main(argv=None) -> int:
    """CLI: print the summary for a scope (plain text, no names unless
    --names) — ``notify_digest.py --print [--names] [scope ...]``."""
    import argparse
    from pathlib import Path

    from mcs_util import DB, load_config
    ap = argparse.ArgumentParser(description="MCS summary (#31)")
    ap.add_argument("--print", action="store_true", required=True)
    ap.add_argument("--names", action="store_true")
    ap.add_argument("--name", help="担当照合に使う名前（mine）")
    ap.add_argument("scope", nargs="*")
    args = ap.parse_args(argv)
    flt = parse_scope(" ".join(args.scope))
    if isinstance(flt, str):
        print(flt, file=sys.stderr)
        return 2
    # read-only: the CLI never writes or migrates the ledger
    db = sqlite3.connect(Path(DB).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        answer = view(db, load_config(), " ".join(args.scope),
                      names=args.names, name=args.name)
    finally:
        db.close()
    if "error" in answer:
        print(answer["error"], file=sys.stderr)
        return 2
    print(parts_text(answer["parts"], "plain"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

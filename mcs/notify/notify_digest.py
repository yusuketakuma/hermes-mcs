"""MCS summary (#31) — the daily digest card and its on-demand view.

One display model (``parts``: heading + text sections + footer) feeds the
once-per-JST-day relayed notice and the clicker-only 📊 view on every
transport; ``notify_render.parts_text``/``fit_parts`` absorb each chat's
format and size limits. Counts, ids and (opt-in / private view only)
patient names — never bodies or summaries. Recorded fetch gaps are
always shown. A scope narrows the patients: ``all`` / ``mine`` (open
tasks assigned to the clicker, as recorded) / ``station:<name>`` /
``project:<id,...>`` / ``days:<1-7>``. Off unless
``daily_digest.enabled``; the ``notify_outbox`` row is the durable
once-per-day marker (``payload.date``).
"""
from __future__ import annotations

import json
import os
import sys
import time
import unicodedata
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _mcs_path  # noqa: F401,E402  CLI entry: registers every subdir
from local_chat_vocabulary import ACQUISITION_STATES  # noqa: E402

import signal_store  # noqa: E402
import self_identity
import signal_policy  # noqa: E402
import structured_view  # noqa: E402
from mcs_queries import JST, coverage_gaps  # noqa: E402
from message_observations import get_message_metadata  # noqa: E402
from message_metadata import mentions_self  # noqa: E402
from stamp_format import others_reaction_count  # noqa: E402
from stamp_contract import reaction_label, STAMP_EMOJI  # noqa: E402
from notify_render import fit_parts, parts_text  # noqa: E402
from notify_signal_text import SIGNAL_TYPE_LABEL  # noqa: E402
from notify_card_identity import plain_notice, project_display_name  # noqa: E402
from notify_task_views import assignee_matches  # noqa: E402
import clinical_urgency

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
SCOPE_HELP = "全体 / 担当 / 施設:名前 / 患者:ID,ID / 日数:1-7（空白区切りで組合せ）"


def settings(cfg) -> dict | None:
    """Digest settings from config, or None when the digest is off."""
    d = (cfg or {}).get("daily_digest")
    if not isinstance(d, dict) or d.get("enabled") is not True:
        return None
    hour = d.get("hour_jst", 8)
    scope = d.get("scope", "all")
    return {"hour_jst": hour if type(hour) is int and 0 <= hour <= 23 else 8,
            "include_names": d.get("include_names") is True,
            "scope": scope if isinstance(scope, str) else "all"}


_FULLWIDTH_NUM = str.maketrans("０１２３４５６７８９，", "0123456789,")


def _scope_token(tok):
    cut = min((i for i in (tok.find(":"), tok.find("：")) if i >= 0), default=len(tok))
    # Normalize the key only; station names after the first colon stay as typed.
    return unicodedata.normalize("NFKC", tok[:cut]).lower(), tok[cut + 1:]


def parse_scope(text) -> dict | str:
    """``all mine station:X project:1,2 days:3`` -> filter dict, or a JA
    error string. Kinds combine with AND; repeated station/project OR."""
    out = {"mine": False, "stations": [], "projects": [], "days": 1}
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
        elif key in ("project", "患者") and val:
            try:
                ids = [int(v) for v in num.split(",")
                       if v.isascii() and v.isdigit()]
            except ValueError:
                return f"患者の指定が不正です（患者IDは数字で指定してください）: {tok[:40]}"
            if not ids or len(ids) != len(num.split(",")):
                return f"患者の指定が不正です（患者IDは数字で指定してください）: {tok[:40]}"
            out["projects"] += ids
        elif key in ("days", "日数") and num.isascii() and num.isdigit():
            try:
                days = int(num)
            except ValueError:
                days = 0
            if not 1 <= days <= MAX_DAYS:
                return f"絞込みを解釈できません: {tok[:40]}（{SCOPE_HELP}）"
            out["days"] = days
        else:
            return f"絞込みを解釈できません: {tok[:40]}（{SCOPE_HELP}）"
    return out


def _scope_label(flt, name) -> str:
    parts = []
    if flt["mine"]:
        parts.append(f"担当（記録上: {plain_notice(name, 30) or '不明'}）")
    if flt["stations"]:
        parts.append("施設 " + "・".join(plain_notice(s, 30)
                                         for s in flt["stations"]))
    if flt["projects"]:
        parts.append("患者ID " + ",".join(map(str, flt["projects"][:5]))
                     + ("…" if len(flt["projects"]) > 5 else ""))
    return " / ".join(parts) or "全患者"


def scope_projects(db, flt, name=None, allowed=None) -> set | None:
    """Live project ids the filter keeps (None = unrestricted). ``allowed``
    is the caller's project scope and always applies."""
    keep = None if allowed is None else set(allowed)

    def narrow(ids):
        nonlocal keep
        keep = set(ids) if keep is None else keep & set(ids)

    if flt["mine"]:
        narrow(r["project_id"] for r in db.execute(
            "SELECT project_id, assignee FROM requests "
            "WHERE status IN ('open','in_progress')")
            if assignee_matches(r["assignee"], name))
    if flt["stations"]:
        narrow(r["project_id"] for r in db.execute(
            "SELECT project_id, station_name FROM patients")
            if any(s in (r["station_name"] or "") for s in flt["stations"]))
    if flt["projects"]:
        narrow(flt["projects"])
    return keep


def _ids(pairs, fmt) -> str:
    shown = ", ".join(fmt(p) for p in pairs[:MAX_LIST])
    return shown + (f" 他{len(pairs) - MAX_LIST}件" if len(pairs) > MAX_LIST
                    else "")


def _self_reaction_count(db, since, until, keep=None) -> tuple:
    """観測窓に入るcaptureの現在の本人反応を投稿単位で数える。"""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                      "AND name='message_metadata'").fetchone():
        return 0, {}
    rows = db.execute(
        "SELECT x.message_id,m.project_id FROM message_metadata x "
        "JOIN messages m ON m.message_id=x.message_id "
        "JOIN patients p ON p.project_id=m.project_id "
        "WHERE x.source='capture' AND json_valid(x.content) "
        "AND json_extract(x.content,'$.reactions.observed_at')>=? "
        "AND json_extract(x.content,'$.reactions.observed_at')<? "
        "AND COALESCE(p.is_archived,0)=0 AND COALESCE(m.body_state,'')!='deleted'",
        (since, until))
    posts, counts = 0, {}
    for row in rows:
        if keep is not None and row["project_id"] not in keep:
            continue
        meta = get_message_metadata(db, row[0])
        labels = {STAMP_EMOJI.get(r["type"], "❔") + reaction_label(r["type"])
                  for r in meta["reactions"] or [] if r["self_reacted"]}
        if not labels:
            continue
        posts += 1
        for label in labels:
            counts[label] = counts.get(label, 0) + 1
    return posts, counts


OWN_POST_DAYS = 7

def _ago(seconds) -> str:
    return (f"{int(seconds // DAY_S)}日経過" if seconds >= DAY_S
            else f"{int(seconds // 3600)}時間経過" if seconds >= 3600
            else "1時間未満")


def _observed(meta) -> str:
    return (f"観測 {datetime.fromtimestamp(meta['reactions_observed_at'], JST):%m-%d %H:%M}"
            if meta["reactions"] is not None else
            "スタンプ記録を読み取れません" if meta["reactions_status"] == "invalid"
            else "スタンプ" + ACQUISITION_STATES["not_fetched"])


def _listed(rows) -> list:
    return rows[:MAX_LIST] + ([f"・…他{len(rows) - MAX_LIST}件"]
                              if len(rows) > MAX_LIST else [])


def _recent_posts(db, until, ok, where, params=()) -> list:
    """直近OWN_POST_DAYS日（投稿時刻）の未削除・非アーカイブ投稿。"""
    return [r for r in db.execute(
        "SELECT m.message_id,m.project_id,m.parent_id,m.sender_id,m.posted_at_ts "
        "FROM messages m JOIN patients p ON p.project_id=m.project_id "
        "WHERE m.posted_at_ts>=? AND m.posted_at_ts<? "
        "AND COALESCE(p.is_archived,0)=0 AND COALESCE(m.body_state,'')!='deleted' "
        + where + " ORDER BY m.posted_at_ts,m.message_id",
        (until - OWN_POST_DAYS * DAY_S, until, *params)) if ok(r["project_id"])]


def _own_unreacted(db, until, ok, room, self_id) -> list:
    """本人のroot投稿で他者の反応が観測されていないもの。未取得・不正は別に数える。"""
    if self_id is None:
        return ["本人の送信者IDが不明のため判定していません。"]
    rows, unfetched, invalid = [], 0, 0
    for r in _recent_posts(db, until, ok, "AND m.parent_id IS NULL"):
        if self_identity.normalize_sender_id(r["sender_id"]) != self_id:
            continue
        meta = get_message_metadata(db, r["message_id"])
        others = others_reaction_count(meta)
        if others is None:
            invalid += meta["reactions_status"] == "invalid"
            unfetched += meta["reactions_status"] != "invalid"
        elif others == 0:
            rows.append((f"・{room(r['project_id'])} "
                         f"{_ago(until - r['posted_at_ts'])}・{_observed(meta)}",
                         {r["project_id"]}))
    head = [f"反応なし {len(rows)}投稿"]
    if unfetched or invalid:
        head.append(_stamp_gaps(unfetched, invalid))
    return head + _listed(rows)


def _response_state(db, r, self_id, as_of) -> tuple:
    """(本人の後続返信あり, 本人スタンプ表示) — 同スレッド・投稿後のみ数える。"""
    meta = get_message_metadata(db, r["message_id"], as_of=as_of)
    observed = meta["response_observation"]
    replied = observed["reply"]["state"] == "observed"
    stamp_state = observed["self_reaction"]["state"]
    mine = (bool(observed["self_reaction"]["types"])
            if stamp_state == "observed" else None)
    stamp = ("本人スタンプ" + ("記録を読み取れません" if meta["reactions_status"] == "invalid"
                              else "再" + ACQUISITION_STATES["fetch_failed"] if stamp_state == "failed"
                              else ACQUISITION_STATES["not_fetched"]) if mine is None
             else "本人スタンプあり" if mine else "本人スタンプ観測なし")
    reply = ("あり" if replied else "判定不可（本人ID・時刻不明）"
             if observed["reply"]["state"] == "unknown" or self_id is None else "観測なし")
    return replied, mine, f"自分の返信{reply}・{stamp}"


_UNREAD = object()      # an omitted latest-signal read; {} is a real (empty) read


def _addressed_unanswered(db, until, ok, room, self_id, signals_on,
                          archived=frozenset(), *, latest=_UNREAD) -> list:
    """自分宛で応答未観測: 既存シグナルと、本人userメンション後の返信・本人反応なし。
    アーカイブ済み患者の行はアクティブ患者の後に並べる。"""
    rows, signal_mids = [], set()
    if signals_on:
        if latest is _UNREAD:
            latest = signal_store.latest_signal_states(db)
        for c in latest.values():
            mids = ((c.get("evidence") or {}).get("message_ids") or []) if c else []
            if not (c and c["state"] == "open" and ok(c["project_id"])
                    and c["type"] == "pharmacist_request_unanswered" and mids):
                continue
            msg = db.execute("SELECT message_id,project_id,parent_id,posted_at_ts "
                             "FROM messages WHERE message_id=? AND project_id=?",
                             (mids[0], c["project_id"])).fetchone()
            # the detector looks back 30 days; this section is 直近N日, so a
            # source post outside (or missing) is not listed here
            if not (msg and type(msg["posted_at_ts"]) in (int, float)
                    and until - OWN_POST_DAYS * DAY_S <= msg["posted_at_ts"] < until):
                continue
            signal_mids.add(msg["message_id"])
            state = (_response_state(db, msg, self_id, until)[2]
                     if self_id else "本人ID不明")
            rows.append((c["project_id"], f"・{room(c['project_id'])} "
                         f"薬剤師宛の依頼に返信の記録なし・{state}"))
    unknown, station = 0, 0
    if self_id is not None:
        for r in _recent_posts(db, until, ok, ""):
            if self_identity.normalize_sender_id(r["sender_id"]) == self_id:
                continue
            meta = get_message_metadata(db, r["message_id"])
            hit = mentions_self(meta, self_id)
            if hit is None:
                unknown += 1
                continue
            station += any(m["type"] == "station" for m in meta["mentions"])
            if not hit or r["message_id"] in signal_mids:
                continue          # a signal row already lists this post
            replied, mine, state = _response_state(db, r, self_id, until)
            if not replied and not mine:
                rows.append((r["project_id"], f"・{room(r['project_id'])} "
                             f"自分宛・{_ago(until - r['posted_at_ts'])}・{state}"))
    # stable: each class keeps its signal-then-mention order before MAX_LIST
    rows = [(t, {pid}) for pid, t in sorted(rows, key=lambda r: r[0] in archived)]
    notes = [] if self_id is not None else [
        "本人の送信者IDが不明のためメンションは判定していません。"]
    if station:
        notes.append(f"施設宛: {station}投稿")
    if unknown:
        notes.append(f"宛先不明: {unknown}投稿")
    # 観測済みの0件だけ省略する。未取得・本人ID不明（判定外の投稿あり）は残す
    if not rows and not station and not unknown and not (
            self_id is None and _recent_posts(db, until, ok, "")):
        return []
    # 本人ID不明の件数はシグナル行だけ — 見出しで判定外を明示する
    undetermined = "（メンション未判定）" if self_id is None else ""
    return [f"{len(rows)}件{undetermined}",
            *notes, *_listed(rows)]


def _stale_open_unacked(db, now: float, *, latest=_UNREAD) -> list:
    """[(key, latest content)] — open alert keys first detected more
    than STALE_ALERT_D days ago whose key no live card acknowledgement
    has ever covered. The open-since clock starts at the key's first
    signal_v1 row: a resolve+reopen keeps the original timestamp, which
    reads as 'this condition persists' rather than 'new alert'."""
    if latest is _UNREAD:
        latest = signal_store.latest_signal_states(db)
    open_by_key = {k: c for k, c in latest.items()
                   if c and c["state"] == "open"}
    if not open_by_key:
        return []
    stale = set()
    for k, first_open in db.execute(
            "SELECT json_extract(meta,'$.key'), MIN(created_at) "
            "FROM artifacts WHERE kind='signal_v1' AND json_valid(meta) "
            "GROUP BY json_extract(meta,'$.key')"):
        if k in open_by_key and type(first_open) in (int, float) \
                and now - first_open >= STALE_ALERT_D * DAY_S:
            stale.add(k)
    acked = set()
    for (shown,) in db.execute(
            "SELECT m.shown FROM notification_acknowledgements a "
            "JOIN notification_view_manifests m "
            "ON m.manifest_id=a.manifest_id "
            "WHERE a.withdrawn_at IS NULL"):
        try:
            shown_keys = json.loads(shown or "[]")
        except (ValueError, TypeError, RecursionError):
            continue
        if isinstance(shown_keys, list):
            acked.update(k for k in shown_keys if isinstance(k, str))
    return [(k, open_by_key[k]) for k in stale - acked]


def build(db, cfg, since: float, until: float, flt=None, *,
          names: bool = False, name: str | None = None,
          allowed=None, private: bool = False, shown: set | None = None) -> dict:
    """The summary display model for [since, until). ``flt`` is a
    parse_scope dict (None = all); ``names`` shows patient names next to
    project ids; ``allowed`` is the caller's project scope; ``shown``
    collects the projects whose source rows survive into the final model, for
    the access record (rows cut by the list or size limits are not shown)."""
    import notify_task_views
    import notify_patient_summary
    flt = flt or parse_scope("")
    keep = scope_projects(db, flt, name, allowed)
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
    rows = [r for r in db.execute(
        """SELECT m.message_id, m.project_id, m.profession, m.posted_at_ts
           FROM messages m JOIN patients p ON p.project_id=m.project_id
           WHERE m.first_seen>=? AND m.first_seen<?
             AND COALESCE(m.body_state,'')!='deleted'
           ORDER BY COALESCE(p.is_archived,0), m.first_seen, m.message_id""",
        (since, until))
        # history imports land with first_seen now but an old post time
        if ok(r["project_id"])
        # an unknown post time cannot be proven old (Ledger._filter_notify_age)
        and (floor is None or not r["posted_at_ts"] or r["posted_at_ts"] >= floor)]
    urgent = [(r["project_id"], r["message_id"], u) for r in rows
              if (u := clinical_urgency.message_urgency(db, r["message_id"]))]

    today = end.date().isoformat()
    tasks = [t for t in db.execute(
        "SELECT project_id, assignee, due_date FROM requests "
        "WHERE status IN ('open','in_progress') ORDER BY request_id")
        if ok(t["project_id"])
        # mine: the reader's own tasks, as the footer says — not the room's
        and (not flt["mine"] or assignee_matches(t["assignee"], name))]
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
        for c in latest.values():
            if c and c["state"] == "open" and ok(c["project_id"]) \
                    and c["type"] not in EXCLUDED_SIGNALS:
                part = by_type[c["project_id"] in archived]
                part[c["type"]] = part.get(c["type"], 0) + 1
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
    containers = [
        {"type": "heading", "text": title},
        {"type": "text", "text": f"対象: {_scope_label(flt, name)} {patients}人・{span}"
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
    section(f"緊急度高 {len(urgent)}件", [
        (f"・{room(p)} {_posted_hhmm(db, m)}" + (
            " 🚨" + structured_view.urgency_qc_suffix(db, m)
            if u == "llm" else " 🚨"), {p})
        for p, m, u in urgent], fold=True)
    section(f"自分宛で返信の記録なし（直近{OWN_POST_DAYS}日）",
            _addressed_unanswered(db, until, ok, room, self_id, signals_on,
                                  archived, latest=latest), fold=True)

    per: dict = {}
    for r in rows:
        prof = per.setdefault(r["project_id"], {})
        key = plain_notice(r["profession"], 60) or "職種不明"
        prof[key] = prof.get(key, 0) + 1
    ranked = sorted(per.items(), key=lambda kv: (kv[0] in archived,
                                                 -sum(kv[1].values()), kv[0]))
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

    reacted, reaction_counts = _self_reaction_count(db, since, until, keep)
    # an observed zero is omitted; unfetched stamps are counted in 取得状況
    section(f"MCS 本人スタンプ: {reacted}投稿", [
        "・" + "・".join(f"{label} {count}" for label, count in
                        sorted(reaction_counts.items()))] if reaction_counts else [])
    if cfg.get("metadata_refresh_publish") is True:
        section(f"反応がない自分の投稿（直近{OWN_POST_DAYS}日）",
                _own_unreacted(db, until, ok, room, self_id), fold=True)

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
    held = db.execute("SELECT count(*) FROM notify_outbox WHERE "
                      "state='failed' AND next_try IS NULL").fetchone()[0]
    if held:
        cov.append(f"・送信保留の通知（全体）: {held}件")
    text_container(["■ 取得状況", *cov])
    footer = []
    if flt["mine"]:
        footer.append("※ 担当: 担当者欄が表示名と一致する未完了タスク")
    retained = {}
    model = fit_parts({"containers": containers,
                       "footer": [{"type": "text", "text": t} for t in footer]},
                      retained_lines=retained)
    if shown is not None:
        for i, refs in line_projects.items():
            for n in retained.get(i, []):
                shown.update(pid for pid in refs[n] if type(pid) is int)
    return model



def _rx_period_lines(latest, ok, room, archived, today, ahead) -> list:
    """Open period-expression signals per patient, by end date — the
    week's dispensing plan at a glance; never a verified prescription."""
    ends = []
    for c in latest.values():
        if not c or c["state"] != "open" or c["type"] not in ("rx_period_expiry", "rx_period_lapsed") \
                or not ok(c["project_id"]):
            continue
        try:
            end_d = datetime.strptime(str((c.get("evidence") or {}).get("end")), "%Y-%m-%d").date()
        except ValueError:
            continue
        if (end_d - today).days <= ahead:
            ends.append((c["project_id"] in archived, end_d, c["project_id"]))
    ends = sorted(set(ends))
    lines = [(f"・{end_d:%m/%d} {room(pid)}（"
              + (f"あと{(end_d - today).days}日" if end_d >= today else f"{(today - end_d).days}日経過")
              + "）", {pid}) for _, end_d, pid in ends[:MAX_LIST]]
    if len(ends) > MAX_LIST:
        lines.append(f"  他{len(ends) - MAX_LIST}件")
    if lines:
        lines.append("※ 抽出した期間表現の終了日です。処方の継続・切れは原記録で確認してください")
    return lines


def _nonzero(parts) -> str:
    shown = "・".join(f"{k} {n}" for k, n in parts if n)
    return f"（{shown}）" if shown else ""


def _stamp_gaps(unfetched, invalid) -> str:
    return "・".join(t for t, n in ((f"スタンプ{ACQUISITION_STATES['not_fetched']} {unfetched}投稿", unfetched),
                                    (f"スタンプ記録を読み取れない {invalid}投稿", invalid)) if n)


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


def daily_parts(db, cfg, since: float, until: float) -> dict:
    """The daily summary's display model (the card notice). Names only
    when ``include_names``; scope from ``daily_digest.scope``."""
    s = settings(cfg) or {}
    flt = parse_scope(s.get("scope", "all"))
    if isinstance(flt, str) or flt["mine"]:
        flt = parse_scope("")          # mine needs a clicker; validated in setup
    return build(db, cfg, _daily_since(cfg, since, until), until, flt,
                 names=s.get("include_names") is True)


def view(db, cfg, scope_text, *, name=None, allowed=None, now=None,
         names: bool = True) -> dict:
    """The clicker-only 📊 view: the scope's window ending now, patient
    names shown unless ``names`` is False (an entry whose answer is not
    proven private), caller scope enforced."""
    flt = parse_scope(scope_text)
    if isinstance(flt, str):
        return {"error": flt}
    if flt["mine"] and not " ".join(str(name or "").split()):
        return {"error": "担当で絞るには名前が必要です。名前欄に入力してください。"}
    now = time.time() if now is None else now
    shown: set = set()
    parts = build(db, cfg, now - flt["days"] * DAY_S, now, flt, names=names,
                  name=name, allowed=allowed, private=True, shown=shown)
    return {"parts": parts, "project_ids": sorted(shown)}


def maybe_enqueue(ledger, cfg, now=None) -> int:
    """Queue today's digest once, at or after hour_jst. The window
    starts where the previous digest ended (24h back the first time)."""
    import notify_scope
    s = settings(cfg)
    target = (cfg or {}).get("notify_target")
    cards_on = notify_scope.interactive_enabled(cfg or {}) \
        and notify_scope.delivery_scope(cfg or {}) is not None
    if s is None or not (cards_on or (isinstance(target, str)
                                      and target.strip())):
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
    parts = daily_parts(db, cfg, since, now)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if last_digest()[0] != seen:
            return 0
        # both forms frozen: parts for the card notice, text for the
        # text route and the card kill switch
        ledger.outbox_add_tx(KIND, None, {
            "text": parts_text(fit_parts(parts, NOTICE_BUDGET), "plain"),
            "parts": parts, "date": day, "since": since, "until": now},
            # a card notice only while cards are on — off, the text route
            # never waits on (or rolls back into) the card pipeline
            route="interactive" if cards_on else "text")
    return 1


def main(argv=None) -> int:
    """CLI: print the summary for a scope (plain text, no names unless
    --names) — ``notify_digest.py --print [--names] [scope ...]``."""
    import argparse
    import sqlite3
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

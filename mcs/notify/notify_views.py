"""Interactive notification cards — clicker-scoped ephemeral views.

The live answers of the 🧾 summary and the 📋 / 🗂 / 🔎 list buttons:
read-only over the ledger, recomputed on every click and never
persisted (notify_actions drops them from stored receipts). Shared
display helpers (patient names, times, one-line text, member labels)
come from notify_render.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime

import structured_view
from clinical_display import vital_line
import drug_map
from drug_map import candidate_note
from rollup import current_cached_refs
from mcs_queries import karte_summary_block, karte_summary_bound
from patient_context import DETAIL_LABELS, LABELS, context_items, extract_context, pharmacy_state_items
import patient_context_status
from mcs_contract import project_url
from mcs_queries import JST, incomplete_reply_roots
from mcs_util import fold_map, search_fold
from stamp_format import stamp_counts
import notify_render
from notify_render import (
    render_source_generation, posted_time_label, inline_text, mmdd, patient_label, project_display_name,
    room_url, source_fingerprint,
    actor_label, card_reaction_lines,
    card_reactions, today_jst)

def patient_summary_text(db, project_id, *, cfg=None, now=None) -> tuple:
    """🧾 answer: current meds (with the dated period), latest vitals,
    next planned item from the stored patient_rollup, plus the open
    tasks from the requests ledger. Missing material is said plainly —
    the text never implies completeness. ``now`` dates the overdue marks
    (a snapshot passes its own time; live cards use the clock)."""
    name = project_display_name(db, project_id) or f"project {project_id}"
    title = f"{name} — 患者の記録まとめ"
    lines = [_coverage_line(db, project_id)]
    from extraction_progress import summary_lines
    lines.extend(summary_lines(db, project_id, cfg=cfg))
    lines.extend(_open_task_lines(db, project_id, now))
    row = db.execute(
        "SELECT content,meta FROM artifacts WHERE kind='patient_rollup' "
        "AND project_id=? AND json_valid(content) "
        "ORDER BY artifact_id DESC LIMIT 1", (project_id,)).fetchone()
    try:
        roll = json.loads(row["content"]) if row else None
    except (ValueError, TypeError, RecursionError):
        roll = None
    if not isinstance(roll, dict):
        lines.append("■ 薬・バイタル・予定: 集約資料なし（未抽出・未集約）")
        roll = {}
    else:
        roll = current_cached_refs(db, project_id, roll, row["meta"], cfg=cfg)
        if roll.get("rollup_freshness") == "unknown":
            lines.append("■ 薬・バイタル・予定: 集約の現行性を確認できません")
        else:
            period = roll.get("med_period_candidate")
            meds = [m for m in roll.get("medications") or []
                    if isinstance(m, dict) and m.get("name")]
            clinical = roll.get("clinical_state")
            dependencies = clinical.get("dependencies", {}) if isinstance(clinical, dict) else {}
            if not isinstance(dependencies, dict):
                dependencies = {"complete": False}
            source_gap = dependencies.get("complete") is False
            lines.append("■ 薬（現在の状態は未確定）" if source_gap else "■ 薬")
            if source_gap:
                gaps = dependencies.get("gaps")
                lines.append(f"変更前の根拠が未確認: {gaps}件" if type(gaps) is int and gaps > 0
                             else "変更前の根拠を確認できません")
            if isinstance(period, dict) and period.get("start"):
                lines.append(f"処方期間の候補: {period.get('start')}"
                             f"〜{period.get('end') or '?'}")
            lines.extend("・" + " ".join(str(m[k]) for k in
                                         ("name", "dose", "freq", "route")
                                         if m.get(k))
                         + (f"（最終言及 {m['last']}）" if m.get("last") else "")
                         + (" — " + note if (note := candidate_note(m.get("ref"))) else "")
                         for m in meds[:15])
            if len(meds) > 15:
                lines.append(f"  他{len(meds) - 15}剤（原記録で確認）")
            if not meds:
                lines.append("・現在使用中の薬剤: 未確認")
            for key, label in (("planned_medications", "予定"), ("unverified_medications", "確認待ち")):
                candidates = [m for m in roll.get(key) or [] if isinstance(m, dict) and m.get("name")]
                if candidates:
                    lines.append(f"・{label}: " + " / ".join(" ".join(str(m[k]) for k in
                        ("name", "dose", "freq", "route") if m.get(k)) for m in candidates[:5])
                        + (f" 他{len(candidates) - 5}剤" if len(candidates) > 5 else ""))
            vit = roll.get("latest_vitals")
            vline = (vital_line({"vitals": vit}, {})
                     if isinstance(vit, dict) else None)
            lines.append("■ " + (f"{vline}（{vit.get('at')}）" if vline
                                 else "バイタル: 未確認"))
            if isinstance(roll.get("next_planned"), str) and roll["next_planned"]:
                lines.append(f"■ 次回予定: {roll['next_planned']}")
            lines.extend(_request_reply_lines(db, project_id, roll))
    # one current-summary read on this connection serves both sections
    reading, summary = _karte_summary_reading(db, project_id)
    lines.extend(_patient_context_lines(db, project_id, roll, summary))
    lines.extend(_pharmacy_state_lines(db, project_id, roll, cfg=cfg))
    lines.extend(_registered_clinical_lines(db, project_id))
    # the 連携サマリー line always reads the newest artifact: the rollup
    # holds a copy frozen at its last rebuild, which a newer fetch
    # (updated or emptied summary) supersedes
    lines.append("■ " + (KARTE_SUMMARY_UNKNOWN_LINE if reading == "unknown" else _karte_summary_line(summary)))
    return title, "\n".join(lines)


def _open_task_lines(db, project_id, now=None) -> list[str]:
    """■ 未完了タスク — what needs action comes first in the summary;
    an overdue due date is marked."""
    tasks = db.execute(
        "SELECT request_id,title,assignee,due_date,COUNT(*) OVER () AS total FROM requests "
        "WHERE project_id=? AND status IN ('open','in_progress') "
        "ORDER BY due_date IS NULL, due_date, request_id LIMIT 10",
        (project_id,)).fetchall()
    today = today_jst(now)
    lines = ["■ 未完了タスク" + ("" if tasks else ": なし")]
    lines.extend(f"・#{t['request_id']} {inline_text(t['title'], 60)}"
                 + (f" — 担当 {inline_text(t['assignee'], 40)}"
                    if t["assignee"] else "")
                 + (f" — 期限 {t['due_date']}"
                    + (" ⚠期限切れ" if t["due_date"] < today else "")
                    if t["due_date"] else "")
                 for t in tasks)
    if tasks and tasks[0]["total"] > len(tasks):
        lines.append(f"  他{tasks[0]['total'] - len(tasks)}件（期限の早い順に{len(tasks)}件を表示）")
    return lines


_UNREAD = object()


def _patient_context_lines(db, project_id, roll, summary=_UNREAD) -> list[str]:
    """Private summary excerpts from current source-bound context; identifiers stay in detail reads."""
    context = roll.get("patient_context")
    chat = context.get("chat") if isinstance(context, dict) else None
    chat = chat if isinstance(chat, dict) else {}
    if summary is _UNREAD:      # None is a read result (no summary), not an omission
        summary = _karte_summary_from_artifact(db, project_id)
    comment = summary.get("comment") if isinstance(summary, dict) else None
    memo = {}
    if isinstance(comment, str):
        for item in context_items({"patient_context": extract_context(comment)}, comment):
            memo.setdefault(item["category"], []).append(item)
    lines = ["■ 背景・療養情報"]
    sources = {}
    for category, labels in LABELS.items():
        if category in ("demographics", "contacts"):
            continue
        for item in memo.get(category, [])[:1]:
            lines.append(f"・{labels[0]}（連携サマリー）: {inline_text(item['text'], 80)}")
        if len(memo.get(category, [])) > 1:
            lines.append(f"  この分類は他{len(memo[category]) - 1}項目（原記録で全文確認）")
        items = chat.get(category)
        if not isinstance(items, list):
            continue
        valid = []
        for item in items:
            if not isinstance(item, dict) or type(item.get("message_id")) is not int:
                continue
            mid = item["message_id"]
            if mid not in sources:
                sources[mid] = db.execute(
                    "SELECT body_text,body_state,content_hash FROM messages "
                    "WHERE project_id=? AND message_id=?", (project_id, mid)).fetchone()
            source = sources[mid]
            if (not source or source["body_state"] not in (None, "full")
                    or source["content_hash"] != item.get("content_hash")
                    or not context_items({"patient_context": [item]}, source["body_text"] or "")):
                continue
            valid.append(item)
        for item in valid[:1]:
            mid = item["message_id"]
            subject = "・家族の記載" if item.get("subject") == "family" else \
                "・他者の記載" if item.get("subject") == "other" else ""
            lines.append(f"・{labels[0]}（投稿#{mid}{subject}）: {inline_text(item['text'], 80)}")
        if len(valid) > 1:
            lines.append(f"  この分類は他{len(valid) - 1}項目（原記録で全文確認）")
    if len(lines) == 1:
        lines.append("・まとめに反映された情報なし")
    return lines


def _pharmacy_state_lines(db, project_id, roll, *, cfg=None) -> list[str]:
    """Private excerpts of pharmacy reports, rechecked against their unchanged source."""
    from read_model import message_patient_context, reference_text
    state = roll.get("pharmacy_state") or {}
    items = state.get("items") if isinstance(state, dict) else None
    items = items if isinstance(items, list) else []
    sources, valid = {}, []
    for report in items:
        if (not isinstance(report, dict) or type(report.get("project_id")) is not int
                or report["project_id"] != project_id or type(report.get("message_id")) is not int
                or not isinstance(report.get("fingerprint"), str) or not isinstance(report.get("parent"), dict)):
            continue
        mid = report["message_id"]
        if mid not in sources:
            source = db.execute("SELECT * FROM messages WHERE project_id=? AND message_id=?",
                                (project_id, mid)).fetchone()
            context = message_patient_context(db, dict(source)) if source else []
            current, references = [], {}
            for item in context:
                reports = pharmacy_state_items({"patient_context": [item]}, source)
                current.extend(reports)
                for candidate in reports:
                    for detail in item.get("details", []):
                        if all(candidate[key] == detail[key] for key in ("key", "value", "evidence")):
                            references[candidate["fingerprint"]] = detail.get("refers_to")
            sources[mid] = (source, {item["fingerprint"] for item in current}, references)
        source, fingerprints, references = sources[mid]
        # A correction can remove an assertion without changing the message body.
        if (source and report.get("fingerprint") in fingerprints
                and report in pharmacy_state_items({"patient_context": [report["parent"]]}, source)):
            valid.append({**report, "_reference": references.get(report["fingerprint"])})
    import attachment_extraction
    import original_source_keys
    seen = {report['fingerprint'] for report in valid}
    for source in attachment_extraction.iter_sources(db, project_id, cfg=cfg):
        raw = original_source_keys.source(db, project_id, source['source_key'])
        if (raw is None or source.get('project_id') != project_id
                or source.get('_source_binding') != raw['_source_binding']
                or source.get('body_text') != raw['body_text']
                or any(source.get(key) != raw[key] for key in
                       ('content_hash', 'parent_message_id', 'attachment_id', 'page', 'source_artifact_id'))):
            continue
        for report in pharmacy_state_items(source['document'], source):
            if report['fingerprint'] not in seen:
                valid.append(report)
                seen.add(report['fingerprint'])
    if not items and not valid:
        return []
    lines = ["■ 服薬管理の報告"]
    for report in valid[:8]:
        label = DETAIL_LABELS[report["key"]][0]
        subject = {"patient": "本人", "family": "家族", "other": "他者", "unspecified": "主体未確認"}[report["subject"]]
        names = "・".join(report["drug_names"])
        origin = (f"文書日時未確認・親投稿#{report['parent_message_id']}・添付#{report['attachment_id']}・{report['page']}ページ"
                  if report.get('source') == 'attachment_ocr' else f"{mmdd(report['posted_at'])}・投稿#{report['message_id']}")
        title = (f"{label}（{origin}・{subject}）" if report.get('source') == 'attachment_ocr' else
                 f"{label}（{mmdd(report['posted_at'])}・{subject}・投稿#{report['message_id']}）")
        text = f"{names}: " if names else ""
        # The whole parent wording, rather than a scalar alone, retains denial and plans.
        text += report["parent"]["text"]
        lines.append(f"・{title}: {inline_text(report['value'], 80)} — {inline_text(text, 200)}"
                     + reference_text(report.get("_reference")))
    if not valid:
        lines.append("・現在の原文と照合できる報告なし")
    if len(valid) > 8:
        lines.append(f"  他{len(valid) - 8}報告（原記録で全文確認）")
    if isinstance(state, dict) and state.get("truncated") is True:
        lines.append("  集約は最新100報告まで（原記録で全文確認）")
    return lines


REGISTERED_NAMES = {"medication_periods": "薬剤登録", "observation_items": "観測項目", "observation_values": "観測値"}
REGISTERED_STATES = {"complete": "取得済み", "empty": "登録行なし", "unknown": "未取得・未確認",
                     "failed": "取得失敗", "stale": "古い・定義変更あり"}


def _registered_clinical_lines(db, project_id) -> list[str]:
    """Private fetch-state summary, kept separate from reported chat facts.

    Every item of the patient is read (as the workspace does; the item list is bounded by the contract), so
    the per-state totals are exact; an item has a value when any of its stored rows carries one."""
    from registered_data import VALUE_KEYS, first_valued_row, registered_data
    registered = registered_data(db, "detail", project_id, None, unfetched_items=True)
    if registered is None or not registered["total"]:
        return []
    names, states = REGISTERED_NAMES, REGISTERED_STATES
    lines = ["■ MCS登録情報（チャットとは別の記録・抜粋）"]
    for dataset, name in names.items():
        records = [r for r in registered["records"] if r["dataset"] == dataset]
        if not records:
            continue
        if dataset != "observation_values":
            record = records[0]
            suffix = (f"（{record['rows_total']}{'処方期間' if dataset == 'medication_periods' else '項目'}）"
                      if record.get("last_complete_at") is not None else "")
            lines.append(f"・{name}: {states.get(record['state'], '未確認')}{suffix}")
            continue
        counts = {}
        for record in records:
            counts[record["state"]] = counts.get(record["state"], 0) + 1
        lines.append(f"・{name}: " + "、".join(
            f"{states.get(state, '未確認')} {count}項目" for state, count in sorted(counts.items())))
        valued = [(record, row) for record in records if (row := first_valued_row(record.get("rows")))]
        for record, row in valued[:3]:
            lab = (record.get("definition") or {}).get("lab_test_item") or {}
            text = " / ".join(str(row[key]) for key in VALUE_KEYS if row.get(key) is not None)
            previous = "・以前取得した情報" if record.get("historical") else ""
            lines.append(f"  {inline_text(lab.get('name'), 35) or '観測項目'}: {text} "
                         f"{inline_text(lab.get('unit'), 20)}（記録日 "
                         f"{inline_text(row.get('observation_issued_at'), 35) or '不明'}{previous}）")
        if len(valued) > 3:
            lines.append(f"  他{len(valued) - 3}項目の観測値は抜粋外（原記録で確認）")
    return lines


REPLY_LABELS = {"ack": "了解", "intent": "対応予定", "progress": "対応中",
                "answer": "回答", "done": "完了", "cancel": "取消"}


def _request_reply_lines(db, project_id, roll) -> list:
    """#25: rollupの依頼候補ごとのスレッド内返信状況（記録上）とLoop候補の有無。"""
    found = [r for r in roll.get("recent_requests") or [] if isinstance(r, dict)]
    reqs = found[:5]
    lines = ["■ 依頼候補の返信状況" + ("" if reqs else ": なし")]
    for r in reqs:
        state = REPLY_LABELS.get(r.get("reply_state"))
        if r.get("reply_conflict") is True:
            state = "完了と取消の記録あり"
        line = (f"・{mmdd(r.get('at'))} "
                f"{inline_text(r.get('ctx'), 40) or '内容不明'} — 返信: "
                + (state or ("確認できない（評価未取得）" if r.get("reply_evaluation") == "unavailable"
                             else "記録なし")))
        mid = r.get("mid")
        # only a candidate of the message's current revision counts —
        # the mcs_view / semantic_loops currency rule
        if type(mid) is int and db.execute(
                "SELECT 1 FROM artifacts a JOIN messages m "
                "ON m.project_id=a.project_id AND m.message_id=a.message_id "
                "WHERE a.kind='loop_candidate' AND a.project_id=? "
                "AND a.message_id=? AND json_valid(a.content) "
                "AND json_extract(a.content,'$.origin.revision')=m.content_hash "
                "LIMIT 1", (project_id, mid)).fetchone():
            line += "・未完了のやり取りの候補あり"
        lines.append(line)
    if len(found) > len(reqs):
        from rollup_builder import REQUEST_LIMIT
        # the cached rollup keeps REQUEST_LIMIT requests, so a full list may hide more
        more = f"{len(found) - len(reqs)}件" + ("以上" if len(found) >= REQUEST_LIMIT else "")
        lines.append(f"  他{more}（すべては「連絡・返答の確認」で確認）")
    return lines


# A stored 連携サマリー that cannot be read or belongs to another karte: stored, so not 未取得, but not this
# patient's summary either (read_model reads it as "unknown" too).
KARTE_SUMMARY_UNKNOWN_LINE = "連携サマリー（MCS）: 未確認"


def _karte_summary_from_artifact(db, project_id) -> dict | None:
    """Newest karte_summary artifact in the rollup's block shape; None
    when the summary was never fetched or the newest one is unreadable —
    an older summary never stands in for it. A summary of another karte
    than the patient's current one is not this patient's (mcs_queries.karte_summary_bound)."""
    return _karte_summary_reading(db, project_id)[1]


def _karte_summary_reading(db, project_id) -> tuple[str, dict | None]:
    """``("not_fetched", None)`` when no 連携サマリー is stored, ``("unknown", None)`` when the newest stored
    one is unreadable or not bound to the patient's current karte, else ``("stored", block)``."""
    row = db.execute(
        "SELECT a.content,a.meta,p.karte_id FROM artifacts a "
        "LEFT JOIN patients p ON p.project_id=a.project_id WHERE a.kind='karte_summary' "
        "AND a.project_id=? ORDER BY a.artifact_id DESC LIMIT 1",
        (project_id,)).fetchone()
    if not row:
        return "not_fetched", None
    try:
        c = json.loads(row["content"])
    except (ValueError, TypeError, RecursionError):
        return "unknown", None
    try:
        meta = json.loads(row["meta"] or "{}")
    except (ValueError, TypeError, RecursionError):
        meta = None
    if not isinstance(c, dict) or not karte_summary_bound(meta, row["karte_id"]):
        return "unknown", None
    return "stored", karte_summary_block(c)


def _karte_summary_line(ks) -> str:
    """One line for the MCS 患者連携サマリー carried by the rollup (#21):
    未取得 (never fetched) / 空 (fetched, nothing registered) / the first
    80 chars with the update date and the updater's profession."""
    if not isinstance(ks, dict):
        return "連携サマリー（MCS）: 未取得"
    if ks.get("empty") or not ks.get("comment"):
        return "連携サマリー（MCS）: 空"
    when = mmdd(ks.get("updated_at")).replace("-", "/")
    prof = inline_text(ks.get("updater_profession"), 20) or "職種不明"
    return (f"連携サマリー（MCS・更新 {when}・{prof}）: "
            f"{inline_text(ks['comment'], 80)}")


def karte_summary_status(db, project_id) -> dict:
    """The MCS 患者連携サマリー whole, for a reader with room for it: ``state`` not_fetched / failed
    (never obtained, latest GET failed) / unknown (stored but unreadable or another karte's) / empty /
    present, the stored comment, its MCS update date and updater profession, ``failed_at`` of a failed
    latest GET (the shown summary is then the last one obtained) and the one-line wording the summary
    card uses."""
    reading, block = _karte_summary_reading(db, project_id)
    try:
        row = db.execute("SELECT karte_summary_failed_at FROM patients WHERE project_id=?",
                         (project_id,)).fetchone()
    except sqlite3.OperationalError:     # a snapshot older than the failure record
        row = None
    failed_at = row[0] if row is not None and type(row[0]) in (int, float) else None

    def text(value):
        return value if isinstance(value, str) and value else None
    if reading == "unknown":
        state = "unknown"
    elif not isinstance(block, dict):
        state = "failed" if failed_at is not None else "not_fetched"
    else:
        state = "empty" if block.get("empty") or not text(block.get("comment")) else "present"
    present = state == "present"
    return {"state": state, "comment": text(block.get("comment")) if present else None,
            "updated_at": text(block.get("updated_at")) if isinstance(block, dict) else None,
            "updater_profession": text(block.get("updater_profession")) if isinstance(block, dict) else None,
            "failed_at": failed_at,
            "line": ("連携サマリー（MCS）: 取得失敗" if state == "failed" else
                     KARTE_SUMMARY_UNKNOWN_LINE if state == "unknown" else _karte_summary_line(block))}


def _coverage_line(db, project_id) -> str:
    """How much of the room is stored — completion records only, never
    a gapless claim: what was not fetched is unknown, not absent."""
    p = db.execute("SELECT fetch_state,fetch_reason,history_floor "
                   "FROM patients WHERE project_id=?",
                   (project_id,)).fetchone()
    floor = p["history_floor"] if p else None
    if floor == -1:
        parts = ["完了記録あり"]
        if p["fetch_state"] == "incomplete":
            parts.append(f"直近の取得は未完了（{fetch_reason_ja(p['fetch_reason'])}）")
    else:
        why = (fetch_reason_ja(p["fetch_reason"]) if p and p["fetch_state"] == "incomplete"
               and p["fetch_reason"] else
               "指定日より前は未取得" if floor and floor > 0
               else "完了記録なし")
        parts = [f"未完了（{why}）"]
    n = incomplete_reply_roots(db, project_id)
    if n:
        parts.append(f"返信未取得 {n}件")
    return "履歴取得: " + " · ".join(parts)


# the collector's fetch_reason codes as staff read them (an unknown
# code stays visible rather than hidden behind a generic word)
_FETCH_REASON_JA = {
    "timeout": "時間切れ", "deadline": "制限時間超過", "network_error": "通信エラー",
    "session_expired": "ログイン切れ", "parent_body_incomplete": "本文の取得が未完了",
    "thread_incomplete": "返信の取得が未完了", "unavailable": "取得できず",
    "unread_capped": "未読件数の上限", "replies_missing": "返信の一部が未取得",
    "http_error": "サーバー応答エラー", "forbidden": "閲覧権限なし",
}


def fetch_reason_ja(reason) -> str:
    if not reason:
        return "理由未記録"
    return _FETCH_REASON_JA.get(reason, str(reason))



# ---------- ephemeral list views (📋 / 🗂 / 🔎) ----------------------------
# Each returns {"title", "head", "items", "more", "empty", "notes"}: items
# carry their project_id so the plugin drops projects outside its scope
# before rendering (the runner does not know the plugin's project list).

LIST_FETCH = 60            # items handed to the plugin; the rest -> more
SEARCH_HITS = 10


def _norm_name(text) -> str:
    return "".join(str(text or "").split())


def assignee_matches(assignee, name) -> bool:
    """The clicker's display name against a stored assignee — the same
    rule the 📝 modal uses to preselect the clicker: the name itself or
    ``name（station）`` from the staff roster, whitespace-insensitive."""
    who = _norm_name(name)
    stored = _norm_name(assignee)
    return bool(who) and (stored == who or stored.split("（", 1)[0] == who)


def _limit(items) -> tuple:
    return items[:LIST_FETCH], max(0, len(items) - LIST_FETCH)


ARCHIVED_MARK = "（アーカイブ済み）"


def archived_ids(db, pids) -> set:
    """The archived subset of ``pids`` — listed after active patients."""
    pids = sorted({p for p in pids if p is not None})
    if not pids:
        return set()
    return {r[0] for r in db.execute(
        "SELECT project_id FROM patients WHERE is_archived=1 AND project_id IN ("
        + ",".join("?" * len(pids)) + ")", pids)}


def _in_scope(rows, projects) -> list:
    """Rows inside the plugin's project scope (None = unscoped) — the
    head counts must never include projects the plugin hides."""
    if projects is None:
        return list(rows)
    allowed = set(projects)
    return [r for r in rows if r["project_id"] in allowed]


def my_tasks_view(db, name, now=None, projects=None) -> dict:
    """📋 open/in-progress requests whose assignee is the clicker's
    display name — overdue first, then by due date, undated last.
    ``projects`` limits rows (and counts) to the plugin's scope."""
    today = today_jst(now)
    notes = ["※ 担当者欄が表示名（またはスタッフ一覧の「氏名（事業所）」）と一致するタスク"]
    out = {"title": f"自分のタスク（担当: {inline_text(name, 40) or '不明'}）",
           "head": [], "items": [], "more": 0, "notes": notes,
           "empty": "該当するタスクはありません。"}
    if not _norm_name(name):
        out["empty"] = "表示名を取得できないため、担当タスクを特定できません。"
        return out
    rows = [r for r in _in_scope(db.execute(
        "SELECT request_id,project_id,title,assignee,due_date,status "
        "FROM requests WHERE status IN ('open','in_progress') "
        "ORDER BY request_id").fetchall(), projects)
        if assignee_matches(r["assignee"], name)]

    def overdue(r):
        return bool(r["due_date"] and r["due_date"] < today)

    archived = archived_ids(db, (r["project_id"] for r in rows))
    rows.sort(key=lambda r: (r["project_id"] in archived, not overdue(r),
                             r["due_date"] is None, r["due_date"] or "",
                             r["request_id"]))
    out["head"] = [f"未完了 {len(rows)}件（うち期限切れ "
                   f"{sum(map(overdue, rows))}件）"]
    # only the rows handed to the plugin are formatted, and each
    # patient name is looked up once — not once per task
    names: dict = {}
    for r in rows[:LIST_FETCH]:
        pid = r["project_id"]
        if pid not in names:
            names[pid] = patient_label(db, pid) + (ARCHIVED_MARK if pid in archived else "")
        # who it is for, what to do, when — the id last for the CLI
        line = f"・{names[pid]}: {inline_text(r['title'], 60)}"
        if r["due_date"]:
            line += f" — 期限 {r['due_date']}" + (" ⚠期限切れ" if overdue(r) else "")
        if r["status"] == "in_progress":
            line += " — ⏳対応中"
        out["items"].append({"project_id": pid,
                             "text": f"{line} #{r['request_id']}"})
    out["more"] = max(0, len(rows) - LIST_FETCH)
    return out


def _card_link(card) -> str | None:
    return notify_render.presenter(card["transport"]).card_link(card)


UNACKED_WINDOW_S = 7 * 86400


def unacked_view(db, transport, now=None, projects=None,
                 member_names=None) -> dict:
    """🗂 delivered thread/signal cards created or content-rendered within the window whose
    current content carries no live acknowledgement or has a Slack reply awaiting its card, grouped by patient
    (oldest card's patient first, archived patients last), oldest first; assigned-but-unconfirmed
    cards are marked. Digest cards span projects and are left out.
    On LINE WORKS the owner mention becomes the ``member_names`` name or
    メンバー (``lineworks_member_names``); on Slack it is the bare user id,
    never the mention syntax."""
    now = time.time() if now is None else now
    rows = db.execute(
        """SELECT c.*, t.owner, EXISTS (
               SELECT 1 FROM notification_acknowledgements a
               JOIN notification_view_manifests m
                 ON m.manifest_id=a.manifest_id
               WHERE a.card_id=c.card_id AND a.withdrawn_at IS NULL
                 AND m.source_generation=c.source_generation
                 AND m.shown=(SELECT shown FROM notification_view_manifests
                              WHERE card_id=c.card_id
                              ORDER BY manifest_id DESC LIMIT 1)) AS acknowledged,
               (c.transport='slack' AND c.kind='thread'
                AND CASE WHEN json_valid(c.anchor_key)
                         THEN json_extract(c.anchor_key,'$.source') END IS NULL
                AND EXISTS (SELECT 1 FROM messages pending
                    WHERE pending.project_id=c.project_id AND pending.parent_id=c.root_message_id
                      AND pending.body_state IS NOT 'deleted'
                      AND NOT EXISTS (SELECT 1 FROM notification_cards reply
                          WHERE reply.card_key=c.card_key || '|reply:' || pending.message_id
                            AND reply.kind='thread' AND reply.transport=c.transport
                            AND reply.project_id=c.project_id AND reply.root_message_id=c.root_message_id
                            AND reply.profile IS c.profile AND reply.application_id IS c.application_id
                            AND reply.team_id IS c.team_id AND reply.channel_id IS c.channel_id
                            AND EXISTS (SELECT 1 FROM notification_renders sent
                                JOIN notification_renders parent ON parent.card_id=c.card_id
                                  AND parent.render_rev=c.applied_render_rev AND parent.state='delivered'
                                WHERE sent.card_id=reply.card_id AND sent.render_rev=reply.applied_render_rev
                                  AND sent.state='delivered' AND sent.route_epoch=parent.route_epoch
                                  AND sent.transport=c.transport AND parent.transport=c.transport
                                  AND sent.profile IS c.profile AND parent.profile IS c.profile
                                  AND sent.application_id IS c.application_id AND parent.application_id IS c.application_id
                                  AND sent.team_id IS c.team_id AND parent.team_id IS c.team_id
                                  AND sent.channel_id IS c.channel_id AND parent.channel_id IS c.channel_id)
                            AND CASE WHEN json_valid(reply.anchor_key)
                                     THEN json_extract(reply.anchor_key,'$.source') END=pending.message_id
                            AND reply.message_id IS NOT NULL AND reply.thread_id=c.thread_id
                            AND reply.thread_state='created'
                            AND reply.delivery_state IN ('delivered','update_failed')))) AS pending_replies
           FROM notification_cards c
           LEFT JOIN notification_triage t
             ON t.card_id=c.card_id AND t.state='assigned'
           WHERE c.kind IN ('thread','signal') AND c.transport=?
             AND c.message_id IS NOT NULL AND c.project_id IS NOT NULL
             AND c.delivery_state NOT IN ('revoked','message_deleted')
             AND (c.created_at>=? OR EXISTS (
                 SELECT 1 FROM notification_view_manifests recent
                 WHERE recent.card_id=c.card_id AND recent.created_at>=?))
           ORDER BY c.created_at, c.card_id""",
        (transport, now - UNACKED_WINDOW_S, now - UNACKED_WINDOW_S)).fetchall()
    rows = _in_scope(rows, projects)
    # A click on another card can observe new source material before sweep
    # persists this card's generation. Its older acknowledgement is stale.
    current = []
    for row in rows:
        changed = bool(row["acknowledged"]) and render_source_generation(row, source_fingerprint(db, row)) != row["source_generation"]
        if not row["acknowledged"] or changed or row["pending_replies"]:
            current.append({**row, "reply_waiting": bool(row["acknowledged"] and not changed and row["pending_replies"])})
    rows = current
    groups: dict = {}
    for r in rows:
        groups.setdefault(r["project_id"], []).append(r)
    archived = archived_ids(db, groups)
    items = []
    self_reacted = unfetched = 0
    for pid, cards in sorted(groups.items(), key=lambda g: g[0] in archived):
        group = patient_label(db, pid) + (ARCHIVED_MARK if pid in archived else "")
        with_reactions = [(c, card_reactions(db, c)) for c in cards]
        # Stable partition: acknowledgement remains independent of MCS stamps.
        with_reactions.sort(key=lambda pair: any(
            r["self_reacted"] for _, meta in pair[1]
            for r in meta["reactions"] or []))
        self_reacted += sum(1 for _, reactions in with_reactions if any(
            r["self_reacted"] for _, meta in reactions for r in meta["reactions"] or []))
        # archived rooms' stamps are never fetched (same rule as the digest's stamp_states)
        unfetched += pid not in archived and any(
            stamp_counts(meta) is None for _, reactions in with_reactions for _, meta in reactions)
        for c, reactions in with_reactions:
            at = datetime.fromtimestamp(c["created_at"], JST)
            kind = ("🧵 返信（カード準備中）" if c["reply_waiting"] else
                    "🧵 投稿" if c["kind"] == "thread" else "🔔 アラート")
            line = f"・{kind} {at:%m-%d %H:%M}〜"
            if c["owner"]:
                owner = notify_render.presenter(transport).owner_label(
                    actor_label(c['owner']), member_names)
                line += f"（担当中: {owner}）"
            for reaction in card_reaction_lines(reactions):
                line += "\n  " + reaction
            line += f"\n  MCS: {project_url(pid)}"
            link = _card_link(c)
            if link:
                line += f"\n  カード: {link}"
            items.append({"project_id": pid, "group": group, "text": line})
    assigned = sum(1 for r in rows if r["owner"])
    out = {"title": "🗂 未確認一覧（直近7日に更新されたカード）",
           "head": [f"未確認 {len(rows)}件（うち担当者あり {assigned}件）"]
           # an observed zero is omitted; unfetched stamps are said so
           + ([f"MCSで本人反応あり {self_reacted}件"] if self_reacted
              else ["MCSで本人反応: 未取得あり"] if unfetched else []),
           "empty": "未確認のカードはありません。",
           "notes": ["※ 本人反応があるカードは同患者内の末尾に表示します。"]}
    out["items"], out["more"] = _limit(items)
    return out


def _snippet(text, term, width=40) -> str:
    """A window of the body around the first hit of ``term``, found by
    the search's own fold (NFKC + casefold, whitespace-insensitive) and
    mapped back to the displayed text."""
    flat = " ".join(str(text or "").split())
    folded, starts, ends = fold_map(flat, casefold=True)
    needle = search_fold(term)
    hit = folded.find(needle) if needle else -1
    at, length = ((starts[hit], ends[hit + len(needle) - 1] - starts[hit])
                  if hit >= 0 else (0, len(term)))
    start = max(0, at - width // 2)
    end = start + width + length
    return (("…" if start else "") + inline_text(flat[start:end], end - start + 1)
            + ("…" if end < len(flat) else ""))


# A bounded reading of a question as a source search: 「最後に残薬について報告されたのは
# いつ？」 → 「残薬」. Only the phrasing around the subject is dropped; an unreadable
# question is searched literally and the reader is asked for a search term.
_QUESTION_LEAD = re.compile(r"^(?:最後に|最後の|最新の|直近の|最近の|一番新しい)")
_QUESTION_SUBJECT_END = re.compile(
    r"について|に関する|に関して|に触れた|に言及した|の変化|の推移|の経過|の様子|の状況")
_QUESTION_TAIL = re.compile(
    r"(?:は|が|を)?(?:報告|記載|言及|連絡|相談|記録|投稿)?(?:され|し|あっ)?(?:た|て)?"
    r"(?:の|もの|投稿|記録)?(?:は|が)?(?:いつ|どれ|何|なに|どこ|ある)?(?:ですか|でしょうか|か)?[？?。]?$")
_QUESTION_WORD = re.compile(r"いつ|どれ|何|なに|どこ|どう|誰|だれ")


def _question_term(query):
    """(term, latest) for a question like 「〜について/〜の変化/最後の〜？」, else None;
    ("", latest) when no searchable subject remains."""
    text = str(query or "").strip()
    if (not text or len(text.split()) > 1
            or not (re.search(r"[？?]$", text) or _QUESTION_SUBJECT_END.search(text)
                    or _QUESTION_LEAD.match(text))):
        return None
    latest = bool(_QUESTION_LEAD.match(text))
    term = _QUESTION_SUBJECT_END.split(_QUESTION_LEAD.sub("", text))[0]
    term = _QUESTION_TAIL.sub("", term, count=1).strip()
    if not term or _QUESTION_WORD.search(term) or not search_fold(term):
        return "", latest
    return term, latest


# Why a room's originals were not searched or opened (patient_search raises patient_scope_unavailable).
_SCOPE_CLOSED = "この患者はアーカイブ済みか閲覧権限がないため、"
SEARCH_SCOPE_UNAVAILABLE = _SCOPE_CLOSED + "原資料を検索していません。"
SOURCE_SCOPE_UNAVAILABLE = _SCOPE_CLOSED + "原資料を表示していません。"


# The settings that enable attachment OCR could not be read: whether OCR text exists is not known.
OCR_SEARCH_SETTINGS_UNREADABLE = "設定を読み取れないため、添付OCRの文字記録を検索できるか確認できません。"


def patient_search_view(db, project_id, query, *, cfg=None, cursor=None, keep_message_id=False,
                        room_link=True, settings_unreadable=False) -> dict:
    """Search all terms across patient originals with resumable, source-bound pages.

    ``settings_unreadable`` (a config.json that exists but cannot be read) searches the posts only and says
    the OCR side is unknown, instead of reading as OCR disabled.

    ``keep_message_id`` adds the post to open (the post itself, or the post carrying the attachment),
    the source kind and the OCR page for a reader that links rows to posts; chat cards leave them out.
    The head line carries the room's MCS address only for a patient room (``room_url``);
    ``room_link=False`` leaves it out for every room."""
    import patient_search
    patient_search.parse_query(query)
    question = _question_term(query)
    search_query = question[0] if question and question[0] else query
    result = patient_search.search(db, project_id, search_query, cfg=cfg, cursor=cursor)
    terms, _ = patient_search.parse_query(search_query)
    name = inline_text(project_display_name(db, project_id), 30) or f"project {project_id}"
    items = []
    for row in result["items"]:
        label = (f"投稿#{row['message_id']}" if row['source'] == 'chat'
                 else f"投稿#{row['message_id']}の添付OCR {row['page']}ページ")
        prefix = '' if row['source'] == 'chat' else '添付元 '
        availability = '' if row['original_available'] else '（原本ファイルはローカル未保存）'
        items.append({"project_id": project_id, "source_ref": row['source_ref'],
                      **({"message_id": row['message_id'], "source": row['source'], "page": row['page']}
                         if keep_message_id else {}),
                      "text": f"・{prefix}{posted_time_label(row['posted_at'])} {label}{availability} "
                              f"{inline_text(row['profession'], 20) or '職種不明'}: "
                              f"{_snippet(row['body_text'], terms[0], width=160)}"})
    count = f"表示{len(items)}件（続きあり）" if result['next_cursor'] else f"{len(items)}件"
    link = room_url(db, project_id) if room_link else None
    head = [f"{count}（取得済み原資料・新しい投稿順）" + (f"— MCS: {link}" if link else "")]
    if question and question[0]:
        head.insert(0, f"「{inline_text(question[0], 40)}」を含む原資料を検索しました"
                    + ("（新しい投稿から順に確認）" if question[1] else ""))
    elif question:
        head.insert(0, "質問を検索語に置き換えられませんでした。調べたい語（例: 残薬）を入力してください")
    notes = [_coverage_line(db, project_id)]
    if result['next_cursor']:
        notes.append('まだ調べていない範囲があります。「続きを検索」で進めます。')
    if result['pending']:
        notes.append(f"この範囲にOCR未完了・確認不能の添付が{result['pending']}件あります。")
    if result['unavailable']:
        notes.append(f"この範囲に本文未取得・確認不能の原資料が{result['unavailable']}件あります。")
    if result['unclassified']:
        notes.append(f"解析未完了のため分類を判定できない原資料が{result['unclassified']}件あります。")
    if settings_unreadable:
        notes.append(OCR_SEARCH_SETTINGS_UNREADABLE)
    elif not result['ocr_available']:
        notes.append('添付OCRは設定で無効、または利用を確認できないため検索していません。')
    return {"title": f"🔎 {name} — 「{inline_text(query, 40)}」の検索結果",
            "head": head, "items": items, "more": 0,
            "next_cursor": result['next_cursor'], "range_complete": result['range_complete'],
            # this range's unsearched counts, for a reader that adds them up across 「続きを検索」 ranges;
            # attachments left unexamined (OCR off, or the settings unreadable) have no count (None), not 0
            "skipped": {"ocr_pending": result['pending'] if result['ocr_available'] else None,
                        "body_unavailable": result['unavailable'],
                        "unclassified": result['unclassified']},
            # no match says what was searched: an unsearched, unfetched or unanalysed source is not no record
            "empty": ("この範囲の解析済みの原資料には、この分類で一致する記載は見つかりませんでした。"
                      if result['unclassified'] and result['next_cursor'] else
                      "調べた範囲の解析済みの原資料には、この分類で一致する記載は見つかりませんでした。"
                      if result['unclassified'] else
                      "この範囲の取得済み原資料には、一致する記載は見つかりませんでした。" if result['next_cursor'] else
                      "調べた範囲の取得済み原資料には、一致する記載は見つかりませんでした。"),
            "notes": notes}


# ---------- 💊 薬剤を確認 / 薬剤を検索 (DM-1 / DM-2) ---------------------

DRUG_KIND_JA = {"ingredient": "成分", "general_name": "一般名処方",
                "product": "製品", "class": "総称"}
MEDS_PAGE_SIZE = 5
_DICTIONARY_STATE = {
    "unconfigured": "医薬品辞書が設定されていないため、候補は表示できません。",
    "inactive": "医薬品辞書が有効化されていないか切替中のため、候補は表示できません。",
    "invalid": "医薬品辞書を読み込めないため、候補は表示できません（管理者が設定を確認してください）。",
}


def drug_search_available(db) -> bool:
    """The 薬剤を検索 button is minted only while an approved dictionary
    generation is active — a button that can never answer is worse than none."""
    progress = drug_map.read_annotation_progress(db)
    return bool(progress and not progress.get("invalid") and progress.get("dictionary"))


def _candidate_line(ref, dictionary_active: bool) -> str:
    """One mention's dictionary status in plain words. Ambiguous/generic
    references never name an ingredient (same rule as candidate_note).
    Without an active dictionary nothing was looked up: no line (the
    head says why once)."""
    if structured_view.dictionary_unmatched(ref):
        # rule-only candidates are never annotated: "next run" would never come
        return "\n　→ 規則抽出の候補のため辞書照合の対象外です" if dictionary_active else ""
    if ref is None:
        return "\n　→ 辞書照合はまだありません（次回の処理で反映）" \
            if dictionary_active else ""
    status, cands = ref.get("status"), ref.get("cands") or []
    if status == "resolved" and candidate_note(ref):
        c = cands[0]
        return (f"\n　→ 候補: {inline_text(c['display'], 60)}"
                f"（{DRUG_KIND_JA.get(c['kind'], c['kind'])}・{inline_text(c['code'], 20)}）")
    if status == "ambiguous":
        return f"\n　→ 複数の候補（{len(cands)}件）: 用量・剤形を原文で確認してください"
    if status == "generic":
        return "\n　→ 総称のため個別の薬剤は特定できません"
    return "\n　→ 辞書に完全一致する候補はありません（似た名前から推定しません）"


def _drug_reference_name(value, limit=72):
    text = inline_text(value, 512)
    if len(text) <= limit:
        return text, False
    tail = min(20, limit // 3)
    return text[:limit - tail - 9] + "…" + text[-tail:] + "（名称省略）", True


def _medication_reference_lines(ref, dictionary) -> str:
    if (dictionary is None or not dictionary.approved or not isinstance(ref, dict)
            or ref.get("dict_id") != dictionary.dict_id
            or ref.get("dict_sha256") != dictionary.sha256
            or ref.get("resolver_version") != drug_map.RESOLVER_VERSION
            or not drug_map.valid_text(ref.get("name"))):
        return ""
    name = ref["name"]
    if ref.get("status") in ("unresolved", "ambiguous"):
        if ref["status"] == "ambiguous":
            candidates = ref.get("cands") or []
            found = {"total": len(candidates), "items": candidates[:3]}
            methods = {candidate.get("method") for candidate in candidates}
            heading = ("辞書の一致候補・未確認" if methods == {"alias"} else
                       "辞書の基底名による候補・未確認" if methods == {"stem"} else
                       "辞書の候補（照合方法混在）・未確認")
        else:
            try:
                found = dictionary.search(name, limit=3)
            except (ValueError, TypeError, KeyError, RuntimeError, OSError):
                return ""
            heading = "参考候補・未確認・部分一致"
        lines = [f"\n　{heading}: {found['total']}件"]
        shortened = False
        for item in found["items"]:
            label, clipped = _drug_reference_name(item["display"], 62)
            shortened = shortened or clipped
            lines.append(f"\n　・{label}（{DRUG_KIND_JA.get(item['kind'], item['kind'])}）")
        if shortened:
            lines.append("\n　名称を一部省略しています。薬剤を検索で絞り込んでください。")
        if found["total"] > len(found["items"]):
            lines.append(f"\n　他{found['total'] - len(found['items'])}件は省略（薬剤を検索で確認）")
        return "".join(lines)
    if ref.get("status") == "resolved" and candidate_note(ref):
        try:
            related = dictionary.related_names(name, limit=3)
        except (ValueError, TypeError, KeyError, RuntimeError, OSError):
            return ""
        if (related["status"] != "resolved" or not related["official_identity"]
                or related["identities"] != sorted(c["code"] for c in ref["cands"])
                or not related["metadata_available"]):
            return ""
        lines = ["\n　辞書の製品情報（未確認）:"]
        shortened = False
        for product in related["products"]:
            label, clipped = _drug_reference_name(product["name"], 48)
            unit, unit_clipped = _drug_reference_name(product["unit"], 16)
            shortened = shortened or clipped or unit_clipped
            lines.append(f"\n　・{label}（単位: {unit or '記載なし'}）")
        if shortened:
            lines.append("\n　製品名・単位を一部省略しています。薬剤を検索で絞り込んでください。")
        omitted = related["product_count"] - len(related["products"])
        if omitted:
            lines.append(f"\n　他{omitted}件の製品情報は省略")
        return "".join(lines)
    return ""


def attachment_report_view(db, project_id, message_ids, *, cursor=None, cfg=None, report_refs=None):
    """Read ready OCR pages independently of whether their clinical extraction found any items."""
    import attachment_report_reader
    from patient_read_scope import patient_scope_valid

    view = {'title': '添付の解析ページ', 'head': [], 'items': [], 'more': 0,
            'notes': [], 'has_next': False, 'prev_cursor': None, 'next_cursor': None,
            'empty': '報告できる解析済みページはありません。未解析・結果不明の資料は完了後に確認してください。'}
    if not isinstance((cfg or {}).get('attachment_ocr'), dict) or cfg['attachment_ocr'].get('enabled') is not True:
        view['empty'] = 'OCRは無効です。'
        return view
    if not patient_scope_valid(db, project_id):
        view['empty'] = 'この患者の添付資料は確認できません。'
        return view
    result = attachment_report_reader.read_page(db, project_id, message_ids, cfg=cfg,
                                                cursor=cursor, limit=MEDS_PAGE_SIZE)
    view.update({key: result[key] for key in ('prev_cursor', 'next_cursor')})
    view['has_next'] = result['next_cursor'] is not None
    view['head'] = ['添付の解析ページ（抽出結果が0件のページを含む）']
    for source in result['sources']:
        ref = {'message_id': source['parent_message_id'], 'artifact_id': source['extraction_artifact_id'],
               'source_key': source['source_key'], 'attachment_id': source['attachment_id'], 'page': source['page']}
        where = f"親投稿 #{ref['message_id']} · 添付 #{ref['attachment_id']} · {ref['page']}ページ"
        quote = source['body_text'].strip()
        view['items'].append({'project_id': project_id,
            'text': where + '\n原文（先頭300字）: ' + quote[:300] + ('…' if len(quote) > 300 else '')})
        if report_refs is not None:
            report_refs.append(ref)
    for excluded in result.get('excluded_documents', []):
        view['items'].append({'project_id': project_id, 'text':
            f"親投稿 #{excluded['parent_message_id']} · 添付 #{excluded['attachment_id']}\n"
            "表構造を検証できず、設定によりOCR採用対象から除外。原本内容は未評価です。\n"
            + '原本の投稿: ' + excluded['original_project_url']})
    view['notes'] = ['該当ページの「誤りを報告」から、見落しを含む解析の訂正を依頼できます。原文・元画像は変更しません。']
    if result.get('original_pruned'):
        view['notes'].append(f"原本未取得の添付 {result['original_pruned']}件")
    if result.get('tables_unrecovered'):
        view['notes'].append(f"読み取れなかった表 {result['tables_unrecovered']}件（文字記録に含まれていません。原本を確認してください）")
    if result['limited'] or result['pending']:
        view['notes'].append(f"点検未完了・今回の確認範囲に未解析 {result['pending']}件"
                             + ('。続きのページで確認してください。' if result['limited'] else '。'))
    return view


def meds_view(db, project_id, message_id, *, can_report=False,
              can_search=False, page=0, cfg=None, report_refs=None) -> dict:
    """💊 one post's medication mentions — the card's own 薬剤 selection
    (structured_view) with each mention's current dictionary candidate.
    Read-only: nothing here confirms a prescription."""
    name = patient_label(db, project_id)
    title = f"💊 {name} — 選択した投稿の薬剤"
    row = db.execute("SELECT project_id,posted_at,profession FROM messages "
                     "WHERE message_id=?", (message_id,)).fetchone()
    if row is None or row["project_id"] != project_id:
        return {"title": title, "head": [], "items": [], "more": 0,
                "empty": "この投稿の薬剤情報を確認できません（削除・移動の可能性）。",
                "notes": []}
    attachment_refs = []
    meds, unverified = structured_view.medication_entries(db, message_id, cfg=cfg, report_refs=attachment_refs)
    dictionary, dictionary_state = drug_map.active_dictionary(db, cfg) if cfg is not None else (None, "inactive")
    if dictionary is not None and not dictionary.approved:
        dictionary, dictionary_state = None, "inactive"
    active = dictionary is not None if cfg is not None else drug_search_available(db)
    if cfg is not None:
        # Live actions supply cfg; discard stale annotations before every
        # candidate label, detail and dictionary-version display.
        def current(ref):
            if (dictionary is None or not isinstance(ref, dict)
                    or ref.get("dict_id") != dictionary.dict_id
                    or ref.get("dict_sha256") != dictionary.sha256
                    or ref.get("resolver_version") != drug_map.RESOLVER_VERSION
                    or type(ref.get("i")) is not int or not drug_map.valid_text(ref.get("name"))):
                return None
            try:
                expected = dictionary.resolve(ref["name"], ref["i"])
                if (ref.get("status") != expected["status"]
                        or json.dumps(ref.get("cands"), sort_keys=True, allow_nan=False)
                        != json.dumps(expected["cands"], sort_keys=True, allow_nan=False)):
                    return None
            except (ValueError, TypeError, KeyError, RuntimeError, OSError, RecursionError):
                return None
            return ref
        meds = [(text, ref if structured_view.dictionary_unmatched(ref) else current(ref)) for text, ref in meds]
        unverified = [(text, ref if structured_view.dictionary_unmatched(ref) else current(ref))
                      for text, ref in unverified]
    refs = [ref for _, ref in meds + unverified if ref and not structured_view.dictionary_unmatched(ref)]
    head = [f"{posted_time_label(row['posted_at'])} "
            f"{inline_text(row['profession'], 20) or '職種不明'}の投稿 — "
            f"{len(meds) + len(unverified)}件"]
    attachment_pending = False
    if isinstance((cfg or {}).get('attachment_ocr'), dict) and cfg['attachment_ocr'].get('enabled') is True:
        from mcs_queries import attachment_ocr_coverage
        attachment_pending = not attachment_ocr_coverage(db, project_id, cfg, mid=message_id)['complete']
        if attachment_pending:
            head.append('添付資料の薬剤解析は未完了です')
    if refs:
        head.append("辞書の候補はすべて未確認です")
    elif not active:
        # the reason needs cfg; without it the old generic wording stays
        head.append(_DICTIONARY_STATE[
            dictionary_state])
    entries = [(text, ref, label)
               for group, label in ((meds, ""), (unverified, "（未確認）"))
               for text, ref in group]
    pages = max(1, (len(entries) + MEDS_PAGE_SIZE - 1) // MEDS_PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    items = [{"project_id": project_id,
              "text": f"・{inline_text(text, 120)}{label}"
                      f"{_candidate_line(ref, active)}"
                      f"{_medication_reference_lines(ref, dictionary)}"}
             for text, ref, label in entries[page * MEDS_PAGE_SIZE:(page + 1) * MEDS_PAGE_SIZE]]
    if report_refs is not None:
        visible = {text for text, _, _ in entries[page * MEDS_PAGE_SIZE:(page + 1) * MEDS_PAGE_SIZE]}
        report_refs.extend({key: value for key, value in ref.items() if key != 'mentions'}
                           for ref in attachment_refs if visible.intersection(ref['mentions']))
    notes = []
    if attachment_refs:
        notes.append("添付の誤りは、対象ページの「誤りを報告」から報告してください。")
    if refs:
        notes.append(f"辞書 {refs[0]['dict_id']}@{refs[0]['dict_sha256'][:8]}")
    if can_search:
        notes.append("候補の名称・別名は「薬剤を検索」で確認できます。")
    if can_report:
        notes.append("投稿本文の抽出の誤りは「誤りを報告」→「薬」から報告できます。")
    if pages > 1:
        head.append(f"薬剤 {page + 1}/{pages}ページ（全{len(entries)}件）")
    return {"title": title, "head": head,
            "items": items,
            "more": 0, "page": page, "pages": pages,
            "empty": "添付資料の解析待ちです。" if attachment_pending else "この投稿から抽出された薬剤はありません。", "notes": notes}


def drug_search_view(db, cfg, project_id, query) -> dict:
    """💊 reference search over the active approved dictionary (names,
    aliases, codes). Never resolves, annotates or changes anything."""
    shown_query = inline_text(query, 40)
    title = f"💊 薬剤の検索 — 「{shown_query}」"
    base = {"title": title, "head": [], "items": [], "more": 0,
            "notes": []}
    dictionary, state = drug_map.active_dictionary(db, cfg)
    if dictionary is None:
        return {**base, "empty": _DICTIONARY_STATE[state]}
    try:
        found = dictionary.search(str(query or ""), limit=SEARCH_HITS)
    except ValueError:
        return {**base, "empty": "検索する薬名を入力してください。"}
    items = []
    for item in found["items"]:
        text = (f"・{inline_text(item['display'], 60)}"
                f"（{DRUG_KIND_JA.get(item['kind'], item['kind'])}・"
                f"{inline_text(item['id'], 20)}）")
        aliases = [a for a in item["matching_aliases"] if a != item["display"]]
        if aliases:
            rest = item["matching_alias_count"] - min(3, len(aliases)) \
                - (item["display"] in item["matching_aliases"])
            text += ("\n　一致した別名: " + "、".join(inline_text(a, 40) for a in aliases[:3])
                     + (f" 他{rest}件" if rest > 0 else ""))
        items.append({"project_id": project_id, "text": text})
    return {**base,
            "head": [f"{found['total']}件（名称・別名・コードの部分一致）",
                     f"辞書 {found['dictionary']['id']}@"
                     f"{found['dictionary']['sha256'][:8]}"],
            "items": items, "more": max(0, found["total"] - len(items)),
            "empty": "一致する候補はありません。一般名・製品名など別の表記でも試してください。",
            "notes": []}


CONTEXT_SECTIONS = {
    "background": "患者さんの全体像", "changes": "前回から変わったこと",
    "replies": "連絡・返答の確認", "previsit": "訪問前の確認ノート",
    "timeline": "経過タイムライン", "care_events": "出来事の記録", "observations": "検査・観測の記録", "measurements": "測定値の原文記録", "discrepancies": "記録の食い違い",
    "handoff": "引継ぎ用の記録", "transition_course": "退院・移行時の経過",
}
from patient_context_view import ROLE_LABELS as CONTEXT_ROLES  # noqa: E402 - one role source


CONTEXT_PAGE_SIZE = 8
DISCOVERY_LABELS = (("new_report", "新しい報告"), ("edited", "訂正された報告"),
                    ("retrospective", "後から取得した記録"), ("backfill_found", "過去記録から追加発見"))
_PARTICIPANTS_SHOWN = 4
def _care_event_patient_label(db, project_id):
    """Only materialize a bounded, valid text label from the authorized snapshot."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(patients)")}
    if "patient_name" not in columns:
        return "患者"
    identity = notify_render.project_identity(db, project_id, bounded_patient=True)
    if identity is None:
        return "患者"
    if identity["group"]:
        return inline_text(identity["group_name"], 30) or f"project {project_id}"
    if identity["patient_name"] is None:
        return "患者"
    return inline_text(identity["patient_name"].strip(), 30) or f"project {project_id}"


def _bare_quote(text: str, category) -> str:
    """The quote without its own heading when the group already shows it
    (「服薬管理：…」 under ■ 服薬管理); the wording after the heading is kept.
    A sub-heading that says more than the group heading (残薬, 副作用歴) stays."""
    heading = LABELS.get(category, (category,))[0]
    for label in sorted(LABELS.get(category, ()), key=len, reverse=True):
        if not (label in heading or heading in label):
            continue
        m = re.match(rf"\s*{re.escape(label)}\s*[:：]\s*", text)
        if m and text[m.end():].strip():
            return text[m.end():]
    return text


def _stamp_time(at, now) -> str:
    """MM/DD HH:MM, with the year only when it is not the year of ``now``."""
    year = datetime.fromtimestamp(now, JST).year if isinstance(now, (int, float)) else None
    return at.strftime(("%m/%d" if at.year == year else "%Y/%m/%d") + " %H:%M")


def analysis_incomplete(ev) -> bool:
    """Whether the patient's analysis is unfinished, so an empty or small patient-context view is a lower bound."""
    inference = ev["coverage"].get("inference") or {}
    return bool(inference) and not inference.get("complete")


def context_status_lines(db, project_id, ev, *, now=None, history=True) -> list[str]:
    """How complete a patient-context reading is: reflection time, history acquisition (``history``),
    analysis and source coverage — the status lines every patient-context view ends with."""
    status = []
    context_coverage = ev["coverage"].get("context") or ev["coverage"].get("nightly") or {}
    if ev.get("as_of"):
        status.append("患者コンテキストの反映時点: " + _stamp_time(datetime.fromtimestamp(ev["as_of"], JST), now))
    if history:
        status.append(_coverage_line(db, project_id))
    inference = ev["coverage"].get("inference") or {}
    if analysis_incomplete(ev):
        sources = inference.get("sources") or {}
        status.append(f"解析未完了: 未解析 {sources.get('pending', 0)}件 / 保留 {sources.get('held', 0)}件 / "
                      f"解析失敗 {sources.get('failed', 0)}件 / 本文不完全 {sources.get('incomplete', 0)}件")
        # every coverage state has wording; an unrecognised one is shown as unknown, never dropped
        status.append(patient_context_status.status_text(inference.get("status")))
        gap = (inference.get("dependencies") or {}).get("coverage")
        if inference.get("status") == "dependency_gap" and isinstance(gap, dict) and all(
                type(gap.get(key)) is int and gap[key] >= 0 for key in ("terminal", "repairable")):
            status.append(f"根拠不足の内訳: 復元できない記録 {gap['terminal']}件 / 原本の再点検待ち {gap['repairable']}件"
                          + ("（復元できない記録があるため、再点検だけでは解消しません）"
                             if gap["terminal"] and gap["repairable"] else ""))
    if context_coverage:
        status.append(f"取込済み {context_coverage.get('fetched', 0)}件 / 点検済み {context_coverage.get('analyzed', 0)}件 / 未点検 {context_coverage.get('unscanned', 0)}件 / 本文未取得・不完全 {context_coverage.get('incomplete', 0)}件")
        status.append(f"原文に対応する引用 {context_coverage.get('evidence_supported', 0)} / {context_coverage.get('evidence_total', 0)}件")
        status.append(f"まとめ未反映 {context_coverage.get('unreflected', 0)}件")
        attachments = context_coverage.get("attachments") or {}
        if attachments.get("count"):
            processing = attachments.get("processing") or {}
            analysis = attachments.get("analysis")
            state = "解析状況不明"
            if processing.get("mode") == "off":
                state = "OCR無効・内容未点検"
            elif processing.get("mode") == "invalid":
                state = "OCR設定不正・解析状況不明"
            elif analysis == "complete":
                state = "内容の点検完了"
            elif analysis == "partial":
                state = (f"内容の点検済み {attachments.get('analyzed', 0)}ページ / "
                         f"未点検 {attachments.get('unscanned', 0)}ページ")
            if processing.get("mode") == "on":
                state += f"・OCR文字起こし完了 {processing.get('ocr_complete', 0)}件"
                pruned = processing.get("original_pruned")
                if type(pruned) is int and pruned > 0:
                    # Settled as not obtained, never as reviewed: say so beside the completion.
                    state += f"・原本未取得 {pruned}件"
                tables = processing.get("tables_unrecovered")
                if type(tables) is int and tables > 0:
                    state += f"・読み取れなかった表 {tables}件"
            status.append(f"添付 {attachments['count']}件（{state}）")
    return status


def patient_context_list(db, project_id, section, *, cfg, since, now, role="", page=0, first_view=False,
                         intervention_history=False, intervention_cursor=None, measurement=None,
                         keep_message_id=False, since_label="前回の表示依頼"):
    """``keep_message_id`` keeps each row's source post id for a reader that links rows to posts; chat cards drop it.
    ``since_label`` names what ``since`` is in the 前回から変わったこと header."""
    if section == "measurements":
        return _measurement_list(db, project_id, measurement)
    if section not in ("care_events", "background", "timeline", "previsit"):
        return _patient_context_list(db, project_id, section, cfg=cfg, since=since, now=now,
                                     role=role, page=page, first_view=first_view, intervention_history=intervention_history,
                                     intervention_cursor=intervention_cursor, keep_message_id=keep_message_id,
                                     since_label=since_label)
    # Coverage, source references and the final rendered labels share the same snapshot.
    db.execute("SAVEPOINT care_event_notification")
    try:
        result = _patient_context_list(db, project_id, section, cfg=cfg, since=since, now=now,
                                       role=role, page=page, first_view=first_view, intervention_history=intervention_history,
                                       intervention_cursor=intervention_cursor, keep_message_id=keep_message_id,
                                     since_label=since_label)
    except BaseException:
        try:
            db.execute("RELEASE care_event_notification")
        except sqlite3.Error:
            pass
        raise
    else:
        db.execute("RELEASE care_event_notification")
        return result


def _measurement_list(db, project_id, measurement):
    """Render only the prepared page; patient scope is still checked by the caller."""
    import measurement_reader

    if not measurement_reader.patient_scope_valid(db, project_id):
        return {"title": "測定値の原文記録", "layout": "patient_context",
                "head": [], "items": [], "notes": [],
                "empty": "この記録を確認できません。", "page": 0, "pages": 1}
    page = measurement if isinstance(measurement, dict) and measurement.get("project_id") == project_id else {}
    rows = []
    labels = {"bt": "体温", "hr": "脈拍", "rr": "呼吸数", "sbp": "収縮期血圧",
              "dbp": "拡張期血圧", "spo2": "SpO₂", "bs": "血糖"}
    for item in page.get("items") or []:
        if not isinstance(item, dict) or item.get("project_id") != project_id:
            continue
        name = item.get("name") or labels.get(item.get("key"), item.get("key")) or "測定値"
        value = str(item.get("value"))
        unit = item.get("unit") or ""
        condition = item.get("condition")
        text = f"{name}: {value} {unit}".strip() + (f"（{condition}）" if condition else "")
        day = item.get("measured_on") or "測定日未確認"
        posted = item.get("posted_at") or "投稿日時未確認"
        rows.append({"group": "原文の測定値", "project_id": project_id, "quotes": [text],
                     "text": text, "source": f"測定日 {day} · 投稿 {posted}",
                     "date": "", "source_rest": f"測定日 {day} · 投稿 {posted}"})
    reasons = {"source_relation_unconfirmed": "この投稿の訂正・内容を確認できません。",
               "source_unverified": "この投稿の原文を確認できません。",
               "resource_limit": "この投稿は読取り上限のため確認できません。",
               "unsupported_dependency": "この投稿の解析結果を確認できません。",
               "source_changed": "記録が変更されました。もう一度開いてください。",
               "observations_unavailable": "この投稿に表示できる測定値は確認できません。"}
    note = reasons.get(page.get("reason"), "この投稿の測定値を確認できません。")
    return {"title": f"{_care_event_patient_label(db, project_id)} — 測定値の原文記録",
            "layout": "patient_context", "head": ["この投稿の記載。別投稿の訂正・最新性は未確認"],
            "items": rows, "notes": [], "empty": note, "page": 0, "pages": 1}


def _patient_context_list(db, project_id, section, *, cfg, since, now, role="", page=0, first_view=False,
                          intervention_history=False, intervention_cursor=None, keep_message_id=False,
                          since_label="前回の表示依頼"):
    """Private patient-context views as source-bound rows: each row keeps the original
    quotes and one compact source line (when · who · which post); consecutive items of
    one post in one group share that line. Every row carries project_id so the
    transports' scope filter keeps them."""
    import patient_context_view as views
    ev = {"coverage": {}} if section == "care_events" else views.evidence(db, project_id, cfg=cfg)
    care = views.care_events(db, project_id, cfg=cfg) if section in (
        "background", "timeline", "previsit") else None
    rows, head = [], []
    year = datetime.fromtimestamp(now, JST).year if isinstance(now, (int, float)) else None

    def stamp(at):   # the day is enough to find the post; the year only when it is not this year
        return at.strftime("%m/%d" if at.year == year else "%Y/%m/%d")

    def stamp_time(at):
        return stamp(at) + at.strftime(" %H:%M")

    def posted_at(item):   # the post time from posted_at_ts, else from an ISO 'at'; None when neither
        ts = item.get("posted_at_ts")
        if isinstance(ts, (int, float)):
            try:
                return datetime.fromtimestamp(ts, JST)
            except (ValueError, OverflowError, OSError):
                return None
        try:
            at = datetime.fromisoformat(str(item.get("at")))
        except ValueError:     # e.g. 「削除を確認 …」 passes through unchanged
            return None
        return at.astimezone(JST) if at.tzinfo else at

    def when(item):
        at = posted_at(item)
        return stamp(at) if at else (item.get("at") or "投稿日時未確認")

    def posted(text):  # an ISO posted_at as stored, in the same short form
        try:
            at = datetime.fromisoformat(str(text))
        except ValueError:
            return "日時未確認"
        return stamp(at.astimezone(JST) if at.tzinfo else at)

    room = project_url(project_id)

    def source_of(item):
        """(date, rest, link): short provenance — the date (a link to the patient's MCS room
        where the transport can show one), the profession (the name only when there is
        none; names are listed once in the 関係者 line) and the post number."""
        ocr = item.get("source") == "attachment_ocr"
        karte = item.get("source") == "karte_summary"
        ocr_current = False
        if ocr:
            parent, attachment, page = (item.get(key) for key in ("parent_message_id", "attachment_id", "page"))
            ocr_current = all(type(value) is int and value > 0 for value in (parent, attachment, page))
            where = f"親投稿 #{parent} · 添付 #{attachment} · {page}ページ" if ocr_current else "添付資料"
        else:
            where = ("旧連携サマリー" if item.get("historical") else "連携サマリー") if karte else f"#{item.get('message_id', '?')}"
        rest = " ".join(v for v in (str(item.get("profession") or item.get("sender") or ""), where) if v)
        if item.get("event_date_text"):
            label = {"measured_on": "測定日の記載", "observed_on": "観察日の記載",
                     "onset": "発症日の記載", "last_confirmed_on": "最終確認日の記載",
                     "referral_event": "出来事の記載", "pump_measurement": "測定日の記載（候補）"}.get(
                         item.get("event_date_kind"), "時点の記載")
            rest += f" · {label}: {item['event_date_text']}"
        partial = item.get("extraction_partial")
        if isinstance(partial, dict):
            remaining = partial.get("remaining_hint_candidates")
            count = f"候補{remaining}件" if type(remaining) is int else "件数不明"
            rest += f" · 確認できなかった項目があります（{count}）"
        if ocr:
            date = item.get("event_date_text") if item.get("event_date_kind") in ("referral_event", "pump_measurement") else None
            return date or "文書日時未確認", rest, room if ocr_current else None
        dated = posted_at(item) is not None
        date = "更新日時未確認" if karte and not dated else when(item)
        return date, rest, (room if dated and not karte else None)

    def add(items, group, category=None):
        for item in items:
            bucket = {"current": "現在の記録", "history": "履歴", "plan": "予定・条件",
                      "conflict": "記録の不一致", "unknown": "時点・関係未確認"}.get(item.get("view_bucket"))
            item_group = f"{group} · {bucket}" if group and bucket else bucket or group
            quote = str(item.get("quote") or item.get("text") or "")
            if category:
                quote = _bare_quote(quote, category)
            quotes = [q for q in (quote, item.get("reply")) if q]
            events = item.get("reply_events") or []
            if events:
                labels = []
                for event in events[-20:]:
                    try:
                        event_time = posted_at(event)
                    except (TypeError, ValueError, OverflowError, OSError):
                        event_time = None
                    label = REPLY_LABELS.get(event.get("reply_state"), "内容未確認")
                    labels.append(f"{stamp_time(event_time) if event_time else '日時未確認'} {label}"
                                  + ("（同時刻）" if event.get("same_time_unordered") else ""))
                if len(events) > 20:
                    labels.append(f"他{len(events) - 20}件")
                quotes.append("返信の記録: " + " / ".join(labels))
            date, rest, link = source_of(item)
            source = f"{date} {rest}".strip()
            last = rows[-1] if rows else None
            if (last and last["group"] == item_group and last.get("message_id") == item.get("message_id")
                    and last.get("source_key") == item.get("source_key")
                    and last["source"] == source and quotes and not item.get("reply")):
                # same post, same group: one source line; each mention of one
                # post carries the same body, so keep each quote once
                last["quotes"] += [q for q in quotes if q not in last["quotes"]]
            else:
                rows.append({"group": item_group, "project_id": project_id, "message_id": item.get("message_id"),
                             "source_key": item.get("source_key"),
                             **{key: item[key] for key in ("parent_message_id", "attachment_id", "page", "source_artifact_id") if key in item},
                             "quotes": quotes, "source": source, "date": date, "source_rest": rest,
                             **({"url": link} if link else {})})

    def add_deleted(items):
        add([{"message_id": d["message_id"], "at": "削除を確認 " + stamp_time(datetime.fromtimestamp(
            d["observed_at"], JST))} for d in items], "削除された記録")

    if section == "background":
        view = views.role_order(views.background(ev), role)
        facts = {fact["id"]: fact for fact in ev.get("context_facts", ev.get("nightly_facts", []))}
        add(views.allergy_posted_records(db, ev), "アレルギー · 投稿時点の記載", "allergies")
        for sentence in view["summary"]:
            add([facts[key] for key in sentence["fact_ids"] if key in facts], "患者コンテキスト")
        for group in view["sections"]:
            add(group["items"], views.SECTION_LABELS.get(group["category"], (group["category"],))[0],
                group["category"])
        # posters' own profession/name/organization, as recorded on their posts
        posters = views.participants(db, project_id)
        names = []
        for who in posters["items"]:
            text = " ".join(v for v in (who["profession"], who["name"]) if v)
            names.append(text)
            text += f"／{who['organization']}" if who["organization"] else ""
            rows.append({"group": "関係者・事業者（投稿者から取得）", "project_id": project_id,
                         "quotes": [text], "source": f"投稿{who['messages']}件 · 最終投稿 "
                         + (posted(who["last_seen"]) if who["last_seen"] else "日時未確認")})
        if names:
            rest = len(names) - _PARTICIPANTS_SHOWN
            head.append("関係者: " + "／".join(names[:_PARTICIPANTS_SHOWN]) + (f"（他{rest}名）" if rest > 0 else ""))
        order = f"表示順: {CONTEXT_ROLES[role]}"
        if not role and posters["roles"]:
            order += "（候補: " + "／".join(CONTEXT_ROLES[r] for r in posters["roles"]) + "）"
        head.append(order)
    elif section == "changes":
        view = views.changes(db, ev, since)
        stamped = stamp_time(datetime.fromtimestamp(since, JST)) if since else None
        head.append("初回（直近7日）: " + stamped + "から" if first_view and stamped
                    else f"{since_label}: " + (stamped or "初回"))
        for key, label in DISCOVERY_LABELS:
            add(view["by_discovery"].get(key, []), label)
        # a deleted post shows only when its deletion was observed, never its old text
        add_deleted(view["by_discovery"]["deleted"])
    elif section in ("previsit", "handoff"):
        if section == "previsit":
            view = (views.previsit(db, ev, now, intervention_history=True,
                                   intervention_cursor=intervention_cursor)
                    if intervention_history else views.previsit(db, ev, now))
        else:
            view = views.handoff(db, ev)
        recent = view.get("recent", {})
        labels = dict(DISCOVERY_LABELS)
        for kind, items in recent.items():
            if kind == "deleted":
                add_deleted(items)
            else:
                add(items, labels.get(kind, "最近の記録"))
        add(view["written_checks"], "原文に書かれた確認事項")
        # the heading already says 返答が見つからない; each row need not repeat it
        add([{**r, "reply": None} for r in view["unanswered"]], "返答が見つからない記録")
        add([{**r, "reply": None} for r in view.get("reply_unknown", [])], "返答の確認ができない記録（評価未取得）")
        if section == "previsit":
            schedule = view["interventions"]
            records = schedule["records"]
            ids = [record["message_id"] for record in records if record.get("message_id") is not None]
            times = {row[0]: row[1] for row in db.execute(
                "SELECT message_id,posted_at_ts FROM messages WHERE project_id=? "
                "AND message_id IN (SELECT value FROM json_each(?))", (project_id, json.dumps(ids)))}
            try:
                today = datetime.fromtimestamp(now, JST).date().isoformat()
            except (TypeError, ValueError, OverflowError, OSError):
                today = None
            cancellation_days = {(record.get("role"), record.get("target_day")) for record in records
                                 if record.get("project_id") == project_id
                                 and record.get("state") == "cancelled"
                                 and record.get("date_basis") == "cancelled_intervention"
                                 and isinstance(record.get("role"), str)
                                 and isinstance(record.get("target_day"), str)}
            groups = {"future": [], "date_unknown": [], "schedule_mention": [], "other": [], "unknown": []}
            for record in records:
                day = record.get("event_day")
                key = ("schedule_mention" if record["state"] == "schedule_mention_unconfirmed" else
                       "date_unknown" if record["state"] == "planned_date_unknown" else
                       "unknown" if record["state"] == "unknown" or today is None else
                       "future" if record["state"] == "planned" and day and day >= today else "other")
                row = {**record, "posted_at_ts": times.get(record.get("message_id"))}
                if key == "unknown":
                    # A partial quote could omit a preceding negation or correction.
                    row.update(quote=None, text="介入に関する記載あり（内容未確認）")
                elif (key == "future" and record.get("project_id") == project_id
                      and (record.get("role"), day) in cancellation_days):
                    # Same role/day is a cue for review, not a link or a cancellation of this plan.
                    row["reply"] = "同じ職種・同じ日の取消記録あり（対応未確認）"
                groups[key].append(row)
            # A source id is only a stable tie-break, not proof of event order.
            groups["future"].sort(key=lambda row: (row["event_day"], row.get("role_text") or "",
                                                   -row["message_id"]))
            if groups["future"]:
                head.append(("介入予定の記載: この範囲を日付順" if intervention_history
                             else "介入予定の記載: 日付順") + "（同日は職種順、同じ職種は投稿番号の降順）")
            add(groups["future"], "今後の介入予定の記載（変更未照合）")
            add(groups["date_unknown"], "介入予定の記載（日付未確認・変更未照合）")
            add(groups["schedule_mention"], "予定に関する記載（対象・日付・担当未確認、変更未照合）")
            add(groups["other"], "介入に関する記載（変更未照合）")
            add(groups["unknown"], "介入に関する記載（内容未確認）")
            coverage = schedule["coverage"]
            if coverage["state"] == "observed":
                head.append(f"介入の記載: 投稿番号の降順で{coverage['messages_examined']}件を対象に走査。"
                            "定型の記載のみ対象、別投稿による変更は未照合")
                incomplete = coverage["incomplete"] + coverage["invalid_source"] + coverage["oversize"]
                if incomplete:
                    head.append(f"介入の記載: 本文を確認できない投稿 {incomplete}件")
                if coverage["deleted"]:
                    head.append(f"介入の記載: 削除済みの投稿 {coverage['deleted']}件")
                if coverage.get("truncated") or coverage["records_truncated"]:
                    head.append("介入の記載: 表示対象を一部に限定")
                if coverage["fetch_state"] != "complete" or coverage["source_complete"] is not True:
                    head.append("介入の記載: 履歴の取得完了は未確認")
                if intervention_history:
                    head.append("介入の履歴: ページごとに原文を確認。ページ間の変更は未照合")
            else:
                head.append("介入の記載: 対象範囲を確認できません")
        if view.get("next_planned"):
            head.append("記録上の予定: " + view["next_planned"])
    elif section == "care_events":
        view = views.care_events(db, project_id, cfg=cfg)
        coverage = view["coverage"]
        head.append("出来事の日付順（日付未確認は後に表示）。投稿間の関係は未照合")
        if coverage["state"] == "observed":
            head.append(f"投稿番号の降順で{coverage['examined']}件を確認（1回最大{coverage['limit']}件）")
            if not coverage["source_complete"]:
                head.append("未取得・未解析・添付・対象上限などのため、全履歴の確認は未完了")
            if coverage["truncated"] or coverage["event_truncated"]:
                head.append("対象範囲を一部に限定しています")
            if coverage["date_unknown"]:
                head.append(f"出来事の日付未確認 {coverage['date_unknown']}件")
        else:
            head.append("出来事の対象範囲を確認できません")
        for event in view["items"]:
            day = (event.get("event_day") if not event.get("date_uncertain") else None) or "日付未確認"
            add([{**event, "event_date_text": day}], "出来事の記録")
    elif section == "observations":
        view = views.observations(db, ev, cfg=cfg)
        has_ocr = any(item.get('source') == 'attachment_ocr' for item in ev.get('items') or [])
        head.append("原文の検査・観測値を項目別に表示（添付を含む系列は明示日付順）" if has_ocr else
                    "原文に記載された検査・観測値を項目ごとに投稿順で表示")
        checks = view["source_checks"]
        unit = '原資料' if has_ocr else '投稿'
        head.append(f"原文照合: {checks['verified']} / {checks['eligible']}{unit}（1回最大50{unit}）")
        if checks["limited"] or checks["unavailable"]:
            head.append("原文の照合は一部のみ完了")
        for series in view["series"]:
            date_label = {"measured_on": "測定日", "observed_on": "観察日"}[series["event_date_kind"]]
            condition = series["condition"] if series["condition"] else "条件の記載なし"
            group = f"{series['name']} · {series['unit']} · {condition} · {date_label}の記載"
            for record in series["records"]:
                add([{**item, "event_date_kind": record["event_date_kind"],
                      "event_date_text": record["event_date_text"]} for item in record["items"]], group)
        for record in view["unconfirmed"]:
            add([{**ref, "text": "検査・観測の記載あり（対応未確認）"}
                 for ref in record["references"]], "対応未確認の記録")
    elif section == "discrepancies":
        view = views.discrepancies(ev, posters=views.participants(db, project_id)["items"])
        for group in view["items"]:
            label = {"time_unknown": "時点未確認", "differing_records": "異なる記載", "change_over_time": "時点の異なる記載",
                     "provider_not_posting": "投稿者に見当たらない事業者の記載"}[group["kind"]]
            if group["key"] in DETAIL_LABELS:   # which attribute (and drug/observation) differs
                label += " — " + DETAIL_LABELS[group["key"]][0]
                identity = "・".join(str(v) for v in group.get("identity") or [] if v)
                label += f"（{identity}）" if identity else ""
            add(group["records"], label)
    elif section == "transition_course":
        view = views.transition_course(ev)
        for group in view["items"]:
            day = when(group["anchor"])
            label = ("本人の移行実施の記録" if group["anchor_kind"] == "patient_current"
                     else "移行に関する記載")
            add(group.get("anchors") or [group["anchor"]], label)
            add(group["nearby"], f"{day}の前後14日の記録")
            if group["no_record"]:
                # a missing record is not an absent action: only a completed analysis (the same
                # condition as the empty-view note below) may say nothing was found
                found_all = (ev["coverage"].get("inference") or {}).get("complete") is True
                head.append(f"{day}の前後14日で"
                            + ("記載が見つかりません: " if found_all
                               else "記載の有無は未確認（解析・取得が未完了）: ")
                            + "・".join(views.SECTION_LABELS.get(k, (k,))[0] for k in group["no_record"]))
            elif group.get("no_record_unverified"):
                head.append(f"{day}の前後14日で記載の有無は未確認（未解析の投稿あり）")
    elif section == "timeline":
        from referral_document import HEADER_FIELDS
        documents, pumps = views.document_timelines(db, project_id, cfg=cfg)
        view = views.timeline(ev, documents=documents, pumps=pumps)
        add(view["items"], "")
        for item in view.get("document_events", []):
            add([item], "紹介状の記載（日付順）" if item["document_time_known"] else "紹介状の記載（時点不明）")
        for item in view.get("pump_events", []):
            add([item], "PCAの記載（未確認・日付順）" if item["document_time_known"] else "PCAの記載（未確認・時点不明）")
        for document in view.get("referral_documents", []):
            add([item for item in document["fields"] if item["field"] in HEADER_FIELDS], "紹介状の基本情報")
    else:
        view = views.replies(db, project_id) if section == "replies" else views.timeline(ev)
        # one group whose heading would only repeat the view title
        add(view["items"], "")
    if care is not None:
        labels = {
            "intervention_start": "介入開始", "intervention_pause": "介入中断",
            "intervention_resume": "介入再開", "intervention_end": "介入終了",
            "service_contract_start": "契約開始", "pre_discharge_conference": "退院前会議",
            "discharge_joint_guidance": "退院時共同指導", "care_team_conference": "担当者会議",
            "care_plan_change": "計画変更", "monitoring": "モニタリング",
            "care_need_certification_change": "介護認定変更", "respite": "レスパイト",
            "facility_entry": "施設入所", "facility_exit": "施設退所", "death": "死亡の記録",
            "acp_discussion": "ACPの話合い", "care_policy_change": "療養方針変更"}
        for event in care["items"]:
            detail = event.get("care_detail") or {}
            label = labels.get(detail.get("event_type"))
            if label:
                day = event.get("event_day") if not event.get("date_uncertain") else None
                add([{**event, "event_date_text": day or "日付未確認"}], f"介入・経過 · {label}")
        states = care["intervention_states"]
        for state in states["items"]:
            label = {"started": "開始", "paused": "中断", "resumed": "再開", "ended": "終了",
                     "unknown": "状態未確認"}[state["recorded_state"]]
            ref = state["references"][0]
            text = f"{state['facility']}／{state['profession']}／{state['service']}：{label}の記録（{state['event_day']}）"
            add([{**ref, "quote": text}], "記録上の介入状況")
        if not care["coverage"].get("source_complete"):
            head.append("介入・経過：未取得・未解析などにより、確認できた範囲を表示")
    for row in rows:
        if not keep_message_id:
            row.pop("message_id", None)
        # text transports: the source rides at the end of the last quote line, not on a line of its own
        tail = f"（{row['source']}）"
        row["text"] = ("\n".join(row["quotes"][:-1] + [row["quotes"][-1] + "　" + tail])
                       if row["quotes"] else tail)
    status = []   # how complete the record is: kept, but below the records instead of above them
    document_coverage = view.get("document_coverage")
    if document_coverage is not None:
        state = document_coverage.get("state")
        if state == "disabled":
            status.append("紹介状: OCR無効・内容未点検")
        elif state != "observed":
            status.append("紹介状: 解析状況不明")
        else:
            status.append(f"紹介状: 確認対象の添付 {document_coverage.get('attachments_examined', 0)}件 / "
                          f"紹介状 {document_coverage.get('documents', 0)}件 / "
                          f"未解析 {document_coverage.get('pending', 0)}件"
                          + (f" / 原本未取得 {document_coverage['original_pruned']}件"
                             if document_coverage.get('original_pruned') else "")
                          + (f" / 読み取れなかった表 {document_coverage['tables_unrecovered']}件"
                             if document_coverage.get('tables_unrecovered') else "")
                          + ("（表示上限あり）" if document_coverage.get("limited") else "")
                          + ("・点検未完了" if not document_coverage.get("complete") else ""))
    if document_coverage and document_coverage.get("policy_rejected"):
        status.append(f"設定によるOCR除外 {document_coverage['policy_rejected']}件・原本内容は未評価。"
                      + "原本の投稿: " + project_url(project_id))
    pump_coverage = view.get("pump_coverage") or {}
    if pump_coverage.get("documents"):
        status.append(f"PCA: {pump_coverage['documents']}資料・記載値は未確認"
                      + ("・点検未完了" if not pump_coverage.get("complete") else ""))
    status.extend(context_status_lines(db, project_id, ev, now=now, history=section != "care_events"))
    pages = max(1, -(-len(rows) // CONTEXT_PAGE_SIZE))
    page = min(page, pages - 1)
    if section == "care_events":
        name = (_care_event_patient_label(db, project_id)
                if view["coverage"]["state"] == "observed" else "患者")
    else:
        name = patient_label(db, project_id)
    title = f"{name} — {CONTEXT_SECTIONS[section]}"
    start = page * CONTEXT_PAGE_SIZE
    shown = rows[start:start + CONTEXT_PAGE_SIZE]
    if pages > 1:
        title += f"（{page + 1}/{pages}ページ）"
        head.append(f"全{len(rows)}件中 {start + 1}〜{start + len(shown)}件目")
        # a group carried over from the previous page says so in its heading
        carried = rows[start - 1]["group"] if start else None
        shown = [{**row, "group": f"{row['group']}（続き）"} if carried and row["group"] == carried else row
                 for row in shown]
    return {"title": title, "layout": "patient_context", "head": head,
            "items": shown,
            "notes": list(view.get("notes", [])) + status,
            "empty": ("出来事の記載の有無は確認できません"
                      if section == "care_events" and not view["coverage"].get("source_complete")
                      else "介入の記載の有無は確認できません"
                      if intervention_history
                      else "解析が完了していないため、該当する記録の有無は未確認です"
                      if analysis_incomplete(ev) else "この範囲で該当する記録は見つかりません"),
            "page": page, "pages": pages,
            **({"intervention_next_cursor": view["interventions"]["next_cursor"]}
               if section == "previsit" and intervention_history else {})}

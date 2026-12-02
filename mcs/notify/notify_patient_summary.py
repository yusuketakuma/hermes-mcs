"""通知カードの患者サマリー本文と取得範囲の説明行を組み立てる。"""
from __future__ import annotations

import json
import sqlite3
from local_chat_vocabulary import ACQUISITION_STATES
from clinical_display import vital_line
from drug_map import candidate_note
from rollup import current_cached_refs
from mcs_queries import karte_summary_block, karte_summary_bound
from patient_context import DETAIL_LABELS, LABELS, context_items, extract_context, pharmacy_state_items
from mcs_queries import incomplete_reply_roots
from notify_card_footer import today_jst
from notify_card_identity import inline_text, mmdd, project_display_name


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
                     "failed": ACQUISITION_STATES["fetch_failed"], "stale": "古い・定義変更あり"}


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

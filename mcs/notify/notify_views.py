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
from datetime import datetime

from patient_context import DETAIL_LABELS, LABELS
import patient_context_status
from mcs_contract import project_url
from mcs_queries import JST
import notify_card_identity
from notify_card_identity import inline_text, patient_label
from local_chat_vocabulary import FOLLOWUP_KINDS
from notify_patient_summary import REGISTERED_NAMES as REGISTERED_NAMES, REGISTERED_STATES as REGISTERED_STATES, REPLY_LABELS as REPLY_LABELS, _UNREAD as _UNREAD, _coverage_line as _coverage_line, _open_task_lines as _open_task_lines, _patient_context_lines as _patient_context_lines, _pharmacy_state_lines as _pharmacy_state_lines, _registered_clinical_lines as _registered_clinical_lines, _request_reply_lines as _request_reply_lines, fetch_reason_ja as fetch_reason_ja, karte_summary_status as karte_summary_status, patient_summary_text as patient_summary_text
from notify_task_views import ARCHIVED_MARK as ARCHIVED_MARK, OCR_SEARCH_SETTINGS_UNREADABLE as OCR_SEARCH_SETTINGS_UNREADABLE, SEARCH_HITS as SEARCH_HITS, SEARCH_SCOPE_UNAVAILABLE as SEARCH_SCOPE_UNAVAILABLE, SOURCE_SCOPE_UNAVAILABLE as SOURCE_SCOPE_UNAVAILABLE, UNACKED_WINDOW_S as UNACKED_WINDOW_S, _snippet as _snippet, assignee_matches as assignee_matches, my_tasks_view as my_tasks_view, patient_search_view as patient_search_view, unacked_view as unacked_view
from notify_drug_views import _DICTIONARY_STATE as _DICTIONARY_STATE, _candidate_line as _candidate_line, _medication_reference_lines as _medication_reference_lines, attachment_report_view as attachment_report_view, drug_search_available as drug_search_available, drug_search_view as drug_search_view, meds_view as meds_view


# ---------- ephemeral list views (📋 / 🗂 / 🔎) ----------------------------
# Each returns {"title", "head", "items", "more", "empty", "notes"}: items
# carry their project_id so the plugin drops projects outside its scope
# before rendering (the runner does not know the plugin's project list).


# ---------- 💊 薬剤を確認 / 薬剤を検索 (DM-1 / DM-2) ---------------------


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
    identity = notify_card_identity.project_identity(db, project_id, bounded_patient=True)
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
        # the heading already carries the state; each row need not repeat it
        add([{**r, "reply": None} for r in view["unanswered"]], FOLLOWUP_KINDS["unanswered"])
        add([{**r, "reply": None} for r in view.get("reply_unknown", [])], "返信の記録を確認できない記録（評価未取得）")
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
        view = views.transition_course(ev, db=db)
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

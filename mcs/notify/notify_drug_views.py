"""薬剤の確認・検索と添付報告の一覧表示を組み立てる。"""
from __future__ import annotations

import json
import structured_view
import drug_map
from drug_map import candidate_note
from notify_card_identity import posted_time_label, inline_text, patient_label
from notify_task_views import SEARCH_HITS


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

"""Attachment OCR display helpers for interactive notification cards."""
from __future__ import annotations

from notify_card_identity import inline_text
from notify_render_layout import SECTION_RULE


# Every state attachment_ocr.view / current reports; an unknown one says so instead of a wrong word.
OCR_STATE_LABELS = {"complete": "完了", "empty": "文字なし", "unprocessed": "未処理", "failed": "失敗",
                    "unsupported": "対応していない形式", "unavailable": "原本を取得できていないため作成できず",
                    "rejected_by_policy": "表の読み取りが不確かなため除外",
                    "original_pruned": "原本の保持期間が過ぎたため作成できず"}


def attachment_ocr_records(db, mid):
    """Read current OCR sources for this post without treating their text as metadata."""
    import attachment_ocr
    import attachment_extraction
    from mcs_util import load_config
    cfg = load_config()
    records = []
    for row in db.execute(
            "SELECT a.attachment_id,a.name,m.project_id FROM attachments a "
            "JOIN messages m ON m.message_id=a.message_id "
            "WHERE a.message_id=? AND m.body_state IS NOT 'deleted' ORDER BY a.attachment_id", (mid,)):
        doc = attachment_ocr.current(db, row["attachment_id"], project_id=row["project_id"])
        status = (doc if doc else attachment_ocr.view(
            db, row["attachment_id"], project_id=row["project_id"], cfg=cfg))
        # A pruned original without a current result stays hidden like an unprocessed one,
        # so its card source generation does not move when its state is reclassified.
        if not doc and (status["state"] in ("unprocessed", "unavailable") and not status.get("artifact_id")
                        or status.get("original_available") is False):
            continue
        analysis = []
        for page in doc['pages'] if doc else []:
            if not page['text'].strip():
                continue
            key = f"attachment_ocr:{doc['artifact_id']}:{page['page']}"
            result = attachment_extraction.current(db, row['project_id'], key, cfg=cfg)
            analysis.append((result['artifact_id'], result['result_hash'], result['stage'],
                             result['require_cloud'], result['ready']) if result else None)
        records.append({"attachment_id": row["attachment_id"], "name": row["name"],
                        "state": status["state"], "artifact_id": status.get("artifact_id"),
                        "text_hash": status.get("text_hash"), "pages": doc["pages"] if doc else [],
                        'analysis': analysis, **({'rejection': status} if status['state'] == 'rejected_by_policy' else {})})
    return records


def _ocr_label(record):
    return OCR_STATE_LABELS.get(record["state"], "状態不明")


def _ocr_unrecovered_label(record):
    import attachment_ocr
    count = attachment_ocr.tables_unrecovered(record["pages"])
    return f"（読み取れなかった表 {count}件）" if count else ""


def _ocr_analysis_label(record, *, legacy=False):
    pages = record['analysis']
    if not pages:
        return ''
    local = sum(value is not None for value in pages)
    local_label = '✓' if local == len(pages) else f'{local}/{len(pages)}'
    if legacy:
        cloud = sum(value is not None and value[2] == 'cloud' and value[4] for value in pages)
        cloud_label = ('待ち' if any(value is None for value in pages)
            else '?' if any(value[3] is None for value in pages)
            else '対象外' if all(value[3] is False for value in pages)
            else '✓' if cloud == len(pages) else f'{cloud}/{len(pages)}')
        return f'🖥 {local_label} · ☁ {cloud_label}'
    return f'🖥 {local_label}'


def original_post_text(db, mid, message, *, concise=False):
    """Keep the chat body intact and append separately labelled attachment text."""
    body = message["body_text"] or ("（本文なし）" if message["body_state"] in (None, "full")
                                    else "（本文未取得）")
    records = attachment_ocr_records(db, mid)
    if not records:
        return body
    sections = [body, SECTION_RULE, "📎 添付の文字起こし"]
    for record in records:
        name = inline_text(record["name"] or "添付ファイル", 120)
        sections.append(f"{name} · {_ocr_label(record)}{_ocr_unrecovered_label(record)} "
                        f"{_ocr_analysis_label(record)}".rstrip())
        if record.get("rejection"):
            sections.append("原本の投稿: " + record["rejection"]["original_project_url"])
        for page in record["pages"]:
            sections.extend([f"{page['page']}ページ", page["text"]])
            if page.get("tables_unrecovered"):
                sections.append((f"（表 {page['tables_unrecovered']}件 未読取。原本参照）" if concise else
                                 f"（このページの表 {page['tables_unrecovered']}件は読み取れなかったため含まれていません。"
                                 "原本を確認してください）"))
    return "\n".join(sections)


def _ocr_generations(db, mids):
    return {mid: [(r["attachment_id"], r["name"], r["artifact_id"], r["text_hash"], r["state"], r['analysis'],
                  *([r['rejection']] if r.get('rejection') else []))
                  for r in records]
            for mid in mids if (records := attachment_ocr_records(db, mid))}

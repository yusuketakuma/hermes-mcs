"""MCS snapshot 閲覧の qc ビュー（抽出チェック注記の集計と一覧）。"""
import json

from mcs_util import loads_dict

def _artifact_json(r):
    """meta/content decode for artifact view rows — a corrupt blob
    renders as empty meta / null content rather than breaking the
    whole listing."""
    meta = loads_dict(r["meta"]) or {}
    try:
        content = json.loads(r["content"])
    except (ValueError, TypeError, RecursionError):
        content = None
    if isinstance(content, dict):
        content.pop("__mcs_internal_proof_v1", None)
    return meta, content


def qc(view, pid, mid, limit, cursor, needs_confirmation=False):
    """extract_qc annotation view — Jev quality control over v2
    extractions. Verdicts are annotations only: they never modified
    the extraction they describe. Without --message-id: aggregate
    counts plus a paginated list of messages whose QC flagged at
    least one item or could not run; each row reports the automatic
    QC re-extractions behind its extraction and which automatic step
    still applies (local re-extract pending, cloud re-extract pending,
    or confirmation candidate; ``--needs-confirmation`` lists only the
    candidates). With --message-id: the full per-item verdicts for that
    message (``--needs-confirmation`` is rejected there)."""
    import extract_llm
    from extraction_predicates import current_qc_pred, json_or_null, qc_source_id
    from medication_queries import JSON_OBJECT_SQL
    from semantic_qc import QC_REALTIME_MAX_AGE_S, qc_scope_sql
    version = extract_llm.EXTRACT_VERSION
    if mid is not None:
        msg = view._message(pid, mid)
        source = view.db.execute(
            f"SELECT {qc_source_id(version=version)} FROM messages m "
            "WHERE m.project_id=? AND m.message_id=?", (pid, mid)).fetchone()
        source_id = source[0] if source else None
        rows = []
        for r in view.db.execute(
                "SELECT artifact_id,content,meta,model,created_at "
                "FROM artifacts WHERE kind='extract_qc' AND "
                "message_id=? AND project_id=? "
                "ORDER BY artifact_id DESC LIMIT 10", (mid, pid)):
            meta, content = _artifact_json(r)
            rows.append({"artifact_id": r["artifact_id"],
                         "model": r["model"], "meta": meta,
                         "content": content,
                         "current": source_id is not None
                             and meta.get("hash") == msg["content_hash"]
                             and meta.get("extract_version") == version
                             and meta.get("source_artifact_id") == source_id,
                         "created_at": r["created_at"]})
        return {"message": msg, "qc": rows}
    cur = ("a.kind='extract_qc' AND m.project_id=? "
           + current_qc_pred(version=version))
    content = json_or_null("a.content")
    # A non-array container is one unknown item, whatever its keys.
    items = (f"CASE WHEN json_type({content},'$.items') IS NULL THEN '[]' "
             f"WHEN json_type({content},'$.items')='array' "
             f"THEN json_extract({content},'$.items') ELSE '[null]' END")
    base = ("FROM artifacts a JOIN messages m "
            "ON m.message_id=a.message_id WHERE " + cur)
    # The audited extraction (current_qc_pred pins it to the newest one).
    audited = (f" LEFT JOIN artifacts s ON s.kind='{extract_llm.KIND}' AND s.message_id=a.message_id"
               f" AND s.artifact_id=json_extract({json_or_null('a.meta')},'$.source_artifact_id')")
    attempts = extract_llm.qc_fix_attempt_sql("s.meta")
    from_cloud = (f"EXISTS(SELECT 1 FROM json_each({json_or_null('s.meta')},"
                  "'$.provider_provenance.providers') pp WHERE pp.value IS NOT 'local')")
    flagged = f"(json_extract({content},'$.qc')='done' AND ({extract_llm.qc_actionable_sql('a')}))"
    clouded = f"({from_cloud} OR {extract_llm.cloud_attempt_spent_sql('m', 's.artifact_id')})"
    # Still flagged after the bounded automatic re-extractions: the local one
    # and the post body's one cloud attempt (durable record, whatever its
    # outcome), or the cloud already produced this extraction.
    confirm = f"({flagged} AND ({attempts}=2 OR ({attempts}=1 AND {clouded})))"
    followup = (f"CASE WHEN NOT {flagged} THEN NULL"
                f" WHEN {attempts}=0 THEN 'local_reextract_pending'"
                f" WHEN {attempts}=1 AND NOT {clouded} THEN 'cloud_reextract_pending'"
                f" WHEN {confirm} THEN 'needs_confirmation' END")
    summary = dict(view.db.execute(
        "SELECT COUNT(*) total,"
        " COALESCE(SUM(json_extract(a.content,'$.qc')='done'),0)"
        "   evaluated,"
        " COALESCE(SUM(json_extract(a.content,'$.qc')='unevaluated'),0)"
        "   unevaluated,"
        " COALESCE(SUM(json_extract(a.content,'$.urgency.jev')"
        "    IS NOT NULL"
        "    AND json_extract(a.content,'$.urgency.jev') IS NOT"
        "        json_extract(a.content,'$.urgency.extracted')),0)"
        "   urgency_mismatch,"
        " COALESCE(SUM(json_extract(a.content,'$.coverage.unchecked')),0)"
        "   unchecked_items " + base, (pid,)).fetchone())
    for r in view.db.execute(
            f"SELECT COALESCE(json_extract({JSON_OBJECT_SQL},'$.verdict'),'?') v,"
            " COUNT(*) c FROM artifacts a"
            " JOIN messages m ON m.message_id=a.message_id,"
            f" json_each({items}) je WHERE " + cur +
            " GROUP BY v", (pid,)):
        summary.setdefault("verdicts", {})[r["v"]] = r["c"]
    summary.setdefault("verdicts", {})
    # The historical annotations stay visible after their post ages out;
    # pending counts only current extractions eligible for another audit.
    scope, scope_params = qc_scope_sql(view.meta["generated_at"])
    scope_counts = view.db.execute(f"""
      WITH sources AS (
        SELECT m.message_id, {scope} AS eligible,
          EXISTS(SELECT 1 FROM artifacts q
            WHERE q.kind='extract_qc' AND q.message_id=a.message_id
              {current_qc_pred('q', version=version)}) AS has_qc
        FROM artifacts a JOIN messages m ON m.message_id=a.message_id
        WHERE m.project_id=?
          AND a.artifact_id={qc_source_id(version=version)}
      )
      SELECT COALESCE(SUM(eligible),0) AS eligible,
        COALESCE(SUM(eligible AND NOT has_qc),0) AS pending,
        COALESCE(SUM(NOT eligible),0) AS out_of_scope
      FROM sources
    """, (*scope_params, pid)).fetchone()
    summary.update(dict(scope_counts))
    counts = view.db.execute(
        f"SELECT followup, COUNT(*) FROM (SELECT {followup} AS followup FROM artifacts a"
        " JOIN messages m ON m.message_id=a.message_id" + audited + " WHERE " + cur
        + ") WHERE followup IS NOT NULL GROUP BY followup", (pid,)).fetchall()
    summary["followup"] = {state: 0 for state in (
        "local_reextract_pending", "cloud_reextract_pending", "needs_confirmation")}
    summary["followup"].update({row[0]: row[1] for row in counts})
    summary["needs_confirmation"] = summary["followup"]["needs_confirmation"]
    page = view._page(
        "SELECT a.artifact_id AS _key,a.artifact_id,a.message_id,"
        f"m.posted_at_ts,m.sender_name,a.content,a.created_at,{attempts} AS qc_attempts,"
        f"{confirm} AS needs_confirmation,{followup} AS followup_state FROM artifacts a JOIN messages m "
        "ON m.message_id=a.message_id" + audited + " WHERE " + cur
        + (" AND " + confirm if needs_confirmation else "") +
        f" AND (json_extract({content},'$.qc')='unevaluated'"
        f"  OR json_extract({content},'$.coverage.unchecked')>0"
        f"  OR EXISTS(SELECT 1 FROM json_each({items}) je"
        f"            WHERE json_extract({JSON_OBJECT_SQL},'$.verdict')"
        "                  IS NOT 'MATCH')"
        f"  OR (json_extract({content},'$.urgency.jev') IS NOT NULL"
        f"      AND json_extract({content},'$.urgency.jev')"
        f"          IS NOT json_extract({content},'$.urgency.extracted')))",
        [pid], ["a.artifact_id"], ["qc", pid] + (["needs_confirmation"] if needs_confirmation else []),
        limit, cursor)
    for row in page["items"]:
        row["needs_confirmation"] = bool(row["needs_confirmation"])
        content = loads_dict(row.pop("content") or "{}") or {}
        row["qc_state"] = content.get("qc")
        row["coverage"] = content.get("coverage")
        items = content.get("items")
        if not isinstance(items, list):
            items = []
        row["flagged_items"] = [
            it for it in items
            if isinstance(it, dict) and it.get("verdict") != "MATCH"]
        urg = content.get("urgency")
        if isinstance(urg, dict) and urg.get("jev") is not None \
                and urg.get("jev") != urg.get("extracted"):
            row["urgency_mismatch"] = urg
        if content.get("qc") == "unevaluated":
            row["unevaluated_reason"] = content.get("reason")
    window_days = QC_REALTIME_MAX_AGE_S // 86400
    legend = {
        "qc": "抽出チェック — 機械が拾い上げた各項目が本文に裏付け"
              "られるかを外部の確認用AI（Jev）が判定した注記。"
              "抽出結果自体は変更されない",
        "verdicts": {
            "MATCH": "本文に裏付けあり",
            "NO_MATCH": "本文に裏付けが見つからない"
                        "（その事実が存在しない、という意味ではない）",
            "UNDETERMINED": "本文だけでは判断できない"},
        "qc_state": {"done": "判定済み",
                     "unevaluated": "判定を実行できなかった"},
        "eligible": f"投稿時刻が直近{window_days}日以内の現行抽出件数（QC実施済みを含む）",
        "pending": "対象内の現行抽出に対するQC未実施件数（キュー済みを含む）",
        "out_of_scope": f"投稿時刻が{window_days}日より前または不明のため追加QC対象外の現行抽出件数。過去のQC注記は表示を維持する",
        "coverage": "検査済み・未検査の項目数。判定済みは全項目の確認を意味しない",
        "qc_attempts": "抽出に記録された、抽出チェックの指摘を受けた自動の再抽出の回数"
                       "（0=なし、1=ローカル1回、2=ローカル1回とクラウド1回の結果を採用。"
                       "クラウドの再抽出が失敗・保留で終わった抽出は1のまま確認候補になる。読めない記録は null）",
        "needs_confirmation": "確認候補: 自動の再抽出（ローカル1回・クラウド1回）の後も、"
                              "本文に裏付けが見つからない項目または緊急度の相違が残る抽出。"
                              "誤りと確定したものではない",
        "followup_state": {
            "local_reextract_pending": "ローカル再抽出待ち: 指摘を添えたローカルの再抽出をまだ行っていない抽出",
            "cloud_reextract_pending": "クラウド再抽出待ち: ローカルの再抽出後も指摘が残り、この本文のクラウドの再抽出を"
                                       "まだ終えていない抽出。再抽出の再開期間外・費用上限・停止・対象範囲外・"
                                       "投稿日時が直近60日より前などの場合は送られない",
            "needs_confirmation": "確認候補（needs_confirmation と同じ）"},
        "extract_feedback": "カードの ⚠ 抽出の誤り報告（新しい順、最大20件）。"
                            "current=1 はまだ再抽出されていない報告。"
                            "field=urgency は緊急度判定の誤り報告",
    }
    from mcs_queries import extract_feedback
    reports = []
    for r in extract_feedback(view.db, pid, limit=20):
        c = loads_dict(r["content"] or "{}") or {}
        # ids, field and state only — the note/actor stay in the ledger
        reports.append({"message_id": r["message_id"],
                        "artifact_id": c.get("artifact_id"),
                        "field": c.get("field"),
                        "current": bool(r["current"]),
                        "created_at": r["created_at"]})
    return {**page, "summary": summary, "legend": legend,
            "extract_feedback": reports}

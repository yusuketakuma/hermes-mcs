"""Read-only, bounded extraction progress counts for private patient summaries."""
from __future__ import annotations
import semantic_transport

import sqlite3

from mcs_util import valid_hash
from semantic_policy import runtime_config, policy_fingerprint

LATEST_POSTS = 20


def _progress_counts(progress):
    """The validated count fields of one progress decision, or None for an unreadable decision."""
    if (not isinstance(progress, dict)
            or progress.get("state") not in ("processing", "complete", "attention")
            or type(progress.get("completed")) is not int
            or type(progress.get("total")) is not int
            or not 0 <= progress["completed"] <= progress["total"]
            or (progress["state"] == "complete" and progress["completed"] != progress["total"])):
        return None
    return {key: progress[key] for key in ("state", "completed", "total")}


def message_progress(db, row, *, cfg=None):
    """Return only validated current counts for one source and configured backend."""
    row = dict(row)
    return message_progresses(db, [row], cfg=cfg).get(row["message_id"])


def message_progresses(db, rows, *, cfg=None):
    """``{message_id: counts}`` of one page, batching the shared extraction proof probes."""
    rows = [dict(row) for row in rows]
    result = {row["message_id"]: None for row in rows}
    scfg, errors = runtime_config(cfg) if isinstance(cfg, dict) else ({}, ["config_unknown"])
    if errors or not rows:
        return result
    llm_rows = []
    llm_models = {}
    extract_llm = False
    for row in rows:
        canonical = (scfg["mode"] != "off" and scfg["fact_source"] == "canonical"
                     and (scfg["project_ids"] is None or row["project_id"] in scfg["project_ids"]))
        if not (row["body_state"] == "full" and isinstance(row["body_text"], str)
                and valid_hash(row["content_hash"])):
            continue
        try:
            if canonical:
                import semantic_extraction
                progress = semantic_extraction.progress_for_message(
                    db, row, model=semantic_transport.llm_model(cfg),
                    policy_fingerprint=policy_fingerprint(scfg))
                result[row["message_id"]] = _progress_counts(progress)
                continue
            if extract_llm is False:
                try:
                    import extract_llm as loaded_extract_llm
                except (ImportError, sqlite3.DatabaseError, ValueError, TypeError, KeyError, AttributeError,
                        RecursionError):
                    loaded_extract_llm = None
                extract_llm = loaded_extract_llm
            if extract_llm is None:
                continue
            model = extract_llm.resolved_model(cfg)
            if isinstance(model, str) and model:
                latest = db.execute(
                    "SELECT model, meta FROM artifacts WHERE kind=? AND message_id=? "
                    "AND (project_id IS NULL OR project_id=?) AND "
                    + extract_llm.inference.current_meta_pred("meta", target=extract_llm._INFERENCE_VERSION)
                    + " AND COALESCE(json_extract(CASE WHEN json_valid(meta) THEN meta END,"
                      "'$.invalidated'),0)=0 ORDER BY artifact_id DESC LIMIT 1",
                    (extract_llm.KIND, row["message_id"], row["project_id"])).fetchone()
                meta = extract_llm.loads_dict(latest["meta"]) if latest else None
                if (isinstance(meta, dict) and not meta.get("error")
                        and isinstance(meta.get("actual_model"), str) and meta["actual_model"]
                        and latest["model"] == meta["actual_model"]):
                    model = meta["actual_model"]
        # A rolled-back tree can leave the reader off sys.path; show unknown, not a crash.
        except (ImportError, sqlite3.DatabaseError, ValueError, TypeError, KeyError, AttributeError,
                RecursionError):
            continue
        llm_rows.append(row)
        llm_models[row["message_id"]] = model
    groups = {}
    for row in llm_rows:
        groups.setdefault(llm_models[row["message_id"]], []).append(row)
    for model, members in groups.items():
        try:
            if len(members) == 1 or (model is not None and type(model) is not str):
                # One row keeps the exact single-row call (and invalid models keep their attention decision).
                found = [extract_llm.progress_for_message(db, row, model=model) for row in members]
            else:
                found = extract_llm.progress_for_messages(db, members, model=model)
        except (ImportError, sqlite3.DatabaseError, ValueError, TypeError, KeyError, AttributeError,
                RecursionError):
            continue
        for row, progress in zip(members, found):
            result[row["message_id"]] = _progress_counts(progress)
    return result



def compact_label(progress):
    """Describe verified progress without inferring running, waiting or terminal failure."""
    if (not isinstance(progress, dict)
            or progress.get("state") not in ("processing", "complete", "attention")
            or type(progress.get("completed")) is not int
            or type(progress.get("total")) is not int
            or not 0 <= progress["completed"] <= progress["total"]
            or (progress["state"] == "complete" and progress["completed"] != progress["total"])):
        return "? 状況未取得"
    state, done, total = progress["state"], progress["completed"], progress["total"]
    if state == "complete":
        return "✓ 完了"
    if state == "attention":
        return "⚠ 要確認"
    if 0 < done < total:
        return f"◐ 一部 {done}/{total}"
    return "◐ 未完了"


def patient_progress(db, project_id, *, cfg=None):
    """Count only backend-validated current progress, never source text or extracted facts."""
    rows = db.execute("SELECT * FROM messages WHERE project_id=? AND body_state IS NOT 'deleted' "
                      "ORDER BY posted_at_ts DESC,message_id DESC LIMIT ?",
                      (project_id, LATEST_POSTS + 1)).fetchall()
    result = {"processing": 0, "complete": 0, "attention": 0, "unknown": 0,
              "completed": 0, "total": 0, "posts": min(len(rows), LATEST_POSTS),
              "limited": len(rows) > LATEST_POSTS}
    for raw in rows[:LATEST_POSTS]:
        progress = message_progress(db, raw, cfg=cfg)
        if progress is None:
            # not fetched / lookup failed: unknown, never a finding (要確認)
            result["unknown"] += 1
            continue
        result[progress["state"]] += 1
        result["completed"] += progress["completed"]
        result["total"] += progress["total"]
    return result


def summary_lines(db, project_id, *, cfg=None):
    """One count-only line about extraction progress for the patient."""
    progress = patient_progress(db, project_id, cfg=cfg)
    if not progress["posts"]:
        return ["抽出の処理状況: 取得済みの投稿はありません"]
    scope = f"最新{progress['posts']}投稿"
    line = (f"抽出の処理状況（{scope}）: 未完了{progress['processing']}・"
            f"完了{progress['complete']}・要確認{progress['attention']}")
    if progress["unknown"]:
        line += f"・状況未取得{progress['unknown']}"
    notes = []
    if progress["total"]:
        notes.append(f"{progress['total']}区間中{progress['completed']}区間完了")
    if progress["limited"]:
        notes.append("以前の投稿は対象外")
    if notes:
        line += f"（{'・'.join(notes)}）"
    return [line]

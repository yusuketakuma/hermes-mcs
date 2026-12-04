"""患者ロールアップが現在の推論世代・設定・元データを網羅しているかを確かめる。"""
import copy
import json
import math
import sqlite3
from datetime import datetime, timedelta

import inference_dependency_loss as dependency_loss
import inference_version as inference
import rollup_builder
import rollup_source_pages
from drug_map import KIND as REF_KIND, generation_signature
from mcs_queries import JST
from mcs_util import payload_hash, strict_json
from rollup_builder import build_rollup
from rollup_source_signature import _REF_SIG_SQL, _has_projection, _message_source_signature, _newest_source_ts
from semantic_projection import PROJECTION_VERSION


def inference_coverage(db, project_id: int, *, now=None) -> dict:
    """Verify the saved rollup against current inputs on the caller's connection."""
    with rollup_source_pages._freshness_snapshot(db):
        return _inference_coverage_snapshot(db, project_id, now=now)


def config_generation(cfg):
    """Bind the explicit model selection used by aggregation, without spending settings."""
    if not isinstance(cfg, dict):
        return None
    import extract_llm
    model = extract_llm.resolved_model(cfg)
    if not isinstance(model, str) or not model:
        raise ValueError('rollup_model_unverified')
    return payload_hash({'model': model, inference.VERSION_KEY: inference.CURRENT_VERSION})


def _completion_valid_until(db, project_id, now, content):
    """Expire a read proof at the first clock boundary used by build_rollup."""
    day = datetime.fromtimestamp(now, JST).date() + timedelta(days=1)
    bounds = [datetime.combine(day, datetime.min.time(), JST).timestamp()]
    period = content.get('_next_med_period_check')
    if period is not None:
        bounds.append(period)
    # Reply matching admits a posted reply only once its timestamp has arrived.
    future = db.execute('SELECT MIN(posted_at_ts) FROM messages '
                        'WHERE project_id=? AND posted_at_ts>?', (project_id, now)).fetchone()[0]
    if future is not None:
        bounds.append(future)
    newest = db.execute('SELECT updated_seen FROM messages WHERE project_id=? '
                        'ORDER BY posted_at_ts DESC,message_id DESC LIMIT 1', (project_id,)).fetchone()
    # _unrefreshed_ids normally uses the newest observation, not wall time.
    if newest is not None and not newest[0]:
        crossing = db.execute('SELECT MIN(COALESCE(updated_seen,0)+?) FROM messages '
                              'WHERE project_id=? AND COALESCE(updated_seen,0)+?>=?',
                              (rollup_builder.STALE_DAYS * 86400, project_id, rollup_builder.STALE_DAYS * 86400, now)).fetchone()[0]
        if crossing is not None:
            bounds.append(crossing)
    if content.get('registered_data'):
        from snapshot_access import snapshot_meta
        # Published snapshots freeze metadata age; a live ledger uses wall time.
        if snapshot_meta(db)['generated_at'] is None:
            for row in db.execute(
                    "SELECT CASE WHEN json_valid(content) THEN json_extract(content,'$.attempted_at') END "
                    "FROM artifacts WHERE kind='project_metadata_v1' AND project_id=?", (project_id,)):
                fetched = row[0]
                if type(fetched) in (int, float) and math.isfinite(fetched) and fetched >= 0:
                    if fetched > now:
                        bounds.append(fetched)
                    if fetched + 86400 >= now:
                        bounds.append(fetched + 86400)
    if any(type(value) not in (int, float) or not math.isfinite(value)
           or not now < value < 1e12 for value in bounds):
        return None
    return min(bounds)


def _content_identity(content):
    normalized = strict_json(json.dumps(content, ensure_ascii=False, allow_nan=False))
    normalized.pop('generated_at', None)
    # JSON strings distinguish boolean/integer/float values and reject NaN.
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def completion_coverage(db, project_id: int, cfg) -> dict:
    """Prove saved aggregation against explicit configuration and one read-only snapshot."""
    result = {inference.VERSION_KEY: inference.CURRENT_VERSION,
              'current': False, 'status': 'config_unverified', 'source_sig': None}
    if not isinstance(cfg, dict):
        return result
    cfg = copy.deepcopy(cfg)
    try:
        config = config_generation(cfg)
        version = db.execute('PRAGMA data_version').fetchone()[0]
        changes = db.total_changes
        db.execute('SAVEPOINT rollup_completion_read')
        try:
            result = _completion_coverage_snapshot(db, project_id, cfg, config)
        finally:
            # A future helper must not accidentally publish from this proof.
            if db.total_changes != changes:
                db.execute('ROLLBACK TO rollup_completion_read')
            db.execute('RELEASE rollup_completion_read')
        # data_version advances only after an owned read snapshot is released.
        if db.total_changes != changes or db.execute('PRAGMA data_version').fetchone()[0] != version:
            return {**result, 'current': False, 'status': 'unverified'}
        return result
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError, sqlite3.Error):
        return {**result, 'current': False, 'status': 'unverified'}


def _completion_coverage_snapshot(db, project_id, cfg, config):
    started = rollup_source_pages.time.time()
    marker = _inference_coverage_snapshot(db, project_id, now=started)
    result = {**marker, 'current': False}
    if not marker['current']:
        return result
    rows = db.execute('SELECT content,meta FROM artifacts WHERE kind=? AND project_id=? AND '
                      + inference.current_meta_pred('meta'), (rollup_builder.KIND, project_id)).fetchall()
    if len(rows) != 1:
        return {**result, 'status': 'unverified'}
    saved, meta = (strict_json(rows[0][key]) for key in ('content', 'meta'))
    if not isinstance(saved, dict) or not isinstance(meta, dict) or meta.get('config_generation') != config:
        return {**result, 'status': 'config_unverified'}
    generated = saved.get('generated_at')
    if type(generated) not in (int, float) or not 0 <= generated <= meta['generated_at'] <= started:
        return {**result, 'status': 'stale'}
    expected = build_rollup(db, project_id, cfg=cfg)
    valid_until = _completion_valid_until(db, project_id, started, expected)
    if (meta.get('next_med_period_check') != expected.get('_next_med_period_check')
            or _content_identity(saved) != _content_identity(expected)):
        return {**result, 'status': 'stale'}
    ended = rollup_source_pages.time.time()
    after = _inference_coverage_snapshot(db, project_id, now=ended)
    if (valid_until is None or not started <= ended < valid_until
            or not after['current'] or after['source_sig'] != marker['source_sig']):
        return {**result, 'status': 'stale'}
    return {**result, 'current': True, 'status': 'current', 'checked_at': ended,
            'valid_until': valid_until, 'config_generation': config}


def _inference_coverage_snapshot(db, project_id: int, *, now=None) -> dict:
    now = rollup_source_pages.time.time() if now is None else now
    dependencies = dependency_loss.read(db, project_id)
    result = {inference.VERSION_KEY: inference.CURRENT_VERSION,
              "current": False, "status": "missing", "source_sig": None,
              "dependencies": {key: dependencies[key] for key in ("complete", "gaps", "signature", "coverage")}}
    if not dependencies["complete"]:
        result["status"] = "source_gap"
        return result
    rows = db.execute(
        "SELECT content,meta FROM artifacts WHERE kind=? AND project_id=? AND "
        + inference.current_meta_pred("meta"), (rollup_builder.KIND, project_id)).fetchall()
    if not rows:
        return result
    result["status"] = "stale"
    if len(rows) != 1:
        return result
    try:
        content, meta = (json.loads(rows[0][key]) for key in ("content", "meta"))
    except (TypeError, ValueError, RecursionError):
        return result
    if not inference.is_current(content) or not inference.is_current(meta):
        return result
    generated = meta.get("generated_at")
    next_check = meta.get("next_med_period_check")
    if (type(generated) not in (int, float) or not 0 <= generated <= now < 1e12
            or meta.get("period_check_version") != rollup_builder.PERIOD_CHECK_VERSION
            or next_check is not None and (
                type(next_check) not in (int, float) or not now < next_check < 1e12)
            or _has_projection(db, project_id)
            and meta.get("projection_version") != PROJECTION_VERSION):
        return result
    source_sig = _message_source_signature(db, project_id, now)
    result["source_sig"] = source_sig
    ref_sig = db.execute(_REF_SIG_SQL.format(pid="?"), (REF_KIND, project_id)).fetchone()[0]
    if (meta.get("message_sig") == source_sig
            and meta.get("med_ref_sig") == ref_sig
            and meta.get("med_ref_generation") == generation_signature(db)
            and _newest_source_ts(db, project_id) <= generated):
        result.update(current=True, status="current")
    return result

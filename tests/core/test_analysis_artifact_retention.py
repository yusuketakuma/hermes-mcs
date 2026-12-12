"""Retention of regenerable analysis artifacts: dead (invalidated or rotated
generation) AND proven-replaced rows age out; everything else is kept.
Synthetic rows in temporary ledgers only."""
import time

import history_retention
from ingest_testkit import _ledger, _message

NOW_OFFSET = 31 * 86400
CUR = {"inference_engine_version": "1.0"}
OLD_GEN = {"inference_engine_version": "0.9"}


def _row(db, kind, *, project=1, message=None, meta=None, age_days=31):
    if message is not None and not db.db.execute(
            "SELECT 1 FROM messages WHERE message_id=? AND project_id=?", (message, project)).fetchone():
        db.save_messages([_message(message, project_id=project)])
    rid = db.artifact_add(kind, "{}", project_id=project, message_id=message, meta=meta or {})
    db.db.execute("UPDATE artifacts SET created_at=? WHERE artifact_id=?",
                  (time.time() - age_days * 86400, rid))
    return rid


def _ids(db, kind):
    return {r[0] for r in db.db.execute("SELECT artifact_id FROM artifacts WHERE kind=?", (kind,))}


def test_dead_and_replaced_analysis_artifacts_age_out(tmp_path):
    db = _ledger(tmp_path)
    for kind in ("extract_llm", "semantic_extraction_chunk", "semantic_source_manifest"):
        _row(db, kind, message=10, meta=OLD_GEN)
        _row(db, kind, message=10, meta=CUR, age_days=5)   # the finished replacement
    db.db.commit()
    history_retention.prune_history(db.db)
    for kind in ("extract_llm", "semantic_extraction_chunk", "semantic_source_manifest"):
        rows = db.db.execute("SELECT meta FROM artifacts WHERE kind=?", (kind,)).fetchall()
        assert len(rows) == 1 and "1.0" in rows[0][0]
    db.close()


def test_invalidated_rows_age_out_once_replaced(tmp_path):
    db = _ledger(tmp_path)
    old = _row(db, "extract_llm", message=11, meta={**CUR, "invalidated": True})
    _row(db, "extract_llm", message=11, meta=CUR, age_days=5)
    db.db.commit()
    history_retention.prune_history(db.db)
    assert old not in _ids(db, "extract_llm")
    db.close()


def test_reprocessing_backlog_state_is_never_deleted(tmp_path):
    db = _ledger(tmp_path)
    # rotated generation but no replacement yet: this row is still the live state
    waiting = _row(db, "extract_llm", message=12, meta=OLD_GEN)
    # invalidated but never re-extracted (source deleted or pass queued)
    orphaned = _row(db, "extract_llm", message=13, meta={**CUR, "invalidated": True})
    db.db.commit()
    history_retention.prune_history(db.db)
    assert {waiting, orphaned} <= _ids(db, "extract_llm")
    db.close()


def test_current_generation_rows_survive_even_with_newer_rows(tmp_path):
    db = _ledger(tmp_path)
    current = _row(db, "extract_llm", message=14, meta=CUR)
    _row(db, "extract_llm", message=14, meta=CUR, age_days=5)
    db.db.commit()
    history_retention.prune_history(db.db)
    assert current in _ids(db, "extract_llm")
    db.close()


def test_a_newer_row_in_another_scope_is_not_a_replacement(tmp_path):
    db = _ledger(tmp_path)
    old = _row(db, "extract_llm", message=15, meta=OLD_GEN)
    _row(db, "extract_llm", message=99, meta=CUR, age_days=5)   # different message
    # a cross-project reuse of one message_id is rejected by the ledger's own
    # relation guard, so the message scope alone decides replacement
    db.db.commit()
    history_retention.prune_history(db.db)
    assert old in _ids(db, "extract_llm")
    db.close()


def test_rows_inside_the_comparison_window_survive(tmp_path):
    db = _ledger(tmp_path)
    young = _row(db, "extract_llm", message=16, meta=OLD_GEN, age_days=20)
    _row(db, "extract_llm", message=16, meta=CUR, age_days=5)
    db.db.commit()
    history_retention.prune_history(db.db)
    assert young in _ids(db, "extract_llm")
    db.close()


def test_stateful_kinds_are_not_covered(tmp_path):
    db = _ledger(tmp_path)
    for kind in ("semantic_facts", "semantic_summary", "semantic_candidate", "patient_context_v1"):
        _row(db, kind, meta=OLD_GEN)
        _row(db, kind, meta=CUR, age_days=5)
    db.db.commit()
    history_retention.prune_history(db.db)
    for kind in ("semantic_facts", "semantic_summary", "semantic_candidate", "patient_context_v1"):
        assert len(_ids(db, kind)) == 2
    db.close()

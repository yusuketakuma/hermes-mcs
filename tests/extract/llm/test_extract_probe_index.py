"""#898: the extraction-probe partial indexes exist after migration and the
per-message generation probe actually resolves through the covering
expression index. The index expression must stay textually identical to
what json_or_null emits — if the helper's shape drifts, the probe silently
falls back to reading every row (a performance regression, never a wrong
answer), so the plan itself is pinned here.

Synthetic fixtures + temp DB only."""
import json

import extract_llm
from extract_testkit import _ledger, _message


def _seed(ledger):
    ledger.save_messages([_message(1), _message(2)])
    chash = ledger.db.execute(
        "SELECT content_hash FROM messages WHERE message_id=1").fetchone()[0]
    ledger.artifact_add(
        "extract_llm", json.dumps({"meds": []}), project_id=1, message_id=1,
        meta={"hash": chash, "extract_version": extract_llm.EXTRACT_VERSION})


def test_migration_creates_the_extraction_probe_indexes(tmp_path):
    ledger = _ledger(tmp_path)
    try:
        names = {r[0] for r in ledger.db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='artifacts'")}
        assert "idx_artifacts_extract_recent" in names
        assert "idx_artifacts_extract_probe" in names
        # the narrow version-only index is replaced by the wide probe index:
        # the planner never picks the covering shape while a cheaper narrow
        # one exists, so they must not coexist
        assert "idx_artifacts_extract_version" not in names
    finally:
        ledger.close()


def test_generation_probe_resolves_through_the_covering_index(tmp_path):
    ledger = _ledger(tmp_path)
    try:
        _seed(ledger)
        probe = """SELECT 1 FROM messages m WHERE NOT EXISTS (
            SELECT 1 FROM artifacts a
            WHERE a.kind='extract_llm' AND a.message_id=m.message_id
              AND json_extract(CASE WHEN json_valid(a.meta) THEN a.meta END,'$.extract_version')=11)"""
        plan = [r[-1] for r in ledger.db.execute("EXPLAIN QUERY PLAN " + probe)]
        covering = [step for step in plan
                    if "idx_artifacts_extract_probe" in step and "COVERING" in step.upper()]
        assert covering, f"probe does not use the covering expression index: {plan}"
    finally:
        ledger.close()


def test_composed_missing_arm_probe_is_covering(tmp_path):
    """#898: the real missing-arm probe — current_extract_pred leaves included —
    must resolve through the covering wide index. Every leaf the probe
    evaluates per row is a precomputed index expression; if a predicate leaf
    drifts from the index shape this silently degenerates to row fetches
    (a performance regression, never a wrong answer), so pin the plan."""
    ledger = _ledger(tmp_path)
    try:
        _seed(ledger)
        from extraction_predicates import current_extract_pred, json_or_null
        probe = """SELECT 1 FROM messages m WHERE NOT EXISTS (
            SELECT 1 FROM artifacts a
            WHERE a.kind='extract_llm' AND a.message_id=m.message_id
              %s
              AND json_extract(%s,'$.extract_version')=11)""" % (
            current_extract_pred(), json_or_null('a.meta'))
        plan = [r[-1] for r in ledger.db.execute("EXPLAIN QUERY PLAN " + probe)]
        a_steps = [step for step in plan if "idx_artifacts_extract_probe" in step]
        assert any("COVERING" in step.upper() for step in a_steps), (
            f"composed probe is not covering: {plan}")
    finally:
        ledger.close()


def test_newest_extraction_rows_read_through_the_partial_recent_index(tmp_path):
    ledger = _ledger(tmp_path)
    try:
        _seed(ledger)
        scan = ("SELECT meta FROM artifacts WHERE kind='extract_llm' "
                "ORDER BY artifact_id DESC LIMIT 200")
        plan = [r[-1] for r in ledger.db.execute("EXPLAIN QUERY PLAN " + scan)]
        # no temp b-tree sort over every extraction row: the partial index
        # hands the rows over already ordered
        assert any("idx_artifacts_extract_recent" in step for step in plan), plan
        assert not any("TEMP B-TREE" in step.upper() for step in plan), plan
    finally:
        ledger.close()


def test_probe_indexes_are_additive_only_no_schema_version_or_column_change(tmp_path):
    """Downgrade guard (#898 condition): the indexes carry no schema version
    bump and no table change, so a rollback to pre-index code opens the same
    ledger — preflight rejects only a NEWER user_version, never extra index
    objects, and the probe semantics are index-independent by construction."""
    ledger = _ledger(tmp_path)
    try:
        version = ledger.db.execute("PRAGMA user_version").fetchone()[0]
        import ledger as ledger_mod
        assert version == ledger_mod.SCHEMA_VERSION
        artifact_cols = {r[1] for r in ledger.db.execute("PRAGMA table_info(artifacts)")}
        assert artifact_cols == {"artifact_id", "kind", "project_id", "message_id",
                                 "content", "model", "meta", "created_at"}
        objects = {r[0]: r[1] for r in ledger.db.execute(
            "SELECT name, type FROM sqlite_master WHERE name LIKE 'idx_artifacts_extract%'")}
        assert objects and set(objects.values()) == {"index"}
    finally:
        ledger.close()

"""#522 synthetic proof: one interpretation-generation bump reprocesses the whole corpus."""
import json

import semantic_drain as drain
import semantic_extraction
import semantic_policy
import semantic_runtime as runtime
from semantic_testkit import _cfg, _ledger, _message, _patient


def test_interpretation_generation_bump_reseeds_every_synthetic_source(tmp_path, monkeypatch):
    store = _ledger(tmp_path)
    _patient(store)
    try:
        store.save_messages([_message(mid, body=f"完全合成の記録{mid}です。") for mid in (1, 2, 3)],
                            project_id=1)
        cfg = _cfg(loop_mode="off")
        first = drain.reprocess_step(store, cfg, limit=10)
        assert first["processed"] == 3
        rows = store.db.execute("SELECT payload FROM fetch_jobs WHERE kind='semantic'").fetchall()
        assert len(rows) == 3
        before = [json.loads(row["payload"]) for row in rows]
        old_generation = runtime.execution_generation(semantic_policy.runtime_config(cfg)[0])
        assert all(row["execution_generation"] == old_generation for row in before)

        monkeypatch.setattr(semantic_extraction, "v2_generation", lambda model=None: "next-synthetic-generation")
        new_generation = runtime.execution_generation(semantic_policy.runtime_config(cfg)[0])
        assert new_generation != old_generation
        replayed = drain.reprocess_step(store, cfg, limit=10)
        assert replayed["processed"] == 3
        after_rows = store.db.execute("SELECT payload,attempts,state FROM fetch_jobs WHERE kind='semantic'").fetchall()
        after = [json.loads(row["payload"]) for row in after_rows]
        assert len(after) == 3
        assert all(row["execution_generation"] == new_generation for row in after)
        assert all(row["generation"] not in {old["generation"] for old in before} for row in after)
        assert all(row["reprocess_only"] is True and row["notification_free"] is True for row in after)
        assert all(row["attempts"] == 0 and row["state"] == "pending" for row in after_rows)
    finally:
        store.close()

"""Pin: the retry path never reuses empty chunks — a retried extraction
re-calls the model for every chunk, so candidates that arrive after an
empty first pass are actually offered (#895 c verification)."""
import json
import time

import semantic_extraction
from semantic_testkit import _ledger, _patient, _message  # noqa: F401


def test_empty_chunks_are_not_reused_on_retry(tmp_path):
    db = _ledger(tmp_path)
    body = "合成の長い本文です。" * 400  # multiple chunks at a small chunk size
    p = _patient(db)
    p.messages = [_message(1, body=body)]
    db.save_patient(p)
    row = db.db.execute("SELECT * FROM messages WHERE message_id=1").fetchone()
    member = dict(row)
    member["revision"] = "1"
    member.setdefault("body_original", body)
    calls = []

    def counting(prompt):
        calls.append(prompt)
        return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
    fp = "probe-fp"
    semantic_extraction.extract_facts_resumable(
        counting, member, time.monotonic() + 30, ledger=db,
        source_fingerprint=fp, project_id=1, chunk_size=500)
    first = len(calls)
    assert first > 1, "the probe input must span several chunks"
    semantic_extraction.extract_facts_resumable(
        counting, member, time.monotonic() + 30, ledger=db,
        source_fingerprint=fp, project_id=1, chunk_size=500)
    assert len(calls) - first == first, "every empty chunk is re-extracted, none reused"

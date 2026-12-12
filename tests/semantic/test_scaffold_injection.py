"""Extraction-layer scaffold injection: prompt shape, extraction-time pulling
and provenance recording (#895 c rework — candidates never enter the fingerprint)."""
import json
import time

import semantic_extraction
import semantic_fact_stages
import semantic_scaffold
import semantic_store
from semantic_policy import KIND_FACTS
from semantic_testkit import facts_llm, _ledger, _patient, _message  # noqa: F401  (path bootstrap)

BODY = "午前の訪問で合成薬Aを5mgに増量しました。頭痛はありません。"
EXTRACT = {
    "meds": [{"name": "合成薬A", "dose": "5mg", "action": "increase",
              "status": "current", "subject": "patient", "negated": False,
              "evidence": "合成薬Aを5mgに増量"}],
    "symptoms": [{"text": "頭痛", "negated": True, "evidence": "頭痛はありません"}],
    "patient_context": [], "requests": [], "labs": [],
}


def _extract_meta(db, mid):
    row = db.db.execute("SELECT content_hash FROM messages WHERE message_id=?",
                        (mid,)).fetchone()
    return {"inference_engine_version": "1.0", "hash": row["content_hash"]}


def _seed_with_extract(db, mid=1, body=BODY):
    p = _patient(db)
    p.messages = [_message(mid, body=body)]
    db.save_patient(p)
    db.artifact_add("extract_llm", json.dumps(EXTRACT, ensure_ascii=False),
                    project_id=1, message_id=mid, model="test",
                    meta=_extract_meta(db, mid))
    return mid


def _capture_once(prompts):
    def capture(prompt):
        prompts.append(prompt)
        return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
    return capture


def test_scaffold_lines_exclude_evidence_and_cap():
    lines = semantic_scaffold.scaffold_lines(EXTRACT)
    assert any("合成薬A" in line for line in lines)
    assert any("頭痛" in line for line in lines)
    # evidence quotes never enter the candidates
    assert not any("増量しました" in line for line in lines)
    dense = {"meds": [{"name": f"薬{i}", "evidence": "x"} for i in range(30)],
             "symptoms": [], "patient_context": [], "requests": [], "labs": []}
    assert len(semantic_scaffold.scaffold_lines(dense)) == semantic_scaffold.MAX_CANDIDATES


def test_scaffold_lines_drop_non_patient_subjects():
    family = dict(EXTRACT, meds=[dict(EXTRACT["meds"][0], subject="daughter")],
                  symptoms=[dict(EXTRACT["symptoms"][0], subject="娘")])
    lines = semantic_scaffold.scaffold_lines(family)
    assert not lines, lines
    mixed = dict(EXTRACT, meds=EXTRACT["meds"] + [dict(EXTRACT["meds"][0], name="家族薬B", subject="daughter")])
    lines = semantic_scaffold.scaffold_lines(mixed)
    assert any("合成薬A" in line for line in lines)
    assert not any("家族薬B" in line for line in lines)


def test_scaffold_section_rules():
    section = semantic_scaffold.scaffold_section(["薬剤 合成薬A 5mg"])
    assert "一字一句そのまま取り直し" in section
    assert "主体（本人か家族か）と否定か肯定かは候補から写さず" in section


def test_bundle_members_carry_no_scaffold_hash(tmp_path):
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle = semantic_store.thread_bundle(db.db, 1, mid)
    member = [m for m in bundle["members"] if m["message_id"] == mid][0]
    assert "extract_scaffold_hash" not in member


def test_extraction_redo_does_not_change_fingerprint(tmp_path):
    """Redone extractions must not chain-rebuild the thread's semantic analysis."""
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    fp1 = semantic_store.thread_bundle(db.db, 1, mid)["source_fingerprint"]
    changed = dict(EXTRACT, meds=[dict(EXTRACT["meds"][0], dose="10mg")])
    db.artifact_add("extract_llm", json.dumps(changed, ensure_ascii=False),
                    project_id=1, message_id=mid, model="test",
                    meta=_extract_meta(db, mid))
    assert semantic_store.thread_bundle(db.db, 1, mid)["source_fingerprint"] == fp1


def test_extraction_prompt_carries_scaffold(tmp_path):
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle = semantic_store.thread_bundle(db.db, 1, mid)
    member = [m for m in bundle["members"] if m["message_id"] == mid][0]
    prompts = []
    semantic_extraction.extract_facts_resumable(
        _capture_once(prompts), member, time.monotonic() + 30, ledger=db,
        source_fingerprint=bundle["source_fingerprint"], project_id=1)
    assert any("参考候補" in p and "合成薬A" in p for p in prompts)


def test_scaffold_hash_is_provenance_not_identity(tmp_path):
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle = semantic_store.thread_bundle(db.db, 1, mid)
    member = [m for m in bundle["members"] if m["message_id"] == mid][0]
    lines, expected = semantic_scaffold.message_scaffold(db.db, mid)
    assert lines is not None and expected != "none"
    prompts = []

    def capture(prompt):
        prompts.append(prompt)
        return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
    result = semantic_extraction.extract_facts_resumable(
        capture, member, time.monotonic() + 30, ledger=db,
        source_fingerprint=bundle["source_fingerprint"], project_id=1)
    assert result["producer_evidence"]["extract_scaffold"] == expected
    # the hash is provenance only: it never enters the prompt text
    assert prompts and not any(expected in p for p in prompts)


def test_legacy_facts_meta_records_scaffold_provenance(tmp_path):
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle = semantic_store.thread_bundle(db.db, 1, mid)
    fp = bundle["source_fingerprint"]
    member = [m for m in bundle["members"] if m["message_id"] == mid][0]
    lines, expected = semantic_scaffold.message_scaffold(db.db, mid)
    assert lines is not None and expected != "none"
    semantic_fact_stages._fact_legacy(
        db, member, 1, mid, fp, "pol1", _capture_once([]), time.monotonic() + 30)
    row = db.db.execute(
        "SELECT meta FROM artifacts WHERE kind=? AND message_id=? ORDER BY artifact_id DESC LIMIT 1",
        (KIND_FACTS, mid)).fetchone()
    proof = json.loads(row["meta"])["provider_provenance"]
    assert proof["extract_scaffold"] == expected
    assert semantic_store.thread_bundle(db.db, 1, mid)["source_fingerprint"] == fp


def test_redone_extraction_does_not_defer_and_uses_newest(tmp_path):
    """The old contract deferred on a scaffold mismatch; the rework pulls the
    newest extraction at extraction time and simply completes."""
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle = semantic_store.thread_bundle(db.db, 1, mid)
    member = [m for m in bundle["members"] if m["message_id"] == mid][0]
    changed = dict(EXTRACT, meds=[dict(EXTRACT["meds"][0], dose="10mg")])
    db.artifact_add("extract_llm", json.dumps(changed, ensure_ascii=False),
                    project_id=1, message_id=mid, model="test",
                    meta=_extract_meta(db, mid))
    prompts = []

    def capture(prompt):
        prompts.append(prompt)
        return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
    result = semantic_extraction.extract_facts_resumable(
        capture, member, time.monotonic() + 30, ledger=db,
        source_fingerprint=bundle["source_fingerprint"], project_id=1)
    assert result["complete"] is not False or result["facts"] is not None
    assert any("10mg" in p for p in prompts), "the newest extraction's candidates are used"


def test_fallback_when_extraction_empty(tmp_path):
    db = _ledger(tmp_path)
    p = _patient(db)
    p.messages = [_message(1, body=BODY)]
    db.save_patient(p)
    db.artifact_add("extract_llm", json.dumps(
        {"meds": [], "symptoms": [], "patient_context": [], "requests": [], "labs": []},
        ensure_ascii=False), project_id=1, message_id=1, model="test",
        meta=_extract_meta(db, 1))
    bundle = semantic_store.thread_bundle(db.db, 1, 1)
    member = bundle["members"][0]
    prompts = []

    def capture(prompt):
        prompts.append(prompt)
        return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
    result = semantic_extraction.extract_facts_resumable(
        capture, member, time.monotonic() + 30, ledger=db,
        source_fingerprint=bundle["source_fingerprint"], project_id=1)
    assert prompts and not any("参考候補" in p for p in prompts)
    assert result["producer_evidence"]["extract_scaffold"] == "none"

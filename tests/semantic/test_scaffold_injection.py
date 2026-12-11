"""Extraction-layer scaffold injection: prompt shape, fingerprint binding
and input-generation isolation (#895 c, approved design contracts)."""
import json
import time

import semantic_extraction
import semantic_scaffold
import semantic_store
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


def test_scaffold_lines_exclude_evidence_and_cap():
    lines = semantic_scaffold.scaffold_lines(EXTRACT)
    assert any("合成薬A" in line for line in lines)
    assert any("頭痛" in line for line in lines)
    # evidence quotes never enter the candidates
    assert not any("増量しました" in line for line in lines)
    dense = {"meds": [{"name": f"薬{i}", "evidence": "x"} for i in range(30)],
             "symptoms": [], "patient_context": [], "requests": [], "labs": []}
    assert len(semantic_scaffold.scaffold_lines(dense)) == semantic_scaffold.MAX_CANDIDATES


def test_scaffold_section_rules():
    section = semantic_scaffold.scaffold_section(["薬剤 合成薬A 5mg"])
    assert "一字一句そのまま取り直し" in section
    assert "主体（本人か家族か）と否定か肯定かは候補から写さず" in section


def test_bundle_member_carries_scaffold_hash(tmp_path):
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle = semantic_store.thread_bundle(db.db, 1, mid)
    member = [m for m in bundle["members"] if m["message_id"] == mid][0]
    lines, expected = semantic_scaffold.message_scaffold(db.db, mid)
    assert lines is not None
    assert member["extract_scaffold_hash"] == expected != "none"


def test_scaffold_hash_changes_fingerprint_not_input_generation(tmp_path):
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle1 = semantic_store.thread_bundle(db.db, 1, mid)
    fp1 = bundle1["source_fingerprint"]
    gen1 = semantic_store.semantic_input_generation_from_members(bundle1["members"])
    # extraction redone with different content -> new scaffold, new fp, same input generation
    changed = dict(EXTRACT, meds=[dict(EXTRACT["meds"][0], dose="10mg")])
    db.artifact_add("extract_llm", json.dumps(changed, ensure_ascii=False),
                    project_id=1, message_id=mid, model="test",
                    meta=_extract_meta(db, mid))
    bundle2 = semantic_store.thread_bundle(db.db, 1, mid)
    assert bundle2["source_fingerprint"] != fp1
    assert semantic_store.semantic_input_generation_from_members(
        bundle2["members"]) == gen1


def test_keyless_and_none_scaffold_share_input_generation(tmp_path):
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle = semantic_store.thread_bundle(db.db, 1, mid)
    members_with = bundle["members"]
    members_without = [{k: v for k, v in m.items() if k != "extract_scaffold_hash"}
                       for m in members_with]
    assert (semantic_store.semantic_input_generation_from_members(members_with)
            == semantic_store.semantic_input_generation_from_members(members_without))


def test_scaffold_hash_not_in_llm_prompt_text(tmp_path):
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle = semantic_store.thread_bundle(db.db, 1, mid)
    member = [m for m in bundle["members"] if m["message_id"] == mid][0]
    prompts = []

    def capture(prompt):
        prompts.append(prompt)
        return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
    semantic_extraction.extract_facts_resumable(
        capture, member, time.monotonic() + 30, ledger=db,
        source_fingerprint=bundle["source_fingerprint"], project_id=1)
    assert prompts, "the model was never called"
    for prompt in prompts:
        assert member["extract_scaffold_hash"] not in prompt


def test_extraction_prompt_carries_scaffold_when_matching(tmp_path):
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle = semantic_store.thread_bundle(db.db, 1, mid)
    member = [m for m in bundle["members"] if m["message_id"] == mid][0]
    prompts = []

    def capture(prompt):
        prompts.append(prompt)
        return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
    semantic_extraction.extract_facts_resumable(
        capture, member, time.monotonic() + 30, ledger=db,
        source_fingerprint=bundle["source_fingerprint"], project_id=1)
    assert any("参考候補" in p and "合成薬A" in p for p in prompts)


def test_member_without_key_extracts_plain_prompt(tmp_path):
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle = semantic_store.thread_bundle(db.db, 1, mid)
    member = [m for m in bundle["members"] if m["message_id"] == mid][0]
    member = {k: v for k, v in member.items() if k != "extract_scaffold_hash"}
    prompts = []

    def capture(prompt):
        prompts.append(prompt)
        return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
    semantic_extraction.extract_facts_resumable(
        capture, member, time.monotonic() + 30, ledger=db,
        source_fingerprint=bundle["source_fingerprint"], project_id=1)
    assert prompts and not any("参考候補" in p for p in prompts)


def test_scaffold_change_midflight_defers(tmp_path):
    db = _ledger(tmp_path)
    mid = _seed_with_extract(db)
    bundle = semantic_store.thread_bundle(db.db, 1, mid)
    member = [m for m in bundle["members"] if m["message_id"] == mid][0]
    # extraction redone after the bundle was built -> hash mismatch -> incomplete defer
    changed = dict(EXTRACT, meds=[dict(EXTRACT["meds"][0], dose="10mg")])
    db.artifact_add("extract_llm", json.dumps(changed, ensure_ascii=False),
                    project_id=1, message_id=mid, model="test",
                    meta=_extract_meta(db, mid))
    result = semantic_extraction.extract_facts_resumable(
        facts_llm([]), member, time.monotonic() + 30, ledger=db,
        source_fingerprint=bundle["source_fingerprint"], project_id=1)
    assert result["complete"] is False
    assert not result["facts"]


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
    assert member["extract_scaffold_hash"] == "none"
    prompts = []

    def capture(prompt):
        prompts.append(prompt)
        return json.dumps({"facts": [], "category_presence": {}}, ensure_ascii=False)
    semantic_extraction.extract_facts_resumable(
        capture, member, time.monotonic() + 30, ledger=db,
        source_fingerprint=bundle["source_fingerprint"], project_id=1)
    assert prompts and not any("参考候補" in p for p in prompts)

"""The few-shot examples inside _FACT_PROMPT must be valid output: enumeration
values in range, evidence quotes verbatim from each example's own body, and the
family-medication teaching shape that keeps non-patient events out of the
patient's drug timeline (#895 c rework)."""
import json
import re

from semantic_testkit import _ledger  # noqa: F401  (path bootstrap)
import semantic_llm
import semantic_extraction
import semantic_assembly as assembly

EXAMPLE_RE = re.compile(
    r"例(\d)（[^）]*）:\n例の本文:\n【例の本文】\n(.*?)\n【例の本文終わり】\nJSON:(\{.*?)(?=\n\n例|\n\n本文:)", re.S)


def _examples():
    found = EXAMPLE_RE.findall(semantic_llm._FACT_PROMPT)
    assert len(found) == 4, f"expected 4 examples, found {len(found)}"
    return [(num, body, json.loads(payload)) for num, body, payload in found]


def test_examples_parse_and_validate():
    for num, body, payload in _examples():
        assert set(payload) <= {"facts"}, f"example {num}: unexpected keys"
        for fact in payload["facts"]:
            assert fact["kind"] in semantic_llm.FACT_KINDS, f"example {num}: bad kind"
            assert fact["status"] in semantic_llm.FACT_STATUSES, f"example {num}: bad status"
            assert fact["polarity"] in semantic_llm.POLARITIES, f"example {num}: bad polarity"
            quote = fact["evidence_quote"]
            assert quote in body, f"example {num}: evidence not verbatim in its body"
            for key in ("statement", "kind", "status", "polarity", "evidence_quote"):
                assert key in fact, f"example {num}: mandatory key {key} missing"


def test_example2_family_medication_shape():
    """Non-patient medication must not become the patient's own: no
    medication_event kind and no drug_ref — drug_timeline.mentions only ingests
    kind in (medication_event, medication_exposure)."""
    examples = dict((num, (body, payload)) for num, body, payload in _examples())
    body, payload = examples["2"]
    family = [f for f in payload["facts"] if "娘" in f["statement"]]
    assert family, "example 2 must keep teaching the family/patient distinction"
    for fact in family:
        assert fact["kind"] != "medication_event"
        assert fact.get("drug_ref") in (None, "") or "drug_ref" not in fact
        assert fact["kind"] not in ("medication_event", "medication_exposure")


def test_scaffold_section_inserted_after_body_intact():
    """The candidate section must follow the untouched body text and precede
    the final JSON: marker."""
    source = "合成の本文です。薬を変更しました。" * 30
    manifest = assembly.build_manifest(source, "fp", 3000)
    spec = assembly.manifest_specs(manifest)[0]
    scaffold = ["薬剤 合成薬A 5mg"]
    prompt = semantic_extraction._chunk_prompt(
        semantic_llm._FACT_PROMPT, spec, manifest, source, 3000, scaffold=scaffold)
    piece_pos = prompt.find(spec["text"][:80])
    scaffold_pos = prompt.find("参考候補")
    json_pos = prompt.rfind("JSON:")
    assert piece_pos != -1, "the body piece must survive verbatim"
    assert piece_pos < scaffold_pos < json_pos, "body → candidates → JSON: ordering broken"
    assert prompt.count("<<<\n") == 1, "only the target body may use the target delimiter"
    assert "合成薬A 5mg" in prompt
    # the whole piece is present, not just its head
    assert spec["text"] in prompt

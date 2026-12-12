"""The candidate fingerprint hashes interpretation but not selection-only extract keys (O-11 approved).

``upgrade_scope`` and the patient-context switches select which work runs, never
how a fact is read, so writing them no longer moves the fingerprint or drops an
approved canonical promotion. Meaning-preserving code edits do not move it either:
the fingerprint reacts to the meaning-contract version instead of module code
bytes (owner-approved #899). Synthetic configuration only."""
import pytest

import extract_llm
import mcs_config
import semantic_candidate as candidate
from candidate_testkit import approved_config
from semantic_policy import semantic_config

SELECTION_ONLY = [
    {"upgrade_scope": "none"}, {"upgrade_scope": {"project_ids": [3]}}, {"upgrade_scope": "all"},
    {"upgrade_scope": "invalid"}, {"patient_context": {"enabled": False}},
    {"patient_context": {"enabled": True, "publication": False}},
    {"patient_context_nightly": {"enabled": False}},
    {"upgrade_scope": "none", "patient_context": {"enabled": False}},
]
INTERPRETATION = [{"patient_state_context": True}, {"prefilter": False}]
MISMATCH = "config: semantic_fact_source_evidence_mismatch"


def test_only_the_three_selection_keys_are_named():
    assert candidate.SELECTION_ONLY_EXTRACT == ("upgrade_scope", "patient_context", "patient_context_nightly")


@pytest.mark.parametrize("extract", SELECTION_ONLY, ids=repr)
def test_the_active_fingerprint_ignores_selection_only_settings(extract):
    base = candidate.candidate_fingerprint({})
    assert candidate.candidate_fingerprint({"extract": extract}) == base
    with_state = {"extract": {"patient_state_context": True}}
    assert candidate.candidate_fingerprint({"extract": {**with_state["extract"], **extract}}) == (
        candidate.candidate_fingerprint(with_state))


@pytest.mark.parametrize("extract", INTERPRETATION, ids=repr)
def test_interpretation_settings_still_move_the_fingerprint(extract):
    assert candidate.candidate_fingerprint({"extract": extract}) != candidate.candidate_fingerprint({})


def test_the_meaning_contract_version_moves_the_fingerprint(monkeypatch):
    before = candidate.candidate_fingerprint({})
    monkeypatch.setattr(candidate, "MEANING_CONTRACT_VERSION", candidate.MEANING_CONTRACT_VERSION + 1)
    assert candidate.candidate_fingerprint({}) != before


def test_meaning_preserving_code_edits_do_not_move_the_fingerprint(monkeypatch):
    """Rehashing the pipeline after a behaviour-preserving edit keeps the identity:
    only the contract version, prompts, schemas, models and interpretation
    settings feed it. The swap must stay behaviourally irrelevant by construction."""
    import types
    import extract_llm_call_context as context
    before = candidate.candidate_fingerprint({})
    code = compile('def _choose_slot():\n    return 987\n', '<synthetic-helper>', 'exec')
    function_code = next(value for value in code.co_consts if isinstance(value, types.CodeType))
    replacement = types.FunctionType(function_code, context._choose_slot.__globals__, '_choose_slot')
    monkeypatch.setattr(context, '_choose_slot', replacement)
    monkeypatch.setattr(candidate, '_LOADED_SOURCES', None)
    assert candidate.candidate_fingerprint({}) == before


def test_the_format_probe_memory_does_not_move_the_fingerprint(monkeypatch):
    """A local endpoint's learned format fallback is runtime evidence, not an interpretation input."""
    import patient_context_quality_controller as controller
    before = candidate.candidate_fingerprint({})
    monkeypatch.setitem(controller._FORMAT_MODES, ('synthetic-endpoint', 'synthetic-model'), ('plain', 0.0))
    monkeypatch.setattr(candidate, '_LOADED_SOURCES', None)
    assert candidate.candidate_fingerprint({}) == before


def test_function_constants_in_the_meaning_witness_ignore_code_bytes():
    """A callable kept as a declarative constant is versioned by the meaning contract,
    not by byte-identical implementation details; exact identity callers still pin bytes."""
    import types
    import extract_llm_call_context as context

    def function(source):
        code = compile(source, '<synthetic-helper>', 'exec')
        function_code = next(value for value in code.co_consts if isinstance(value, types.CodeType))
        return types.FunctionType(function_code, context._choose_slot.__globals__, 'helper')

    one = function('def helper():\n    return 1\n')
    two = function('def helper():\n    return 2\n')
    assert candidate._constant(one, meaning=True) == candidate._constant(two, meaning=True)
    assert candidate.constant_identity(one) != candidate.constant_identity(two)


@pytest.mark.parametrize("extract", SELECTION_ONLY, ids=repr)
def test_writing_a_selection_key_keeps_the_canonical_approval(extract):
    cfg = approved_config({"semantic": {"fact_source": "canonical"}})
    policy, errors = semantic_config(cfg)
    assert policy["fact_source"] == "canonical" and not errors
    changed = {**cfg, "extract": extract}
    policy, errors = semantic_config(changed)
    assert policy["fact_source"] == "canonical" and not errors, extract


@pytest.mark.parametrize("extract", INTERPRETATION, ids=repr)
def test_writing_an_interpretation_key_still_drops_the_canonical_approval(extract, monkeypatch):
    cfg = approved_config({"semantic": {"fact_source": "canonical"}})
    changed = {**cfg, "extract": extract}
    policy, errors = semantic_config(changed)
    assert errors == [MISMATCH] and policy["fact_source"] == "legacy" and policy["mode"] == "off"
    monkeypatch.setattr(extract_llm.semantic_policy, "runtime_key_present", lambda cfg, root: False)
    assert extract_llm.legacy_admissions(None, changed) == set()
    assert f"semantic: 意味解析の設定を確認してください（詳細: {MISMATCH}）" in mcs_config.validate_config(
        {"mcs_login_id": "synthetic", "notify_target": "slack:#synthetic", **changed})[0]

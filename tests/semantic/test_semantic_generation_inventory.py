"""Inventory of semantic generation inputs and deliberate exemptions."""
import clinical_chunking
import semantic_extraction
import semantic_facts
import semantic_llm
import semantic_policy
import semantic_runtime as runtime
import semantic_store
from inference_version import CURRENT_VERSION
from semantic_testkit import _cfg


def _base_scfg():
    return semantic_policy.runtime_config(_cfg('assist'))[0]


def test_execution_generation_ignores_scope_mode_budgets_and_candidate_identity():
    scfg = _base_scfg()
    base = runtime.execution_generation(scfg, local_model='synthetic-local')
    changes = {
        'mode': 'off',
        'summary_mode': 'off',
        'loop_mode': 'off',
        'project_ids': [999],
        'daily_request_budget': 1,
        'until': '2999-01-01T00:00:00+09:00',
        'candidate_fingerprint': 'synthetic-candidate',
        'extract_qc': False,
    }
    for key, value in changes.items():
        changed = dict(scfg)
        changed[key] = value
        assert runtime.execution_generation(changed, local_model='synthetic-local') == base, key


def test_execution_generation_tracks_each_interpretation_contract_key():
    scfg = _base_scfg()
    base = runtime.execution_generation(scfg, local_model='synthetic-local')
    changes = {
        'model': 'jev-synthetic-other',
        'match_threshold': 0.71,
        'nomatch_threshold': 0.29,
        'calibration_version': 'synthetic-test-v2',
        'fact_source': 'shadow',
    }
    for key, value in changes.items():
        changed = dict(scfg)
        changed[key] = value
        assert runtime.execution_generation(changed, local_model='synthetic-local') != base, key
    changed = dict(scfg)
    changed['extra_propositions'] = ['E01']
    assert runtime.execution_generation(changed, local_model='synthetic-local') != base


def test_execution_generation_tracks_the_producer_model_not_interpretation_receipts():
    scfg = _base_scfg()
    local = runtime.execution_generation(scfg, local_model='synthetic-local-a')
    other_local = runtime.execution_generation(scfg, local_model='synthetic-local-b')
    assert local != other_local
    assert runtime.interpretation_generation(scfg) != local


def test_execution_generation_ignores_prompt_formatting(monkeypatch):
    scfg = _base_scfg()
    before = runtime.execution_generation(scfg, local_model='synthetic-local')
    monkeypatch.setattr(semantic_llm, '_FACT_V2_PROMPT', semantic_llm._FACT_V2_PROMPT + '\n')
    assert runtime.execution_generation(scfg, local_model='synthetic-local') == before


def test_execution_generation_tracks_a_meaning_bump(monkeypatch):
    scfg = _base_scfg()
    before = runtime.execution_generation(scfg, local_model='synthetic-local')
    monkeypatch.setattr(semantic_extraction, 'v2_meaning_generation',
                        lambda *, request_following=False: 'semantic-extraction/v2/facts/2')
    assert runtime.execution_generation(scfg, local_model='synthetic-local') != before


def test_v2_generation_one_keeps_its_pre_split_spelling():
    expected = (f'inference:{CURRENT_VERSION}|synthetic-local|84cb8504dca4d861'
                f'|plan:{clinical_chunking.PLAN_VERSION}|size:3000')
    assert semantic_extraction.v2_generation('synthetic-local') == expected


def test_v2_meaning_one_digest_table_matches_current_prompts():
    digests = semantic_extraction._FACT_V2_MEANING_ONE_PROMPT_DIGESTS
    assert semantic_facts.text_sha256(semantic_llm._FACT_V2_PROMPT)[:16] in \
        digests['semantic-extraction/v2/facts/1']
    assert semantic_facts.text_sha256(semantic_llm._FACT_V2_REQUEST_FOLLOWING_PROMPT)[:16] in \
        digests['semantic-extraction/v2/request-following/1']


def test_bundle_fingerprint_ignores_fact_v2_prompt_formatting(monkeypatch):
    members = [{'message_id': 1}]
    before = semantic_store.bundle_fingerprint(members)
    monkeypatch.setattr(semantic_llm, '_FACT_V2_PROMPT', semantic_llm._FACT_V2_PROMPT + '\n')
    monkeypatch.setattr(semantic_llm, '_FACT_V2_REPAIR_SUFFIX',
                        semantic_llm._FACT_V2_REPAIR_SUFFIX + '\n')
    assert semantic_store.bundle_fingerprint(members) == before


def test_bundle_fingerprint_tracks_fact_v2_meaning_bump(monkeypatch):
    members = [{'message_id': 1}]
    before = semantic_store.bundle_fingerprint(members)
    monkeypatch.setattr(semantic_extraction, 'v2_meaning_generation',
                        lambda *, request_following=False: 'semantic-extraction/v2/facts/2')
    assert semantic_store.bundle_fingerprint(members) != before


def test_generation_one_frozen_prompts_match_the_compatibility_digests():
    assert semantic_facts.text_sha256(semantic_llm._FACT_V2_PROMPT_GENERATION1) == \
        '84cb8504dca4d861f8db4d3166b14ad82b1f868bc336b5bd5f5176d8acc85c82'
    assert semantic_facts.text_sha256(semantic_llm._FACT_V2_REPAIR_SUFFIX_GENERATION1) == \
        '913728eb4790df96503d2ae37463873152e0e8d2b1e0c00934ddd98517607e27'

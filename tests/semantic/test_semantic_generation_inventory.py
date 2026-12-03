"""Inventory of semantic generation inputs and deliberate exemptions."""
import semantic_policy
import semantic_runtime as runtime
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

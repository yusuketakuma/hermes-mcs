"""Candidate identity covers cloud interpretation code and the send contract, never mode, keys or scope."""
import json

import pytest

import cloud_policy
import mcs_util
import semantic_candidate as candidate
from candidate_testkit import approved_config
from test_cloud_response_recovery import legacy_cloud_routes


def test_cloud_sources_cover_client_methods_and_real_modules():
    assert {"cloud_client", "anthropic_client", "cloud_policy", "bounded_http", "patient_context_refresh"} <= set(candidate._MODULES)
    sources = candidate._sources()
    assert all(sources[name] for name in ("cloud_client", "anthropic_client", "cloud_policy", "bounded_http", "patient_context_refresh"))


def test_candidate_source_witness_includes_immutable_price_snapshot(monkeypatch):
    from types import MappingProxyType
    import openai_client

    before = candidate._sources()["openai_client"]
    key = (openai_client.MODEL, openai_client.PRICE_VERSION)
    changed = dict(openai_client.PRICE_SNAPSHOTS)
    changed[key] = MappingProxyType({**changed[key], "price_valid_until": "2099-01-01"})
    monkeypatch.setattr(openai_client, "PRICE_SNAPSHOTS", MappingProxyType(changed))
    assert candidate._sources()["openai_client"] != before


def test_explicit_off_and_dry_run_never_read_credentials(monkeypatch):
    monkeypatch.setattr(cloud_policy, "provider_key",
                        lambda *_args, **_kwargs: pytest.fail("inactive route read credentials"))
    for mode in ("off", "dry_run"):
        for provider in ("auto", "anthropic", "openai"):
            assert candidate._cloud_contract({"cloud_llm": {
                "mode": mode, "project_ids": [1], "provider": provider}}) is None


# Declares the semantic cloud contract (an explicit null keeps it) without opening a send window.
PLANNED = {"project_ids": [1], "semantic_backlog_until": None}


def _forbid_keys_and_review(monkeypatch):
    import external_transfer

    def forbidden(*_args, **_kwargs):
        pytest.fail("the candidate contract read a key or the facility review")
    for name in ("provider_key", "api_key", "selected_key", "resolve_settings", "resolve_selection"):
        monkeypatch.setattr(cloud_policy, name, forbidden)
    monkeypatch.setattr(external_transfer, "status", forbidden)


@pytest.mark.parametrize("provider", ["auto", "anthropic", "openai"])
def test_mode_scope_and_caps_never_change_the_contract_or_read_keys(monkeypatch, provider):
    _forbid_keys_and_review(monkeypatch)
    omitted = candidate._cloud_contract({"cloud_llm": {**PLANNED, "provider": provider}})
    assert omitted and all(pin.keys() == {"backlog", "quality_repair"} for _name, pin in omitted)
    for mode in ("off", "dry_run", "shadow", "on"):
        block = {**PLANNED, "provider": provider, "mode": mode}
        assert candidate._cloud_contract({"cloud_llm": block}) == omitted
        for change in ({"project_ids": [2]}, {"exclude_project_ids": [1]},
                       {"daily_cost_limit_usd": None, "monthly_cost_limit_usd": None}):
            assert candidate._cloud_contract({"cloud_llm": {**block, **change}}) == omitted


@pytest.mark.parametrize("mode", [None, "off", "dry_run", "shadow", "on"])
def test_fingerprint_is_the_same_for_every_mode_with_or_without_a_key(monkeypatch, mode):
    key = [None]
    monkeypatch.setattr(cloud_policy, "provider_key", lambda *_a, **_kw: key[0])
    base = {**PLANNED, "provider": "openai", "model": "gpt-6-luna"}
    expected = candidate.candidate_fingerprint({"cloud_llm": base})   # mode left out, no key
    cfg = {"cloud_llm": base if mode is None else {**base, "mode": mode}}
    assert candidate._cloud_contract(cfg) is not None
    assert candidate.candidate_fingerprint(cfg) == expected
    key[0] = "synthetic-key"
    assert candidate.candidate_fingerprint(cfg) == expected
    assert "synthetic-key" not in json.dumps(candidate._cloud_contract(cfg))


@pytest.mark.parametrize("change", [
    {"model": "gpt-6.1-sol"},
    {"provider_profiles": {"openai": {"quality_repair": "sol-medium"}}},
    {"profiles": {"backlog": "sol-high"}},
    {"provider": "anthropic", "model": "claude-haiku-5-5"},
])
def test_a_changed_model_profile_or_provider_changes_the_fingerprint(monkeypatch, change):
    monkeypatch.setattr(cloud_policy, "provider_key", lambda *_a, **_kw: "synthetic-key")
    base = {**PLANNED, "mode": "on", "provider": "openai", "model": "gpt-6-luna"}
    before = candidate.candidate_fingerprint({"cloud_llm": base})
    for mode in ("on", "off"):
        assert candidate.candidate_fingerprint({"cloud_llm": {**base, **change, "mode": mode}}) != before


def test_canonical_approval_survives_mode_and_key_changes_but_not_a_model_change(tmp_path, monkeypatch):
    monkeypatch.setattr(mcs_util, "HOME", str(tmp_path))
    key = [None]
    monkeypatch.setattr(cloud_policy, "provider_key", lambda *_a, **_kw: key[0])
    cfg = approved_config({"semantic": {"mode": "assist", "project_ids": [1],
                                       "fact_source": "canonical"},
                           "cloud_llm": {**PLANNED, "mode": "off"}})
    report = cfg["semantic"]["fact_source_evidence"]
    identity = cfg["semantic"]["fact_source_approval"]
    receipt = tmp_path / "data" / "semantic_approvals" / (identity + ".json")
    before = receipt.read_bytes()
    for mode, present in (("off", None), ("on", None), ("on", "synthetic-key"),
                          ("dry_run", "synthetic-key"), ("shadow", None)):
        key[0] = present
        cfg["cloud_llm"]["mode"] = mode
        assert candidate.promotion_problem(cfg, report) is None
        assert candidate.approval_matches(cfg, report, identity)
    cfg["cloud_llm"]["model"] = "gpt-6.1-sol"
    assert candidate.promotion_problem(cfg, report) == "candidate_mismatch"
    assert not candidate.approval_matches(cfg, report, identity)
    assert receipt.read_bytes() == before


def test_contract_lists_only_the_providers_that_may_send(monkeypatch):
    _forbid_keys_and_review(monkeypatch)

    def providers(**block):
        return [name for name, _pin in candidate._cloud_contract({"cloud_llm": {**PLANNED, **block}})]
    assert providers() == ["anthropic", "openai"]
    assert providers(provider_order=["openai", "anthropic"]) == ["openai", "anthropic"]
    assert providers(provider="openai") == ["openai"]
    assert providers(model="gpt-6-luna") == ["openai"]


@legacy_cloud_routes()
def test_semantic_profiles_are_part_of_candidate_contract(monkeypatch):
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *_a, **_kw: 'synthetic-key')
    cfg = {'cloud_llm': {'mode': 'on', 'project_ids': [1], 'provider': 'openai',
                         'profiles': {'backlog': 'luna-medium', 'quality_repair': 'sol-high'}}}
    first = dict(candidate._cloud_contract(cfg))
    assert first['openai']['backlog']['effort'] == 'medium'
    assert first['openai']['quality_repair']['effort'] == 'high'
    before = candidate.candidate_fingerprint(cfg)
    cfg['cloud_llm']['profiles']['quality_repair'] = 'sol-medium'
    assert candidate.candidate_fingerprint(cfg) != before
    assert 'synthetic-key' not in json.dumps(candidate._cloud_contract(cfg))


def test_loaded_code_contract_never_reads_credentials_and_does_not_lend_mutable_state(monkeypatch):
    import semantic_jev
    captures = []
    def sources():
        captures.append(True)
        return {'synthetic_module': 'a' * 64}
    monkeypatch.setattr(candidate, '_LOADED_SOURCES', None)
    monkeypatch.setattr(candidate, '_sources', sources)
    monkeypatch.setattr(cloud_policy, 'api_key', lambda *_: pytest.fail('code witness read a credential'))
    monkeypatch.setattr(semantic_jev, 'api_key', lambda *_: pytest.fail('code witness read a credential'))
    first = candidate.loaded_source_contract()
    first.clear()
    assert candidate.loaded_source_contract() == {'synthetic_module': 'a' * 64}
    assert captures == [True]


@pytest.mark.parametrize('provider', ['auto', 'anthropic', 'openai'])
@pytest.mark.parametrize('mode', [None, 'off', 'dry_run', 'shadow', 'on'])
def test_closed_semantic_route_never_resolves_credentials(monkeypatch, provider, mode):
    def forbidden(*args, **kwargs):
        pytest.fail('closed semantic route resolved credentials')
    monkeypatch.setattr(cloud_policy, 'resolve_settings', forbidden)
    monkeypatch.setattr(cloud_policy, 'provider_key', forbidden)
    monkeypatch.setattr(cloud_policy, 'selected_key', forbidden)
    block = {'provider': provider, 'project_ids': [1]}
    if mode is not None:
        block['mode'] = mode
    assert not cloud_policy.send_route('semantic_backlog')
    assert candidate._cloud_contract({'cloud_llm': block}) is None


def test_closed_cloud_settings_do_not_change_local_candidate_or_weaken_approval(tmp_path, monkeypatch):
    monkeypatch.setattr(mcs_util, 'HOME', str(tmp_path))
    def forbidden(*args, **kwargs):
        pytest.fail('local candidate resolved cloud credentials')
    monkeypatch.setattr(cloud_policy, 'resolve_settings', forbidden)
    cfg = approved_config({'semantic': {'mode': 'assist', 'project_ids': [1],
                                       'fact_source': 'canonical'}})
    report = cfg['semantic']['fact_source_evidence']
    identity = cfg['semantic']['fact_source_approval']
    receipt = tmp_path / 'data' / 'semantic_approvals' / (identity + '.json')
    before = receipt.read_bytes()
    fingerprint = candidate.candidate_fingerprint(cfg)
    cfg['cloud_llm'] = {'mode': 'on', 'project_ids': [1], 'provider': 'auto',
                        'profiles': {'backlog': 'sol-high'}}
    assert candidate.candidate_fingerprint(cfg) == fingerprint
    assert candidate.promotion_problem(cfg, report) is None
    assert candidate.approval_matches(cfg, report, identity)
    cfg['local_llm'] = {'model': 'synthetic-changed-local-model'}
    assert candidate.candidate_fingerprint(cfg) != fingerprint
    assert candidate.promotion_problem(cfg, report) == 'candidate_mismatch'
    assert not candidate.approval_matches(cfg, report, identity)
    assert receipt.read_bytes() == before

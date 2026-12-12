"""Candidate identity covers cloud interpretation code, never the cloud send contract, mode, keys or scope."""

import pytest

import cloud_policy
import mcs_util
import semantic_candidate as candidate
from candidate_testkit import approved_config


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


# Declares a semantic cloud route without opening a send window.
PLANNED = {"project_ids": [1], "semantic_backlog_until": None}


def _forbid_keys_and_review(monkeypatch):
    import external_transfer

    def forbidden(*_args, **_kwargs):
        pytest.fail("the candidate fingerprint read a key or the facility review")
    for name in ("provider_key", "api_key", "selected_key", "resolve_settings", "resolve_selection"):
        monkeypatch.setattr(cloud_policy, name, forbidden)
    monkeypatch.setattr(external_transfer, "status", forbidden)


@pytest.mark.parametrize("provider", ["auto", "anthropic", "openai"])
def test_cloud_mode_scope_caps_and_send_windows_never_change_the_fingerprint(monkeypatch, provider):
    _forbid_keys_and_review(monkeypatch)
    expected = candidate.candidate_fingerprint({})
    for mode in (None, "off", "dry_run", "shadow", "on"):
        block = {**PLANNED, "provider": provider}
        if mode is not None:
            block["mode"] = mode
        for change in ({}, {"project_ids": [2]}, {"exclude_project_ids": [1]},
                       {"daily_cost_limit_usd": None, "monthly_cost_limit_usd": None},
                       {"semantic_backlog_until": "2999-01-01T00:00:00+09:00"}):
            assert candidate.candidate_fingerprint({"cloud_llm": {**block, **change}}) == expected


@pytest.mark.parametrize("change", [
    {"model": "gpt-6.1-sol"},
    {"provider_profiles": {"openai": {"quality_repair": "sol-medium"}}},
    {"profiles": {"backlog": "sol-high"}},
    {"provider": "anthropic", "model": "claude-haiku-5-5"},
])
def test_a_changed_cloud_model_profile_or_provider_does_not_change_the_fingerprint(monkeypatch, change):
    _forbid_keys_and_review(monkeypatch)
    base = {**PLANNED, "mode": "on", "provider": "openai", "model": "gpt-6-luna"}
    before = candidate.candidate_fingerprint({"cloud_llm": base})
    for mode in ("on", "off"):
        assert candidate.candidate_fingerprint({"cloud_llm": {**base, **change, "mode": mode}}) == before


def test_canonical_approval_survives_cloud_mode_key_and_contract_changes(tmp_path, monkeypatch):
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
    for change in ({"model": "gpt-6.1-sol"},
                   {"provider_profiles": {"openai": {"quality_repair": "sol-medium"}}},
                   {"provider": "anthropic", "model": "claude-haiku-5-5"},
                   {"semantic_backlog_until": "2999-01-01T00:00:00+09:00"}):
        cfg["cloud_llm"].update(change)
        assert candidate.promotion_problem(cfg, report) is None
        assert candidate.approval_matches(cfg, report, identity)
    cfg["local_llm"] = {"model": "synthetic-changed-local-model"}
    assert candidate.promotion_problem(cfg, report) == "candidate_mismatch"
    assert not candidate.approval_matches(cfg, report, identity)
    assert receipt.read_bytes() == before


def test_split_provider_key_choice_does_not_revoke_canonical_approval(tmp_path, monkeypatch):
    """A key changing the selected provider rewrites the split execution view, never the candidate."""
    import provider_settings

    monkeypatch.setattr(mcs_util, "HOME", str(tmp_path))
    cfg = approved_config({"semantic": {"mode": "assist", "project_ids": [1],
                                       "fact_source": "canonical"},
                           "cloud_llm": {**PLANNED, "mode": "off", "provider": "auto"}})
    report = cfg["semantic"]["fact_source_evidence"]
    identity = cfg["semantic"]["fact_source_approval"]
    owners = {model: name for name, model in cloud_policy.PROVIDERS.items()}
    providers = {name: {"model": model} for name, model in cloud_policy.PROVIDERS.items()}
    providers["jev"] = {}
    views = [
        provider_settings.execution_view(
            cfg, providers, selected_provider=selected, model_owners=owners)
        for selected in ("anthropic", "openai")
    ]
    assert views[0]["cloud_llm"]["model"] != views[1]["cloud_llm"]["model"]
    assert candidate.candidate_fingerprint(views[0]) == candidate.candidate_fingerprint(views[1])
    for view in views:
        assert candidate.promotion_problem(view, report) is None
        assert candidate.approval_matches(view, report, identity)


def test_loaded_code_contract_never_reads_credentials_and_does_not_lend_mutable_state(monkeypatch):
    import semantic_jev
    captures = []
    def sources():
        captures.append(True)
        return {'synthetic_module': 'a' * 64}
    monkeypatch.setattr(candidate, '_LOADED_SOURCES', None)
    monkeypatch.setattr(candidate, '_constants_witness', sources)
    monkeypatch.setattr(cloud_policy, 'api_key', lambda *_: pytest.fail('code witness read a credential'))
    monkeypatch.setattr(semantic_jev, 'api_key', lambda *_: pytest.fail('code witness read a credential'))
    first = candidate.loaded_source_contract()
    first.clear()
    assert candidate.loaded_source_contract() == {'synthetic_module': 'a' * 64}
    assert captures == [True]


def test_closed_cloud_settings_do_not_change_local_candidate_or_weaken_approval(tmp_path, monkeypatch):
    monkeypatch.setattr(mcs_util, 'HOME', str(tmp_path))
    _forbid_keys_and_review(monkeypatch)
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

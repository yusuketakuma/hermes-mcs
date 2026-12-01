"""Setup consent previews provider selection from booleans without reading keys."""
import copy

import pytest

import cloud_policy
import cloud_profile_contract
import mcs_util
import semantic_policy
import setup_wizard


@pytest.mark.parametrize('block,presence,provider,mode,sending', [
    ({}, {'openai': True}, 'openai', 'on', True),
    ({}, {'anthropic': True}, 'anthropic', 'on', True),
    ({}, {'anthropic': True, 'openai': True}, 'anthropic', 'on', True),
    ({'provider_order': ['openai', 'anthropic']}, {'anthropic': True, 'openai': True}, 'openai', 'on', True),
    ({'provider': 'openai'}, {'anthropic': True, 'openai': True}, 'openai', 'on', True),
    ({'provider': 'anthropic'}, {'openai': True}, 'anthropic', 'off', False),
    ({'provider': 'openai'}, {'anthropic': True}, 'openai', 'off', False),
    ({}, {}, 'anthropic', 'off', False),
    ({'mode': 'on', 'project_ids': None, 'provider': 'openai'}, {}, 'openai', 'on', False),
    ({'mode': 'off', 'provider': 'openai'}, {'openai': True}, 'openai', 'off', False),
    ({'mode': 'dry_run', 'project_ids': None, 'provider': 'openai'}, {'openai': True}, 'openai', 'dry_run', False),
    ({'mode': 'shadow', 'project_ids': None, 'provider': 'openai'}, {'openai': True}, 'openai', 'shadow', True),
    ({'daily_cost_limit_usd': None, 'monthly_cost_limit_usd': None}, {'openai': True}, 'openai', 'off', False),
])
def test_consent_matches_selected_provider_and_send_mode(monkeypatch, capsys, block, presence,
                                                       provider, mode, sending):
    cfg = {'notify_target': 'slack:synthetic', 'cloud_llm': block}
    before = copy.deepcopy(cfg)
    def no_key_read(*args, **kwargs):
        pytest.fail('consent must use presence, never read a credential')
    for name in ('selected_key', 'provider_key', 'api_key', 'resolve_settings'):
        monkeypatch.setattr(cloud_policy, name, no_key_read)
    monkeypatch.setattr(setup_wizard, 'ask', lambda *args, **kwargs: False)
    assert setup_wizard.confirm_save(cfg, plugin_profile=None, key_presence=presence) is False
    output = capsys.readouterr().out
    assert f"AI利用先: {provider} / モデル {cloud_policy.PROVIDERS[provider]}" in output
    assert f'外部AI追加処理: {mode} /' in output
    assert ('患者名を含む投稿本文・参考文脈を匿名化せず' in output) is sending
    if sending:
        label = 'OpenAI' if provider == 'openai' else 'Anthropic'
        assert f'選択した{label}のAPIへ送信します' in output
        assert '患者コンテキストの作成・更新と同じコンテキストの品質修復' in output
    assert '対象の再抽出で' not in output
    assert 'OpenAI・Anthropicへの個別の投稿・添付OCR・意味解析の新規送信は行いません' in output
    assert '過去の課金済み回答や送信結果不明の回復・保留は維持します' in output
    assert '通常解析:' not in output
    assert cfg == before


def test_openai_preview_uses_only_patient_context_profiles(monkeypatch, capsys):
    calls = []

    def profile(cfg, settings, *, route, purpose):
        assert route == 'patient_context'
        calls.append(purpose)
        return {'model': 'synthetic-' + purpose, 'effort': 'low'}, []

    monkeypatch.setattr(cloud_profile_contract, 'profile_for_settings', profile)
    monkeypatch.setattr(setup_wizard, 'ask', lambda *a, **k: False)
    cfg = {'cloud_llm': {'provider': 'openai'}}
    before = copy.deepcopy(cfg)
    assert setup_wizard.confirm_save(cfg, plugin_profile=None,
                                     key_presence={'openai': True}) is False
    assert calls == ['patient_context', 'quality_repair']
    assert '同じ患者コンテキストの品質修復: synthetic-quality_repair' in capsys.readouterr().out
    assert cfg == before


def test_existing_key_preview_reads_only_presence_problem_codes(monkeypatch, capsys):
    seen = []
    def problem(name):
        seen.append(name)
        return None if name == 'MCS_OPENAI_API_KEY' else 'key_missing'
    monkeypatch.setattr(mcs_util, 'private_env_problem', problem)
    monkeypatch.setattr(cloud_policy, 'selected_key', lambda *a, **k: pytest.fail('credential read'))
    monkeypatch.setattr(cloud_policy, 'provider_key', lambda *a, **k: pytest.fail('credential read'))
    # confirm_save asks runtime_key_present, which reads the Jev key through semantic_jev.
    monkeypatch.setattr(semantic_policy.jev, 'api_key', lambda root: None)
    monkeypatch.setattr(setup_wizard, 'ask', lambda *args, **kwargs: False)
    setup_wizard.confirm_save({'notify_target': 'slack:synthetic'}, plugin_profile=None)
    assert seen == ['MCS_ANTHROPIC_API_KEY', 'MCS_OPENAI_API_KEY']
    assert 'AI利用先: openai' in capsys.readouterr().out

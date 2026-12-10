"""Freeze the sealed provider-header output before display consolidation."""
import json

import pytest

import notify_render
import processing_route
from adapters.discord.cards import _zones
from adapters.lineworks.cards import _face_nodes
from adapters.slack.presentation import render_parts

OPENAI_ICON = "https://avatars.githubusercontent.com/u/14957082?v=4"
JEV_ICON = "https://framerusercontent.com/images/aNFzSFxM4fjICmnibw7npfZjcQ.png"


def _sequence_parts(display_version):
    states = {"anthropic": "unknown", "openai": "done", "jev": "pending", "local": "partial"}
    visible = list(processing_route.PROVIDERS)
    sequence = ["openai", "jev"]
    text = ("合成情報 · 解析中 · 採用結果の処理順: OpenAI → Jev · "
            + processing_route.provider_text(states, visible, sequence))
    return {"provider_states_version": 4, "processing_display_version": display_version,
            "containers": [
                {"type": "heading", "text": "合成患者"},
                {"type": "text", "provider_scope": "header", "provider_states": states.copy(),
                 "visible_providers": visible, "processing_status": "processing",
                 "provider_sequence": sequence, "text": text},
                {"type": "text", "rule": True, "text": "10-01 09:00 合成投稿",
                 "provider_states": states.copy()},
                {"type": "text", "text": "📋 合成要約"}],
            "footer": [{"type": "text", "text": "合成フッター"}], "action_rows": []}


def _context_parts(display_version):
    states = {"anthropic": "unknown", "openai": "unknown", "jev": "done", "local": "pending"}
    visible = ["jev", "local"]
    progress = {"proof_version": 1, "percent": 45, "stage": "sources", "held": True,
                "source_sig": "a" * 64, "observed_at": 1.0}
    text = "1投稿 · 解析中 · 👤 45% ⏸ · " + processing_route.provider_text(states, visible)
    return {"provider_states_version": 4, "processing_display_version": display_version,
            "containers": [
                {"type": "heading", "text": "合成患者"},
                {"type": "text", "provider_scope": "header", "provider_states": states.copy(),
                 "visible_providers": visible, "processing_status": "processing",
                 "provider_sequence": None, "context_progress": progress, "text": text},
                {"type": "text", "rule": True, "text": "10-01 09:00 合成投稿",
                 "provider_states": states.copy()},
                {"type": "text", "text": "📋 合成要約"}],
            "footer": [], "action_rows": []}


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@pytest.mark.parametrize("display_version,mark", [(1, "…"), (2, "…"), (3, "…"), (4, "⏳")])
def test_sequence_header_output_is_frozen_for_every_display_version(display_version, mark):
    parts = _sequence_parts(display_version)
    line = f"合成情報 · ◐ 未完了 · OpenAI ✓  Jev {mark}  💻 ◐"
    assert notify_render.display_text(parts) == (
        f"合成患者\n{line}\n────────────\n10-01 09:00 合成投稿\n📋 合成要約\n"
        "────────────\n合成フッター")
    assert _zones({"kind": "thread", "parts": parts}, str) == (
        [["## 合成患者", line], ["-# 10-01 09:00 合成投稿", "📋 合成要約"]],
        ["-# 合成フッター"])

    slack = render_parts(parts, card_kind="thread")
    assert _json(slack) == _json(json.loads("""[
{"type":"header","text":{"type":"plain_text","text":"合成患者"}},
{"type":"context","elements":[
{"type":"plain_text","text":"合成情報 · ◐ 未完了"},
{"type":"image","image_url":"OPENAI_ICON","alt_text":"OpenAI 実行済み"},
{"type":"plain_text","text":"✓"},
{"type":"image","image_url":"JEV_ICON","alt_text":"Jev 処理待ち"},
{"type":"plain_text","text":"MARK"},
{"type":"plain_text","text":"💻 ◐"}]},
{"type":"divider"},
{"type":"context","elements":[{"type":"plain_text","text":"10-01 09:00 合成投稿"}]},
{"type":"section","expand":true,"text":{"type":"plain_text","text":"📋 合成要約"}},
{"type":"divider"},
{"type":"context","elements":[{"type":"plain_text","text":"合成フッター"}]}
]""".replace("OPENAI_ICON", OPENAI_ICON).replace("JEV_ICON", JEV_ICON).replace("MARK", mark)))

    lineworks = _face_nodes(parts, [])
    assert _json(lineworks) == _json(json.loads("""[
{"type":"text","text":"合成患者","wrap":true,"weight":"bold","size":"lg"},
{"type":"text","text":"合成情報 · ◐ 未完了","wrap":true},
{"type":"box","layout":"baseline","spacing":"sm","contents":[
{"type":"icon","url":"OPENAI_ICON","size":"sm"},
{"type":"text","text":"✓","wrap":true},
{"type":"icon","url":"JEV_ICON","size":"sm"},
{"type":"text","text":"MARK","wrap":true},
{"type":"text","text":"💻 ◐","wrap":true}]},
{"type":"separator"},
{"type":"text","text":"10-01 09:00 合成投稿\\n📋 合成要約","wrap":true},
{"type":"separator"},
{"type":"text","text":"合成フッター","wrap":true}
]""".replace("OPENAI_ICON", OPENAI_ICON).replace("JEV_ICON", JEV_ICON).replace("MARK", mark)))


@pytest.mark.parametrize("display_version,mark", [(3, "…"), (4, "⏳")])
def test_context_header_output_is_frozen_for_context_display_versions(display_version, mark):
    parts = _context_parts(display_version)
    line = f"1投稿 · ◐ 未完了 · 👤 45% ⏸ · Jev ✓  💻 {mark}"
    assert notify_render.display_text(parts) == (
        f"合成患者\n{line}\n────────────\n10-01 09:00 合成投稿\n📋 合成要約")
    assert _zones({"kind": "thread", "parts": parts}, str) == (
        [["## 合成患者", line], ["-# 10-01 09:00 合成投稿", "📋 合成要約"]],
        [])

    slack = render_parts(parts, card_kind="thread")
    assert _json(slack) == _json(json.loads("""[
{"type":"header","text":{"type":"plain_text","text":"合成患者"}},
{"type":"context","elements":[
{"type":"plain_text","text":"1投稿 · ◐ 未完了 · 👤 45% ⏸"},
{"type":"image","image_url":"JEV_ICON","alt_text":"Jev 実行済み"},
{"type":"plain_text","text":"✓"},
{"type":"plain_text","text":"💻 MARK"}]},
{"type":"divider"},
{"type":"context","elements":[{"type":"plain_text","text":"10-01 09:00 合成投稿"}]},
{"type":"section","expand":true,"text":{"type":"plain_text","text":"📋 合成要約"}}
]""".replace("JEV_ICON", JEV_ICON).replace("MARK", mark)))

    lineworks = _face_nodes(parts, [])
    assert _json(lineworks) == _json(json.loads("""[
{"type":"text","text":"合成患者","wrap":true,"weight":"bold","size":"lg"},
{"type":"text","text":"1投稿 · ◐ 未完了 · 👤 45% ⏸","wrap":true},
{"type":"box","layout":"baseline","spacing":"sm","contents":[
{"type":"icon","url":"JEV_ICON","size":"sm"},
{"type":"text","text":"✓","wrap":true},
{"type":"text","text":"💻 MARK","wrap":true}]},
{"type":"separator"},
{"type":"text","text":"10-01 09:00 合成投稿\\n📋 合成要約","wrap":true}
]""".replace("JEV_ICON", JEV_ICON).replace("MARK", mark)))

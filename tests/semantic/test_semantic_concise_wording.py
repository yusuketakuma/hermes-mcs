"""Synthetic before/after coverage for concise semantic wording."""

import semantic_llm
import semantic_render
from semantic_testkit import _seeded


def test_summary_prompt_carries_concise_style_rules():
    assert semantic_llm._CONCISE_STYLE_RULES in semantic_llm._SUMMARY_PROMPT
    for phrase in ("体言止めか短い常体", "全角40字前後", "否定・取消・予定・伝聞・本人以外"):
        assert phrase in semantic_llm._SUMMARY_PROMPT


def test_legacy_code_limitations_render_in_their_concise_form():
    legacy = [
        "要約対象外の情報があります。MCS原文を確認してください。",
        "薬剤の判定が未確定のため要約対象外（原文確認）",
        "対象投稿・文脈に添付2件があります。添付内容は解析していません。",
        "対象投稿または文脈が大きすぎるため要約を生成できませんでした",
        "要約の出力が長すぎるため要約を生成できませんでした",
        "要約を作成できなかったため内容は未確認です（MCS原文確認）",
    ]
    out = semantic_render.summary_limitations({"limitations": list(legacy),
                                               "code_limitations": list(legacy)})
    assert out == [
        "要約対象外あり。原文確認。",
        "薬剤未確定・対象外（原文確認）",
        "添付2件・内容未解析。",
        "入力過大のため要約なし",
        "出力過長のため要約なし",
        "要約未作成・内容未確認（原文確認）",
    ]
    assert all(item not in out for item in legacy)


def test_section_label_before_after_examples():
    before_after = {
        "medication": ("薬剤・処方に関する情報", "薬剤・処方"),
        "status": ("現在の状況（対象投稿時点）", "状況（投稿時点）"),
        "followup": ("未決事項／フォローアップ", "未決・フォロー"),
    }
    for section, (_before, after) in before_after.items():
        assert semantic_render._SECTION_LABEL[section] == after
    assert not ({before for before, _after in before_after.values()} & set(semantic_render._SECTION_LABEL.values()))


def test_new_fixed_limitations_keep_their_provenance_without_generic_notice():
    concise = ["薬剤未確定・対象外（原文確認）", "添付2件・内容未解析。"]
    assert semantic_render.summary_limitations({"limitations": list(concise),
                                                "code_limitations": list(concise)}) == concise


def test_notice_labels_and_attachment_disclosure_are_concise(tmp_path):
    db = _seeded(tmp_path)
    try:
        summary = {
            "claims": [
                {"section": "medication", "claim_kind": "reported_fact", "text": "合成薬 中止"},
                {"section": "followup", "claim_kind": "reported_fact", "text": "明日 返信確認"},
            ],
            "limitations": ["添付1件・内容未解析。"],
            "code_limitations": ["添付1件・内容未解析。"],
        }
        text = semantic_render.render_notice(db.db, 1, 1, summary, "PASS", quality="full")
        assert "\n■ 薬剤・処方\n" not in text  # medication joins the compact important-information block
        assert "\n■ 未決・フォロー\n" in text
        assert "添付1件・内容未解析。" in text
        assert "未決事項／フォローアップ" not in text
        assert "添付内容は解析していません" not in text
    finally:
        db.close()

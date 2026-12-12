#!/usr/bin/env python3
"""A/B evaluation of the semantic fact-extraction prompt on fully synthetic inputs.

It compares the pre-#895 bare prompt against the few-shot + extraction-scaffold
prompt (#895 c). Runs the real local model — execute once, at night, after
explicit approval:  python3 semantic_facts_prompt_eval.py --out result.json

Every input below is invented for this file; no real post wording appears.
Metrics per variant: zero-fact rate, mean fact count, share of evidence
quotes found verbatim in the source, unparseable-output rate."""
import argparse
import json
import sys
import time

# (body, scaffold candidate lines or None) — None means the fallback plain
# prompt shape of a message without a current extraction.
CASES = [
    ("午前の訪問で入浴を実施しました。少し疲れ気味とのことで、次回は短めにします。",
     ["薬剤なし", "症状・状態 疲れ", "背景・経過 入浴実施"]),
    ("合成薬Aを5mgから10mgへ増量しました。眠気の訴えがあります。",
     ["薬剤 合成薬A 10mg increase", "症状・状態 眠気"]),
    ("本人に発熱はありません。娘さんが風邪気味とのことです。",
     ["症状・状態 発熱 否定の文脈かもしれない", "症状・状態 風邪 主体はfamilyかもしれない"]),
    ("明日の往診で合成薬Bの減量を検討します。残薬の確認をお願いします。",
     ["薬剤 合成薬B decrease planned", "依頼・問い合わせ 残薬の確認"]),
    ("了解しました。よろしくお願いします。", []),
    ("ありがとうございました。", None),
    ("血圧が135/82でした。脈拍は78です。特に変わりはありません。",
     ["検査値 血圧 135/82", "検査値 脈拍 78"]),
    ("夜間の疼痛が続いています。合成鎮痛剤の追加を医師に相談済みで、回答待ちです。",
     ["症状・状態 疼痛 ongoing", "薬剤 合成鎮痛剤 planned", "背景・経過 医師に相談済み"]),
    ("本日は散歩を15分実施。転倒はありませんでした。",
     ["症状・状態 転倒 否定の文脈かもしれない", "背景・経過 散歩実施"]),
    ("インスリンの自己注射が難しく、家族が対応しています。",
     ["背景・経過 家族が注射対応", "薬剤 インスリン"]),
    ("朝食は全量摂取、水分は600mLでした。排尿3回、排便なし。",
     ["背景・経過 食事摂取量", "背景・経過 排泄の記録"]),
    ("仙骨部に発赤があり看護師へ報告しました。サイズは2cm程度です。",
     ["症状・状態 発赤", "背景・経過 看護師へ報告"]),
    ("次回のカンファレンスは12月20日です。ご家族も参加予定です。",
     ["背景・経過 カンファレンス予定", "依頼・問い合わせ 家族参加"]),
    ("合成薬Cは先月で中止済みです。現在は合成薬Dのみ継続しています。",
     ["薬剤 合成薬C stop past", "薬剤 合成薬D none current"]),
    ("夜間に何度も目が覚めるとのこと。睡眠の質が落ちています。",
     ["症状・状態 睡眠障害 ongoing"]),
    ("訪問しました。バイタルに異常はなく、会話もはっきりしています。",
     ["症状・状態 バイタル異常 否定の文脈かもしれない"]),
    ("リハビリの先生が来て、歩行練習を20分行いました。",
     ["背景・経過 歩行練習実施"]),
    ("薬の飲み忘れが多いので、一包化を提案しました。検討するとのことです。",
     ["背景・経過 飲み忘れ", "背景・経過 一包化提案"]),
    ("今週は食欲が落ちているようです。体重も1kg減少しました。",
     ["症状・状態 食欲低下", "検査値 体重 1kg減"]),
    ("特に変わりはありません。また来週伺います。", []),
    ("合成薬Eを朝1錠服用しています。残薬は4錠です。",
     ["薬剤 合成薬E none current", "背景・経過 残薬4錠"]),
    ("父が合成薬Fを飲んでいるのですが、飲み合わせが心配です。",
     ["薬剤 合成薬F 主体はfamilyかもしれない", "依頼・問い合わせ 飲み合わせの確認"]),
    ("本日の入浴は体調不良のため中止しました。次回は予定どおり実施します。",
     ["背景・経過 入浴中止", "症状・状態 体調不良"]),
    ("採血の結果、Crは1.1でした。前回とほぼ同じです。",
     ["検査値 Cr 1.1"]),
    ("咳が出るので合成咳止めを頓服で使っています。効果はあったとのこと。",
     ["症状・状態 咳", "薬剤 合成咳止め none current"]),
    ("転倒して膝に打撲がありました。頭は打っていません。",
     ["症状・状態 打撲", "症状・状態 頭部外傷 否定の文脈かもしれない"]),
    ("明日はケアマネが訪問します。状況の共有をお願いします。",
     ["背景・経過 ケアマネ訪問予定", "依頼・問い合わせ 状況共有"]),
    ("嚥下が難しいため、食事はきざみ食に変更しました。",
     ["症状・状態 嚥下困難", "背景・経過 食事形態変更"]),
    ("服用後に吐き気があるとのこと。合成薬Gを一旦中止としました。",
     ["症状・状態 吐き気", "薬剤 合成薬G stop current"]),
    ("本日は定期的な訪問のみ。特記事項はありません。", []),
]


def build_prompts(fact_prompt_plain, scaffold_module):
    """(variant name, prompt builder) for bare / fewshot-only / fewshot+scaffold."""
    def bare(body, _lines):
        return fact_prompt_plain % body
    return [("bare+scaffoldless", bare)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=None)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    sys.path.insert(0, ".")
    import semantic_llm
    import semantic_scaffold
    import mcs_util
    from local_llm import generate

    # bare variant: the prompt minus its few-shot block (pre-#895 shape)
    full_prompt = semantic_llm._FACT_PROMPT
    bare_prompt = full_prompt.split("例1（薄い入力でも、出せるものは出す）:")[0] + "\n本文:\n<<<\n%s\n>>>\nJSON:"

    variants = ("bare", "fewshot", "fewshot+scaffold")
    results = {v: {"n": 0, "zero": 0, "facts": 0, "evidence_bad": 0,
                   "evidence_total": 0, "unparseable": 0, "seconds": 0.0}
               for v in variants}
    cases = CASES[:args.limit] if args.limit else CASES
    for body, scaffold in cases:
        prompts = {}
        prompts["bare"] = bare_prompt % body
        prompts["fewshot"] = full_prompt % body
        if scaffold:
            prompts["fewshot+scaffold"] = (full_prompt % body).rsplit("JSON:", 1)[0] + \
                "\n" + semantic_scaffold.scaffold_section(scaffold) + "JSON:"
        else:
            prompts["fewshot+scaffold"] = prompts["fewshot"]
        for name, prompt in prompts.items():
            started = time.monotonic()
            response = generate(prompt, max_tokens=2048)
            results[name]["seconds"] += time.monotonic() - started
            results[name]["n"] += 1
            parsed = mcs_util.json_answer_object(response) if isinstance(response, str) else None
            if parsed is None or not isinstance(parsed.get("facts"), list):
                results[name]["unparseable"] += 1
                continue
            facts = parsed["facts"]
            if not facts:
                results[name]["zero"] += 1
            results[name]["facts"] += len(facts)
            for fact in facts:
                quote = fact.get("evidence_quote") if isinstance(fact, dict) else None
                if isinstance(quote, str) and quote:
                    results[name]["evidence_total"] += 1
                    if quote not in body:
                        results[name]["evidence_bad"] += 1
    report = {}
    for name, r in results.items():
        n = max(r["n"], 1)
        report[name] = {
            "cases": r["n"],
            "zero_fact_rate": round(r["zero"] / n, 3),
            "mean_facts": round(r["facts"] / n, 2),
            "evidence_mismatch_rate": round(r["evidence_bad"] / max(r["evidence_total"], 1), 3),
            "unparseable_rate": round(r["unparseable"] / n, 3),
            "mean_seconds": round(r["seconds"] / n, 1),
        }
    output = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w") as f:
            f.write(output + "\n")
    print(output)


if __name__ == "__main__":
    main()

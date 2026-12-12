# 日本語の変更記録

実行時の挙動を変えるPRでは、`changes/<課題番号または短い識別子>.json`を追加する。PRのCIが記録を求める範囲は挙動の変化と一致しない（`scripts/development/release_notes.py` の `require_fragment`、`docs/development/RELEASE_NOTES.md`）。
PRを使わないエージェント作業でも、変更と同じcommitで記録する。説明は
「何を実装したか」より「利用者にとって何が変わるか」を先に書く。
schema・運用手順・著名リポジトリとの比較は`docs/development/RELEASE_NOTES.md`を参照。

```json
{
  "category": "fixed",
  "title": "返信が重複して届く問題を修正",
  "summary": "抽出結果が後から届いても、既存の返信投稿を更新するため同じ返信を再投稿しません。",
  "upgrade": "追加操作は不要です。",
  "details": ["配送済みの投稿IDを再利用する。"],
  "refs": ["mcs/notify/"]
}
```

これは形式例であり、実在する変更の記録ではない。実際の変更はコードで検証する。
`category`: `breaking` / `added` / `changed` / `fixed` / `security`。
`upgrade`: 必要操作・既定値・対象・適用条件を明記。「不要」も明記する。
`refs`: PR番号・commit SHA・変更されたソースパスのいずれかを必須とする。
性能向上・精度向上の数値は実測がある場合だけ書く。
`semantic_candidate.py` 自体、同ファイルの `_MODULES`、または `extract_llm_source_contract.py` の `_LOADED_SOURCE_PATHS` に入るファイルを変えるときは、意味の解釈を変える変更かどうかを必ず判断する（ci/meaning_contract_gate.py が強制する）。解釈を変える場合は `MEANING_CONTRACT_VERSION` を上げ、upgrade に候補指紋が変わることと、承認済み（`fact_source=canonical`）の環境では承認を更新するまで意味解析が止まることを書く。shadow では保存済みの結果と品質確認の合格記録が現行として再利用されなくなることも書く。解釈を変えない場合はバージョンを上げず、今回の変更記録に `"meaning_contract": "unchanged"` を新たに書く。モジュールの宣言的な定数（ルール・閾値・パターン）を変える場合は定数そのものが指紋を動かすため、同じく upgrade に無効化の影響を書く。

`build`は記録をversion別の`archive/`へ移動する。archiveは履歴根拠として保持する。

採番は[バージョン番号の方針](../docs/development/RELEASE_NOTES.md#バージョン番号の方針2026-10-23から)に従う。
categoryだけで桁を自動決定せず、実際の機能と公開契約への影響を確認する。

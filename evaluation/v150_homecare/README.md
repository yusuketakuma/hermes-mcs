# v1.5.0 在宅ケアの完全合成評価データ

このディレクトリと `../v150_import_files/` は全て完全合成です。実在人物・施設・投稿・処方・出力ファイル、その匿名化ではありません。

## 内容

- `facility_synthetic.json`: 施設2件・ユニット5件・入居者30人・完全合成投稿84件。同姓・同音・部屋移動・ユニット移動・同室・入院/外泊・引用転載・確認パターンを含みます。
- `resident_matching_cases.json`: 入居者照合60件と期待値。`unknown` と `wrong_resident_assignment` を区別します。
- `visit_schedule_synthetic.json`: 処方・予定・推論用の完全合成データ。うるう年・月末・日数なし・取消し・未来交付・週1回・30行・365日などを含みます。
- `demo_ui_data.json`: 新しい在宅ケア画面用のデモデータ。患者120人（個人宅90人・施設入居者30人）、施設2件（ユニット3と2）、職員3人。未取得・取得失敗・入院中・入居者不明の投稿・確認なし依頼・締めなしの日を含みます。画面例と対応は[在宅ケア画面の完全合成デモ](../../docs/guides/HOMECARE_DEMO_SCREENS.md)を参照してください。
- `../v150_import_files/`: NSIPSではない generic CSV の正常・再送・文字化け・途中切断・患者未一致の例。
- `manifest.json` と `../v150_import_files/manifest.json`: 正準JSONとSHA-256。`resident_matching_rules_baseline.json` は生成器ではなく評価器が作る派生結果です。

## 再生成と確認

```bash
python tests/fixtures/v150_homecare/v150_homecare_generator.py
python tests/fixtures/v150_homecare/v150_homecare_generator.py --check
python evaluation/resident_matching_eval.py evaluation/v150_homecare/resident_matching_cases.json --output evaluation/v150_homecare/resident_matching_rules_baseline.json
```

`--check` は、生成器が毎回同じバイト列を作ることだけを確かめます。ローカルLLM・実MCS・外部サービスには接続しません。`resident_matching_eval.py --candidates` は、モデルの出力を `case_id` と `resident_refs` のJSONに落としたものを読む評価口です。モデルそのものを呼ばず、実際の比較値は許可された環境で別途測ります。

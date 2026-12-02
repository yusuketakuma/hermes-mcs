# 依頼の宛先が Loop 候補に残らない原因の調査（#518）

## 結論

宛先が残らない主因は一つではなく、現行の安全側の設計が3段階で宛先を落としている。

1. **抽出段階**: 依頼文に宛先の文字列が近い形で現れないと、`to` を未検証として落とす。職種語から宛先を推測しないため、暗黙の宛先は残らない。
2. **canonical投影段階**: 検証済みの canonical fact が `request_to` を持っていても、通常の `canonical_projection` は `request_details=True` を付けないので `to` は常に `不明` になる。読取り側は投影を優先するため、元の `extract_llm` に正しい宛先があっても見えなくなる。
3. **Loop候補段階**: `assignee_text` を入れる経路は `request_details=True` の段受領だけで、通常の公開済み Loop 候補生成には供給されていない。段受領自体は `PENDING` で `promotion_ready=False`、公開には監査・所有者判断・200件人確認・較正が必要と明示されている。

このため、宛先が失われるのは単純な表示漏れではなく、「推測しない」安全規則と、canonical化の移行中に詳細を公開しない判断が重なった結果である。

## 経路の照合

- `mcs/extract/llm/extract_llm_prompts.py` は `requests[].to` を職種・続柄の自由文字列として求め、evidence の完全一致引用を要求する。
- `mcs/extract/llm/extract_field_validator.py` の `requests` は、evidence が一意に本文へ落ちることを前提に、`to` が引用内で `<宛先>(さん|様)?(へ|に|宛|まで|、|,)` に近い形で現れない場合に `to` を未確定へ落とす。行動表現・取消し・他者宛ての検査も同じ項目の `unverified` に効く。
- `mcs/semantic/semantic_projection.py` の通常投影は `request_pending` を `{"to": "不明", "from": None, ...}` として作る。`request_details=True` のときだけ、`request_to`・`request_from`・期限原文・条件・kind を移し、同時に `unverified=True` を付ける。
- `structured_view.py` と patient source の読取りは `current_fact_pred` 経由で `canonical_projection` / `semantic_facts_v4` を優先する。したがって、通常投影で `不明` になると、元の `extract_llm` の `to` は読取りでは影に入る。
- `semantic_loops.py` は fact の `assignee_text` と `time_text` をそのまま Loop候補へ移すだけで、欠けた値を本文から再推測しない。`assignee_text` は `project_v2_facts(..., request_details=True)` でだけ作られる。
- `semantic_request_following.py` は宛先つき投影を `request_following_candidate` として `PENDING` に保存し、`promotion_ready=False`、必要ゲートを `request_detail_audit`・`loop_identity_owner_decision`・`extraction_generation_owner_decision`・`human_200_g6`・`calibration` とする。公開済み Loop の identity や承認を自動で変えない。

## 合成再現

`tests/extract/llm/test_request_destination_investigation.py` に、実在しない役職・対象だけを使った20件の基準 probe を追加した。現行validatorでは次の傾向を固定した。

- `薬剤師へ…`・`医師宛に…`・`薬局へ…`・敬称付きは宛先が残る。
- `ケアマネまで…` は職種語そのものではなく `マネ` までの文字列照合になるため宛先が残らない。
- `薬の確認…`・`残薬を確認…` のように薬剤師と書かれていない文では、`to=薬剤師` を返しても未検証で落ちる。
- `確認をお願いします` に `to=不明` を付けた場合は、不明であること自体は確認済みの候補として残る。
- 条件・期限原文・依頼者は引用内にあれば残る。取消し文が続く依頼は未検証になる。
- `家族に…` は他者宛てとして未検証になる。`調剤薬局へ…` のような自由文字列は残り、validator側はプロンプトの固定列挙へ厳密には限定していない。

これは20件すべての個別動作を正しいと決めたものではなく、現在の落ち方を再現可能にする基準である。

## 選択肢の比較

| 案 | 内容 | 長所 | 危険 |
|---|---|---|---|
| A. 宛先語彙の拡張だけ行う | `ケアマネ`・`ケアマネジャー`・`ステーション`・`薬局`などの表記揺れを validator に足す | 小さい。誤推測は増えない | 暗黙宛先は残らない。自由文字列の責務が曖昧なまま |
| B. 抽出promptの宛先語彙とvalidatorを一致させる | prompt・schema・validatorで同じ語彙と自由文字列の扱いを決める | 不一致を減らせる | 語彙決定が owner 判断。医師/看護師/薬剤師以外の粒度が必要 |
| C. canonical投影で `request_to` を通常公開する | `canonical_projection` の `to` に検証済み詳細を載せる | 画面・Loopへの最短経路 | 詳細監査と identity 方針が未完了なので、現行の安全ゲートを越える |
| D. 段受領を公開へ進める | `request_following_candidate` の監査・人確認・較正を完了してから Loop に昇格する | 既存の安全設計に沿う | 220件の人確認と較正が必要で時間がかかる |
| E. 推測で宛先を埋める | 内容語（薬・訪問など）から薬剤師/看護師を推定する | 暗黙宛先を拾える | 「推測で補わない」抽出規則に反し、誤宛先通知の危険が大きい。採用しない |

推奨は、AとBを語彙の owner 判断として先に確定し、C/Dは既存の公開ゲートを通すこと。Eは行わない。

## owner 判断事項

1. `request_to` の正式語彙を何にするか。少なくとも `ケアマネ`/`ケアマネジャー`、`薬局`/`調剤薬局`/`薬剤師`、`ステーション`/`訪問看護師`/`看護師` の対応、家族・本人・その他の扱い。
2. 宛先が文言に無い依頼を `不明` のまま Loop候補に出すか、候補自体を作らないか。
3. `request_details=True` の詳細を通常 `canonical_projection` に昇格してよいか。昇格するなら、`unverified` の意味と表示名をどう分けるか。
4. Loop identity に `assignee_text`・期限原文を含めてよいか。含めると同一依頼の重複・変更追跡の意味が変わる。
5. `evaluation/request_following_review_manifest.json` の220件は `human_review_status=pending`・`promotion_eligible=False` のまま。人確認の実施方法と、結果の保存場所を誰が用意するか。

## 実機で確かめるべきこと

実機では投稿本文や患者名を記録せず、次の集計だけを確認する。

- Loop候補のうち `assignee_text` が null・`不明`・具体的値の件数
- `extract_llm` と `canonical_projection` が同じ投稿で `to` を食い違える件数
- `request_following_candidate` の `PENDING` 件数と生成日
- 宛先が具体的な候補のうち、evidence 内に同じ宛先文字列が無い件数

本調査は実機・実投稿・ローカルLLM・Jevにはアクセスしていない。

# 意味解析 generation の意味契約と実装識別の分離設計（#739）

## 目的

意味解析・抽出の generation を、「結果の意味が変わる契約」「同じ意味の実装詳細」「実行条件」に分ける。目的は、必要な再処理を止めずに、cache整形・retry・性能改善・関係のないコード整理で全履歴を再処理しないことです。

現状の一部 generation は安全側に広く作られています。これは誤って古い結果を再利用しない利点がありますが、患者数と履歴が増える環境では、意味を変えない更新でも全件再処理になり得ます。患者コンテキストでは既に、ファイル hash ではなく手で上げる世代へ分離した前例があります（`docs/specs/patient-context.md`、抽出の `HOLD_EPOCH`、添付抽出の `GENERATION`）。

## 用語

- **意味契約**: 出力の解釈・受理条件・証明できる範囲が変わる識別値。変わったときだけ、それに依存する job/artifact を再評価する。
- **実装識別**: 同じ意味契約をどう実行したかの識別値。cache命中、費用、障害解析、復旧には使うが、それだけでは保存済み結果を失効させない。
- **実行条件**: いつ・どこまで・どの枠で実行するか。新しい処理の選択には使うが、完了済み結果の意味を変えない。

「同じはずの変更で実際の出力が変わる」ことが分かった場合、それは実装詳細ではなく意味契約の変更です。分類テストで検出し、世代を上げます。

## 現行の識別値

### `execution_generation`

`semantic_runtime.execution_generation` は現在、次を束ねます。

| 要素 | 現行の分類 | 設計上の扱い |
|---|---|---|
| public inference version | 意味契約 | 意味契約に残す |
| semantic schema version | 意味契約 | 意味契約に残す |
| Jev model | 意味契約 | ただし Jev が作った結果と、ローカル/cloudが作る後段を分けて適用する |
| match/nomatch threshold、calibration version | 意味契約 | 意味契約に残す |
| extra propositions | 意味契約 | 意味契約に残す |
| fact source | 意味契約 | 意味契約に残す |
| Jev registry version | 意味契約 | 意味契約に残す |
| extraction v2 generation | 意味契約寄りだが内部に実装詳細を含む | 分解する |
| configured local model | producer依存の意味契約 | ローカル生成物だけに適用し、完全なcloud生成物へは広げない |
| candidate fingerprint | 実行世代からは明示的に除外済み | この分離を維持し、例外を作らない |

運用時間・費用上限・同時実行数・`project_ids`・mode系は既に `execution_generation` に入っていません。この方針を維持します。

### extraction v2 generation

`semantic_extraction.v2_generation` は現在、public inference version、ローカルモデル、`_FACT_V2_PROMPT` 文字列のhash、chunk plan version、chunk sizeから作られます。

| 要素 | 設計上の扱い |
|---|---|
| `_FACT_V2_PROMPT` の要求内容 | 意味契約。出力カテゴリ・引用・unknown/omitの規則が変わる時だけ世代を上げる |
| promptの整形・語順・cacheしやすい前置き | 実装識別。意味が変わらないことを分類テストで確認する |
| ローカルモデル | producer依存の意味契約。cloud生成物へは適用しない |
| chunk plan version / chunk size | 原則は意味契約として残す。chunk境界が出力意味に影響しないと合成評価で証明できた場合だけ実装識別へ移す |
| cache head・providerのcache TTL | 実装識別。cache再利用や費用の鍵には使うが、意味解析jobの再処理条件にはしない |

### cloud provider contract

provider contract は現在、backend/modelと、system prompt・effort・service tier・cache TTLなどを含むrequest形のhashを持ちます。ここには意味契約と実装識別が混在しています。

| 要素 | 設計上の扱い |
|---|---|
| backend/model | producer依存の意味契約 |
| effort | 推論内容に影響し得るため、意味契約またはprovider別の品質契約 |
| system promptの意味 | 意味契約 |
| cache TTL・service tier・retry分割 | 実装識別。費用・cache・障害解析には使う |
| 応答証明・usage・予約/receipt | 費用と重複防止の証拠。意味契約では失効させない |

### candidate fingerprint

`semantic_candidate.candidate_fingerprint` は、抽出版・prompt/schema・読み込んだ抽出/semanticソースdigest・ローカルモデル・policy version・semantic/extract設定・urgency policy・cloud contractを束ねます。これは封緘評価の候補同一性としては安全側ですが、runtimeの失効条件としては広すぎます。

特に `fact_source` が `shadow`/`canonical` のとき、評価候補の同一性と、保存済みartifactをいつ失効させるかが結び付いています。`docs/specs/patient-context.md` の未決項目にある通り、関係のないコード変更で品質確認まで失効し得ます。

設計では2つに分けます。

- `candidate_evaluation_fingerprint`: 封緘評価・昇格証拠の候補同一性。現行どおり広くてよい。
- `runtime_meaning_fingerprint`: 保存済みartifactの現行性を決める意味契約。手で上げる世代と明示した意味設定だけを使う。

### 患者コンテキスト関連

患者コンテキストの scan/summary contract、attachment extraction contract、抽出holdの `HOLD_EPOCH` は、既に手で上げる世代へ分離されています。これらは本設計の前例として扱い、意味解析 generation へ同じ考え方を適用します。

### reprocess proof generation

`semantic_reprocess._reprocess_proof_generation` は execution generation だけでなく、mode、project scope、患者コンテキスト、cloud route、rollup、辞書、患者集合まで含みます。これは「corpus全体を現行と証明するbookmark」の条件であり、個別jobへ新しいattempt budgetを与える意味契約ではありません。

設計では名前と用途を分けます。

- `execution_meaning_generation`: jobの結果が何を意味するか。
- `coverage_proof_generation`: 全件走査の証明がどの範囲・依存をカバーするか。

coverage proofが変わっても、同じ入力・同じ意味契約で完了したjobのattempt budgetを新たに与えません。scopeや証明依存が変わったときは、bookmarkだけを未証明に戻します。

## 変更の分類表

| 変更 | 意味世代を上げる | 既存job/artifact | 理由 |
|---|---:|---|---|
| promptの誤字・コメント・配置だけ。出力規則が同じ | いいえ | 再利用 | 実装識別だけ変わる |
| promptの要求・カテゴリ・引用規則・unknown/omit規則を変える | はい | 依存するjob/artifactを1回再評価 | 出力意味が変わる |
| cache headの並び・cache TTL・providerのservice tierを変える | いいえ | 再利用 | 費用/cache鍵は変わっても意味は同じ |
| retry分割・HTTP transport・timeoutを変える | いいえ | 再利用 | 実行条件・実装識別 |
| effort/model/backendを変える | はい | そのproducerの結果だけ再評価 | producer依存の意味契約 |
| Jev model・閾値・calibration・追加命題・registryを変える | はい | 意味解析jobを1回再評価 | 判定意味が変わる |
| fact sourceを変える | はい | 依存する全段を1回再評価 | 事実の正本が変わる |
| semantic schema/public inference versionを変える | はい | 互換表に従う | 保存形式・受理意味が変わる |
| chunk plan/chunk sizeを変える | 原則はい | 影響する抽出と後段を再評価 | 入力の見え方が変わり得る。非影響を証明した場合だけ例外的に実装識別 |
| mode・費用上限・実行時間帯・同時実行数を変える | いいえ | 再利用 | 実行条件 |
| `project_ids`・対象範囲を変える | いいえ | 既存結果は再利用。証明bookmarkだけ再評価 | scopeは意味ではない |
| 関係しないソースファイルの整理 | いいえ | 再利用 | ファイルdigestは意味契約に入れない |
| 意味抽出に使う関数を変える | 分類テストで決める | 出力意味が変わる場合だけ再評価 | 変更ごとに明示判断する |

## 互換性マトリクス

| 保存済み結果 | 同じ意味契約・違う実装識別 | 新しい意味契約 | producerだけ変更 |
|---|---|---|---|
| semantic job payload/bookmark | 継続。attempt budgetを増やさない | execution generationを更新して再seed | producerに関係ないJev receiptは継続、producer依存段だけ再評価 |
| extraction chunk/facts v2 | 継続 | 旧generationとの互換表で移行。互換なしは再抽出 | 完全なcloud結果はcloud契約で判定し、local model変更で失効させない |
| Jev assessment/audit | 継続 | registry/policy変更では再評価 | local model変更で失効させない |
| summary/candidate/projection/v4 | 継続 | 依存するfacts/policyが変われば再評価 | producerに応じて判定 |
| loop completion receipt | 継続 | `interpretation_generation` の意味が変われば再評価 | Jev-backed receiptにlocal model変更を広げない |
| patient context scan/summary/quality | 既存のscan/summary/QA世代で判定 | それぞれの世代変更だけで再評価 | provider/localの出所規則で判定 |
| cloud usage/reservation/receipt | 継続 | 意味契約で無効化しない | 費用証拠として保存。再送・二重計上防止には使う |
| sealed candidate evidence | 評価fingerprintが同じ間は有効 | runtime意味世代が変わるなら再評価 | owner決定に従う |

## 設計

### 1. 3つの識別値を分ける

1. `semantic_meaning_contract`
   - public inference version、semantic schema、Jev policy/registry、fact source、fact extraction meaning versionを束ねる。
   - rawなソースファイルdigest・cache整形・retry実装を入れない。
2. `semantic_implementation_identity`
   - prompt文字列、cache head、chunk実装、provider request形、retry/transport実装を記録する。
   - artifact meta・usage receipt・障害解析には保存してよいが、単独では現行性を失効させない。
3. `semantic_execution_scope`
   - mode、project scope、run window、費用上限、同時実行数。
   - schedulingとcoverage proofにだけ使う。

### 2. 手で上げる世代と分類テスト

`_FACT_V2_PROMPT`、chunking、cloud request、semantic評価に関係するコードには、次の分類を強制します。

- 出力意味が変わる: 対応する `*_MEANING_GENERATION` を上げ、互換性と再処理量をPRに書く。
- 出力意味が変わらない: 世代を上げず、実装識別だけを更新する。PRには根拠か評価を書く。

患者コンテキストの `test_context_contract_split.py` と同じく、対象ファイルを変えたときに現行世代の記録を更新するか、世代を上げるかを選ばせるテストを置きます。digestは判断を促すためだけで、失効条件そのものにはしません。

### 3. 初回世代は無失効で移行する

新しい世代値へ切り替えるだけで全件再処理が起きないよう、現行generationと意味世代1の対応表を作ります。

- 現行の extraction generation と同じ意味を持つ値を generation 1 として登録する。
- 読取り側は移行期間だけ旧generationとgeneration 1を同じ意味として受理する。
- 新規書込みはgeneration 1を使う。
- 互換表は有限集合とし、意味が変わる変更では旧値を流用しない。

### 4. producerごとの現行性

モデル変更の影響を一律にせず、結果を作ったproducerで分けます。

- Jevが作ったassessment/receipt: Jev model/policyで判定する。
- 完全なcloud生成物: cloud backend/model/effortで判定し、local model変更で失効させない。
- ローカル生成物・local fallback: configured local modelで判定する。
- 後段の合成物: 依存するfacts/assessment/projectionの現行性から判定する。

これは現行の `LOCAL_MODEL_GATED_KINDS`・cloud provenance の方針を、shadow/canonicalを含むruntime意味世代へ一貫して適用するものです。

### 5. candidate evaluation とruntime現行性を分ける

封緘評価の証拠は、評価した候補を厳密に特定する必要があるため、現行の広い `candidate_evaluation_fingerprint` を使い続けられます。一方、runtimeで保存済みartifactを失効させる条件は `runtime_meaning_fingerprint` にします。

`fact_source=canonical` の昇格証拠は次を記録します。

- 評価時の `candidate_evaluation_fingerprint`
- その候補が実装する `runtime_meaning_fingerprint`

実装識別だけが変わった場合、runtime意味世代は変わらず既存artifactを再利用します。意味世代が変わる場合は再評価・再承認が必要です。評価実装そのものの変更をどこまで昇格証拠の失効にするかは、owner決定として残します。

## 移行手順

1. **観測**: #738 の `reprocess_reasons` と、件数・状態・時刻だけの読取り専用集計で、現行の再処理量を記録する。
2. **分類の固定**: 現行generationを構成するキーの一覧と、運用設定が入らないことを合成テストで固定する。
3. **双書き**: 既存 `execution_generation` を変えず、`semantic_meaning_contract` と `implementation_identity` を新規payload/artifact metaへ並記する。
4. **双読み**: 読取り側を新しい意味契約へ切り替え、旧generationとの有限互換表で現行結果を失効させない。
5. **再seedの切替**: `semantic_reprocess` は旧generationではなく新しい意味契約でstale判定する。理由コードは #738 の値を使う。
6. **候補評価の分離**: `candidate_evaluation_fingerprint` と `runtime_meaning_fingerprint` を分け、owner決定後にcanonicalの失効条件を切り替える。
7. **効果測定**: 意味を変えない合成変更で再処理件数が増えないこと、意味変更では全件ではなく影響範囲だけが再処理されることを確かめる。

各段階は独立したPRにし、互換表を外すのは稼働環境が新しい意味契約で書き込んだあとです。

## 影響する保存状態

- `fetch_jobs.payload`: `execution_generation`、`execution_contract`、`reprocess_reasons`、`source_generation`
- scheduler state: `inference_reprocess`、`proof_generation`、coverage bookmark
- extraction/semantic artifacts: chunk、facts v1/v2、projection、v4、summary、candidate、assessment、audit、loop completion
- cloud usage/reservation/receiptとprovider contract
- patient contextのscan/summary/quality/publication
- sealed candidate evaluation report、gate evidence、activation receipt

費用・予約・応答証明は、意味契約の変更で消したり再利用したりしません。これらは実際に使ったrequestの証拠です。

## issue案

1. `test: semantic generation components and operational exemptions`
   - 現行generationの構成・除外キーを合成テストで固定し、変更分類の土台を作る。
2. `feat: split extraction v2 meaning generation from prompt implementation identity`
   - prompt整形で全件再処理しないよう、意味世代・実装識別・互換表を導入する。
3. `design: split cloud provider meaning contract from cache/retry identity`
   - model/effort/system promptの意味と、cache TTL/service tier/retryを分ける。
4. `feat: separate candidate evaluation fingerprint from runtime meaning fingerprint`
   - shadow/canonicalで関係のないコード変更が品質確認を失効させないようにする。owner決定が必要。
5. `feat: migrate semantic reprocess stale checks to semantic meaning contract`
   - 双書き・双読み・有限互換表を入れ、無失効で移行する。

## owner判断が必要な点

- chunk plan/chunk sizeを、恒久的に意味契約へ残すか、合成評価で非影響を示せた場合に実装識別へ移すか。
- 封緘評価の証拠を「評価時の厳密な実装」に結び付け続けるか、「同じ意味契約」に結び付けるか。
- local model変更の影響を、shadow/canonicalでもproducer別に限定してよいか。
- 移行期間の旧generation互換表をいつ削除するか。

## 非目標

- 再処理の日次上限・患者上限（#740）
- cloud backlogの順位付け（#734）
- 実機DB・実投稿・ローカルLLM・Jevへの接続
- 個別generationの実装そのもの


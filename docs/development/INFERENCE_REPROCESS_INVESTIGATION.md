# 過去投稿の再処理が推論量の大半を占める原因の調査（#522）

## 結論

主因は2層あります。semantic 側は、**inference v1 / canonical semantic への移行と、意味解釈 generation の変更が、全履歴を一度だけ再評価する入力として設計されている**ことです。`execution_generation` は public inference version、semantic schema、Jev policy fingerprint、canonical extraction generation を束ねた値で、extraction generation はローカルモデル名・`_FACT_V2_PROMPT`・chunk plan version・chunk sizeを含みます。古い public version、未採用 source、または古い execution generation の job は、過去投稿を含む bounded walk で `reprocess_only` の新しい pending job へ作り直されます。逆に、同じ入力と同じ generation で waiting/complete に入った pass は bookmark になり、運用設定の変更や単なる再実行では全件を巻き戻しません。したがって semantic で観測された大半が reprocess という状態は、繰り返し壊れ続けているというより、全履歴を新しい解釈へ移す backlog が大きいこと自体が主因です。

抽出側では、調査時点の第一仮説どおりファイル hash 起因の再処理が確認されました。`92c94517e` より前は、自動保留 `held_prior` の有効契約に対象ソースファイルの digest が入っていたため、抽出ロジックを触る更新のたびに保留中の投稿が解放され、同じ保留に戻る再抽出を繰り返していました。これは semantic の全履歴移行とは別の、抽出側の増幅要因です。`92c94517e` で保留契約は抽出世代・患者コンテキスト版・推論エンジン版・手動の `HOLD_EPOCH` だけへ修正済みです。

合成再現では、3件の完全合成投稿に対して extraction generation を1つ差し替えただけで、3件すべてが attempts 0・pending の `reprocess_only` job へ更新されました（`tests/semantic/test_reprocess_generation_research.py`）。既存テストでも、運用設定変更では新しい attempt budget が出ないこと、同じ入力・同じ意味 generation は再開されないことが固定されています。全件更新は意図された安全性ですが、患者数と履歴が増えると1回の移行または世代変更が全履歴分の推論需要になります。

もう1つの増幅要因は優先順位の非対称です。ローカルの realtime/backlog 選択は `reprocess_only` を最後へ並べますが、cloud backlog の選択は患者の活動順と job id だけで選び、`reprocess_only` を後ろへ下げていません。cloud route が開いている環境では、再処理 job が新着 job と同じ順位で cloud 枠を取り合えます。

## 再処理を起こす引き金

`semantic_reprocess.reprocess_step` は全 `messages` を message_id 順に bounded に走査します。job を再 seed する条件は次の通りです。

1. job payload が public inference version `1.0` ではない
2. `execution_generation` が現在値と違う
3. execution marker のない done job で、最新の post assessment が旧 registry を名指しする
4. payload の `source_generation` が現在の thread source generation と違う（本文・返信構成などの source 変更）
5. 走査中の message id が payload の `targets` に入っていない
6. semantic結果の reader が有効になったあと、current と証明できない source を初めて採用する

`execution_generation` の構成は `semantic_runtime.execution_generation` にあります。運用時間・費用上限・`max_jobs` などの運用設定は入らず、既存テストでもそれらが新しい attempt budget を与えないことが固定されています。反対に、Jev model、閾値、calibration version、追加命題、fact source、canonical extraction generation、schema version は入ります。

`semantic_extraction.v2_generation` はローカルモデル名・`_FACT_V2_PROMPT`・chunk plan version・chunk sizeから作られます。rawなファイル hash ではありませんが、プロンプト文字列そのものの hash なので、出力意味を変えない整形や前置き最適化でも、文字列が変われば全件再処理の入力になり得ます。2026-12-01 の cloud prompt cache 変更（`3e7a02cba`）は `_FACT_V2_PROMPT` 本文を変えず、cache head を参照するだけなので、この commit 自体は全件再処理の引き金ではありません。調査の初期対象 revision は `8e6c1c09f`、つまり #606 系の cache 変更後です。調査中に main へ入った修正は `92c94517e`・`1be6b4b77`・#734 として分けて記載します。

### 抽出側

`extract_llm` は `LLM_EXTRACT_VERSION` と public inference version、本文 hash の組で現行判定します。`extract_llm_historical_contracts.json` は古い checkpoint を認識するための有限集合で、現行処理の generation を勝手に変えるものではありません。抽出の全件再処理は、明示的な `LLM_EXTRACT_VERSION` または public inference version の更新で起きます。こちらは semantic の実行世代と別に数える必要があります。

なお `92c94517e` より前は、全件現行判定とは別に、`held_prior` の自動保留契約が対象ソースの digest を含んでいました。対象ソースを変える更新で保留だけが一括解放され、保留中の投稿が再抽出されても多くは同じ保留に戻るため、更新のたびに同じ古い投稿の費用が繰り返し発生しました。これは「全件」ではなく「保留中の古い投稿」の再処理ですが、30日より前の投稿に集中しやすい点で観測と一致します。現行 main ではこの契約は世代版と `HOLD_EPOCH` だけです。

抽出の再処理には世代不一致だけでなく、品質監査の NO_MATCH/urgency不一致、薄い抽出の再確認、人の失敗報告、protected loss の保留があります。`pending_pred` がこれらを合成しますが、選択理由は1つの永続化された reason code ではありません。件数は次の層に分けます。

- 世代不一致: 現行 `extract_version` の artifact が無い message 数
- 品質再確認: `extract_qc` が actionable で、まだ `qc_fix` marker の無い message 数
- 人/保護保留: `extract_upgrade_v1` の `reason` 別件数（`human_failed`,`qc_failed`,`protected_loss`）
- cloud再抽出 lane: `_selection_sql(..., cloud_followup=True)` と同じ条件を満たす 30日より前の message 数。`extract_claim` は実行 lease なので、これだけでは backlog 件数に使えません

cloud backlog には semantic job と extraction の cloud lane が別々にあります。semantic cloud は同じ `fetch_jobs` の `semantic`/`semantic_qc` を選び、extraction cloud は `pending_pred` に cloud follow-up 条件を重ねて対象を選びます。したがって cloud の「再処理が多い」は、semantic payload の cohort 集計と extraction artifact の世代・理由集計を合わせて見る必要があります。

## 件数の取り方（読取り専用）

実機では本文・患者名・職員名を出さず、件数と時刻だけを集計します。SQLite は読取り専用で開きます。

### reprocess由来の pending/done/failed 件数

```sql
SELECT state, COUNT(*)
FROM fetch_jobs
WHERE kind='semantic'
  AND json_valid(payload)
  AND json_type(payload,'$.reprocess_only')='true'
  AND json_type(payload,'$.notification_free')='true'
GROUP BY state;
```

### 新着由来との比較

```sql
SELECT
  CASE
    WHEN json_type(payload,'$.reprocess_only')='true'
      AND json_type(payload,'$.notification_free')='true' THEN 'reprocess'
    WHEN COALESCE(json_extract(payload,'$.eligible'),0)=1 THEN 'arrival'
    ELSE 'other_backfill'
  END AS cohort,
  state,
  COUNT(*)
FROM fetch_jobs
WHERE kind='semantic' AND json_valid(payload)
GROUP BY cohort,state;
```

### generation別の滞留

現在の `execution_generation` は Python 側で計算し、SQLへ定数として渡します。

```sql
SELECT
  COALESCE(json_extract(payload,'$.execution_generation'),'(none)') AS execution_generation,
  COALESCE(json_extract(payload,'$.source_generation'),'(none)') AS source_generation,
  state,
  COUNT(*)
FROM fetch_jobs
WHERE kind='semantic' AND json_valid(payload)
GROUP BY execution_generation,source_generation,state
ORDER BY COUNT(*) DESC;
```

### 30日より前の投稿に属する件数

```sql
SELECT COUNT(*)
FROM fetch_jobs j
JOIN messages m ON m.project_id=j.project_id AND m.message_id=j.message_id
WHERE j.kind='semantic' AND j.state='pending'
  AND json_valid(j.payload)
  AND json_type(j.payload,'$.reprocess_only')='true'
  AND m.posted_at_ts < CAST(strftime('%s','now','-30 days') AS INTEGER);
```

### 引き金の推定

```sql
SELECT
  CASE WHEN json_type(payload,'$.execution_generation') IS NULL THEN 'missing_execution_marker'
       WHEN json_extract(payload,'$.execution_generation')<>? THEN 'stale_execution_generation'
       ELSE 'same_execution_generation' END AS execution_cause,
  COUNT(*)
FROM fetch_jobs
WHERE kind='semantic' AND json_valid(payload)
  AND json_type(payload,'$.reprocess_only')='true'
GROUP BY execution_cause;
```

`source_generation` は thread ごとの値なので、単一の SQL 定数では比較できません。読取り専用の Python で `Ledger._semantic_source_generation(project_id, root)` を計算し、payload の値と比較します。#738 以降に再 seed された job では `reprocess_reasons` を直接集計できます。理由は同じ execution generation の入力へ対する再 seed ごとに併記され、1件が複数理由に数えられます。現在の値は `initial_adoption`,`stale_public_version`,`stale_execution_generation`,`legacy_registry`,`stale_source_generation`,`target_missing` です。それ以前の job には理由コードがないため、履歴分の厳密な原因別件数は出せません。

```sql
SELECT je.value AS reason, state, COUNT(*)
FROM fetch_jobs, json_each(fetch_jobs.payload,'$.reprocess_reasons') je
WHERE kind='semantic' AND json_valid(payload)
GROUP BY je.value,state;
```

## 新着処理との枠

ローカル選択では、通知意図のある arrival が先、`reprocess_only` は `ORDER BY` で最後です。continuous arrival があっても backfill に最小 share を残す fairness があり、空き capacity は backfill に流れます。このため「再処理が多数を占める」こと自体は、新着が終わった後の空き枠を使っているだけなら正常です。

一方で cloud backlog の `_select_cloud_due` は patient priority・最新活動・job idで heap に積み、調査時点では `_REPROCESS_LAST_SQL` を使いませんでした。選択後に arrival/backfill へ分類はしますが、順位付けには反映されません。したがって cloud route が有効だと、reprocess job が arrival と同じ順位で選ばれ得ます。ここは新着遅延に直結する設計差で、#734 で heap key に reprocess フラグを入れる修正を分けています。

`1be6b4b77` では、cloud backlog の job をローカル枠が処理できず毎分やり直す停滞も修正されています。これは再処理件数そのものではなく、滞留と遅延を増やす要因です。

また `run_due` の preamble で `reprocess_step` が走ります。ここは推論を呼ばず DB 走査と seed だけですが、corpus全体を進めるため、大量時にはジョブ実行前の時間とI/Oを使います。`REPROCESS_STEP_BUDGET_S` と backlog lane の maintenance間隔で上限はありますが、推論枠とは別に計測が必要です。

## 上限と優先順位の案

| 案 | 内容 | 品質への影響 | 費用・遅延への影響 | 判断 |
|---|---|---|---|---|
| A. cloudでもreprocess-last | `_select_cloud_due` の heap key に reprocess フラグを入れ、arrivalと非reprocess backfillを先にする | なし | 新着のcloud遅延を直接減らす | 修正PR #734 に分離 |
| B. 再処理の日次上限 | 1日あたりの reprocess job 数か推論request数を別枠化する | 古い履歴の更新が遅れる | 世代変更直後の急増を止められる | ownerが上限値を決める |
| C. 患者あたり上限 | active患者優先、1患者あたり1日N件まで | 活動の無い過去患者が遅れる | 患者数に比例した暴走を防ぐ | Bと併用 |
| D. 直近優先 | 直近30日→90日→それ以前の順で層化 | 古い患者状態が長く旧世代のまま残る | 新しい業務に効く部分を先に終わらせる | ownerが層を決める |
| E. generation分離 | 出力意味を変える contract version と、実装詳細（cache整形・retry・性能）を分ける | 必要な再処理だけになる | 意味を変えない変更での全件再処理を防ぐ | 設計変更として別issue |
| F. 理由コード永続化 | seed時に `reprocess_reasons` を1つ以上保存する | なし | 計測を正確にし、不要な上限設定を防ぐ | #738 で実装 |
| G. 既存のまま | 新着優先を信じ、空き枠で全件再処理 | 最終的には最新化される | 大規模導入で世代変更ごとに長時間占有 | 推奨しない |

推奨は、まず F で原因を計測可能にし、A で新着優先をcloudにも揃え、B〜Dは実機の件数を見て owner が決める形です。Eは全件再処理の回数そのものを減らす根本策ですが、安全性の契約を変えるため別issueで設計が必要です。

## 修正issue案

1. `fix: cloud backlog selection must order reprocess-only jobs after arrivals`
   - #734 として実装済み。`_select_cloud_due` に reprocess-last ordering を入れ、持ち越し候補とも順位比較する合成テストを追加した。
2. `feat: persist semantic reprocess reason codes`
   - #738。adoption時に `reprocess_reasons`（例 `stale_public_version`,`stale_execution_generation`,`stale_source_generation`,`legacy_registry`,`target_missing`,`initial_adoption`）を payloadへ保存し、読取り専用SQLで原因別件数を出せるようにする。
3. `design: split semantic meaning generation from implementation identity`
   - prompt整形・cache・性能改善で全件再処理しないため、意味契約 version の明示化と互換性マトリクスを設計する。
4. `feat: bound historical reprocessing by day/patient/recency`
   - owner指定の日次上限、患者あたり上限、直近優先を入れる。実機集計後に値を決める。

## 実機確認の承認が必要な手順

1. DBを `mode=ro` で開き、上のSQLを実行する。出力は件数・理由コード・時刻だけとし、本文・患者名・職員名は出さない。
2. `run_due` の `inference_reprocess`・`reprocess_s`・`lanes`・`pending_by_kind` を、患者を特定しない集計値だけで確認する。
3. cloud route が有効なら、直近の cloud selected job が arrival/reprocess のどちらだったかを payloadの分類だけで集計する。

本調査は実機DB・実投稿・ローカルLLM・Jevにアクセスしていません。

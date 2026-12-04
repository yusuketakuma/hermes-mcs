# 第1サイクル監査台帳 — hermes-mcs 患者一覧パフォーマンス

測定基準: tests/views/test_perf_cross_patient.py（完全合成 fixture、患者120/240、各60行ページング）
ベースライン(120p): 15,100 queries / 987,000 sqlite steps / 0.692s

## VERIFIED（実測済み）

| 仮説 | 結果 | 証拠 |
|---|---|---|
| 一覧の返信集計がコストの大半 | VERIFIED: 返信構築を外すと base は 3-186 queries / 9,700-136,600 steps | 計測ログ .audit/patient-list-perf.tsv |
| 患者ごとの count/max 逐次スキャンは不要 | VERIFIED: snapshot 発行時の1回集計で base 136,600→9,700 steps | 同上 |
| LLM抽出のない行での一貫性再確認クエリは結果に影響しない | VERIFIED: query count 11,265→1,155（lazy化で抽出のある行だけ検証、意味不変） | perf test, tests/views 全件 |
| 臨床集計全体を組み立てず依頼・返信だけ読んでも出力は同じ | VERIFIED: build_rollup vs build_request_rollup の差分比較で8患者完全一致 + 専用テスト群 | 差分検証スクリプト出力 |
| ソース署名ハッシュは1回の読取りで2重計算されていた | VERIFIED: 共有化で Python CPU 削減（sqlite steps は不変） | perf test wall time |

## 現時点の定量結果（120患者）

- query count: 15,100 → 761 (19.8x)
- sqlite steps: 987,000 → 379,900 (2.6x)
- elapsed: 0.692s → 0.177s (3.9x)

## NOT VERIFIED / INCONCLUSIVE

- sqlite steps の100x: INCONCLUSIVE。残コストは inference_coverage が全投稿を行単位で再走査する点に集中。
  スナップショットは不変なので scan 署名を発行時に事前計算する構造なら読取りは O(ページ) になるが、
  署名入力の一部（semantic cfg 依存）の分離設計が必要。第2サイクルの主題。
- wall time は計測環境依存が大きく、steps ほど安定しない（test 自体の scaling 閾値は全パス）。

## 論理バグ・エッジケース候補（要レビュー、未修正）

1. `rollup_request_replies._match_request_replies`: `0 < ts < m["posted_at_ts"] <= now` — ts=0（posted_at_ts None の依頼）は
   一切の返信候補にマッチしない。日時不明の依頼は「返信の記録なし」と読めるが、返信があっても評価されない。
   記録なし≠未対応のルール上は落ちないが、unknown に落ちるべきか仕様確認が必要。
2. `local_chat_view._replies` のキャッシュキーは settings の hash のみ。`cfg` 内容が同じなら同一 generation で
   共有されるのは正しいが、`kept=False`（部分失敗）の読取りはキャッシュされず一覧再表示ごとに再読する。
   意図的な fail-closed だが、障害時に負荷が増幅する方向。
3. `_cancelled_visit_dates` は年なし日付を (month, day) で照合するため、年またぎで月日が一致する別年の予定を
   取り消し済みと誤認しうる（next_planned が ISO 年付きなのに対し）。エッジケースとして要検証。
4. snapshot の patient_message_stats は発行時点のコピーと同一TXで作られるため一貫するが、
   古い snapshot を直接編集するテストでは表が存在しない fallback 経路になり両経路の保守が必要。

## 削除候補（コード半減の下調べ、未実施）

- `pcv.evidence` の一覧用途は inference coverage のみだった（今回の変更で代替）。evidence 全面は detail/panel が使用。
- rollup の cached artifact 経路（rollup.py current_cached_refs）と pcv.replies の再構築は責務が重複気味:
  「cached は stale になりうるので rebuild」コメントがある以上、request/reply については cache 経路が事実上読まれていない可能性。要確認。
- proof_state の一貫性スタンプ機構は SQLite の read transaction が既に同一スナップショットを保証する場面では冗長な可能性。要証明。

## アーキテクチャ再評価（第2サイクルへの入力）

1. 読取り時計算 → 発行時事前計算へ: スナップショット不変の性質を活かし、scan 署名・依頼返信集計・
   inference coverage を publish 時に物化する。publish コストは増えるが read は O(ページ) になる。
2. cfg 依存の分離: 署名入力のうち cfg 非依存（source identity/extraction_sig）と依存（semantic summary）を
   分け、非依存部分だけ物化する設計が必要。
3. 100x の定義: query count では既に 19.8x。steps での 100x は物化なしには到達不能と判断。

## 第2サイクル結果（発行時物化）

設計: scan署名・返信集計は immutable snapshot と cfg の純粋関数 → publish 時に既存関数をそのまま実行し
`patient_request_rollup` / `patient_inference_coverage(cfg fingerprint付)` / `patient_replies` / `patient_reply_counts`
に保存。read は fingerprint 一致時のみ O(1) 参照、不一致・欠損・古いsnapshotでは従来の live 計算にフォールバック（fail-closed 不変）。

実測（120患者）: queries 15,100→234 (64x)、steps 987,000→21,400 (46x)、wall 0.692→0.011s (63x)
実測（240患者）: wall 0.283→0.0023s (123x)、steps 1,205,900→25,500 (47x)

検証: tests/views 返信・患者コンテキスト・loop 関連 + tests/core snapshot 関連 全件パス、ruff CI 範囲パス。
publish 時コスト増あり（患者数×scan相当、発行は従来通りバックグラウンド・deadline 尊重・per-patient 失敗は行なし fallback）。
残件: steps の 100x (9,870) には base read の per-patient identity 2クエリ×60行と signal 全件走査の物化が必要（次サイクル候補）。

## 第3サイクル: 論理バグ候補の検証結果

1. ts=0（posted_at_ts NULL）の依頼は返信があっても「記録なし」→ **VERIFIED bug・修正済み**（regression test追加、commit 済み）
2. kept=False の非キャッシュ → VERIFIED 設計特性（fail-closed 意図的、ただし障害時負荷増幅。generation スコープの negative cache は immutable snapshot では意味を変えないが transient error 分離が必要で未実装）
3. 年なし取消の年またぎ誤認 → VERIFIED 実在（"1/10は中止" が 2027-01-10 の予定も隠す）。修正には取消投稿日からの最近接年バインドが必要で未実装・要設計判断
4. 新規発見: 日時不明の「返信」側も同じクラスの問題（評価対象にすらならず記録なし化しうる）。影響面が大きいため未着手・要判断

## 削除候補の検証結果

- cached rollup(request)経路 → **REFUTED**: notify_patient_summary・brain_export が現役利用。pcv.replies が再構築するのは対話鮮度の意図的分離で重複ではない
- proof_state スタンプ冗長性 → INCONCLUSIVE（同一接続の mid-read 変更に対する防御で、トランザクション分離との関係に証明級の分析が必要）
- コード半減: 現時点で検証済みの安全な削除は少数。半減は検証作業ではなく機能再設計プログラムであり、物化で不要になった読取り経路の退役が第一候補（ただしフォールバック互換のため即削除不可）

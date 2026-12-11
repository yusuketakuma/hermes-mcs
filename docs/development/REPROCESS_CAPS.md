# 過去投稿の再処理量の上限（#740）

## 既定値

v1.4.0では、再処理が新着処理やcloud枠を長時間使わないように、semantic再処理の採用数に次の既定上限を付ける。

| 設定 | 既定値 | 単位 | 0の意味 |
| --- | ---: | --- | --- |
| `semantic.reprocess_daily_job_limit` | 1000 | 日本時間の1日に再採用する投稿の件数（0〜10000） | 上限なし |
| `semantic.reprocess_patient_daily_limit` | 50 | 日本時間の1日・1患者に再採用する投稿の件数（0〜1000） | 上限なし |

数える単位は、再処理パスが再採用の理由（`initial_adoption`・`stale_*`・`legacy_registry`・`target_missing`）を見つけて `semantic_seed_tx` へ渡した投稿1件である。同じスレッドの返信が2件あれば、jobは1つでも2と数える。推論request数やjobの実行回数ではない。

1000と50も実測に基づく値ではなく、#738 の理由コードで件数を計測するまでの暫定の既定値である。オーナーの決定を待っており、計測結果を見て決め直す。

対象は過去投稿の再処理パスが `semantic_seed_tx` で再採用する実行である。通常の新着投稿、明示的な1件の再実行、Jevそのものの日次予算は別の枠を変えない。

## 案の比較

| 案 | 品質 | 費用・占有 | 遅延 | 採否 |
| --- | --- | --- | --- | --- |
| job数を日次で止める | 古い解析の更新が翌日以降に遅れるが、処理しないと決めた範囲が明確 | cloud・localともに上限を守りやすい | 上限後は翌日待ち | 採用 |
| 推論request数で止める | Jev・local・cloudの内訳まで正確だが、jobの中でrequest数が変わるため採用前に確定できない | 最も正確 | 同じrequestへ複数処理が入ると途中で止まる | v1.4.0では見送り |
| 患者ごとの上限を付ける | 1人の長い履歴が他患者を押し出さない | 全体量は日次上限と併用する | 上限に達した患者だけ翌日待ち | 採用 |
| 新しさで30日→90日→それ以前に層化する | 新しい投稿を先に直せるが、現在の再開カーソルは昇順の全体走査を前提にしている | 古い層を後回しにできる | 層ごとの進捗管理が必要 | 今回は見送り。日次・患者上限を先に入れる |
| archive・活動のない患者を外す | 表示対象外の更新を減らせる | 節約できる | 復帰時に古い解析が残る | 設定化は見送り。既存の除外条件を変えない |

## 動作

- 1回の再処理パスは、主キー順の全体走査で最大128件（`REPROCESS_STEP_LIMIT`）を読み、5秒の時間枠（`REPROCESS_STEP_BUDGET_S`）で中断・再開する。
- 全体走査の前に、最近の投稿がある（アーカイブしていない）患者の完了済みjobを優先して確認する優先パスがある。1回のパスで確認するjobと採用する投稿は最大32件、時間は呼び出し枠の半分以内かつ最長1.5秒で、全体走査の進みを止めない。優先パスの採用も同じ日次・患者上限に数え、完結性の確認は全体走査が担う。
- 1日の区切りは実行するMacの時間帯によらず日本時間の0時である。
- 日次上限に達すると、その患者・投稿を処理したことにせず、同じkeysetカーソルで翌日まで `cap_waiting` に入る。
- 患者上限に達した投稿は `cap_deferred` として記録し、走査の最後に最初の延期投稿へ戻って翌日まで待つ。走査の途中で日次上限に達して日をまたいだ場合も、延期した投稿の記録は消さず、翌日は最初の延期投稿から再開する。上限で飛ばした投稿を完了済み・失敗とは扱わない。
- 進捗には `cap_day`・`cap_total`・`cap_patients`・`cap_deferred_ids`・`cap_wait_until` を残す。日が変わると数だけを0に戻す。これは運用上限の記録であり、proof generation・実行世代には入れない。
- 上限の待ちは `python3 mcs/semantic/semantic.py --status --offline` の `reprocess_cap` で確認できる。`cap_waiting` は翌日の枠待ち（`wait_until` まで）、`cap_deferred` は患者上限で延期した投稿がある状態、`unverified` は進捗を読めない状態で、0件や完了とは扱わない。
- 新着投稿は保存と同じトランザクションでjobになるため、この上限で遅れない。上限の対象になる `initial_adoption` は、意味解析が結果を使わない設定の間に保存された投稿や初回取り込みの履歴など、jobのない過去分である。
- 0を設定するとその上限だけ無効にできる。通常運用で0にすると過去処理が新着を長時間押し出す可能性があるため、調査時の一時設定として扱う。

## 検証

合成DBで `tests/semantic/test_inference_reprocess.py` の次を実行する。

- `test_reprocess_daily_cap_pauses_without_losing_the_keyset_cursor`
- `test_reprocess_patient_cap_defers_later_roots_until_the_next_window`
- `test_reprocess_patient_deferrals_survive_a_daily_cap_stop_over_the_day_change`（日をまたいでも延期した投稿を飛ばさない）
- `test_reprocess_cap_day_follows_jst_midnight_not_the_host_zone`（日本時間の0時で区切る）
- `test_reprocess_cap_config_is_validated`（設定値の範囲検査）
- `test_status_shows_reprocess_waiting_for_the_cap_window`（状態表示）

同時に動く複数の再処理の回が上限の数を取り合わないことは、進捗の比較交換（`_reprocess_adoption_fences`）が守る。古い進捗を読んだ回は `source_changed` で何も採用せずに終わる（`test_concurrent_reprocess_ticks_never_count_one_cap_window_twice`）。

実機DBへ無承認でアクセスしない。

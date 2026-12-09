# schema_upgrade fixture

公開版の台帳 DDL と更新経路を、完全な合成データだけで検証するための fixture です。`shape-N.sql` は空の in-memory SQLite DB を公開 tag の schema 初期化だけで作った監査用 DDL で、患者データ・実投稿・秘密値を含みません。`core-seed.sql`・`metadata-seed.sql`・`notification-seed.sql` も合成データだけです。

## 公開版を追加する手順

1. 公開 tag を dereference し、更新に必要な入口があることを確認する。

   ```bash
   git rev-parse vX.Y.Z^{}
   git cat-file -e vX.Y.Z:mcs/ops/mcs_update.py
   git cat-file -e vX.Y.Z:mcs_standalone/__main__.py
   git cat-file -e vX.Y.Z:mcs/core/mcs_runtime.py
   ```

2. 次の未使用番号の shape を抽出する。Python は repo のテスト用環境を使う。

   ```bash
   .venv/bin/python scripts/development/extract_schema_upgrade_shape.py vX.Y.Z tests/fixtures/schema_upgrade/shape-N.sql
   ```

   抽出は tag の `mcs/` を一時領域へ展開し、`ledger_schema.initialize()` を空の in-memory DB に対して1回だけ実行する。旧 updater・service・network・原本DB・保存済みDBは実行または読取りしない。出力の `schema`・`objects`・`sha256` を記録する。

3. DDL が既存 shape と一致する場合は新しい shape を残さず、既存 fixture を共有する。一致しない場合だけ新しい `shape-N.sql` を追加する。比較はファイル先頭の監査コメントを除いた `sqlite_master` 定義と `PRAGMA user_version` で行う。

4. `origins.json` に release・dereference した commit・`mcs/core/ledger.py` と schema 入力ファイルの SHA-256・schema version・fixture と fixture SHA-256 を追加する。coverage・historical_number_evidence・origin_method も同じ事実で更新する。`update-paths.json` では target を今回の版へ進め、`source_features` と runtime ごとの `current_paths` を追加し、tag_checks に確認日・commit・実行しなかった境界を残す。JSON は `indent=1` を維持する。

5. `tests/ops/test_supported_update_paths.py` の固定 acceptance（target・最新公開版・schema・fixture・release 集合）を新しい公開範囲へ更新する。既存の期待値を緩めない。

6. 更新経路の合成行列を実行する。

   ```bash
   scripts/run_tests.sh tests/ops/test_supported_update_paths.py tests/core/test_supported_schema_upgrade.py tests/ops/test_release_origin_tick.py -o addopts= -q
   ```

   worktree では pytest の入った Python を `MCS_TEST_PYTHON` に指定する。

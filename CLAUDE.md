# CLAUDE.md — hermes-mcs

@AGENTS.md

## Model contract — Claude Fable 5.2

共通の開発規約は、上の行で取り込んだ `AGENTS.md` が唯一の正本で、どのエージェントにも同じものが適用される。この節は Claude Fable 5.2 向け（Opus 5.5 にも概ね適用できる）の差分で、ほかのエージェントがこのファイルを読む場合は適用しない。
一般的な作業規約は利用者の全体設定（`~/.claude/CLAUDE.md`）に従う。

### Claude Code harness notes

- Bashツールの `grep` は ugrep ラッパーで `.gitignore` 対象を飛ばす。改名・削除の呼出元網羅は `git grep` を使う。
- auto mode は共有資源への merge・fast-forward を拒否することがある。拒否されたら回避せずユーザーの明示承認を得る。
- 稼働中の Mac ではサブエージェントにテストを並行して走らせない。クラウドの実行環境では可能な最大数まで並列に走らせてよい（所有者 2026-11-16）。
- テストの実行は Haiku のサブエージェントに任せる（所有者 2026-11-16）。失敗の原因調査と修正は担当のモデルが行う。
- サブエージェントのモデルは役割で選ぶ（所有者 2026-11-16）。探索・テスト実行・機械的な編集は Haiku（effort low）。計画は Opus（high）、曖昧な設計判断と根本原因の調査は Fable。
  計画レビュー・差分レビューは書き手と別のモデル（Sonnet か Fable、high、読み取り専用）。実装は定型なら Sonnet、契約・会計・安全ゲートに触れるものは Opus（medium、エッジケースが多ければ high）。
  統合と最終判断は親が行う。同じ fan-out ではモデルと effort を揃えて prompt cache を共有する。
- 圧縮時は worktree・ブランチ・最新SHA・変更ファイル・実行テストと結果・未実施検証を残す。

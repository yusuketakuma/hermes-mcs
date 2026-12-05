# AGENTS.md — hermes-mcs

MCS の医療・介護チャットを収集・解析するローカルシステム。
テストは `scripts/run_tests.sh`（絞るときは `scripts/run_tests.sh tests/<領域>/`）。
push・PR・merge・tag・配備・本番データの変更はユーザーが明示した範囲だけ行う。
テストは一時DB+スタブのみで、実サービス・実データにアクセスしない。

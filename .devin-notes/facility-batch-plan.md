# #575 施設束ね 実装計画 (PR #785, worktree notify-batch-foundation)

## 設計判断
- notify.batch.grouping: "patient"(既定) | "facility" | "unit"。facility/unit は施設入居者のみ効果。個人宅は従来通り患者単位。
- バッチイベントは1施設(または1ユニット)×時間窓。payload: {"message_ids": [...], "_patient_batch": true, "groups": [{"project_id": n, "message_ids": [...]}]}
  - 後方互換: groups なしなら従来の単一project。message_ids は全project合算。
- バッチカード: card_key v1|facility-batch|{facility_id}|{event_id}。project_id は施設の代表患者ではなく NULL/0 系は既存制約に抵触するため要検討項目A。
- 束ねない条件は #545 と同一 (urgent/unknown/unjudged/own-office)。
- 担当振分との優先: 施設ルート設定 notify.assignment.facility_routes {facility_id: route_id}。患者担当と施設の両方があれば患者担当優先 (issue点4の決定)。
- 既定オフ。変更者時刻記録は patient_notify_level と同じく control操作経路。

## 影響箇所 (特定済み)
- notify_batch.py: settings(grouping), merge_messages(グルーピング鍵), _active_batch, apply, release_immediate, pending_message_ids(project横断化)
- notify_cards.py: _resolve_targets batch分岐 (groups対応), _event_routes (facility batchはproject横断なのでdefault routeのみ? → 要決定B)
- notify_render.py/notify_parts.py/notify_actions.py: batch対応のスレッド行取得をproject横断に
- notify_card_identity.py: batch_message_ids — groups対応
- mcs_config.py: notify.batch.grouping, notify.assignment.facility_routes 検証
- homecare読取り: residents(today) で active residency を引き project_id → facility/unit 解決。homecare_links.patients_of の逆方向が必要 (project→patient→residency)
- カード文面: 施設名・件数・入居者数・確認必要件・入居者ごと1行 (render tier)
- Slack画面例: docs/screenshots/slack-gallery 合成例追加 + generate_slack_gallery.py --check
- changes/<id>.json 追加

## 決定 (unit2設計 2026-12-07)
- A: バッチイベントは notify_outbox 1行。payload に "group": ["facility"|"unit"|"patient", id] と "groups": [{"project_id":n,"message_ids":[...]}] を持つ。project_id列は窓を開いたprojectのまま(参照用)。カードのproject_idはgroups先頭project。coverageは全id。
- 統一機構: grouping=patient も同じ group キー機構で扱う ("patient", project_id)。既存の単一projectペイロードは groups なし後方互換。
- _active_batch/pending_message_ids: unsealed batch を全体走査 (LIMIT 100, 窓は少数) し group キー/payloadのgroupsで絞る。facility grouping時は project 問わず走査。
- B: 施設バッチはdefault routeへ。担当振分は患者単位バッチのみ (施設route設定は後続)。
- C: 文面は unit4 で対応。
- merge_messages シグネチャ: group解決は呼出側ではなくmerge内で residency_group(cfg,project_id,today)。todayはJSTの当日。
- 呼出元: merge_messages を呼ぶのはどこか → grepで要確認 (ingest/semantic側か)

## 進捗
- [x] 計画作成
- [x] unit1: config検証 + grouping解決 (patient/facility/unit) + テスト — commit pending, residency_group() in notify_batch.py
- [x] unit2: merge/apply/release/pending のグルーピング鍵対応 + cross-project dispatch解決 + 施設バッチはdefault route固定 — テスト19件通過
- [ ] unit3: cross-project card解決・render・tasks
- [ ] unit4: 文面 (施設名/件数/入居者行) + 画面例 + changes fragment

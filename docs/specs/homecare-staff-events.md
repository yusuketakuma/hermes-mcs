# 職員の予定（訪問以外）

会議・研修・休み・職種モジュールの種類（薬局の店内の調剤当番など）を、患者に結ばない職員の予定として持つ。
表は `mcs/homecare/core/migrations/0009_staff_events.sql`、規則は `homecare_schedule.py` にある。
種類の宣言（`event_kinds`・`unavailable_events`）は `homecare-module-contract.md` を参照。

## 時刻

- 1件の予定は1日（`event_date`）の中に収める。終日（`all_day`）なら開始・終了時刻を持たず、そうでなければ両方を `HH:MM`（`00:00`〜`23:59`、`24:00` は不可）で持ち、終了は開始より後にする。表の CHECK も同じ条件を持つ。
- 日付をまたぐ予定（例: 22:00〜翌7:00）は、その日の `22:00`〜`23:59` と翌日の `00:00`〜`07:00` の2件に分けて登録する。
- 終了が開始より前の形の正しい時刻だけが問題のとき、`staff-event.create`・`staff-event.update` は `event_crosses_midnight`（`fields` は `end_time`・`start_time`）で断り、画面は2件に分ける入れ方を示す。開始と終了が同じとき、形の誤り、ほかの欄の誤りがあるときは `invalid_fields` で該当する欄をすべて返す。

## 訪問との重なり

- `unavailable_events` の種類の予定と同じ職員の予定済みの訪問が重なると、どちらを保存したときも `warnings` で返す。登録は止めない。終了時刻ちょうどは重ならず、時刻未定の訪問と終日の予定は同じ日なら重なりとみなす。

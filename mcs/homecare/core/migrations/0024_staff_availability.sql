-- 職員の稼働: 稼働曜日・時間帯・1日の目安件数。厳密な勤怠ではなく、予定の確かめのための目安。
CREATE TABLE staff_availability (
  staff_id INTEGER PRIMARY KEY REFERENCES staff(staff_id),
  weekdays TEXT NOT NULL DEFAULT '0,1,2,3,4',
  start_time TEXT NOT NULL DEFAULT '09:00',
  end_time TEXT NOT NULL DEFAULT '18:00',
  daily_target INTEGER NOT NULL DEFAULT 8 CHECK (daily_target BETWEEN 1 AND 40),
  version INTEGER NOT NULL DEFAULT 1
);

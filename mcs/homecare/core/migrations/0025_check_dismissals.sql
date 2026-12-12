-- 予定チェックで「このままでよい」とした該当。対象の予定が変わると指紋が変わり、再び出る。
CREATE TABLE schedule_check_dismissals (
  rule TEXT NOT NULL,
  target_key TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  actor INTEGER REFERENCES staff(staff_id),
  created_at REAL NOT NULL,
  PRIMARY KEY (rule, target_key)
);

-- 月次の実績を確かめ終えた印。あとから訪問が変わると指紋が変わり、再び確かめる対象に出る。
CREATE TABLE monthly_review_marks (
  month TEXT PRIMARY KEY CHECK (month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]'),
  hash TEXT NOT NULL,
  actor INTEGER NOT NULL REFERENCES staff(staff_id),
  created_at REAL NOT NULL
);

-- 相手ごとの予定表を出したときの行の要約。ハッシュだけで、氏名は入れない。
CREATE TABLE schedule_output_summaries (
  recipient_type TEXT NOT NULL CHECK (recipient_type IN ('patient', 'facility', 'organization')),
  recipient_id INTEGER NOT NULL,
  month TEXT NOT NULL CHECK (month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]'),
  hash TEXT NOT NULL,
  output_id INTEGER NOT NULL REFERENCES output_events(output_id),
  at REAL NOT NULL,
  PRIMARY KEY (recipient_type, recipient_id, month)
);

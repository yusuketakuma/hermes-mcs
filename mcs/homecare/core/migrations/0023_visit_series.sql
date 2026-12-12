-- 繰り返しの訪問の系列: 規則・例外日・生成された訪問の紐付け。過去の実績は系列を変えても書き換わらない。
CREATE TABLE visit_series (
  series_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  kind TEXT NOT NULL,
  staff_id INTEGER REFERENCES staff(staff_id),
  rule TEXT NOT NULL CHECK (rule IN ('weekly', 'biweekly', 'monthly')),
  weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
  start_date TEXT NOT NULL,
  end_date TEXT NOT NULL DEFAULT '',
  start_time TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  version INTEGER NOT NULL DEFAULT 1,
  stopped_at REAL,
  created_at REAL NOT NULL
);
CREATE TABLE visit_series_exceptions (
  series_id INTEGER NOT NULL REFERENCES visit_series(series_id),
  exception_date TEXT NOT NULL,
  PRIMARY KEY (series_id, exception_date)
);
ALTER TABLE visits ADD COLUMN series_id INTEGER REFERENCES visit_series(series_id);
CREATE INDEX visits_series ON visits(series_id, visit_date) WHERE series_id IS NOT NULL;

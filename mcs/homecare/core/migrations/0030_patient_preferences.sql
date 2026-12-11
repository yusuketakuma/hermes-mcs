-- 患者の都合: 曜日・時間帯の希望と避ける時間。訪問の確かめの目安で、強制ではない。
CREATE TABLE patient_preferences (
  patient_id INTEGER PRIMARY KEY REFERENCES patients(patient_id),
  preferred_weekdays TEXT NOT NULL DEFAULT '',
  preferred_start TEXT NOT NULL DEFAULT '',
  preferred_end TEXT NOT NULL DEFAULT '',
  avoid_note TEXT NOT NULL DEFAULT '' CHECK (length(avoid_note) <= 200),
  version INTEGER NOT NULL DEFAULT 1
);

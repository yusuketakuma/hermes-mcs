-- システム設定: 非秘密の運用設定を、版つきで保存する。key は <module>.<name> の形だけ。
CREATE TABLE homecare_settings (
  setting_id INTEGER PRIMARY KEY,
  key TEXT NOT NULL UNIQUE CHECK (key GLOB '[a-z]*.*'),
  module TEXT NOT NULL,
  value_json TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  updated_by INTEGER REFERENCES staff(staff_id),
  updated_at REAL NOT NULL,
  created_at REAL NOT NULL
);

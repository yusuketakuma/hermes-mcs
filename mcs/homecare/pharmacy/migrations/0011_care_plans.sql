-- 薬学的管理指導の計画と版の履歴。計画本文・履歴は3年保存を妨げないよう削除しない。
CREATE TABLE pharmacy_care_plans (
  plan_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'confirmed', 'ended')),
  disease TEXT NOT NULL DEFAULT '' CHECK (length(disease) <= 200),
  policy TEXT NOT NULL DEFAULT '' CHECK (length(policy) <= 500),
  instructed_by TEXT NOT NULL DEFAULT '' CHECK (length(instructed_by) <= 100),
  instructed_on TEXT NOT NULL DEFAULT '',
  instruction_note TEXT NOT NULL DEFAULT '' CHECK (length(instruction_note) <= 500),
  consent_on TEXT NOT NULL DEFAULT '',
  consent_note TEXT NOT NULL DEFAULT '' CHECK (length(consent_note) <= 200),
  first_explanation_on TEXT NOT NULL DEFAULT '',
  emergency_doc_on TEXT NOT NULL DEFAULT '',
  management TEXT NOT NULL DEFAULT '' CHECK (length(management) <= 500),
  guidance TEXT NOT NULL DEFAULT '' CHECK (length(guidance) <= 1000),
  frequency TEXT NOT NULL DEFAULT '' CHECK (length(frequency) <= 100),
  valid_from TEXT NOT NULL DEFAULT '',
  confirmed_by INTEGER REFERENCES staff(staff_id),
  confirmed_at REAL,
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX pharmacy_care_plans_patient ON pharmacy_care_plans(patient_id, status);
-- 版は追記だけ。確定のたびに全項目の写しを残す。
CREATE TABLE pharmacy_care_plan_revisions (
  revision_id INTEGER PRIMARY KEY,
  plan_id INTEGER NOT NULL REFERENCES pharmacy_care_plans(plan_id),
  version INTEGER NOT NULL,
  snapshot_json TEXT NOT NULL,
  actor INTEGER NOT NULL REFERENCES staff(staff_id),
  created_at REAL NOT NULL,
  UNIQUE (plan_id, version)
);
CREATE TRIGGER pharmacy_care_plan_revisions_append_only_update BEFORE UPDATE ON pharmacy_care_plan_revisions
BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER pharmacy_care_plan_revisions_append_only_delete BEFORE DELETE ON pharmacy_care_plan_revisions
BEGIN SELECT RAISE(ABORT, 'append_only'); END;

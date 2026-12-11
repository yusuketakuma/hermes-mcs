-- 構造化薬歴と医師・ケアマネジャーへの報告。確定後の訂正は上書きせず訂正版として残す。3年は削除しない。
CREATE TABLE pharmacy_visit_records (
  record_id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL REFERENCES visits(visit_id),
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  adherence TEXT NOT NULL DEFAULT '' CHECK (length(adherence) <= 1000),
  storage TEXT NOT NULL DEFAULT '' CHECK (length(storage) <= 500),
  leftover TEXT NOT NULL DEFAULT '' CHECK (length(leftover) <= 500),
  leftover_none INTEGER NOT NULL DEFAULT 0 CHECK (leftover_none IN (0, 1)),
  concurrent TEXT NOT NULL DEFAULT '' CHECK (length(concurrent) <= 500),
  condition_change TEXT NOT NULL DEFAULT '' CHECK (length(condition_change) <= 1000),
  interactions TEXT NOT NULL DEFAULT '' CHECK (length(interactions) <= 500),
  support TEXT NOT NULL DEFAULT '' CHECK (length(support) <= 500),
  guidance TEXT NOT NULL DEFAULT '' CHECK (length(guidance) <= 1000),
  consultation TEXT NOT NULL DEFAULT '' CHECK (length(consultation) <= 500),
  points TEXT NOT NULL DEFAULT '' CHECK (length(points) <= 1000),
  patient_specific TEXT NOT NULL DEFAULT '' CHECK (length(patient_specific) <= 1000),
  status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'confirmed')),
  confirmed_by INTEGER REFERENCES staff(staff_id),
  confirmed_at REAL,
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE (visit_id)
);
CREATE INDEX pharmacy_visit_records_patient ON pharmacy_visit_records(patient_id, created_at);
CREATE TABLE pharmacy_visit_record_revisions (
  revision_id INTEGER PRIMARY KEY,
  record_id INTEGER NOT NULL REFERENCES pharmacy_visit_records(record_id),
  version INTEGER NOT NULL,
  reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 200),
  snapshot_json TEXT NOT NULL,
  actor INTEGER NOT NULL REFERENCES staff(staff_id),
  created_at REAL NOT NULL,
  UNIQUE (record_id, version)
);
CREATE TRIGGER rx_record_revisions_append_only_update BEFORE UPDATE ON pharmacy_visit_record_revisions
BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER rx_record_revisions_append_only_delete BEFORE DELETE ON pharmacy_visit_record_revisions
BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TABLE pharmacy_reports (
  report_id INTEGER PRIMARY KEY,
  record_id INTEGER NOT NULL REFERENCES pharmacy_visit_records(record_id),
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  recipient_kind TEXT NOT NULL CHECK (recipient_kind IN ('physician', 'caremanager')),
  recipient TEXT NOT NULL DEFAULT '' CHECK (length(recipient) <= 100),
  snapshot_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'confirmed')),
  created_by INTEGER NOT NULL REFERENCES staff(staff_id),
  confirmed_by INTEGER REFERENCES staff(staff_id),
  confirmed_at REAL,
  provided_method TEXT CHECK (provided_method IS NULL OR provided_method IN ('hand', 'fax', 'mail', 'electronic', 'other')),
  provided_on TEXT NOT NULL DEFAULT '',
  provided_note TEXT NOT NULL DEFAULT '' CHECK (length(provided_note) <= 200),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX pharmacy_reports_patient ON pharmacy_reports(patient_id, created_at);

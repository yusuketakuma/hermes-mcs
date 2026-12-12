-- 他の事業所の訪問の予定（#643）。対象は患者か施設のどちらか1つ。入居者は施設の行を既定にする。
CREATE TABLE external_visits (
  external_id INTEGER PRIMARY KEY,
  patient_id INTEGER REFERENCES patients(patient_id),
  facility_id INTEGER REFERENCES facilities(facility_id),
  organization_id INTEGER REFERENCES organizations(organization_id),
  kind TEXT NOT NULL CHECK (kind IN ('house_call', 'nursing', 'daycare', 'helper')),
  rule TEXT NOT NULL DEFAULT '' CHECK (rule IN ('', 'weekly', 'biweekly', 'monthly')),
  weekday INTEGER CHECK (weekday BETWEEN 0 AND 6),
  start_date TEXT NOT NULL,
  end_date TEXT NOT NULL DEFAULT '',
  start_time TEXT NOT NULL DEFAULT '',
  end_time TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'candidate')),
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  CHECK ((patient_id IS NULL) != (facility_id IS NULL)),
  CHECK ((rule = '') = (weekday IS NULL))
);
CREATE INDEX external_visits_patient ON external_visits(patient_id, start_date) WHERE patient_id IS NOT NULL;
CREATE INDEX external_visits_facility ON external_visits(facility_id, start_date) WHERE facility_id IS NOT NULL;

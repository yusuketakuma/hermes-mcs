-- Prescription sources (institution + department) as single records shared across the office:
-- spelling variants no longer split the counting. The prescription keeps its entered text.
CREATE TABLE pharmacy_rx_sources (
  source_id INTEGER PRIMARY KEY,
  name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 100),
  department TEXT NOT NULL DEFAULT '' CHECK (length(department) <= 60),
  -- search_fold of name and department joined; identical spellings fold to one record.
  fold_key TEXT NOT NULL UNIQUE,
  -- When merged, key_of follows this one hop to the surviving record; chains are refused.
  merged_into INTEGER REFERENCES pharmacy_rx_sources(source_id),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
ALTER TABLE pharmacy_prescriptions ADD COLUMN source_id INTEGER REFERENCES pharmacy_rx_sources(source_id);
ALTER TABLE pharmacy_prescriptions ADD COLUMN department TEXT NOT NULL DEFAULT '' CHECK (length(department) <= 60);
CREATE INDEX pharmacy_prescriptions_source ON pharmacy_prescriptions(source_id);

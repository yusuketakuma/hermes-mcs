-- Facilities, units inside them, and the residency periods that place a patient there.
CREATE TABLE facilities (
  facility_id INTEGER PRIMARY KEY,
  name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 100),
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE facility_units (
  unit_id INTEGER PRIMARY KEY,
  facility_id INTEGER NOT NULL REFERENCES facilities(facility_id),
  name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 100),
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE (facility_id, name),
  UNIQUE (unit_id, facility_id)
);

CREATE TABLE patient_residencies (
  residency_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  facility_id INTEGER NOT NULL REFERENCES facilities(facility_id),
  unit_id INTEGER REFERENCES facility_units(unit_id),
  -- Calendar days at the site; date(x) IS x refuses 2026-13-99 and 2026-02-31 alike.
  -- ended_on is the last day of residence.
  started_on TEXT NOT NULL CHECK (date(started_on) IS started_on),
  ended_on TEXT CHECK (ended_on IS NULL OR date(ended_on) IS ended_on),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  CHECK (ended_on IS NULL OR ended_on >= started_on),
  FOREIGN KEY (unit_id, facility_id) REFERENCES facility_units(unit_id, facility_id)
);
CREATE INDEX patient_residencies_place
  ON patient_residencies(facility_id, unit_id, started_on);
-- A patient lives in one facility at a time: at most one residency is left open.
CREATE UNIQUE INDEX patient_residencies_open
  ON patient_residencies(patient_id) WHERE ended_on IS NULL;
CREATE INDEX patient_residencies_patient
  ON patient_residencies(patient_id, ended_on);

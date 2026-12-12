-- Registered condition names (not diagnoses), allergies and side-effect history.
-- Names are plain text without a master; the same patient cannot carry the same name twice.
CREATE TABLE patient_conditions (
  condition_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 100),
  -- Where the registration comes from; always required so a name is never taken as a diagnosis.
  source TEXT NOT NULL CHECK (source IN ('prescription', 'doctor_document', 'patient_family', 'mcs_post', 'other')),
  primary_flag INTEGER NOT NULL DEFAULT 0 CHECK (primary_flag IN (0, 1)),
  confirmed_on TEXT CHECK (confirmed_on IS NULL OR date(confirmed_on) IS confirmed_on),
  started_on TEXT CHECK (started_on IS NULL OR date(started_on) IS started_on),
  -- ended_on is the last day the condition applied; a row with it is the patient's history.
  ended_on TEXT CHECK (ended_on IS NULL OR date(ended_on) IS ended_on),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE (patient_id, name),
  CHECK (ended_on IS NULL OR started_on IS NULL OR ended_on >= started_on)
);
CREATE INDEX patient_conditions_patient ON patient_conditions(patient_id, ended_on, name);
-- At most one row per patient is the primary condition.
CREATE UNIQUE INDEX patient_conditions_one_primary ON patient_conditions(patient_id) WHERE primary_flag=1;

CREATE TABLE patient_allergies (
  allergy_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  kind TEXT NOT NULL CHECK (kind IN ('allergy', 'side_effect')),
  cause TEXT NOT NULL CHECK (length(trim(cause)) BETWEEN 1 AND 100),
  symptom TEXT NOT NULL DEFAULT '' CHECK (length(symptom) <= 200),
  timing TEXT NOT NULL DEFAULT '' CHECK (length(timing) <= 100),
  source TEXT NOT NULL CHECK (source IN ('prescription', 'doctor_document', 'patient_family', 'mcs_post', 'other')),
  confirmed_on TEXT CHECK (confirmed_on IS NULL OR date(confirmed_on) IS confirmed_on),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX patient_allergies_patient ON patient_allergies(patient_id, active, kind, allergy_id);

-- "Checked and none" per patient and kind, with the day it was confirmed; distinct from unregistered.
CREATE TABLE patient_allergy_none (
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  kind TEXT NOT NULL CHECK (kind IN ('allergy', 'side_effect')),
  confirmed_on TEXT NOT NULL CHECK (date(confirmed_on) IS confirmed_on),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  created_at REAL NOT NULL,
  PRIMARY KEY (patient_id, kind)
);

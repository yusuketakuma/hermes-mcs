-- Facility details, unit-level care rounds and the placement details needed to run them.
ALTER TABLE facilities ADD COLUMN kind TEXT NOT NULL DEFAULT '' CHECK (length(kind) <= 30);
ALTER TABLE facilities ADD COLUMN postal_code TEXT NOT NULL DEFAULT '' CHECK (length(postal_code) <= 8);
ALTER TABLE facilities ADD COLUMN address TEXT NOT NULL DEFAULT '' CHECK (length(address) <= 200);
ALTER TABLE facilities ADD COLUMN visit_cycle TEXT NOT NULL DEFAULT '' CHECK (length(visit_cycle) <= 100);
ALTER TABLE facilities ADD COLUMN note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 500);
ALTER TABLE facilities ADD COLUMN version INTEGER NOT NULL DEFAULT 1;

ALTER TABLE facility_units ADD COLUMN sort_order INTEGER CHECK (sort_order IS NULL OR sort_order BETWEEN 1 AND 9999);
ALTER TABLE patient_residencies ADD COLUMN room_label TEXT NOT NULL DEFAULT '' CHECK (length(room_label) <= 30);
ALTER TABLE patient_residencies ADD COLUMN round_order INTEGER CHECK (round_order IS NULL OR round_order BETWEEN 1 AND 9999);
ALTER TABLE patient_residencies ADD COLUMN version INTEGER NOT NULL DEFAULT 1;

-- Who at a facility receives which kind of call in which hours. A blank contact name means the office or shift.
CREATE TABLE facility_contacts (
  contact_id INTEGER PRIMARY KEY,
  facility_id INTEGER NOT NULL REFERENCES facilities(facility_id),
  name TEXT NOT NULL DEFAULT '' CHECK (length(name) <= 60),
  role TEXT NOT NULL CHECK (length(trim(role)) BETWEEN 1 AND 40),
  phone TEXT NOT NULL CHECK (length(trim(phone)) BETWEEN 1 AND 20),
  time_band TEXT NOT NULL DEFAULT '' CHECK (length(time_band) <= 60),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX facility_contacts_facility ON facility_contacts(facility_id, active, contact_id);

-- Hospital admission, overnight stay, short stay or temporary pause. ended_on is the last absent day.
CREATE TABLE patient_absences (
  absence_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  kind TEXT NOT NULL CHECK (kind IN ('hospital', 'overnight', 'short_stay', 'pause')),
  started_on TEXT NOT NULL CHECK (date(started_on) IS started_on),
  ended_on TEXT CHECK (ended_on IS NULL OR date(ended_on) IS ended_on),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  CHECK (ended_on IS NULL OR ended_on >= started_on)
);
CREATE INDEX patient_absences_patient ON patient_absences(patient_id, started_on);
CREATE UNIQUE INDEX patient_absences_open ON patient_absences(patient_id) WHERE ended_on IS NULL;

-- One unit-level round on one day. Patient visit rows point back to it, so the round can be read as one piece of work.
CREATE TABLE visit_rounds (
  round_id INTEGER PRIMARY KEY,
  facility_id INTEGER NOT NULL REFERENCES facilities(facility_id),
  unit_id INTEGER REFERENCES facility_units(unit_id),
  staff_id INTEGER REFERENCES staff(staff_id),
  round_date TEXT NOT NULL CHECK (date(round_date) IS round_date),
  start_time TEXT CHECK (start_time IS NULL OR start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
  status TEXT NOT NULL DEFAULT 'planned' CHECK (status IN ('planned', 'done', 'cancelled')),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 500),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  CHECK (status != 'done' OR staff_id IS NOT NULL),
  FOREIGN KEY (unit_id, facility_id) REFERENCES facility_units(unit_id, facility_id)
);
CREATE INDEX visit_rounds_day ON visit_rounds(round_date, facility_id, unit_id);
ALTER TABLE visits ADD COLUMN round_id INTEGER REFERENCES visit_rounds(round_id);
CREATE INDEX visits_round ON visits(round_id, visit_id);

-- Geocoded facility places are shared by every resident's round, so one building is looked up once.
CREATE TABLE facility_locations (
  facility_id INTEGER PRIMARY KEY REFERENCES facilities(facility_id),
  address_sha256 TEXT NOT NULL,
  lon REAL NOT NULL,
  lat REAL NOT NULL,
  located_at REAL NOT NULL
);

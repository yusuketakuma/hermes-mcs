-- A patient's key persons: several, in contact order, with role flags. The legacy three columns on patients
-- stay in place unread; a patient carrying any of them becomes the contact-order-1 row here.
-- The schema keeps name optional so legacy rows copy as they are; writes require it.
CREATE TABLE patient_keypersons (
  keyperson_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  name TEXT NOT NULL DEFAULT '' CHECK (length(name) <= 60),
  relation TEXT NOT NULL DEFAULT '' CHECK (length(relation) <= 20),
  phone TEXT NOT NULL DEFAULT '' CHECK (length(phone) <= 20),
  contact_order INTEGER NOT NULL CHECK (contact_order BETWEEN 1 AND 99),
  -- JSON array of role codes (urgent, medication, payment, cohabiting, contract); one person may carry several.
  roles TEXT NOT NULL DEFAULT '[]' CHECK (substr(roles, 1, 1) = '['),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX patient_keypersons_patient ON patient_keypersons(patient_id, active, contact_order);

INSERT INTO patient_keypersons(patient_id, name, relation, phone, contact_order, roles, note, active, version, created_at, updated_at)
  SELECT patient_id, keyperson_name, keyperson_relation, keyperson_phone, 1, '[]', '', 1, 1, created_at, updated_at
  FROM patients WHERE keyperson_name<>'' OR keyperson_relation<>'' OR keyperson_phone<>'';

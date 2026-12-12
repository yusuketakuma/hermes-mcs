-- 同一建物の可能性を人が確かめた記録。システムは候補までしか出さず、断定はこの行だけ。
CREATE TABLE pharmacy_building_confirmations (
  confirmation_id INTEGER PRIMARY KEY,
  patient_a INTEGER NOT NULL REFERENCES patients(patient_id),
  patient_b INTEGER NOT NULL REFERENCES patients(patient_id),
  same_building INTEGER NOT NULL CHECK (same_building IN (0, 1)),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  confirmed_by INTEGER NOT NULL,
  confirmed_at TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  CHECK (patient_a < patient_b),
  UNIQUE (patient_a, patient_b)
);

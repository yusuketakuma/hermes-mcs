-- The insurance a patient is covered by in each period; periods never overlap and only one is ongoing.
CREATE TABLE pharmacy_patient_coverages (
    coverage_id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
    kind TEXT NOT NULL CHECK (kind IN ('medical', 'care')),
    care_level TEXT NOT NULL DEFAULT '' CHECK (care_level IN ('', '要支援1', '要支援2', '要介護1', '要介護2', '要介護3', '要介護4', '要介護5')),
    started_on TEXT NOT NULL,
    ended_on TEXT NOT NULL DEFAULT '',
    cert_valid_until TEXT NOT NULL DEFAULT '',
    confirmed_on TEXT NOT NULL,
    confirmed_method TEXT NOT NULL CHECK (confirmed_method IN ('card', 'online', 'hearing', 'facility', 'other')),
    note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX pharmacy_patient_coverages_patient ON pharmacy_patient_coverages(patient_id, started_on);

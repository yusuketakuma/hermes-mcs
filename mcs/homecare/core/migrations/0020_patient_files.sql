-- Photos and documents of a patient (the way in, instructions); content lives in data/homecare_files/ by hash.
CREATE TABLE patient_files (
    file_id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
    kind TEXT NOT NULL CHECK (kind IN ('directions', 'document', 'other')),
    title TEXT NOT NULL CHECK (length(trim(title)) BETWEEN 1 AND 100),
    taken_on TEXT NOT NULL DEFAULT '' CHECK (taken_on='' OR taken_on GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
    format TEXT NOT NULL CHECK (format IN ('jpeg', 'png', 'pdf')),
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    orientation INTEGER NOT NULL DEFAULT 1,
    added_by INTEGER NOT NULL REFERENCES staff(staff_id),
    added_at REAL NOT NULL,
    withdrawn_by INTEGER REFERENCES staff(staff_id),
    withdrawn_at REAL
);
CREATE INDEX patient_files_patient ON patient_files(patient_id, file_id);
CREATE INDEX patient_files_hash ON patient_files(sha256);

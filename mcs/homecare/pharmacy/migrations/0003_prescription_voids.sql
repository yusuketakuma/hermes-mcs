-- A voided prescription stays as a row with its reason and actor; it is never deleted.
-- It drops out of every calculation (expected dates, notices, differences, the visit sheet) but stays in the history.
ALTER TABLE pharmacy_prescriptions ADD COLUMN voided_at REAL;
ALTER TABLE pharmacy_prescriptions ADD COLUMN voided_by INTEGER REFERENCES staff(staff_id);
ALTER TABLE pharmacy_prescriptions ADD COLUMN void_kind TEXT CHECK (void_kind IS NULL OR void_kind IN ('wrong_patient', 'entry_error', 'reissued', 'duplicate', 'other'));
ALTER TABLE pharmacy_prescriptions ADD COLUMN void_note TEXT NOT NULL DEFAULT '' CHECK (length(void_note) <= 200);
ALTER TABLE pharmacy_prescriptions ADD COLUMN superseded_by INTEGER REFERENCES pharmacy_prescriptions(prescription_id);
-- Voided at, by and kind are either all empty or all filled; SQLite cannot add a table CHECK with ALTER, so the
-- invariant is held by the void/restore writes being the only writers of these columns, and tested in the ledger tests.
CREATE INDEX pharmacy_prescriptions_voided ON pharmacy_prescriptions(patient_id, voided_at);

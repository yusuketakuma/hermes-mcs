-- A pharmacist confirms the dosing period (start and end dates) of a prescription;
-- editing a line's dates or days afterwards drops the confirmation.
ALTER TABLE pharmacy_prescriptions ADD COLUMN period_confirmed_by INTEGER REFERENCES staff(staff_id);
ALTER TABLE pharmacy_prescriptions ADD COLUMN period_confirmed_at REAL;

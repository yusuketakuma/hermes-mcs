-- A prescription drafted from another keeps its source id, so the copying is traceable.
ALTER TABLE pharmacy_prescriptions ADD COLUMN copied_from INTEGER REFERENCES pharmacy_prescriptions(prescription_id);

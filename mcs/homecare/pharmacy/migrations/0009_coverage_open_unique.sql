-- Only one ongoing coverage per patient, enforced by the ledger itself (as patient_absences_open does).
CREATE UNIQUE INDEX pharmacy_patient_coverages_open ON pharmacy_patient_coverages(patient_id) WHERE ended_on='';

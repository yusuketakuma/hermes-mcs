-- A medicine line can carry the period it was dispensed or administered for.
ALTER TABLE pharmacy_prescription_lines ADD COLUMN started_on TEXT CHECK (started_on IS NULL OR date(started_on) IS started_on);
ALTER TABLE pharmacy_prescription_lines ADD COLUMN ended_on TEXT CHECK (ended_on IS NULL OR date(ended_on) IS ended_on);
CREATE INDEX rx_lines_period ON pharmacy_prescription_lines(started_on, ended_on);

-- What kind of medicine a line is, when it is taken and how much per day.
-- Everything is nullable: rows recorded before this stay valid and are never guessed.
ALTER TABLE pharmacy_prescription_lines ADD COLUMN line_kind TEXT NOT NULL DEFAULT '' CHECK (line_kind IN ('', 'regular', 'prn', 'topical', 'injection', 'other'));
ALTER TABLE pharmacy_prescription_lines ADD COLUMN timings TEXT NOT NULL DEFAULT '[]' CHECK (substr(timings, 1, 1) = '[');
ALTER TABLE pharmacy_prescription_lines ADD COLUMN per_day INTEGER CHECK (per_day IS NULL OR per_day BETWEEN 1 AND 24);
ALTER TABLE pharmacy_prescription_lines ADD COLUMN daily_quantity REAL CHECK (daily_quantity IS NULL OR daily_quantity > 0);
ALTER TABLE pharmacy_prescription_lines ADD COLUMN quantity_unit TEXT NOT NULL DEFAULT '' CHECK (length(quantity_unit) <= 10);
ALTER TABLE pharmacy_prescription_lines ADD COLUMN interval_days INTEGER CHECK (interval_days IS NULL OR interval_days BETWEEN 1 AND 31);
-- Who the values came from: manual is a person, rule is a rule reading the person saved.
ALTER TABLE pharmacy_prescription_lines ADD COLUMN usage_read TEXT NOT NULL DEFAULT '' CHECK (usage_read IN ('', 'manual', 'rule'));

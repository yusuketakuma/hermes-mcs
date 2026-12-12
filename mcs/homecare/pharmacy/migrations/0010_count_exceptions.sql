-- 「回数の例外: あり」の印: 末期の悪性腫瘍・麻薬注射・中心静脈栄養など、医療保険で週2回かつ月8回までの
-- 例外がある患者を、期間つきで記録する。病名からは判定しない（#789 設計3）。
CREATE TABLE pharmacy_count_exceptions (
    exception_id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
    started_on TEXT NOT NULL,
    ended_on TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX pharmacy_count_exceptions_patient ON pharmacy_count_exceptions(patient_id, started_on);
-- Only one open period per patient, enforced by the ledger itself (as pharmacy_patient_coverages_open does).
CREATE UNIQUE INDEX pharmacy_count_exceptions_open ON pharmacy_count_exceptions(patient_id) WHERE ended_on='';

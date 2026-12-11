-- Free-text memos tied to a visit, newest first; edits are new rows so nothing is lost.
CREATE TABLE visit_memos (
    memo_id INTEGER PRIMARY KEY AUTOINCREMENT,
    visit_id INTEGER NOT NULL REFERENCES visits(visit_id),
    patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
    body TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 4000),
    written_by INTEGER NOT NULL REFERENCES staff(staff_id),
    written_at REAL NOT NULL,
    supersedes INTEGER REFERENCES visit_memos(memo_id)
);
CREATE INDEX visit_memos_visit ON visit_memos(visit_id, memo_id);

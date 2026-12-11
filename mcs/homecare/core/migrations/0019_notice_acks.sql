-- Ledger notices are computed on read, never stored; only a person's acknowledgement is kept.
CREATE TABLE notice_acks (
    ack_id INTEGER PRIMARY KEY AUTOINCREMENT,
    notice_key TEXT NOT NULL,
    rule TEXT NOT NULL,
    module TEXT NOT NULL,
    patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
    acked_by INTEGER NOT NULL REFERENCES staff(staff_id),
    acked_at REAL NOT NULL,
    until TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    unacked_by INTEGER REFERENCES staff(staff_id),
    unacked_at REAL
);
CREATE INDEX notice_acks_key ON notice_acks(notice_key, ack_id);
-- Overdue planned visits are one of the core notice rules; this index keeps the scan off the whole table.
CREATE INDEX visits_planned_day ON visits(visit_date) WHERE status='planned';

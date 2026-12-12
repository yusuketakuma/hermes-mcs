-- 予定表を渡した事実の記録。追記だけで、誤りは打ち消しの行で直す。
CREATE TABLE schedule_handovers (
  handover_id INTEGER PRIMARY KEY,
  recipient_type TEXT NOT NULL CHECK (recipient_type IN ('patient', 'facility', 'organization')),
  recipient_id INTEGER NOT NULL,
  month TEXT NOT NULL CHECK (month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]'),
  hash TEXT NOT NULL,
  method TEXT NOT NULL CHECK (method IN ('hand', 'mail', 'fax', 'phone', 'board')),
  handed_on TEXT NOT NULL CHECK (date(handed_on) IS handed_on),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  reverses INTEGER REFERENCES schedule_handovers(handover_id),
  actor INTEGER NOT NULL REFERENCES staff(staff_id),
  created_at REAL NOT NULL
);
CREATE INDEX schedule_handovers_recipient ON schedule_handovers(recipient_type, recipient_id, month);
CREATE TRIGGER schedule_handovers_append_only_update BEFORE UPDATE ON schedule_handovers
BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER schedule_handovers_append_only_delete BEFORE DELETE ON schedule_handovers
BEGIN SELECT RAISE(ABORT, 'append_only'); END;

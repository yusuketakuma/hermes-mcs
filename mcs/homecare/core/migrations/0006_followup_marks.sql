CREATE TABLE followup_item_marks (
  item_id TEXT NOT NULL CHECK (length(item_id) = 32),
  action TEXT NOT NULL CHECK (action IN ('confirmed', 'assigned', 'deferred', 'external_done')),
  actor_staff_id INTEGER NOT NULL REFERENCES staff(staff_id),
  marked_at REAL NOT NULL,
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  PRIMARY KEY (item_id, action)
);
CREATE INDEX idx_followup_item_marks_item ON followup_item_marks(item_id);

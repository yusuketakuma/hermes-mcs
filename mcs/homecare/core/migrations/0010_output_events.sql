-- Ledger outputs carry patient information out of the screen, so every output is recorded before it is returned.
CREATE TABLE output_events (
  output_id INTEGER PRIMARY KEY,
  at REAL NOT NULL,
  actor_staff_id INTEGER NOT NULL REFERENCES staff(staff_id),
  report TEXT NOT NULL CHECK (length(report) <= 60),
  scope_json TEXT NOT NULL CHECK (length(scope_json) <= 1000),
  format TEXT NOT NULL CHECK (format IN ('print', 'csv')),
  fieldset TEXT NOT NULL CHECK (length(fieldset) <= 40),
  row_count INTEGER NOT NULL CHECK (row_count >= 0)
);
CREATE INDEX output_events_actor ON output_events(actor_staff_id, at);
CREATE TRIGGER output_events_append_only_update BEFORE UPDATE ON output_events
BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER output_events_append_only_delete BEFORE DELETE ON output_events
BEGIN SELECT RAISE(ABORT, 'append_only'); END;

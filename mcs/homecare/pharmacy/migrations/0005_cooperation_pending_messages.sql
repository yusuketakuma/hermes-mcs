-- Non-terminal MCS message bodies awaiting a later cooperative-pharmacy import pass.
CREATE TABLE pharmacy_cooperation_pending_messages (
  message_id INTEGER PRIMARY KEY CHECK (message_id > 0),
  project_id INTEGER NOT NULL CHECK (project_id > 0),
  first_seen_at REAL NOT NULL,
  last_seen_at REAL NOT NULL
);
CREATE INDEX coop_pending_messages_project ON pharmacy_cooperation_pending_messages(project_id, message_id);

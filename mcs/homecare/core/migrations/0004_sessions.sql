-- Resident-screen authentication: server-side staff sessions and the single-use
-- enrollment tokens they are issued from.  Only the sha256 of a token is ever
-- stored; the token itself is shown once at issue time and carried by the browser.
CREATE TABLE staff_sessions (
  session_hash TEXT PRIMARY KEY CHECK (length(session_hash) = 64),
  staff_id INTEGER NOT NULL REFERENCES staff(staff_id),
  tailscale_login TEXT NOT NULL,
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  last_used_at REAL,
  revoked_at REAL
);
CREATE INDEX staff_sessions_staff ON staff_sessions(staff_id);
CREATE TABLE staff_enrollments (
  token_hash TEXT PRIMARY KEY CHECK (length(token_hash) = 64),
  staff_id INTEGER REFERENCES staff(staff_id),
  tailscale_login TEXT,
  first_admin INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  used_at REAL,
  revoked_at REAL
);

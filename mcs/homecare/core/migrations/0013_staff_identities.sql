-- A staff member's verified identities in chat systems and MCS; active external ids are unique per kind.
CREATE TABLE staff_identities (
  identity_id INTEGER PRIMARY KEY,
  staff_id INTEGER NOT NULL REFERENCES staff(staff_id),
  kind TEXT NOT NULL CHECK (kind IN ('slack_user', 'discord_user', 'lineworks_user', 'mcs_sender')),
  external_id TEXT NOT NULL CHECK (length(trim(external_id)) BETWEEN 1 AND 200),
  verified_by INTEGER NOT NULL REFERENCES staff(staff_id),
  verified_at REAL NOT NULL,
  ended_at REAL,
  ended_by INTEGER REFERENCES staff(staff_id),
  CHECK ((ended_at IS NULL) = (ended_by IS NULL))
);
CREATE UNIQUE INDEX staff_identities_external_active ON staff_identities(kind, external_id) WHERE ended_at IS NULL;
CREATE INDEX staff_identities_staff ON staff_identities(staff_id, identity_id);

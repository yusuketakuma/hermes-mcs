-- Non-human writers (import jobs and candidate builders) never impersonate a staff row.
-- actor_staff_id stays NULL; the declared module code and the source record make the writer auditable.
ALTER TABLE audit_events ADD COLUMN system_code TEXT;
ALTER TABLE audit_events ADD COLUMN source_json TEXT;

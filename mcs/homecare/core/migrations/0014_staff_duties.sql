-- On-duty time windows of staff: a daily clock range (overnight when start>end) during which
-- notifications also reach the duty staff's route. Ended rows never resolve again.
CREATE TABLE staff_duties (
  duty_id INTEGER PRIMARY KEY,
  staff_id INTEGER NOT NULL REFERENCES staff(staff_id),
  start_min INTEGER NOT NULL CHECK (start_min BETWEEN 0 AND 1439),
  end_min INTEGER NOT NULL CHECK (end_min BETWEEN 0 AND 1439 AND end_min <> start_min),
  created_by INTEGER NOT NULL REFERENCES staff(staff_id),
  created_at REAL NOT NULL,
  ended_at REAL,
  ended_by INTEGER REFERENCES staff(staff_id),
  CHECK ((ended_at IS NULL) = (ended_by IS NULL))
);
CREATE INDEX staff_duties_staff ON staff_duties(staff_id, duty_id);
CREATE INDEX staff_duties_active ON staff_duties(ended_at) WHERE ended_at IS NULL;

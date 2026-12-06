-- Staff commitments other than patient visits. Times are local wall-clock times; an all-day row has neither.
CREATE TABLE staff_events (
  event_id INTEGER PRIMARY KEY,
  staff_id INTEGER NOT NULL REFERENCES staff(staff_id),
  kind TEXT NOT NULL CHECK (kind GLOB '[a-z]*.[a-z]*'),
  event_date TEXT NOT NULL CHECK (event_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  start_time TEXT CHECK (start_time IS NULL OR start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
  end_time TEXT CHECK (end_time IS NULL OR end_time GLOB '[0-2][0-9]:[0-5][0-9]'),
  all_day INTEGER NOT NULL DEFAULT 0 CHECK (all_day IN (0, 1)),
  title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 100),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 500),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  CHECK ((all_day=1 AND start_time IS NULL AND end_time IS NULL) OR
         (all_day=0 AND start_time IS NOT NULL AND end_time IS NOT NULL AND end_time>start_time))
);
CREATE INDEX staff_events_day ON staff_events(event_date, staff_id, start_time);

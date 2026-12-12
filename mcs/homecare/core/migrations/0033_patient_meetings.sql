-- 患者に結ぶ会議（#796）。訪問ではないので visits には入れず、訪問の回数にも数えない。
CREATE TABLE patient_meetings (
  meeting_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  kind TEXT NOT NULL,
  meeting_date TEXT NOT NULL,
  start_time TEXT NOT NULL DEFAULT '',
  end_time TEXT NOT NULL DEFAULT '',
  place TEXT NOT NULL DEFAULT '' CHECK (length(place) <= 100),
  discharge_planned_on TEXT NOT NULL DEFAULT '',
  discharge_rx_note TEXT NOT NULL DEFAULT '' CHECK (length(discharge_rx_note) <= 200),
  first_visit_pref_date TEXT NOT NULL DEFAULT '',
  medication_handover TEXT NOT NULL DEFAULT '' CHECK (length(medication_handover) <= 500),
  next_steps TEXT NOT NULL DEFAULT '' CHECK (length(next_steps) <= 500),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 500),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE patient_meeting_staff (
  meeting_id INTEGER NOT NULL REFERENCES patient_meetings(meeting_id),
  staff_id INTEGER NOT NULL REFERENCES staff(staff_id),
  PRIMARY KEY (meeting_id, staff_id)
);
CREATE INDEX patient_meetings_patient ON patient_meetings(patient_id, meeting_date);
CREATE INDEX patient_meetings_date ON patient_meetings(meeting_date);

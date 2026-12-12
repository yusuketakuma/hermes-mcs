-- Structured patient sharing, direct contacts, incidents and billing classification for cooperative pharmacy.
ALTER TABLE pharmacy_cooperation_enrollments ADD COLUMN ended_on TEXT CHECK (ended_on IS NULL OR date(ended_on) IS ended_on);
ALTER TABLE pharmacy_cooperation_enrollments ADD COLUMN end_reason TEXT NOT NULL DEFAULT '' CHECK (length(end_reason) <= 100);
ALTER TABLE pharmacy_cooperation_enrollments ADD COLUMN initial_document_delivered_on TEXT CHECK (initial_document_delivered_on IS NULL OR date(initial_document_delivered_on) IS initial_document_delivered_on);
ALTER TABLE pharmacy_cooperation_enrollments ADD COLUMN professions_explained_detail TEXT NOT NULL DEFAULT '' CHECK (length(professions_explained_detail) <= 200);

ALTER TABLE pharmacy_cooperation_cases ADD COLUMN service_category TEXT NOT NULL DEFAULT 'unknown'
  CHECK (service_category IN ('unknown', 'regular_medical_1', 'regular_medical_2', 'regular_medical_3',
                              'regular_care_1', 'regular_care_2', 'regular_care_3',
                              'emergency_1', 'emergency_2', 'nonbillable'));
ALTER TABLE pharmacy_cooperation_cases ADD COLUMN time_band TEXT NOT NULL DEFAULT 'unknown'
  CHECK (time_band IN ('unknown', 'none', 'night', 'holiday', 'midnight'));
ALTER TABLE pharmacy_cooperation_cases ADD COLUMN physician_requested INTEGER
  CHECK (physician_requested IS NULL OR physician_requested IN (0, 1));
ALTER TABLE pharmacy_cooperation_cases ADD COLUMN physician_name TEXT NOT NULL DEFAULT '' CHECK (length(physician_name) <= 60);
ALTER TABLE pharmacy_cooperation_cases ADD COLUMN physician_requested_at TEXT NOT NULL DEFAULT '' CHECK (length(physician_requested_at) <= 40);
ALTER TABLE pharmacy_cooperation_cases ADD COLUMN nonbillable_reason TEXT NOT NULL DEFAULT '' CHECK (length(nonbillable_reason) <= 200);

CREATE TABLE pharmacy_cooperation_patient_profiles (
  profile_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL UNIQUE REFERENCES patients(patient_id),
  management_no TEXT NOT NULL DEFAULT '' CHECK (length(management_no) <= 40),
  shared_address TEXT NOT NULL DEFAULT '' CHECK (length(shared_address) <= 200),
  shared_contact TEXT NOT NULL DEFAULT '' CHECK (length(shared_contact) <= 200),
  emergency_contact TEXT NOT NULL DEFAULT '' CHECK (length(emergency_contact) <= 200),
  insurance_type TEXT NOT NULL DEFAULT 'unknown' CHECK (insurance_type IN ('unknown', 'medical', 'care')),
  care_level TEXT NOT NULL DEFAULT '' CHECK (length(care_level) <= 20),
  primary_doctor_name TEXT NOT NULL DEFAULT '' CHECK (length(primary_doctor_name) <= 60),
  primary_doctor_institution TEXT NOT NULL DEFAULT '' CHECK (length(primary_doctor_institution) <= 100),
  primary_doctor_after_hours TEXT NOT NULL DEFAULT '' CHECK (length(primary_doctor_after_hours) <= 200),
  nursing_contact TEXT NOT NULL DEFAULT '' CHECK (length(nursing_contact) <= 200),
  caremanager_contact TEXT NOT NULL DEFAULT '' CHECK (length(caremanager_contact) <= 200),
  other_professions_contact TEXT NOT NULL DEFAULT '' CHECK (length(other_professions_contact) <= 200),
  visit_frequency TEXT NOT NULL DEFAULT '' CHECK (length(visit_frequency) <= 80),
  plan_summary TEXT NOT NULL DEFAULT '' CHECK (length(plan_summary) <= 1000),
  medication_history_summary TEXT NOT NULL DEFAULT '' CHECK (length(medication_history_summary) <= 1000),
  medication_management_note TEXT NOT NULL DEFAULT '' CHECK (length(medication_management_note) <= 500),
  allergy_side_effect TEXT NOT NULL DEFAULT '' CHECK (length(allergy_side_effect) <= 500),
  interaction_note TEXT NOT NULL DEFAULT '' CHECK (length(interaction_note) <= 500),
  terminal_cancer_or_injectable_narcotics INTEGER CHECK (terminal_cancer_or_injectable_narcotics IS NULL OR terminal_cancer_or_injectable_narcotics IN (0, 1)),
  medical_narcotics INTEGER CHECK (medical_narcotics IS NULL OR medical_narcotics IN (0, 1)),
  narcotics_note TEXT NOT NULL DEFAULT '' CHECK (length(narcotics_note) <= 200),
  pca INTEGER CHECK (pca IS NULL OR pca IN (0, 1)),
  sterile INTEGER CHECK (sterile IS NULL OR sterile IN (0, 1)),
  visit_caution TEXT NOT NULL DEFAULT '' CHECK (length(visit_caution) <= 500),
  distance_within_16km INTEGER CHECK (distance_within_16km IS NULL OR distance_within_16km IN (0, 1)),
  source_message_id INTEGER CHECK (source_message_id IS NULL OR source_message_id > 0),
  source_posted_at TEXT NOT NULL DEFAULT '' CHECK (length(source_posted_at) <= 40),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX coop_profiles_management_no ON pharmacy_cooperation_patient_profiles(management_no);

CREATE TABLE pharmacy_cooperation_direct_contacts (
  contact_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  received_at TEXT NOT NULL DEFAULT '' CHECK (length(received_at) <= 40),
  receiver_name TEXT NOT NULL DEFAULT '' CHECK (length(receiver_name) <= 60),
  caller_kind TEXT NOT NULL DEFAULT 'unknown' CHECK (caller_kind IN ('unknown', 'patient', 'family', 'nursing', 'doctor', 'other')),
  caller_detail TEXT NOT NULL DEFAULT '' CHECK (length(caller_detail) <= 100),
  subject TEXT NOT NULL DEFAULT '' CHECK (length(subject) <= 1000),
  core_contact_result TEXT NOT NULL DEFAULT '' CHECK (length(core_contact_result) <= 200),
  response_kind TEXT NOT NULL DEFAULT 'unknown' CHECK (response_kind IN ('unknown', 'advice', 'doctor_guidance', 'substitute_visit', 'other')),
  response_detail TEXT NOT NULL DEFAULT '' CHECK (length(response_detail) <= 500),
  case_id INTEGER REFERENCES pharmacy_cooperation_cases(case_id),
  message_id INTEGER CHECK (message_id IS NULL OR message_id > 0),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 500),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX coop_contacts_patient ON pharmacy_cooperation_direct_contacts(patient_id, contact_id DESC);
CREATE INDEX coop_contacts_received ON pharmacy_cooperation_direct_contacts(received_at);

CREATE TABLE pharmacy_cooperation_incidents (
  incident_id INTEGER PRIMARY KEY,
  patient_id INTEGER REFERENCES patients(patient_id),
  incident_kind TEXT NOT NULL CHECK (incident_kind IN ('accident', 'near_miss', 'complaint', 'privacy')),
  occurred_at TEXT NOT NULL DEFAULT '' CHECK (length(occurred_at) <= 40),
  scene TEXT NOT NULL DEFAULT 'other' CHECK (scene IN ('request', 'visit', 'dispensing', 'mcs', 'billing', 'other')),
  summary TEXT NOT NULL CHECK (length(trim(summary)) BETWEEN 1 AND 1000),
  patient_impact TEXT NOT NULL DEFAULT 'unknown' CHECK (patient_impact IN ('none', 'minor', 'treatment_required', 'unknown')),
  response TEXT NOT NULL DEFAULT '' CHECK (length(response) <= 1000),
  cause TEXT NOT NULL DEFAULT '' CHECK (length(cause) <= 500),
  prevention TEXT NOT NULL DEFAULT '' CHECK (length(prevention) <= 500),
  explanation_state TEXT NOT NULL DEFAULT 'unnecessary' CHECK (explanation_state IN ('done', 'pending', 'unnecessary')),
  report_state TEXT NOT NULL DEFAULT 'draft' CHECK (report_state IN ('draft', 'reported')),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX coop_incidents_occurred ON pharmacy_cooperation_incidents(occurred_at);

-- Template numbers 8 and 9 were added after the first import ledger; rebuild it because SQLite cannot alter its CHECK.
CREATE TABLE pharmacy_cooperation_events_v2 (
  event_id INTEGER PRIMARY KEY,
  case_id INTEGER REFERENCES pharmacy_cooperation_cases(case_id),
  patient_id INTEGER REFERENCES patients(patient_id),
  project_id INTEGER NOT NULL CHECK (project_id > 0),
  message_id INTEGER NOT NULL UNIQUE CHECK (message_id > 0),
  template_no INTEGER NOT NULL CHECK (template_no BETWEEN 1 AND 9),
  event_kind TEXT NOT NULL CHECK (event_kind IN ('plan_share', 'request', 'availability', 'report', 'plan_change', 'urgent',
                                                 'settlement_confirmation', 'direct_contact', 'termination')),
  match_state TEXT NOT NULL CHECK (match_state IN ('linked', 'unlinked', 'not_patient')),
  sender_name TEXT NOT NULL DEFAULT '' CHECK (length(sender_name) <= 100),
  organization TEXT NOT NULL DEFAULT '' CHECK (length(organization) <= 100),
  posted_at TEXT NOT NULL DEFAULT '' CHECK (length(posted_at) <= 40),
  posted_at_ts INTEGER,
  body_text TEXT NOT NULL,
  parsed_json TEXT NOT NULL,
  imported_at REAL NOT NULL
);
INSERT INTO pharmacy_cooperation_events_v2
SELECT event_id,case_id,patient_id,project_id,message_id,template_no,event_kind,match_state,
       sender_name,organization,posted_at,posted_at_ts,body_text,parsed_json,imported_at
FROM pharmacy_cooperation_events;
DROP TABLE pharmacy_cooperation_events;
ALTER TABLE pharmacy_cooperation_events_v2 RENAME TO pharmacy_cooperation_events;
CREATE INDEX coop_events_case ON pharmacy_cooperation_events(case_id, event_id);
CREATE INDEX coop_events_patient ON pharmacy_cooperation_events(patient_id, posted_at_ts);
CREATE TRIGGER coop_events_append_only_update BEFORE UPDATE ON pharmacy_cooperation_events
WHEN NEW.project_id IS NOT OLD.project_id
  OR NEW.message_id IS NOT OLD.message_id
  OR NEW.template_no IS NOT OLD.template_no
  OR NEW.event_kind IS NOT OLD.event_kind
  OR NEW.sender_name IS NOT OLD.sender_name
  OR NEW.organization IS NOT OLD.organization
  OR NEW.posted_at IS NOT OLD.posted_at
  OR NEW.posted_at_ts IS NOT OLD.posted_at_ts
  OR NEW.body_text IS NOT OLD.body_text
  OR NEW.parsed_json IS NOT OLD.parsed_json
  OR NEW.imported_at IS NOT OLD.imported_at
BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER coop_events_append_only_delete BEFORE DELETE ON pharmacy_cooperation_events
BEGIN SELECT RAISE(ABORT, 'append_only'); END;

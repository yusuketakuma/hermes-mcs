-- Home-care cooperative pharmacy enrollment, substitute-visit cases and the MCS import ledger.
CREATE TABLE pharmacy_cooperation_enrollments (
  enrollment_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL UNIQUE REFERENCES patients(patient_id),
  status TEXT NOT NULL DEFAULT 'preparing' CHECK (status IN ('preparing', 'active', 'suspended', 'ended')),
  contracted INTEGER NOT NULL DEFAULT 0 CHECK (contracted IN (0, 1)),
  contracted_on TEXT CHECK (contracted_on IS NULL OR date(contracted_on) IS contracted_on),
  patient_explained INTEGER NOT NULL DEFAULT 0 CHECK (patient_explained IN (0, 1)),
  professions_explained INTEGER NOT NULL DEFAULT 0 CHECK (professions_explained IN (0, 1)),
  initial_document_delivered INTEGER NOT NULL DEFAULT 0 CHECK (initial_document_delivered IN (0, 1)),
  backup_pharmacy_name TEXT NOT NULL DEFAULT '八幡薬剤師会薬局' CHECK (length(backup_pharmacy_name) <= 100),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 500),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX coop_enrollments_status ON pharmacy_cooperation_enrollments(status, patient_id);

CREATE TABLE pharmacy_cooperation_cases (
  case_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  status TEXT NOT NULL DEFAULT 'requested'
    CHECK (status IN ('requested', 'accepted', 'declined', 'reported', 'settled', 'cancelled')),
  requested_at TEXT NOT NULL DEFAULT '' CHECK (length(requested_at) <= 40),
  needed_by TEXT NOT NULL DEFAULT '' CHECK (length(needed_by) <= 80),
  reason TEXT NOT NULL DEFAULT '' CHECK (length(reason) <= 500),
  request_details TEXT NOT NULL DEFAULT '' CHECK (length(request_details) <= 500),
  visitor_name TEXT NOT NULL DEFAULT '' CHECK (length(visitor_name) <= 60),
  planned_visit_at TEXT NOT NULL DEFAULT '' CHECK (length(planned_visit_at) <= 80),
  reported_at TEXT NOT NULL DEFAULT '' CHECK (length(reported_at) <= 40),
  report_summary TEXT NOT NULL DEFAULT '' CHECK (length(report_summary) <= 1000),
  doctor_report_needed INTEGER CHECK (doctor_report_needed IS NULL OR doctor_report_needed IN (0, 1)),
  urgency TEXT NOT NULL DEFAULT 'unknown' CHECK (urgency IN ('unknown', 'low', 'medium', 'high')),
  prescription_accepted INTEGER CHECK (prescription_accepted IS NULL OR prescription_accepted IN (0, 1)),
  settlement_month TEXT NOT NULL DEFAULT '' CHECK (settlement_month GLOB '' OR settlement_month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]'),
  base_amount INTEGER CHECK (base_amount IS NULL OR base_amount BETWEEN 0 AND 1000000),
  transport_amount INTEGER NOT NULL DEFAULT 0 CHECK (transport_amount BETWEEN 0 AND 1000000),
  rate_percent INTEGER NOT NULL DEFAULT 150 CHECK (rate_percent BETWEEN 1 AND 500),
  settlement_status TEXT NOT NULL DEFAULT 'unconfirmed'
    CHECK (settlement_status IN ('unconfirmed', 'confirmed', 'invoiced', 'paid')),
  mcs_project_id INTEGER CHECK (mcs_project_id IS NULL OR mcs_project_id > 0),
  request_message_id INTEGER CHECK (request_message_id IS NULL OR request_message_id > 0),
  response_message_id INTEGER CHECK (response_message_id IS NULL OR response_message_id > 0),
  report_message_id INTEGER CHECK (report_message_id IS NULL OR report_message_id > 0),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 500),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX coop_cases_patient ON pharmacy_cooperation_cases(patient_id, case_id DESC);
CREATE INDEX coop_cases_status ON pharmacy_cooperation_cases(status, settlement_month);

CREATE TABLE pharmacy_cooperation_events (
  event_id INTEGER PRIMARY KEY,
  case_id INTEGER REFERENCES pharmacy_cooperation_cases(case_id),
  patient_id INTEGER REFERENCES patients(patient_id),
  project_id INTEGER NOT NULL CHECK (project_id > 0),
  message_id INTEGER NOT NULL UNIQUE CHECK (message_id > 0),
  template_no INTEGER NOT NULL CHECK (template_no BETWEEN 1 AND 7),
  event_kind TEXT NOT NULL CHECK (event_kind IN ('plan_share', 'request', 'availability', 'report', 'plan_change', 'urgent', 'settlement_confirmation')),
  match_state TEXT NOT NULL CHECK (match_state IN ('linked', 'unlinked', 'not_patient')),
  sender_name TEXT NOT NULL DEFAULT '' CHECK (length(sender_name) <= 100),
  organization TEXT NOT NULL DEFAULT '' CHECK (length(organization) <= 100),
  posted_at TEXT NOT NULL DEFAULT '' CHECK (length(posted_at) <= 40),
  posted_at_ts INTEGER,
  body_text TEXT NOT NULL,
  parsed_json TEXT NOT NULL,
  imported_at REAL NOT NULL
);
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

CREATE TABLE pharmacy_cooperation_import_state (
  state_id INTEGER PRIMARY KEY CHECK (state_id = 1),
  last_message_id INTEGER NOT NULL DEFAULT 0 CHECK (last_message_id >= 0),
  updated_at REAL NOT NULL
);

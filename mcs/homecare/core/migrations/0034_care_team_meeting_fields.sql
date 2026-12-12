-- サービス担当者会議の種類ごとの項目（#797）。表は #796 の patient_meetings のまま。
ALTER TABLE patient_meetings ADD COLUMN meeting_reason TEXT NOT NULL DEFAULT ''
  CHECK (meeting_reason IN ('', 'new', 'renewal', 'care_level_change', 'service_change', 'other'));
ALTER TABLE patient_meetings ADD COLUMN caremanager_organization_id INTEGER REFERENCES organizations(organization_id);
ALTER TABLE patient_meetings ADD COLUMN attendance TEXT NOT NULL DEFAULT ''
  CHECK (attendance IN ('', 'attend', 'absent_with_reply', 'absent'));
ALTER TABLE patient_meetings ADD COLUMN conveyed_note TEXT NOT NULL DEFAULT '' CHECK (length(conveyed_note) <= 500);
ALTER TABLE patient_meetings ADD COLUMN decided_note TEXT NOT NULL DEFAULT '' CHECK (length(decided_note) <= 500);
ALTER TABLE patient_meetings ADD COLUMN careplan_received_on TEXT NOT NULL DEFAULT '';

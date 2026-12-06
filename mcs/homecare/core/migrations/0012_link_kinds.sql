-- A link says whether the MCS room is one patient's room or a facility group shared by several residents.
ALTER TABLE patient_mcs_links ADD COLUMN kind TEXT NOT NULL DEFAULT 'patient_room'
  CHECK (kind IN ('patient_room', 'facility_group'));
CREATE INDEX patient_mcs_links_project_kind ON patient_mcs_links(project_id, kind, link_id);

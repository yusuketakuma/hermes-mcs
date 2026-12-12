-- 関係する事業所と担当者、患者との関係。施設は facilities が正本なので facility_id で結ぶ。
CREATE TABLE organizations (
  organization_id INTEGER PRIMARY KEY,
  name TEXT NOT NULL CHECK (length(trim(name)) BETWEEN 1 AND 100),
  kana TEXT NOT NULL DEFAULT '' CHECK (length(kana) <= 100),
  kind TEXT NOT NULL CHECK (kind IN ('medical', 'nursing', 'caremanager', 'pharmacy', 'other')),
  phone TEXT NOT NULL DEFAULT '' CHECK (length(phone) <= 20),
  fax TEXT NOT NULL DEFAULT '' CHECK (length(fax) <= 20),
  address TEXT NOT NULL DEFAULT '' CHECK (length(address) <= 200),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 500),
  facility_id INTEGER UNIQUE REFERENCES facilities(facility_id),
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE organization_contacts (
  contact_id INTEGER PRIMARY KEY,
  organization_id INTEGER NOT NULL REFERENCES organizations(organization_id),
  name TEXT NOT NULL DEFAULT '' CHECK (length(name) <= 60),
  role TEXT NOT NULL DEFAULT '' CHECK (length(role) <= 60),
  phone TEXT NOT NULL DEFAULT '' CHECK (length(phone) <= 20),
  hours TEXT NOT NULL DEFAULT '' CHECK (length(hours) <= 60),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX organization_contacts_org ON organization_contacts(organization_id);
CREATE TABLE patient_organizations (
  link_id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(patient_id),
  organization_id INTEGER NOT NULL REFERENCES organizations(organization_id),
  contact_id INTEGER REFERENCES organization_contacts(contact_id),
  relation TEXT NOT NULL CHECK (relation IN ('physician', 'nursing', 'caremanager', 'other')),
  started_on TEXT NOT NULL CHECK (date(started_on) IS started_on),
  ended_on TEXT CHECK (ended_on IS NULL OR date(ended_on) IS ended_on),
  note TEXT NOT NULL DEFAULT '' CHECK (length(note) <= 200),
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  CHECK (ended_on IS NULL OR ended_on >= started_on)
);
CREATE INDEX patient_organizations_patient ON patient_organizations(patient_id, ended_on);
CREATE INDEX patient_organizations_org ON patient_organizations(organization_id, ended_on);

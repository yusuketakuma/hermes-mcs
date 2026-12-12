-- 候補（確認待ちの提案）の器（#631）。状態の更新だけを許し、行の削除と内容の書換えは拒む。
CREATE TABLE suggestions (
  suggestion_id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (length(kind) BETWEEN 1 AND 60),
  patient_id INTEGER REFERENCES patients(patient_id),
  payload_json TEXT NOT NULL CHECK (length(payload_json) <= 8000),
  evidence_json TEXT NOT NULL CHECK (length(evidence_json) <= 8000),
  dedupe_key TEXT NOT NULL UNIQUE CHECK (length(dedupe_key) BETWEEN 8 AND 200),
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'adopted', 'rejected')),
  mechanism TEXT NOT NULL DEFAULT '' CHECK (length(mechanism) <= 100),
  created_by INTEGER,
  created_at REAL NOT NULL,
  decided_by INTEGER,
  decided_at REAL,
  decision_reason TEXT NOT NULL DEFAULT '' CHECK (length(decision_reason) <= 200),
  decision_note TEXT NOT NULL DEFAULT '' CHECK (length(decision_note) <= 200),
  adopted_record_json TEXT NOT NULL DEFAULT '' CHECK (length(adopted_record_json) <= 500),
  version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX suggestions_patient ON suggestions(patient_id, status);
CREATE INDEX suggestions_kind ON suggestions(kind, status);
CREATE TRIGGER suggestions_no_delete BEFORE DELETE ON suggestions
BEGIN SELECT RAISE(ABORT, 'suggestions are append-only'); END;
CREATE TRIGGER suggestions_no_content_update BEFORE UPDATE ON suggestions
WHEN OLD.kind != NEW.kind OR OLD.patient_id IS NOT NEW.patient_id
  OR OLD.payload_json != NEW.payload_json OR OLD.evidence_json != NEW.evidence_json
  OR OLD.dedupe_key != NEW.dedupe_key OR OLD.mechanism != NEW.mechanism
  OR OLD.created_by IS NOT NEW.created_by OR OLD.created_at != NEW.created_at
BEGIN SELECT RAISE(ABORT, 'suggestion content is fixed once written'); END;

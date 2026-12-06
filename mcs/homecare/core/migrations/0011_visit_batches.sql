-- Groups of visit writes made as one reviewed operation, with enough state to revert the unchanged ones.
CREATE TABLE visit_batches (
  batch_id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind GLOB '[a-z]*.[a-z]*'),
  actor_staff_id INTEGER NOT NULL REFERENCES staff(staff_id),
  at REAL NOT NULL,
  source_json TEXT,
  request_key TEXT CHECK (request_key IS NULL OR length(request_key) BETWEEN 8 AND 120),
  status TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'reverted')),
  reverted_by INTEGER REFERENCES staff(staff_id),
  reverted_at REAL
);
CREATE UNIQUE INDEX visit_batches_request ON visit_batches(request_key) WHERE request_key IS NOT NULL;
CREATE INDEX visit_batches_time ON visit_batches(at, kind);

CREATE TRIGGER visit_batches_revert_only_update BEFORE UPDATE ON visit_batches
WHEN OLD.batch_id<>NEW.batch_id OR OLD.kind<>NEW.kind OR OLD.actor_staff_id<>NEW.actor_staff_id OR
     OLD.at<>NEW.at OR OLD.source_json IS NOT NEW.source_json OR OLD.request_key IS NOT NEW.request_key
BEGIN SELECT RAISE(ABORT, 'batch_immutable'); END;

CREATE TABLE visit_batch_items (
  batch_id INTEGER NOT NULL REFERENCES visit_batches(batch_id),
  visit_id INTEGER NOT NULL REFERENCES visits(visit_id),
  operation TEXT NOT NULL CHECK (operation IN ('create', 'update')),
  before_json TEXT,
  after_version INTEGER NOT NULL CHECK (after_version >= 1),
  item_order INTEGER NOT NULL CHECK (item_order BETWEEN 1 AND 200),
  PRIMARY KEY (batch_id, item_order)
);
CREATE INDEX visit_batch_items_visit ON visit_batch_items(visit_id, batch_id);
CREATE TRIGGER visit_batch_items_append_only_update BEFORE UPDATE ON visit_batch_items
BEGIN SELECT RAISE(ABORT, 'append_only'); END;
CREATE TRIGGER visit_batch_items_append_only_delete BEFORE DELETE ON visit_batch_items
BEGIN SELECT RAISE(ABORT, 'append_only'); END;

"""依頼表と通知表の固定 DDL を所有する。"""


REQUEST_SCHEMA = """
CREATE TABLE IF NOT EXISTS requests(
  request_id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL, source_message_id INTEGER NOT NULL,
  source_hash TEXT NOT NULL, title TEXT NOT NULL,
  assignee TEXT, due_date TEXT,
  status TEXT NOT NULL CHECK(status IN ('open','in_progress','done','cancelled')),
  revision INTEGER NOT NULL CHECK(revision > 0),
  created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_requests_project ON requests(project_id,request_id);
CREATE TABLE IF NOT EXISTS command_receipts(
  command_id TEXT PRIMARY KEY NOT NULL, payload_hash TEXT NOT NULL,
  project_id INTEGER, request_id INTEGER,
  outcome TEXT NOT NULL CHECK(outcome IN ('applied','rejected')),
  receipt_json TEXT NOT NULL, processed_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_receipts_request ON command_receipts(request_id);
CREATE INDEX IF NOT EXISTS idx_receipts_processed ON command_receipts(processed_at);
CREATE TABLE IF NOT EXISTS snapshot_meta(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  generation_id TEXT NOT NULL, generated_at REAL NOT NULL);
"""


PATIENT_LIST_STATS_SCHEMA = """
CREATE TABLE IF NOT EXISTS patient_list_stats(
  project_id INTEGER PRIMARY KEY,
  schema_version INTEGER NOT NULL,
  rollup_artifact_id INTEGER NOT NULL,
  settings_digest TEXT NOT NULL,
  message_count INTEGER NOT NULL,
  latest_at INTEGER,
  requests INTEGER NOT NULL,
  not_found INTEGER NOT NULL,
  unknown INTEGER NOT NULL,
  built_at REAL NOT NULL);
"""


PATIENT_SIGNAL_STATS_SCHEMA = """
CREATE TABLE IF NOT EXISTS patient_signal_stats(
  project_id INTEGER PRIMARY KEY,
  schema_version INTEGER NOT NULL,
  complete_eval_at REAL NOT NULL,
  settings_digest TEXT NOT NULL,
  open_count INTEGER NOT NULL,
  built_at REAL NOT NULL);
"""


_STATS_ARTIFACT_KINDS = ("'extract_v1','extract_llm','canonical_projection','semantic_facts_v4',"
                         "'loop_candidate','loop_event','loop_relation_rejected','semantic_policy'")
# Post columns the rollup and its list counts read (reply_count reaches them
# through the thread fingerprint that marks reply evaluations current). A
# capture re-saves every listed post, rewriting its observation bookkeeping
# (updated_seen, is_unread, first_seen, notified_at, notify_age_excluded); none
# of those feeds the counts, and the rollup expires on observation time through
# its own message signature, so only a change in these columns invalidates the row.
_STATS_MESSAGE_INPUTS = ("message_id", "project_id", "parent_id", "sender_id", "sender_name",
                         "sender_type", "profession", "organization", "posted_at", "posted_at_ts",
                         "body_html", "body_text", "body_state", "content_hash", "reply_count")
# Attachment columns that describe the file. A capture relists every
# attachment with a freshly signed url, and a failed download only moves the
# retry bookkeeping (attempts, next_try, error); neither changes what was posted.
_STATS_ATTACHMENT_INPUTS = ("message_id", "file_id", "name", "local_path", "bytes", "sha256",
                            "state", "downloaded_at")


def _changed(columns):
    return " OR ".join(f"NEW.{column} IS NOT OLD.{column}" for column in columns)


def _trigger(name, head, body):
    # The text SQLite stores for the trigger, so an installed one compares
    # equal to its definition and is never replaced needlessly.
    return name, f"CREATE TRIGGER {name}\n{head} BEGIN\n{body}\nEND"


def _stats_message_trigger(timing, statement):
    when = f" WHEN {_changed(_STATS_MESSAGE_INPUTS)}" if timing == "update" else ""
    return _trigger(f"patient_list_stats_messages_{timing}",
                    f"AFTER {timing.upper()} ON messages{when}", f"  {statement};")


def _stats_revision_trigger(timing):
    message_ids = {"insert": "NEW.message_id", "update": "NEW.message_id,OLD.message_id",
                   "delete": "OLD.message_id"}[timing]
    return _trigger(f"patient_list_stats_revisions_{timing}",
                    f"AFTER {timing.upper()} ON message_revisions",
                    "  DELETE FROM patient_list_stats WHERE project_id IN\n"
                    f"    (SELECT project_id FROM messages WHERE message_id IN ({message_ids}));")


def _stats_artifact_trigger(timing):
    if timing == "insert":
        condition = f"NEW.kind IN ({_STATS_ARTIFACT_KINDS})"
        project_ids, message_ids = "NEW.project_id", "NEW.message_id"
        policy = "NEW.kind='semantic_policy'"
    elif timing == "update":
        condition = f"(NEW.kind IN ({_STATS_ARTIFACT_KINDS}) OR OLD.kind IN ({_STATS_ARTIFACT_KINDS}))"
        project_ids, message_ids = "NEW.project_id,OLD.project_id", "NEW.message_id,OLD.message_id"
        policy = "(NEW.kind='semantic_policy' OR OLD.kind='semantic_policy')"
    else:
        condition = f"OLD.kind IN ({_STATS_ARTIFACT_KINDS})"
        project_ids, message_ids = "OLD.project_id", "OLD.message_id"
        policy = "OLD.kind='semantic_policy'"
    return _trigger(f"patient_list_stats_artifacts_{timing}",
                    f"AFTER {timing.upper()} ON artifacts WHEN {condition}",
                    f"  DELETE FROM patient_list_stats WHERE project_id IN ({project_ids});\n"
                    "  DELETE FROM patient_list_stats WHERE project_id IN\n"
                    f"    (SELECT project_id FROM messages WHERE message_id IN ({message_ids}));\n"
                    f"  DELETE FROM patient_list_stats WHERE {policy};")


def _stats_attachment_trigger(timing):
    message_ids = {"insert": "NEW.message_id", "update": "NEW.message_id,OLD.message_id",
                   "delete": "OLD.message_id"}[timing]
    when = f" WHEN {_changed(_STATS_ATTACHMENT_INPUTS)}" if timing == "update" else ""
    return _trigger(f"patient_list_stats_attachments_{timing}",
                    f"AFTER {timing.upper()} ON attachments{when}",
                    "  DELETE FROM patient_list_stats WHERE project_id IN\n"
                    f"    (SELECT project_id FROM messages WHERE message_id IN ({message_ids}));")


def _stats_rollup_proof_trigger(timing):
    refs = {"update": "NEW.artifact_id,OLD.artifact_id", "delete": "OLD.artifact_id"}[timing]
    kinds = {"update": "(NEW.kind='patient_rollup' OR OLD.kind='patient_rollup')",
             "delete": "OLD.kind='patient_rollup'"}[timing]
    return _trigger(f"patient_list_stats_rollup_proof_{timing}",
                    f"AFTER {timing.upper()} ON artifacts WHEN {kinds}",
                    f"  DELETE FROM patient_list_stats WHERE rollup_artifact_id IN ({refs});")


# Input writes invalidate the derived row immediately; the rollup owner writes a fresh row after rebuilding.
# name -> exact DDL; the migration installs a trigger only when it is missing or differs.
PATIENT_LIST_STATS_TRIGGERS = dict((
    _stats_message_trigger("insert", "DELETE FROM patient_list_stats WHERE project_id=NEW.project_id"),
    _stats_message_trigger("update", "DELETE FROM patient_list_stats WHERE project_id IN (NEW.project_id,OLD.project_id)"),
    _stats_message_trigger("delete", "DELETE FROM patient_list_stats WHERE project_id=OLD.project_id"),
    _stats_revision_trigger("insert"),
    _stats_revision_trigger("update"),
    _stats_revision_trigger("delete"),
    _stats_attachment_trigger("insert"),
    _stats_attachment_trigger("update"),
    _stats_attachment_trigger("delete"),
    _stats_artifact_trigger("insert"),
    _stats_artifact_trigger("update"),
    _stats_artifact_trigger("delete"),
    _stats_rollup_proof_trigger("update"),
    _stats_rollup_proof_trigger("delete"),
))

# The same text with whitespace collapsed, for readers that audit stored triggers.
PATIENT_LIST_STATS_TRIGGER_SQL = {name: " ".join(ddl.split()) for name, ddl in PATIENT_LIST_STATS_TRIGGERS.items()}


def _signal_stats_artifact_trigger(timing):
    if timing == "insert":
        condition = "NEW.kind='signal_v1'"
        project_ids = "NEW.project_id"
    elif timing == "update":
        condition = "(NEW.kind='signal_v1' OR OLD.kind='signal_v1')"
        project_ids = "NEW.project_id,OLD.project_id"
    else:
        condition = "OLD.kind='signal_v1'"
        project_ids = "OLD.project_id"
    event = timing.upper()
    if timing == "update":
        columns = ("kind", "project_id", "content", "meta")
        event = "UPDATE OF " + ",".join(columns)
        condition += " AND (" + " OR ".join(f"NEW.{column} IS NOT OLD.{column}" for column in columns) + ")"
    return _trigger(f"patient_signal_stats_artifacts_{timing}",
                    f"AFTER {event} ON artifacts WHEN {condition}",
                    f"  DELETE FROM patient_signal_stats WHERE project_id IN ({project_ids});")


# Signal lifecycle writes invalidate the derived count until the evaluator rewrites it in the same transaction.
PATIENT_SIGNAL_STATS_TRIGGERS = dict((
    _signal_stats_artifact_trigger("insert"),
    _signal_stats_artifact_trigger("update"),
    _signal_stats_artifact_trigger("delete"),
))
PATIENT_SIGNAL_STATS_TRIGGER_SQL = {name: " ".join(ddl.split()) for name, ddl in PATIENT_SIGNAL_STATS_TRIGGERS.items()}


FOLLOWUP_ITEMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS followup_items(
  item_id TEXT PRIMARY KEY CHECK(length(item_id)=32),
  source_key TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL CHECK(kind IN ('mention','signal','urgent','task','rx_period','own_unreacted','loop','notify_review')),
  project_id INTEGER NOT NULL,
  message_id INTEGER,
  signal_key TEXT,
  priority INTEGER NOT NULL,
  first_seen_at REAL NOT NULL,
  last_seen_at REAL NOT NULL,
  closed_at REAL,
  opened_at REAL);
CREATE INDEX IF NOT EXISTS idx_followup_items_open
  ON followup_items(closed_at,priority,first_seen_at,item_id);
CREATE INDEX IF NOT EXISTS idx_followup_items_project
  ON followup_items(project_id,closed_at,priority);
"""


NOTIFICATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS notification_cards(
  card_id INTEGER PRIMARY KEY AUTOINCREMENT,
  card_key TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL CHECK(kind IN ('thread','signal','digest','patient_history')),
  project_id INTEGER,
  root_message_id INTEGER,
  anchor_key TEXT NOT NULL,
  profile TEXT, application_id TEXT, guild_id TEXT, channel_id TEXT,
  transport TEXT NOT NULL DEFAULT 'discord',
  team_id TEXT,
  message_id TEXT, thread_id TEXT,
  thread_state TEXT NOT NULL DEFAULT 'none'
    CHECK(thread_state IN ('none','created','failed','deleted')),
  source_generation INTEGER NOT NULL DEFAULT 1,
  source_fp TEXT,
  presentation_generation INTEGER NOT NULL DEFAULT 1,
  content_fp TEXT,
  ui_revision INTEGER NOT NULL DEFAULT 1,
  desired_render_rev INTEGER NOT NULL DEFAULT 0,
  applied_render_rev INTEGER NOT NULL DEFAULT 0,
  ui_state TEXT,
  delivery_state TEXT NOT NULL DEFAULT 'pending'
    CHECK(delivery_state IN ('pending','delivered','update_failed',
                             'delivery_unknown','message_deleted','revoked')),
  last_delivery_error TEXT,
  revoked_at REAL,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  layout INTEGER NOT NULL DEFAULT 1,
  route_id TEXT NOT NULL DEFAULT 'default');
CREATE INDEX IF NOT EXISTS idx_ncards_state
  ON notification_cards(delivery_state);
CREATE TABLE IF NOT EXISTS notification_intent_batches(
  event_id INTEGER PRIMARY KEY REFERENCES notify_outbox(event_id),
  frozen_payload TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  route_epoch INTEGER NOT NULL,
  transport TEXT NOT NULL DEFAULT 'discord',
  scope_json TEXT,
  sealed_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS notification_intent_cards(
  event_id INTEGER NOT NULL REFERENCES notify_outbox(event_id),
  card_id INTEGER NOT NULL REFERENCES notification_cards(card_id),
  coverage TEXT NOT NULL,
  required_render_rev INTEGER NOT NULL DEFAULT 0,
  delivery_id TEXT REFERENCES notification_renders(delivery_id),
  state TEXT NOT NULL DEFAULT 'pending'
    CHECK(state IN ('pending','delivered','suppressed')),
  PRIMARY KEY(event_id, card_id));
CREATE INDEX IF NOT EXISTS idx_nic_card
  ON notification_intent_cards(card_id, state);
CREATE TABLE IF NOT EXISTS notification_renders(
  delivery_id TEXT PRIMARY KEY,
  card_id INTEGER REFERENCES notification_cards(card_id),
  op TEXT NOT NULL CHECK(op IN ('create','update','revoke','notice')),
  render_rev INTEGER NOT NULL,
  manifest_id INTEGER REFERENCES notification_view_manifests(manifest_id),
  route_epoch INTEGER NOT NULL,
  profile TEXT, application_id TEXT, guild_id TEXT, channel_id TEXT,
  transport TEXT NOT NULL DEFAULT 'discord',
  team_id TEXT,
  spec_json TEXT,
  spec_published INTEGER NOT NULL DEFAULT 0,
  first_published_at REAL,
  payload_hash TEXT NOT NULL,
  correlation TEXT NOT NULL UNIQUE,
  state TEXT NOT NULL DEFAULT 'queued'
    CHECK(state IN ('queued','sending','delivered','not_sent',
                    'unknown','held','cancelled')),
  parts_state TEXT NOT NULL DEFAULT 'none',
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  route_id TEXT NOT NULL DEFAULT 'default',
  UNIQUE(card_id, render_rev));
CREATE INDEX IF NOT EXISTS idx_nrenders_card
  ON notification_renders(card_id);
CREATE TABLE IF NOT EXISTS notification_delivery_attempts(
  attempt_id TEXT PRIMARY KEY,
  delivery_id TEXT NOT NULL REFERENCES notification_renders(delivery_id),
  begin_command_id TEXT NOT NULL UNIQUE,
  state TEXT NOT NULL
    CHECK(state IN ('granted','delivered','not_sent','unknown')),
  message_id TEXT, error_code TEXT,
  worker_id TEXT,
  created_at REAL NOT NULL, finished_at REAL);
CREATE INDEX IF NOT EXISTS idx_nattempts_delivery
  ON notification_delivery_attempts(delivery_id);
-- Durable per-render delivery plan: card/thread/body_part/
-- attachment_part identities bound to the sealed spec (generation,
-- render_rev, scope, ordered hashes). A delivered card never implies
-- complete delivery — full completion requires every planned part
-- delivered. 'held' marks dependents blocked by a failed thread.
CREATE TABLE IF NOT EXISTS notification_render_parts(
  delivery_id TEXT NOT NULL,
  part_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('card','thread','body_part',
                                    'attachment_part','file_group')),
  idx INTEGER NOT NULL,
  payload_sha256 TEXT, bytes INTEGER, name TEXT, attachment_id INTEGER,
  state TEXT NOT NULL DEFAULT 'pending'
    CHECK(state IN ('pending','delivered','not_sent','unknown','held')),
  remote_id TEXT, error_code TEXT, attempt_id TEXT,
  updated_at REAL, remote_file_id TEXT, prior_remote_id TEXT,
  PRIMARY KEY(delivery_id, part_id));
CREATE TABLE IF NOT EXISTS notification_view_manifests(
  manifest_id INTEGER PRIMARY KEY AUTOINCREMENT,
  card_id INTEGER NOT NULL REFERENCES notification_cards(card_id),
  render_rev INTEGER NOT NULL,
  source_generation INTEGER NOT NULL,
  presentation_generation INTEGER NOT NULL,
  digest INTEGER NOT NULL DEFAULT 0,
  shown TEXT NOT NULL,
  invalidated INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_nmanifests_card
  ON notification_view_manifests(card_id);
CREATE TABLE IF NOT EXISTS notification_acknowledgements(
  ack_id INTEGER PRIMARY KEY AUTOINCREMENT,
  card_id INTEGER NOT NULL REFERENCES notification_cards(card_id),
  manifest_id INTEGER NOT NULL REFERENCES notification_view_manifests(manifest_id),
  actor TEXT NOT NULL,
  command_id TEXT NOT NULL UNIQUE,
  receipt_ref TEXT,
  created_at REAL NOT NULL,
  withdrawn_at REAL);
CREATE TABLE IF NOT EXISTS notification_triage(
  card_id INTEGER PRIMARY KEY REFERENCES notification_cards(card_id),
  owner TEXT, defer_until REAL,
  state TEXT NOT NULL DEFAULT 'open'
    CHECK(state IN ('open','assigned','deferred')),
  revision INTEGER NOT NULL DEFAULT 0,
  last_actor TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS patient_day_marks(
  project_id INTEGER NOT NULL,
  day TEXT NOT NULL,
  kind TEXT NOT NULL,
  count INTEGER NOT NULL,
  source_refs TEXT NOT NULL,
  updated_at REAL NOT NULL,
  PRIMARY KEY(project_id,day,kind));
CREATE INDEX IF NOT EXISTS idx_patient_day_marks_day ON patient_day_marks(day,project_id);
CREATE TABLE IF NOT EXISTS patient_day_marks_state(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS daily_closings(
  closing_id INTEGER PRIMARY KEY AUTOINCREMENT,
  close_date TEXT NOT NULL,
  version INTEGER NOT NULL,
  actor TEXT NOT NULL,
  command_id TEXT NOT NULL UNIQUE,
  input_hash TEXT NOT NULL,
  counts_json TEXT NOT NULL,
  unconfirmed_json TEXT NOT NULL,
  uncounted_json TEXT NOT NULL,
  at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_daily_closings_date ON daily_closings(close_date,version);
CREATE TABLE IF NOT EXISTS round_confirmations(
  confirmation_id INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id INTEGER NOT NULL,
  project_id INTEGER NOT NULL,
  actor TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('confirmed','assigned','deferred_to_summary','external_done')),
  command_id TEXT NOT NULL UNIQUE,
  receipt_ref TEXT,
  at REAL NOT NULL,
  withdrawn_at REAL);
CREATE INDEX IF NOT EXISTS idx_round_confirmations_message
  ON round_confirmations(message_id,at);
CREATE TABLE IF NOT EXISTS notification_action_tokens(
  token TEXT PRIMARY KEY,
  card_id INTEGER NOT NULL REFERENCES notification_cards(card_id),
  action TEXT NOT NULL,
  params TEXT,
  need_source_gen INTEGER, need_manifest_id INTEGER,
  need_ui_rev INTEGER, need_request_rev INTEGER,
  expires_at REAL NOT NULL, created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_ntokens_card
  ON notification_action_tokens(card_id);
CREATE INDEX IF NOT EXISTS idx_ntokens_expires
  ON notification_action_tokens(expires_at);
CREATE TABLE IF NOT EXISTS patient_notify_levels(
  change_id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id INTEGER NOT NULL,
  level TEXT NOT NULL CHECK(level IN ('all','reduced','digest_only')),
  actor TEXT NOT NULL,
  reason TEXT NOT NULL,
  changed_at REAL NOT NULL,
  review_after REAL);
CREATE INDEX IF NOT EXISTS idx_patient_notify_levels_current
  ON patient_notify_levels(project_id, change_id);
CREATE TABLE IF NOT EXISTS notification_meta(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  notify_dirty INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS notify_recovery_state(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  last_run_at REAL);
-- Post-restore holds: a DB rewind can erase attempt/render rows that
-- the delivery journal proves had external effects. Each row pins one
-- held scope until an operator (ops.card_resolve) or a factual receipt
-- releases it — a held card never re-issues a render.
CREATE TABLE IF NOT EXISTS notification_restore_holds(
  hold_id INTEGER PRIMARY KEY AUTOINCREMENT,
  card_id INTEGER REFERENCES notification_cards(card_id),
  delivery_id TEXT,
  attempt_id TEXT,
  events_json TEXT,
  reason TEXT NOT NULL,
  scope_json TEXT,
  held_at REAL NOT NULL,
  released_at REAL,
  release_command_id TEXT);
CREATE INDEX IF NOT EXISTS idx_nholds_active
  ON notification_restore_holds(card_id, released_at);
-- ⏰ one reminder per task, stage and due date — the durable once-only
-- marker (a changed due date re-arms). event_id NULL = recorded without
-- sending (first-activation baseline), and request_id 0 / 'baseline' marks
-- that the baseline ran.
CREATE TABLE IF NOT EXISTS notification_task_reminders(
  request_id INTEGER NOT NULL,
  stage TEXT NOT NULL CHECK(stage IN ('due','overdue','baseline')),
  due_date TEXT NOT NULL,
  event_id INTEGER,
  created_at REAL NOT NULL,
  PRIMARY KEY(request_id, stage, due_date));
"""

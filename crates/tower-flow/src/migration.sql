PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
BEGIN IMMEDIATE;

CREATE TABLE workflows (
  id TEXT NOT NULL,
  revision INTEGER NOT NULL CHECK (revision >= 1),
  definition_json TEXT NOT NULL CHECK (json_valid(definition_json)),
  definition_sha256 TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE,
  request_sha256 TEXT NOT NULL,
  created_at_ms INTEGER NOT NULL,
  PRIMARY KEY (id, revision)
);

CREATE TABLE workflow_runs (
  id TEXT PRIMARY KEY NOT NULL,
  workflow_id TEXT NOT NULL,
  workflow_revision INTEGER NOT NULL,
  trigger_id TEXT NOT NULL,
  trigger_json TEXT NOT NULL CHECK (json_valid(trigger_json)),
  idempotency_key TEXT NOT NULL,
  request_sha256 TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN
    ('QUEUED','RUNNING','SUCCEEDED','FAILED','NEEDS_REVIEW')),
  replay_of_run_id TEXT REFERENCES workflow_runs(id),
  replay_from_node_id TEXT,
  created_at_ms INTEGER NOT NULL,
  started_at_ms INTEGER,
  finished_at_ms INTEGER,
  CHECK ((replay_of_run_id IS NULL) = (replay_from_node_id IS NULL)),
  UNIQUE (workflow_id, idempotency_key),
  FOREIGN KEY (workflow_id, workflow_revision) REFERENCES workflows(id, revision)
);
CREATE INDEX runs_by_state ON workflow_runs(state, created_at_ms, id);
CREATE INDEX runs_by_flow ON workflow_runs(workflow_id, created_at_ms DESC, id DESC);

CREATE TABLE step_executions (
  run_id TEXT NOT NULL REFERENCES workflow_runs(id),
  node_id TEXT NOT NULL,
  attempt INTEGER NOT NULL CHECK (attempt >= 0),
  state TEXT NOT NULL CHECK (state IN
    ('PENDING','READY','RUNNING','WAITING','RETRY_WAIT','SUCCEEDED',
     'FAILED','SKIPPED','INTERRUPTED','NEEDS_REVIEW')),
  retries_used INTEGER NOT NULL DEFAULT 0 CHECK (retries_used >= 0),
  max_retries INTEGER NOT NULL CHECK (max_retries BETWEEN 0 AND 5),
  idempotency_key TEXT NOT NULL,
  effect TEXT NOT NULL CHECK (effect IN ('PURE','DEDUPLICATED','UNSAFE')),
  claim_token TEXT,
  ready_at_ms INTEGER,
  started_at_ms INTEGER,
  finished_at_ms INTEGER,
  input_json TEXT CHECK (input_json IS NULL OR json_valid(input_json)),
  output_json TEXT CHECK (output_json IS NULL OR json_valid(output_json)),
  error_json TEXT CHECK (error_json IS NULL OR json_valid(error_json)),
  logs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(logs_json)),
  reused_from_run_id TEXT REFERENCES workflow_runs(id),
  PRIMARY KEY (run_id, node_id, attempt),
  CHECK (retries_used <= max_retries)
);
CREATE UNIQUE INDEX steps_one_active ON step_executions(run_id, node_id)
  WHERE state IN ('PENDING','READY','RUNNING','WAITING','RETRY_WAIT');
CREATE INDEX steps_due ON step_executions(state, ready_at_ms, run_id, node_id);
CREATE INDEX steps_effect_key ON step_executions(idempotency_key);

CREATE TABLE floor_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK (kind IN ('BUS','RUN','STEP','CRON_TICK','FS_SCAN')),
  source_floor_id TEXT NOT NULL,
  target_floor_id TEXT,
  topic TEXT NOT NULL,
  schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
  run_id TEXT REFERENCES workflow_runs(id),
  node_id TEXT,
  attempt INTEGER,
  idempotency_key TEXT NOT NULL,
  request_sha256 TEXT NOT NULL,
  payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
  created_at_ms INTEGER NOT NULL,
  delivered_at_ms INTEGER,
  UNIQUE (kind, source_floor_id, idempotency_key),
  FOREIGN KEY (run_id, node_id, attempt) REFERENCES step_executions(run_id, node_id, attempt),
  CHECK (kind <> 'RUN' OR run_id IS NOT NULL),
  CHECK (kind <> 'STEP' OR (run_id IS NOT NULL AND node_id IS NOT NULL AND attempt IS NOT NULL))
);
CREATE INDEX events_run_stream ON floor_events(run_id, seq);
CREATE INDEX events_bus_delivery ON floor_events(seq)
  WHERE kind = 'BUS' AND delivered_at_ms IS NULL;
CREATE INDEX events_bus_rail ON floor_events(target_floor_id, seq) WHERE kind = 'BUS';
CREATE INDEX events_trigger_cursor ON floor_events(kind, topic, seq DESC);
PRAGMA user_version = 1;
COMMIT;

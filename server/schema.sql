PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, email_or_identifier TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'member',
  status TEXT NOT NULL DEFAULT 'waitlisted', password_must_change INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, last_login_at TEXT
);
CREATE TABLE IF NOT EXISTS client_instances (
  id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
  worker_ref TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL,
  codex_model TEXT,
  scheduling_timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata'
);
CREATE TABLE IF NOT EXISTS client_memberships (
  user_id TEXT NOT NULL, client_instance_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'member',
  status TEXT NOT NULL DEFAULT 'approved', granted_by TEXT, created_at TEXT NOT NULL,
  PRIMARY KEY (user_id, client_instance_id), FOREIGN KEY(user_id) REFERENCES users(id),
  FOREIGN KEY(client_instance_id) REFERENCES client_instances(id)
);
CREATE TABLE IF NOT EXISTS invites (
  id TEXT PRIMARY KEY, client_instance_id TEXT NOT NULL, code_hash TEXT NOT NULL,
  created_by TEXT NOT NULL, expires_at TEXT NOT NULL, used_by TEXT, used_at TEXT,
  max_uses INTEGER NOT NULL DEFAULT 10, use_count INTEGER NOT NULL DEFAULT 0,
  FOREIGN KEY(client_instance_id) REFERENCES client_instances(id)
);
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, csrf_token TEXT NOT NULL,
  expires_at TEXT NOT NULL, created_at TEXT NOT NULL, revoked_at TEXT,
  FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS client_creative_configs (
  client_instance_id TEXT PRIMARY KEY, provider TEXT NOT NULL DEFAULT 'gemini',
  api_key_ref TEXT NOT NULL, image_model TEXT NOT NULL DEFAULT '', -- legacy; model selection is in the versioned catalog
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  FOREIGN KEY(client_instance_id) REFERENCES client_instances(id)
);
CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, client_instance_id TEXT NOT NULL, resource_id TEXT,
  agent_backend TEXT NOT NULL DEFAULT 'codex', agent_session_id TEXT, workspace_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT 'New conversation', created_at TEXT NOT NULL, last_activity_at TEXT NOT NULL,
  thread_input_tokens_estimate INTEGER NOT NULL DEFAULT 0,
  fresh_start_pending INTEGER NOT NULL DEFAULT 0,
  FOREIGN KEY(user_id) REFERENCES users(id), FOREIGN KEY(client_instance_id) REFERENCES client_instances(id)
);
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'completed', created_at TEXT NOT NULL,
  FOREIGN KEY(conversation_id) REFERENCES conversations(id)
);
CREATE TABLE IF NOT EXISTS client_assets (
  id TEXT PRIMARY KEY, client_instance_id TEXT NOT NULL, uploader_user_id TEXT NOT NULL,
  original_name TEXT NOT NULL, media_type TEXT NOT NULL, size_bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL, storage_relpath TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
  FOREIGN KEY(client_instance_id) REFERENCES client_instances(id),
  FOREIGN KEY(uploader_user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS message_attachments (
  message_id TEXT NOT NULL, asset_id TEXT NOT NULL, position INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(message_id, asset_id), FOREIGN KEY(message_id) REFERENCES messages(id),
  FOREIGN KEY(asset_id) REFERENCES client_assets(id)
);
CREATE INDEX IF NOT EXISTS idx_message_attachments ON message_attachments(message_id, position);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, message_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued', error TEXT, started_at TEXT, completed_at TEXT, created_at TEXT NOT NULL,
  input_tokens_estimate INTEGER, cached_input_tokens_estimate INTEGER, output_tokens_estimate INTEGER,
  FOREIGN KEY(conversation_id) REFERENCES conversations(id), FOREIGN KEY(message_id) REFERENCES messages(id)
);
CREATE TABLE IF NOT EXISTS job_events (
  job_id TEXT NOT NULL, event_id INTEGER NOT NULL, event_type TEXT NOT NULL, payload TEXT NOT NULL,
  created_at TEXT NOT NULL, PRIMARY KEY(job_id, event_id), FOREIGN KEY(job_id) REFERENCES jobs(id)
);
CREATE INDEX IF NOT EXISTS idx_job_events ON job_events(job_id, event_id);
CREATE TABLE IF NOT EXISTS runtime_settings (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  thread_handoff_input_tokens INTEGER NOT NULL,
  updated_at TEXT NOT NULL
);

-- The Scheduler plugin's jobs: a prompt its owner runs on chosen weekdays at a local time.
CREATE TABLE IF NOT EXISTS scheduled_tasks (
  id TEXT PRIMARY KEY,
  client_instance_id TEXT NOT NULL,
  owner_user_id TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL,
  prompt TEXT NOT NULL,
  days TEXT NOT NULL,              -- weekdays, Monday 0, comma separated: "0,4"
  local_time TEXT NOT NULL,
  timezone TEXT NOT NULL,
  recurring INTEGER NOT NULL DEFAULT 1,   -- 0: runs once, then is done
  status TEXT NOT NULL DEFAULT 'active',   -- active | running | paused | done | needs_attention | deleted
  next_run_at TEXT,
  last_run_at TEXT,
  delete_confirmation_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY(client_instance_id) REFERENCES client_instances(id),
  FOREIGN KEY(owner_user_id) REFERENCES users(id),
  FOREIGN KEY(conversation_id) REFERENCES conversations(id)
);
CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_next ON scheduled_tasks(status,next_run_at);
CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_client ON scheduled_tasks(client_instance_id,updated_at);

CREATE TABLE IF NOT EXISTS scheduled_runs (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  job_id TEXT,
  request_job_id TEXT,
  trigger_type TEXT NOT NULL,
  scheduled_for TEXT NOT NULL,
  claimed_at TEXT NOT NULL,
  started_at TEXT,
  completed_at TEXT,
  status TEXT NOT NULL,
  summary TEXT,
  recommendation_count INTEGER,
  message_id TEXT,
  artifact_path TEXT,
  failure_category TEXT,
  return_status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  UNIQUE(task_id,scheduled_for),
  FOREIGN KEY(task_id) REFERENCES scheduled_tasks(id),
  FOREIGN KEY(job_id) REFERENCES jobs(id),
  FOREIGN KEY(message_id) REFERENCES messages(id)
);
CREATE INDEX IF NOT EXISTS idx_scheduled_runs_task ON scheduled_runs(task_id,created_at DESC);

CREATE TABLE IF NOT EXISTS resource (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, provider TEXT, quota_group TEXT,
 details TEXT NOT NULL, checked INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS task (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 10,
 state TEXT NOT NULL DEFAULT 'queued', due INTEGER NOT NULL, updated INTEGER NOT NULL,
 worker TEXT, lease TEXT, expires INTEGER, attempts INTEGER NOT NULL DEFAULT 0,
 progress INTEGER NOT NULL DEFAULT 0, result TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_queue ON task(state,due,priority);
CREATE TABLE IF NOT EXISTS event (
 id INTEGER PRIMARY KEY, task_id TEXT, action TEXT NOT NULL, at INTEGER NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS request_usage (
 id TEXT PRIMARY KEY, task_id TEXT, credential TEXT NOT NULL, quota_group TEXT NOT NULL,
 model TEXT NOT NULL, quota_day TEXT NOT NULL, at INTEGER NOT NULL, settled INTEGER,
 status TEXT NOT NULL DEFAULT 'reserved', input_tokens INTEGER, output_tokens INTEGER, elapsed_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_usage_limit ON request_usage(quota_group,model,quota_day,at);
CREATE INDEX IF NOT EXISTS idx_usage_task ON request_usage(task_id,status);
CREATE INDEX IF NOT EXISTS idx_usage_at ON request_usage(at);
CREATE INDEX IF NOT EXISTS idx_usage_model_credential ON request_usage(model,credential,at);

CREATE TABLE IF NOT EXISTS quota_hold (
 scope TEXT NOT NULL, model TEXT NOT NULL, until INTEGER NOT NULL,
 PRIMARY KEY(scope,model)
);
CREATE TABLE IF NOT EXISTS credential_hold (
 credential TEXT NOT NULL, model TEXT NOT NULL, until INTEGER NOT NULL,
 PRIMARY KEY(credential,model)
);

CREATE TABLE IF NOT EXISTS control (name TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT OR IGNORE INTO control VALUES('paused','0');
CREATE TABLE IF NOT EXISTS dependency (
 task_id TEXT NOT NULL REFERENCES task(id), prerequisite TEXT NOT NULL REFERENCES task(id),
 PRIMARY KEY(task_id,prerequisite)
);

CREATE TABLE IF NOT EXISTS project_task (
 project TEXT NOT NULL REFERENCES task(id),task_id TEXT NOT NULL REFERENCES task(id),
 PRIMARY KEY(project,task_id)
);
CREATE INDEX IF NOT EXISTS idx_project_task_owner ON project_task(task_id,project);

CREATE TABLE IF NOT EXISTS project_task_label (
 project TEXT NOT NULL,task_id TEXT NOT NULL,label TEXT NOT NULL,
 PRIMARY KEY(project,task_id),
 FOREIGN KEY (project,task_id) REFERENCES project_task(project,task_id)
);

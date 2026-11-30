"""Transactional local control plane. Store credential references, never key material."""
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS resources (
 id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
 reference TEXT NOT NULL, settings TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
 status TEXT NOT NULL DEFAULT 'registered', observed TEXT, checked_at REAL
);
CREATE TABLE IF NOT EXISTS tasks (
 id TEXT PRIMARY KEY, work_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
 priority INTEGER NOT NULL, payload TEXT NOT NULL, resource_id TEXT REFERENCES resources(id),
 state TEXT NOT NULL DEFAULT 'queued', available_at REAL NOT NULL,
 worker TEXT, lease TEXT, expires_at REAL, attempts INTEGER NOT NULL DEFAULT 0,
 output TEXT, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS dependencies (
 task_id TEXT REFERENCES tasks(id), prerequisite TEXT REFERENCES tasks(id),
 PRIMARY KEY(task_id, prerequisite)
);
CREATE TABLE IF NOT EXISTS workers (
 id TEXT PRIMARY KEY, roles TEXT NOT NULL, heartbeat REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, time REAL NOT NULL, action TEXT NOT NULL,
 task_id TEXT REFERENCES tasks(id), detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS imported_checkpoints (
 id TEXT PRIMARY KEY, captured_at REAL NOT NULL, books TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS runnable_tasks ON tasks(state, priority, available_at);
"""

class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def transaction(self, immediate=False):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if immediate:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def event(db, action, detail, task=None):
        db.execute("INSERT INTO events(time,action,task_id,detail) VALUES(?,?,?,?)",
                   (time.time(), action, task, json.dumps(detail)))

    def add_resource(self, name, kind, reference, settings):
        if kind not in {"drive", "colab", "api"} or not name.strip():
            raise ValueError("Enter a name and select a resource type.")
        path = Path(reference)
        if not path.is_absolute() or not path.is_file():
            raise ValueError("Select an existing credential file by its full path.")
        if kind == "drive" and not settings.get("remote", "").strip().endswith(":"):
            raise ValueError("Enter the rclone remote name followed by a colon, such as gdrive:.")
        if kind == "api" and not all(settings.get(k, "").strip() for k in ("provider", "quota_group")):
            raise ValueError("Enter a provider and its quota group.")
        ident = uuid.uuid4().hex
        with self.transaction(True) as db:
            db.execute("INSERT INTO resources(id,name,kind,reference,settings) VALUES(?,?,?,?,?)",
                       (ident, name.strip(), kind, str(path), json.dumps(settings)))
            self.event(db, "resource_registered", {"id": ident, "kind": kind})
        return ident

    def enqueue(self, key, kind, payload, *, resource=None, priority=2, depends=()):
        now = time.time()
        with self.transaction(True) as db:
            existing = db.execute("SELECT id FROM tasks WHERE work_key=?", (key,)).fetchone()
            if existing:
                return existing["id"]
            ident = uuid.uuid4().hex
            db.execute("""INSERT INTO tasks(id,work_key,kind,priority,payload,resource_id,available_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?)""",
                       (ident, key, kind, priority, json.dumps(payload), resource, now, now))
            db.executemany("INSERT INTO dependencies VALUES(?,?)", ((ident, d) for d in depends))
            self.event(db, "queued", {"kind": kind}, ident)
            return ident

    def claim(self, worker, roles, ttl=120):
        now = time.time()
        with self.transaction(True) as db:
            db.execute("""INSERT INTO workers VALUES(?,?,?) ON CONFLICT(id)
                       DO UPDATE SET roles=excluded.roles, heartbeat=excluded.heartbeat""",
                       (worker, json.dumps(roles), now))
            for expired in db.execute("SELECT id,attempts FROM tasks WHERE state='running' AND expires_at<=?", (now,)).fetchall():
                state = "failed" if expired["attempts"] >= 3 else "queued"
                db.execute("UPDATE tasks SET state=?, lease=NULL, worker=NULL, updated_at=? WHERE id=?",
                           (state, now, expired["id"]))
                self.event(db, "lease_expired", {"new_state": state}, expired["id"])
            if not roles:
                return None
            marks = ",".join("?" for _ in roles)
            row = db.execute(f"""SELECT t.* FROM tasks t
             LEFT JOIN resources r ON r.id=t.resource_id
             WHERE t.state='queued' AND t.available_at<=? AND t.kind IN ({marks})
               AND (t.resource_id IS NULL OR r.enabled=1)
               AND NOT EXISTS(SELECT 1 FROM dependencies d JOIN tasks p ON p.id=d.prerequisite
                              WHERE d.task_id=t.id AND p.state!='done')
               AND NOT EXISTS(SELECT 1 FROM tasks a WHERE a.state='running' AND a.resource_id=t.resource_id)
             ORDER BY t.priority,t.available_at,t.id LIMIT 1""", (now, *roles)).fetchone()
            if row is None:
                return None
            token = uuid.uuid4().hex
            db.execute("""UPDATE tasks SET state='running',worker=?,lease=?,expires_at=?,
                        attempts=attempts+1,updated_at=? WHERE id=?""",
                       (worker, token, now+ttl, now, row["id"]))
            self.event(db, "claimed", {"worker": worker}, row["id"])
            return {**dict(row), "lease": token, "attempts": row["attempts"]+1}

    def renew(self, task, ttl=120):
        now = time.time()
        with self.transaction(True) as db:
            changed = db.execute("""UPDATE tasks SET expires_at=?,updated_at=?
                WHERE id=? AND lease=? AND state='running' AND expires_at>?""",
                (now+ttl, now, task["id"], task["lease"], now)).rowcount
            if changed:
                db.execute("UPDATE workers SET heartbeat=? WHERE id=(SELECT worker FROM tasks WHERE id=?)",
                           (now, task["id"]))
            return bool(changed)

    def prerequisite_outputs(self, task):
        with self.transaction() as db:
            rows = db.execute("""SELECT p.id,p.output FROM dependencies d
                              JOIN tasks p ON p.id=d.prerequisite
                              WHERE d.task_id=? AND p.state='done'""", (task["id"],))
            return {row["id"]: json.loads(row["output"]) for row in rows}

    def finish(self, task, output, success):
        now = time.time()
        with self.transaction(True) as db:
            row = db.execute("""UPDATE tasks SET state=?,output=?,updated_at=?,lease=NULL
                 WHERE id=? AND lease=? AND state='running' AND expires_at>? RETURNING resource_id""",
                 ("done" if success else "failed", json.dumps(output), now,
                  task["id"], task["lease"], now)).fetchone()
            if row is None:
                return False
            if row["resource_id"]:
                db.execute("UPDATE resources SET status=?,observed=?,checked_at=? WHERE id=?",
                           ("reachable" if success else "needs_review", json.dumps(output),
                            now, row["resource_id"]))
            self.event(db, "completed" if success else "failed", output, task["id"])
            return True

    def resource(self, ident):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM resources WHERE id=?", (ident,)).fetchone()
            return dict(row) if row else None

    def snapshot(self):
        with self.transaction() as db:
            def rows(query):
                return [dict(row) for row in db.execute(query)]
            record = db.execute("SELECT captured_at,books FROM imported_checkpoints ORDER BY captured_at DESC LIMIT 1").fetchone()
            tasks = rows("""SELECT t.id,t.kind,t.state,t.worker,t.attempts,t.updated_at,t.output,t.lease,
                                 r.name AS resource,t.priority,(SELECT count(*) FROM dependencies d
                                 JOIN tasks p ON p.id=d.prerequisite WHERE d.task_id=t.id AND p.state!='done')
                                 AS blocked_by FROM tasks t LEFT JOIN resources r ON r.id=t.resource_id
                                 ORDER BY t.updated_at DESC LIMIT 100""")
            for task in tasks:
                lease = task.pop("lease")
                if task["state"] != "running" or task["kind"] != "render_unit" or not lease:
                    continue
                path = self.path.parent / "artifacts" / task["id"] / lease / "render-progress.json"
                try:
                    progress = json.loads(path.read_text(encoding="utf-8"))
                    task["progress"] = {k:progress[k] for k in ("frame","total_frames","percent") if k in progress}
                except (OSError,ValueError):
                    pass
            return {
                "legacy_checkpoint": {"captured_at":record["captured_at"],"books":json.loads(record["books"])} if record else None,
                "resources": rows("SELECT id,name,kind,status,observed,checked_at,enabled FROM resources ORDER BY name"),
                "tasks": tasks,
                "workers": rows("SELECT * FROM workers ORDER BY heartbeat DESC"),
                "events": rows("SELECT * FROM events ORDER BY id DESC LIMIT 100"),
            }

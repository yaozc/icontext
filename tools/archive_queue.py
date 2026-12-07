"""SQLite 运行状态。宿主会话文件从这里保持只读。"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from knowledge_writer import KnowledgeError, checkout_identity, digest, directory, json_bytes, read_file, write_at


AGENTS = ("codex-cli", "claude-cli", "antigravity-cli")
MAX_ATTEMPTS = 4
TRIGGERS = ("explicit_archive", "session_end", "context_compaction", "manual_handoff",
            "manual_archive", "historical_import", "unknown")
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    session_id TEXT NOT NULL,
    checkout_id TEXT NOT NULL,
    project_root TEXT NOT NULL,
    project_id TEXT,
    locator TEXT NOT NULL,
    trigger TEXT NOT NULL,
    trigger_reason TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    archive_status TEXT NOT NULL DEFAULT 'pending',
    task_state TEXT NOT NULL DEFAULT 'uncertain',
    cleanup_eligibility TEXT NOT NULL DEFAULT 'unknown',
    content_fingerprint TEXT,
    processed_checkpoint INTEGER NOT NULL DEFAULT 0,
    output_refs TEXT NOT NULL DEFAULT '[]',
    runner_agent TEXT,
    last_error TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(agent, session_id, checkout_id)
);
CREATE INDEX IF NOT EXISTS jobs_due ON jobs (archive_status, next_attempt_at);
CREATE TABLE IF NOT EXISTS candidates (
    job_id TEXT PRIMARY KEY,
    source_sha TEXT NOT NULL,
    payload TEXT NOT NULL,
    runner_agent TEXT
);
"""


def state_root(path=None):
    if path is None:
        path = os.environ.get("ICONTEXT_STATE_DIR")
    if not path:
        path = Path(os.environ.get("XDG_STATE_HOME") or "~/.local/state") / "icontext"
    return Path(path).expanduser().resolve()


def config(root):
    content = read_file(root, "config.json")
    value = json.loads(content) if content else {"schema_version": 1, "projects": {}, "runners": {}}
    if not isinstance(value, dict) or value.get("schema_version") != 1 or not isinstance(value.get("projects"), dict):
        raise KnowledgeError("运行配置格式无效")
    for project, options in value["projects"].items():
        if not Path(project).is_absolute() or not isinstance(options, dict):
            raise KnowledgeError("工程授权配置无效")
        for key in ("agents", "fallback_runners"):
            agents = options.get(key, [])
            if not isinstance(agents, list) or any(agent not in AGENTS for agent in agents):
                raise KnowledgeError("宿主配置无效")
        for key in ("allow_model", "archive_on_compaction"):
            if key in options and not isinstance(options[key], bool):
                raise KnowledgeError("授权值须为布尔值")
    return value


def update_config(root, change):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with directory(root, []) as fd:
        import fcntl
        lock = os.open(".config.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                       0o600, dir_fd=fd)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = read_file(root, "config.json")
            updated = config(root)
            change(updated)
            write_at(fd, "config.json", json_bytes(updated), digest(current) if current is not None else None)
        finally:
            os.close(lock)
    return updated


def project_stamp(project):
    info = project.stat()
    return {"device": info.st_dev, "inode": info.st_ino}


def authorized_project(settings, cwd, agent):
    path = Path(cwd)
    if not path.is_absolute():
        return None
    path = path.resolve()
    for name in sorted(settings["projects"], key=len, reverse=True):
        project = Path(name)
        options = settings["projects"][name]
        if path == project or project in path.parents:
            try:
                authorized = (agent in options.get("agents", AGENTS)
                              and options.get("checkout") == project_stamp(project))
            except OSError:
                authorized = False
            return project if authorized else None
    return None


class Queue:
    def __init__(self, root, *, create=True, timeout=0.6):
        self.path = root / "archive_queue.sqlite"
        if create:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        elif not self.path.is_file():
            raise FileNotFoundError(self.path)
        self.timeout = timeout
        if create:
            with self.connect() as connection:
                connection.executescript(SCHEMA)

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=self.timeout)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def enqueue(self, agent, session_id, project, locator, trigger, reason, *, delay=2):
        if agent not in AGENTS or reason not in TRIGGERS or not session_id or not locator:
            raise KnowledgeError("归档事件字段无效")
        now = time.time()
        checkout = checkout_identity(project)
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO jobs
                   (job_id, agent, session_id, checkout_id, project_root, locator, trigger, trigger_reason,
                    next_attempt_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(agent, session_id, checkout_id) DO UPDATE SET
                     locator=excluded.locator, trigger=excluded.trigger, trigger_reason=excluded.trigger_reason,
                     revision=jobs.revision+1, cleanup_eligibility='unknown',
                     archive_status=CASE WHEN jobs.archive_status='processing' THEN 'processing' ELSE 'pending' END,
                     attempt_count=CASE WHEN jobs.archive_status IN ('processing','pending')
                                        THEN jobs.attempt_count ELSE 0 END,
                     next_attempt_at=CASE WHEN jobs.archive_status='pending'
                                           AND jobs.last_error='runner_rate_limited'
                                          THEN MAX(jobs.next_attempt_at,excluded.next_attempt_at)
                                          ELSE excluded.next_attempt_at END,
                     updated_at=excluded.updated_at""",
                (uuid.uuid4().hex, agent, session_id, checkout, str(project), str(locator),
                 trigger, reason, now + delay, now, now),
            )
            row = connection.execute(
                "SELECT job_id FROM jobs WHERE agent=? AND session_id=? AND checkout_id=?",
                (agent, session_id, checkout),
            ).fetchone()
        return row["job_id"]

    def recover(self):
        with self.connect() as connection:
            return connection.execute(
                """UPDATE jobs SET archive_status=CASE WHEN attempt_count>=? THEN 'failed' ELSE 'pending' END,
                   next_attempt_at=?, updated_at=?,
                   last_error='worker_interrupted' WHERE archive_status='processing'""",
                (MAX_ATTEMPTS, time.time(), time.time()),
            ).rowcount

    def claim(self):
        now = time.time()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT * FROM jobs WHERE archive_status='pending' AND next_attempt_at<=?
                   ORDER BY next_attempt_at, created_at LIMIT 1""", (now,)
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                "UPDATE jobs SET archive_status='processing', attempt_count=attempt_count+1, updated_at=? WHERE job_id=?",
                (now, row["job_id"]),
            )
        return {**dict(row), "archive_status": "processing", "attempt_count": row["attempt_count"] + 1}

    def finish(self, job, status, *, checkpoint=None, fingerprint=None, outputs=None,
               project_id=None, task_state=None, runner_agent=None, error=None, retry_after=0):
        now = time.time()
        with self.connect() as connection:
            connection.execute(
                """UPDATE jobs SET
                     archive_status=CASE WHEN revision!=? THEN 'pending' ELSE ? END,
                     next_attempt_at=CASE WHEN revision!=? THEN next_attempt_at ELSE ? END,
                     attempt_count=CASE WHEN revision!=? OR ? IS NOT NULL THEN 0 ELSE attempt_count END,
                     processed_checkpoint=COALESCE(?,processed_checkpoint),
                     content_fingerprint=COALESCE(?,content_fingerprint), output_refs=COALESCE(?,output_refs),
                     project_id=COALESCE(?,project_id), task_state=COALESCE(?,task_state),
                     runner_agent=COALESCE(?,runner_agent),
                     last_error=?, updated_at=?, cleanup_eligibility='unknown'
                   WHERE job_id=? AND archive_status='processing'""",
                (job["revision"], status, job["revision"], now + retry_after, job["revision"], checkpoint,
                 checkpoint, fingerprint, json.dumps(outputs, ensure_ascii=False) if outputs is not None else None,
                 project_id, task_state, runner_agent, error, now, job["job_id"]),
            )
            if checkpoint is not None or status in ("skipped", "failed", "partial"):
                connection.execute("DELETE FROM candidates WHERE job_id=?", (job["job_id"],))

    def candidate(self, job_id, fingerprint):
        with self.connect() as connection:
            row = connection.execute(
                "SELECT payload, runner_agent FROM candidates WHERE job_id=? AND source_sha=?", (job_id, fingerprint)
            ).fetchone()
        return (json.loads(row["payload"]), row["runner_agent"]) if row else (None, None)

    def stage_candidate(self, job_id, fingerprint, candidate, runner_agent=None):
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO candidates(job_id, source_sha, payload, runner_agent) VALUES (?,?,?,?)
                   ON CONFLICT(job_id) DO UPDATE SET source_sha=excluded.source_sha,
                   payload=excluded.payload,runner_agent=excluded.runner_agent""",
                (job_id, fingerprint, json.dumps(candidate, ensure_ascii=False), runner_agent),
            )

    def list(self, job_id=None, *, project=None, limit=100):
        clauses, params = [], []
        for key, value in (("job_id", job_id), ("project_root", project)):
            if value is not None:
                clauses.append(key + "=?")
                params.append(str(value))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM jobs" + where + " ORDER BY updated_at DESC LIMIT ?", (*params, limit),
            ).fetchall()
        return [{**dict(row), "output_refs": json.loads(row["output_refs"])} for row in rows]

    def eligibility(self, job, value):
        with self.connect() as connection:
            return connection.execute(
                """UPDATE jobs SET cleanup_eligibility=? WHERE job_id=?
                   AND revision=? AND updated_at=? AND archive_status IN ('completed','skipped')""",
                (value, job["job_id"], job["revision"], job["updated_at"]),
            ).rowcount == 1

    def retry(self, job_id):
        with self.connect() as connection:
            changed = connection.execute(
                """UPDATE jobs SET archive_status='pending', attempt_count=0, next_attempt_at=?,
                   cleanup_eligibility='unknown', updated_at=?
                   WHERE job_id=? AND archive_status IN ('failed','partial')""",
                (time.time(), time.time(), job_id),
            ).rowcount == 1
            if changed:
                connection.execute("DELETE FROM candidates WHERE job_id=?", (job_id,))
            return changed

    def record_manual(self, agent, session_id, project, locator, verified, refs, project_id, status, task_state):
        stamp = time.time()
        checkout = checkout_identity(project)
        error = "uncovered_source_blocks" if verified["omitted"] else None
        with self.connect() as connection:
            count = connection.execute(
                """INSERT INTO jobs
                   (job_id,agent,session_id,checkout_id,project_root,project_id,locator,trigger,trigger_reason,
                    archive_status,task_state,content_fingerprint,processed_checkpoint,output_refs,last_error,
                    next_attempt_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,'manual_archive','manual_archive',?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(agent,session_id,checkout_id) DO UPDATE SET
                     locator=excluded.locator, archive_status=excluded.archive_status,
                     task_state=excluded.task_state, content_fingerprint=excluded.content_fingerprint,
                     processed_checkpoint=excluded.processed_checkpoint, output_refs=excluded.output_refs,
                     last_error=excluded.last_error, trigger='manual_archive', trigger_reason='manual_archive',
                     revision=jobs.revision+1, cleanup_eligibility='unknown', updated_at=excluded.updated_at
                   WHERE jobs.archive_status!='processing'
                     AND jobs.processed_checkpoint<=excluded.processed_checkpoint
                     AND (jobs.project_id IS NULL OR jobs.project_id=excluded.project_id)""",
                (uuid.uuid4().hex, agent, session_id, checkout, str(project), project_id, str(locator), status,
                 task_state, verified["fingerprint"], verified["length"], json.dumps(refs, ensure_ascii=False),
                 error, stamp, stamp, stamp),
            ).rowcount
        return bool(count)

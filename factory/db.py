"""SQLite persistence for the factory core (M2 + M3 graph/lease extensions)."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id          TEXT PRIMARY KEY,
    task_type        TEXT NOT NULL,
    payload          TEXT NOT NULL,
    priority         TEXT NOT NULL,
    status           TEXT NOT NULL,
    attempts         INTEGER NOT NULL DEFAULT 0,
    max_attempts     INTEGER NOT NULL DEFAULT 3,
    correlation_id   TEXT NOT NULL,
    idempotency_key  TEXT UNIQUE,
    artifact_path    TEXT,
    artifact_sha256  TEXT,
    canonical_sha256 TEXT,
    verifier         TEXT,
    owner            TEXT,
    version          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    graph_state      TEXT NOT NULL DEFAULT 'READY',
    worker_id        TEXT,
    lease_expires_at TEXT,
    lease_token      TEXT,
    agent_id         TEXT,
    agent_role       TEXT,
    agent_run_id     TEXT
);

CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id    TEXT NOT NULL,
    depends_on TEXT NOT NULL,
    PRIMARY KEY (task_id, depends_on)
);

CREATE TABLE IF NOT EXISTS agents (
    agent_id    TEXT PRIMARY KEY,
    roles       TEXT NOT NULL,
    description TEXT,
    enabled     INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS agent_runs (
    run_id         TEXT PRIMARY KEY,
    task_id        TEXT,
    agent_id       TEXT NOT NULL,
    role           TEXT NOT NULL,
    lease_token    TEXT,
    status         TEXT NOT NULL,
    started_at     TEXT NOT NULL,
    finished_at    TEXT,
    duration_ms    INTEGER,
    usage_json     TEXT,
    error          TEXT,
    output_path    TEXT,
    stdout_sha256  TEXT,
    exit_code      INTEGER,
    correlation_id TEXT,
    evidence_ref   TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    message_id    TEXT PRIMARY KEY,
    dedupe_key    TEXT UNIQUE NOT NULL,
    correlation_id TEXT NOT NULL,
    from_agent    TEXT NOT NULL,
    to_agent      TEXT NOT NULL,
    type          TEXT NOT NULL,
    body          TEXT NOT NULL,
    status        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    delivered_at  TEXT,
    processing_at TEXT,
    replied_at    TEXT,
    acked_at      TEXT,
    reply_body    TEXT
);

CREATE TABLE IF NOT EXISTS events (
    event_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    correlation_id TEXT,
    task_id       TEXT,
    actor         TEXT,
    event_type    TEXT NOT NULL,
    detail        TEXT,
    evidence_ref  TEXT,
    timestamp     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dead_letter (
    task_id     TEXT PRIMARY KEY,
    reason      TEXT NOT NULL,
    attempts    INTEGER NOT NULL,
    correlation_id TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_graph_state ON tasks(graph_state);
CREATE INDEX IF NOT EXISTS idx_tasks_correlation ON tasks(correlation_id);
CREATE INDEX IF NOT EXISTS idx_deps_task ON task_dependencies(task_id);
CREATE INDEX IF NOT EXISTS idx_deps_depends ON task_dependencies(depends_on);
CREATE INDEX IF NOT EXISTS idx_events_correlation ON events(correlation_id);
CREATE INDEX IF NOT EXISTS idx_messages_correlation ON messages(correlation_id);
"""

M3_COLUMNS = {
    "graph_state": "TEXT NOT NULL DEFAULT 'READY'",
    "worker_id": "TEXT",
    "lease_expires_at": "TEXT",
    "lease_token": "TEXT",
    "agent_id": "TEXT",
    "agent_role": "TEXT",
    "agent_run_id": "TEXT",
}


class StaleVersionError(RuntimeError):
    """Raised when a CAS update did not change any row (version conflict)."""


class Database:
    """Owns the on-disk SQLite file and runtime artifact directory."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.db_path = self.root / "factory.db"
        self.artifacts_dir = self.root / "artifacts"

    def init(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        # F-11 bounded fix: concurrent ``Orchestrator(root)`` constructors
        # (p0e scale with N>=20 workers on a shared root) used to race on
        # ``PRAGMA table_info``->``ALTER TABLE``/``UPDATE`` inside
        # ``_migrate`` and raised ``sqlite3.OperationalError: database is
        # locked``. The schema install itself is idempotent (CREATE TABLE
        # IF NOT EXISTS), so serialising only the migration window is
        # enough. ``BEGIN IMMEDIATE`` upgrades the connection to a writer
        # lock before the deferred reader reaches a conflicting write; the
        # busy timeout (10s) bounds the wait — no OS file lock, no retry
        # loop, no schema redesign. Cross-platform (sqlite3 stdlib only).
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._migrate(conn)
            except sqlite3.OperationalError:
                conn.rollback()
                raise

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        existing = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        for column, ddl in M3_COLUMNS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} {ddl}")
        conn.execute("UPDATE tasks SET graph_state = 'READY' WHERE graph_state IS NULL OR graph_state = ''")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

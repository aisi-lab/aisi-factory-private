"""Dedicated SQLite store for M7 indexes and memory (never inside project sources)."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    project_id     TEXT PRIMARY KEY,
    root_path      TEXT NOT NULL,
    branch         TEXT,
    commit_sha     TEXT,
    source_dirs    TEXT NOT NULL,
    test_dirs      TEXT NOT NULL,
    deny_patterns  TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    project_id   TEXT NOT NULL,
    path         TEXT NOT NULL,
    sha256       TEXT NOT NULL,
    size         INTEGER NOT NULL,
    lines        INTEGER NOT NULL,
    is_test      INTEGER NOT NULL,
    indexed_at   TEXT NOT NULL,
    PRIMARY KEY (project_id, path)
);
CREATE TABLE IF NOT EXISTS symbols (
    project_id  TEXT NOT NULL,
    symbol_id   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    name        TEXT NOT NULL,
    qualname    TEXT NOT NULL,
    file_path   TEXT NOT NULL,
    line        INTEGER NOT NULL,
    end_line    INTEGER NOT NULL,
    PRIMARY KEY (project_id, symbol_id)
);
CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(project_id, file_path);
CREATE TABLE IF NOT EXISTS imports (
    project_id       TEXT NOT NULL,
    src_file         TEXT NOT NULL,
    module           TEXT NOT NULL,
    symbol           TEXT,
    alias            TEXT,
    line             INTEGER NOT NULL,
    resolved_file    TEXT,
    confidence       TEXT NOT NULL,
    PRIMARY KEY (project_id, src_file, line, module, symbol)
);
CREATE TABLE IF NOT EXISTS calls (
    project_id         TEXT NOT NULL,
    caller_symbol_id   TEXT NOT NULL,
    callee_name        TEXT NOT NULL,
    line               INTEGER NOT NULL,
    resolved_symbol_id TEXT,
    confidence         TEXT NOT NULL,
    PRIMARY KEY (project_id, caller_symbol_id, callee_name, line)
);
CREATE TABLE IF NOT EXISTS dependencies (
    project_id       TEXT NOT NULL,
    src_symbol_id    TEXT NOT NULL,
    dst_symbol_id    TEXT NOT NULL,
    kind             TEXT NOT NULL,
    confidence       TEXT NOT NULL,
    PRIMARY KEY (project_id, src_symbol_id, dst_symbol_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_deps_dst ON dependencies(project_id, dst_symbol_id);
CREATE TABLE IF NOT EXISTS test_links (
    project_id        TEXT NOT NULL,
    test_file         TEXT NOT NULL,
    test_symbol_id    TEXT,
    target_symbol_id  TEXT NOT NULL,
    evidence          TEXT NOT NULL,
    confidence        TEXT NOT NULL,
    PRIMARY KEY (project_id, test_file, test_symbol_id, target_symbol_id, evidence)
);
CREATE TABLE IF NOT EXISTS memory (
    memory_id   TEXT PRIMARY KEY,
    project_id  TEXT NOT NULL,
    kind        TEXT NOT NULL,
    title       TEXT NOT NULL,
    fact        TEXT NOT NULL,
    source_ref  TEXT NOT NULL,
    actor       TEXT NOT NULL,
    verified    INTEGER NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_project ON memory(project_id, kind);
CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL,
    label         TEXT NOT NULL,
    state_json    TEXT NOT NULL,
    source_ref    TEXT NOT NULL,
    verified      INTEGER NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS index_runs (
    run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id   TEXT NOT NULL,
    files        INTEGER NOT NULL,
    symbols      INTEGER NOT NULL,
    deps         INTEGER NOT NULL,
    unknown_call INTEGER NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS index_versions (
    version_id   TEXT PRIMARY KEY,
    project_id   TEXT NOT NULL,
    commit_sha   TEXT,
    branch       TEXT,
    file_count   INTEGER NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id    TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL,
    checkpoint_id TEXT NOT NULL,
    pack_id       TEXT NOT NULL,
    from_agent    TEXT NOT NULL,
    to_agent      TEXT NOT NULL,
    task_id       TEXT,
    message_id    TEXT,
    status        TEXT NOT NULL,
    source_ref    TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_links (
    link_id            TEXT PRIMARY KEY,
    memory_id          TEXT NOT NULL,
    project_id         TEXT NOT NULL,
    task_id            TEXT,
    role               TEXT,
    decision_memory_id TEXT,
    evidence_ref       TEXT,
    created_at         TEXT NOT NULL,
    FOREIGN KEY(memory_id) REFERENCES memory(memory_id)
);
CREATE INDEX IF NOT EXISTS idx_memory_links_task ON memory_links(project_id, task_id);
CREATE INDEX IF NOT EXISTS idx_memory_links_memory ON memory_links(memory_id);
CREATE INDEX IF NOT EXISTS idx_memory_links_decision ON memory_links(decision_memory_id);
"""

# Factory-scope marker: a reserved project_id means "applies across all
# projects". The scope column is the explicit policy marker; the
# reserved id keeps per-project queries unaffected.
FACTORY_SCOPE_PROJECT_ID = "__factory__"


class M7Store:
    def __init__(self, index_root: str | Path):
        self.index_root = Path(index_root).resolve()
        self.index_root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.index_root / "project_memory.db"
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
            if "version_id" not in columns:
                conn.execute("ALTER TABLE files ADD COLUMN version_id TEXT")
            # Additive migration for factory-scope policy. Existing rows
            # default to 'project' scope so prior per-project behaviour
            # is byte-identical for callers that never opt into factory
            # scope.
            for table in ("memory", "checkpoints", "handoffs"):
                cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if "scope" not in cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN scope TEXT NOT NULL DEFAULT 'project'")
                if "scope_policy" not in cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN scope_policy TEXT")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

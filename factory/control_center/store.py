"""SQLite-backed settings and registries for the Control Center."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..db import Database
from ..ids import new_id, utc_now
from . import owner_workspace

SCHEMA = """
CREATE TABLE IF NOT EXISTS control_projects (
    project_id TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    path       TEXT NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_registry (
    model_id       TEXT PRIMARY KEY,
    provider       TEXT NOT NULL,
    kind           TEXT NOT NULL,
    availability   TEXT NOT NULL DEFAULT 'unknown',
    cost_input     REAL,
    cost_output    REAL,
    cost_confirmed INTEGER NOT NULL DEFAULT 0,
    source         TEXT,
    constraints    TEXT,
    connection_status TEXT NOT NULL DEFAULT 'REGISTERED',
    tested_at      TEXT,
    last_test_json TEXT,
    capabilities_json TEXT,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fallback_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT,
    model_id    TEXT,
    attempt     INTEGER NOT NULL,
    event_type  TEXT NOT NULL,
    detail      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fallback_checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    task_id       TEXT NOT NULL,
    model_id      TEXT NOT NULL,
    state_json    TEXT NOT NULL,
    source_ref    TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_limits (
    provider       TEXT PRIMARY KEY,
    scope          TEXT NOT NULL,
    retry_after_s  INTEGER NOT NULL DEFAULT 0,
    cooldown_until REAL NOT NULL,
    detail         TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS router_decisions (
    decision_id TEXT PRIMARY KEY,
    role        TEXT NOT NULL,
    chosen      TEXT NOT NULL,
    reason      TEXT NOT NULL,
    context_json TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_routes (
    agent_id         TEXT PRIMARY KEY,
    primary_model    TEXT,
    fallback_models  TEXT NOT NULL DEFAULT '[]',
    last_checkpoint  TEXT,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    agent_id      TEXT NOT NULL,
    from_model    TEXT,
    to_model      TEXT,
    reason        TEXT,
    simulated     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS finance_limits (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    monthly_limit_usd REAL,
    alert_threshold  REAL,
    source           TEXT,
    updated_at       TEXT
);

CREATE TABLE IF NOT EXISTS owner_decisions (
    decision_id   TEXT PRIMARY KEY,
    question      TEXT NOT NULL,
    status        TEXT NOT NULL,
    decision_text TEXT,
    source_ref    TEXT,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS director_review_disputes (
    decision_id TEXT PRIMARY KEY REFERENCES owner_decisions(decision_id),
    owner_message_id TEXT NOT NULL UNIQUE,
    conversation_id TEXT NOT NULL,
    context_json TEXT NOT NULL,
    context_sha256 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_conversations (
    conversation_id TEXT PRIMARY KEY,
    kind            TEXT NOT NULL,
    agent_id        TEXT,
    title           TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_model_selection (
    conversation_id TEXT PRIMARY KEY,
    selection_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_messages (
    message_id      TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    author          TEXT NOT NULL,
    role            TEXT NOT NULL,
    text            TEXT NOT NULL,
    source_ref      TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_conv ON chat_messages(conversation_id, created_at);
CREATE TABLE IF NOT EXISTS chat_task_links (
    task_id         TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

-- Per-task model plan. Every route here is a simulation, never a real call.
CREATE TABLE IF NOT EXISTS task_model_plans (
    task_id              TEXT PRIMARY KEY,
    agent_id             TEXT NOT NULL,
    primary_model        TEXT,
    fallback_models      TEXT NOT NULL DEFAULT '[]',
    chosen_model         TEXT,
    simulated_exhaustion INTEGER NOT NULL DEFAULT 0,
    checkpoint_id        TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

-- Read-only metadata catalog. No runtime access to these paths is granted.
CREATE TABLE IF NOT EXISTS project_catalog (
    path          TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    kind          TEXT NOT NULL,
    branch        TEXT,
    head_sha      TEXT,
    source        TEXT NOT NULL,
    discovered_at TEXT NOT NULL
);
"""


class ControlStore:
    def __init__(self, root: str | Path):
        self.db = Database(root)
        self.db.init()
        with self.db.connect() as conn:
            conn.executescript(SCHEMA)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(model_registry)").fetchall()}
            if "connection_status" not in columns:
                conn.execute("ALTER TABLE model_registry ADD COLUMN connection_status TEXT NOT NULL DEFAULT 'REGISTERED'")
            if "tested_at" not in columns:
                conn.execute("ALTER TABLE model_registry ADD COLUMN tested_at TEXT")
            if "last_test_json" not in columns:
                conn.execute("ALTER TABLE model_registry ADD COLUMN last_test_json TEXT")
            if "capabilities_json" not in columns:
                conn.execute("ALTER TABLE model_registry ADD COLUMN capabilities_json TEXT")
            # P0-E: structured owner-decision context for the Mac client.
            decision_columns = {row[1] for row in conn.execute("PRAGMA table_info(owner_decisions)").fetchall()}
            for column, ddl in {
                "task_id": "TEXT", "task_title": "TEXT", "executor": "TEXT",
                "proposal": "TEXT", "consequences": "TEXT", "artifacts_json": "TEXT",
            }.items():
                if column not in decision_columns:
                    conn.execute(f"ALTER TABLE owner_decisions ADD COLUMN {column} {ddl}")

        owner_workspace.initialize(self.db)

    # projects
    def list_projects(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM control_projects ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def add_project(self, name: str, path: str | Path) -> dict[str, Any]:
        resolved = Path(path).resolve()
        if not resolved.is_dir():
            raise ValueError("project path is not a directory")
        project_id = new_id("proj")
        row = {
            "project_id": project_id,
            "name": name,
            "path": str(resolved),
            "enabled": 1,
            "created_at": utc_now(),
        }
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO control_projects (project_id, name, path, enabled, created_at) VALUES (?,?,?,?,?)",
                (row["project_id"], row["name"], row["path"], row["enabled"], row["created_at"]),
            )
        return row

    # model registry
    def upsert_model(
        self,
        model_id: str,
        provider: str,
        kind: str,
        *,
        availability: str = "unknown",
        cost_input: float | None = None,
        cost_output: float | None = None,
        cost_confirmed: bool = False,
        source: str | None = None,
        constraints: str | None = None,
    ) -> dict[str, Any]:
        if kind not in {"cloud", "local"}:
            raise ValueError("kind must be cloud or local")
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO model_registry
                    (model_id, provider, kind, availability, cost_input, cost_output,
                     cost_confirmed, source, constraints, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(model_id) DO UPDATE SET
                    provider = excluded.provider,
                    kind = excluded.kind,
                    availability = excluded.availability,
                    cost_input = excluded.cost_input,
                    cost_output = excluded.cost_output,
                    cost_confirmed = excluded.cost_confirmed,
                    source = excluded.source,
                    constraints = excluded.constraints,
                    updated_at = excluded.updated_at
                """,
                (
                    model_id, provider, kind, availability, cost_input, cost_output,
                    int(cost_confirmed), source, constraints, utc_now(),
                ),
            )
            row = conn.execute("SELECT * FROM model_registry WHERE model_id = ?", (model_id,)).fetchone()
        return dict(row)

    def mark_model(self, model_id: str, *, status: str, metrics: dict[str, Any] | None = None) -> dict[str, Any]:
        if status not in {"UNAVAILABLE", "REGISTERED", "AVAILABLE", "CONNECTED", "TESTED", "ACTIVE"}:
            raise ValueError("unsupported model status")
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE model_registry SET connection_status = ?, tested_at = ?, last_test_json = ?, "
                "updated_at = ? WHERE model_id = ?",
                (status, utc_now() if metrics else None,
                 json.dumps(metrics, ensure_ascii=False, sort_keys=True) if metrics else None,
                 utc_now(), model_id),
            )
            row = conn.execute("SELECT * FROM model_registry WHERE model_id = ?", (model_id,)).fetchone()
        if not row:
            raise KeyError(model_id)
        return dict(row)

    def record_router_decision(self, role: str, chosen: str, reason: str,
                               context: dict[str, Any]) -> dict[str, Any]:
        row = {
            "decision_id": new_id("route"),
            "role": role,
            "chosen": chosen,
            "reason": reason,
            "context_json": json.dumps(context, ensure_ascii=False, sort_keys=True),
            "created_at": utc_now(),
        }
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO router_decisions (decision_id,role,chosen,reason,context_json,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (row["decision_id"], role, chosen, reason, row["context_json"], row["created_at"]),
            )
        return row

    def last_router_decision(self, role: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM router_decisions WHERE role = ? ORDER BY created_at DESC LIMIT 1", (role,)
            ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["context"] = json.loads(result["context_json"])
        return result

    def fallback_event(self, task_id: str | None, model_id: str, attempt: int,
                       event_type: str, detail: dict[str, Any]) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO fallback_events (task_id,model_id,attempt,event_type,detail,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (task_id, model_id, attempt, event_type,
                 json.dumps(detail, ensure_ascii=False, sort_keys=True), utc_now()),
            )

    def fallback_events(self, task_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            if task_id:
                rows = conn.execute(
                    "SELECT * FROM fallback_events WHERE task_id = ? ORDER BY event_id DESC LIMIT ?",
                    (task_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM fallback_events ORDER BY event_id DESC LIMIT ?", (limit,)
                ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["detail"] = json.loads(item["detail"])
            result.append(item)
        return result

    def save_fallback_checkpoint(self, checkpoint_id: str, task_id: str, model_id: str,
                                 state: dict[str, Any], source_ref: str) -> dict[str, Any]:
        row = {
            "checkpoint_id": checkpoint_id,
            "task_id": task_id,
            "model_id": model_id,
            "state_json": json.dumps(state, ensure_ascii=False, sort_keys=True),
            "source_ref": source_ref,
            "created_at": utc_now(),
        }
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO fallback_checkpoints (checkpoint_id,task_id,model_id,state_json,source_ref,created_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(checkpoint_id) DO UPDATE SET "
                "model_id=excluded.model_id, state_json=excluded.state_json, source_ref=excluded.source_ref",
                (row["checkpoint_id"], row["task_id"], row["model_id"], row["state_json"],
                 row["source_ref"], row["created_at"]),
            )
        return row

    def set_provider_cooldown(self, provider: str, scope: str, retry_after_s: int,
                              detail: dict[str, Any]) -> None:
        now = time.time()
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO provider_limits (provider,scope,retry_after_s,cooldown_until,detail,updated_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(provider) DO UPDATE SET "
                "scope=excluded.scope, retry_after_s=excluded.retry_after_s, "
                "cooldown_until=excluded.cooldown_until, detail=excluded.detail, updated_at=excluded.updated_at",
                (provider, scope, retry_after_s, now + retry_after_s,
                 json.dumps(detail, ensure_ascii=False, sort_keys=True), now),
            )

    def provider_cooldown(self, provider: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM provider_limits WHERE provider = ?", (provider,)).fetchone()
        if not row or row["cooldown_until"] <= time.time():
            return None
        return dict(row)

    def set_capabilities(self, model_id: str, capabilities: dict[str, Any]) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE model_registry SET capabilities_json = ?, updated_at = ? WHERE model_id = ?",
                (json.dumps(capabilities, ensure_ascii=False, sort_keys=True), utc_now(), model_id),
            )

    def list_models(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM model_registry ORDER BY provider, model_id").fetchall()
        return [dict(r) for r in rows]

    def get_model(self, model_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM model_registry WHERE model_id = ?", (model_id,)).fetchone()
        if not row:
            raise KeyError(model_id)
        return dict(row)

    # routes
    def get_route(self, agent_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM model_routes WHERE agent_id = ?", (agent_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["fallback_models"] = json.loads(result["fallback_models"] or "[]")
        return result

    def set_route(self, agent_id: str, primary: str | None, fallbacks: list[str]) -> dict[str, Any]:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO model_routes (agent_id, primary_model, fallback_models, last_checkpoint, updated_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT(agent_id) DO UPDATE SET
                    primary_model = excluded.primary_model,
                    fallback_models = excluded.fallback_models,
                    updated_at = excluded.updated_at
                """,
                (agent_id, primary, json.dumps(fallbacks), None, utc_now()),
            )
        return self.get_route(agent_id)

    def add_checkpoint(self, agent_id: str, from_model: str | None, to_model: str | None, reason: str) -> dict[str, Any]:
        row = {
            "checkpoint_id": new_id("ckpt"),
            "agent_id": agent_id,
            "from_model": from_model,
            "to_model": to_model,
            "reason": reason,
            "simulated": 1,
            "created_at": utc_now(),
        }
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO model_checkpoints
                    (checkpoint_id, agent_id, from_model, to_model, reason, simulated, created_at)
                VALUES (?,?,?,?,?,?,?)
                """,
                (row["checkpoint_id"], row["agent_id"], row["from_model"], row["to_model"],
                 row["reason"], row["simulated"], row["created_at"]),
            )
            conn.execute(
                "UPDATE model_routes SET last_checkpoint = ?, updated_at = ? WHERE agent_id = ?",
                (row["checkpoint_id"], utc_now(), agent_id),
            )
        return row

    def list_checkpoints(self, agent_id: str | None = None) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            if agent_id:
                rows = conn.execute(
                    "SELECT * FROM model_checkpoints WHERE agent_id = ? ORDER BY created_at",
                    (agent_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM model_checkpoints ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    # finance
    def get_limits(self) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM finance_limits WHERE id = 1").fetchone()
        return dict(row) if row else {}

    def set_limits(self, monthly_limit_usd: float, alert_threshold: float, source: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO finance_limits (id, monthly_limit_usd, alert_threshold, source, updated_at)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    monthly_limit_usd = excluded.monthly_limit_usd,
                    alert_threshold = excluded.alert_threshold,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (monthly_limit_usd, alert_threshold, source, utc_now()),
            )
        return self.get_limits()

    # owner decisions
    def add_decision_in_conn(self, conn, question: str, status: str,
                             decision_text: str | None, source_ref: str | None, *,
                             task_id: str | None = None, task_title: str | None = None,
                             executor: str | None = None, proposal: str | None = None,
                             consequences: str | None = None,
                             artifacts: list[str] | None = None) -> dict[str, Any]:
        """Insert a decision inside an existing transaction (F-20 atomic restore)."""
        row = {
            "decision_id": new_id("od"),
            "question": question,
            "status": status,
            "decision_text": decision_text,
            "source_ref": source_ref,
            "task_id": task_id,
            "task_title": task_title,
            "executor": executor,
            "proposal": proposal,
            "consequences": consequences,
            "artifacts_json": json.dumps(artifacts or [], ensure_ascii=False),
            "created_at": utc_now(),
        }
        conn.execute(
            """
            INSERT INTO owner_decisions (decision_id, question, status, decision_text, source_ref,
                                         task_id, task_title, executor, proposal, consequences,
                                         artifacts_json, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (row["decision_id"], row["question"], row["status"], row["decision_text"],
             row["source_ref"], row["task_id"], row["task_title"], row["executor"],
             row["proposal"], row["consequences"], row["artifacts_json"], row["created_at"]),
        )
        return row

    def add_decision(self, question: str, status: str, decision_text: str | None,
                     source_ref: str | None, *, task_id: str | None = None,
                     task_title: str | None = None, executor: str | None = None,
                     proposal: str | None = None, consequences: str | None = None,
                     artifacts: list[str] | None = None) -> dict[str, Any]:
        with self.db.connect() as conn:
            return self.add_decision_in_conn(
                conn, question, status, decision_text, source_ref, task_id=task_id,
                task_title=task_title, executor=executor, proposal=proposal,
                consequences=consequences, artifacts=artifacts)

    def decide(self, decision_id: str, status: str, decision_text: str | None = None) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM owner_decisions WHERE decision_id = ?", (decision_id,)
            ).fetchone()
            if not row:
                raise KeyError(decision_id)
            conn.execute(
                "UPDATE owner_decisions SET status = ?, decision_text = ? WHERE decision_id = ?",
                (status, decision_text or f"{status} by owner", decision_id),
            )
            updated = conn.execute(
                "SELECT * FROM owner_decisions WHERE decision_id = ?", (decision_id,)
            ).fetchone()
        return dict(updated)

    def list_decisions(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM owner_decisions ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    # project catalog (metadata only, no runtime grants)
    def upsert_catalog_project(
        self, path: str, name: str, kind: str, *, branch: str | None = None,
        head_sha: str | None = None, source: str = "git metadata",
    ) -> dict[str, Any]:
        if kind not in {"REAL", "DEMO", "TEST"}:
            raise ValueError("kind must be REAL, DEMO or TEST")
        row = {
            "path": str(Path(path).resolve()),
            "name": name,
            "kind": kind,
            "branch": branch,
            "head_sha": head_sha,
            "source": source,
            "discovered_at": utc_now(),
        }
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO project_catalog (path, name, kind, branch, head_sha, source, discovered_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET
                    name = excluded.name,
                    kind = excluded.kind,
                    branch = excluded.branch,
                    head_sha = excluded.head_sha,
                    source = excluded.source,
                    discovered_at = excluded.discovered_at
                """,
                (row["path"], row["name"], row["kind"], row["branch"], row["head_sha"],
                 row["source"], row["discovered_at"]),
            )
        return row

    def list_catalog_projects(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM project_catalog ORDER BY kind, name"
            ).fetchall()
        return [dict(r) for r in rows]

    # task model plans (simulation only)
    def set_task_model_plan(
        self,
        task_id: str,
        agent_id: str,
        primary: str | None,
        fallbacks: list[str],
        *,
        simulated_exhaustion: bool = False,
        chosen: str | None = None,
        checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        row = {
            "task_id": task_id,
            "agent_id": agent_id,
            "primary_model": primary,
            "fallback_models": json.dumps(fallbacks),
            "chosen_model": chosen,
            "simulated_exhaustion": int(simulated_exhaustion),
            "checkpoint_id": checkpoint_id,
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO task_model_plans
                    (task_id, agent_id, primary_model, fallback_models, chosen_model,
                     simulated_exhaustion, checkpoint_id, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(task_id) DO UPDATE SET
                    agent_id = excluded.agent_id,
                    primary_model = excluded.primary_model,
                    fallback_models = excluded.fallback_models,
                    chosen_model = excluded.chosen_model,
                    simulated_exhaustion = excluded.simulated_exhaustion,
                    checkpoint_id = excluded.checkpoint_id,
                    updated_at = excluded.updated_at
                """,
                (row["task_id"], row["agent_id"], row["primary_model"], row["fallback_models"],
                 row["chosen_model"], row["simulated_exhaustion"], row["checkpoint_id"],
                 row["created_at"], row["updated_at"]),
            )
        return self.get_task_model_plan(task_id)

    def get_task_model_plan(self, task_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_model_plans WHERE task_id = ?", (task_id,)
            ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["fallback_models"] = json.loads(result["fallback_models"] or "[]")
        return result

    # chat
    def ensure_conversation(self, conversation_id: str, kind: str, *, agent_id: str | None = None,
                            title: str = "") -> dict[str, Any]:
        now = utc_now()
        with self.db.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO chat_conversations "
                "(conversation_id,kind,agent_id,title,created_at,updated_at) VALUES (?,?,?,?,?,?)",
                (conversation_id, kind, agent_id, title or conversation_id, now, now),
            )
            row = conn.execute(
                "SELECT * FROM chat_conversations WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()
        return dict(row)

    def get_chat_model_selection(self, conversation_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT selection_json FROM chat_model_selection WHERE conversation_id = ?",
                               (conversation_id,)).fetchone()
        return json.loads(row["selection_json"]) if row else None

    def set_chat_model_selection(self, conversation_id: str, selection: dict) -> dict:
        from .model_selection import normalize_selection
        selection = normalize_selection(selection)
        with self.db.connect() as conn:
            conn.execute("INSERT INTO chat_model_selection VALUES (?, ?, ?) "
                         "ON CONFLICT(conversation_id) DO UPDATE SET selection_json=excluded.selection_json, updated_at=excluded.updated_at",
                         (conversation_id, json.dumps(selection), utc_now()))
            if conversation_id == "director":
                conn.execute("INSERT INTO model_routes (agent_id, primary_model, fallback_models, updated_at) "
                             "VALUES ('director', ?, '[]', ?) ON CONFLICT(agent_id) DO UPDATE SET "
                             "primary_model=excluded.primary_model, updated_at=excluded.updated_at",
                             (selection["director_model"], utc_now()))
        return selection

    def list_conversations(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_conversations ORDER BY updated_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def add_chat_message(self, conversation_id: str, author: str, role: str, text: str,
                         *, source_ref: str | None = None) -> dict[str, Any]:
        row = {
            "message_id": new_id("msg"),
            "conversation_id": conversation_id,
            "author": author,
            "role": role,
            "text": text,
            "source_ref": source_ref,
            "created_at": utc_now(),
        }
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO chat_messages (message_id,conversation_id,author,role,text,source_ref,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (row["message_id"], row["conversation_id"], row["author"], row["role"],
                 row["text"], row["source_ref"], row["created_at"]),
            )
            conn.execute(
                "UPDATE chat_conversations SET updated_at = ? WHERE conversation_id = ?",
                (row["created_at"], conversation_id),
            )
        return row

    # Status lines the owner must still see in the work chat: blockers and failures.
    WORK_STATUS_PREFIXES = ("Директор остановлен", "Не удалось", "Ошибка")

    def list_chat_messages(self, conversation_id: str, limit: int = 200,
                           work_only: bool = False) -> list[dict[str, Any]]:
        where = "conversation_id = ?"
        args: list[Any] = [conversation_id]
        if work_only:
            where += " AND (role != 'status' OR " + " OR ".join(
                "text LIKE ?" for _ in self.WORK_STATUS_PREFIXES) + ")"
            args += [p + "%" for p in self.WORK_STATUS_PREFIXES]
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM chat_messages WHERE " + where +
                " ORDER BY created_at DESC LIMIT ?", (*args, limit),
            ).fetchall()
        return list(reversed([dict(r) for r in rows]))

    def link_task(self, task_id: str, conversation_id: str) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO chat_task_links (task_id,conversation_id,created_at) VALUES (?,?,?)",
                (task_id, conversation_id, utc_now()),
            )

    def has_chat_message(self, source_ref: str) -> bool:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM chat_messages WHERE source_ref = ? LIMIT 1", (source_ref,)
            ).fetchone()
        return bool(row)

    def conversation_for_task(self, task_id: str) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT conversation_id FROM chat_task_links WHERE task_id = ?", (task_id,)
            ).fetchone()
        return row["conversation_id"] if row else None

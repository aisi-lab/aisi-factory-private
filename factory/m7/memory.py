"""Project Memory: evidence-backed facts only, no generated retellings."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..ids import new_id, utc_now
from .store import FACTORY_SCOPE_PROJECT_ID

KINDS = {
    "task", "decision", "constraint", "file_link", "test_result",
    "checkpoint", "issue", "next_step",
}

# Resumable handoff statuses a HandoffResume.prepare() call may surface.
OPEN_HANDOFF_STATUSES = ("PREPARED", "DELIVERED", "ACCEPTED")

# Obvious secret patterns to refuse inside policy / source_ref strings.
# This is a safety net, not a secrets scanner — callers remain
# responsible for never sending tokens.
_SECRET_PATTERNS = (
    re.compile(r"(?i)\btoken\s*[:=]"),
    re.compile(r"(?i)\bsecret\s*[:=]"),
    re.compile(r"(?i)\bpassword\s*[:=]"),
    re.compile(r"(?i)\bauthorization\s*:\s*bearer\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
)


def _reject_secrets(label: str, value: str) -> None:
    for pattern in _SECRET_PATTERNS:
        if pattern.search(value):
            raise ValueError(f"{label} must not embed secrets")


class ProjectMemory:
    def __init__(self, store):
        self.store = store

    def add(
        self,
        project_id: str,
        kind: str,
        title: str,
        fact: str,
        source_ref: str,
        *,
        actor: str = "owner",
        verified: bool = False,
    ) -> dict[str, Any]:
        if kind not in KINDS:
            raise ValueError(f"unsupported memory kind: {kind}")
        if not source_ref.strip():
            raise ValueError("source_ref is required; facts must link to an artifact")
        row = {
            "memory_id": new_id("mem"),
            "project_id": project_id,
            "kind": kind,
            "title": title,
            "fact": fact,
            "source_ref": source_ref,
            "actor": actor,
            "verified": int(verified),
            "created_at": utc_now(),
        }
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO memory (memory_id,project_id,kind,title,fact,source_ref,actor,verified,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (row["memory_id"], row["project_id"], row["kind"], row["title"], row["fact"],
                 row["source_ref"], row["actor"], row["verified"], row["created_at"]),
            )
        return row

    def list(self, project_id: str, kind: str | None = None) -> list[dict[str, Any]]:
        with self.store.connect() as conn:
            if kind:
                rows = conn.execute(
                    "SELECT * FROM memory WHERE project_id = ? AND kind = ? ORDER BY created_at",
                    (project_id, kind),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memory WHERE project_id = ? ORDER BY created_at", (project_id,)
                ).fetchall()
        return [dict(r) for r in rows]

    def save_checkpoint(
        self,
        project_id: str,
        checkpoint_id: str,
        label: str,
        state: dict[str, Any],
        source_ref: str,
        *,
        verified: bool = True,
    ) -> dict[str, Any]:
        row = {
            "checkpoint_id": checkpoint_id,
            "project_id": project_id,
            "label": label,
            "state_json": json.dumps(state, ensure_ascii=False, sort_keys=True),
            "source_ref": source_ref,
            "verified": int(verified),
            "created_at": utc_now(),
        }
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO checkpoints (checkpoint_id,project_id,label,state_json,source_ref,verified,created_at) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(checkpoint_id) DO UPDATE SET "
                "label=excluded.label, state_json=excluded.state_json, source_ref=excluded.source_ref, "
                "verified=excluded.verified, created_at=excluded.created_at",
                (row["checkpoint_id"], row["project_id"], row["label"], row["state_json"],
                 row["source_ref"], row["verified"], row["created_at"]),
            )
        return self.get_checkpoint(checkpoint_id)

    def get_checkpoint(self, checkpoint_id: str) -> dict[str, Any] | None:
        with self.store.connect() as conn:
            row = conn.execute("SELECT * FROM checkpoints WHERE checkpoint_id = ?", (checkpoint_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["state"] = json.loads(result["state_json"])
        return result

    def last_checkpoint(self, project_id: str) -> dict[str, Any] | None:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT checkpoint_id FROM checkpoints WHERE project_id = ? AND verified = 1 "
                "ORDER BY created_at DESC LIMIT 1", (project_id,),
            ).fetchone()
        return self.get_checkpoint(row["checkpoint_id"]) if row else None

    def record_handoff(
        self,
        project_id: str,
        handoff_id: str,
        checkpoint_id: str,
        pack_id: str,
        from_agent: str,
        to_agent: str,
        *,
        task_id: str | None = None,
        message_id: str | None = None,
        status: str = "PREPARED",
        source_ref: str = "",
    ) -> dict[str, Any]:
        row = {
            "handoff_id": handoff_id,
            "project_id": project_id,
            "checkpoint_id": checkpoint_id,
            "pack_id": pack_id,
            "from_agent": from_agent,
            "to_agent": to_agent,
            "task_id": task_id,
            "message_id": message_id,
            "status": status,
            "source_ref": source_ref,
            "created_at": utc_now(),
        }
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO handoffs (handoff_id,project_id,checkpoint_id,pack_id,from_agent,to_agent,"
                "task_id,message_id,status,source_ref,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(handoff_id) DO UPDATE SET status=excluded.status, task_id=excluded.task_id, "
                "message_id=excluded.message_id, source_ref=excluded.source_ref",
                (row["handoff_id"], row["project_id"], row["checkpoint_id"], row["pack_id"],
                 row["from_agent"], row["to_agent"], row["task_id"], row["message_id"],
                 row["status"], row["source_ref"], row["created_at"]),
            )
        return row

    def list_handoffs(self, project_id: str) -> list[dict[str, Any]]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM handoffs WHERE project_id = ? ORDER BY created_at", (project_id,)
            ).fetchall()
        return [dict(r) for r in rows]

    def check_source_refs(self, project_id: str) -> list[dict[str, Any]]:
        """Report which recorded source references still resolve on disk."""
        result = []
        for row in self.list(project_id):
            ref = row["source_ref"]
            candidate = Path(ref.split(":", 1)[0])
            result.append({**row, "source_exists": candidate.exists()})
        return result


# ---------------------------------------------------------------------------
# Factory-scope memory: shared across projects, gated by an explicit policy.
# ---------------------------------------------------------------------------


class FactoryMemory:
    """Memory rows the whole factory shares.

    Every row carries a non-empty ``scope_policy`` that names why this
    fact holds across projects. The policy string is the explicit gate
    — a caller that cannot name a reason cannot land a factory-scope
    row.
    """

    def __init__(self, store):
        self.store = store

    def add(
        self,
        kind: str,
        title: str,
        fact: str,
        source_ref: str,
        policy: str,
        *,
        actor: str = "owner",
        verified: bool = False,
    ) -> dict[str, Any]:
        if kind not in KINDS:
            raise ValueError(f"unsupported memory kind: {kind}")
        if not source_ref.strip():
            raise ValueError("source_ref is required; facts must link to an artifact")
        if not policy or not policy.strip():
            raise ValueError("factory scope requires an explicit scope_policy")
        # Codex contract correction: secret filtering also on title/fact/
        # source_ref, not only policy. The regex is a safety net, not a
        # scanner.
        _reject_secrets("scope_policy", policy)
        _reject_secrets("source_ref", source_ref)
        _reject_secrets("title", title)
        _reject_secrets("fact", fact)
        row = {
            "memory_id": new_id("mem"),
            "project_id": FACTORY_SCOPE_PROJECT_ID,
            "kind": kind,
            "title": title,
            "fact": fact,
            "source_ref": source_ref,
            "actor": actor,
            "verified": int(verified),
            "created_at": utc_now(),
            "scope": "factory",
            "scope_policy": policy.strip(),
        }
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO memory (memory_id,project_id,kind,title,fact,source_ref,actor,"
                "verified,created_at,scope,scope_policy) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row["memory_id"], row["project_id"], row["kind"], row["title"], row["fact"],
                 row["source_ref"], row["actor"], row["verified"], row["created_at"],
                 row["scope"], row["scope_policy"]),
            )
        return row

    def list(self, kind: str | None = None) -> list[dict[str, Any]]:
        with self.store.connect() as conn:
            if kind:
                rows = conn.execute(
                    "SELECT * FROM memory WHERE scope = 'factory' AND kind = ? ORDER BY created_at",
                    (kind,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memory WHERE scope = 'factory' ORDER BY created_at",
                ).fetchall()
        return [dict(r) for r in rows]

    def visible_to(self, project_id: str) -> list[dict[str, Any]]:
        """Factory-scope rows a project may see.

        Codex contract correction: the caller must name a real, known
        project; a nonempty project id alone is not enough. Policy text
        is not proof of authorization or freshness.
        Only verified factory rows are surfaced.
        """
        if not project_id or not project_id.strip():
            raise ValueError("visible_to requires a non-empty project_id")
        if project_id == FACTORY_SCOPE_PROJECT_ID:
            raise ValueError("visible_to expects a real project id, not the factory marker")
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT project_id FROM projects WHERE project_id = ?", (project_id,)
            ).fetchone()
        if not row:
            raise LookupError(f"project {project_id!r} is not registered")
        return [r for r in self.list() if r.get("scope_policy") and int(r.get("verified", 0)) == 1]


# ---------------------------------------------------------------------------
# Memory link graph: task ↔ decision ↔ evidence ↔ project
# ---------------------------------------------------------------------------


class MemoryGraph:
    """Explicit links joining memory rows to tasks, roles, decisions
    and evidence refs. Links cannot widen scope — a project row cannot
    be linked from a different project; a factory row may be linked
    from any project (that is what factory scope is for)."""

    def __init__(self, store):
        self.store = store

    def _memory(self, memory_id: str) -> dict[str, Any]:
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM memory WHERE memory_id = ?", (memory_id,)
            ).fetchone()
        if not row:
            raise LookupError(f"memory_id {memory_id!r} not found")
        return dict(row)

    def link(
        self,
        memory_id: str,
        project_id: str,
        *,
        task_id: str | None = None,
        role: str | None = None,
        decision_memory_id: str | None = None,
        evidence_ref: str | None = None,
    ) -> dict[str, Any]:
        if not any((task_id, role, decision_memory_id, evidence_ref)):
            raise ValueError(
                "link requires at least one of task_id, role, decision_memory_id, evidence_ref"
            )
        if evidence_ref is not None:
            _reject_secrets("evidence_ref", evidence_ref)
        mem = self._memory(memory_id)
        # A project row cannot be linked from a different project;
        # factory rows are linkable from anywhere by definition.
        if mem["scope"] != "factory" and mem["project_id"] != project_id:
            raise PermissionError(
                f"cross-project link refused: memory {memory_id!r} belongs to project "
                f"{mem['project_id']!r}, link requested from {project_id!r}"
            )
        if decision_memory_id:
            decision = self._memory(decision_memory_id)
            if decision["kind"] != "decision":
                raise ValueError(
                    f"decision_memory_id {decision_memory_id!r} refers to kind "
                    f"{decision['kind']!r}, not 'decision'"
                )
            if decision["scope"] != "factory" and decision["project_id"] != project_id:
                raise PermissionError(
                    "cross-project decision link refused"
                )
        row = {
            "link_id": new_id("lnk"),
            "memory_id": memory_id,
            "project_id": project_id,
            "task_id": task_id,
            "role": role,
            "decision_memory_id": decision_memory_id,
            "evidence_ref": evidence_ref,
            "created_at": utc_now(),
        }
        with self.store.connect() as conn:
            conn.execute(
                "INSERT INTO memory_links (link_id,memory_id,project_id,task_id,role,"
                "decision_memory_id,evidence_ref,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (row["link_id"], row["memory_id"], row["project_id"], row["task_id"],
                 row["role"], row["decision_memory_id"], row["evidence_ref"], row["created_at"]),
            )
        return row

    def links_for_task(
        self, project_id: str, task_id: str, *, role: str | None = None
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT ml.*, m.kind AS memory_kind, m.title AS memory_title, "
            "m.fact AS memory_fact, m.source_ref AS memory_source_ref, "
            "m.scope AS memory_scope, m.scope_policy AS memory_scope_policy "
            "FROM memory_links ml JOIN memory m ON m.memory_id = ml.memory_id "
            "WHERE ml.project_id = ? AND ml.task_id = ?"
        )
        params: list[Any] = [project_id, task_id]
        if role is not None:
            sql += " AND (ml.role = ? OR ml.role IS NULL)"
            params.append(role)
        sql += " ORDER BY ml.created_at"
        with self.store.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def links_for_memory(self, memory_id: str) -> list[dict[str, Any]]:
        with self.store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM memory_links WHERE memory_id = ? ORDER BY created_at",
                (memory_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def decisions_for_task(
        self, project_id: str, task_id: str, *, role: str | None = None
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT DISTINCT m.* FROM memory_links ml "
            "JOIN memory m ON m.memory_id = COALESCE(ml.decision_memory_id, ml.memory_id) "
            "WHERE ml.project_id = ? AND ml.task_id = ? AND m.kind = 'decision' "
            "AND (m.scope = 'project' OR (m.scope = 'factory' AND m.scope_policy IS NOT NULL "
            "    AND m.verified = 1))"
        )
        params: list[Any] = [project_id, task_id]
        if role is not None:
            sql += " AND (ml.role = ? OR ml.role IS NULL)"
            params.append(role)
        sql += " ORDER BY m.created_at"
        with self.store.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def evidence_for_task(
        self, project_id: str, task_id: str, *, role: str | None = None
    ) -> list[str]:
        sql = (
            "SELECT DISTINCT evidence_ref FROM memory_links "
            "WHERE project_id = ? AND task_id = ? AND evidence_ref IS NOT NULL"
        )
        params: list[Any] = [project_id, task_id]
        if role is not None:
            sql += " AND (role = ? OR role IS NULL)"
            params.append(role)
        sql += " ORDER BY evidence_ref"
        with self.store.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [r["evidence_ref"] for r in rows]


# ---------------------------------------------------------------------------
# Handoff resume: pure read that refuses cross-project checkpoints.
# ---------------------------------------------------------------------------


class HandoffResume:
    """Read-only reconstruction of a handoff for a fresh service
    instance. Never writes a new HO-task — Codex's audit of
    m7_handoff showed that creating a continuation task does not by
    itself prove continuation. ``resume()`` is a pure load."""

    def __init__(self, store):
        self.store = store

    def prepare(
        self, project_id: str, task_id: str | None = None
    ) -> dict[str, Any] | None:
        """Newest OPEN handoff for this project, or None."""
        placeholders = ",".join("?" for _ in OPEN_HANDOFF_STATUSES)
        sql = (
            f"SELECT * FROM handoffs WHERE project_id = ? AND status IN ({placeholders})"
        )
        params: list[Any] = [project_id, *OPEN_HANDOFF_STATUSES]
        if task_id is not None:
            sql += " AND task_id = ?"
            params.append(task_id)
        sql += " ORDER BY created_at DESC LIMIT 1"
        with self.store.connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def resume(
        self,
        handoff_id: str,
        *,
        expected_project_id: str,
        expected_task_id: str | None = None,
    ) -> dict[str, Any]:
        with self.store.connect() as conn:
            handoff = conn.execute(
                "SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)
            ).fetchone()
            if not handoff:
                raise LookupError(f"handoff_id {handoff_id!r} not found")
            handoff = dict(handoff)
            if handoff["project_id"] != expected_project_id:
                raise PermissionError(
                    f"cross-project resume refused: handoff belongs to "
                    f"{handoff['project_id']!r}, expected {expected_project_id!r}"
                )
            if expected_task_id is not None and handoff.get("task_id") != expected_task_id:
                raise PermissionError(
                    f"task mismatch: handoff task_id={handoff.get('task_id')!r}, "
                    f"expected {expected_task_id!r}"
                )
            checkpoint = conn.execute(
                "SELECT * FROM checkpoints WHERE checkpoint_id = ?",
                (handoff["checkpoint_id"],),
            ).fetchone()
            if not checkpoint:
                raise LookupError(
                    f"checkpoint {handoff['checkpoint_id']!r} not found for handoff"
                )
            checkpoint = dict(checkpoint)
            if checkpoint["project_id"] != handoff["project_id"]:
                raise PermissionError(
                    "checkpoint project does not match handoff project"
                )
            if int(checkpoint["verified"]) != 1:
                raise PermissionError(
                    "checkpoint is not verified; refuse to resume"
                )
        checkpoint["state"] = json.loads(checkpoint["state_json"])
        # Links addressed by the handoff's task_id (if any) help the
        # new instance reconstruct scope without touching the queue.
        links: dict[str, Any] = {"task_id": handoff.get("task_id")}
        if handoff.get("task_id"):
            graph = MemoryGraph(self.store)
            links["decisions"] = graph.decisions_for_task(
                handoff["project_id"], handoff["task_id"]
            )
            links["evidence"] = graph.evidence_for_task(
                handoff["project_id"], handoff["task_id"]
            )
        return {"handoff": handoff, "checkpoint": checkpoint, "links": links}

    def close(
        self,
        handoff_id: str,
        *,
        status: str = "ACCEPTED",
        source_ref: str,
    ) -> dict[str, Any]:
        if not source_ref.strip():
            raise ValueError("source_ref required to close a handoff")
        _reject_secrets("source_ref", source_ref)
        with self.store.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)
            ).fetchone()
            if not existing:
                raise LookupError(f"handoff_id {handoff_id!r} not found")
            conn.execute(
                "UPDATE handoffs SET status = ?, source_ref = ? WHERE handoff_id = ?",
                (status, source_ref, handoff_id),
            )
            row = conn.execute(
                "SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)
            ).fetchone()
        return dict(row)

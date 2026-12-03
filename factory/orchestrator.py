"""Task Store + Orchestrator + Graph Manager + Scheduler/Retry (M2 + M3)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .auth import AuthorizationGate
from .db import Database, StaleVersionError
from .event_log import EventLog
from .executor import DeterministicExecutor, ExecutorError
from .ids import new_correlation_id, new_id, utc_now
from .mail import MailBroker
from .verifier import Verifier

ELIGIBLE = {"PENDING", "READY", "RETRYING"}
PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
EXTRA_COLUMNS = {
    "artifact_path",
    "artifact_sha256",
    "canonical_sha256",
    "verifier",
    "owner",
    "graph_state",
    "worker_id",
    "lease_expires_at",
    "lease_token",
    "agent_id",
    "agent_role",
    "agent_run_id",
}


def _lease_expiry(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


class Orchestrator:
    def __init__(self, root: str | Path):
        self.db = Database(root)
        self.db.init()
        self.events = EventLog(self.db)
        self.mail = MailBroker(self.db, self.events)
        self.gate = AuthorizationGate(self.events)
        self.executor = DeterministicExecutor(self.db.artifacts_dir)
        self.verifier = Verifier(self.events)

    # ---------- task store ----------

    def create_task(
        self,
        *,
        task_id: str | None = None,
        task_type: str = "TASK",
        payload: dict[str, Any] | None = None,
        priority: str = "P1",
        max_attempts: int = 3,
        correlation_id: str | None = None,
        idempotency_key: str | None = None,
        depends_on: list[str] | None = None,
        agent_id: str | None = None,
        agent_role: str | None = None,
    ) -> dict[str, Any]:
        task_id = task_id or new_id("task")
        correlation_id = correlation_id or new_correlation_id()
        payload_text = json.dumps(payload or {}, ensure_ascii=False, sort_keys=True)
        dependencies = list(depends_on or [])
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if idempotency_key:
                existing = conn.execute(
                    "SELECT * FROM tasks WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
                if existing:
                    return dict(existing)
            for dep in dependencies:
                if not conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (dep,)).fetchone():
                    raise KeyError(f"unknown dependency: {dep}")
            all_done = bool(dependencies) and all(
                (conn.execute("SELECT graph_state FROM tasks WHERE task_id = ?", (dep,)).fetchone() or [None])[0]
                == "COMPLETED"
                for dep in dependencies
            )
            graph_state = "READY" if not dependencies or all_done else "BLOCKED"
            conn.execute(
                """
                INSERT INTO tasks
                    (task_id, task_type, payload, priority, status, attempts,
                     max_attempts, correlation_id, idempotency_key, created_at, updated_at,
                     graph_state, agent_id, agent_role)
                VALUES (?, ?, ?, ?, 'PENDING', 0, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    task_type,
                    payload_text,
                    priority,
                    max_attempts,
                    correlation_id,
                    idempotency_key,
                    utc_now(),
                    utc_now(),
                    graph_state,
                    agent_id,
                    agent_role,
                ),
            )
            for dep in dependencies:
                conn.execute(
                    "INSERT INTO task_dependencies (task_id, depends_on) VALUES (?, ?)",
                    (task_id, dep),
                )
        self.events.append(
            "task.created",
            correlation_id=correlation_id,
            task_id=task_id,
            actor="operator",
            detail={
                "type": task_type,
                "priority": priority,
                "max_attempts": max_attempts,
                "depends_on": dependencies,
                "graph_state": graph_state,
                "agent_id": agent_id,
                "agent_role": agent_role,
            },
        )
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            raise KeyError(task_id)
        return dict(row)

    def list_tasks(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM tasks ORDER BY created_at, task_id").fetchall()
        return [dict(row) for row in rows]

    # ---------- graph manager ----------

    def _dependencies(self, task_id: str) -> list[str]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT depends_on FROM task_dependencies WHERE task_id = ? ORDER BY depends_on",
                (task_id,),
            ).fetchall()
        return [row["depends_on"] for row in rows]

    def _reaches(self, start: str, target: str) -> bool:
        seen: set[str] = set()
        stack = [start]
        with self.db.connect() as conn:
            while stack:
                current = stack.pop()
                if current == target:
                    return True
                if current in seen:
                    continue
                seen.add(current)
                rows = conn.execute(
                    "SELECT depends_on FROM task_dependencies WHERE task_id = ?", (current,)
                ).fetchall()
                stack.extend(row["depends_on"] for row in rows)
        return False

    def add_dependency(self, task_id: str, depends_on: str) -> None:
        with self.db.connect() as conn:
            if not conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone():
                raise KeyError(task_id)
            if not conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (depends_on,)).fetchone():
                raise KeyError(depends_on)
        if task_id == depends_on or self._reaches(depends_on, task_id):
            task = self.get_task(task_id)
            self.events.append(
                "graph.cycle_detected",
                correlation_id=task["correlation_id"],
                task_id=task_id,
                actor="orchestrator",
                detail={"task_id": task_id, "depends_on": depends_on},
            )
            raise ValueError(f"cycle detected: {task_id} depends on {depends_on}")
        with self.db.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO task_dependencies (task_id, depends_on) VALUES (?, ?)",
                (task_id, depends_on),
            )
        self._refresh_graph_state(task_id)
        task = self.get_task(task_id)
        self.events.append(
            "graph.dependency_added",
            correlation_id=task["correlation_id"],
            task_id=task_id,
            actor="operator",
            detail={"depends_on": depends_on, "graph_state": task["graph_state"]},
        )

    def _refresh_graph_state(self, task_id: str) -> None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row or row["graph_state"] in {"RUNNING", "COMPLETED", "FAILED"}:
                return
            deps = [
                r["depends_on"]
                for r in conn.execute(
                    "SELECT depends_on FROM task_dependencies WHERE task_id = ?", (task_id,)
                ).fetchall()
            ]
            if not deps:
                target = "READY"
            else:
                states = [
                    conn.execute("SELECT graph_state FROM tasks WHERE task_id = ?", (d,)).fetchone()
                    for d in deps
                ]
                target = "READY" if all(s and s[0] == "COMPLETED" for s in states) else "BLOCKED"
            if target != row["graph_state"]:
                cursor = conn.execute(
                    "UPDATE tasks SET graph_state = ?, version = version + 1, updated_at = ? "
                    "WHERE task_id = ? AND version = ?",
                    (target, utc_now(), task_id, row["version"]),
                )
                if cursor.rowcount != 1:
                    raise StaleVersionError(
                        f"task {task_id} version {row['version']} no longer current")
                # F-10: graph change and its event are one transaction.
                self.events.append_with_conn(
                    conn, "graph.state_changed",
                    correlation_id=row["correlation_id"], task_id=task_id,
                    actor="orchestrator",
                    detail={"from": row["graph_state"], "to": target},
                )

    def _unblock_dependents(self, completed_task_id: str) -> None:
        # F-02: only tasks that are actually waiting on dependencies may open.
        # Owner-waiting, completed and terminal tasks are never reopened.
        with self.db.connect() as conn:
            dependents = [
                r["task_id"]
                for r in conn.execute(
                    "SELECT t.task_id FROM task_dependencies d "
                    "JOIN tasks t ON t.task_id = d.task_id "
                    "WHERE d.depends_on = ? AND t.graph_state = 'BLOCKED' "
                    "AND t.status IN ('PENDING', 'READY', 'RETRYING')",
                    (completed_task_id,),
                ).fetchall()
            ]
        for task_id in dependents:
            self._refresh_graph_state(task_id)

    def graph(self) -> dict[str, Any]:
        nodes = []
        for task in self.list_tasks():
            nodes.append(
                {
                    "task_id": task["task_id"],
                    "graph_state": task["graph_state"],
                    "execution_status": task["status"],
                    "depends_on": self._dependencies(task["task_id"]),
                    "worker_id": task["worker_id"],
                    "lease_expires_at": task["lease_expires_at"],
                    "attempts": task["attempts"],
                    "correlation_id": task["correlation_id"],
                }
            )
        return {"nodes": nodes, "edges": [
            {"from": dep, "to": node["task_id"], "type": "depends_on"}
            for node in nodes for dep in node["depends_on"]
        ]}

    # ---------- transactional state machine ----------

    def _transition(
        self,
        task_id: str,
        new_status: str,
        *,
        extra: dict[str, Any] | None = None,
        graph_state: str | None = None,
        actor: str = "orchestrator",
        detail: dict[str, Any] | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._transition_in_conn(
                conn, task_id, new_status, extra=extra, graph_state=graph_state,
                actor=actor, detail=detail, expected_version=expected_version)

    def _transition_in_conn(
        self, conn, task_id: str, new_status: str, *,
        extra: dict[str, Any] | None = None,
        graph_state: str | None = None, actor: str = "orchestrator",
        detail: dict[str, Any] | None = None,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """Existing CAS+event operation within a caller-owned transaction.

        Used when artifact, review payload and owner decision must commit
        together. No callback or model runs while this write lock is held.
        """
        if not conn.in_transaction:
            raise ValueError("transition requires an active transaction")
        extra = dict(extra or {})
        if graph_state:
            extra["graph_state"] = graph_state
        bad = set(extra) - EXTRA_COLUMNS
        if bad:
            raise ValueError(f"unsupported extra columns: {bad}")
        row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            raise KeyError(task_id)
        version = row["version"] if expected_version is None else expected_version
        assignments = ["status = ?", "version = version + 1", "updated_at = ?"]
        values: list[Any] = [new_status, utc_now()]
        for column, value in extra.items():
            assignments.append(f"{column} = ?")
            values.append(value)
        values.extend([task_id, version])
        cursor = conn.execute(
            f"UPDATE tasks SET {', '.join(assignments)} WHERE task_id = ? AND version = ?",
            values,
        )
        if cursor.rowcount != 1:
            raise StaleVersionError(
                f"task {task_id} version {version} no longer current")
        updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        # F-10: status change and its journal event are one transaction.
        self.events.append_with_conn(
            conn, "task.transition",
            correlation_id=updated["correlation_id"], task_id=task_id, actor=actor,
            detail={"to": new_status, "graph_state": updated["graph_state"], **(detail or {})},
        )
        return dict(updated)

    # ---------- scheduler / worker ----------

    def claim_next(self, worker_id: str, lease_seconds: int = 30) -> dict[str, Any] | None:
        now = utc_now()
        expiry = _lease_expiry(lease_seconds)
        token = new_id("lease")
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM tasks
                WHERE (graph_state = 'READY' OR (graph_state = 'RUNNING' AND lease_expires_at <= ?))
                  AND status IN ('PENDING','READY','RETRYING','DISPATCHED')
                  AND attempts < max_attempts
                  AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
                ORDER BY priority, created_at, task_id
                LIMIT 1
                """,
                (now, now),
            ).fetchone()
            if not row:
                return None
            expired = row["lease_expires_at"] is not None and row["lease_expires_at"] <= now
            attempt = row["attempts"] + 1
            conn.execute(
                """
                UPDATE tasks
                SET status = 'DISPATCHED', graph_state = 'RUNNING', attempts = ?,
                    worker_id = ?, lease_expires_at = ?, lease_token = ?,
                    version = version + 1, updated_at = ?
                WHERE task_id = ? AND version = ?
                """,
                (attempt, worker_id, expiry, token, utc_now(), row["task_id"], row["version"]),
            )
            updated = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (row["task_id"],)
            ).fetchone()
        self.events.append(
            "graph.lease_expired" if expired else "task.claimed",
            correlation_id=updated["correlation_id"],
            task_id=updated["task_id"],
            actor=worker_id,
            detail={
                "attempt": attempt,
                "worker_id": worker_id,
                "lease_token": token,
                "lease_expires_at": expiry,
                "previous_worker": row["worker_id"],
            },
        )
        return dict(updated)

    def claim_task(self, task_id: str, worker_id: str, lease_seconds: int = 30) -> dict[str, Any] | None:
        """Claim one specific task. Additive to claim_next; same fencing rules."""
        now = utc_now()
        expiry = _lease_expiry(lease_seconds)
        token = new_id("lease")
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                return None
            expired = (
                row["lease_expires_at"] is not None and row["lease_expires_at"] <= now
            )
            # A targeted claim must also be able to recover an abandoned claim
            # (RUNNING with an expired lease), otherwise start_task can never
            # re-dispatch a task whose worker died without a terminal result.
            state_eligible = (
                row["graph_state"] == "READY"
                or (row["graph_state"] == "RUNNING" and expired)
            )
            eligible = (
                state_eligible
                and row["status"] in ("PENDING", "READY", "RETRYING", "DISPATCHED")
                and row["attempts"] < row["max_attempts"]
                and (row["lease_expires_at"] is None or expired)
            )
            if not eligible:
                return None
            attempt = row["attempts"] + 1
            conn.execute(
                """
                UPDATE tasks
                SET status = 'DISPATCHED', graph_state = 'RUNNING', attempts = ?,
                    worker_id = ?, lease_expires_at = ?, lease_token = ?,
                    version = version + 1, updated_at = ?
                WHERE task_id = ? AND version = ?
                """,
                (attempt, worker_id, expiry, token, utc_now(), task_id, row["version"]),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        self.events.append(
            "graph.lease_expired" if expired else "task.claimed",
            correlation_id=updated["correlation_id"],
            task_id=task_id,
            actor=worker_id,
            detail={"attempt": attempt, "worker_id": worker_id, "lease_token": token,
                    "lease_expires_at": expiry, "targeted": True,
                    "previous_worker": row["worker_id"]},
        )
        return dict(updated)

    def process_claimed(self, task: dict[str, Any], worker_id: str, adapter=None) -> dict[str, Any]:
        with self.db.connect() as conn:
            current = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task["task_id"],)).fetchone()
        if (
            not current
            or current["status"] != "DISPATCHED"
            or current["version"] != task["version"]
            or current["worker_id"] != worker_id
            or current["lease_token"] != task["lease_token"]
        ):
            self.events.append(
                "task.already_processed",
                correlation_id=task["correlation_id"],
                task_id=task["task_id"],
                actor=worker_id,
                detail={"reason": "stale_claim_or_duplicate_delivery"},
            )
            return {"task_id": task["task_id"], "status": "ALREADY_PROCESSED"}

        task_id = task["task_id"]
        attempt = task["attempts"]
        correlation_id = task["correlation_id"]
        clear_lease = {"worker_id": None, "lease_expires_at": None, "lease_token": None}

        try:
            self.gate.require("orchestrator", "TASK", task_id, correlation_id=correlation_id, task_id=task_id)
            task_message = self.mail.send(
                "orchestrator",
                "executor",
                "TASK",
                json.loads(task["payload"]),
                correlation_id,
                dedupe_key=f"task-{task_id}-attempt-{attempt}",
            )

            agent_run_id = None
            try:
                if task.get("agent_id"):
                    from .agent_runtime import run_for_task
                    output = run_for_task(self, task, worker_id, task["lease_token"], adapter=adapter)
                    primary = output.artifacts[0]
                    agent_run_id = output.run_id
                    artifact = {
                        "artifact_path": primary["path"],
                        "sha256": primary["verified_sha256"],
                        "canonical_sha256": primary.get("canonical_sha256", ""),
                        "bytes": primary.get("bytes"),
                    }
                else:
                    artifact = self.executor.execute(task, attempt)
            except ExecutorError as exc:
                # Adapter cancellation/stale output is also an ExecutorError.
                # Never recover a claim which the operator already cancelled
                # or which another worker/version now owns.
                live = self.get_task(task_id)
                if (live["status"] != "DISPATCHED"
                        or live["version"] != task["version"]
                        or live["lease_token"] != task["lease_token"]
                        or live["worker_id"] != worker_id):
                    return self._recover_failed_claim(task, worker_id, exc)
                self.mail.complete_cycle(task_message["message_id"], reply_body={"error": str(exc), "attempt": attempt})
                self.events.append(
                    "executor.failed",
                    correlation_id=correlation_id,
                    task_id=task_id,
                    actor=worker_id,
                    detail={"error": str(exc), "attempt": attempt},
                )
                if attempt >= task["max_attempts"]:
                    self._transition(task_id, "DEAD_LETTER", graph_state="FAILED", extra=clear_lease,
                                     detail={"reason": "attempts_exhausted"}, expected_version=task["version"])
                    self._dead_letter(task, "attempts_exhausted")
                    self._notify_reporter(task_id, correlation_id, "DEAD_LETTER", {"reason": "attempts_exhausted"})
                    return {"task_id": task_id, "status": "DEAD_LETTER", "attempts": attempt}
                self._transition(task_id, "RETRYING", graph_state="READY", extra=clear_lease,
                                 detail={"reason": "executor_error", "next_attempt": attempt + 1}, expected_version=task["version"])
                self.events.append(
                    "task.retry_scheduled",
                    correlation_id=correlation_id,
                    task_id=task_id,
                    actor=worker_id,
                    detail={"reason": "executor_error", "next_attempt": attempt + 1},
                )
                return {"task_id": task_id, "status": "RETRYING", "attempts": attempt}

            # P0-C: opt-in integration of P0-A context and P0-B review into the
            # standard lifecycle. Tasks without this flag keep the legacy path.
            try:
                lifecycle_payload = json.loads(task.get("payload") or "{}")
            except (ValueError, TypeError):
                lifecycle_payload = {}
            if lifecycle_payload.get("integrated_review"):
                from .integrated_lifecycle import handle_integrated_review
                return handle_integrated_review(
                    self, task=task, task_message=task_message, artifact=artifact,
                    agent_run_id=agent_run_id, worker_id=worker_id,
                    clear_lease=clear_lease, attempt=attempt,
                )

            self.mail.complete_cycle(task_message["message_id"])
            self._transition(
                task_id,
                "VERIFYING",
                extra={
                    **clear_lease,
                    "artifact_path": artifact["artifact_path"],
                    "artifact_sha256": artifact["sha256"],
                    "canonical_sha256": artifact["canonical_sha256"],
                    "owner": task.get("agent_id") or "executor",
                    "verifier": "verifier",
                    "agent_run_id": agent_run_id,
                },
            )
            self.gate.require("verifier", "REVIEW", artifact["artifact_path"], correlation_id=correlation_id, task_id=task_id)
            verification = self.verifier.verify(
                task_id=task_id,
                artifact_path=artifact["artifact_path"],
                expected_sha256=artifact["sha256"],
                correlation_id=correlation_id,
            )
            review_message = self.mail.send(
                "executor",
                "verifier",
                "REVIEW",
                {"artifact_path": artifact["artifact_path"], "sha256": artifact["sha256"]},
                correlation_id,
                dedupe_key=f"review-{task_id}-attempt-{attempt}",
            )
            self.mail.complete_cycle(review_message["message_id"], reply_body=verification)

            if not verification["ok"]:
                if attempt >= task["max_attempts"]:
                    self._transition(task_id, "DEAD_LETTER", graph_state="FAILED", extra=clear_lease,
                                     detail={"reason": "verification_failed"})
                    self._dead_letter(task, "verification_failed")
                    self._notify_reporter(task_id, correlation_id, "DEAD_LETTER", {"reason": "verification_failed"})
                    return {"task_id": task_id, "status": "DEAD_LETTER", "attempts": attempt}
                self.events.append(
                    "task.retry_scheduled",
                    correlation_id=correlation_id,
                    task_id=task_id,
                    actor=worker_id,
                    detail={"reason": "verification_failed", "next_attempt": attempt + 1},
                )
                self._transition(task_id, "RETRYING", graph_state="READY", extra=clear_lease,
                                 detail={"reason": "verification_failed", "next_attempt": attempt + 1})
                return {"task_id": task_id, "status": "RETRYING", "attempts": attempt}

            # F-01: technical verification is never owner acceptance. The
            # explicit policy lives in the existing lifecycle module.
            from .integrated_lifecycle import finish_legacy_verification
            return finish_legacy_verification(
                self, task=task, artifact=artifact, verification=verification,
                clear_lease=clear_lease, attempt=attempt, worker_id=worker_id,
                correlation_id=correlation_id, agent_run_id=agent_run_id,
            )

        except Exception as exc:
            return self._recover_failed_claim(task, worker_id, exc)

    def _recover_failed_claim(self, task: dict[str, Any], worker_id: str,
                              error: BaseException) -> dict[str, Any]:
        """Recover a claim that failed with an unhandled exception.

        Only a claim that is still active (same status, version and lease token)
        may be recovered. This fencing prevents double execution and guarantees
        that a task already handed to the owner (or completed) is never rewritten.
        """
        task_id = task["task_id"]
        with self.db.connect() as conn:
            current = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        # Record the actual exception even when an earlier lifecycle step has
        # advanced the row and fencing correctly prevents automatic recovery.
        detail = {"reason": "unhandled_execution_error", "error": repr(error)[:300],
                  "attempt": task["attempts"]}
        self.events.append(
            "task.execution_error", correlation_id=task["correlation_id"],
            task_id=task_id, actor=worker_id, detail=detail,
        )
        if (
            not current
            or current["status"] != "DISPATCHED"
            or current["lease_token"] != task["lease_token"]
            or current["version"] != task["version"]
        ):
            self.events.append(
                "task.recovery_skipped",
                correlation_id=task["correlation_id"], task_id=task_id, actor="orchestrator",
                detail={"reason": "claim_no_longer_active"},
            )
            return {"task_id": task_id, "status": "ALREADY_PROCESSED"}

        clear_lease = {"worker_id": None, "lease_expires_at": None, "lease_token": None}
        if task["attempts"] >= task["max_attempts"]:
            self._transition(task_id, "DEAD_LETTER", graph_state="FAILED",
                             extra=clear_lease, detail=detail)
            self._dead_letter(task, "unhandled_execution_error")
            try:
                self._notify_reporter(task_id, task["correlation_id"], "DEAD_LETTER", detail)
            except Exception:
                # A broken reporter must not undo the terminal transition.
                pass
            return {"task_id": task_id, "status": "DEAD_LETTER", "attempts": task["attempts"]}
        self.events.append(
            "task.retry_scheduled", correlation_id=task["correlation_id"],
            task_id=task_id, actor="orchestrator",
            detail={"reason": "unhandled_execution_error", "next_attempt": task["attempts"] + 1},
        )
        self._transition(task_id, "RETRYING", graph_state="READY",
                         extra=clear_lease, detail=detail)
        return {"task_id": task_id, "status": "RETRYING", "attempts": task["attempts"]}

    def reclaim_expired_leases(self, *, exclude_task_ids: set[str] | None = None,
                               now: str | None = None) -> list[dict[str, Any]]:
        """Requeue tasks whose lease expired without a terminal result.

        This is a reaper, not an executor: it never starts a model call. It only
        turns an abandoned DISPATCHED/RUNNING claim into RETRYING/READY (or a
        dead letter when attempts are exhausted), so an existing worker can
        claim it again. Owner decisions and completed tasks are never touched.
        """
        now = now or utc_now()
        excluded = set(exclude_task_ids or ())
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE status = 'DISPATCHED' AND graph_state = 'RUNNING'
                  AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?
                ORDER BY created_at, task_id
                """, (now,),
            ).fetchall()
        cleared_lease = {"worker_id": None, "lease_expires_at": None, "lease_token": None}
        reclaimed = []
        for row in rows:
            item = dict(row)
            if item["task_id"] in excluded:
                continue
            detail = {"reason": "expired_lease", "previous_worker": item["worker_id"]}
            self.events.append(
                "graph.lease_expired", correlation_id=item["correlation_id"],
                task_id=item["task_id"], actor="orchestrator", detail=detail,
            )
            if item["attempts"] >= item["max_attempts"]:
                self._transition(item["task_id"], "DEAD_LETTER", graph_state="FAILED",
                                 extra=cleared_lease, detail=detail)
                self._dead_letter(item, "expired_lease")
            else:
                self._transition(item["task_id"], "RETRYING", graph_state="READY",
                                 extra=cleared_lease, detail=detail)
                self.events.append(
                    "task.retry_scheduled", correlation_id=item["correlation_id"],
                    task_id=item["task_id"], actor="orchestrator",
                    detail={"reason": "expired_lease", "next_attempt": item["attempts"] + 1},
                )
            reclaimed.append({"task_id": item["task_id"], "status": "RETRYING"
                              if item["attempts"] < item["max_attempts"] else "DEAD_LETTER"})
        return reclaimed

    def _notify_reporter(self, task_id: str, correlation_id: str, status: str, body: dict[str, Any]) -> None:
        self.gate.require("orchestrator", "DECISION", task_id, correlation_id=correlation_id, task_id=task_id)
        message = self.mail.send(
            "orchestrator",
            "reporter",
            "DECISION",
            {"task_id": task_id, "status": status, "body": body},
            correlation_id,
            dedupe_key=f"report-{task_id}-{status}",
        )
        self.mail.complete_cycle(message["message_id"])

    def run_once(self, limit: int = 10, worker_id: str = "main", lease_seconds: int = 30) -> list[dict[str, Any]]:
        results = []
        for _ in range(limit):
            task = self.claim_next(worker_id, lease_seconds)
            if task is None:
                break
            results.append(self.process_claimed(task, worker_id))
        return results

    # ---------- dead letter / inspection ----------

    def _dead_letter(self, task: dict[str, Any], reason: str) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO dead_letter
                    (task_id, reason, attempts, correlation_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (task["task_id"], reason, task["attempts"], task["correlation_id"], utc_now()),
            )
        self.events.append(
            "task.dead_letter",
            correlation_id=task["correlation_id"],
            task_id=task["task_id"],
            actor="orchestrator",
            detail={"reason": reason, "attempts": task["attempts"]},
        )

    def verify_task(self, task_id: str) -> dict[str, Any]:
        task = self.get_task(task_id)
        if not task["artifact_path"]:
            return {"ok": False, "reason": "no artifact", "task_id": task_id}
        # F-07: resolve a relative artifact_path against the runtime root so
        # verify_task() does not depend on the current working directory.
        stored = Path(task["artifact_path"])
        resolved = stored if stored.is_absolute() else (self.db.root / stored)
        return self.verifier.verify(
            task_id=task_id,
            artifact_path=str(resolved),
            expected_sha256=task["artifact_sha256"] or "",
            correlation_id=task["correlation_id"],
            owner=task["owner"] or "executor",
            verifier=task["verifier"] or "verifier",
        )

    def show(self, task_id: str) -> dict[str, Any]:
        task = self.get_task(task_id)
        return {
            "task": task,
            "messages": self.mail.list_for_correlation(task["correlation_id"]),
            "events": self.events.for_task(task_id),
            "dead_letter": self.get_dead_letter(task_id),
            "depends_on": self._dependencies(task_id),
        }

    def get_dead_letter(self, task_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM dead_letter WHERE task_id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

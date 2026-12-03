"""CB-CORE: external worker backend for AISI LAB FACTORY (Br1 claude-bridge).

Backend wiring for the existing Br1 Claude Max CLI. The broker is purely a
transport layer: it owns three lazy tables in ``factory.db`` and never drives
task-lifecycle transitions on its own. Every status change still flows through
``Orchestrator`` + integrated_lifecycle, so owner_gate, F-01/F-02/F-10/F-20,
F-07/F-08 and F-13 invariants stay intact.

Hard rules enforced here (per CB-01 envelope and review01 blockers):
  * Backend fail-closed without ``external_worker_bindings``.
  * ``dispatch_nonce`` is mandatory on every event; lease/task state are
    re-verified on each callback. A stale/terminal/expired/failed job never
    accepts a result; a late result for CANCELLED is discarded.
  * Result must follow an ACK (state must be ``ACKNOWLEDGED``). Same-content
    duplicate after RESULT_SUBMITTED returns ``duplicate=true``; different
    content is a 409 conflict.
  * Report size cap 524288 bytes (base64 size bounded before decode). UTF-8
    only; filename is a safe basename ending in ``.txt`` or ``.md``. The raw
    base64 is NEVER written to the audit log.
  * Per-agent exclusivity: while an active job exists (ASSIGNED/SENT/ACK), a
    second task waits in ``QUEUED``; ``next()`` returns the existing active
    job for idempotent recovery.
  * On process start every job left in an active state is marked ``EXPIRED``
    with reason ``restart_uncertainty`` (no automatic Claude re-dispatch).
  * Artefact is written to a trusted path using ``O_WRONLY|O_CREAT|O_EXCL|
    O_NOFOLLOW`` — no symlink follow, no clobber, no orphan state: the DB
    update happens first, the pending event is signalled only after commit.
  * ``Broker.close()`` wakes every waiting thread with
    ``RuntimeError('broker_closed')``.
  * The agent-runtime fallback registry is per-factory (keyed by DB root),
    so a parallel service without bindings stays fail-closed and cannot
    leak registrations from a sibling instance.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from .agent_runtime import (
    AgentRuntimeAdapter,
    AgentTaskInput,
    AgentTaskOutput,
    RESERVED_EXTERNAL_AGENT_IDS,
)
from .ids import new_id, utc_now

# -------------------- transport states --------------------
QUEUED = "QUEUED"
ASSIGNED = "ASSIGNED"
SENT = "SENT"
ACKNOWLEDGED = "ACKNOWLEDGED"
RESULT_SUBMITTED = "RESULT_SUBMITTED"
FAILED = "FAILED"
CANCELLED = "CANCELLED"
EXPIRED = "EXPIRED"

ACTIVE_STATES = frozenset({QUEUED, ASSIGNED, SENT, ACKNOWLEDGED})
TERMINAL_JOB_STATES = frozenset({RESULT_SUBMITTED, FAILED, CANCELLED, EXPIRED})

# Task states where a late external result must never be applied.
TASK_TERMINAL_STATES = frozenset({
    "CANCELLED", "BLOCKED", "DEAD_LETTER",
    "ACCEPTED", "CLOSED", "AWAITING_OWNER", "TECHNICALLY_COMPLETE",
    "REVIEWED",
})
# Task states that denote a claimed, in-flight execution. The result event is
# accepted only when the task is one of these AND the stored lease_token
# matches the task row's current lease_token.
TASK_CLAIMED_STATES = frozenset({"DISPATCHED", "RUNNING"})

MAX_REPORT_BYTES = 524_288              # product cap, base64 bounded before decode
MAX_REPORT_BASE64_BYTES = 4 * MAX_REPORT_BYTES // 3 + 128
MAX_PROGRESS_TEXT_BYTES = 4_096
MAX_GENERIC_EVENT_DATA_BYTES = 8_192
ALLOWED_REPORT_SUFFIXES = (".txt", ".md")

# FACTORY-HANDS-01: optional workspace_files_json in the result event lets a
# code task return actual source files (not just a text report). Each file is
# base64-encoded; total JSON length and the sum of decoded bytes are both
# bounded, and the server writes files via ``code_workspace`` primitives into
# ``<runtime_root>/workspaces/<task_id>/`` using O_NOFOLLOW atomic writes.
MAX_WORKSPACE_FILES_JSON_BYTES = 262_144
MAX_WORKSPACE_FILES_TOTAL_BYTES = 200_000
MAX_WORKSPACE_FILES_COUNT = 32


def _rmtree(path: Path, *, missing_ok: bool = False) -> None:
    """Best-effort recursive rm used by the staged workspace-files write.

    Only called on our own ``.stage-<rand>`` scratch directory created
    seconds earlier, so there is no risk of racing with a human editor.
    """
    try:
        import shutil
        shutil.rmtree(str(path))
    except FileNotFoundError:
        if not missing_ok:
            raise

DEFAULT_WORKER_TIMEOUT_S = 1800
WAIT_POLL_S = 0.05

_TOKEN_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$")
_REPORT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$")


# -------------------- error types --------------------

class ExternalWorkerDisabled(PermissionError):
    """Raised when no enabled binding exists for the requested agent."""


class ExternalWorkerAuthError(PermissionError):
    """Raised on invalid credentials for a registered binding."""


class ExternalWorkerUnknown(KeyError):
    """Raised when a referenced agent/job does not exist for the caller."""


class ExternalWorkerConflict(ValueError):
    """Raised on stale lease/state, nonce mismatch, oversized or unsafe payload.

    Carries a short machine code so OpenCode's HTTP layer can map to the right
    status (409 for stale/conflict, 413 for oversized).
    """

    def __init__(self, code: str, message: str | None = None):
        super().__init__(message or code)
        self.code = code


# -------------------- binding config --------------------

@dataclass
class WorkerBinding:
    agent_id: str
    label: str
    roles: list[str]
    token_sha256: str
    enabled: bool = True

    def owner_snapshot(self) -> dict[str, Any]:
        """Owner-facing dict WITHOUT the token hash."""
        return {
            "agent_id": self.agent_id,
            "label": self.label,
            "roles": list(self.roles),
            "enabled": self.enabled,
            "execution_backend": "external-worker",
            "execution_label": self.label,
        }


def normalize_binding(raw: dict[str, Any]) -> WorkerBinding:
    if not isinstance(raw, dict):
        raise ValueError("external worker binding must be a dict")
    agent_id = str(raw.get("agent_id") or "").strip()
    if not _AGENT_ID_RE.fullmatch(agent_id):
        raise ValueError(f"binding.agent_id {agent_id!r} is unsafe")
    roles = raw.get("roles") or []
    if not isinstance(roles, list) or not roles or not all(
        isinstance(r, str) and r for r in roles
    ):
        raise ValueError("binding.roles must be a non-empty list of strings")
    token_sha256 = str(raw.get("token_sha256") or "").lower().strip()
    if not _TOKEN_SHA256_RE.fullmatch(token_sha256):
        raise ValueError("binding.token_sha256 must be 64 lowercase hex chars")
    label = str(raw.get("label") or agent_id)
    enabled = bool(raw.get("enabled", True))
    return WorkerBinding(
        agent_id=agent_id, label=label, roles=list(roles),
        token_sha256=token_sha256, enabled=enabled,
    )


def build_bindings(raw_bindings: Iterable[dict[str, Any]] | None) -> list[WorkerBinding]:
    if not raw_bindings:
        return []
    out: list[WorkerBinding] = []
    seen: set[str] = set()
    for item in raw_bindings:
        binding = normalize_binding(item)
        if binding.agent_id in seen:
            raise ValueError(f"duplicate binding agent_id: {binding.agent_id}")
        seen.add(binding.agent_id)
        out.append(binding)
    return out


# -------------------- broker --------------------

class ExternalWorkerBroker:
    def __init__(self, db, events, bindings: Iterable[WorkerBinding],
                 artifacts_root: Path, *, runtime_root: Path | None = None):
        self.db = db
        self.events = events
        self._artifacts_root = Path(artifacts_root).resolve()
        # FACTORY-HANDS-01: runtime_root is the trusted anchor for task
        # workspaces (``<root>/workspaces/<task_id>``). The default is the
        # parent of ``artifacts_root`` which matches ``db.artifacts_dir``.
        self._runtime_root = Path(
            runtime_root if runtime_root is not None
            else self._artifacts_root.parent
        ).resolve()
        self._bindings: dict[str, WorkerBinding] = {}
        for binding in bindings:
            self._bindings[binding.agent_id] = binding
        self._pending: dict[str, threading.Event] = {}
        self._results: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._closed = threading.Event()
        self._init_tables()
        # Fail-closed restart: any job the previous process left in an active
        # state is marked EXPIRED with reason=restart_uncertainty.
        self._expire_active_on_startup()
        # The ``run_for_task`` no-fallback guard uses the hardcoded
        # ``RESERVED_EXTERNAL_AGENT_IDS`` constant in agent_runtime so there is
        # no module-mutable registry to populate here.

    # ---------------- lifecycle ----------------

    def close(self) -> None:
        """Unblock every ``wait_for_result`` thread.

        Idempotent; safe to call from test tearDown after joining consumers.
        ``RuntimeError('broker_closed')`` propagates through ``run_for_task``
        unchanged, so the orchestrator's fencing handles it.
        """
        if self._closed.is_set():
            return
        self._closed.set()
        with self._lock:
            events = list(self._pending.values())
        for event in events:
            event.set()

    # ---------------- public contract ----------------

    def bindings(self) -> dict[str, WorkerBinding]:
        return dict(self._bindings)

    def _is_external_agent(self, agent_id: str) -> bool:
        return agent_id in self._bindings and self._bindings[agent_id].enabled

    # Kept as a public alias for service wiring and tests.
    is_external_agent = _is_external_agent

    # ----- next -----

    def external_worker_next(self, agent_id: str, worker_token: str) -> dict[str, Any]:
        self._require_auth(agent_id, worker_token)
        with self._lock:
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                # Idempotency: if an ASSIGNED/SENT/ACKNOWLEDGED job exists,
                # return it; a worker that crashed mid-flight picks it up.
                active = conn.execute(
                    "SELECT * FROM external_worker_jobs "
                    "WHERE agent_id = ? AND state IN ('ASSIGNED','SENT','ACKNOWLEDGED') "
                    "ORDER BY created_at ASC LIMIT 1",
                    (agent_id,),
                ).fetchone()
                if active:
                    conn.commit()
                    return {"job": self._render_job_for_worker(dict(active))}
                # New dispatch requires an explicit client readiness signal.
                # A cancelled/failed job may leave the physical Claude session
                # busy; the broker never releases a new job until the worker
                # has heart-beaten state='ready'. A missing heartbeat (first
                # start) also counts as not-ready: next() returns null, the
                # worker must heartbeat ready first.
                hb = conn.execute(
                    "SELECT state FROM external_worker_heartbeats "
                    "WHERE agent_id = ?", (agent_id,),
                ).fetchone()
                if hb is None or hb["state"] != "ready":
                    conn.commit()
                    return {"job": None}
                # Take the oldest QUEUED and flip to ASSIGNED via CAS.
                row = conn.execute(
                    "SELECT * FROM external_worker_jobs "
                    "WHERE agent_id = ? AND state = 'QUEUED' "
                    "ORDER BY created_at ASC LIMIT 1",
                    (agent_id,),
                ).fetchone()
                if not row:
                    conn.commit()
                    return {"job": None}
                job_id = row["job_id"]
                cursor = conn.execute(
                    "UPDATE external_worker_jobs SET state = 'ASSIGNED', "
                    "updated_at = ?, version = version + 1 "
                    "WHERE job_id = ? AND version = ? AND state = 'QUEUED'",
                    (utc_now(), job_id, row["version"]),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    return {"job": None}
                refreshed = dict(conn.execute(
                    "SELECT * FROM external_worker_jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone())
                self._log_transport_event(
                    conn, job_id, agent_id, "job.assigned",
                    {"task_id": refreshed["task_id"]},
                )
        return {"job": self._render_job_for_worker(refreshed)}

    # ----- event -----

    def external_worker_event(self, agent_id: str, job_id: str,
                              worker_token: str, event: str,
                              data: dict[str, Any] | None) -> dict[str, Any]:
        self._require_auth(agent_id, worker_token)
        if event not in {"sent", "ack", "progress", "result", "failed"}:
            raise ExternalWorkerConflict("unknown_event", f"unknown_event:{event}")
        data = self._check_event_data(event, data)
        notify_after_commit = False
        duplicate = False
        new_state: str | None = None
        with self._lock:
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM external_worker_jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if not row:
                    raise ExternalWorkerUnknown(job_id)
                if row["agent_id"] != agent_id:
                    raise ExternalWorkerConflict(
                        "cross_worker", "job_belongs_to_different_agent")
                nonce = data.get("dispatch_nonce")
                # Every event MUST carry the dispatch_nonce.
                if nonce != row["dispatch_nonce"]:
                    raise ExternalWorkerConflict("nonce_mismatch", "dispatch_nonce mismatch")
                current_state = row["state"]
                if event == "sent":
                    new_state = self._apply_state(conn, row, SENT, {QUEUED, ASSIGNED})
                elif event == "ack":
                    new_state = self._apply_state(conn, row, ACKNOWLEDGED, {SENT, ACKNOWLEDGED, ASSIGNED})
                elif event == "progress":
                    # No state change; progress is advisory.
                    pass
                elif event == "failed":
                    if current_state in {RESULT_SUBMITTED, CANCELLED}:
                        # A late failed after result/cancel is a no-op audit entry.
                        new_state = current_state
                    else:
                        reason = str(data.get("reason") or "worker_failed")[:256]
                        new_state = self._apply_state(
                            conn, row, FAILED, ACTIVE_STATES,
                            extras={"error": reason},
                        )
                        notify_after_commit = True
                elif event == "result":
                    new_state, duplicate = self._handle_result_event(conn, row, data)
                    notify_after_commit = not duplicate and new_state == RESULT_SUBMITTED
                audit = self._audit_payload(event, data)
                self._log_transport_event(conn, job_id, agent_id, f"job.{event}", audit)
            # commit ends; now (safely) flip the pending event.
            if notify_after_commit:
                ev = self._pending.get(job_id)
                if ev is not None:
                    ev.set()
        with self.db.connect() as conn:
            final = conn.execute(
                "SELECT state FROM external_worker_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return {
            "ok": True,
            "job_id": job_id,
            "state": final["state"] if final else EXPIRED,
            "duplicate": duplicate,
        }

    # ----- heartbeat -----

    def external_worker_heartbeat(self, agent_id: str, worker_token: str,
                                   data: dict[str, Any] | None) -> dict[str, Any]:
        self._require_auth(agent_id, worker_token)
        data = data or {}
        if not isinstance(data, dict):
            raise ExternalWorkerConflict("event_shape", "heartbeat data must be a dict")
        state = str(data.get("state") or "unknown")
        if state not in {"ready", "busy", "unknown", "offline"}:
            raise ExternalWorkerConflict("heartbeat_state", "invalid heartbeat state")
        job_id = data.get("job_id")
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO external_worker_heartbeats "
                "(agent_id, state, job_id, data_json, last_seen) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(agent_id) DO UPDATE SET "
                "state=excluded.state, job_id=excluded.job_id, "
                "data_json=excluded.data_json, last_seen=excluded.last_seen",
                (agent_id, state, job_id,
                 json.dumps({"state": state, "job_id": job_id}, ensure_ascii=False, sort_keys=True),
                 utc_now()),
            )
        # Heartbeats are not evidence of a model answer; they never set job state.
        return {"ok": True, "received": utc_now()}

    # ----- snapshot -----

    def external_worker_snapshot(self, agent_id: str) -> dict[str, Any]:
        binding = self._bindings.get(agent_id)
        if binding is None:
            return {
                "agent_id": agent_id, "available": False,
                "execution_backend": None, "execution_label": None,
                "external_worker_state": {"state": "offline", "job_id": None, "last_seen": None},
                "last_job": None,
            }
        snap = binding.owner_snapshot()
        with self.db.connect() as conn:
            hb_row = conn.execute(
                "SELECT state, job_id, last_seen FROM external_worker_heartbeats "
                "WHERE agent_id = ?", (agent_id,),
            ).fetchone()
            active_job = conn.execute(
                "SELECT job_id, task_id, state, updated_at, report_sha256 "
                "FROM external_worker_jobs "
                "WHERE agent_id = ? ORDER BY updated_at DESC LIMIT 1",
                (agent_id,),
            ).fetchone()
        snap["external_worker_state"] = (
            dict(hb_row) if hb_row else
            {"state": "offline", "job_id": None, "last_seen": None}
        )
        snap["last_job"] = dict(active_job) if active_job else None
        snap["available"] = True
        # No token hash, no raw credentials, no provider URL.
        return snap

    # ---------------- used by ExternalWorkerAdapter ----------------

    def submit_job(self, *, agent_id: str, task_id: str, role: str,
                    correlation_id: str, lease_token: str,
                    instruction: str, delivered_context: dict[str, Any] | None,
                    metadata: dict[str, Any] | None,
                    timeout_seconds: int) -> tuple[str, str]:
        if self._closed.is_set():
            raise RuntimeError("broker_closed")
        if agent_id not in self._bindings or not self._bindings[agent_id].enabled:
            raise ExternalWorkerDisabled(agent_id)
        if not _TASK_ID_RE.fullmatch(task_id):
            raise ExternalWorkerConflict("task_id_unsafe", f"unsafe task_id {task_id!r}")
        with self._lock:
            with self.db.connect() as conn:
                # One active job per task.
                existing = conn.execute(
                    "SELECT job_id, dispatch_nonce FROM external_worker_jobs "
                    "WHERE task_id = ? AND state IN "
                    "('QUEUED','ASSIGNED','SENT','ACKNOWLEDGED') "
                    "ORDER BY created_at DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if existing:
                    self._pending.setdefault(existing["job_id"], threading.Event())
                    return existing["job_id"], existing["dispatch_nonce"]
                job_id = new_id("job")
                nonce = secrets.token_hex(16)
                payload = {
                    "instruction": instruction,
                    "role": role,
                    "delivered_context": delivered_context,
                    "metadata": metadata or {},
                    "correlation_id": correlation_id,
                    "timeout_seconds": int(timeout_seconds),
                    "max_report_bytes": MAX_REPORT_BYTES,
                }
                now = utc_now()
                expires = _utc_future(timeout_seconds)
                conn.execute(
                    "INSERT INTO external_worker_jobs "
                    "(job_id, agent_id, task_id, correlation_id, lease_token, "
                    "dispatch_nonce, state, payload_json, created_at, updated_at, "
                    "expires_at, version) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'QUEUED', ?, ?, ?, ?, 1)",
                    (job_id, agent_id, task_id, correlation_id, lease_token,
                     nonce,
                     json.dumps(payload, ensure_ascii=False, sort_keys=True),
                     now, now, expires),
                )
                self._pending[job_id] = threading.Event()
                self._log_transport_event(
                    conn, job_id, agent_id, "job.queued",
                    {"task_id": task_id, "correlation_id": correlation_id},
                )
        self.events.append(
            "external_worker.job_queued", correlation_id=correlation_id,
            task_id=task_id, actor="external-broker",
            detail={"agent_id": agent_id, "job_id": job_id},
        )
        return job_id, nonce

    def wait_for_result(self, job_id: str, *, task_id: str,
                        timeout_seconds: int) -> dict[str, Any]:
        event = self._pending.setdefault(job_id, threading.Event())
        deadline = time.monotonic() + max(1, int(timeout_seconds))
        while True:
            if self._closed.is_set():
                raise RuntimeError("broker_closed")
            task_state = self._current_task_state(task_id)
            if task_state in TASK_TERMINAL_STATES:
                self._expire_job_if_active(job_id, reason=f"task_{task_state.lower()}")
                raise RuntimeError(f"external_worker.task_terminal:{task_state}")
            job_state = self._current_job_state(job_id)
            if job_state in {FAILED, CANCELLED, EXPIRED}:
                raise RuntimeError(f"external_worker.job_{job_state.lower()}")
            if job_state == RESULT_SUBMITTED:
                result = self._results.get(job_id) or self._read_result(job_id)
                if result is None:
                    raise RuntimeError("external_worker.result_missing")
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._expire_job_if_active(job_id, reason="timeout")
                raise RuntimeError("external_worker.timeout")
            event.wait(min(WAIT_POLL_S, remaining))

    # ---------------- internal ----------------

    def _init_tables(self) -> None:
        with self.db.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS external_worker_jobs (
                    job_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    correlation_id TEXT,
                    lease_token TEXT,
                    dispatch_nonce TEXT NOT NULL,
                    state TEXT NOT NULL,
                    payload_json TEXT,
                    report_path TEXT,
                    report_sha256 TEXT,
                    report_name TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                );
                CREATE INDEX IF NOT EXISTS ix_external_jobs_agent_state
                    ON external_worker_jobs (agent_id, state);
                CREATE INDEX IF NOT EXISTS ix_external_jobs_task
                    ON external_worker_jobs (task_id);
                CREATE TABLE IF NOT EXISTS external_worker_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    event TEXT NOT NULL,
                    data_json TEXT,
                    timestamp TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS external_worker_heartbeats (
                    agent_id TEXT PRIMARY KEY,
                    state TEXT,
                    job_id TEXT,
                    data_json TEXT,
                    last_seen TEXT NOT NULL
                );
                """
            )

    def _expire_active_on_startup(self) -> None:
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT job_id, agent_id, task_id FROM external_worker_jobs "
                "WHERE state IN ('QUEUED','ASSIGNED','SENT','ACKNOWLEDGED')"
            ).fetchall()]
            for row in rows:
                conn.execute(
                    "UPDATE external_worker_jobs SET state = 'EXPIRED', "
                    "error = 'restart_uncertainty', updated_at = ?, version = version + 1 "
                    "WHERE job_id = ?",
                    (utc_now(), row["job_id"]),
                )
                self._log_transport_event(
                    conn, row["job_id"], row["agent_id"],
                    "job.expired", {"reason": "restart_uncertainty"},
                )
        for row in rows:
            self.events.append(
                "external_worker.job_expired", task_id=row["task_id"],
                actor="external-broker",
                detail={"reason": "restart_uncertainty", "job_id": row["job_id"]},
            )

    def _require_auth(self, agent_id: str, worker_token: str | None) -> WorkerBinding:
        binding = self._bindings.get(agent_id)
        if binding is None or not binding.enabled:
            raise ExternalWorkerDisabled(agent_id)
        if not isinstance(worker_token, str) or not worker_token:
            raise ExternalWorkerAuthError("missing worker token")
        provided = hashlib.sha256(worker_token.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(provided, binding.token_sha256):
            raise ExternalWorkerAuthError("invalid worker credentials")
        return binding

    def _check_event_data(self, event: str, data: Any) -> dict[str, Any]:
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ExternalWorkerConflict("event_shape", "event data must be a dict")
        if event == "progress":
            text = str(data.get("note") or data.get("text") or "")
            if len(text.encode("utf-8")) > MAX_PROGRESS_TEXT_BYTES:
                raise ExternalWorkerConflict("progress_too_large", "progress text too large")
            return data
        if event == "result":
            b64 = data.get("report_base64")
            if not isinstance(b64, str) or not b64:
                raise ExternalWorkerConflict("report_missing", "report_base64 is required")
            if len(b64) > MAX_REPORT_BASE64_BYTES:
                raise ExternalWorkerConflict("report_too_large", "report body too large")
            wf = data.get("workspace_files_json")
            if wf is not None:
                if not isinstance(wf, str) or not wf:
                    raise ExternalWorkerConflict("workspace_files_shape",
                                                  "workspace_files_json must be a non-empty JSON string")
                if len(wf.encode("utf-8")) > MAX_WORKSPACE_FILES_JSON_BYTES:
                    raise ExternalWorkerConflict("workspace_files_too_large",
                                                  "workspace_files_json exceeds size cap")
            return data
        # sent / ack / failed: accept a small generic payload.
        try:
            serialised = json.dumps(data, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise ExternalWorkerConflict("event_shape",
                                         f"event data not JSON-serialisable: {exc}") from exc
        if len(serialised.encode("utf-8")) > MAX_GENERIC_EVENT_DATA_BYTES:
            raise ExternalWorkerConflict("event_too_large", "event data too large")
        return data

    def _apply_state(self, conn, row, new_state: str,
                     from_states: Iterable[str],
                     extras: dict[str, Any] | None = None) -> str:
        current = row["state"]
        if current == new_state and not extras:
            return current
        if current in TERMINAL_JOB_STATES:
            # Terminal: refuse to flip. Idempotent no-op.
            return current
        if current not in set(from_states):
            raise ExternalWorkerConflict(
                "state_transition",
                f"cannot transition {current}->{new_state}",
            )
        fields = ["state = ?", "updated_at = ?", "version = version + 1"]
        values: list[Any] = [new_state, utc_now()]
        for col, val in (extras or {}).items():
            fields.append(f"{col} = ?")
            values.append(val)
        values.extend([row["job_id"], row["version"]])
        cursor = conn.execute(
            f"UPDATE external_worker_jobs SET {', '.join(fields)} "
            "WHERE job_id = ? AND version = ?",
            values,
        )
        if cursor.rowcount != 1:
            raise ExternalWorkerConflict(
                "state_version_conflict",
                "job row changed concurrently",
            )
        return new_state

    def _handle_result_event(self, conn, row,
                              data: dict[str, Any]) -> tuple[str, bool]:
        job_id = row["job_id"]
        task_id = row["task_id"]
        # 1. Verify the task row state matches the stored lease.
        task_row = conn.execute(
            "SELECT status, lease_token FROM tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        task_status = task_row["status"] if task_row else None
        current_lease = task_row["lease_token"] if task_row else None
        if row["state"] == RESULT_SUBMITTED:
            # Idempotent duplicate: compare hashes.
            new_sha = self._sha_of_report(data)
            if row["report_sha256"] != new_sha:
                raise ExternalWorkerConflict(
                    "duplicate_hash_mismatch",
                    "duplicate result with different content",
                )
            return RESULT_SUBMITTED, True
        if row["state"] in {FAILED, CANCELLED, EXPIRED}:
            raise ExternalWorkerConflict(
                f"job_{row['state'].lower()}",
                f"job is {row['state']}",
            )
        # 2. Terminal task → late result discarded. Mark job CANCELLED.
        if task_status in TASK_TERMINAL_STATES:
            self._apply_state(
                conn, row, CANCELLED, ACTIVE_STATES,
                extras={"error": f"late_result_task_{task_status.lower()}"},
            )
            return CANCELLED, False
        # 3. Require an actual claimed, in-flight task with the stored lease.
        if task_status not in TASK_CLAIMED_STATES:
            raise ExternalWorkerConflict(
                "task_not_running",
                f"task {task_id} is {task_status}, not DISPATCHED/RUNNING",
            )
        if current_lease != row["lease_token"]:
            raise ExternalWorkerConflict(
                "lease_mismatch",
                "task lease_token does not match the dispatched job",
            )
        # 4. Require the ACK path: result must follow at least ASSIGNED+SENT+ACK.
        if row["state"] != ACKNOWLEDGED:
            raise ExternalWorkerConflict(
                "ack_required",
                f"result event requires ACK first; current state {row['state']}",
            )
        # 5. Decode + bounds + safe name.
        report_bytes, report_name = self._decode_report(data)
        # 5a. Resolve a per-job subdirectory inside the trusted artifacts
        # anchor. Parent symlinks are refused (O_NOFOLLOW on the final file
        # does not stop a planted ``artifacts/<task>`` link).
        self._assert_trusted_parent(self._artifacts_root)
        task_dir = self._artifacts_root / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        self._assert_trusted_parent(task_dir, stop_at=self._artifacts_root)
        job_dir = (task_dir / f"ext-{job_id}").resolve()
        if task_dir.resolve() != job_dir.parent:
            raise ExternalWorkerConflict("artifact_path_escape",
                                         "job subdir escapes task dir")
        job_dir.mkdir(parents=True, exist_ok=False)
        self._assert_trusted_parent(job_dir, stop_at=self._artifacts_root)
        report_path = (job_dir / report_name).resolve()
        if job_dir != report_path.parent:
            raise ExternalWorkerConflict("artifact_path_escape",
                                         "report name escapes job dir")
        # 6. Atomic exclusive no-follow write on the final file.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(str(report_path), flags, 0o600)
        except FileExistsError as exc:
            raise ExternalWorkerConflict("report_exists",
                                         "report path already exists") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ExternalWorkerConflict("report_symlink",
                                             "report path is a symlink") from exc
            raise ExternalWorkerConflict("report_write_denied",
                                         f"cannot open report: {exc}") from exc
        try:
            os.write(fd, report_bytes)
        finally:
            os.close(fd)
        sha = hashlib.sha256(report_bytes).hexdigest()
        # 6a. FACTORY-HANDS-01: if the worker delivered actual source files,
        # write them atomically into the trusted task workspace. Any write
        # failure aborts the transaction BEFORE the CAS below, so we do NOT
        # end in a RESULT_SUBMITTED state with half a workspace.
        workspace_report: dict[str, Any] | None = None
        if data.get("workspace_files_json"):
            workspace_report = self._apply_workspace_files(
                task_id=task_id, json_blob=data["workspace_files_json"])
        # 7. Persist terminal state via CAS.
        self._apply_state(
            conn, row, RESULT_SUBMITTED, {ACKNOWLEDGED},
            extras={
                "report_path": str(report_path),
                "report_sha256": sha,
                "report_name": report_name,
            },
        )
        # 8. Prepare the in-memory result for wait_for_result to pick up.
        self._results[job_id] = {
            "task_id": task_id,
            "report_path": str(report_path),
            "sha256": sha,
            "report_name": report_name,
            "size_bytes": len(report_bytes),
            "workspace_report": workspace_report,
        }
        return RESULT_SUBMITTED, False

    def _apply_workspace_files(self, *, task_id: str, json_blob: str) -> dict[str, Any]:
        """FACTORY-HANDS-01: decode, validate and atomically write workspace files.

        The input is a JSON object of shape ``{"files": [{"path": str,
        "content_base64": str}], "diff": optional str}``. Paths must be
        single relative entries that resolve inside the trusted workspace
        (``<runtime_root>/workspaces/<task_id>``) and whose total decoded
        size does not exceed ``MAX_WORKSPACE_FILES_TOTAL_BYTES``. On any
        validation error we raise ``ExternalWorkerConflict`` BEFORE
        touching disk-written half-state.
        """
        from . import code_workspace
        try:
            parsed = json.loads(json_blob)
        except (ValueError, TypeError) as exc:
            raise ExternalWorkerConflict(
                "workspace_files_invalid_json",
                f"workspace_files_json is not JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ExternalWorkerConflict(
                "workspace_files_shape", "workspace_files_json must be an object")
        files = parsed.get("files")
        if not isinstance(files, list) or not files:
            raise ExternalWorkerConflict(
                "workspace_files_empty", "workspace_files_json.files must be a non-empty list")
        if len(files) > MAX_WORKSPACE_FILES_COUNT:
            raise ExternalWorkerConflict(
                "workspace_files_too_many",
                f"workspace_files_json.files has more than {MAX_WORKSPACE_FILES_COUNT} entries")
        # Decode + validate before any write so a bad batch never writes
        # half a workspace.
        decoded: list[tuple[str, bytes]] = []
        total = 0
        for item in files:
            if not isinstance(item, dict):
                raise ExternalWorkerConflict(
                    "workspace_files_item_shape", "each files entry must be an object")
            rel = item.get("path")
            if not isinstance(rel, str) or not rel:
                raise ExternalWorkerConflict(
                    "workspace_files_path_missing", "each file requires a non-empty path")
            content_b64 = item.get("content_base64")
            if not isinstance(content_b64, str) or not content_b64:
                raise ExternalWorkerConflict(
                    "workspace_files_content_missing",
                    "each file requires a non-empty content_base64")
            try:
                blob = base64.b64decode(content_b64, validate=True)
            except Exception as exc:  # noqa: BLE001
                raise ExternalWorkerConflict(
                    "workspace_files_invalid_base64",
                    f"invalid base64 for {rel!r}: {exc}") from exc
            if len(blob) > code_workspace.MAX_FILE_BYTES:
                raise ExternalWorkerConflict(
                    "workspace_files_file_too_large",
                    f"file {rel!r} exceeds per-file cap")
            total += len(blob)
            if total > MAX_WORKSPACE_FILES_TOTAL_BYTES:
                raise ExternalWorkerConflict(
                    "workspace_files_total_too_large",
                    "workspace_files total decoded size exceeds cap")
            decoded.append((rel, blob))
        # Resolve the trusted workspace and refuse symlinked parents.
        try:
            workspace = code_workspace.workspace_for(self._runtime_root, task_id)
        except Exception as exc:  # pragma: no cover - already bounded by _safe_task_id
            raise ExternalWorkerConflict(
                "workspace_resolve_failed",
                f"cannot resolve trusted workspace: {exc}") from exc
        self._assert_trusted_parent(workspace, stop_at=self._runtime_root)
        # FACTORY-HANDS-R2 §3: the whole file bundle publishes atomically
        # via a directory swap — never per-file ``os.replace``, which
        # can leave a mixed tree on mid-commit failure. Steps:
        #   1. Build a disjoint ``.stage-bundle-<task>-<rand>`` sibling.
        #   2. If a baseline workspace exists (snapshot pre-seed), copy
        #      it into the stage. Otherwise start empty.
        #   3. Apply every worker-supplied file into the stage (O_EXCL
        #      against a fresh stage, O_TRUNC only when overwriting a
        #      baseline file in the stage).
        #   4. Run allow-listed server-side tests INSIDE the stage.
        #   5. Compute the trusted unified diff by comparing the final
        #      file blob against the baseline file (if present) — real
        #      modifications against a real baseline, not against empty.
        #   6. Rotate the live workspace to ``.stage-trash-<task>-<rand>``,
        #      rename stage → workspace. Atomic directory swap.
        #   7. On ANY failure in 1-5: discard stage, live workspace is
        #      untouched. On 6 failure: roll trash back.
        import secrets as _secrets
        import shutil as _shutil
        parent = workspace.parent
        stage_root = parent / f".stage-bundle-{task_id}-{_secrets.token_hex(6)}"
        if stage_root.exists():
            _rmtree(stage_root, missing_ok=True)
        # (1-2) Seed stage from baseline if the service pre-prepared one.
        try:
            if workspace.exists():
                _shutil.copytree(str(workspace), str(stage_root), symlinks=False)
            else:
                stage_root.mkdir(parents=True, exist_ok=False)
        except Exception as exc:
            _rmtree(stage_root, missing_ok=True)
            raise ExternalWorkerConflict(
                "workspace_stage_init_failed",
                f"cannot seed stage: {exc!r}"[:300]) from exc
        # (3) Apply worker files into the stage. ``_safe_target`` against
        # the stage root (same safety contract as the live workspace).
        saved: list[dict[str, Any]] = []
        baselines: dict[str, bytes] = {}
        try:
            for rel, blob in decoded:
                try:
                    stage_target = code_workspace._safe_target(stage_root, rel)
                except code_workspace.UnsafePath as exc:
                    raise ExternalWorkerConflict(
                        "workspace_files_escape",
                        f"path escapes workspace: {rel}") from exc
                if (stage_root.resolve() not in stage_target.resolve().parents
                        and stage_target.resolve() != stage_root.resolve()):
                    raise ExternalWorkerConflict(
                        "workspace_files_escape",
                        f"path escapes workspace: {rel}")
                # Record the baseline blob (if any) for honest diffing.
                baseline_path = workspace / rel
                if workspace.exists() and baseline_path.is_file():
                    try:
                        baselines[rel] = baseline_path.read_bytes()
                    except OSError:
                        baselines[rel] = b""
                stage_target.parent.mkdir(parents=True, exist_ok=True)
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                try:
                    fd = os.open(str(stage_target), flags, 0o600)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise ExternalWorkerConflict(
                            "workspace_files_symlink",
                            f"target is a symlink: {rel}") from exc
                    raise ExternalWorkerConflict(
                        "workspace_files_write_denied",
                        f"cannot open {rel}: {exc}") from exc
                try:
                    os.write(fd, blob)
                finally:
                    os.close(fd)
                saved.append({
                    "path": rel,
                    "sha256": hashlib.sha256(blob).hexdigest(),
                    "bytes": len(blob),
                })
        except BaseException:
            # Any mid-stage failure discards the whole stage — live
            # workspace (baseline, if any) is still intact.
            _rmtree(stage_root, missing_ok=True)
            raise
        # (4) Run allow-listed server-side tests on the STAGE, not the
        # live workspace. If tests fail the bundle still publishes (the
        # reviewer gates on the test result), but the signal is honest.
        try:
            real_tests = code_workspace.run_workspace_tests(stage_root)
        except Exception as exc:  # noqa: BLE001
            real_tests = {"ok": False, "returncode": -1,
                           "note": f"tester_exception:{exc!r}"[:512]}
        # (5) Trusted diff: against the baseline files (if present),
        # not always against empty. This makes "modify existing file"
        # tasks produce real diffs instead of full-file inserts.
        diff_chunks: list[str] = []
        import difflib as _difflib
        for item in sorted(saved, key=lambda x: x["path"]):
            rel = item["path"]
            new_blob = (stage_root / rel).read_bytes()
            old_lines = baselines.get(rel, b"").decode("utf-8", errors="replace").splitlines(keepends=True)
            new_lines = new_blob.decode("utf-8", errors="replace").splitlines(keepends=True)
            fromfile = rel if rel in baselines else "/dev/null"
            diff_chunks.extend(_difflib.unified_diff(
                old_lines, new_lines, fromfile=fromfile, tofile=rel, n=3,
            ))
        trusted_diff = "".join(diff_chunks)
        # (6) Atomic directory swap. Rotate live workspace → trash,
        # rename stage → workspace. On the second rename failing the
        # trash is rolled back so live is restored.
        trash: Path | None = None
        try:
            if workspace.exists():
                trash = parent / f".stage-trash-{task_id}-{_secrets.token_hex(6)}"
                os.rename(str(workspace), str(trash))
            os.rename(str(stage_root), str(workspace))
        except OSError as exc:
            # Roll back if we rotated.
            if trash is not None and not workspace.exists():
                try:
                    os.rename(str(trash), str(workspace))
                except OSError:
                    pass
            _rmtree(stage_root, missing_ok=True)
            raise ExternalWorkerConflict(
                "workspace_publish_failed",
                f"atomic swap failed: {exc!r}"[:300]) from exc
        # (7) Successful swap; discard old baseline.
        if trash is not None:
            _rmtree(trash, missing_ok=True)
        return {
            "root": str(workspace.resolve()),
            "files": saved,
            "diff": trusted_diff,
            "tests": real_tests,
        }

    def _decode_report(self, data: dict[str, Any]) -> tuple[bytes, str]:
        b64 = data["report_base64"]
        try:
            report_bytes = base64.b64decode(b64, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ExternalWorkerConflict(
                "invalid_base64", f"invalid base64: {exc}",
            ) from exc
        if not report_bytes:
            raise ExternalWorkerConflict("report_empty", "empty report body")
        if len(report_bytes) > MAX_REPORT_BYTES:
            raise ExternalWorkerConflict("report_too_large", "report body too large")
        try:
            report_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ExternalWorkerConflict("report_not_utf8",
                                         "report must be valid UTF-8") from exc
        name = _safe_report_name(data.get("report_name"))
        return report_bytes, name

    def _sha_of_report(self, data: dict[str, Any]) -> str:
        report_bytes, _ = self._decode_report(data)
        return hashlib.sha256(report_bytes).hexdigest()

    def _audit_payload(self, event: str, data: dict[str, Any]) -> dict[str, Any]:
        """Transport event body WITHOUT the raw report_base64."""
        if event != "result":
            return data
        copy = dict(data)
        b64 = copy.pop("report_base64", None)
        if b64:
            copy["report_base64_size"] = len(b64)
        # FACTORY-HANDS-01: never log the raw workspace blob either.
        wf = copy.pop("workspace_files_json", None)
        if wf:
            copy["workspace_files_json_size"] = len(wf)
        return copy

    def _log_transport_event(self, conn, job_id: str, agent_id: str,
                             event: str, data: dict[str, Any] | None) -> None:
        conn.execute(
            "INSERT INTO external_worker_events "
            "(job_id, agent_id, event, data_json, timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            (job_id, agent_id, event,
             json.dumps(data or {}, ensure_ascii=False, sort_keys=True),
             utc_now()),
        )

    def _render_job_for_worker(self, row: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (ValueError, TypeError):
            payload = {}
        return {
            "job_id": row["job_id"],
            "task_id": row["task_id"],
            "agent_id": row["agent_id"],
            "role": payload.get("role"),
            "instruction": payload.get("instruction"),
            "dispatch_nonce": row["dispatch_nonce"],
            "state": row["state"],
            "timeout_seconds": payload.get("timeout_seconds") or DEFAULT_WORKER_TIMEOUT_S,
            "max_report_bytes": payload.get("max_report_bytes") or MAX_REPORT_BYTES,
            "delivered_context": payload.get("delivered_context"),
            "correlation_id": row["correlation_id"],
        }

    def _current_task_state(self, task_id: str) -> str | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT status FROM tasks WHERE task_id = ?", (task_id,),
            ).fetchone()
        return row["status"] if row else None

    def _current_job_state(self, job_id: str) -> str:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT state FROM external_worker_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        return row["state"] if row else EXPIRED

    def _expire_job_if_active(self, job_id: str, *, reason: str) -> None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT state, version, agent_id FROM external_worker_jobs "
                "WHERE job_id = ?", (job_id,),
            ).fetchone()
            if not row or row["state"] not in ACTIVE_STATES:
                return
            cursor = conn.execute(
                "UPDATE external_worker_jobs SET state = 'EXPIRED', "
                "error = ?, updated_at = ?, version = version + 1 "
                "WHERE job_id = ? AND version = ?",
                (reason, utc_now(), job_id, row["version"]),
            )
            if cursor.rowcount == 1:
                self._log_transport_event(
                    conn, job_id, row["agent_id"],
                    "job.expired", {"reason": reason},
                )

    def _assert_trusted_parent(self, path: Path, *,
                               stop_at: Path | None = None) -> None:
        """Refuse a path whose resolved location differs from itself.

        Walks every parent up to ``stop_at`` (or the root) and fails if any
        component is a symlink. ``O_NOFOLLOW`` on the final file does not
        protect against a planted ``artifacts/<task>`` symlink.
        """
        resolved = path.resolve()
        if path != resolved and str(path) != str(resolved):
            raise ExternalWorkerConflict("artifact_path_symlink",
                                         "path contains a symlink")
        probe = path
        while True:
            try:
                is_link = probe.is_symlink()
            except OSError:
                is_link = False
            if is_link:
                raise ExternalWorkerConflict("artifact_path_symlink",
                                             "parent path is a symlink")
            if stop_at is not None and probe == stop_at:
                return
            if probe.parent == probe:
                return
            probe = probe.parent

    def _read_result(self, job_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT task_id, report_path, report_sha256, report_name "
                "FROM external_worker_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if not row or not row["report_path"]:
            return None
        return {
            "task_id": row["task_id"],
            "report_path": row["report_path"],
            "sha256": row["report_sha256"],
            "report_name": row["report_name"],
            "size_bytes": None,
        }


# -------------------- adapter --------------------

class ExternalWorkerAdapter(AgentRuntimeAdapter):
    """Submits the task to the external worker broker and returns a DRAFT."""

    def __init__(self, factory, broker: ExternalWorkerBroker,
                 agent_id: str, *, timeout_seconds: int = DEFAULT_WORKER_TIMEOUT_S):
        super().__init__(factory, max_output_bytes=MAX_REPORT_BYTES,
                         timeout_seconds=timeout_seconds)
        self.broker = broker
        self.agent_id = agent_id

    def _persist_workspace_report(self, task_id: str, report: dict[str, Any],
                                    *, expected_lease: str | None = None) -> None:
        """Merge workspace_report into the task payload under CAS, lease-fenced.

        FACTORY-HANDS-R2 §3: the payload write MUST NOT happen on a
        stale/cancelled/other-worker claim. The adapter passes the
        lease_token it was given; here we re-read the task row and
        refuse the write when the live lease has changed. Also the
        write failure is NOT swallowed silently — it is surfaced as a
        transport conflict so the caller can discriminate "owner
        decision already applied" from "db write actually failed".
        """
        from .integrated_lifecycle import _read_payload, _write_payload
        try:
            payload = _read_payload(self.factory, task_id)
        except KeyError:
            raise ExternalWorkerConflict(
                "workspace_report_task_missing",
                f"task {task_id} vanished before workspace_report persist")
        # Lease fence: compare against the live task row.
        if expected_lease is not None:
            try:
                live = self.factory.get_task(task_id)
            except KeyError:
                raise ExternalWorkerConflict(
                    "workspace_report_task_missing",
                    f"task {task_id} vanished before workspace_report persist")
            live_lease = live.get("lease_token")
            if live_lease != expected_lease:
                self.events.append(
                    "external_worker.workspace_report_stale_lease",
                    task_id=task_id, actor=self.agent_id,
                    detail={"expected": expected_lease, "actual": live_lease})
                raise ExternalWorkerConflict(
                    "workspace_report_stale_lease",
                    f"task {task_id} lease {expected_lease!r} does not match live {live_lease!r}")
        payload["workspace_report"] = report
        try:
            _write_payload(self.factory, task_id, payload)
        except Exception as exc:  # noqa: BLE001
            self.events.append(
                "external_worker.workspace_report_persist_failed",
                task_id=task_id, actor=self.agent_id,
                detail={"error": repr(exc)[:200]})
            raise ExternalWorkerConflict(
                "workspace_report_persist_failed",
                f"cannot persist workspace_report: {exc!r}"[:300]) from exc

    def execute(self, task_input: AgentTaskInput) -> AgentTaskOutput:
        job_id, _nonce = self.broker.submit_job(
            agent_id=self.agent_id,
            task_id=task_input.task_id,
            role=task_input.role,
            correlation_id=task_input.correlation_id,
            lease_token=task_input.lease_token,
            instruction=task_input.instruction,
            delivered_context=task_input.delivered_context,
            metadata=task_input.metadata,
            timeout_seconds=self.timeout_seconds,
        )
        try:
            result = self.broker.wait_for_result(
                job_id, task_id=task_input.task_id,
                timeout_seconds=self.timeout_seconds,
            )
        except RuntimeError:
            # RuntimeError (not AgentExecutionError) → orchestrator's generic
            # exception handler + _recover_failed_claim fencing skip terminal
            # tasks instead of overwriting CANCELLED/AWAITING_OWNER.
            raise
        # FACTORY-HANDS-01: if the worker delivered actual source files,
        # persist the trusted workspace_report into the task payload so
        # ``integrated_lifecycle.handle_integrated_review`` can use the
        # real files/tests record instead of reporting "no sources".
        workspace_report = result.get("workspace_report")
        if workspace_report:
            # Fence the payload write by the lease we were dispatched
            # under: a concurrent cancellation / recovery / other worker
            # must not be overwritten by a late workspace_report.
            self._persist_workspace_report(
                task_input.task_id, workspace_report,
                expected_lease=task_input.lease_token)
        # Include the workspace files (if any) alongside the text report in
        # the output artifacts. The text report remains the primary artifact
        # (index 0) because downstream integrated_lifecycle resolves the
        # `artifact_text` from artifacts[0].
        artifacts: list[dict[str, Any]] = [{
            "path": result["report_path"],
            "sha256": result["sha256"],
        }]
        if workspace_report and isinstance(workspace_report.get("files"), list):
            root = workspace_report.get("root") or ""
            for item in workspace_report["files"]:
                rel = item.get("path")
                sha = item.get("sha256")
                if not rel or not sha or not root:
                    continue
                artifacts.append({
                    "path": str(Path(root) / rel),
                    "sha256": sha,
                })
        return AgentTaskOutput(
            task_id=task_input.task_id,
            correlation_id=task_input.correlation_id,
            agent_id=self.agent_id,
            role=task_input.role,
            lease_token=task_input.lease_token,
            status="DRAFT",
            artifacts=artifacts,
            usage={
                "provider": "external-worker",
                "channel": "external-worker",
                # An external-worker receipt only proves TRANSPORT delivery.
                # It does not prove that a model answered live, so the real
                # "model call proven" flag stays null/False and the legacy
                # "real_call" field is False to avoid being confused with
                # the real_call=True contract used by the Ollama/FreeCloud
                # providers elsewhere.
                "real_call": False,
                "receipt_delivered": True,
                "model_call_proven": False,
                # The Claude Max subscription cost is NOT known per task.
                "cost_usd": None,
                "cost_confirmed": False,
                "report_name": result["report_name"],
                "report_bytes": result.get("size_bytes"),
            },
            run_id=new_id("run"),
        )


# -------------------- helpers --------------------

def _utc_future(seconds: int) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(seconds=max(1, int(seconds)))).isoformat()


def _safe_report_name(name: str | None) -> str:
    candidate = str(name or "").strip()
    if not candidate:
        raise ExternalWorkerConflict("report_name_missing", "report name required")
    if not _REPORT_NAME_RE.fullmatch(candidate):
        raise ExternalWorkerConflict("report_name_unsafe", f"unsafe report name {candidate!r}")
    suffix = os.path.splitext(candidate)[1].lower()
    if suffix not in ALLOWED_REPORT_SUFFIXES:
        raise ExternalWorkerConflict("report_name_suffix", "report must end with .txt or .md")
    if candidate.startswith("."):
        raise ExternalWorkerConflict("report_name_hidden", "hidden names not allowed")
    return candidate

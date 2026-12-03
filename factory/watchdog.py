"""Watchdog: dispatcher + heartbeat + external-job expiry.

The production service already runs ``Orchestrator.reclaim_expired_leases``
in a loop (``cc-lease-reaper``) but nothing drives the queue of
``PENDING``/``RETRYING`` tasks, nothing checks whether an external worker
still heartbeats, and nothing expires external worker jobs whose
``expires_at`` has passed.  :class:`Watchdog` fills those three gaps
without modifying the orchestrator, lifecycle or external workers
modules.  It is strictly periodic:

* **dispatch_cycle()** — collects every eligible task
  (``PENDING``/``READY``/``RETRYING``) whose graph state is ``READY``
  and dependencies are satisfied, hands each one to the injected
  ``executor`` callable.  The watchdog never invokes a model itself; the
  caller decides what "execute" means (``service.start_task`` in
  production, a stub in tests).  Each eligible task is attempted at most
  once per cycle and the number of dispatches per cycle is bounded.
* **heartbeat_cycle()** — reads ``external_worker_heartbeats`` and marks
  rows older than ``heartbeat_timeout_seconds`` as ``stale``; emits a
  ``watchdog.heartbeat.stale`` event with the delta so the owner can
  spot an offline bridge.  The row itself is *not* deleted — the
  external worker code continues to own freshness.
* **job_expiry_cycle()** — looks at ``external_worker_jobs`` rows whose
  ``expires_at`` is in the past and whose ``state`` is not terminal;
  emits a ``watchdog.job.expired`` event (so the operator can see what
  died) and transitions the job state to ``EXPIRED`` so the next
  heartbeat poll reports a clean inventory.

All three cycles can be run individually in tests via ``run_once`` or
driven from a single background thread with ``start``/``stop``.
"""

from __future__ import annotations

import datetime as _dt
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from .db import Database
from .event_log import EventLog
from .ids import utc_now

ELIGIBLE_STATUSES = ("PENDING", "READY", "RETRYING")
TERMINAL_JOB_STATES = {"RESULT_SUBMITTED", "FAILED", "CANCELLED", "EXPIRED"}


@dataclass
class WatchdogMetrics:
    cycles: int = 0
    dispatched: int = 0
    skipped: int = 0
    stale_heartbeats: int = 0
    expired_jobs: int = 0
    last_cycle_at: str | None = None
    last_error: str | None = None


# A callable that actually runs the task.  It is expected to transition
# the task out of PENDING/READY/RETRYING (e.g. DISPATCHED/RUNNING or
# straight to a terminal state).  Watchdog never guesses what to do.
Executor = Callable[[Mapping[str, Any]], Mapping[str, Any] | None]


class Watchdog:
    def __init__(
        self,
        db: Database,
        events: EventLog,
        *,
        executor: Executor,
        heartbeat_timeout_seconds: float = 300.0,
        job_grace_seconds: float = 0.0,
        max_dispatch_per_cycle: int = 10,
        poll_interval: float = 5.0,
        max_retries: int | None = None,
        now: Callable[[], str] = utc_now,
        excluded_task_ids: Iterable[str] | None = None,
        mail_bridge=None,
    ) -> None:
        self.db = db
        self.events = events
        self.executor = executor
        self.heartbeat_timeout_seconds = heartbeat_timeout_seconds
        self.job_grace_seconds = job_grace_seconds
        self.max_dispatch_per_cycle = max_dispatch_per_cycle
        self.poll_interval = poll_interval
        # ``max_retries`` means "watchdog refuses to re-dispatch a task
        # whose attempts counter reached this threshold".  None uses the
        # per-task ``max_attempts``, preserving existing orchestrator
        # semantics without second-guessing.
        self.max_retries = max_retries
        self.now = now
        self.excluded_task_ids = set(excluded_task_ids or ())
        self.mail_bridge = mail_bridge
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.metrics = WatchdogMetrics()

    # ---------- public API ----------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="watchdog", daemon=True)
        self._thread.start()

    def stop(self, join: bool = True, timeout: float = 5.0) -> None:
        self._stop.set()
        if join and self._thread:
            self._thread.join(timeout=timeout)
            self._thread = None

    def run_once(self) -> dict[str, Any]:
        self.metrics.cycles += 1
        self.metrics.last_cycle_at = self.now()
        try:
            resumed = self.mail_bridge.resume_answered() if self.mail_bridge is not None else []
            dispatched = self.dispatch_cycle()
            heartbeats = self.heartbeat_cycle()
            jobs = self.job_expiry_cycle()
            return {
                "dispatched": dispatched,
                "mail_resumed": resumed,
                "heartbeats_stale": heartbeats,
                "jobs_expired": jobs,
            }
        except Exception as exc:
            self.metrics.last_error = f"{type(exc).__name__}: {exc}"
            raise

    # ---------- cycles ----------

    def dispatch_cycle(self) -> list[str]:
        """Dispatch up to ``max_dispatch_per_cycle`` eligible tasks.

        Returns the list of ``task_id``s that the executor accepted.
        """
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE graph_state = 'READY'
                  AND status IN ('PENDING','READY','RETRYING')
                  AND lease_expires_at IS NULL
                ORDER BY created_at, task_id
                LIMIT ?
                """,
                (self.max_dispatch_per_cycle * 2,),
            ).fetchall()
        dispatched: list[str] = []
        for row in rows:
            if len(dispatched) >= self.max_dispatch_per_cycle:
                break
            task = dict(row)
            if task["task_id"] in self.excluded_task_ids:
                self._skip(task, "owner_hold")
                continue
            if not self._dependencies_satisfied(task["task_id"]):
                self._skip(task, "dependencies_unmet")
                continue
            if (self.max_retries is not None
                    and task["attempts"] >= self.max_retries):
                self._skip(task, "retries_exhausted")
                continue
            # Record a watchdog decision event before executor call so a
            # crash in the executor is still forensically visible.
            self.events.append(
                "watchdog.dispatch.selected",
                correlation_id=task["correlation_id"],
                task_id=task["task_id"], actor="watchdog",
                detail={"status": task["status"], "attempts": task["attempts"]},
            )
            try:
                outcome = self.executor(task) or {}
            except Exception as exc:
                self.events.append(
                    "watchdog.dispatch.error",
                    correlation_id=task["correlation_id"],
                    task_id=task["task_id"], actor="watchdog",
                    detail={"error": f"{type(exc).__name__}: {exc}"},
                )
                self.metrics.skipped += 1
                continue
            dispatched.append(task["task_id"])
            self.metrics.dispatched += 1
            self.events.append(
                "watchdog.dispatch.ok",
                correlation_id=task["correlation_id"],
                task_id=task["task_id"], actor="watchdog",
                detail={"result_status": outcome.get("status")},
            )
        return dispatched

    def heartbeat_cycle(self) -> list[str]:
        """Mark external worker heartbeats older than the timeout as
        stale and emit an event for each.

        Returns the list of agent ids that transitioned to stale in this
        cycle (idempotent: a row that is already stale is skipped).
        """
        with self.db.connect() as conn:
            try:
                rows = conn.execute(
                    "SELECT * FROM external_worker_heartbeats"
                ).fetchall()
            except Exception:
                # Older schemas may not carry the table; watchdog stays
                # usable so a fresh install with no external workers
                # does not crash.
                return []
        stale: list[str] = []
        now_s = self._now_seconds()
        for row in rows:
            data = dict(row)
            last_seen = data.get("last_seen")
            state = (data.get("state") or "").lower()
            if not last_seen:
                continue
            delta = self._seconds_since(last_seen, now_s)
            if delta is None or delta < self.heartbeat_timeout_seconds:
                continue
            if state == "stale":
                continue
            agent_id = data.get("agent_id") or data.get("worker_id") or "?"
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE external_worker_heartbeats SET state = 'stale'"
                    " WHERE agent_id = ?", (agent_id,))
            self.events.append(
                "watchdog.heartbeat.stale",
                actor="watchdog",
                detail={
                    "agent_id": agent_id,
                    "last_seen": last_seen,
                    "seconds_since": round(delta, 2),
                    "timeout": self.heartbeat_timeout_seconds,
                },
            )
            self.metrics.stale_heartbeats += 1
            stale.append(agent_id)
        return stale

    def job_expiry_cycle(self) -> list[str]:
        """Expire external worker jobs whose ``expires_at`` is in the past."""
        now_iso = self.now()
        with self.db.connect() as conn:
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM external_worker_jobs
                    WHERE expires_at IS NOT NULL
                      AND expires_at <= ?
                      AND state NOT IN ('RESULT_SUBMITTED','FAILED','CANCELLED','EXPIRED')
                    """,
                    (now_iso,),
                ).fetchall()
            except Exception:
                return []
        expired: list[str] = []
        for row in rows:
            data = dict(row)
            job_id = data.get("job_id") or "?"
            task_id = data.get("task_id")
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE external_worker_jobs SET state = 'EXPIRED' WHERE job_id = ?",
                    (job_id,))
            self.events.append(
                "watchdog.job.expired",
                correlation_id=data.get("correlation_id"),
                task_id=task_id, actor="watchdog",
                detail={"job_id": job_id, "agent_id": data.get("agent_id"),
                        "expired_at": now_iso,
                        "prior_state": data.get("state")},
            )
            self.metrics.expired_jobs += 1
            expired.append(job_id)
        return expired

    # ---------- helpers ----------

    def _skip(self, task: Mapping[str, Any], reason: str) -> None:
        self.events.append(
            "watchdog.dispatch.skipped",
            correlation_id=task.get("correlation_id"),
            task_id=task.get("task_id"), actor="watchdog",
            detail={"reason": reason, "status": task.get("status"),
                    "attempts": task.get("attempts")},
        )
        self.metrics.skipped += 1

    def _dependencies_satisfied(self, task_id: str) -> bool:
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT t.graph_state FROM task_dependencies d
                JOIN tasks t ON t.task_id = d.depends_on
                WHERE d.task_id = ?
                """,
                (task_id,),
            ).fetchall()
        return all(r["graph_state"] == "COMPLETED" for r in rows)

    def _now_seconds(self) -> float:
        return self._parse_iso(self.now()) or time.time()

    def _seconds_since(self, iso_ts: str, now_s: float) -> float | None:
        t = self._parse_iso(iso_ts)
        if t is None:
            return None
        return max(0.0, now_s - t)

    @staticmethod
    def _parse_iso(value: str) -> float | None:
        if not value:
            return None
        try:
            if value.endswith("Z"):
                dt = _dt.datetime.fromisoformat(value[:-1] + "+00:00")
            else:
                dt = _dt.datetime.fromisoformat(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_dt.timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:  # pragma: no cover
                pass
            if self._stop.wait(self.poll_interval):
                return

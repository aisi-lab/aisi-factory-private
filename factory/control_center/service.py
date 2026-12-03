"""Control Center service backed by the existing M4 SQLite runtime."""

from __future__ import annotations

import hashlib
import json
import re
import platform
import subprocess
import tempfile
import threading
from collections import Counter
from pathlib import Path
from typing import Any

from ..agent_runtime import (
    AgentRegistry, FreeCloudAdapter, RESERVED_EXTERNAL_AGENT_IDS, safe_path,
)
from ..agent_context import MandatoryContextError, build_delivered_context
from ..ids import new_id, utc_now
from ..lifecycle_status import OWNER_TASK_TYPE
from ..m7.code_map import CodeMap
from ..m7.context import SmartContext
from ..m7.impact import ImpactEngine
from ..m7.memory import ProjectMemory
from ..m7.registry import PathViolation, ProjectRegistry, is_denied, safe_resolve
from ..m7.store import M7Store
from ..orchestrator import Orchestrator
from .brand import brand_info
from .autonomy import AutonomyEngine
from .chat import ChatService
from .fallback import FALLBACK_CHAIN, FallbackExecutor, FallbackTaskAdapter
from .router import ModelRouter
from .discovery import parse_agent_configs, scan_git_projects, scan_runtime_dirs
from .store import ControlStore
from . import owner_workspace
from .task_runner import CancellableOllamaAdapter, RunHandle, execute_task
from .zoho import ZohoMailService

DANGEROUS_ACTIONS = {
    "model.real_call", "release", "publish", "production", "vps", "deploy", "shell", "external_network",
}


class AuthorizationError(PermissionError):
    pass


class ControlCenterService:
    def __init__(
        self,
        root: str | Path,
        token: str | None = None,
        *,
        mode: str = "work",
        agents_dir: str | Path | None = None,
        local_models_enabled: bool = False,
        free_cloud_enabled: bool = False,
        reaper_interval: float = 0.0,
        reaper_exclusions_file: str | Path | None = None,
        external_worker_bindings: list[dict[str, Any]] | None = None,
        external_worker_timeout_seconds: int = 1800,
        worker_pool_size: int = 0,
        worker_pool_queue_capacity: int = 32,
        source_snapshot_root: str | Path | None = None,
        local_code_chat_enabled: bool = False,
        local_research_enabled: bool = False,
        director_circuit=None,
    ):
        if mode not in {"work", "demo"}:
            raise ValueError("mode must be work or demo")
        # F-09: trusted-constructor opt-in. ``worker_pool_size=0`` keeps the
        # legacy per-task thread behaviour; a positive size enables a
        # bounded thread pool and a bounded intake queue. Payload CANNOT
        # enable the pool; only the owner-trusted constructor can. The
        # bounded range makes a typo safe.
        # ``bool`` is a subclass of ``int`` in Python — reject it explicitly.
        if (isinstance(worker_pool_size, bool)
                or not isinstance(worker_pool_size, int)
                or worker_pool_size < 0 or worker_pool_size > 32):
            raise ValueError("worker_pool_size must be int in [0, 32]")
        if (isinstance(worker_pool_queue_capacity, bool)
                or not isinstance(worker_pool_queue_capacity, int)
                or worker_pool_queue_capacity < 1
                or worker_pool_queue_capacity > 1024):
            raise ValueError("worker_pool_queue_capacity must be int in [1, 1024]")
        self.root = Path(root).resolve()
        # FACTORY-HANDS-R2 §2: trusted source snapshot. The service can be
        # configured with ONE ``source_snapshot_root`` — an engineering
        # project baseline that gets copied into
        # ``<root>/workspaces/<task_id>/`` before a code task is
        # dispatched, so the worker modifies existing files instead of
        # starting from an empty tree. Payload-supplied paths are NOT
        # trusted here: only this constructor flag (or the CLI
        # equivalent) can enable the snapshot. ``None`` keeps the
        # original "empty workspace" behaviour.
        self._source_snapshot_root: Path | None = None
        if source_snapshot_root is not None:
            snap = Path(source_snapshot_root).resolve()
            if not snap.is_dir():
                raise ValueError(
                    f"source_snapshot_root does not exist or is not a directory: {snap}")
            self._source_snapshot_root = snap
        self.token = token
        self.mode = mode
        if local_research_enabled and (mode != "demo" or not local_models_enabled or free_cloud_enabled):
            raise ValueError("local research requires an isolated local-only demo")
        if director_circuit is not None and (mode != "demo" or local_research_enabled or local_code_chat_enabled):
            raise ValueError("director circuit requires its own isolated demo route")
        if director_circuit is not None and Path(director_circuit.root).resolve() != Path(self.root).resolve():
            raise ValueError("director circuit must use this stand root")
        self.director_circuit = director_circuit
        self.local_research_enabled = local_research_enabled
        self.local_models_enabled = local_models_enabled
        self.free_cloud_enabled = free_cloud_enabled
        self.factory = Orchestrator(self.root)
        self.store = ControlStore(self.root)
        self.registry = AgentRegistry(self.factory.db, self.factory.gate)
        # CB-CORE: external worker broker. Fail-closed when no bindings are
        # given; task_type OWNER_TASK and owner_gate stay in effect.
        from ..external_workers import (
            ExternalWorkerBroker, ExternalWorkerAdapter, build_bindings,
            DEFAULT_WORKER_TIMEOUT_S,
        )
        self._external_worker_timeout_s = int(external_worker_timeout_seconds or DEFAULT_WORKER_TIMEOUT_S)
        self.local_code_chat = None
        if local_code_chat_enabled:
            if mode != "demo" or not local_models_enabled or free_cloud_enabled or external_worker_bindings:
                raise ValueError("local code chat requires an isolated local-only demo")
            from .local_code_chat import LocalCodeChat
            self.local_code_chat = LocalCodeChat()
            external_worker_bindings = self.local_code_chat.bindings()
        self._external_bindings = build_bindings(external_worker_bindings)
        self._external_broker = ExternalWorkerBroker(
            self.factory.db, self.factory.events,
            self._external_bindings, self.factory.db.artifacts_dir,
            runtime_root=self.root,
        ) if self._external_bindings else None
        self._ExternalWorkerAdapter = ExternalWorkerAdapter  # for start_task wiring
        # Register the agents so /api/agents shows them and chat can filter
        # them from the Ollama-only chat path.
        if self._external_bindings:
            for binding in self._external_bindings:
                self.registry.register(
                    binding.agent_id, binding.roles, binding.label,
                    enabled=binding.enabled,
                )
        default_agents = self.root / ".opencode" / "agents"
        self.agents_dir = Path(agents_dir).resolve() if agents_dir else (
            default_agents if default_agents.is_dir() else None
        )
        # Interactive task operations are server-side allow-listed. The browser
        # never grants itself privileges; payload owner_go is always ignored.
        self.OPERATIONS = {
            "task.create", "task.start", "task.stop", "task.model.plan",
            "project.discover", "model.discover", "model.upsert", "model.assign",
            "model.fallback", "model.route.simulate", "model.route.recover",
            "finance.limits", "owner.decision.add", "project.add",
            "chat.read", "chat.post", "autonomy.run",
            "mail.read", "mail.test", "mail.request", "mail.approve", "mail.send",
            "owner.decision.decide", "task.artifact.restore",
        }
        self._runs: dict[str, RunHandle] = {}
        self._runs_lock = threading.Lock()
        # F-09 managed queue state. The pool is OFF by default (pool_size=0);
        # when enabled, ``_pool_queue`` holds enqueued jobs and
        # ``_pool_workers`` drains it with bounded concurrency. Per-external-
        # binding locks serialise the physical shared session (one Claude
        # tmux pane at a time) without blocking the rest of the pool.
        import queue as _queue
        self._pool_size: int = int(worker_pool_size)
        self._queue_capacity: int = int(worker_pool_queue_capacity)
        self._pool_queue: _queue.Queue | None = None
        self._pool_workers: list[threading.Thread] = []
        self._pool_stop = threading.Event()
        self._binding_locks: dict[str, threading.Lock] = {}
        self._binding_locks_mutex = threading.Lock()
        # F09-R5: honest shutdown signal. Set to True by ``close()`` when
        # the bounded join deadline passes and a pool/chat worker is still
        # running — observable via ``server_status`` / ``_pool_stats``.
        self._shutdown_incomplete: bool = False
        # F09_REVIEW03: universal closing gate. Any ``start_task`` after
        # this is set (both legacy and pool modes) must be refused with
        # SHUTTING_DOWN, not silently accepted and then orphaned.
        self._closing: bool = False
        self._phase1_runtime = None
        if self._pool_size > 0:
            self._pool_queue = _queue.Queue(maxsize=self._queue_capacity)
        # P0-F: a background reaper requeues abandoned leases. It never starts
        # a task again (no model calls) and never touches owner decisions.
        self._reaper_interval = float(reaper_interval)
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None
        self._reaper_exclusions_file = (
            Path(reaper_exclusions_file) if reaper_exclusions_file
            else self.root / "reaper_exclusions.json"
        )
        self._m7_store: M7Store | None = None
        self._chat: ChatService | None = None
        # P0-D + F-11: capture this service's EFFECTIVE lifecycle hooks on
        # its own Orchestrator at construction time. The service owns
        # ``owner_decision_create``, ``owner_decision_status`` and
        # ``memory_add``; reviewer/tester are explicitly ``None`` so a later
        # mutation of the legacy module globals by an unrelated caller can
        # never silently grant a reviewer to this closed service. The
        # legacy module slots are not touched: direct Orchestrator/CLI
        # callers keep their documented fallback.
        from .. import integrated_lifecycle as _lifecycle
        _lifecycle.bind_service_hooks(self.factory, {
            "reviewer": None,
            "tester": None,
            "owner_decision_create": self.store.add_decision,
            "owner_decision_status": self._owner_decision_status,
            "memory_add": self._record_task_memory,
        })
        self._lifecycle = _lifecycle
        _lifecycle.reconcile_owner_decisions(self.factory)
        # Recover leases abandoned before a restart immediately, then keep a
        # lightweight watchdog. Live interactive runs are excluded so a long
        # model call is not reclaimed while its thread is still active.
        self.reap_expired_leases()
        if self._reaper_interval > 0:
            self._reaper_thread = threading.Thread(
                target=self._reaper_loop, daemon=True, name="cc-lease-reaper")
            self._reaper_thread.start()
        # F-09: spawn pool workers only if opt-in was requested.
        if self._pool_size > 0 and self._pool_queue is not None:
            for index in range(self._pool_size):
                worker = threading.Thread(
                    target=self._pool_worker_loop, daemon=True,
                    name=f"cc-pool-worker-{index}",
                )
                worker.start()
                self._pool_workers.append(worker)
        self.M7_OPERATIONS = {
            "m7.read", "m7.impact", "m7.context", "m7.source", "m7.handoff",
        }
        self.M8_OPERATIONS = {"m8.read", "m8.stream"}
        # Phase 1 read-only snapshots (mail/watchdog/agents/m7/router).
        # Nothing here mutates state; token is still required when one is
        # configured, same as /api/health.
        self.PHASE1_OPERATIONS = {
            "phase1.mail", "phase1.watchdog", "phase1.agents",
            "phase1.m7", "phase1.router",
        }

    # ---------- lease reaper ----------

    def _live_task_ids(self) -> set[str]:
        """Tasks the reaper MUST NOT reclaim. Includes both legacy per-task
        threads and pool-driven handles in RUNNING state (pool handles have
        no ``.thread`` but hold the same lease, so excluding them by
        thread-liveness alone would let the reaper reclaim an in-flight
        pool job when its lease window is tight).
        """
        with self._runs_lock:
            return {
                tid for tid, handle in self._runs.items()
                if (handle.thread and handle.thread.is_alive())
                or handle.status == "RUNNING"
            }

    def _load_reaper_exclusions(self) -> set[str] | None:
        """Owner-held tasks that must never be auto-recovered.

        Returns None on a malformed file so the reaper pauses entirely — a
        broken exclusion list must never silently re-enable a held task.
        """
        path = self._reaper_exclusions_file
        if not path.exists():
            return set()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            ids = data.get("excluded_task_ids")
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise ValueError("excluded_task_ids must be a list of strings")
            return set(ids)
        except Exception as exc:
            self.factory.events.append(
                "task.reaper.exclusions_error",
                detail={"error": repr(exc)[:200], "path": str(path)})
            return None

    def reap_expired_leases(self) -> list[dict[str, Any]]:
        """Requeue abandoned claims while leaving live runs and decisions alone."""
        if not self.root.exists():
            return []
        excluded = self._load_reaper_exclusions()
        if excluded is None:
            return []
        excluded |= self._live_task_ids()
        try:
            return self.factory.reclaim_expired_leases(
                exclude_task_ids=excluded)
        except Exception as exc:
            self.factory.events.append(
                "task.reaper.error", detail={"error": repr(exc)[:200]})
            return []

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(self._reaper_interval):
            try:
                self.reap_expired_leases()
            except Exception:
                # A reaper must never crash the service on a transient DB error.
                continue

    # -------------------- F-09 managed queue --------------------

    def _binding_lock_for(self, agent_id: str) -> threading.Lock:
        """Return (and create on first use) a per-external-binding serial lock.

        This lock gives one-at-a-time access to the external agent's shared
        session (Claude tmux pane for ``claude-br1``). Legacy per-task-thread
        callers do not need this lock because the external broker already
        enforces per-task exclusivity at enqueue time, but when the pool
        schedules jobs across workers this lock keeps the physical pane busy
        for only one job at a time.
        """
        with self._binding_locks_mutex:
            lock = self._binding_locks.get(agent_id)
            if lock is None:
                lock = threading.Lock()
                self._binding_locks[agent_id] = lock
            return lock

    def _pool_worker_loop(self) -> None:
        import queue as _queue
        assert self._pool_queue is not None
        while not self._pool_stop.is_set():
            try:
                job = self._pool_queue.get(timeout=0.1)
            except _queue.Empty:
                continue
            try:
                if job is None:
                    # sentinel: close() wakes us up; no job to run.
                    break
                # F09-R4: _pool_run_job must never crash the worker. On a
                # bare exception from the status re-check / lock / adapter
                # we terminalize the handle and keep draining the queue.
                try:
                    self._pool_run_job(job)
                except Exception as exc:  # pragma: no cover
                    handle = job.get("handle")
                    if handle is not None:
                        handle.status = "ERROR"
                        handle.result = {
                            "task_id": job.get("task_id"),
                            "status": "ERROR",
                            "error": f"pool_worker_exception:{exc!r}",
                        }
            finally:
                try:
                    self._pool_queue.task_done()
                except ValueError:
                    pass

    def _prepare_task_workspace(self, task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """FACTORY-HANDS-R2 §2: seed the trusted task workspace from the
        configured engineering source snapshot BEFORE dispatch.

        Preconditions:
          * ``source_snapshot_root`` is configured (trusted path).
          * payload declares ``deliverable_type=="code"``.
          * payload opts in via ``use_source_snapshot: True`` OR the
            service was configured with ``source_snapshot_root`` and the
            task is code+integrated_review (auto-opt-in for the normal
            Factory code flow).
        PATH-SAFETY:
          * Target workspace comes from ``code_workspace.workspace_for``
            which validates ``task_id`` and anchors to
            ``<root>/workspaces/<task_id>``.
          * Snapshot path is the trusted service-configured directory;
            payload cannot redirect it.
        ATOMICITY:
          * Copy into a ``.stage-snapshot-<rand>`` sibling dir, then
            rename-into-place via ``os.replace`` of the directory. A
            failed stage never leaves a partial workspace.
        IDEMPOTENT:
          * If the target workspace already contains a ``.snapshot-root``
            sentinel equal to the configured snapshot, we skip the copy
            (an auto-retry attempt reuses the same baseline).
        """
        from .. import code_workspace
        import secrets as _secrets
        import shutil as _shutil
        result = {"copied": False, "reason": None, "root": None,
                  "snapshot": str(self._source_snapshot_root) if self._source_snapshot_root else None}
        if self._source_snapshot_root is None:
            result["reason"] = "no_source_snapshot_configured"
            return result
        deliverable = str(payload.get("deliverable_type") or "report")
        if deliverable != "code":
            result["reason"] = f"deliverable_not_code:{deliverable}"
            return result
        # Auto-opt-in for integrated code tasks when a trusted snapshot
        # is configured; explicit payload flag also honoured.
        if not (bool(payload.get("integrated_review"))
                or bool(payload.get("use_source_snapshot"))):
            result["reason"] = "task_did_not_opt_in"
            return result
        try:
            workspace = code_workspace.workspace_for(self.root, task_id)
        except code_workspace.UnsafePath as exc:
            result["reason"] = f"unsafe_task_id:{exc}"
            return result
        sentinel = workspace / ".snapshot-root"
        if sentinel.is_file():
            try:
                if sentinel.read_text(encoding="utf-8").strip() == str(self._source_snapshot_root):
                    result["reason"] = "already_prepared"
                    result["root"] = str(workspace)
                    return result
            except OSError:
                pass
        # Fresh copy into a staging sibling, then atomic directory swap.
        parent = workspace.parent
        staging = parent / f".stage-snapshot-{task_id}-{_secrets.token_hex(6)}"
        if staging.exists():
            _shutil.rmtree(staging, ignore_errors=True)
        try:
            _shutil.copytree(
                str(self._source_snapshot_root), str(staging),
                symlinks=False, ignore_dangling_symlinks=True)
        except Exception as exc:
            _shutil.rmtree(staging, ignore_errors=True)
            result["reason"] = f"snapshot_copy_failed:{exc!r}"[:300]
            return result
        # Mark the staged copy so idempotent re-runs can detect it.
        try:
            (staging / ".snapshot-root").write_text(
                str(self._source_snapshot_root), encoding="utf-8")
        except OSError:
            _shutil.rmtree(staging, ignore_errors=True)
            result["reason"] = "sentinel_write_failed"
            return result
        # Replace the (possibly existing, possibly empty) workspace dir
        # with the staged copy. ``os.replace`` on directories is atomic
        # inside the same filesystem if the target is empty or missing;
        # when the target exists non-empty we rotate it to a trash
        # sibling first so the final rename is still atomic.
        import os as _os
        if workspace.exists():
            trash = parent / f".stage-trash-{task_id}-{_secrets.token_hex(6)}"
            try:
                _os.rename(str(workspace), str(trash))
            except OSError as exc:
                _shutil.rmtree(staging, ignore_errors=True)
                result["reason"] = f"rotate_existing_failed:{exc!r}"[:300]
                return result
            try:
                _os.rename(str(staging), str(workspace))
            except OSError as exc:
                # Roll back: restore the old workspace, discard staging.
                try:
                    _os.rename(str(trash), str(workspace))
                except OSError:
                    pass
                _shutil.rmtree(staging, ignore_errors=True)
                result["reason"] = f"swap_failed:{exc!r}"[:300]
                return result
            _shutil.rmtree(trash, ignore_errors=True)
        else:
            try:
                _os.rename(str(staging), str(workspace))
            except OSError as exc:
                _shutil.rmtree(staging, ignore_errors=True)
                result["reason"] = f"install_failed:{exc!r}"[:300]
                return result
        result["copied"] = True
        result["root"] = str(workspace)
        self.factory.events.append(
            "task.source_snapshot_prepared", task_id=task_id,
            actor="control-center",
            detail={"snapshot": str(self._source_snapshot_root),
                    "workspace": str(workspace)})
        return result

    def _run_attempts_until_terminal(
        self, task_id: str, worker_id: str, cancel: threading.Event,
        *, adapter, lease_seconds: int,
    ) -> dict[str, Any]:
        """FACTORY-HANDS-R2 §1: bounded auto-retry inside one public start_task.

        Codex R2 blocker: a single ``start_task`` call must drive the
        full FAIL → feedback → corrected-attempt → PASS cycle. One
        public dispatch, one daemon thread, up to ``task.max_attempts``
        internal attempts.

        Auto-retries ONLY when the previous attempt returned
        ``status=RETRYING`` AND carried a ``feedback`` payload — the
        unique marker set by ``integrated_lifecycle`` on a confirmed,
        lease-fenced review FAIL. Executor errors, uncertain delivery,
        timeouts, cancel and ``_recover_failed_claim`` RETRYING all
        omit ``feedback`` and are surfaced AS-IS without an automatic
        redispatch (so an ambiguous broker outcome is NEVER retried
        blindly).

        Also honours ``cancel.is_set()`` between attempts so
        ``stop_task`` interrupts the loop within one claim cycle.
        """
        # Safety cap independent from ``tasks.max_attempts`` — the
        # orchestrator stops transitioning to RETRYING at max_attempts
        # anyway, but we refuse to spin forever even if a future code
        # path somehow produces unbounded RETRYING+feedback results.
        safety_cap = 8
        last_result: dict[str, Any] = {
            "task_id": task_id, "status": "NOT_CLAIMED", "real_call": False,
        }
        for _ in range(safety_cap):
            if cancel.is_set():
                return {
                    "task_id": task_id, "status": "CANCELLED",
                    "real_call": False,
                    "reason": "operator_stop_before_auto_retry",
                }
            result = execute_task(
                self.factory, task_id, worker_id, cancel,
                adapter=adapter, lease_seconds=lease_seconds,
            )
            last_result = result
            status = result.get("status")
            # Terminal for this run: anything other than a feedback-bearing
            # RETRYING is the final outcome. In particular ALREADY_PROCESSED
            # (claim_task returned None because the row moved), NOT_CLAIMED,
            # REVIEW_FAILED, BLOCKED, AWAITING_OWNER, TECHNICALLY_COMPLETE,
            # DEAD_LETTER, CANCELLED, RETRYING-without-feedback — all stop.
            if status != "RETRYING" or not result.get("feedback"):
                return result
            if cancel.is_set():
                return result
            # Loop around: execute_task will re-claim the RETRYING row
            # (which has lease cleared + graph_state=READY by
            # integrated_lifecycle), build a fresh AgentTaskInput (which
            # now carries PREVIOUS REVIEW FEEDBACK — see
            # ``AgentRuntimeAdapter.build_input``), dispatch a new broker
            # job and wait for the next result.
        return last_result

    def _pool_run_job(self, job: dict[str, Any]) -> None:
        handle: RunHandle = job["handle"]
        task_id: str = job["task_id"]
        adapter = job["adapter"]
        lease_seconds: int = job["lease_seconds"]
        binding_agent: str | None = job.get("binding_agent")
        # F-09 queued-cancel: a stop_task on a queued job marks CANCELLED
        # on the handle; the worker picks this up and never calls the
        # adapter, never acquires a lease.
        if handle.cancel.is_set() or handle.status == "CANCELLED":
            handle.status = "CANCELLED"
            handle.result = {"task_id": task_id, "status": "CANCELLED",
                             "reason": "queued_cancel_before_start"}
            return
        # Per-binding serial lock: external shared sessions execute one job
        # at a time regardless of pool width.
        binding_lock = (
            self._binding_lock_for(binding_agent)
            if binding_agent is not None else None
        )
        if binding_lock is not None:
            # F09-R3: bounded, cancellation-aware acquire. An unbounded
            # ``acquire()`` would hold a pool worker indefinitely when
            # another task of the same binding runs long, and would
            # ignore ``stop_task``/``close``.
            acquired = False
            while not acquired:
                if handle.cancel.is_set() or self._pool_stop.is_set():
                    handle.status = "CANCELLED"
                    handle.result = {"task_id": task_id, "status": "CANCELLED",
                                     "reason": "cancelled_before_binding"}
                    return
                acquired = binding_lock.acquire(timeout=0.1)
        try:
            # F09-R3: re-check cancel/stop AFTER acquiring the binding —
            # ``close()`` or ``stop_task`` may have arrived during the
            # wait; do not start the adapter.
            if handle.cancel.is_set() or self._pool_stop.is_set():
                handle.status = "CANCELLED"
                handle.result = {"task_id": task_id, "status": "CANCELLED",
                                 "reason": "cancelled_after_binding"}
                return
            # Re-check the task state before claiming: enqueue is not a
            # claim, and during our wait the task may have been cancelled,
            # moved to the owner gate, or already picked up elsewhere.
            try:
                task_now = self.factory.get_task(task_id)
            except KeyError:
                handle.status = "ERROR"
                handle.result = {"task_id": task_id, "status": "ERROR",
                                 "reason": "task_vanished"}
                return
            if (task_now["status"] not in {"PENDING", "READY", "RETRYING", "DISPATCHED"}
                    or task_now["graph_state"] != "READY"):
                handle.status = "SKIPPED"
                handle.result = {"task_id": task_id, "status": "SKIPPED",
                                 "reason": f"state_no_longer_claimable:{task_now['status']}/{task_now['graph_state']}"}
                return
            if handle.cancel.is_set():
                handle.status = "CANCELLED"
                handle.result = {"task_id": task_id, "status": "CANCELLED",
                                 "reason": "queued_cancel_before_claim"}
                return
            handle.status = "RUNNING"
            try:
                result = self._run_attempts_until_terminal(
                    task_id, handle.worker_id, handle.cancel,
                    adapter=adapter, lease_seconds=lease_seconds,
                )
                handle.result = result
                handle.status = "FINISHED"
            except Exception as exc:  # pragma: no cover - thread boundary
                handle.result = {"task_id": task_id, "status": "ERROR",
                                 "error": repr(exc)}
                handle.status = "ERROR"
        finally:
            if binding_lock is not None:
                binding_lock.release()

    def _pool_stats(self) -> dict[str, Any]:
        if self._pool_queue is None:
            return {
                "worker_pool_enabled": False,
                "worker_pool_size": 0,
                "queue_capacity": 0,
                "queue_queued": 0,
                "queue_running": 0,
                "queue_binding_waiting": 0,
                "shutdown_incomplete": getattr(self, "_shutdown_incomplete", False),
            }
        qsize = self._pool_queue.qsize()
        with self._runs_lock:
            running = sum(1 for h in self._runs.values() if h.status == "RUNNING")
            queued_handles = sum(1 for h in self._runs.values() if h.status == "QUEUED")
        # F09-R2-C: ``qsize`` misses jobs already pulled by a worker that
        # is now waiting on a busy per-binding lock — those handles still
        # have ``status == "QUEUED"``. ``queue_queued`` reports the total
        # of pending handles (what the owner expects to see), and
        # ``queue_binding_waiting`` isolates the binding-wait subset so
        # the operator can tell "nothing is happening because the queue
        # is empty" from "nothing is happening because one binding is
        # busy and other agents are waiting on it".
        binding_waiting = max(0, queued_handles - qsize)
        return {
            "worker_pool_enabled": True,
            "worker_pool_size": self._pool_size,
            "queue_capacity": self._queue_capacity,
            "queue_queued": queued_handles,
            "queue_running": running,
            "queue_binding_waiting": binding_waiting,
            "shutdown_incomplete": getattr(self, "_shutdown_incomplete", False),
        }

    def start_phase1_runtime(self, *, task_ids, handlers, token=None, interval=1.0):
        """Trusted opt-in for the scoped local mail cycle; never auto-started."""
        self._authorize_operation("task.start", token)
        from ..phase1_runtime import Phase1Runtime
        with self._runs_lock:
            if self._closing or self._phase1_runtime is not None:
                raise RuntimeError("service closing or phase1 runtime already configured")
            runtime = Phase1Runtime(self, task_ids=task_ids, handlers=handlers, token=token)
            runtime.start(interval=interval)
            self._phase1_runtime = runtime
        return runtime

    # -------------------- lifecycle close --------------------

    def close(self) -> None:
        """Stop the reaper and release pending external runs before teardown."""
        import time
        # F09_REVIEW03: close the service to new work FIRST so an in-flight
        # start_task cannot race the cancel pass below.
        with self._runs_lock:
            self._closing = True
        if self._phase1_runtime is not None and not self._phase1_runtime.stop():
            self._shutdown_incomplete = True
        self._reaper_stop.set()
        if self._reaper_thread and self._reaper_thread.is_alive():
            self._reaper_thread.join(timeout=2)
        # F09_REVIEW03: legacy per-task threads also need an active cancel
        # and a bounded shared-deadline join; otherwise test cleanup after
        # close() can DB-write into a torn-down tempdir.
        legacy_threads: list[threading.Thread] = []
        with self._runs_lock:
            for h in self._runs.values():
                if h.thread and h.thread.is_alive():
                    h.cancel.set()
                    legacy_threads.append(h.thread)
        if legacy_threads:
            legacy_deadline = time.monotonic() + 5
            me = threading.current_thread()
            for t in legacy_threads:
                if t is me:
                    continue
                remaining = legacy_deadline - time.monotonic()
                if remaining <= 0:
                    break
                t.join(timeout=remaining)
            if any(t.is_alive() for t in legacy_threads if t is not me):
                self._shutdown_incomplete = True
        # F-09: stop intake first so no new jobs are accepted. Then:
        #   (a) drain still-queued jobs → CANCELLED without adapter call;
        #   (b) active-cancel RUNNING pool handles (cancel.set) so the
        #       adapter and underlying ``execute_task`` see the cancel;
        #   (c) wake workers with sentinels and give them a bounded time.
        # If the deadline passes while any pool handle is still RUNNING,
        # expose an honest ``shutdown_incomplete`` flag — do NOT mark
        # those handles FINISHED/CANCELLED.
        if self._pool_workers:
            self._pool_stop.set()
            import queue as _queue
            if self._pool_queue is not None:
                while True:
                    try:
                        job = self._pool_queue.get_nowait()
                    except _queue.Empty:
                        break
                    try:
                        if job is None:
                            continue
                        handle = job.get("handle")
                        if handle is not None:
                            handle.cancel.set()
                            handle.status = "CANCELLED"
                            handle.result = {
                                "task_id": job.get("task_id"),
                                "status": "CANCELLED",
                                "reason": "shutdown_before_start",
                            }
                    finally:
                        try:
                            self._pool_queue.task_done()
                        except ValueError:
                            pass
                for _ in self._pool_workers:
                    try:
                        self._pool_queue.put_nowait(None)
                    except Exception:
                        break
            # F09-R2-B: active-cancel RUNNING handles so execute_task (and
            # the existing external-broker cancel protocol) sees cancel.
            with self._runs_lock:
                for h in self._runs.values():
                    if h.status in {"RUNNING", "QUEUED"}:
                        h.cancel.set()
            deadline = time.monotonic() + 5
            me = threading.current_thread()
            for worker in self._pool_workers:
                if worker is me:
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                worker.join(timeout=remaining)
            # Honest shutdown status: if any pool worker is still alive or
            # any handle remains RUNNING at the deadline, do not pretend
            # the shutdown completed.
            still_alive = any(
                w.is_alive() for w in self._pool_workers if w is not me)
            with self._runs_lock:
                still_running = any(
                    h.status == "RUNNING" for h in self._runs.values())
            self._shutdown_incomplete = bool(still_alive or still_running)
        # F09-R5: shut down chat monitors with bounded join BEFORE closing
        # the external broker / DB — the monitors poll ``task_run_status``
        # so leaving them running past this point produces honest "service
        # shutting down" errors in the log. If any monitor fails to exit
        # in the window, flag the shutdown as incomplete.
        if self._chat is not None:
            try:
                chat_ok = self._chat.close(timeout=2.0)
                if not chat_ok:
                    self._shutdown_incomplete = True
            except Exception:
                self._shutdown_incomplete = True
        if self._external_broker is not None:
            self._external_broker.close()
            # FACTORY-HANDS-01: a close() racing with tempdir cleanup must
            # not raise — a task row lookup that fails means the DB is
            # already gone; join any live threads we can see directly.
            external_runs: list = []
            try:
                with self._runs_lock:
                    for tid, h in list(self._runs.items()):
                        try:
                            agent = self.factory.get_task(tid).get("agent_id")
                        except Exception:
                            agent = None
                        if agent and self._external_broker.is_external_agent(agent):
                            external_runs.append(h)
            except Exception:
                external_runs = []
            deadline = time.monotonic() + 2
            for handle in external_runs:
                if handle.thread and handle.thread is not threading.current_thread():
                    handle.thread.join(timeout=max(0, deadline - time.monotonic()))
        # F-11: mask (not delete) this service's per-instance lifecycle hooks.
        # A late callback from an abandoned adapter now resolves to None
        # instead of silently re-activating a legacy module global; another
        # service's Orchestrator is independent and keeps its bindings.
        lifecycle = getattr(self, "_lifecycle", None)
        if lifecycle is not None:
            lifecycle.mask_service_hooks(self.factory)

    # ---------- auth ----------

    def authorize(self, action: str, token: str | None = None, *, payload: dict[str, Any] | None = None) -> bool:
        # owner_go inside a user payload is never sufficient.
        if action in DANGEROUS_ACTIONS:
            raise AuthorizationError(f"dangerous action denied: {action}")
        if self.token and token != self.token:
            raise AuthorizationError("invalid or missing local token")
        return True

    # ---------- real runtime data ----------

    def state(self) -> dict[str, Any]:
        tasks = self.tasks()
        by_graph: dict[str, int] = {}
        by_status: dict[str, int] = {}
        for task in tasks:
            by_graph[task["graph_state"]] = by_graph.get(task["graph_state"], 0) + 1
            by_status[task["status"]] = by_status.get(task["status"], 0) + 1
        with self.factory.db.connect() as conn:
            messages = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            dead = conn.execute("SELECT COUNT(*) FROM dead_letter").fetchone()[0]
        return {
            "tasks_total": len(tasks),
            "by_graph_state": by_graph,
            "by_execution_status": by_status,
            "messages": messages,
            "events": events,
            "dead_letter": dead,
            "agents": len(self.agents()),
            "models_registered": len(self.models()),
            "finance": self.finance(),
        }

    @staticmethod
    def readable_task_title(task: dict[str, Any]) -> str:
        try:
            payload = json.loads(task.get("payload") or "{}")
        except (json.JSONDecodeError, TypeError):
            payload = {}
        instruction = str(payload.get("instruction") or payload.get("content") or "").strip()
        if instruction:
            return instruction if len(instruction) <= 100 else instruction[:97] + "…"
        role = task.get("agent_role") or "Исполнитель"
        return f"Поручение: {role}"

    def _director_tasks(self):
        from .circuit_activity import records, step_tasks
        result = []
        for record in records(self):
            result.append(record)
            result.extend(step_tasks(record))
        return result

    def tasks(self) -> list[dict[str, Any]]:
        visible = self._visible_conversation_ids()
        if visible is not None:
            # A member: only the director work of their own dialogs, no factory-wide tasks.
            from .circuit_activity import records, step_tasks
            result = []
            for record in records(self):
                if record.get("conversation_id") in visible:
                    result.append(record)
                    result.extend(step_tasks(record))
            return result
        return self._director_tasks() + [
            {
                "task_id": t["task_id"],
                "title": self.readable_task_title(t),
                "graph_state": t["graph_state"],
                "status": t["status"],
                "agent_id": t["agent_id"],
                "agent_role": t["agent_role"],
                "depends_on": self.factory._dependencies(t["task_id"]),
                "attempts": t["attempts"],
                "correlation_id": t["correlation_id"],
                "external_execution": self._external_execution_for_task(t),
            }
            for t in self.factory.list_tasks()
        ]

    def graph(self) -> dict[str, Any]:
        graph = self.factory.graph()
        for task in self._director_tasks():
            graph['nodes'].append({'id': task['task_id'], 'label': task['title'], 'type': 'task',
                'status': task['status'], 'role': task['agent_role'], 'model': task['model'],
                'operation': task['operation'], 'parent': task.get('parent_task_id'),
                'selection_source': task.get('selection_source')})
            for dep in task.get('depends_on', []):
                graph.setdefault('edges', []).append({'from': dep, 'to': task['task_id'], 'type': 'depends_on'})
            if task.get('parent_task_id'):
                graph.setdefault('edges', []).append({'from': task['parent_task_id'], 'to': task['task_id'], 'type': 'contains'})
        graph.setdefault('counts', {})['nodes'] = len(graph['nodes'])
        return graph

    def agents(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        specs = self.registry.list()
        registered = {spec.agent_id for spec in specs}
        with self.factory.db.connect() as conn:
            run_rows = conn.execute(
                "SELECT agent_id, COUNT(*) AS n FROM agent_runs GROUP BY agent_id"
            ).fetchall()
        run_counts = {row["agent_id"]: row["n"] for row in run_rows}
        for spec in specs:
            route = self.store.get_route(spec.agent_id) or {}
            runs = run_counts.get(spec.agent_id, 0)
            result.append({
                "agent_id": spec.agent_id,
                "roles": spec.roles,
                "description": spec.description,
                "enabled": spec.enabled,
                "primary_model": route.get("primary_model"),
                "fallback_models": route.get("fallback_models", []),
                "source": "runtime",
                "status": "ЗАРЕГИСТРИРОВАН / ЗАПУСКАЛСЯ" if runs else "ЗАРЕГИСТРИРОВАН / НЕ ЗАПУСКАЛСЯ",
                "runs": runs,
            })
        for cfg in (parse_agent_configs(self.agents_dir) if self.agents_dir else []):
            if cfg["agent_id"] in registered:
                continue
            result.append({
                "agent_id": cfg["agent_id"],
                "roles": [cfg["role_title"]],
                "description": cfg["description"],
                "enabled": True,
                "primary_model": None,
                "fallback_models": [],
                "source": "opencode config",
                "status": "СКОНФИГУРИРОВАН / НЕ ЗАПУЩЕН",
                "model": cfg.get("model"),
                "mode": cfg.get("mode"),
                "config_path": cfg["config_path"],
                "runs": 0,
            })
        circuit_agents = {}
        for task in self._director_tasks():
            for role, observation in task.get("agents", {}).items():
                circuit_agents[role] = {"agent_id": role, "roles": [role], "enabled": True,
                    "description": "Observed director-circuit call", "source": "director-circuit",
                    "model": observation["model"], "primary_model": observation["model"],
                    "status": observation["status"], "runs": 1}
        result = [item for item in result if item["agent_id"] not in circuit_agents]
        result.extend(circuit_agents.values())
        for item in result:
            if item["agent_id"] == "claude-br1":
                snapshot = self.external_worker_snapshot(item["agent_id"])
                item.update(
                    execution_backend="external-worker",
                    execution_label=snapshot.get("execution_label") or "Claude — бригада №1",
                    external_worker_state=snapshot.get("external_worker_state"),
                )
        return result

    def events(self, correlation_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if correlation_id:
            return self.factory.events.for_correlation(correlation_id)[-limit:]
        with self.factory.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY event_id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def projects(self) -> list[dict[str, Any]]:
        result = []
        for project in self.store.list_projects():
            path = Path(project["path"])
            item = dict(project)
            item["exists"] = path.is_dir()
            item["tasks"] = []
            db_path = path / "factory.db"
            if db_path.is_file():
                try:
                    runtime = Orchestrator(path)
                    item["tasks"] = [t["task_id"] for t in runtime.list_tasks()]
                except Exception as exc:  # pragma: no cover - defensive
                    item["error"] = repr(exc)
            result.append(item)
        return result

    def add_project(self, name: str, path: str, token: str | None = None) -> dict[str, Any]:
        self.authorize("project.add", token)
        requested = Path(path).resolve()
        if not requested.is_relative_to(self.root):
            raise AuthorizationError("project path outside local root")
        return self.store.add_project(name, requested)

    def project_catalog(self) -> list[dict[str, Any]]:
        """Metadata-only project catalog. No runtime access is granted."""
        return self.store.list_catalog_projects()

    def discover_projects(
        self,
        token: str | None = None,
        *,
        home: str | Path | None = None,
        runtime_base: str | Path | None = None,
        extra_runtime: str | Path | None = None,
    ) -> dict[str, Any]:
        self.authorize("project.discover", token)
        home_path = Path(home).resolve() if home else Path.home()
        base = Path(runtime_base).resolve() if runtime_base else Path(tempfile.gettempdir()) / "opencode"
        extra = Path(extra_runtime).resolve() if extra_runtime else (
            self.root if self.mode == "demo" else None
        )
        items = scan_git_projects(home_path) + scan_runtime_dirs(base, extra)
        for item in items:
            self.store.upsert_catalog_project(
                item["path"], item["name"], item["kind"],
                branch=item.get("branch"), head_sha=item.get("head_sha"),
                source=item.get("source", "metadata"),
            )
        kinds = Counter(item["kind"] for item in items)
        return {
            "ok": True,
            "discovered": len(items),
            "real": kinds.get("REAL", 0),
            "demo": kinds.get("DEMO", 0),
            "test": kinds.get("TEST", 0),
            "secrets_read": False,
            "git_state_changed": False,
        }

    # ---------- interactive task control (DEMO only) ----------

    def _authorize_operation(self, action: str, token: str | None) -> None:
        if action not in self.OPERATIONS:
            raise AuthorizationError(f"operation not allowed: {action}")
        if self.mode != "demo":
            raise AuthorizationError("interactive task control is allowed only in DEMO runtime")
        if self.token and token != self.token:
            raise AuthorizationError("invalid or missing local token")
        self.factory.events.append(
            "control.operation",
            actor="control-center",
            detail={"action": action, "decision": "ALLOW", "demo": True, "owner_go_from_payload": False},
        )

    def task_projects(self) -> list[dict[str, Any]]:
        """Only the current DEMO runtime may receive tasks from the UI."""
        return [{
            "id": self.root.name,
            "name": self.root.name,
            "path": str(self.root),
            "kind": "DEMO",
        }]

    def _read_artifact(self, path: Path) -> dict[str, Any]:
        try:
            raw = path.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            preview = raw.decode("utf-8", errors="replace")[:4000] if len(raw) <= 200_000 else None
            size = len(raw)
        except OSError:
            sha, preview, size = None, None, None
        return {"sha256": sha, "bytes": size, "preview": preview}

    def _artifacts_for_task(self, task: dict[str, Any]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        recorded = task.get("artifact_path")
        recorded_sha = task.get("artifact_sha256")
        if recorded:
            recorded_path = (self.root / recorded).resolve()
            inside = recorded_path.is_relative_to(self.root.resolve()) and recorded_path.is_file()
            info = self._read_artifact(recorded_path.resolve()) if inside else {}
            result.append({
                "name": recorded_path.name,
                "path": recorded,
                "sha256": info.get("sha256") or recorded_sha,
                "bytes": info.get("bytes"),
                "readable": inside,
                "preview": info.get("preview"),
                "source": "task record",
            })
            seen.add(str(recorded_path.resolve()))
        directory = self.root / "artifacts" / task["task_id"]
        if directory.is_dir():
            for path in sorted(directory.rglob("*")):
                if not path.is_file() or str(path.resolve()) in seen:
                    continue
                resolved = safe_path(path, self.root)
                info = self._read_artifact(resolved)
                result.append({
                    "name": path.name,
                    "path": str(resolved),
                    "sha256": info["sha256"],
                    "bytes": info["bytes"],
                    "readable": True,
                    "preview": info["preview"],
                    "source": "runtime artifact",
                })
        result.extend(self._reviewed_workspace_artifacts(task))
        return result

    def _reviewed_workspace_artifacts(self, task: dict[str, Any]) -> list[dict[str, Any]]:
        """Expose only reviewed, unchanged files from this task's own workspace."""
        try:
            payload = json.loads(task.get("payload") or "{}")
        except (TypeError, ValueError):
            return []
        if (not isinstance(payload, dict) or payload.get("deliverable_type") != "code"
                or not payload.get("review_history")):
            return []
        report = payload.get("workspace_report")
        if not isinstance(report, dict) or not isinstance(report.get("files"), list):
            return []
        workspace = self.root.resolve() / "workspaces" / task["task_id"]
        if workspace.resolve() != workspace or report.get("root") != str(workspace):
            return []
        artifacts = []
        for entry in report["files"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                continue
            relative = Path(entry["path"])
            if relative.is_absolute() or ".." in relative.parts:
                continue
            candidate = workspace / relative
            path = candidate.resolve()
            if path != candidate or not path.is_relative_to(workspace) or not path.is_file():
                continue
            info = self._read_artifact(path)
            if not info["sha256"] or info["sha256"] != entry.get("sha256"):
                continue
            artifacts.append({"name": relative.as_posix(), "path": str(path), **info,
                              "readable": True, "source": "reviewed workspace"})
        return artifacts

    def _external_execution_for_task(self, task: dict[str, Any]) -> dict[str, Any] | None:
        if task.get("agent_id") != "claude-br1" or self._external_broker is None:
            return None
        with self.factory.db.connect() as conn:
            row = conn.execute(
                "SELECT job_id,state,error,updated_at,report_path FROM external_worker_jobs "
                "WHERE task_id=? ORDER BY created_at DESC LIMIT 1", (task["task_id"],)
            ).fetchone()
        if row is None:
            return None
        notes = {
            "QUEUED": "Ожидает передачи Claude", "ASSIGNED": "Подготовлено к передаче",
            "SENT": "Передано сеансу Claude, подтверждение ожидается",
            "ACKNOWLEDGED": "Claude подтвердил получение поручения",
            "RESULT_SUBMITTED": "Отчёт Claude получен", "FAILED": "Передача завершилась ошибкой",
            "CANCELLED": "Поручение отменено", "EXPIRED": "Срок передачи истёк",
        }
        return {"job_id": row["job_id"], "state": row["state"],
                "note": notes.get(row["state"], "Состояние передачи неизвестно"),
                "last_seen": row["updated_at"], "report_ref": row["report_path"]}

    def task_detail(self, task_id: str) -> dict[str, Any]:
        circuit = next((t for t in self._director_tasks() if t['task_id'] == task_id), None)
        if circuit:
            return {'task': circuit, 'depends_on': [], 'events': self.events(task_id, 200),
                'runs': [], 'artifacts': [], 'model_plan': None, 'execution_mode': 'director-circuit',
                'simulation': 'none', 'runtime_status': {'status': circuit['status'], 'result': circuit['operation']}}
        task = self.factory.get_task(task_id)
        task["external_execution"] = self._external_execution_for_task(task)
        with self.factory.db.connect() as conn:
            runs = conn.execute(
                "SELECT * FROM agent_runs WHERE task_id = ? ORDER BY started_at", (task_id,)
            ).fetchall()
        with self._runs_lock:
            handle = self._runs.get(task_id)
            run_state = {
                "status": handle.status if handle else None,
                "worker_id": handle.worker_id if handle else None,
                "started_at": handle.started_at if handle else None,
                "result": handle.result if handle else None,
            }
        payload = {}
        try:
            payload = json.loads(task.get("payload") or "{}")
        except json.JSONDecodeError:
            pass
        return {
            "task": task,
            "depends_on": self.factory._dependencies(task_id),
            "events": self.factory.events.for_correlation(task["correlation_id"])[-200:],
            "runs": [dict(r) for r in runs],
            "artifacts": self._artifacts_for_task(task),
            "model_plan": self.store.get_task_model_plan(task_id),
            "execution_mode": payload.get("execution_mode", "unknown"),
            "simulation": payload.get("simulation", "unknown"),
            "runtime_status": run_state,
        }

    def _owner_decision_status(self, decision_id: str) -> str | None:
        for row in self.store.list_decisions():
            if row["decision_id"] == decision_id:
                return row["status"]
        return None

    def decide_task(self, task_id: str, decision: str, *, decision_id: str | None = None,
                    decision_text: str | None = None,
                    token: str | None = None) -> dict[str, Any]:
        """P0-D: owner gate backed by the existing decision record + auth.

        No task reaches ACCEPTED without a real APPROVED decision, and a second
        confirmation is rejected as idempotent.
        """
        self.authorize("owner.decision.decide", token)
        self.factory.gate.require("human-owner", "DECISION", decision_id or task_id)
        if decision not in {"APPROVE", "REJECT"}:
            raise AuthorizationError("decision must be APPROVE or REJECT")
        from .. import integrated_lifecycle as _lifecycle
        with self.factory.db.connect() as conn:
            row = conn.execute("SELECT payload,status FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            raise KeyError(task_id)
        payload = json.loads(row["payload"] or "{}")
        linked = payload.get("owner_decision_id")
        if not linked:
            return {"task_id": task_id, "status": row["status"],
                    "reason": "task has no owner decision record"}
        if decision_id and decision_id != linked:
            return {"task_id": task_id, "status": row["status"],
                    "reason": "decision_id does not match the task"}
        status = self._owner_decision_status(linked)
        if status != "PENDING":
            return {"task_id": task_id, "status": row["status"],
                    "reason": f"decision is {status}, not PENDING (double confirmation blocked)"}
        decision_id = linked
        return _lifecycle.owner_decide_atomic(
            self.factory, task_id, decision,
            decision_id=decision_id, owner="owner", decision_text=decision_text,
        )

    def restore_artifact_for_owner(self, task_id: str, token: str | None = None) -> dict[str, Any]:
        """Adopt a saved agent artifact and hand it to the owner for a decision.

        This is an explicit recovery operation for a task whose agent run
        finished but whose result was never accepted (stale lease). It makes
        NO model call, never sets ACCEPTED/APPROVED, and always ends in
        AWAITING_OWNER with a PENDING owner decision.
        """
        self._authorize_operation("task.artifact.restore", token)
        from .. import integrated_lifecycle as _lifecycle
        from ..evidence_review import check_evidence
        from ..review import parse_verdict

        with self.factory.db.connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                raise KeyError(task_id)
            task = dict(row)
            runs = [dict(r) for r in conn.execute(
                "SELECT * FROM agent_runs WHERE task_id = ? ORDER BY started_at DESC",
                (task_id,))]
        payload = json.loads(task.get("payload") or "{}")
        if (task["status"] not in {"DISPATCHED", "RUNNING"} or task.get("artifact_path")
                or payload.get("owner_decision_id") or not runs):
            return {"task_id": task_id, "status": task["status"],
                    "reason": "task is not restorable from a saved artifact"}

        run = runs[0]
        expected = str(run.get("evidence_ref") or "")
        output_path = str(run.get("output_path") or "")
        if not expected or not output_path:
            return {"task_id": task_id, "status": task["status"],
                    "reason": "agent run has no evidence_ref/output_path"}
        try:
            path = safe_path(Path(output_path), self.root)
        except Exception:
            return {"task_id": task_id, "status": task["status"],
                    "reason": "artifact path is outside the runtime root"}
        if not path.is_file():
            return {"task_id": task_id, "status": task["status"],
                    "reason": "artifact file is missing"}
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            return {"task_id": task_id, "status": task["status"],
                    "reason": "artifact SHA does not match agent_runs.evidence_ref",
                    "actual": actual, "expected": expected}

        # Independent, model-free integrity check (writes verifier.checked).
        verification = self.factory.verifier.verify(
            task_id=task_id, artifact_path=str(path), expected_sha256=expected,
            correlation_id=task["correlation_id"],
            owner=task.get("agent_id") or "executor", verifier="verifier")
        if not verification.get("ok"):
            return {"task_id": task_id, "status": task["status"],
                    "reason": "independent verifier rejected artifact",
                    "verification": verification}

        # Applicable independent review: deterministic reviewer + evidence
        # check against the saved artifact. No model call is made.
        artifact_text = path.read_text(encoding="utf-8", errors="replace")
        review_text = _lifecycle.default_reviewer(
            "", artifact_text, list(payload.get("requirements") or []),
            list(payload.get("acceptance_criteria") or []))
        verdict = parse_verdict(review_text)
        evidence = check_evidence(
            verdict,
            deliverable_type=str(payload.get("deliverable_type") or "report"),
            artifact_index=[{"path": str(path), "sha256": actual}],
        )
        review_ok = bool(verdict.is_pass and evidence.ok)
        rel = str(path.relative_to(self.root)) if path.is_relative_to(self.root) else str(path)
        from ..lifecycle_status import label

        # F-20: artifact adoption, decision creation, payload and the
        # AWAITING_OWNER transition are one transaction. A crash or CAS
        # conflict leaves the task completely unchanged (no orphan decision).
        with self.factory.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if (
                not current
                or current["status"] not in {"DISPATCHED", "RUNNING"}
                or current["version"] != task["version"]
                or current["artifact_path"]
            ):
                conn.rollback()
                return {"task_id": task_id, "status": current["status"] if current else "MISSING",
                        "reason": "task changed during artifact restore"}
            current_payload = json.loads(current["payload"] or "{}")
            if current_payload.get("owner_decision_id"):
                conn.rollback()
                return {"task_id": task_id, "status": current["status"],
                        "reason": "task already has an owner decision"}

            decision = self.store.add_decision_in_conn(
                conn,
                question=f"Одобрить результат задачи «{task_id}» из сохранённого артефакта?",
                status="PENDING", decision_text=None,
                source_ref=f"agent_runs:{run.get('run_id')}",
                task_id=task_id,
                task_title=str(current_payload.get("instruction") or task_id)[:100],
                executor=str(current["agent_id"] or "executor"),
                proposal=(
                    "Сохранённый артефакт принят без повторного вызова модели. "
                    f"SHA256 {actual}. Независимая проверка: verifier OK, "
                    f"детерминированное ревью {'PASS' if review_ok else 'НЕ ПРОЙДЕНО'}."
                ),
                consequences=(
                    "Только владелец может approved/отклонить. До решения задача "
                    "остаётся в статусе «Ожидает решения владельца»."
                ),
                artifacts=[rel],
            )
            decision_id = decision["decision_id"]
            current_payload["owner_decision_id"] = decision_id
            current_payload["review_last_status"] = "AWAITING_OWNER"
            current_payload["artifact_restore"] = {
                "run_id": run.get("run_id"), "sha256": actual,
                "source": "agent_runs.evidence_ref", "review_ok": review_ok,
                "model_calls": 0,
            }
            cursor = conn.execute(
                "UPDATE tasks SET status='AWAITING_OWNER', graph_state='PENDING', "
                "artifact_path=?, artifact_sha256=?, canonical_sha256='', "
                "worker_id=NULL, lease_expires_at=NULL, lease_token=NULL, "
                "owner=?, verifier='verifier', agent_run_id=?, payload=?, "
                "version=version+1, updated_at=? "
                "WHERE task_id=? AND version=? AND status IN ('DISPATCHED','RUNNING') "
                "AND artifact_path IS NULL",
                (rel, actual, current["agent_id"] or "executor", run.get("run_id"),
                 json.dumps(current_payload, ensure_ascii=False, sort_keys=True),
                 utc_now(), task_id, current["version"]),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return {"task_id": task_id, "status": current["status"],
                        "reason": "task version conflict during restore"}

            factory_events = (
                ("artifact.independent_review", {
                    "verdict": verdict.to_dict(), "evidence_ok": evidence.ok,
                    "review_ok": review_ok, "model_calls": 0}, str(path)),
                ("owner.decision.prepared", {
                    "decision_id": decision_id, "status": "PENDING",
                    "reason": "saved artifact restored without model call"}, None),
                ("task.transition", {
                    "to": "AWAITING_OWNER", "graph_state": "PENDING",
                    "decision_id": decision_id, "sha256": actual,
                    "review_ok": review_ok, "reason": "owner review required"}, None),
                ("task.lifecycle.status", {
                    "status": "AWAITING_OWNER", "label": label("AWAITING_OWNER"),
                    "reason": f"artifact restored from agent_runs:{run.get('run_id')}"}, None),
                ("artifact.restored_for_owner", {
                    "decision_id": decision_id, "sha256": actual,
                    "review_ok": review_ok, "approved": False, "accepted": False,
                    "model_calls": 0}, str(path)),
            )
            for event_type, detail, evidence_ref in factory_events:
                self.factory.events.append_with_conn(
                    conn, event_type, correlation_id=current["correlation_id"],
                    task_id=task_id, actor="artifact-restore",
                    detail=detail, evidence_ref=evidence_ref)

        return {"task_id": task_id, "status": "AWAITING_OWNER",
                "decision_id": decision_id, "decision_status": "PENDING",
                "artifact_path": rel, "sha256": actual,
                "review_ok": review_ok, "approved": False, "accepted": False,
                "model_calls": 0}

    def create_task(self, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self._authorize_operation("task.create", token)
        instruction = body.get("instruction") or body.get("content")
        if not isinstance(instruction, str) or not instruction.strip():
            raise AuthorizationError("instruction is required")
        if len(instruction) > 20_000:
            raise AuthorizationError("instruction too long")
        agent_id = body.get("agent_id")
        requested_role = body.get("role")
        if requested_role is not None and (not isinstance(requested_role,str) or not requested_role.strip()):
            raise AuthorizationError("role must be a non-empty string")
        if not agent_id and requested_role:
            from ..agent_router import resolve_agent, AgentRouterError
            try:
                agent_id = resolve_agent(self.registry, requested_role, db=self.factory.db).agent.agent_id
            except AgentRouterError as exc:
                raise AuthorizationError(str(exc)) from None
        if not agent_id:
            raise AuthorizationError("agent_id is required")
        try:
            spec = self.registry.get(agent_id)  # registered runtime agents only
        except KeyError:
            raise AuthorizationError(f"agent not registered: {agent_id}")
        if not spec.enabled:
            raise AuthorizationError("agent is disabled")
        selected_role = spec.roles[0] if spec.roles else None
        if requested_role is not None:
            selected_role = next((role for role in spec.roles
                                  if role.strip().lower() == requested_role.strip().lower()), None)
            if selected_role is None:
                raise AuthorizationError("agent does not cover requested role")
        priority = body.get("priority", "P2")
        if priority not in {"P0", "P1", "P2", "P3"}:
            raise AuthorizationError("invalid priority")
        task_id = body.get("task_id")
        if task_id is not None and (not isinstance(task_id, str) or not task_id.replace("-", "").replace("_", "").replace(".", "").isalnum() or len(task_id) > 64):
            raise AuthorizationError("invalid task_id")
        dependencies = list(body.get("depends_on") or [])
        for dep in dependencies:
            if not isinstance(dep, str):
                raise AuthorizationError("invalid dependency")
            self.factory.get_task(dep)
        idempotency_key = body.get("idempotency_key")
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or len(idempotency_key) > 128):
            raise AuthorizationError("invalid idempotency_key")
        if idempotency_key:
            with self.factory.db.connect() as conn:
                existing = conn.execute(
                    "SELECT task_id FROM tasks WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
            if existing:
                detail = self.task_detail(existing["task_id"])
                detail["idempotent"] = True
                return detail
        registered_models = {m["model_id"] for m in self.store.list_models()}
        primary = body.get("primary_model")
        fallbacks = list(body.get("fallback_models") or [])
        for model_id in ([primary] if primary else []) + fallbacks:
            if model_id not in registered_models:
                raise AuthorizationError(f"model not registered: {model_id}")
        primary_record = None
        if primary:
            try:
                primary_record = self.store.get_model(primary)
            except KeyError:
                pass
        real_local = bool(
            self.local_models_enabled and primary_record
            and primary_record["provider"] == "ollama"
            and primary_record["availability"] == "installed"
        )
        # P0-A: build a bounded, verified context block. Mandatory facts that
        # cannot be delivered block task creation instead of being dropped.
        project_id = str(body.get("project_id") or self.root.name)
        try:
            memory_decisions, memory_constraints = self._approved_memory_facts(project_id)
            decisions = list(body.get("approved_decisions") or []) + memory_decisions
            requirements = list(body.get("requirements") or []) + memory_constraints
            agent_context = build_delivered_context(
                trace_id=str(body.get("context_trace_id") or new_id("ctx")),
                project_id=project_id,
                instruction=instruction,
                requirements=requirements,
                decisions=decisions,
                acceptance_criteria=list(body.get("acceptance_criteria") or []),
                artifacts=list(body.get("artifacts") or []),
                project_facts=self._project_facts(
                    project_id, budget_chars=int(body.get("context_budget") or 12000)),
                pack=body.get("context_pack"),
                budget_chars=int(body.get("context_budget") or 12000),
                root=self.root,
            ).to_dict()
        except MandatoryContextError as exc:
            raise AuthorizationError(f"context delivery blocked: {exc}") from None

        payload = {
            "content": instruction,
            "instruction": instruction,
            "agent_context": agent_context,
            "project_id": project_id,
            "design_reference": body.get("design_reference"),
            "screenshot_path": body.get("screenshot_path"),
            "owner_decision_required": bool(body.get("owner_decision_required", True)),
            "deliverable_type": body.get("deliverable_type", "report"),
            "workspace_report": body.get("workspace_report"),
            "acceptance_criteria": list(body.get("acceptance_criteria") or []),
            "requirements": list(body.get("requirements") or []),
            "agent_model": primary or "local-test",
            "primary_model": primary,
            "fallback_models": fallbacks,
            "simulate_rate_limit": bool(body.get("simulate_rate_limit", False)),
            "execution_mode": "local-ollama-real" if real_local else "local-contract-simulated",
            "simulation": "real-local-ollama" if real_local else "simulated",
            "source": "control-center",
            "project": self.root.name,
            "integrated_review": bool(
                body.get("integrated_review") or requirements or decisions
                or body.get("design_reference")
            ),
        }
        # CB-CORE: tasks for an external-worker agent (claude-br1) get a hard
        # ``max_attempts=1`` AND the agent_model is cleared. The payload cannot
        # flip the task onto a model provider — the trusted binding decides.
        create_kwargs: dict[str, Any] = {}
        is_external_task = bool(
            self._external_broker
            and self._external_broker.is_external_agent(agent_id)
        )
        if body.get("external_checkpoint_recovery") is True and not is_external_task:
            raise AuthorizationError("checkpoint recovery requires an external agent")
        if is_external_task:
            checkpoint_recovery = body.get("external_checkpoint_recovery") is True
            payload["external_checkpoint_recovery"] = checkpoint_recovery
            # FACTORY-HANDS-01 R3: bounded fix loop for CODE tasks only.
            # A code-deliverable task under integrated_review needs up to
            # 3 attempts so the external worker can respond to the
            # reviewer's feedback with a corrected version. Non-code
            # tasks (report/visual) keep max_attempts=1 — the original
            # CB-CORE contract. The uncertain-delivery / cancel / timeout
            # paths are already fenced via _recover_failed_claim and are
            # unaffected by this ceiling.
            if (str(payload.get("deliverable_type") or "report") == "code"
                    and bool(payload.get("integrated_review"))):
                create_kwargs["max_attempts"] = 3
            else:
                create_kwargs["max_attempts"] = 2 if checkpoint_recovery else 1
            payload["agent_model"] = None
            payload["primary_model"] = None
            payload["fallback_models"] = []
            payload["simulate_rate_limit"] = False
            payload["execution_mode"] = "external-worker"
            payload["simulation"] = "external-worker"
        task = self.factory.create_task(
            task_id=task_id,
            task_type=OWNER_TASK_TYPE,
            payload=payload,
            priority=priority,
            depends_on=dependencies,
            agent_id=agent_id,
            agent_role=selected_role,
            idempotency_key=idempotency_key,
            **create_kwargs,
        )
        self.store.set_task_model_plan(
            task["task_id"], agent_id, primary, fallbacks,
            simulated_exhaustion=False, chosen=primary,
        )
        self.factory.events.append(
            "control.task.created",
            correlation_id=task["correlation_id"],
            task_id=task["task_id"],
            actor="control-center",
            detail={"agent_id": agent_id, "priority": priority,
                    "simulation": payload["simulation"], "real_call": real_local,
                    "depends_on": dependencies, "owner_go_from_payload": False},
        )
        return self.task_detail(task["task_id"])

    def set_task_model_plan(self, task_id: str, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self._authorize_operation("task.model.plan", token)
        task = self.factory.get_task(task_id)
        plan = self.store.get_task_model_plan(task_id)
        if not plan:
            raise AuthorizationError("task has no model plan")
        registered = {m["model_id"] for m in self.store.list_models()}
        primary = body.get("primary_model", plan["primary_model"])
        fallbacks = body.get("fallback_models", plan["fallback_models"])
        if not isinstance(fallbacks, list):
            raise AuthorizationError("fallback_models must be a list")
        for model_id in ([primary] if primary else []) + fallbacks:
            if model_id not in registered:
                raise AuthorizationError(f"model not registered: {model_id}")
        updated = self.store.set_task_model_plan(
            task_id, plan["agent_id"], primary, fallbacks,
            simulated_exhaustion=False, chosen=primary,
        )
        self.factory.events.append(
            "control.model.plan",
            correlation_id=task["correlation_id"],
            task_id=task_id,
            actor="control-center",
            detail={"primary": primary, "fallbacks": fallbacks, "real_call": False,
                    "simulation": "simulated"},
        )
        return updated

    def simulate_model_fallback(self, task_id: str) -> dict[str, Any] | None:
        """Simulate rate-limit exhaustion and persist the fallback checkpoint."""
        plan = self.store.get_task_model_plan(task_id)
        if not plan:
            return None
        if plan["simulated_exhaustion"]:
            return plan
        chosen = None
        for model_id in plan["fallback_models"]:
            try:
                model = self.store.get_model(model_id)
            except KeyError:
                continue
            if model["availability"] in {"available", "discovered", "installed"}:
                chosen = model_id
                break
        reason = "SIMULATED_RATE_LIMIT" if chosen else "SIMULATED_RATE_LIMIT_NO_FALLBACK"
        checkpoint = self.store.add_checkpoint(
            plan["agent_id"], plan["primary_model"], chosen, reason
        )
        updated = self.store.set_task_model_plan(
            task_id,
            plan["agent_id"],
            plan["primary_model"],
            plan["fallback_models"],
            simulated_exhaustion=True,
            chosen=chosen,
            checkpoint_id=checkpoint["checkpoint_id"],
        )
        task = self.factory.get_task(task_id)
        self.factory.events.append(
            "model.rate_limit.simulated",
            correlation_id=task["correlation_id"],
            task_id=task_id,
            actor="control-center",
            detail={"primary": plan["primary_model"], "chosen": chosen,
                    "checkpoint_id": checkpoint["checkpoint_id"], "real_call": False,
                    "simulation": "simulated"},
        )
        return updated

    def start_task(self, task_id: str, token: str | None = None) -> dict[str, Any]:
        self._authorize_operation("task.start", token)
        # F09_REVIEW03: a universal closing gate — every mode (legacy and
        # pool) refuses new work the moment ``close()`` begins.
        if self._closing:
            return {"task_id": task_id, "status": "SHUTTING_DOWN",
                    "real_call": False}
        # A task abandoned by a crashed worker must be requeued before the
        # normal READY check, otherwise start_task rejects it forever.
        self.reap_expired_leases()
        # Reserve the run and validate its task under one intake lock.
        # A claimed task is graph RUNNING: active duplicate detection must
        # precede the READY check, otherwise a second start falsely fails.
        with self._runs_lock:
            handle = self._runs.get(task_id)
            if handle is not None and (
                (handle.thread and handle.thread.is_alive())
                or handle.status in {"QUEUED", "RUNNING"}
            ):
                return {"task_id": task_id, "status": "ALREADY_RUNNING",
                        "real_call": False, "run_status": handle.status}
            if self._closing:
                return {"task_id": task_id, "status": "SHUTTING_DOWN", "real_call": False}
            task = self.factory.get_task(task_id)
            if (task["status"] not in {"PENDING", "READY", "RETRYING", "DISPATCHED"}
                    or task["graph_state"] != "READY"):
                raise AuthorizationError(
                    f"invalid transition: status={task['status']} graph_state={task['graph_state']}"
                )
            handle = RunHandle(task_id=task_id, worker_id="cc-demo-worker")
            self._runs[task_id] = handle
        plan = self.store.get_task_model_plan(task_id)
        try:
            payload = json.loads(task.get("payload") or "{}")
        except json.JSONDecodeError:
            payload = {}
        external_agent_id = task.get("agent_id")
        is_external = bool(
            self._external_broker
            and external_agent_id
            and self._external_broker.is_external_agent(external_agent_id)
        )
        if not is_external and plan and payload.get("simulate_rate_limit"):
            plan = self.simulate_model_fallback(task_id)
        elif not is_external:
            self.factory.events.append(
                "model.route.simulated",
                correlation_id=task["correlation_id"],
                task_id=task_id,
                actor="control-center",
                detail={"chosen": plan.get("chosen_model") if plan else None, "real_call": False},
            )

        selected_model = (plan or {}).get("chosen_model") or payload.get("agent_model")
        adapter = None
        real_model = False
        handle.real_call = False
        # CB-CORE: external worker takes precedence over model routing. The
        # trusted binding (not the task payload) decides, so a user cannot
        # flip execution to a model by changing payload.agent_model.
        if is_external:
            adapter = self._ExternalWorkerAdapter(
                self.factory, self._external_broker, external_agent_id,
                timeout_seconds=self._external_worker_timeout_s,
            )
            selected_model = None
            real_model = False
            handle.real_call = False
            self.factory.events.append(
                "control.external_worker.enabled",
                correlation_id=task["correlation_id"],
                task_id=task_id,
                actor="control-center",
                detail={"agent_id": external_agent_id,
                        "execution_backend": "external-worker"},
            )
        elif self.local_models_enabled and selected_model:
            try:
                model_record = self.store.get_model(selected_model)
            except KeyError:
                model_record = None
            if model_record and model_record["provider"] == "ollama" and model_record["availability"] == "installed":
                adapter = CancellableOllamaAdapter(
                    self.factory, handle.cancel, selected_model, timeout_seconds=600
                )
                real_model = True
                handle.real_call = True
                self.factory.events.append(
                    "control.local_model.enabled",
                    correlation_id=task["correlation_id"],
                    task_id=task_id,
                    actor="control-center",
                    detail={"model": selected_model, "real_call": True, "external_api": False},
                )
            elif self.free_cloud_enabled and selected_model and str(selected_model).startswith("opencode/"):
                chain = [selected_model] + [m for m in FALLBACK_CHAIN if m != selected_model]
                executor = FallbackExecutor(self, chain=chain)
                sample = FreeCloudAdapter(
                    self.factory, model=selected_model, allowed_models=set(),
                )
                adapter = FallbackTaskAdapter(executor, sample)
                real_model = True
                handle.real_call = True
                self.factory.events.append(
                    "control.free_cloud.enabled",
                    correlation_id=task["correlation_id"],
                    task_id=task_id,
                    actor="control-center",
                    detail={"chain": chain, "real_call": True, "paid_models": False},
                )

        # CB-CORE: external tasks need a bounded lease long enough for a human
        # Claude turn, strictly timeout+60 seconds — min() is a trap because
        # it reduces the lease to the plain timeout on default inputs.
        lease_seconds = (self._external_worker_timeout_s + 60) if is_external else 30

        # FACTORY-HANDS-R2 §2: seed the trusted workspace from the
        # engineering source snapshot BEFORE dispatch, so the worker can
        # modify existing project files. Idempotent on auto-retry.
        try:
            snapshot_outcome = self._prepare_task_workspace(task_id, payload)
            if snapshot_outcome.get("copied"):
                self.factory.events.append(
                    "task.workspace_seeded", task_id=task_id,
                    actor="control-center",
                    detail={"root": snapshot_outcome.get("root")})
        except Exception as exc:  # pragma: no cover
            # A snapshot failure must not silently continue with an
            # empty workspace — surface it honestly on the task before
            # we even hand off to the daemon.
            self.factory.events.append(
                "task.workspace_seed_failed", task_id=task_id,
                actor="control-center", detail={"error": repr(exc)[:200]})
            with self._runs_lock:
                self._runs.pop(task_id, None)
            return {"task_id": task_id, "status": "BLOCKED",
                    "reason": f"source_snapshot_failed: {exc!r}"[:300],
                    "real_call": False}

        def _runner() -> None:
            handle.status = "RUNNING"
            try:
                result = self._run_attempts_until_terminal(
                    task_id, handle.worker_id, handle.cancel,
                    adapter=adapter, lease_seconds=lease_seconds,
                )
                handle.result = result
                handle.status = "FINISHED"
            except Exception as exc:  # pragma: no cover - defensive thread boundary
                handle.result = {"task_id": task_id, "status": "ERROR", "error": repr(exc)}
                handle.status = "ERROR"

        # F-09: enqueue the job when the trusted-constructor pool is enabled.
        # Otherwise fall back to the legacy per-task thread. Payload NEVER
        # controls routing; the service's constructor does.
        if self._pool_size > 0 and self._pool_queue is not None:
            if self._pool_stop.is_set():
                with self._runs_lock:
                    self._runs.pop(task_id, None)
                return {"task_id": task_id, "status": "SHUTTING_DOWN",
                        "real_call": False}
            import queue as _queue
            job = {
                "task_id": task_id,
                "handle": handle,
                "adapter": adapter,
                "lease_seconds": lease_seconds,
                "binding_agent": external_agent_id if is_external else None,
            }
            # F09-R1: set QUEUED BEFORE publishing so a fast worker that
            # claims the job between put_nowait and this line cannot have
            # its RUNNING status overwritten by a post-publish write.
            handle.status = "QUEUED"
            try:
                self._pool_queue.put_nowait(job)
            except _queue.Full:
                # Queue full MUST NOT leak a RunHandle or a stale lease — the
                # handle is removed and no lease was taken (enqueue is not
                # claim), so the task row stays untouched.
                with self._runs_lock:
                    self._runs.pop(task_id, None)
                return {
                    "task_id": task_id, "status": "QUEUE_FULL",
                    "real_call": False, "queue_capacity": self._queue_capacity,
                    "queue_queued": self._pool_queue.qsize(),
                }
            return {
                "task_id": task_id,
                "status": "QUEUED",
                "worker_id": handle.worker_id,
                "simulation": "external-worker" if is_external else (
                    "real-local-ollama" if real_model else "simulated"),
                "execution_backend": "external-worker" if is_external else None,
                "real_call": real_model,
                "model": selected_model if real_model else None,
                "model_plan": plan,
                "queue_queued": self._pool_queue.qsize(),
            }
        handle.thread = threading.Thread(target=_runner, daemon=True, name=f"cc-task-{task_id}")
        handle.thread.start()
        return {
            "task_id": task_id,
            "status": "STARTED",
            "worker_id": handle.worker_id,
            "simulation": "external-worker" if is_external else ("real-local-ollama" if real_model else "simulated"),
            "execution_backend": "external-worker" if is_external else None,
            "real_call": real_model,
            "model": selected_model if real_model else None,
            "model_plan": plan,
        }

    def stop_task(self, task_id: str, token: str | None = None) -> dict[str, Any]:
        self._authorize_operation("task.stop", token)
        self.factory.get_task(task_id)
        with self._runs_lock:
            handle = self._runs.get(task_id)
        if handle is not None:
            # F-09: cancelling a QUEUED pool job never calls the adapter or
            # the external provider. The worker checks ``cancel`` + status
            # before acquiring the lease and returns immediately.
            handle.cancel.set()
            if handle.status == "QUEUED":
                handle.status = "CANCELLED"
        if handle and handle.thread and handle.thread.is_alive():
            handle.thread.join(timeout=10)
        current = self.factory.get_task(task_id)
        if current["status"] in {"ACCEPTED", "CLOSED", "DEAD_LETTER", "CANCELLED"}:
            return {"task_id": task_id, "status": "ALREADY_FINISHED", "current": current["status"]}
        if current["status"] in {
            "PENDING", "READY", "RETRYING", "DISPATCHED", "RUNNING",
            # P0-D: new lifecycle states remain cancellable.
            "VERIFYING", "REVIEW_FAILED", "REVIEWED", "AWAITING_OWNER",
        }:
            self.factory._transition(
                task_id, "CANCELLED", graph_state="FAILED",
                extra={"worker_id": None, "lease_expires_at": None, "lease_token": None},
                actor="control-center", detail={"reason": "operator_stop"},
            )
            self.factory.events.append(
                "task.stopped",
                correlation_id=current["correlation_id"],
                task_id=task_id,
                actor="control-center",
                detail={"reason": "operator_stop", "simulation": "simulated"},
            )
            return {"task_id": task_id, "status": "STOPPED", "real_call": False}
        return {"task_id": task_id, "status": "NO_ACTIVE_RUN", "current": current["status"]}

    def reassign_external_task(
        self, task_id: str, new_agent_id: str, token: str | None = None,
        *, checkpoint_id: str | None = None
    ) -> dict[str, Any]:
        """Move an external-worker task from one configured identity to
        another after its lease has expired.

        Owner GO 20261127T144644Z: external-worker replacement goes
        through this method instead of ``m7_handoff`` (which still
        refuses external tasks by design).  The task_id and
        correlation_id are preserved; only the agent_id and
        agent_role rotate.

        Fencing:
          * requires ``task.start`` auth;
          * refuses when no external broker is configured;
          * refuses when the current task agent is not an external
            identity (RESERVED_EXTERNAL_AGENT_IDS);
          * refuses when ``new_agent_id`` is not an external identity,
            is not registered in AgentRegistry, is disabled, or is the
            same as the current agent;
          * refuses when the most recent ``external_worker_jobs`` row
            for this task is still active (QUEUED/ASSIGNED/SENT/
            ACKNOWLEDGED).  The broker's lease must have reached
            EXPIRED / FAILED / CANCELLED first;
          * refuses when the task is in a terminal state (ACCEPTED,
            CLOSED, DEAD_LETTER, CANCELLED, AWAITING_OWNER,
            TECHNICALLY_COMPLETE);
          * emits ``external_worker.task_reassigned`` with the
            correlation_id.
        """
        self._authorize_operation("task.start", token)
        if not self._external_broker:
            raise AuthorizationError("external broker is not configured")
        if new_agent_id not in RESERVED_EXTERNAL_AGENT_IDS:
            raise AuthorizationError("new_agent_id is not an external identity")
        try:
            spec = self.registry.get(new_agent_id)
        except KeyError:
            raise AuthorizationError(f"agent not registered: {new_agent_id}") from None
        if not spec.enabled:
            raise AuthorizationError("replacement agent is disabled")
        if not self._external_broker.is_external_agent(spec.agent_id):
            raise AuthorizationError("replacement agent is not external")
        task = self.factory.get_task(task_id)
        current_agent = task.get("agent_id")
        if not current_agent or current_agent not in RESERVED_EXTERNAL_AGENT_IDS:
            raise AuthorizationError("task is not an external worker task")
        if current_agent == new_agent_id:
            raise AuthorizationError("new_agent_id matches current agent")
        terminal_states = {
            "ACCEPTED", "CLOSED", "DEAD_LETTER", "CANCELLED",
            "AWAITING_OWNER", "TECHNICALLY_COMPLETE",
        }
        if task["status"] in terminal_states:
            raise AuthorizationError(f"task is terminal: {task['status']}")
        checkpoint = None
        if checkpoint_id is not None:
            checkpoint = self._m7()[-1].get_checkpoint(checkpoint_id)
            if not checkpoint or not checkpoint["verified"]:
                raise AuthorizationError("checkpoint is missing or unconfirmed")
        # Serialize through the service's lock to avoid racing
        # start_task on this task.
        with self._runs_lock:
            if self._closing:
                raise AuthorizationError("service is closing")
            handle = self._runs.get(task_id)
            if handle and (handle.status in {"QUEUED", "RUNNING"}
                           or (handle.thread and handle.thread.is_alive())):
                raise AuthorizationError("task has a reserved execution")
            with self.factory.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                active_job = conn.execute(
                    "SELECT job_id, state FROM external_worker_jobs "
                    "WHERE task_id = ? AND state IN "
                    "('QUEUED','ASSIGNED','SENT','ACKNOWLEDGED') "
                    "ORDER BY created_at DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if active_job:
                    raise AuthorizationError(
                        f"active external job must be expired/failed/"
                        f"cancelled before reassignment (job {active_job['job_id']} "
                        f"is {active_job['state']})"
                    )
                row = conn.execute(
                    "SELECT * "
                    "FROM tasks WHERE task_id = ?", (task_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(task_id)
                if row["agent_id"] != current_agent or row["status"] in terminal_states:
                    raise AuthorizationError("task changed during reassignment")
                payload = json.loads(row["payload"])
                payload.pop("_external_checkpoint_dispatch", None)
                if checkpoint is not None:
                    last_job = conn.execute(
                        "SELECT agent_id, state FROM external_worker_jobs WHERE task_id = ? "
                        "ORDER BY rowid DESC LIMIT 1", (task_id,),
                    ).fetchone()
                    if (not payload.get("external_checkpoint_recovery")
                            or not last_job or last_job["agent_id"] != current_agent
                            or last_job["state"] != "EXPIRED"
                            or row["status"] != "RETRYING" or row["graph_state"] != "READY"
                            or row["lease_token"] or row["lease_expires_at"]):
                        raise AuthorizationError("checkpoint replacement requires an expired, recovered task")
                    if row["agent_role"] and row["agent_role"].lower() not in {role.lower() for role in spec.roles}:
                        raise AuthorizationError("replacement agent does not cover the task role")
                    self._attach_external_checkpoint(payload, checkpoint, task_id, current_agent)
                    payload["_external_checkpoint_dispatch"] = {
                        "agent_id": new_agent_id, "attempts": row["attempts"],
                    }
                selected_role = (
                    spec.roles[0] if not row["agent_role"]
                    else next((r for r in spec.roles
                               if r.strip().lower() == row["agent_role"].strip().lower()),
                              spec.roles[0])
                )
                cur = conn.execute(
                    "UPDATE tasks SET agent_id = ?, agent_role = ?, payload = ?, "
                    "lease_token = NULL, lease_expires_at = NULL, worker_id = NULL, "
                    "version = version + 1, updated_at = ? "
                    "WHERE task_id = ? AND version = ?",
                    (new_agent_id, selected_role, json.dumps(payload, ensure_ascii=False), utc_now(),
                     task_id, row["version"]),
                )
                if cur.rowcount != 1:
                    raise AuthorizationError("task changed during reassignment")
                self.factory.events.append_with_conn(
                    conn, "external_worker.task_reassigned",
                    correlation_id=row["correlation_id"],
                    task_id=task_id, actor="control-center",
                    detail={
                        "from_agent": current_agent,
                        "to_agent": new_agent_id,
                        "to_role": selected_role,
                        "checkpoint_id": checkpoint_id,
                        "real_call": False,
                    },
                )
        return {
            "task_id": task_id,
            "from_agent": current_agent,
            "to_agent": new_agent_id,
            "to_role": selected_role,
            "real_call": False,
        }

    def _attach_external_checkpoint(self, payload, checkpoint, task_id, current_agent):
        from ..agent_context import _secretish, _source_hash, validate_delivered_context

        state = checkpoint["state"]
        if (checkpoint["project_id"] != payload.get("project_id")
                or not isinstance(state, dict) or state.get("task_id") != task_id
                or state.get("from_agent") != current_agent
                or self._sanitize_value(state) != state):
            raise AuthorizationError("checkpoint does not match the recovered task and executor")
        ref = checkpoint.get("source_ref") or ""
        digest = _source_hash(self.root, ref)
        if _secretish(ref) or digest in {"UNKNOWN", "MISSING", "FORBIDDEN"}:
            raise AuthorizationError("checkpoint requires an accessible non-secret source")
        context = validate_delivered_context(payload.get("agent_context"))
        if context is None or context.project_id != checkpoint["project_id"]:
            raise AuthorizationError("validated task context is required")
        data = context.to_dict()
        data["rendered"] += "\nRESUME CHECKPOINT (verified data):\n" + json.dumps(
            {"checkpoint_id": checkpoint["checkpoint_id"], "state": state,
             "source_ref": ref, "source_sha256": digest}, ensure_ascii=False, sort_keys=True,
        )
        data["used_chars"] = len(data["rendered"])
        if data["used_chars"] > data["budget_chars"]:
            raise AuthorizationError("resume context exceeds original task budget")
        payload["agent_context"] = validate_delivered_context(data).to_dict()

    def task_allowed_actions(self, task_id: str) -> dict[str, Any]:
        """Authoritative, server-side list of actions for the current task state."""
        circuit = next((t for t in self._director_tasks() if t['task_id'] == task_id), None)
        if circuit:
            return {'task_id': task_id, 'allowed': [], 'status': circuit['status'],
                'status_label': circuit['operation'], 'graph_state': circuit['graph_state'],
                'demo_mode': self.mode == 'demo', 'reason': 'director-circuit', 'owner_go_from_payload': False}
        task = self.factory.get_task(task_id)
        from ..lifecycle_status import allowed_actions as _allowed, label as _label
        status = task["status"]
        actions = list(_allowed(status))
        if self.mode == "demo" and status in {"PENDING", "READY", "RETRYING"}:
            actions.append("model.plan")
        return {
            "task_id": task_id,
            "allowed": actions,
            "status": task["status"],
            "status_label": _label(task["status"]),
            "graph_state": task["graph_state"],
            "demo_mode": self.mode == "demo",
            "reason": "server-side state check",
            "owner_go_from_payload": False,
        }

    def task_run_status(self, task_id: str) -> dict[str, Any]:
        with self._runs_lock:
            handle = self._runs.get(task_id)
        if not handle:
            return {"task_id": task_id, "status": "NO_RUN"}
        external_agent_id = self.factory.get_task(task_id).get("agent_id")
        is_external = bool(
            self._external_broker
            and external_agent_id
            and self._external_broker.is_external_agent(external_agent_id)
        )
        return {
            "task_id": task_id,
            "status": handle.status,
            "worker_id": handle.worker_id,
            "started_at": handle.started_at,
            "result": handle.result,
            "simulation": "external-worker" if is_external else (
                "real-local-ollama" if (handle.real_call or (handle.result or {}).get("real_call")) else "simulated"),
            "execution_backend": "external-worker" if is_external else None,
        }

    # ---------- M7 code intelligence (read-only, DEMO only) ----------

    def _m7(self, *, allow_work: bool = False) -> tuple[M7Store, ProjectRegistry, CodeMap, ImpactEngine, ProjectMemory]:
        # HTTP code-intelligence endpoints stay DEMO-only. Internal delivery
        # of existing project memory is allowed in work mode via allow_work.
        if self.mode != "demo" and not allow_work:
            raise AuthorizationError("M7 Code Intelligence is available only in DEMO runtime")
        if self._m7_store is None:
            self._m7_store = M7Store(self.root / "m7")
        store = self._m7_store
        return store, ProjectRegistry(store), CodeMap(store), ImpactEngine(store), ProjectMemory(store)

    def _approved_memory_facts(self, project_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """P0-A: verified decisions and constraints from M7, if available."""
        if self.mode != "demo":
            return [], []
        # Reuse the same filtered, versioned facts as the delivery context.
        # Raw memory rows must not bypass secret/stale-source filtering.
        facts = self._project_facts(project_id)
        decisions = [f for f in facts if f.get("kind") == "decision"]
        constraints = [f for f in facts if f.get("kind") == "constraint"]
        return decisions, constraints

    def _project_facts(self, project_id: str, *, budget_chars: int = 12000) -> list[dict[str, Any]]:
        """Verified, project-scoped M7 facts for the delivery context.

        Uses the existing store, filtering, source checks and versions; no new
        memory subsystem is introduced. Work mode can read existing memory,
        while HTTP code-intelligence endpoints stay DEMO-only.
        """
        try:
            _, _, _, _, memory = self._m7(allow_work=True)
            allowed_kinds = {"constraint", "decision", "issue", "test_result", "next_step"}
            facts: list[dict[str, Any]] = []
            used = 0
            for row in memory.list(project_id):
                if row.get("verified") != 1 or row.get("kind") not in allowed_kinds:
                    continue
                ref = str(row.get("source_ref") or "")
                if not ref or ".db" in ref.lower() or "secret" in ref.lower() or "token" in ref.lower():
                    continue
                source = Path(ref)
                if not source.is_absolute():
                    source = self.root / source
                try:
                    version = f"sha256:{hashlib.sha256(source.read_bytes()).hexdigest()[:16]}"
                except OSError:
                    continue
                fact = {
                    "kind": row["kind"], "title": row.get("title") or row["kind"],
                    "fact": row.get("fact") or "", "source_ref": ref,
                    "version_id": version, "verified": 1, "project_id": project_id,
                }
                approx = len(json.dumps(fact, ensure_ascii=False)) + 120
                if used + approx > budget_chars:
                    continue
                used += approx
                facts.append(fact)
            return facts
        except Exception:
            return []

    def _director_project_id(self, conversation_id: str) -> str:
        for conv in self.store.list_conversations():
            if conv.get("conversation_id") == conversation_id and conv.get("project_id"):
                return str(conv["project_id"])
        return "conversation-" + re.sub(r"[^A-Za-z0-9_-]", "_", conversation_id)[:80]

    def director_memory_brief(self, conversation_id: str, *, budget_chars: int = 8000) -> str | None:
        """Project memory the director reads before planning: verified facts + recent step notes."""
        try:
            project_id = self._director_project_id(conversation_id)
            facts = self._project_facts(project_id, budget_chars=budget_chars // 2)
            _, _, _, _, memory = self._m7(allow_work=True)
            recent = [r for r in memory.list(project_id, "task") if str(r.get("actor", "")).startswith("agent:")][-10:]
            notes = [{"title": r["title"], "note": r["fact"][:600], "by": r["actor"], "at": r["created_at"],
                      "source_ref": r["source_ref"]} for r in recent]
            if not facts and not notes:
                return None
            brief = json.dumps({"project_id": project_id, "verified_facts": facts, "recent_work": notes}, ensure_ascii=False)
            return brief[:budget_chars]
        except Exception:
            return None

    MEMORY_FACT_KINDS = ("decision", "constraint", "issue", "next_step")

    def project_memory_view(self, conversation_id: str, token: str | None = None) -> dict[str, Any]:
        """The «Память» tab: where we stopped, verified facts, step notes, factory memory."""
        self.authorize("chat.read", token)
        self._require_conversation(conversation_id)
        from .circuit_activity import records
        from ..m7.memory import FactoryMemory
        from .actor import member_scope
        project_id = self._director_project_id(conversation_id)
        tasks = sorted((r for r in records(self) if r.get("conversation_id") == conversation_id),
                       key=lambda r: str(r.get("updated_at")))
        stopped = None
        if tasks:
            last = tasks[-1]
            steps = list((last.get("steps") or {}).values())
            stopped = {"task": last.get("title"), "status": last.get("status"), "operation": last.get("operation"),
                       "at": last.get("updated_at"), "cost_usd": last.get("cost_usd"),
                       "done": [s.get("role") for s in steps if s.get("status") == "DONE"],
                       "open": [s.get("role") for s in steps if s.get("status") != "DONE"],
                       "tasks_total": len(tasks),
                       "spent_total_usd": round(sum(float(t.get("cost_usd") or 0) for t in tasks), 4)}
        _, _, _, _, memory = self._m7(allow_work=True)
        rows = memory.list(project_id)
        facts = [{"id": r["memory_id"], "kind": r["kind"], "title": r["title"], "fact": r["fact"][:1500],
                  "by": r["actor"], "at": r["created_at"]} for r in rows
                 if r.get("verified") == 1 and r.get("kind") in self.MEMORY_FACT_KINDS]
        notes = [{"id": r["memory_id"], "title": r["title"], "fact": r["fact"][:1200], "by": r["actor"],
                  "at": r["created_at"]} for r in rows
                 if r.get("kind") == "task" and str(r.get("actor", "")).startswith("agent:")][-30:]
        try:
            # The factory memory is the owner's; a member does not get it.
            factory = [] if member_scope() is not None else [
                {"kind": r["kind"], "title": r["title"], "fact": r["fact"][:600], "at": r["created_at"]}
                for r in FactoryMemory(self._m7_store).list()][-30:]
        except Exception:
            factory = []
        return {"project_id": project_id, "stopped": stopped, "facts": facts,
                "notes": list(reversed(notes)), "factory": factory}

    def project_memory_add(self, conversation_id: str, payload: dict, token: str | None = None) -> dict[str, Any]:
        """Owner adds a decision/rule for the project — the director reads it before every plan."""
        import unicodedata
        self.authorize("chat.post", token)
        self._require_conversation(conversation_id)
        from .actor import member_scope
        member = member_scope()
        kind = payload.get("kind", "decision")
        if kind not in self.MEMORY_FACT_KINDS:
            raise AuthorizationError("kind must be decision, constraint, issue or next_step")
        fact = str(payload.get("fact") or "").strip()
        title = str(payload.get("title") or fact[:80]).strip()
        if not 1 <= len(fact) <= 2000 or any(unicodedata.category(c) == "Cc" and c != "\n" for c in fact):
            raise AuthorizationError("fact must be 1..2000 visible characters")
        project_id = self._director_project_id(conversation_id)
        folder = self.root / "memory" / project_id
        folder.mkdir(parents=True, exist_ok=True)
        from datetime import datetime, timezone
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        note = folder / (("member-" + member + "-" if member else "owner-") + stamp + ".md")
        author = "Записал сотрудник " + member + "." if member else "Записал владелец."
        note.write_text("# " + title + "\n\n" + author + "\n\n" + fact + "\n", encoding="utf-8")
        _, _, _, _, memory = self._m7(allow_work=True)
        actor = member or "owner"
        row = memory.add(project_id, kind, title[:200], fact, str(note), actor=actor, verified=True)
        self.factory.events.append("project.memory.owner_added", actor=actor,
                                   detail={"conversation_id": conversation_id, "kind": kind, "title": title[:200]})
        return row

    def director_memory_record_step(self, conversation_id: str, task_id: str, detail: dict) -> dict:
        """Automatic project memory: who did which step, on which model, with what result."""
        project_id = self._director_project_id(conversation_id)
        step = re.sub(r"[^A-Za-z0-9_-]", "_", str(detail.get("step_id", "step")))[:64]
        role = str(detail.get("role", ""))[:80]
        model = str(detail.get("model", ""))[:200]
        summary = str(detail.get("summary", ""))[:4000]
        folder = self.root / "memory" / project_id
        folder.mkdir(parents=True, exist_ok=True)
        note = folder / f"{task_id}.{step}.md"
        note.write_text(f"# {task_id} / {step}\n\nРоль: {role}\nМодель: {model}\n\n{summary}\n", encoding="utf-8")
        _, _, _, _, memory = self._m7(allow_work=True)
        return memory.add(project_id, "task", f"Шаг {step}: {role}", summary[:1500] or "(без текста)",
                          str(note), actor=f"agent:{role}:{model}", verified=False)

    def _record_task_memory(self, *, task_id: str, project_id: str, status: str,
                            verdict: str, reason: str, artifact_path: str,
                            tests_ok: bool) -> None:
        """Commit the observed fact and its task/evidence edge together.

        Repeated callbacks reuse the same fact and repair a missing edge.
        Failure facts never imply acceptance. Only the engineering runtime's
        own M7 store is involved; no model or external service is called.
        """
        _, _, _, _, memory = self._m7(allow_work=True)
        task = self.factory.get_task(task_id)
        title = f"task {task_id} {status}"
        with memory.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT memory_id,source_ref FROM memory WHERE project_id=? AND title=? AND scope='project' ORDER BY created_at LIMIT 1",
                (project_id,title)).fetchone()
            if existing:
                memory_id, source_ref = existing["memory_id"], existing["source_ref"]
            else:
                artifact = Path(artifact_path)
                if not artifact.is_file():
                    return
                summary_dir = self.root / "memory" / project_id
                summary_dir.mkdir(parents=True, exist_ok=True)
                # Status-specific summaries keep an earlier technical result
                # distinct from a later owner rejection.
                summary = summary_dir / f"{task_id}-{status}.md"
                failed = status in {"BLOCKED", "REVIEW_FAILED", "REJECTED"}
                kind = "issue" if failed else "test_result"
                if failed:
                    fact = (f"Verified failure: task {task_id} ended with {status.lower()}; "
                            f"artifact {artifact.name} exists; no acceptance implied")
                else:
                    fact = (f"Task {task_id} {status.lower()}; verdict {verdict}; "
                            f"tests_ok={tests_ok}; {reason[:120]}")
                summary.write_text(
                    f"# {task_id}\nstatus: {status}\nverdict: {verdict}\n"
                    f"tests_ok: {tests_ok}\nartifact: {artifact.name}\n"
                    f"artifact_sha256: {hashlib.sha256(artifact.read_bytes()).hexdigest()}\n",
                    encoding="utf-8")
                source_ref = str(summary.relative_to(self.root))
                memory_id = new_id("mem")
                conn.execute(
                    "INSERT INTO memory (memory_id,project_id,kind,title,fact,source_ref,actor,verified,created_at) VALUES (?,?,?,?,?,?,'factory',1,?)",
                    (memory_id,project_id,kind,title,fact,source_ref,utc_now()))
            link_id = "lnk-task-" + hashlib.sha256((memory_id+":"+task_id).encode()).hexdigest()
            conn.execute(
                "INSERT OR IGNORE INTO memory_links (link_id,memory_id,project_id,task_id,role,evidence_ref,created_at) VALUES (?,?,?,?,?,?,?)",
                (link_id,memory_id,project_id,task_id,task.get("agent_role"),source_ref,utc_now()))

    def _authorize_m7(self, action: str, token: str | None) -> None:
        if action not in self.M7_OPERATIONS:
            raise AuthorizationError(f"M7 operation not allowed: {action}")
        if self.mode != "demo":
            raise AuthorizationError("M7 Code Intelligence is available only in DEMO runtime")
        if self.token and token != self.token:
            raise AuthorizationError("invalid or missing local token")
        self.factory.events.append(
            "control.m7.operation",
            actor="control-center",
            detail={"action": action, "decision": "ALLOW", "owner_go_from_payload": False},
        )

    def m7_projects(self, token: str | None = None) -> list[dict[str, Any]]:
        self._authorize_m7("m7.read", token)
        _, registry, _, _, _ = self._m7()
        result = []
        for project in registry.list():
            result.append({
                "project_id": project["project_id"],
                "branch": project["branch"] or "UNKNOWN",
                "commit_sha": project["commit_sha"] or "UNKNOWN",
            })
        return result

    def _file_record(self, store: M7Store, project_id: str, path: str) -> dict[str, Any] | None:
        with store.connect() as conn:
            row = conn.execute(
                "SELECT * FROM files WHERE project_id = ? AND path = ?", (project_id, path)
            ).fetchone()
        return dict(row) if row else None

    def _file_freshness(self, store: M7Store, registry: ProjectRegistry, project_id: str,
                        path: str, record: dict[str, Any] | None) -> dict[str, Any]:
        if not record:
            return {"status": "UNKNOWN", "reason": "file not in code map"}
        try:
            project = registry.get(project_id)
            root = Path(project["root_path"])
            resolved = safe_resolve(root / path, root)
            relative = resolved.relative_to(root).as_posix()
            if relative != path or is_denied(relative, project["deny_patterns"]):
                return {"status": "DENIED", "path": relative}
            actual = hashlib.sha256(resolved.read_bytes()).hexdigest()
        except (PathViolation, OSError, ValueError) as exc:
            return {"status": "DENIED", "reason": type(exc).__name__}
        return {
            "status": "OK" if actual == record["sha256"] else "STALE_SHA",
            "path": relative,
            "recorded_sha256": record["sha256"],
            "actual_sha256": actual,
            "version_id": record.get("version_id") or "UNKNOWN",
        }

    def m7_map(self, project_id: str, token: str | None = None) -> dict[str, Any]:
        self._authorize_m7("m7.read", token)
        store, registry, _, _, _ = self._m7()
        project = registry.get(project_id)
        with store.connect() as conn:
            files = conn.execute(
                "SELECT path, sha256, lines, is_test, indexed_at, version_id FROM files "
                "WHERE project_id = ? ORDER BY path", (project_id,)
            ).fetchall()
            symbols = conn.execute(
                "SELECT symbol_id, kind, name, qualname, file_path, line, end_line FROM symbols "
                "WHERE project_id = ? ORDER BY file_path, line", (project_id,)
            ).fetchall()
            deps = conn.execute(
                "SELECT kind, confidence, COUNT(*) AS n FROM dependencies WHERE project_id = ? "
                "GROUP BY kind, confidence", (project_id,)
            ).fetchall()
            version = conn.execute(
                "SELECT version_id, commit_sha, branch, created_at FROM index_versions "
                "WHERE project_id = ? ORDER BY created_at DESC LIMIT 1", (project_id,)
            ).fetchone()
        return {
            "project_id": project_id,
            "branch": project["branch"] or "UNKNOWN",
            "commit_sha": project["commit_sha"] or "UNKNOWN",
            "index_version": dict(version) if version else None,
            "files": [dict(f) for f in files],
            "symbols": [dict(s) for s in symbols],
            "dependency_summary": [dict(d) for d in deps],
        }

    def m7_impact(self, project_id: str, symbol: str | None, file: str | None,
                  token: str | None = None) -> dict[str, Any]:
        self._authorize_m7("m7.impact", token)
        _, _, _, impact, _ = self._m7()
        return impact.analyze(project_id, symbol=symbol, file=file)

    def m7_memory(self, project_id: str, token: str | None = None) -> dict[str, Any]:
        self._authorize_m7("m7.read", token)
        _, _, _, _, memory = self._m7()
        with self._m7_store.connect() as conn:
            checkpoints = conn.execute(
                "SELECT checkpoint_id, label, state_json, source_ref, verified, created_at "
                "FROM checkpoints WHERE project_id = ? ORDER BY created_at", (project_id,)
            ).fetchall()
        return {
            "memory": memory.list(project_id),
            "checkpoints": [dict(c) for c in checkpoints],
            "handoffs": memory.list_handoffs(project_id),
        }

    def _enriched_pack(self, project_id: str, goal: str, *, symbol: str | None, file: str | None,
                       level: str, budget: int, checkpoint_id: str | None,
                       task_id: str | None = None, role: str | None = None,
                       include_factory: bool = False) -> dict[str, Any]:
        store, registry, _, _, _ = self._m7()
        pack = SmartContext(store).build(
            project_id, goal, symbol=symbol, file=file, level=level,
            budget=budget, checkpoint_id=checkpoint_id,
            task_id=task_id, role=role, include_factory=include_factory,
        )
        freshness = []
        for location in pack["locations"]:
            path = location["file_path"]
            record = self._file_record(store, project_id, path)
            status = self._file_freshness(store, registry, project_id, path, record)
            location["source_ref"] = {
                "project_id": project_id,
                "path": path,
                "symbol": location["symbol_id"],
                "sha256": record["sha256"] if record else "UNKNOWN",
                "version_id": (record or {}).get("version_id") or "UNKNOWN",
            }
            location["freshness"] = status["status"]
            freshness.append(status)
        pack["source_refs"] = [loc["source_ref"] for loc in pack["locations"]]
        pack["freshness"] = freshness
        if any(f["status"] != "OK" for f in freshness):
            pack["status"] = "STALE_OR_UNKNOWN"
            pack["limitations"].append("one or more source files are stale or unverifiable")
            pack["rendered"] = SmartContext.render(pack)
        return pack

    def m7_context(self, project_id: str, goal: str, *, symbol: str | None = None,
                   file: str | None = None, level: str = "L1", budget: int = 12000,
                   checkpoint_id: str | None = None, token: str | None = None,
                   task_id: str | None = None, role: str | None = None,
                   include_factory: bool = False) -> dict[str, Any]:
        self._authorize_m7("m7.context", token)
        if not isinstance(include_factory, bool):
            raise ValueError("include_factory must be boolean")
        if task_id is not None:
            task = self.factory.get_task(task_id)
            payload = json.loads(task["payload"])
            if payload.get("project_id") != project_id:
                raise AuthorizationError("task belongs to a different project")
        return self._enriched_pack(project_id, goal, symbol=symbol, file=file, level=level,
                                   budget=budget, checkpoint_id=checkpoint_id,
                                   task_id=task_id, role=role, include_factory=include_factory)

    def m7_source(self, project_id: str, path: str, version_id: str | None,
                  token: str | None = None) -> dict[str, Any]:
        self._authorize_m7("m7.source", token)
        store, registry, _, _, _ = self._m7()
        try:
            project = registry.get(project_id)
            candidate = Path(path)
            if candidate.is_absolute() or ".." in candidate.parts or is_denied(path, project["deny_patterns"]):
                raise PathViolation("forbidden path")
            safe_resolve(Path(project["root_path"]) / path, project["root_path"])
        except (PathViolation, KeyError, ValueError):
            return {"status": "DENIED", "project_id": project_id, "path": path, "content": None}
        record = self._file_record(store, project_id, path)
        freshness = self._file_freshness(store, registry, project_id, path, record)
        if freshness["status"] != "OK":
            return {"status": freshness["status"], "project_id": project_id, "path": path,
                    "reason": freshness, "content": None}
        if version_id and record.get("version_id") not in (None, version_id):
            return {"status": "STALE_VERSION", "project_id": project_id, "path": path,
                    "expected": version_id, "recorded": record.get("version_id"), "content": None}
        project = registry.get(project_id)
        resolved = safe_resolve(Path(project["root_path"]) / path, project["root_path"])
        raw = resolved.read_bytes()[:200_000]
        return {
            "status": "OK", "project_id": project_id, "path": path,
            "sha256": record["sha256"], "version_id": record.get("version_id") or "UNKNOWN",
            "content": raw.decode("utf-8", errors="replace"),
        }

    def _prepare_existing_handoff(self, body, checkpoint, pack, spec):
        """Prepare a queued task for a replacement agent; never execute it.

        Task identity, dependency state, correlation and attempts are retained.
        The existing owner-authenticated m7.handoff gate is the only caller.
        """
        task_id = body["task_id"]
        if not isinstance(checkpoint.get("state"), dict) or checkpoint["state"].get("task_id") != task_id:
            raise AuthorizationError("checkpoint is not bound to this task")
        if self._external_broker and self._external_broker.is_external_agent(spec.agent_id):
            raise AuthorizationError("external worker handoff requires its existing fenced protocol")
        from ..agent_context import _secretish, _source_hash
        ref = checkpoint.get("source_ref") or ""
        digest = _source_hash(self.root, ref)
        if _secretish(ref) or digest in {"UNKNOWN", "MISSING", "FORBIDDEN"}:
            raise AuthorizationError("checkpoint requires an accessible non-secret source")
        if self._sanitize_value(checkpoint["state"]) != checkpoint["state"]:
            raise AuthorizationError("checkpoint contains sensitive or external state")
        marker = {"checkpoint_id": checkpoint["checkpoint_id"], "to_agent": spec.agent_id,
                  "source_sha256": digest,
                  "state_sha256": hashlib.sha256(json.dumps(checkpoint["state"], sort_keys=True,
                      ensure_ascii=False).encode("utf-8")).hexdigest()}
        with self._runs_lock:
            if self._closing:
                raise AuthorizationError("service is closing")
            handle = self._runs.get(task_id)
            if handle and (handle.status in {"QUEUED", "RUNNING"}
                           or (handle.thread and handle.thread.is_alive())):
                raise AuthorizationError("task has a reserved execution")
            with self.factory.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                if row is None:
                    raise KeyError(task_id)
                if self._external_broker and self._external_broker.is_external_agent(row["agent_id"]):
                    raise AuthorizationError("external worker task requires its fenced protocol")
                payload = json.loads(row["payload"])
                if payload.get("execution_mode") == "external-worker":
                    raise AuthorizationError("external worker state requires its fenced protocol")
                if payload.get("project_id") != body["project_id"]:
                    raise AuthorizationError("task belongs to a different project")
                if payload.get("_m7_handoff") == marker:
                    return {"task_id": task_id, "status": "PREPARED", "idempotent": True, "real_call": False}
                if (row["status"] not in {"PENDING", "READY", "RETRYING"}
                        or row["graph_state"] != "READY" or row["lease_token"] or row["lease_expires_at"]):
                    raise AuthorizationError("handoff requires a ready unleased task")
                old = payload.get("agent_context")
                if not isinstance(old, dict) or old.get("project_id") != body["project_id"]:
                    raise AuthorizationError("validated task context is required")
                from ..agent_context import validate_delivered_context
                context = validate_delivered_context(old).to_dict()
                addition = "\nRESUME CHECKPOINT (owner-confirmed):\n" + json.dumps(
                    {"checkpoint_id": checkpoint["checkpoint_id"], "state": checkpoint["state"],
                     "source_ref": checkpoint["source_ref"], "source_sha256": digest}, ensure_ascii=False, sort_keys=True)
                rendered = context["rendered"] + addition
                if len(rendered) > context["budget_chars"]:
                    raise AuthorizationError("resume context exceeds original task budget")
                context.update(rendered=rendered, used_chars=len(rendered))
                validate_delivered_context(context)
                payload.update(agent_context=context, _m7_handoff=marker)
                if row["agent_role"] and row["agent_role"].lower() not in {r.lower() for r in spec.roles}:
                    raise AuthorizationError("replacement agent does not cover the task role")
                previous = row["agent_id"]
                cur = conn.execute(
                    "UPDATE tasks SET agent_id=?,agent_role=?,payload=?,version=version+1,updated_at=? "
                    "WHERE task_id=? AND version=?",
                    (spec.agent_id, row["agent_role"], json.dumps(payload,ensure_ascii=False,sort_keys=True),
                     utc_now(), task_id,row["version"]))
                if cur.rowcount != 1:
                    raise AuthorizationError("task changed during handoff")
                self.factory.events.append_with_conn(conn,"task.handoff.prepared",
                    correlation_id=row["correlation_id"],task_id=task_id,actor="control-center",
                    detail={"from_agent":previous,"to_agent":spec.agent_id,
                            "checkpoint_id":checkpoint["checkpoint_id"],"real_call":False},
                    evidence_ref=checkpoint["source_ref"])
        return {"task_id":task_id,"status":"PREPARED","idempotent":False,"real_call":False}

    def m7_handoff(self, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self._authorize_m7("m7.handoff", token)
        project_id = body["project_id"]
        checkpoint_id = body["checkpoint_id"]
        to_agent = body["to_agent"]
        from_agent = body.get("from_agent", "control-center")
        _, _, _, _, memory = self._m7()
        checkpoint = memory.get_checkpoint(checkpoint_id)
        if not checkpoint or checkpoint["project_id"] != project_id or not checkpoint["verified"]:
            raise AuthorizationError("checkpoint is missing or not confirmed")
        try:
            spec = self.registry.get(to_agent)
        except KeyError:
            raise AuthorizationError("receiving agent is not registered in the runtime")
        if not spec.enabled or not spec.roles:
            raise AuthorizationError("receiving agent is disabled or has no role")
        goal = body.get("goal") or "Continue the task from the confirmed checkpoint"
        symbol = body.get("symbol")
        pack = self._enriched_pack(
            project_id, goal, symbol=symbol, file=body.get("file"),
            level=body.get("level", "L2"), budget=int(body.get("budget", 12000)),
            checkpoint_id=checkpoint_id,
        )
        bad = [f for f in pack["freshness"] if f["status"] != "OK"]
        if bad:
            raise AuthorizationError(f"stale or forbidden source references: {bad}")
        if body.get("task_id") is not None:
            return self._prepare_existing_handoff(body, checkpoint, pack, spec)
        handoff_id = new_id("ho")
        # Publish the pack to a local deterministic worker through the existing task runtime.
        # P0-A: deliver the pack CONTENT, not just its identifier. The id stays
        # in the payload for tracing and is also recorded in the handoff row.
        instruction = (
            f"LOCAL HANDOFF {handoff_id}: continue from checkpoint {checkpoint_id} "
            f"for symbol {symbol or 'unknown'}. Use the approved context below."
        )
        created = self.create_task({
            "task_id": f"HO-{handoff_id}",
            "instruction": instruction,
            "agent_id": to_agent,
            "priority": "P1",
            "project_id": project_id,
            "context_pack": pack,
            "context_trace_id": handoff_id,
        }, token)
        task_id = created["task"]["task_id"]
        correlation_id = created["task"]["correlation_id"]
        message = self.factory.mail.send(
            from_agent, to_agent, "CONTEXT_HANDOFF",
            {"handoff_id": handoff_id, "pack_id": pack["pack_id"],
             "checkpoint_id": checkpoint_id, "task_id": task_id,
             "source_refs": pack["source_refs"], "real_call": False},
            correlation_id,
            dedupe_key=f"m7-handoff-{handoff_id}",
        )
        self.factory.mail.complete_cycle(message["message_id"])
        self.factory.events.append(
            "m7.handoff.prepared",
            correlation_id=correlation_id, task_id=task_id, actor="control-center",
            detail={"handoff_id": handoff_id, "checkpoint_id": checkpoint_id,
                    "pack_id": pack["pack_id"], "from": from_agent, "to": to_agent,
                    "real_call": False},
        )
        started = self.start_task(task_id, token)
        record = memory.record_handoff(
            project_id, handoff_id, checkpoint_id, pack["pack_id"], from_agent, to_agent,
            task_id=task_id, message_id=message["message_id"], status="TRANSFERRED",
            source_ref=f"factory.db:tasks/{task_id}",
        )
        self.factory.events.append(
            "m7.handoff.transferred",
            correlation_id=correlation_id, task_id=task_id, actor="control-center",
            detail={"handoff_id": handoff_id, "message_id": message["message_id"],
                    "status": "TRANSFERRED", "real_call": False},
        )
        return {
            "handoff": record,
            "pack": {"pack_id": pack["pack_id"], "level": pack["level"],
                     "status": pack["status"], "source_refs": pack["source_refs"]},
            "task_id": task_id,
            "message_id": message["message_id"],
            "start": {"status": started["status"], "real_call": False},
        }

    # ---------- M8-A process visualization ----------

    def _authorize_m8(self, action: str, token: str | None) -> None:
        if action not in self.M8_OPERATIONS:
            raise AuthorizationError(f"M8 operation not allowed: {action}")
        if self.mode != "demo":
            raise AuthorizationError("process visualization is available only in DEMO runtime")
        if self.token and token != self.token:
            raise AuthorizationError("invalid or missing local token")

    def _sanitize_value(self, value: Any) -> Any:
        """Keep facts, drop secrets and absolute paths from journal payloads."""
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                lowered = str(key).lower()
                if any(secret in lowered for secret in ("secret", "token", "password", "credential", "api_key")):
                    result[key] = "[REDACTED]"
                else:
                    result[key] = self._sanitize_value(item)
            return result
        if isinstance(value, list):
            return [self._sanitize_value(item) for item in value]
        if isinstance(value, str) and "/" in value:
            candidate = Path(value)
            try:
                if candidate.is_absolute() and candidate.resolve().is_relative_to(self.root):
                    return candidate.resolve().relative_to(self.root).as_posix()
            except OSError:
                pass
            if candidate.is_absolute():
                return "UNKNOWN (external reference)"
        return value

    def _safe_payload(self, raw: str | None) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {"note": "non-JSON payload omitted"}
        return self._sanitize_value(parsed) if isinstance(parsed, (dict, list)) else {"value": parsed}

    def m8_graph(self, token: str | None = None) -> dict[str, Any]:
        self._authorize_m8("m8.read", token)
        tasks = self.factory.list_tasks() + self._director_tasks()
        agents = self.agents()
        graph = self.factory.graph()
        nodes: list[dict[str, Any]] = []
        with self.factory.db.connect() as conn:
            last_events = {
                row["task_id"]: row for row in conn.execute(
                    "SELECT task_id,event_id,event_type,timestamp FROM events e "
                    "WHERE task_id IS NOT NULL AND event_id = ("
                    "SELECT MAX(event_id) FROM events WHERE task_id = e.task_id)"
                ).fetchall()
            }
        for task in tasks:
            last = last_events.get(task["task_id"])
            route = self.store.get_route(task.get("agent_id") or "") or {}
            payload = self._safe_payload(task.get("payload"))
            model = task.get("model") or route.get("primary_model") or payload.get("agent_model") or "UNKNOWN"
            nodes.append({
                "id": f"task:{task['task_id']}",
                "type": "task",
                "label": task["task_id"],
                "project": self.root.name,
                "status": task["status"],
                "graph_state": task["graph_state"],
                "agent_id": task.get("agent_id"),
                "role": task.get("agent_role"),
                "model": model,
                "operation": task.get("operation") or (last["event_type"] if last else "UNKNOWN"),
                "last_event_id": last["event_id"] if last else None,
                "correlation_id": task["correlation_id"],
                "attempts": task["attempts"],
            })
        for spec in agents:
            nodes.append({
                "id": f"agent:{spec['agent_id']}",
                "type": "agent",
                "label": spec["agent_id"],
                "role": (spec.get("roles") or ["UNKNOWN"])[0],
                "model": spec.get("primary_model") or spec.get("model") or "UNKNOWN",
                "status": spec.get("status", "UNKNOWN"),
                "source": spec.get("source", "UNKNOWN"),
            })
        edges: list[dict[str, Any]] = []
        seen_edges: set[tuple[str, str, str]] = set()

        def add_edge(source: str | None, target: str | None, kind: str, **extra):
            if not source or not target:
                return
            key = (source, target, kind)
            if key in seen_edges:
                return
            seen_edges.add(key)
            edges.append({"from": source, "to": target, "type": kind, **extra})

        for edge in graph["edges"]:
            add_edge(f"task:{edge['from']}", f"task:{edge['to']}", "depends_on")
        for task in tasks:
            if task.get("agent_id"):
                add_edge(f"agent:{task['agent_id']}", f"task:{task['task_id']}", "assignment")
        with self.factory.db.connect() as conn:
            handoffs = conn.execute(
                "SELECT message_id,from_agent,to_agent,created_at,correlation_id FROM messages "
                "WHERE type = 'CONTEXT_HANDOFF' ORDER BY created_at"
            ).fetchall()
            running = conn.execute(
                "SELECT task_id,agent_id,lease_expires_at FROM tasks "
                "WHERE status = 'DISPATCHED' AND lease_expires_at IS NOT NULL"
            ).fetchall()
        for item in handoffs:
            add_edge(f"agent:{item['from_agent']}", f"agent:{item['to_agent']}", "handoff",
                     message_id=item["message_id"], created_at=item["created_at"])
        from datetime import datetime

        def expiry(value):
            try:
                return datetime.fromisoformat(value)
            except (TypeError, ValueError):
                return None

        for i, left in enumerate(running):
            for right in running[i + 1:]:
                a, b = expiry(left["lease_expires_at"]), expiry(right["lease_expires_at"])
                if a and b and abs((a - b).total_seconds()) <= 5:
                    add_edge(f"task:{left['task_id']}", f"task:{right['task_id']}", "parallel")
        return {
            "project": self.root.name,
            "generated_at": utc_now(),
            "nodes": nodes,
            "edges": edges,
            "counts": {
                "tasks": len(tasks),
                "agents": len(agents),
                "edges": len(edges),
                "parallel": sum(1 for e in edges if e["type"] == "parallel"),
                "handoffs": sum(1 for e in edges if e["type"] == "handoff"),
            },
        }

    def m8_mail(self, token: str | None = None, *, correlation_id: str | None = None,
                task_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        self._authorize_m8("m8.read", token)
        if task_id:
            with self.factory.db.connect() as conn:
                row = conn.execute(
                    "SELECT correlation_id FROM tasks WHERE task_id = ?", (task_id,)
                ).fetchone()
            if not row:
                return []
            correlation_id = row["correlation_id"]
        with self.factory.db.connect() as conn:
            if correlation_id:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE correlation_id = ? ORDER BY created_at DESC LIMIT ?",
                    (correlation_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM messages ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        result = []
        for row in rows:
            body = self._safe_payload(row["body"])
            summary = {k: body.get(k) for k in (
                "handoff_id", "checkpoint_id", "pack_id", "task_id", "model", "verdict", "sha256"
            ) if isinstance(body, dict) and k in body}
            artifact_refs = []
            if isinstance(body, dict):
                for key in ("artifact_path", "output_path", "path"):
                    value = body.get(key)
                    if isinstance(value, str) and value:
                        artifact_refs.append(self._sanitize_value(value))
            result.append({
                "message_id": row["message_id"],
                "from_agent": row["from_agent"],
                "to_agent": row["to_agent"],
                "type": row["type"],
                "status": row["status"],
                "created_at": row["created_at"],
                "delivered_at": row["delivered_at"],
                "processing_at": row["processing_at"],
                "acked_at": row["acked_at"],
                "replied_at": row["replied_at"],
                "correlation_id": row["correlation_id"],
                "summary": summary,
                "artifact_refs": artifact_refs,
            })
        return result

    def runtime_identity(self) -> dict[str, Any]:
        """Stable identity of this authoritative event stream; cursors are bound to it."""
        with self.store.db.connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS runtime_identity ("
                "id TEXT PRIMARY KEY, db_path TEXT NOT NULL, created_at TEXT NOT NULL)"
            )
            row = conn.execute("SELECT * FROM runtime_identity LIMIT 1").fetchone()
            if not row:
                identity = {
                    "id": new_id("runtime"),
                    "db_path": str(Path(self.factory.db.db_path).resolve()),
                    "created_at": utc_now(),
                }
                conn.execute(
                    "INSERT INTO runtime_identity (id, db_path, created_at) VALUES (?,?,?)",
                    (identity["id"], identity["db_path"], identity["created_at"]),
                )
            else:
                identity = dict(row)
        return identity

    @staticmethod
    def _event_dict(row) -> dict[str, Any]:
        return {
            "event_id": int(row["event_id"]),
            "event_type": row["event_type"],
            "task_id": row["task_id"],
            "actor": row["actor"],
            "timestamp": row["timestamp"],
            "correlation_id": row["correlation_id"],
            "detail": row["detail"],
            "evidence_ref": row["evidence_ref"],
        }

    def _raw_events(self, *, since: int | None, limit: int, agent: str | None,
                    task_id: str | None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("event_id > ?")
            params.append(since)
        if agent:
            clauses.append("actor = ?")
            params.append(agent)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.factory.db.connect() as conn:
            if since is None:
                rows = conn.execute(
                    f"SELECT * FROM events{where} ORDER BY event_id DESC LIMIT ?", [*params, limit]
                ).fetchall()
                rows = list(reversed(rows))
            else:
                rows = conn.execute(
                    f"SELECT * FROM events{where} ORDER BY event_id ASC LIMIT ?", [*params, limit]
                ).fetchall()
        return [self._event_dict(row) for row in rows]

    def m8_events(self, token: str | None = None, *, agent: str | None = None,
                  task_id: str | None = None, since: int | None = None,
                  limit: int = 200) -> list[dict[str, Any]]:
        self._authorize_m8("m8.read", token)
        if since is not None:
            if isinstance(since, bool) or not isinstance(since, int) or since < 0:
                raise ValueError("since must be a non-negative integer event id")
        limit = max(1, min(int(limit), 1000))
        events = self._raw_events(since=since, limit=limit, agent=agent, task_id=task_id)
        return [{
            **event,
            "detail": self._safe_payload(event["detail"]),
            "evidence_ref": self._sanitize_value(event["evidence_ref"]),
        } for event in events]

    def m8_events_page(self, token: str | None = None, *, since: int | None = None,
                       limit: int = 200, agent: str | None = None,
                       task_id: str | None = None) -> dict[str, Any]:
        """Paginated event read. since=None -> recent history; otherwise earliest unread."""
        events = self.m8_events(token, agent=agent, task_id=task_id, since=since, limit=limit)
        with self.factory.db.connect() as conn:
            max_id = conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events").fetchone()[0]
        has_more = bool(events and events[-1]["event_id"] < int(max_id))
        return {
            "events": events,
            "has_more": has_more,
            "next_cursor": events[-1]["event_id"] if events else (since or 0),
            "runtime_id": self.runtime_identity()["id"],
            "max_event_id": int(max_id),
            "returned": len(events),
        }

    # ---------- model registry / router ----------

    def models(self) -> list[dict[str, Any]]:
        models = {m['model_id']: m for m in self.store.list_models()}
        for task in self._director_tasks():
            for mid in task['models']:
                models.setdefault(mid, {'model_id': mid, 'provider': 'OpenRouter', 'kind': 'remote',
                    'availability': 'observed_call', 'cost_confirmed': 0, 'source': 'director-circuit'})
        return list(models.values())

    def list_local_models(self) -> dict[str, Any]:
        """G4: local `ollama list` only. No model launch and no external network."""
        try:
            completed = subprocess.run(
                ["ollama", "list"],
                capture_output=True,
                text=True,
                timeout=15,
                shell=False,
                check=False,
                env={
                    "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin",
                    "HOME": str(Path.home()),
                    "LC_ALL": "C",
                    "OLLAMA_HOST": "127.0.0.1:11434",
                },
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": repr(exc), "models": [], "real_call": False}
        if completed.returncode != 0:
            return {"ok": False, "error": completed.stderr[-400:], "models": [], "real_call": False}
        names: list[str] = []
        for line in completed.stdout.splitlines()[1:]:
            token = line.strip().split()
            if token and "/" not in token[0]:
                names.append(token[0])
        return {"ok": True, "models": names, "real_call": False, "external_network": False}

    def list_opencode_models(self) -> dict[str, Any]:
        """Local CLI listing only; never calls a model."""
        try:
            completed = subprocess.run(
                ["opencode", "models"],
                capture_output=True,
                text=True,
                timeout=20,
                shell=False,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"ok": False, "error": repr(exc), "models": []}
        if completed.returncode != 0:
            return {"ok": False, "error": completed.stderr[-500:], "models": []}
        return {
            "ok": True,
            "models": [line.strip() for line in completed.stdout.splitlines() if "/" in line],
            "real_call": False,
        }

    def discover_models(self, token: str | None = None) -> dict[str, Any]:
        self.authorize("model.discover", token)
        listed = self.list_opencode_models()
        if not listed.get("ok"):
            return {"ok": False, "error": listed.get("error")}
        local = self.list_local_models()
        local_names = set(local.get("models") or [])
        discovered = installed = available = 0
        for model_id in listed["models"]:
            provider, bare = model_id.split("/", 1)
            kind = "local" if provider == "ollama" else "cloud"
            is_installed = kind == "local" and provider == "ollama" and bare in local_names
            self.store.upsert_model(
                model_id,
                provider,
                kind,
                availability="installed" if is_installed else "available",
                cost_confirmed=False,
                source="opencode models CLI + ollama list" if is_installed else "opencode models CLI",
                constraints="no real call performed",
            )
            discovered += 1
            installed += int(is_installed)
            available += int(not is_installed)
        return {
            "ok": True,
            "discovered": discovered,
            "installed": installed,
            "available": available,
            "ollama_list_ok": bool(local.get("ok")),
            "real_call": False,
            "external_network": False,
        }

    def upsert_model(self, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self.authorize("model.upsert", token)
        return self.store.upsert_model(
            body["model_id"],
            body["provider"],
            body["kind"],
            availability=body.get("availability", "unknown"),
            cost_input=body.get("cost_input"),
            cost_output=body.get("cost_output"),
            cost_confirmed=bool(body.get("cost_confirmed", False)),
            source=body.get("source"),
            constraints=body.get("constraints"),
        )

    def assign_model(self, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self.authorize("model.assign", token)
        agent_id = body["agent_id"]
        model_id = body["model_id"]
        self.registry.get(agent_id)
        self.store.get_model(model_id)
        route = self.store.get_route(agent_id) or {}
        fallbacks = [m for m in route.get("fallback_models", []) if m != model_id]
        self._sync_director_chat_selection(agent_id, model_id)
        route = self.store.set_route(agent_id, model_id, fallbacks)
        return route

    def set_fallback(self, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self.authorize("model.fallback", token)
        agent_id = body["agent_id"]
        fallbacks = list(body.get("fallback_models", []))
        for model_id in fallbacks:
            self.store.get_model(model_id)
        route = self.store.get_route(agent_id) or {}
        return self.store.set_route(agent_id, route.get("primary_model"), fallbacks)

    def simulate_route(self, agent_id: str, token: str | None = None) -> dict[str, Any]:
        self.authorize("model.route.simulate", token)
        route = self.store.get_route(agent_id)
        if not route:
            return {"agent_id": agent_id, "status": "NO_ROUTE", "real_call": False}
        candidates = [route.get("primary_model")] + route.get("fallback_models", [])
        trace = []
        chosen = None
        for model_id in candidates:
            if not model_id:
                continue
            try:
                model = self.store.get_model(model_id)
            except KeyError:
                trace.append({"model_id": model_id, "status": "NOT_REGISTERED"})
                continue
            available = model["availability"] in {"available", "discovered", "installed"}
            trace.append({"model_id": model_id, "status": "AVAILABLE" if available else model["availability"]})
            if available and chosen is None:
                chosen = model_id
        if chosen is None:
            self.store.add_checkpoint(agent_id, route.get("primary_model"), None, "NO_AVAILABLE_MODEL")
            return {"agent_id": agent_id, "status": "NO_AVAILABLE_MODEL", "trace": trace, "real_call": False}
        self.store.add_checkpoint(agent_id, route.get("primary_model"), chosen, "SIMULATED_FALLBACK")
        return {
            "agent_id": agent_id,
            "status": "ROUTED",
            "chosen_model": chosen,
            "trace": trace,
            "checkpoint": self.store.get_route(agent_id).get("last_checkpoint"),
            "real_call": False,
        }

    def recover_route(self, agent_id: str, token: str | None = None) -> dict[str, Any]:
        self.authorize("model.route.recover", token)
        checkpoints = self.store.list_checkpoints(agent_id)
        if not checkpoints:
            return {"agent_id": agent_id, "status": "NO_CHECKPOINT"}
        checkpoint = checkpoints[-1]
        target = checkpoint["to_model"]
        if not target:
            return {"agent_id": agent_id, "status": "NO_RECOVERY_TARGET"}
        model = self.store.get_model(target)
        route = self.store.get_route(agent_id) or {}
        self.store.set_route(agent_id, target, route.get("fallback_models", []))
        self.store.add_checkpoint(agent_id, target, target, "RECOVERED")
        return {"agent_id": agent_id, "status": "RECOVERED", "model": model["model_id"], "real_call": False}

    # ---------- finance / owner / server ----------

    def finance(self) -> dict[str, Any]:
        actual = 0.0
        confirmed_rows = 0
        with self.factory.db.connect() as conn:
            rows = conn.execute("SELECT usage_json FROM agent_runs").fetchall()
        for row in rows:
            try:
                usage = json.loads(row["usage_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if usage.get("cost_confirmed") is True and isinstance(usage.get("cost_usd"), (int, float)):
                actual += float(usage["cost_usd"])
                confirmed_rows += 1
        limits = self.store.get_limits()
        from .director_finance import read_director_spend
        return {
            "director_spend": read_director_spend(self),
            "actual_usd": round(actual, 6),
            "confirmed_rows": confirmed_rows,
            "limit_usd": limits.get("monthly_limit_usd"),
            "alert_threshold": limits.get("alert_threshold"),
            "limit_source": limits.get("source"),
            "forecast_usd": None,
            "forecast_note": "no extrapolation without confirmed billing period",
        }

    def set_limits(self, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self.authorize("finance.limits", token)
        return self.store.set_limits(
            float(body["monthly_limit_usd"]),
            float(body["alert_threshold"]),
            body.get("source", "owner"),
        )

    def decisions(self) -> list[dict[str, Any]]:
        from .review_disputes import enrich
        return enrich(self, self.store.list_decisions())

    def add_decision(self, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self.authorize("owner.decision.add", token)
        self.factory.gate.require("human-owner", "DECISION", str(body.get("source_ref") or "manual"))
        return self.store.add_decision(
            body["question"], body.get("status", "PENDING"),
            body.get("decision_text"), body.get("source_ref")
        )

    def decide_decision(self, decision_id: str, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self.authorize("owner.decision.decide", token)
        self.factory.gate.require("human-owner", "DECISION", decision_id)
        status = body.get("status")
        if status not in {"APPROVED", "REJECTED"}:
            raise AuthorizationError("decision status must be APPROVED or REJECTED")
        from .review_disputes import decide as decide_review
        review_result = decide_review(self, decision_id, status, body.get("decision_text"))
        if review_result is not None:
            return review_result
        existing = next((d for d in self.store.list_decisions()
                         if d["decision_id"] == decision_id), None)
        task_id = (existing or {}).get("task_id")
        if task_id:
            # P0-E: the existing Decisions screen route now applies a real,
            # atomic owner decision to the linked task.
            from ..integrated_lifecycle import owner_decide_atomic
            return owner_decide_atomic(
                self.factory, task_id,
                "APPROVE" if status == "APPROVED" else "REJECT",
                decision_id=decision_id, owner="owner",
                decision_text=body.get("decision_text"),
            )
        result = self.store.decide(decision_id, status, body.get("decision_text"))
        self.factory.events.append(
            "owner.decision.decided",
            actor="human-owner",
            detail={"decision_id": decision_id, "status": status},
        )
        return result

    def check_action(self, body: dict[str, Any]) -> dict[str, Any]:
        actor = body.get("actor", "operator")
        action = body.get("action", "")
        resource = body.get("resource", "")
        try:
            allowed = self.factory.gate.check(actor, action, resource) and action not in DANGEROUS_ACTIONS
            return {"allowed": allowed, "decision": "ALLOW" if allowed else "DENY", "payload_owner_go_ignored": True}
        except Exception as exc:  # pragma: no cover - defensive
            return {"allowed": False, "decision": "DENY", "error": repr(exc), "payload_owner_go_ignored": True}

    def chat(self) -> ChatService:
        if self._chat is None:
            self._chat = ChatService(self)
        return self._chat

    # --- accounts: a member sees only their own projects, dialogs, files and memory ---
    def _require_conversation(self, conversation_id: str) -> None:
        """For a member, someone else's (or a missing) conversation does not exist → 404."""
        from .actor import member_scope
        scope = member_scope()
        if scope is None:
            return
        if conversation_id == owner_workspace.member_conversation_id(scope):
            owner_workspace.ensure_member_conversation(self.store.db, scope)
        exists, owner = owner_workspace.conversation_owner(self.store.db, conversation_id)
        if not exists or owner != scope:
            raise owner_workspace.NotVisible("conversation not found")

    def _require_member_allowance(self) -> None:
        """A member whose monthly cap is used up is refused before any work starts."""
        from .actor import member_scope
        from .auth import SpendLimitReached, member_spend_limit
        scope = member_scope()
        limit = member_spend_limit(self.root, scope) if scope else None
        if limit is None:
            return
        import sqlite3
        from .director_circuit import member_limit_message, month_spent
        path = self.root / "director-spend.sqlite"
        spent = 0
        if path.is_file():
            with sqlite3.connect(path, timeout=10) as db:
                if "actor" in {r[1] for r in db.execute("PRAGMA table_info(reservations)")}:
                    spent = month_spent(db, scope)
        if spent >= limit:
            raise SpendLimitReached(member_limit_message(scope, spent, limit))

    def _visible_conversation_ids(self) -> set[str] | None:
        """None = everything (owner); a member gets the ids of their own conversations."""
        from .actor import member_scope
        if member_scope() is None:
            return None
        return {c["conversation_id"] for c in self.chat().conversations()}

    def owner_workspace(self, token: str | None = None) -> dict[str, Any]:
        self.authorize("owner.workspace.read", token)
        self.chat().conversations()  # Materialize legacy global agent/director entries, no model calls.
        from .actor import member_scope
        if member_scope() is not None:
            return owner_workspace.member_workspace(self.store.db, member_scope(), member_scope())
        return owner_workspace.workspace(self.store.db)

    def owner_profile_update(self, payload: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self.authorize("owner.profile.update", token)
        self.chat().conversations()
        return owner_workspace.workspace(self.store.db, profile=payload)

    def owner_selection_update(self, payload: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self.authorize("owner.selection.update", token)
        self.chat().conversations()
        from .actor import member_scope
        if member_scope() is not None:
            return owner_workspace.member_workspace(self.store.db, member_scope(), member_scope(), selection=payload)
        return owner_workspace.workspace(self.store.db, selection=payload)

    def chat_conversations(self, token: str | None = None) -> list[dict[str, Any]]:
        self.authorize("chat.read", token)
        return self.chat().conversations()

    def chat_messages(self, conversation_id: str, token: str | None = None,
                      view: str = "all") -> list[dict[str, Any]]:
        self.authorize("chat.read", token)
        self._require_conversation(conversation_id)
        return self.chat().messages(conversation_id, view=view)

    def project_graph(self, conversation_id: str, token: str | None = None) -> dict[str, Any]:
        self.authorize("chat.read", token)
        self._require_conversation(conversation_id)
        from . import project_graph
        return project_graph.build(self, conversation_id)

    def knowledge_graph(self, params: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        """«Мозг»: graph of the project or the whole factory, rebuilt from events before every answer."""
        self.authorize("chat.read", token)
        from . import knowledge_graph
        return knowledge_graph.query(self, params)

    def protocol(self, conversation_id: str, token: str | None = None) -> list[dict[str, Any]]:
        self.authorize("chat.read", token)
        self._require_conversation(conversation_id)
        from . import protocol
        return protocol.entries(self, conversation_id)

    def protocol_markdown(self, conversation_id: str, token: str | None = None) -> str:
        self.authorize("chat.read", token)
        self._require_conversation(conversation_id)
        from . import protocol
        conv = next((c for c in self.chat().conversations() if c["conversation_id"] == conversation_id), {})
        return protocol.markdown(self, conversation_id, conv.get("title", conversation_id))

    def chat_attachment_content(self, attachment_id: str, token: str | None = None):
        self.authorize("chat.read", token)
        from .actor import member_scope
        if member_scope() is not None:
            from .chat_attachments import AttachmentNotFound
            with self.store.db.connect() as conn:
                row = conn.execute("SELECT conversation_id FROM chat_attachments WHERE attachment_id=?",
                                   (str(attachment_id),)).fetchone()
            try:
                self._require_conversation(row["conversation_id"] if row else "")
            except owner_workspace.NotVisible:
                raise AttachmentNotFound("Attachment not found") from None
        return self.chat().attachments.content(attachment_id)

    def chat_post(self, conversation_id: str, text: str, token: str | None = None,
                  uploads: list[str] | None = None, to: str = "director", resume_job_id: str | None = None) -> dict[str, Any]:
        self.authorize("chat.post", token)
        if to not in ("director", "council"):
            raise AuthorizationError("to must be director or council")
        self._require_conversation(conversation_id)
        self._require_member_allowance()
        return self.chat().post(conversation_id, text, token, uploads=uploads, to=to, resume_job_id=resume_job_id)

    # --- package E screens: header, right panel, event stream (read-only, ui_data.py) ---
    def ui_runtime_status(self, token: str | None = None) -> dict[str, Any]:
        self.authorize("chat.read", token)
        from . import ui_data
        return ui_data.runtime_status(self)

    def ui_provider_limits(self, token: str | None = None) -> dict[str, Any]:
        self.authorize("chat.read", token)
        from . import ui_data
        return ui_data.provider_limits(self)

    def ui_job_steps(self, task_id: str, token: str | None = None) -> dict[str, Any]:
        self.authorize("chat.read", token)
        from . import ui_data
        return ui_data.job_steps(self, task_id)

    def ui_job_stop(self, task_id: str, token: str | None = None) -> dict[str, Any]:
        """Owner stop of a running director job: it ends before its next model call."""
        self.authorize("task.stop", token)
        from . import ui_data
        from .director_circuit import stop_flag
        flag = stop_flag(self.root, task_id)  # ValueError on a bad id
        record = ui_data._record(self, task_id)  # KeyError if unknown
        if record.get("status") != "RUNNING":
            return {"task_id": task_id, "status": "ALREADY_FINISHED", "current": record.get("status")}
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text(utc_now())
        return {"task_id": task_id, "status": "STOPPING"}

    def ui_job_agents(self, task_id: str, token: str | None = None) -> dict[str, Any]:
        self.authorize("chat.read", token)
        from . import ui_data
        return ui_data.job_agents(self, task_id)

    def council_sessions(self, conversation_id: str, token: str | None = None) -> list[dict[str, Any]]:
        """The «Судьи» tab: council decisions of this project, newest first."""
        self.authorize("chat.read", token)
        self._require_conversation(conversation_id)
        out = []
        for path in (self.root / "artifacts").glob("director-msg-council-*/council.json"):
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if data.get("conversation_id") == conversation_id:
                data["at"] = path.stat().st_mtime
                out.append(data)
        return sorted(out, key=lambda d: d["at"], reverse=True)

    # --- owner uploads: files, pictures, video the owner drops into the chat ---
    UPLOAD_ID_RE = re.compile(r"^upl-[0-9a-f]{32}$")
    MAX_UPLOAD_BYTES = 64 * 1024 * 1024

    def chat_upload(self, name: str, data: bytes, token: str | None = None) -> dict[str, Any]:
        """Stage one owner file under artifacts/uploads/<id>/; it is attached when the message is sent."""
        import hashlib, secrets, unicodedata
        self.authorize("chat.post", token)
        if not isinstance(data, (bytes, bytearray)) or not 0 < len(data) <= self.MAX_UPLOAD_BYTES:
            raise AuthorizationError("file must be 1 byte..64 MB")
        base = Path(str(name or "")).name.strip()
        base = "".join(c for c in base if not unicodedata.category(c).startswith("C") and c not in "\\/:")
        base = base.lstrip(".")[:120] or "file"
        upload_id = "upl-" + secrets.token_hex(16)
        folder = self.root / "artifacts" / "uploads" / upload_id
        from .storage_quota import budget
        with budget(self.root, len(data), AuthorizationError):
            folder.mkdir(parents=True, exist_ok=False)
            (folder / base).write_bytes(bytes(data))
            from .actor import member_scope
            if member_scope() is not None:
                # Who staged it: a member can attach only their own uploads.
                (folder.parent / (upload_id + ".owner")).write_text(member_scope(), encoding="utf-8")
        return {"upload_id": upload_id, "name": base, "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest()}

    def staged_upload(self, upload_id: str) -> Path:
        if not isinstance(upload_id, str) or not self.UPLOAD_ID_RE.fullmatch(upload_id):
            raise AuthorizationError("unknown upload")
        folder = self.root / "artifacts" / "uploads" / upload_id
        files = [f for f in folder.iterdir() if f.is_file() and not f.is_symlink()] if folder.is_dir() else []
        if len(files) != 1:
            raise AuthorizationError("unknown upload")
        from .actor import member_scope
        if member_scope() is not None:
            stamp = folder.parent / (upload_id + ".owner")
            if not stamp.is_file() or stamp.read_text(encoding="utf-8") != member_scope():
                raise AuthorizationError("unknown upload")
        return files[0]

    def owner_create_project(self, name: str, token: str | None = None) -> dict[str, Any]:
        """New project = its own folder under the factory root + its own director dialog."""
        import unicodedata
        self.authorize("project.add", token)
        name = (name or "").strip()
        if not 1 <= len(name) <= 80 or any(unicodedata.category(c).startswith("C") for c in name):
            raise AuthorizationError("project name must be 1..80 visible characters")
        slug = re.sub(r"[^0-9a-zа-яё]+", "-", name.lower()).strip("-")[:40] or "project"
        base = self.root / "projects"
        folder = base / slug
        n = 2
        while folder.exists():
            folder = base / f"{slug}-{n}"; n += 1
        folder.mkdir(parents=True)
        project = self.store.add_project(name, folder)
        from .actor import member_scope
        if member_scope() is not None:
            owner_workspace.claim_project(self.store.db, project["project_id"], member_scope())
            ws = owner_workspace.member_workspace(self.store.db, member_scope(), member_scope(),
                                                  selection={"project_id": project["project_id"]})
        else:
            ws = owner_workspace.workspace(self.store.db, selection={"project_id": project["project_id"]})
        return {"project_id": project["project_id"], "name": name,
                "conversation_id": ws["selected_conversation_id"]}

    def _sync_director_chat_selection(self, agent_id: str, model_id: str | None) -> None:
        if agent_id not in ("director", "director-agent"):
            return
        current = self.store.get_chat_model_selection("director")
        if current is not None:
            # Keep this legacy model screen consistent with the chat. If the
            # new author equals the manual reviewer, require a new reviewer.
            current["director_model"] = model_id
            from .model_selection import normalize_selection
            try:
                normalize_selection(current)
            except ValueError as exc:
                raise AuthorizationError(str(exc)) from None
            self.store.set_chat_model_selection("director", current)

    def chat_model_selection(self, conversation_id: str, token: str | None = None) -> dict:
        self.authorize("chat.read", token)
        self._require_conversation(conversation_id)
        from .model_selection import DEFAULT_SELECTION
        conversations = self.chat().conversations()
        if not any(c["conversation_id"] == conversation_id and c["kind"] == "director" for c in conversations):
            raise AuthorizationError("Model selection is available in the director conversation")
        selected = self.store.get_chat_model_selection(conversation_id)
        if selected is None:
            route = self.store.get_route("director") or self.store.get_route("director-agent") or {}
            selected = {**DEFAULT_SELECTION, "director_model": route.get("primary_model")}
        candidates = {m["model_id"]: {"model_id": m["model_id"], "source": "registry", "updated_at": m.get("updated_at"),
                       "pricing": None} for m in self.store.list_models()}
        # Read saved catalogue only. Opening settings must not call models/providers.
        snapshots = sorted((self.root / "artifacts").glob("director-*/catalogue-raw.json"),
                           key=lambda path: path.stat().st_mtime, reverse=True)
        for path in snapshots:
            try:
                import json
                snapshot = json.loads(path.read_text())
                for model in snapshot["body"]["data"]:
                    candidates[model["id"]] = {"model_id": model["id"], "source": "saved_catalogue",
                        "updated_at": snapshot.get("fetched_at"), "pricing": model.get("pricing"),
                        "created": model.get("created"), "context_length": model.get("context_length"),
                        "output": (model.get("architecture") or {}).get("output_modalities")}
                break
            except (OSError, ValueError, KeyError, TypeError):
                continue
        for key in ("director_model", "executor_model", "reviewer_model"):
            if selected.get(key):
                candidates.setdefault(selected[key], {"model_id": selected[key], "source": "owner_selection", "pricing": None})
        from .model_selection import FACTORY_ROLES
        from . import model_skills
        skills = model_skills.load(self.root)
        for item in candidates.values():
            item["skills"] = model_skills.summary(skills, item["model_id"])
            item["fits"] = [role for role in model_skills.ROLE_FLOORS
                            if skills and model_skills.check(role, item["model_id"], skills)[0]]
        return {"skills_as_of": (skills or {}).get("as_of"), "floors": model_skills.ROLE_FLOORS,
                "selection": selected, "candidates": sorted(candidates.values(), key=lambda m: m["model_id"]),
                "roles": FACTORY_ROLES,
                "note": "Saved catalogue; availability and price are rechecked at execution."}

    def set_chat_model_selection(self, conversation_id: str, selection: dict, token: str | None = None) -> dict:
        self.authorize("model.assign", token)
        self.chat_model_selection(conversation_id, token)
        if self.director_circuit is None:
            raise AuthorizationError("Director model selection is not enabled on this instance")
        from .model_selection import normalize_selection
        try:
            normalized = normalize_selection(selection)
        except ValueError as exc:
            raise AuthorizationError(str(exc)) from None
        saved = self.store.set_chat_model_selection(conversation_id, normalized)
        from .actor import current_actor
        self.factory.events.append("chat.model_selection.saved", actor=current_actor() or "owner",
                                   detail={"conversation_id": conversation_id, "selection": saved})
        return {"selection": saved}

    def chat_reconcile(self, token: str | None = None) -> int:
        self.authorize("chat.read", token)
        visible = self._visible_conversation_ids()
        if visible is not None:
            return sum(self.chat().reconcile(cid) for cid in sorted(visible))
        return self.chat().reconcile()

    def zoho(self) -> ZohoMailService:
        return ZohoMailService(self)

    def zoho_status(self, token: str | None = None) -> dict[str, Any]:
        self.authorize("mail.read", token)
        return self.zoho().status()

    def zoho_test(self, token: str | None = None) -> dict[str, Any]:
        self.authorize("mail.test", token)
        return self.zoho().test_connection()

    def zoho_request(self, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self.authorize("mail.request", token)
        self.factory.gate.require("human-owner", "MAIL_REQUEST", "outbox")
        return self.zoho().request_send(
            str(body["subject"]), str(body["body"]), list(body.get("recipients") or []),
        )

    def zoho_pending(self, token: str | None = None) -> list[dict[str, Any]]:
        self.authorize("mail.read", token)
        return self.zoho().pending()

    def zoho_approve(self, confirmation_id: str, token: str | None = None) -> dict[str, Any]:
        self.authorize("mail.approve", token)
        return self.zoho().approve(confirmation_id)

    def zoho_send(self, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self.authorize("mail.send", token)
        return self.zoho().send(str(body["confirmation_id"]), str(body["body"]))

    def run_autonomy(self, instruction: str, token: str | None = None) -> dict[str, Any]:
        self._authorize_operation("autonomy.run", token)
        if not self.free_cloud_enabled:
            raise AuthorizationError("autonomous free-cloud development is disabled")
        app_root = Path(__file__).resolve().parents[2]
        workspace = self.root / "workspaces" / f"autonomy-{new_id('ws')}"
        engine = AutonomyEngine(self, app_root=app_root, workspace=workspace)
        return engine.run(instruction)

    def router(self) -> ModelRouter:
        return ModelRouter(self)

    def model_status(self) -> list[dict[str, Any]]:
        return self.router().status_map()

    def fallback_status(self) -> dict[str, Any]:
        from .fallback import FALLBACK_CHAIN

        statuses = {m["model_id"]: m for m in self.model_status()}
        chain = []
        for model_id in FALLBACK_CHAIN:
            info = statuses.get(model_id)
            chain.append({
                "model_id": model_id,
                "status": info["status"] if info else "UNKNOWN",
                "cost_usd": info.get("last_test") if info else None,
                "external_allowed": info["external_allowed"] if info else False,
            })
        return {
            "enabled": self.free_cloud_enabled,
            "chain": chain,
            "events": self.store.fallback_events(limit=50),
            "limitations": [
                "GLM-5.3-Flash Free deprecated by provider — excluded from calls",
                "MiniMax M3.1 Flash Free absent from provider model list — NOT VERIFIED",
                "Local Qwen3:4b remains the small-task fallback only",
            ],
        }

    def set_agent_model(self, agent_id: str, body: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        self._authorize_operation("model.assign", token)
        self.registry.get(agent_id)
        registered = {m["model_id"] for m in self.store.list_models()}
        primary = body.get("primary_model")
        fallbacks = body.get("fallback_models", [])
        if not isinstance(fallbacks, list):
            raise AuthorizationError("fallback_models must be a list")
        for model_id in ([primary] if primary else []) + fallbacks:
            if model_id not in registered:
                raise AuthorizationError(f"model not registered: {model_id}")
        self._sync_director_chat_selection(agent_id, primary)
        route = self.store.set_route(agent_id, primary, fallbacks)
        self.factory.gate.require("human-owner", "MODEL_ASSIGN", agent_id)
        self.factory.events.append(
            "control.model.assigned",
            actor="control-center",
            detail={"agent_id": agent_id, "primary": primary, "fallbacks": fallbacks,
                    "source_ref": f"route:{agent_id}"},
        )
        return {"agent_id": agent_id, "route": route}

    def model_policy(self) -> list[dict[str, Any]]:
        from .model_policy import EXTERNAL_CALLS_ENABLED, ROLE_POLICY

        result = []
        for role, spec in ROLE_POLICY.items():
            route = self.store.get_route(role)
            primary = route["primary_model"] if route else spec["primary"]
            fallbacks = route["fallback_models"] if route else list(spec["fallbacks"])
            candidates = [primary] + [m for m in fallbacks if m]
            states = []
            active = None
            for model_id in candidates:
                try:
                    record = self.store.get_model(model_id)
                    status = record["availability"]
                    confirmed = bool(record["cost_confirmed"])
                except KeyError:
                    status, confirmed = "UNKNOWN", False
                states.append({"model_id": model_id, "status": status, "cost_confirmed": confirmed})
                if active is None and status == "installed":
                    active = model_id
            result.append({
                "role": role,
                "primary": primary,
                "fallbacks": fallbacks,
                "candidates": states,
                "active_local_model": active,
                "external_calls_enabled": EXTERNAL_CALLS_ENABLED,
                "source": "factory/control_center/model_policy.py + model_routes",
                "note": spec["note"],
            })
        return result

    def brand(self) -> dict[str, Any]:
        return brand_info()

    def _model_flags_snapshot(self) -> dict[str, Any]:
        """F-13: honest view of this instance's model-call permissions.

        The snapshot reflects the real CLI flags passed to this service
        (``--local-models``, ``--free-cloud``) and nothing else. It never
        reports a provider's live state (no network/model call is made) and
        never leaks tokens, URLs, env or any other secret — only the flags
        themselves.

        Fields:
          * ``local_models_enabled`` — real ``--local-models`` flag.
          * ``free_cloud_enabled``   — real ``--free-cloud`` flag.
          * ``paid_models_enabled`` — JEV has an approved nonzero ceiling.
            This does not enable paid executor models.
          * ``external_model_calls`` — enum derived from the three booleans:
            ``"DISABLED"`` iff none of them is True, otherwise ``"ENABLED"``.

        /api/health and server_status both call this method, so they can
        never diverge.
        """
        local = bool(self.local_models_enabled)
        free = bool(self.free_cloud_enabled)
        circuit = getattr(self, "director_circuit", None)
        paid = bool(circuit and circuit.ledger.limit > 0)
        flags = {
            "local_models_enabled": local,
            "free_cloud_enabled": free,
            "paid_models_enabled": paid,
            "external_model_calls": "ENABLED" if (local or free or circuit) else "DISABLED",
        }
        if circuit:
            flags["director_circuit"] = circuit.preflight()
            flags["paid_executor_models_enabled"] = False
        return flags

    # ---------------- CB-CORE external worker transport ---------------- #

    def _require_external_broker(self):
        if self._external_broker is None:
            # Fail-closed: no bindings configured on this instance.
            from ..external_workers import ExternalWorkerDisabled
            raise ExternalWorkerDisabled("external worker backend is disabled")
        return self._external_broker

    def external_worker_next(self, agent_id: str,
                             worker_token: str) -> dict[str, Any]:
        """Transport-scoped: deliver the next job assigned to ``agent_id``."""
        broker = self._require_external_broker()
        return broker.external_worker_next(agent_id, worker_token)

    def external_worker_event(self, agent_id: str, job_id: str,
                               worker_token: str, event: str,
                               data: dict[str, Any] | None) -> dict[str, Any]:
        broker = self._require_external_broker()
        return broker.external_worker_event(agent_id, job_id, worker_token,
                                             event, data)

    def external_worker_heartbeat(self, agent_id: str, worker_token: str,
                                   data: dict[str, Any] | None) -> dict[str, Any]:
        broker = self._require_external_broker()
        return broker.external_worker_heartbeat(agent_id, worker_token, data)

    def external_worker_snapshot(self, agent_id: str) -> dict[str, Any]:
        """Owner-facing, no credentials. Returns a stable shape even when the
        agent is unknown or no binding exists on this instance."""
        if self._external_broker is None:
            return {
                "agent_id": agent_id, "available": False,
                "execution_backend": None, "execution_label": None,
                "external_worker_state": {"state": "offline", "job_id": None, "last_seen": None},
                "last_job": None,
            }
        return self._external_broker.external_worker_snapshot(agent_id)

    # ------------------- Phase 1 read-only snapshots ------------------- #

    def _authorize_phase1(self, action: str, token: str | None) -> None:
        if action not in self.PHASE1_OPERATIONS:
            raise AuthorizationError(f"Phase 1 operation not allowed: {action}")
        if self.token and token != self.token:
            raise AuthorizationError("invalid or missing local token")

    def phase1_mail(self, token: str | None = None) -> dict[str, Any]:
        from . import phase1
        self._authorize_phase1("phase1.mail", token)
        return phase1.mail_consumer_snapshot(self.factory.db)

    def phase1_watchdog(self, token: str | None = None) -> dict[str, Any]:
        from . import phase1
        self._authorize_phase1("phase1.watchdog", token)
        # The two Night-1 / Auto-Dir holds are the only excluded_task_ids
        # Phase 1 promises to honour.  The watchdog itself reads this set
        # from its constructor, but the HTTP snapshot only needs to count
        # how many PENDING rows match it, so we pass the same tuple.
        excluded = tuple(getattr(self, "watchdog_excluded_task_ids", ()) or ())
        return phase1.watchdog_snapshot(self.factory.db, excluded_task_ids=excluded)

    def phase1_agents(self, token: str | None = None) -> dict[str, Any]:
        from . import phase1
        self._authorize_phase1("phase1.agents", token)
        return phase1.agents_coverage_snapshot(self.registry)

    def phase1_m7(self, token: str | None = None) -> dict[str, Any]:
        from . import phase1
        self._authorize_phase1("phase1.m7", token)
        # M7 store lookup degrades to empty when no project row exists —
        # we never raise through the HTTP boundary here.
        try:
            # Phase 1 M7 view is a health read, not a code-intelligence
            # query — always allowed, independent of DEMO gating.
            _, registry, _, _, _ = self._m7(allow_work=True)
            return phase1.m7_registrations_snapshot(registry)
        except Exception as exc:
            return {
                "available": False,
                "reason": f"m7:{type(exc).__name__}",
                "projects": [],
                "problems": [],
            }

    def phase1_router(self, token: str | None = None) -> dict[str, Any]:
        from . import phase1
        from .model_policy import ROLE_POLICY
        self._authorize_phase1("phase1.router", token)
        router = None
        try:
            router = self.router()
        except Exception:
            router = None
        return phase1.smart_router_snapshot(
            router, ROLE_POLICY,
            jev_enabled=bool(getattr(self, "phase1_jev_enabled", False)),
        )

    def server_status(self) -> dict[str, Any]:
        status = {
            "root": str(self.root),
            "db": str(self.factory.db.db_path),
            "mode": self.mode,
            "demo_mode": self.mode == "demo",
            "bind": "127.0.0.1 only",
            "token_required": bool(self.token),
            "python": platform.python_version(),
            "project_catalog_entries": len(self.store.list_catalog_projects()),
        }
        # F-13: flags come from one shared snapshot so /api/health and the
        # server card can never contradict each other.
        status.update(self._model_flags_snapshot())
        # F-09: observability for the managed queue, so owner/UI can tell the
        # difference between "waiting for the pool" and "waiting for the
        # owner". Nothing here is a model flag.
        status.update(self._pool_stats())
        # FACTORY-HANDS-01 R6: chat monitor failures outside shutdown land
        # in a thread-safe list and are now visible via server_status so
        # operators do not have to scrape the private chat object.
        if self._chat is not None:
            try:
                status["chat_monitor_errors"] = self._chat.monitor_errors()
            except Exception:
                status["chat_monitor_errors"] = []
        else:
            status["chat_monitor_errors"] = []
        # FACTORY-HANDS-R2 §5: expose RETRYING tasks (feedback-bearing)
        # and AWAITING_OWNER counts so the owner UI can show a single
        # honest line: "N waiting for owner, M in automatic retry". The
        # managed-queue-pool signals ("queue_queued", "queue_running")
        # cover live transport; this covers lifecycle state.
        try:
            with self.factory.db.connect() as conn:
                rows = conn.execute(
                    "SELECT status, COUNT(*) AS n FROM tasks "
                    "WHERE status IN ('RETRYING','AWAITING_OWNER','REVIEW_FAILED',"
                    " 'BLOCKED','DEAD_LETTER','PENDING','READY','DISPATCHED','VERIFYING') "
                    "GROUP BY status"
                ).fetchall()
            status["lifecycle_counts"] = {row["status"]: int(row["n"]) for row in rows}
            status["awaiting_owner_count"] = status["lifecycle_counts"].get("AWAITING_OWNER", 0)
            status["retrying_count"] = status["lifecycle_counts"].get("RETRYING", 0)
            status["source_snapshot_root"] = (
                str(self._source_snapshot_root) if self._source_snapshot_root else None
            )
        except Exception:  # pragma: no cover
            status["lifecycle_counts"] = {}
            status["awaiting_owner_count"] = 0
            status["retrying_count"] = 0
            status["source_snapshot_root"] = None
        return status

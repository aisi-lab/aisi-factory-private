"""Local worker manager for M3: multiple workers, leases, restartable processing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .orchestrator import Orchestrator


class WorkerManager:
    def __init__(self, root: str | Path, lease_seconds: int = 30):
        self.root = str(root)
        self.lease_seconds = lease_seconds
        self.factory = Orchestrator(self.root)

    def run_one(self, worker_id: str) -> dict[str, Any] | None:
        task = self.factory.claim_next(worker_id, self.lease_seconds)
        if task is None:
            return None
        return self.factory.process_claimed(task, worker_id)

    def run_until_empty(self, worker_id: str, max_tasks: int = 100) -> list[dict[str, Any]]:
        results = []
        for _ in range(max_tasks):
            result = self.run_one(worker_id)
            if result is None:
                break
            results.append(result)
        return results


def run_worker(
    root: str | Path,
    worker_id: str,
    *,
    limit: int = 1,
    lease_seconds: int = 30,
) -> list[dict[str, Any]]:
    """Top-level entrypoint safe for multiprocessing spawn."""
    manager = WorkerManager(root, lease_seconds)
    return manager.run_until_empty(worker_id, max_tasks=limit)

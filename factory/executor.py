"""Deterministic local executor (NOT an LLM agent)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


class ExecutorError(RuntimeError):
    pass


class DeterministicExecutor:
    """Produces a local JSON artifact from task payload; can fail deterministically."""

    def __init__(self, artifacts_dir: Path):
        self.artifacts_dir = artifacts_dir
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

    def execute(self, task: dict[str, Any], attempt: int) -> dict[str, Any]:
        payload = json.loads(task["payload"])
        fail_times = int(payload.get("fail_times", 0))
        if attempt <= fail_times:
            raise ExecutorError(f"deterministic executor failure on attempt {attempt}")

        content = {
            "task_id": task["task_id"],
            "correlation_id": task["correlation_id"],
            "content": payload.get("content", "ok"),
            "attempt": attempt,
        }
        # Canonical JSON is used only to compute a separate canonical hash.
        canonical = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        canonical_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

        path = self.artifacts_dir / f"{task['task_id']}_v{attempt}.json"
        # Actual bytes written to disk; SHA-256 below is computed from these bytes.
        path.write_text(canonical + "\n", encoding="utf-8")
        actual_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()

        return {
            "artifact_path": str(path),
            "sha256": actual_sha256,
            "canonical_sha256": canonical_sha256,
            "bytes": path.stat().st_size,
        }

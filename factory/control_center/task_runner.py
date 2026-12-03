"""Interactive single-task execution for the local DEMO Control Center.

Execution is always the deterministic local contract worker. Cancellation is
cooperative: it is checked before the child process starts and before the
result is accepted. No shell, arbitrary code or model call is introduced here.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any

from ..agent_runtime import AgentExecutionError, LocalContractAdapter, OllamaAdapter
from ..ids import utc_now


@dataclass
class RunHandle:
    task_id: str
    worker_id: str
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    status: str = "QUEUED"
    started_at: str = field(default_factory=utc_now)
    result: dict[str, Any] | None = None
    real_call: bool = False


class CancellableLocalAdapter(LocalContractAdapter):
    """Local deterministic adapter with operator cancellation checkpoints."""

    def __init__(self, factory, cancel_event: threading.Event, **kwargs):
        super().__init__(factory, **kwargs)
        self.cancel_event = cancel_event

    def execute(self, task_input):
        if self.cancel_event.is_set():
            raise AgentExecutionError("cancelled by operator before execution")
        output = super().execute(task_input)
        if self.cancel_event.is_set():
            raise AgentExecutionError("cancelled by operator before acceptance")
        return output


class CancellableOllamaAdapter(OllamaAdapter):
    """Real local model execution with cooperative operator cancellation."""

    def __init__(self, factory, cancel_event: threading.Event, model: str, **kwargs):
        super().__init__(factory, model=model, **kwargs)
        self.cancel_event = cancel_event

    def execute(self, task_input):
        if self.cancel_event.is_set():
            raise AgentExecutionError("cancelled before local model call")
        output = super().execute(task_input)
        if self.cancel_event.is_set():
            raise AgentExecutionError("cancelled before acceptance")
        return output


def execute_task(factory, task_id: str, worker_id: str, cancel: threading.Event,
                 adapter=None, *, lease_seconds: int = 30) -> dict[str, Any]:
    """Claim and process exactly one task using the selected local executor.

    CB-CORE: ``lease_seconds`` is an explicit keyword so an external worker
    adapter (claude-br1) can request a longer bounded lease. Existing callers
    keep the 30-second default and do not change behaviour.
    """
    if not isinstance(lease_seconds, int) or lease_seconds <= 0:
        raise ValueError("lease_seconds must be a positive integer")
    claimed = factory.claim_task(task_id, worker_id, lease_seconds=lease_seconds)
    if not claimed:
        return {"task_id": task_id, "status": "NOT_CLAIMED", "real_call": False}

    if cancel.is_set():
        factory.events.append(
            "task.stop.before_start",
            correlation_id=claimed["correlation_id"],
            task_id=task_id,
            actor="control-center",
            detail={"reason": "operator_stop"},
        )
        factory._transition(
            task_id,
            "CANCELLED",
            graph_state="FAILED",
            extra={"worker_id": None, "lease_expires_at": None, "lease_token": None},
            actor="control-center",
            detail={"reason": "operator_stop_before_start"},
        )
        return {"task_id": task_id, "status": "CANCELLED", "real_call": False}

    adapter = adapter or CancellableLocalAdapter(factory, cancel)
    result = factory.process_claimed(claimed, worker_id, adapter=adapter)
    result["real_call"] = isinstance(adapter, OllamaAdapter)
    return result

"""P0-C: explicit task lifecycle states. Reviewer PASS is not owner acceptance."""
from __future__ import annotations

from typing import Any

# (machine status, human label)
STATES = {
    "RUNNING": "Выполняется",
    "VERIFYING": "Проверяется",
    "REVIEW_FAILED": "Проверка не пройдена",
    "RETRYING": "Возвращена на доработку",
    "REVIEWED": "Проверена агентами",
    "TECHNICALLY_COMPLETE": "Технически завершена",
    "AWAITING_OWNER": "Ожидает решения владельца",
    "ACCEPTED": "Принята владельцем",
    "BLOCKED": "Заблокирована",
    "CANCELLED": "Отменена",
}

OWNER_DECISIONS = {"APPROVE", "REJECT"}

# Trusted task types. They are written by code that owns the creation route,
# never from the untrusted request payload.
OWNER_TASK_TYPE = "OWNER_TASK"
TECHNICAL_TASK_TYPE = "TECHNICAL_TASK"


def requires_owner_decision(task: dict[str, Any], *, legacy: bool = False) -> bool:
    """Acceptance policy from trusted task type, not from task payload.

    * OWNER_TASK (Control Center / chat / M7 handoff): always owner-gated.
    * TECHNICAL_TASK (autonomy/internal steps): never owner-gated.
    * default TASK: owner-gated for the integrated review path, technical for
      the legacy path (direct Orchestrator/CLI internal work).
    """
    task_type = task.get("task_type")
    if task_type == TECHNICAL_TASK_TYPE:
        return False
    if task_type == OWNER_TASK_TYPE:
        return True
    return not legacy

# P0-E: authoritative action contract per state. The Mac client reads this
# through /api/tasks/<id>/actions; no action is inferred in the UI.
ALLOWED_ACTIONS: dict[str, tuple[str, ...]] = {
    "PENDING": ("detail", "start", "stop"),
    "READY": ("detail", "start", "stop"),
    "DISPATCHED": ("detail", "stop"),
    "RUNNING": ("detail", "stop"),
    "VERIFYING": ("detail", "stop"),
    "REVIEW_FAILED": ("detail", "stop"),
    "RETRYING": ("detail", "start", "stop"),
    "REVIEWED": ("detail", "stop"),
    "TECHNICALLY_COMPLETE": ("detail", "artifacts"),
    "AWAITING_OWNER": ("detail", "decide", "stop", "artifacts"),
    "ACCEPTED": ("detail", "artifacts"),
    "BLOCKED": ("detail", "artifacts", "reopen"),
    "CANCELLED": ("detail",),
    "CLOSED": ("detail", "artifacts"),
    "DEAD_LETTER": ("detail", "artifacts"),
}


def allowed_actions(status: str) -> tuple[str, ...]:
    return ALLOWED_ACTIONS.get(status, ("detail",))


def label(status: str) -> str:
    return STATES.get(status, status)


def is_owner_acceptance(status: str) -> bool:
    return status == "ACCEPTED"


def human_agent_name(agent_id: str | None, role: str | None = None) -> str:
    """Human-facing executor name; technical ids are never used in the UI."""
    names = {
        "director": "ИИ-директор", "architect": "Архитектор",
        "developer": "Разработчик", "reviewer": "Проверяющий",
        "tester": "Тестировщик", "result": "Оформитель результата",
    }
    key = (role or "").lower()
    for candidate, human in names.items():
        if candidate in key or candidate in (agent_id or "").lower():
            return human
    return "Исполнитель фабрики"

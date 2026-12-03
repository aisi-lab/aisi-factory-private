"""Authorization gate: default deny, explicit allow-list, audited decisions."""

from __future__ import annotations

from .event_log import EventLog


class AuthorizationGate:
    ALLOWED = {
        "orchestrator": {"TASK", "REVIEW", "REPLY", "DECISION", "AGENT_RUN", "AGENT_REGISTER"},
        "executor": {"TASK"},
        "verifier": {"REVIEW", "VERIFY"},
        "reporter": {"DECISION"},
        "human-owner": {"*"},
    }

    def __init__(self, event_log: EventLog):
        self.events = event_log

    def check(
        self,
        actor: str,
        action: str,
        resource: str,
        *,
        correlation_id: str | None = None,
        task_id: str | None = None,
    ) -> bool:
        allowed = self.ALLOWED.get(actor, set())
        ok = "*" in allowed or action in allowed
        self.events.append(
            "authorization.checked",
            correlation_id=correlation_id,
            task_id=task_id,
            actor=actor,
            detail={"action": action, "resource": resource, "decision": "ALLOW" if ok else "DENY"},
        )
        return ok

    def require(
        self,
        actor: str,
        action: str,
        resource: str,
        *,
        correlation_id: str | None = None,
        task_id: str | None = None,
    ) -> None:
        if not self.check(actor, action, resource, correlation_id=correlation_id, task_id=task_id):
            raise PermissionError(f"DENY {actor}:{action} on {resource}")

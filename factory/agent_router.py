"""Dynamic agent selection on top of AgentRegistry.

The autonomy engine today picks an agent by a hard-coded template
(``director → director-agent`` etc.).  The registry exposes
:class:`AgentRegistry.find_for_role` but nothing calls it, and its
matching rule (``role in agent.roles``) is case-sensitive, which once
broke the whole DIR→ARCH→DEV chain when the role came in as ``director``
and the agent spec stored ``["Director"]``.

:func:`resolve_agent` is the thin, side-effect-free policy on top of the
registry:

* normalises roles to lowercase for matching;
* prefers an explicit ``hint`` when it is enabled and carries the role;
* otherwise picks the least-loaded enabled agent (fewest DISPATCHED/
  RUNNING claims) and ties on registration order;
* validates that at least one enabled agent covers the role, raising
  :class:`AgentRouterError` otherwise so callers can decide whether to
  fall back to a static template or fail the task fast.

The router never writes to the registry and never schedules work by
itself.  It is a read-only decision over existing data, so it is safe to
call inside ``Watchdog.dispatch_cycle`` or ``AutonomyEngine._create``
without changing durable state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .agent_runtime import AgentRegistry, AgentSpec
from .db import Database


class AgentRouterError(RuntimeError):
    """Raised when no enabled agent covers the requested role."""


@dataclass(frozen=True)
class AgentChoice:
    agent: AgentSpec
    reason: str   # "hint", "least_loaded", "first_enabled"


def resolve_agent(
    registry: AgentRegistry,
    role: str,
    *,
    hint: str | None = None,
    db: Database | None = None,
) -> AgentChoice:
    """Pick an enabled agent for ``role``.

    When ``db`` is supplied, the selection prefers the agent currently
    carrying the fewest live claims (``status IN
    ('DISPATCHED','RUNNING')``).  Without a database connection the
    selection falls back to registration order (what today's hard-coded
    template implicitly relies on), so behaviour is strictly equal or
    better than the status quo.
    """
    if not role:
        raise AgentRouterError("role is required")
    target = role.strip().lower()
    candidates = [a for a in registry.list()
                  if a.enabled and _covers_role(a, target)]
    if not candidates:
        raise AgentRouterError(f"no enabled agent covers role '{role}'")

    if hint:
        hinted = next((a for a in candidates if a.agent_id == hint), None)
        if hinted is not None:
            return AgentChoice(hinted, "hint")

    if db is not None:
        loads = _load_map(db, [a.agent_id for a in candidates])
        candidates = sorted(candidates,
                            key=lambda a: (loads.get(a.agent_id, 0),
                                           a.agent_id))
        return AgentChoice(candidates[0], "least_loaded")

    return AgentChoice(candidates[0], "first_enabled")


def role_coverage(registry: AgentRegistry,
                  required_roles: Iterable[str]) -> dict[str, list[str]]:
    """Return a ``role → [agent_id, ...]`` map for debugging/UI.

    A role whose list is empty is a gap and should be surfaced to the
    owner (OpenCode inventory §5: "нет проверки, что роль покрыта хотя
    бы одним включённым агентом").  The function uses the same
    normalising rule as :func:`resolve_agent`.
    """
    agents = registry.list()
    coverage: dict[str, list[str]] = {}
    for role in required_roles:
        target = role.strip().lower()
        coverage[role] = [
            a.agent_id for a in agents
            if a.enabled and _covers_role(a, target)
        ]
    return coverage


def _covers_role(agent: AgentSpec, target_lc: str) -> bool:
    for r in agent.roles:
        if r.strip().lower() == target_lc:
            return True
    return False


def _load_map(db: Database, agent_ids: list[str]) -> dict[str, int]:
    if not agent_ids:
        return {}
    marks = ",".join("?" for _ in agent_ids)
    with db.connect() as conn:
        rows = conn.execute(
            f"""
            SELECT agent_id, COUNT(*) AS n
            FROM tasks
            WHERE status IN ('DISPATCHED','RUNNING')
              AND agent_id IN ({marks})
            GROUP BY agent_id
            """,
            tuple(agent_ids),
        ).fetchall()
    return {r["agent_id"]: int(r["n"]) for r in rows}

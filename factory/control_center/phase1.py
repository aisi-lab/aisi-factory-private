"""Read-only HTTP surface for the Phase 1 P0 cores.

The five Phase 1 modules (MailConsumer, Watchdog, AgentRouter,
M7 linux registration, SmartRouter) are implemented and
tested separately (``br1/core-phase1-20261126`` @ 0674a59).
Independent acceptance has not yet happened, so this module
**does not touch Phase 1 code**; it only reads durable state
those modules operate on and exposes small JSON snapshots the
Mac client can render.

Nothing here mutates state.  Every snapshot:

* takes read-only inputs (``db``, ``registry``, ``model_router``,
  ``m7_store``, policy map);
* degrades gracefully to a stable empty payload when a table,
  file or helper is missing (so an untouched prod control-center
  still answers 200, not 500);
* never leaks tokens, keys, env or payloads.

Callers:

* :mod:`factory.control_center.service` adds thin methods that
  pass the service's own attributes.
* :mod:`factory.control_center.server` wires those to
  ``/api/phase1/{mail,watchdog,agents,m7,router}``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "mail_consumer_snapshot",
    "watchdog_snapshot",
    "agents_coverage_snapshot",
    "m7_registrations_snapshot",
    "smart_router_snapshot",
]


# ------------------------------------------------------------------ utils


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def _age_seconds(now: datetime, value: Any) -> float | None:
    then = _parse_ts(value)
    if then is None:
        return None
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0.0, (now - then).total_seconds())


def _utc_now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _safe_fetchall(conn, sql: str, params: tuple = ()) -> list[Mapping[str, Any]]:
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    except Exception:
        return []


# ---------------------------------------------------------------- 1. mail


def mail_consumer_snapshot(db) -> dict[str, Any]:
    """Status distribution and WAITING backlog from the ``messages`` table.

    The MailConsumer polls SENT/WAITING messages and transitions them
    through DELIVERED → PROCESSING → … → CLOSED.  The UI needs a
    single snapshot that answers:

    * how many are in each state right now?
    * how old is the oldest WAITING one?
    * are any stuck in PROCESSING past the configured timeout?

    Nothing here calls the consumer; it reads what the consumer wrote.
    """
    now = _utc_now()
    try:
        with db.connect() as conn:
            rows = _safe_fetchall(
                conn,
                "SELECT status, COUNT(*) AS n FROM messages GROUP BY status",
            )
            status_counts = {str(r["status"]): int(r["n"]) for r in rows}
            oldest = _safe_fetchall(
                conn,
                "SELECT MIN(created_at) AS oldest FROM messages "
                "WHERE status IN ('SENT','WAITING')",
            )
            oldest_pending = oldest[0]["oldest"] if oldest else None
            stuck = _safe_fetchall(
                conn,
                "SELECT message_id, to_agent, processing_at FROM messages "
                "WHERE status = 'PROCESSING' AND processing_at IS NOT NULL "
                "ORDER BY processing_at ASC LIMIT 5",
            )
            recent = _safe_fetchall(
                conn,
                "SELECT message_id, from_agent, to_agent, type, status, created_at "
                "FROM messages ORDER BY created_at DESC LIMIT 20",
            )
    except Exception as exc:
        return {
            "available": False,
            "reason": f"db:{type(exc).__name__}",
            "status_counts": {},
            "oldest_pending_age_s": None,
            "stuck_processing": [],
            "recent": [],
        }
    stuck_view = [
        {
            "message_id": r["message_id"],
            "to_agent": r["to_agent"],
            "age_s": _age_seconds(now, r["processing_at"]),
        }
        for r in stuck
    ]
    return {
        "available": True,
        "status_counts": status_counts,
        "oldest_pending_age_s": _age_seconds(now, oldest_pending),
        "stuck_processing": stuck_view,
        "recent": [
            {
                "message_id": r["message_id"],
                "from_agent": r["from_agent"],
                "to_agent": r["to_agent"],
                "type": r["type"],
                "status": r["status"],
                "age_s": _age_seconds(now, r["created_at"]),
            }
            for r in recent
        ],
    }


# ----------------------------------------------------------- 2. watchdog


def watchdog_snapshot(
    db,
    *,
    excluded_task_ids: tuple[str, ...] = (),
    heartbeat_timeout_seconds: float = 180.0,
) -> dict[str, Any]:
    """Dispatcher/heartbeat/job-expiry state for the Watchdog UI panel.

    The real :class:`factory.watchdog.Watchdog` is driven by an
    orchestrator loop, not the HTTP service.  This snapshot answers
    the three questions the UI asks about that loop:

    * which tasks are waiting (PENDING/READY/RETRYING) and how many
      of those are explicitly held (NIGHT-1, AUTO-DIR)?
    * which workers' heartbeats have gone stale beyond
      ``heartbeat_timeout_seconds``?
    * which external-worker jobs are past their ``expires_at``?
    """
    now = _utc_now()
    held = set(excluded_task_ids or ())
    try:
        with db.connect() as conn:
            waiting = _safe_fetchall(
                conn,
                "SELECT task_id, status, attempts FROM tasks "
                "WHERE status IN ('PENDING','READY','RETRYING') "
                "ORDER BY task_id",
            )
            counts = _safe_fetchall(
                conn,
                "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status",
            )
            lifecycle = {str(r["status"]): int(r["n"]) for r in counts}
            heartbeats = _safe_fetchall(
                conn,
                "SELECT agent_id, state, job_id, last_seen "
                "FROM external_worker_heartbeats",
            )
            expired_jobs = _safe_fetchall(
                conn,
                "SELECT job_id, agent_id, task_id, state, updated_at "
                "FROM external_worker_jobs "
                "WHERE state = 'EXPIRED' ORDER BY updated_at DESC LIMIT 20",
            )
    except Exception as exc:
        return {
            "available": False,
            "reason": f"db:{type(exc).__name__}",
            "waiting": {"total": 0, "held": 0, "by_status": {}},
            "lifecycle_counts": {},
            "heartbeats": [],
            "stale_workers": [],
            "expired_jobs": [],
        }
    by_status: dict[str, int] = {}
    held_count = 0
    for row in waiting:
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
        if row["task_id"] in held:
            held_count += 1
    hb_view = []
    stale: list[dict[str, Any]] = []
    for row in heartbeats:
        age = _age_seconds(now, row["last_seen"])
        entry = {
            "agent_id": row["agent_id"],
            "state": row.get("state") if isinstance(row, dict) else row["state"],
            "job_id": row["job_id"],
            "age_s": age,
        }
        hb_view.append(entry)
        if age is not None and age > heartbeat_timeout_seconds:
            stale.append(entry)
        elif (row.get("state") if isinstance(row, dict) else row["state"]) == "stale":
            stale.append(entry)
    return {
        "available": True,
        "now": now.isoformat(),
        "waiting": {
            "total": len(waiting),
            "held": held_count,
            "excluded_task_ids": sorted(held),
            "by_status": by_status,
        },
        "lifecycle_counts": lifecycle,
        "heartbeat_timeout_s": heartbeat_timeout_seconds,
        "heartbeats": hb_view,
        "stale_workers": stale,
        "expired_jobs": [
            {
                "job_id": r["job_id"],
                "agent_id": r["agent_id"],
                "task_id": r["task_id"],
                "updated_at": r["updated_at"],
            }
            for r in expired_jobs
        ],
    }


# ------------------------------------------------------------- 3. agents


_DEFAULT_JOURNEY_ROLES = (
    "director", "chief-architect", "architect", "designer",
    "developer", "tester", "auditor", "deployer", "owner",
)


def agents_coverage_snapshot(
    registry,
    *,
    required_roles: tuple[str, ...] = _DEFAULT_JOURNEY_ROLES,
) -> dict[str, Any]:
    """Role → enabled agents map, via case-insensitive matching.

    Mirrors :func:`factory.agent_router.role_coverage` but lives on
    the HTTP side so a UI can show which roles have at least one
    enabled candidate.  No writes, no scheduling, no model calls.
    """
    try:
        agents = list(registry.list())
    except Exception as exc:
        return {
            "available": False,
            "reason": f"registry:{type(exc).__name__}",
            "roles": {},
        }
    coverage: dict[str, list[dict[str, Any]]] = {role: [] for role in required_roles}
    missing: list[str] = []
    for agent in agents:
        roles = [str(r).lower() for r in getattr(agent, "roles", [])]
        for role in required_roles:
            if role.lower() in roles:
                coverage[role].append(
                    {
                        "agent_id": agent.agent_id,
                        "enabled": bool(getattr(agent, "enabled", False)),
                        "roles": list(getattr(agent, "roles", [])),
                        "description": getattr(agent, "description", "") or "",
                    }
                )
    for role, entries in coverage.items():
        if not any(e["enabled"] for e in entries):
            missing.append(role)
    return {
        "available": True,
        "required_roles": list(required_roles),
        "roles": coverage,
        "missing_enabled_coverage": missing,
        "total_agents": len(agents),
    }


# ---------------------------------------------------------------- 4. M7


def m7_registrations_snapshot(project_registry) -> dict[str, Any]:
    """Which projects M7 knows, and whether their roots exist on disk.

    OpenCode reported that production's ``runtime`` project is
    unregistered and ``aisi`` points at a macOS-only path.  This
    snapshot surfaces both: for each registered project we return
    ``root_path``, whether the path exists on this host, and the
    source/test dir counts so the UI can show a clear fix-this chip.

    The parameter is a :class:`factory.m7.registry.ProjectRegistry`
    (``.list()`` returns the registered projects).
    """
    try:
        projects = list(project_registry.list())
    except Exception as exc:
        return {
            "available": False,
            "reason": f"store:{type(exc).__name__}",
            "projects": [],
        }
    view = []
    for row in projects:
        row = dict(row) if isinstance(row, Mapping) else row
        project_id = row.get("project_id")
        # ``list()`` only returns the short projection; the full row
        # (source/test dirs) lives on ``.get()`` after a JSON decode.
        detail: dict[str, Any] = {}
        if project_id:
            try:
                detail = dict(project_registry.get(project_id))
            except Exception:
                detail = {}
        merged = {**row, **detail}
        root = merged.get("root_path")
        exists = False
        if isinstance(root, str) and root:
            try:
                exists = Path(root).is_dir()
            except OSError:
                exists = False
        view.append(
            {
                "project_id": project_id,
                "root_path": root,
                "root_exists": exists,
                "root_is_macos_placeholder": isinstance(root, str) and root.startswith("/Users/"),
                "source_dirs": merged.get("source_dirs") or [],
                "test_dirs": merged.get("test_dirs") or [],
            }
        )
    return {
        "available": True,
        "projects": view,
        "problems": [
            {"project_id": p["project_id"],
             "reason": "root_missing" if not p["root_exists"] else "macos_placeholder"}
            for p in view
            if (not p["root_exists"]) or p["root_is_macos_placeholder"]
        ],
    }


# -------------------------------------------------------- 5. smart router


def smart_router_snapshot(
    model_router,
    role_policy: Mapping[str, Mapping[str, Any]] | None,
    *,
    jev_enabled: bool = False,
) -> dict[str, Any]:
    """Current baseline policy + JEV toggle state.

    SmartRouter prefers an owner hint, then a JEV classifier choice,
    then falls back to :meth:`ModelRouter.choose`.  This snapshot is
    the declarative view: for each policy role it reports the
    primary + fallbacks + the router's live status map.  JEV state
    is the toggle only — the live classifier is never called from
    here, so there is no latency cost and no key is touched.
    """
    status_rows: list[dict[str, Any]] = []
    try:
        if model_router is not None and hasattr(model_router, "status_map"):
            raw = model_router.status_map()
            if isinstance(raw, list):
                status_rows = [dict(r) for r in raw if isinstance(r, Mapping)]
    except Exception:
        status_rows = []
    status_by_model = {row.get("model_id"): row for row in status_rows if row.get("model_id")}
    roles_view = []
    for role, spec in (role_policy or {}).items():
        primary = spec.get("primary")
        fallbacks = list(spec.get("fallbacks") or [])
        candidates = [primary, *fallbacks] if primary else list(fallbacks)
        roles_view.append(
            {
                "role": role,
                "primary": primary,
                "fallbacks": fallbacks,
                "note": spec.get("note") or "",
                "candidate_status": [
                    {
                        "model_id": mid,
                        "available": bool((status_by_model.get(mid) or {}).get("available")),
                        "reason": (status_by_model.get(mid) or {}).get("reason"),
                    }
                    for mid in candidates
                ],
            }
        )
    return {
        "available": True,
        "jev": {
            "enabled": bool(jev_enabled),
            "backend": "typesafe.ai/v1/systemone" if jev_enabled else "disabled",
            "note": (
                "SmartRouter will ask JEV once per task before falling back "
                "to ModelRouter.choose. Disabled by default: no external key "
                "is loaded, so every call falls back deterministically."
            ),
        },
        "roles": roles_view,
        "status_map_rows": status_rows,
    }

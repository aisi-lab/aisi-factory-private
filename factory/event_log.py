"""Append-only event log with correlation IDs and evidence references."""

from __future__ import annotations

import json
from typing import Any

from .db import Database
from .ids import utc_now


class EventLog:
    def __init__(self, db: Database):
        self.db = db

    def append_with_conn(
        self,
        conn,
        event_type: str,
        *,
        correlation_id: str | None = None,
        task_id: str | None = None,
        actor: str = "system",
        detail: dict[str, Any] | None = None,
        evidence_ref: str | None = None,
    ) -> str:
        """Append an event inside an existing transaction (atomic with the state change)."""
        cursor = conn.execute(
            """
            INSERT INTO events
                (correlation_id, task_id, actor, event_type, detail, evidence_ref, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                correlation_id,
                task_id,
                actor,
                event_type,
                json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
                evidence_ref,
                utc_now(),
            ),
        )
        return cursor.lastrowid

    def append(
        self,
        event_type: str,
        *,
        correlation_id: str | None = None,
        task_id: str | None = None,
        actor: str = "system",
        detail: dict[str, Any] | None = None,
        evidence_ref: str | None = None,
    ) -> str:
        with self.db.connect() as conn:
            return self.append_with_conn(
                conn, event_type, correlation_id=correlation_id, task_id=task_id,
                actor=actor, detail=detail, evidence_ref=evidence_ref)

    def for_task(self, task_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE task_id = ? ORDER BY event_id", (task_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def for_correlation(self, correlation_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE correlation_id = ? ORDER BY event_id", (correlation_id,)
            ).fetchall()
        return [dict(row) for row in rows]

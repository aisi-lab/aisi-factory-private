"""Real local mail queue with idempotency and acknowledged delivery states."""

from __future__ import annotations

import json
from typing import Any

from .db import Database
from .event_log import EventLog
from .ids import new_id, utc_now

CORE_CYCLE = ("SENT", "DELIVERED", "PROCESSING", "REPLIED", "ACKED", "CLOSED")
# Consumer-only parking/terminal states layered on top of the core
# cycle.  Additive: the core transition contract and SQL schema stay
# unchanged, existing producers never emit them, and complete_cycle
# keeps walking the original 6 statuses only.
STATES = CORE_CYCLE + ("WAITING", "EXPIRED")
ACK_FIELDS = {
    "DELIVERED": "delivered_at",
    "PROCESSING": "processing_at",
    "REPLIED": "replied_at",
    "ACKED": "acked_at",
}


class MailBroker:
    def __init__(self, db: Database, event_log: EventLog):
        self.db = db
        self.events = event_log

    def send(
        self,
        from_agent: str,
        to_agent: str,
        kind: str,
        body: dict[str, Any],
        correlation_id: str,
        *,
        message_id: str | None = None,
        dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        message_id = message_id or new_id("msg")
        dedupe_key = dedupe_key or message_id
        with self.db.connect() as conn:
            existing = conn.execute(
                "SELECT * FROM messages WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone()
            if existing:
                return dict(existing)
            conn.execute(
                """
                INSERT INTO messages
                    (message_id, dedupe_key, correlation_id, from_agent, to_agent,
                     type, body, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'SENT', ?)
                """,
                (
                    message_id,
                    dedupe_key,
                    correlation_id,
                    from_agent,
                    to_agent,
                    kind,
                    json.dumps(body, ensure_ascii=False, sort_keys=True),
                    utc_now(),
                ),
            )
        self.events.append(
            "mail.sent",
            correlation_id=correlation_id,
            actor=from_agent,
            detail={"message_id": message_id, "to": to_agent, "type": kind},
            evidence_ref=message_id,
        )
        return self.get(message_id)

    def get(self, message_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM messages WHERE message_id = ?", (message_id,)).fetchone()
        if not row:
            raise KeyError(message_id)
        return dict(row)

    def transition(self, message_id: str, status: str, *, reply_body: dict[str, Any] | None = None) -> None:
        if status not in STATES:
            raise ValueError(status)
        field = ACK_FIELDS.get(status)
        with self.db.connect() as conn:
            if field:
                conn.execute(f"UPDATE messages SET status = ?, {field} = ? WHERE message_id = ?", (status, utc_now(), message_id))
            else:
                conn.execute("UPDATE messages SET status = ? WHERE message_id = ?", (status, message_id))
            if reply_body is not None:
                conn.execute(
                    "UPDATE messages SET reply_body = ? WHERE message_id = ?",
                    (json.dumps(reply_body, ensure_ascii=False, sort_keys=True), message_id),
                )
        self.events.append(
            "mail.status",
            actor="mail-broker",
            detail={"message_id": message_id, "status": status},
            evidence_ref=message_id,
        )

    def complete_cycle(self, message_id: str, *, reply_body: dict[str, Any] | None = None) -> dict[str, Any]:
        for status in CORE_CYCLE[1:]:
            self.transition(
                message_id,
                status,
                reply_body=reply_body if status == "REPLIED" else None,
            )
        return self.get(message_id)

    def list_for_correlation(self, correlation_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE correlation_id = ? ORDER BY created_at, message_id",
                (correlation_id,),
            ).fetchall()
        return [dict(row) for row in rows]

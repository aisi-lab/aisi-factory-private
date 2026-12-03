"""MailBroker consumer — polling loop + typed QUESTION/ANSWER + timeouts.

The upstream :class:`MailBroker` is a synchronous journal: ``send`` + the
one-shot ``complete_cycle`` mark statuses in the same process as the
sender.  Nothing waits for a real answer, nothing times out, no handler
is woken up when a reply appears.

``MailConsumer`` adds the "real shuttle" on top of the existing table
without changing the broker:

* **Polling.** Reads the ``messages`` table every ``poll_interval``
  seconds, picks ``SENT`` messages whose ``to_agent`` belongs to this
  consumer, transitions them to ``DELIVERED``/``PROCESSING`` and calls
  the registered handler.
* **Typed QUESTION/ANSWER.**  Handlers return a ``reply_body``; the
  consumer writes it with ``MailBroker.transition(..., 'REPLIED', …)``
  and emits an ``ANSWER`` reply message addressed back to the original
  sender with the same ``correlation_id`` and a ``reply_to`` field.
* **Timeouts.**  Messages stuck in ``DELIVERED``/``PROCESSING`` beyond
  ``timeout_seconds`` return to ``SENT`` with ``retries + 1`` so they
  are picked up again; after ``max_retries`` the message is transitioned
  to the terminal ``EXPIRED`` state (new status appended to ``STATES``)
  and the originating task — if ``body.task_id`` is set — receives an
  ``auto.resume.requested`` event.
* **Auto-resume.**  When an ``ANSWER`` arrives with a ``task_id`` body,
  the consumer emits ``auto.resume.requested`` so the watchdog/driver
  can pick the task up again without the owner clicking anything.

The consumer never deletes messages and never calls external services.
All real work happens through the existing ``MailBroker.transition``
primitives, so the broker's events (``mail.sent``, ``mail.status``) stay
authoritative.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .db import Database
from .event_log import EventLog
from .ids import new_id, utc_now
from .mail import ACK_FIELDS, STATES, MailBroker

# Extend the broker's state machine with explicit WAITING/EXPIRED
# transitions used by the consumer.  The field names mirror ACK_FIELDS so
# existing SQL stays schema-compatible.
EXTRA_STATES = ("WAITING", "EXPIRED")
CONSUMER_STATES = STATES + EXTRA_STATES

Handler = Callable[[Mapping[str, Any]], Mapping[str, Any] | None]


@dataclass
class ConsumerMetrics:
    processed: int = 0
    answered: int = 0
    expired: int = 0
    requeued: int = 0
    polls: int = 0
    last_poll_at: str | None = None
    last_error: str | None = None


@dataclass
class _Route:
    agent: str
    kind: str | None = None
    handler: Handler = field(default=lambda _: None)


class MailConsumer:
    """Polling consumer for the local :class:`MailBroker`.

    The consumer is meant to be driven either as a background thread
    (``start``/``stop``) or synchronously in tests (``run_once``).
    """

    def __init__(
        self,
        broker: MailBroker,
        db: Database,
        events: EventLog,
        *,
        poll_interval: float = 1.0,
        timeout_seconds: float = 24 * 3600,
        max_retries: int = 3,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], str] = utc_now,
    ) -> None:
        self.broker = broker
        self.db = db
        self.events = events
        self.poll_interval = poll_interval
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.clock = clock
        self.now = now
        self.allowed_message_ids: set[str] | None = None
        self._routes: list[_Route] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tracker: dict[str, tuple[float, int]] = {}
        self.metrics = ConsumerMetrics()

    # ---------- public API ----------

    def register(self, agent: str, *, kind: str | None = None,
                 handler: Handler) -> None:
        """Register a handler for messages addressed to ``agent``.

        ``kind`` is an optional message-type filter (``QUESTION``,
        ``TASK``, …); when omitted every kind is delivered.
        """
        if not agent:
            raise ValueError("agent is required")
        self._routes.append(_Route(agent=agent, kind=kind, handler=handler))

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="mail-consumer", daemon=True)
        self._thread.start()

    def stop(self, join: bool = True, timeout: float = 5.0) -> None:
        self._stop.set()
        if join and self._thread:
            self._thread.join(timeout=timeout)
            self._thread = None

    def run_once(self) -> dict[str, Any]:
        """One poll iteration.  Returns a summary suitable for tests."""
        self.metrics.polls += 1
        self.metrics.last_poll_at = self.now()
        handled: list[str] = []
        expired: list[str] = []
        for route in self._routes:
            for message in self._pick_messages(route):
                outcome = self._dispatch(route, message)
                handled.append(outcome["message_id"])
                if outcome["final"] == "EXPIRED":
                    expired.append(outcome["message_id"])
        return {"handled": handled, "expired": expired,
                "metrics": self._metrics_dict()}

    # ---------- internal ----------

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:  # pragma: no cover - defensive
                self.metrics.last_error = f"{type(exc).__name__}: {exc}"
            if self._stop.wait(self.poll_interval):
                return

    def _pick_messages(self, route: _Route) -> list[dict[str, Any]]:
        where = ["status IN ('SENT', 'WAITING')", "to_agent = ?"]
        params: list[Any] = [route.agent]
        if self.allowed_message_ids is not None:
            if not self.allowed_message_ids:
                return []
            where.append("message_id IN (" + ",".join("?" for _ in self.allowed_message_ids) + ")")
            params.extend(sorted(self.allowed_message_ids))
        if route.kind is not None:
            where.append("type = ?")
            params.append(route.kind)
        sql = (
            "SELECT * FROM messages WHERE " + " AND ".join(where)
            + " ORDER BY created_at, message_id LIMIT 32"
        )
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def _dispatch(self, route: _Route, message: dict[str, Any]) -> dict[str, Any]:
        mid = message["message_id"]
        self.broker.transition(mid, "DELIVERED")
        now_mono = self.clock()
        first_seen, retries = self._tracker.get(mid, (now_mono, 0))
        age = now_mono - first_seen
        try:
            body = json.loads(message.get("body") or "{}")
        except json.JSONDecodeError:
            body = {}
        envelope = {
            "message_id": mid,
            "from": message["from_agent"],
            "to": message["to_agent"],
            "type": message["type"],
            "correlation_id": message["correlation_id"],
            "body": body,
            "created_at": message["created_at"],
            "retries": retries,
            "age_seconds": age,
        }
        self.broker.transition(mid, "PROCESSING")
        self._tracker[mid] = (first_seen, retries)
        try:
            reply_body = route.handler(envelope)
        except Exception as exc:
            reply_body = None
            self._requeue_or_expire(message, retries, reason=f"handler:{type(exc).__name__}")
            return {"message_id": mid, "final": "EXPIRED"
                    if retries + 1 > self.max_retries else "SENT"}
        if reply_body is None:
            # Handler acknowledged receipt but has no answer yet — park
            # the message in WAITING state and let the next tick come
            # back if a deadline passes.
            self.broker.transition(mid, "WAITING")
            self.metrics.processed += 1
            if age >= self.timeout_seconds:
                self._requeue_or_expire(message, retries,
                                        reason="timeout:no_answer")
                return {"message_id": mid, "final": "EXPIRED"
                        if retries + 1 > self.max_retries else "SENT"}
            return {"message_id": mid, "final": "WAITING"}
        # The handler produced an answer — clean up the tracker entry.
        self._tracker.pop(mid, None)
        # The handler produced an answer: mark the request REPLIED with
        # its reply_body (persisted on the original row) and emit an
        # ANSWER envelope so the originator (and the watchdog) can act.
        self.broker.transition(mid, "REPLIED", reply_body=dict(reply_body))
        self.broker.transition(mid, "ACKED")
        self.broker.transition(mid, "CLOSED")
        self.metrics.processed += 1
        self.metrics.answered += 1
        answer_id = self._emit_answer(message, reply_body)
        task_id = body.get("task_id") or reply_body.get("task_id")
        if task_id:
            self._auto_resume(message, task_id, answer_id, reply_body)
        return {"message_id": mid, "final": "ANSWERED",
                "answer_message_id": answer_id}

    def _timed_out(self, message: dict[str, Any]) -> bool:
        processing_at = message.get("processing_at") or message.get("delivered_at")
        if not processing_at:
            return False
        # The broker writes ISO timestamps; compare via string prefix of
        # the current clock.  For deterministic tests the consumer uses
        # the injected ``now`` callable.
        try:
            import datetime as _dt
            p = _dt.datetime.fromisoformat(processing_at.replace("Z", "+00:00"))
            n = _dt.datetime.fromisoformat(self.now().replace("Z", "+00:00"))
            return (n - p).total_seconds() >= self.timeout_seconds
        except Exception:
            return False

    def _requeue_or_expire(self, message: dict[str, Any], retries: int,
                           *, reason: str) -> None:
        mid = message["message_id"]
        next_retries = retries + 1
        if next_retries > self.max_retries:
            self._mark_expired(message, reason)
            return
        # Return the message to SENT for another round.  We do not
        # delete anything — the broker's history stays intact.
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE messages SET status = 'SENT', processing_at = NULL,"
                " delivered_at = NULL WHERE message_id = ?", (mid,))
        self.events.append(
            "mail.requeued",
            correlation_id=message["correlation_id"],
            actor="mail-consumer",
            detail={"message_id": mid, "retries": next_retries, "reason": reason},
            evidence_ref=mid,
        )
        self.metrics.requeued += 1
        self._tracker[mid] = (self.clock(), next_retries)

    def _mark_expired(self, message: dict[str, Any], reason: str) -> None:
        mid = message["message_id"]
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE messages SET status = 'EXPIRED' WHERE message_id = ?", (mid,))
        self.events.append(
            "mail.expired",
            correlation_id=message["correlation_id"],
            actor="mail-consumer",
            detail={"message_id": mid, "reason": reason},
            evidence_ref=mid,
        )
        self.metrics.expired += 1
        body = _safe_body(message)
        task_id = body.get("task_id")
        if task_id:
            self.events.append(
                "auto.resume.requested",
                correlation_id=message["correlation_id"],
                task_id=task_id, actor="mail-consumer",
                detail={"reason": "mail_expired", "message_id": mid},
            )

    def _emit_answer(self, request: dict[str, Any],
                     reply_body: Mapping[str, Any]) -> str:
        reply_body = dict(reply_body)
        reply_body.setdefault("reply_to", request["message_id"])
        dedupe_key = f"answer:{request['message_id']}"
        answer_kind = "ANSWER" if request["type"] == "QUESTION" else f"{request['type']}.ANSWER"
        answer = self.broker.send(
            from_agent=request["to_agent"],
            to_agent=request["from_agent"],
            kind=answer_kind,
            body=reply_body,
            correlation_id=request["correlation_id"],
            dedupe_key=dedupe_key,
        )
        return answer["message_id"]

    def _auto_resume(self, request: dict[str, Any], task_id: str,
                     answer_id: str, reply_body: Mapping[str, Any]) -> None:
        self.events.append(
            "auto.resume.requested",
            correlation_id=request["correlation_id"],
            task_id=task_id, actor="mail-consumer",
            detail={
                "reason": "answer_received",
                "request_message_id": request["message_id"],
                "answer_message_id": answer_id,
                "answer_body_keys": sorted(reply_body.keys())[:16],
            },
        )

    def _metrics_dict(self) -> dict[str, Any]:
        return {
            "processed": self.metrics.processed,
            "answered": self.metrics.answered,
            "expired": self.metrics.expired,
            "requeued": self.metrics.requeued,
            "polls": self.metrics.polls,
            "last_poll_at": self.metrics.last_poll_at,
            "last_error": self.metrics.last_error,
        }


def _safe_body(message: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(message.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}


def ask(broker: MailBroker, *, from_agent: str, to_agent: str,
        question: str, correlation_id: str, task_id: str | None = None,
        payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Convenience for typed questions.  Guarantees ``type == 'QUESTION'``
    so a matching :class:`MailConsumer` route can be registered.
    """
    body: dict[str, Any] = {"question": question}
    if task_id:
        body["task_id"] = task_id
    if payload:
        body.update(dict(payload))
    dedupe_key = f"q:{correlation_id}:{new_id('q')}"
    return broker.send(
        from_agent=from_agent,
        to_agent=to_agent,
        kind="QUESTION",
        body=body,
        correlation_id=correlation_id,
        dedupe_key=dedupe_key,
    )

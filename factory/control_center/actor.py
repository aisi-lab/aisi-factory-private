"""Who is asking: the logged-in account, carried with the request.

The server sets it for each authenticated request; worker threads started
for that request copy it (contextvars.copy_context), so every paid model
call reserved in SpendLedger is attributed to the account that asked.
"""

from __future__ import annotations

import contextvars
import threading
from typing import Any, Callable

CURRENT_ACTOR: contextvars.ContextVar[str | None] = contextvars.ContextVar("factory_actor", default=None)
# A member's login when the request comes from a member account; None = the
# owner (sees everything), no auth, or the factory's own background work.
MEMBER_SCOPE: contextvars.ContextVar[str | None] = contextvars.ContextVar("factory_member_scope", default=None)


# Project of the chat message being worked on: SpendLedger checks the
# owner-set money limit of that project before every paid call.
CURRENT_PROJECT: contextvars.ContextVar[str | None] = contextvars.ContextVar("factory_project", default=None)


# Director job (director-msg-…) running in this thread: the owner can stop it.
CURRENT_JOB: contextvars.ContextVar[str | None] = contextvars.ContextVar("factory_job", default=None)


def current_job() -> str | None:
    return CURRENT_JOB.get()


def current_project() -> str | None:
    return CURRENT_PROJECT.get()


def current_actor() -> str | None:
    return CURRENT_ACTOR.get()


def member_scope() -> str | None:
    return MEMBER_SCOPE.get()


def bind(fn: Callable[..., Any]) -> Callable[..., Any]:
    """fn wrapped to run in a copy of the caller's context (thread targets)."""
    ctx = contextvars.copy_context()
    return lambda *a, **k: ctx.run(fn, *a, **k)


def thread(target: Callable[..., Any], **kwargs: Any) -> threading.Thread:
    return threading.Thread(target=bind(target), **kwargs)

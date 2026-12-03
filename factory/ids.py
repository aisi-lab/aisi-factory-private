"""Deterministic-shape unique identifiers (random suffix, no external services)."""

from __future__ import annotations

import secrets
from datetime import datetime, timezone


def new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(6)}"


def new_correlation_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"corr-{stamp}-{secrets.token_hex(3)}"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()

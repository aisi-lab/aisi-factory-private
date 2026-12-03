"""Independent verifier: hashes actual file bytes and checks logical provenance."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .event_log import EventLog


class Verifier:
    def __init__(self, event_log: EventLog):
        self.events = event_log

    def verify(
        self,
        *,
        task_id: str,
        artifact_path: str,
        expected_sha256: str,
        correlation_id: str,
        owner: str = "executor",
        verifier: str = "verifier",
    ) -> dict[str, Any]:
        path = Path(artifact_path)
        if not path.is_file():
            actual = None
            byte_ok = False
        else:
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            byte_ok = actual == expected_sha256

        logical_ok = owner != verifier
        canonical_ok = True
        try:
            payload = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
            if isinstance(payload, dict) and ("task_id" in payload or "correlation_id" in payload):
                canonical_ok = (
                    payload.get("task_id") == task_id
                    and payload.get("correlation_id") == correlation_id
                )
        except (OSError, json.JSONDecodeError):
            canonical_ok = True  # non-JSON artifacts are valid; byte hash is authoritative

        ok = byte_ok and logical_ok and canonical_ok
        detail = {
            "task_id": task_id,
            "actual_sha256": actual,
            "expected_sha256": expected_sha256,
            "byte_ok": byte_ok,
            "logical_ok": logical_ok,
            "canonical_ok": canonical_ok,
            "verdict": "VERIFIED" if ok else "TAMPERED",
        }
        self.events.append(
            "verifier.checked" if ok else "verifier.tamper_detected",
            correlation_id=correlation_id,
            task_id=task_id,
            actor=verifier,
            detail=detail,
            evidence_ref=artifact_path,
        )
        return {"ok": ok, **detail}

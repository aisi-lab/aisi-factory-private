"""F-05: opt-in independent model reviewer for the existing lifecycle.

No new orchestrator, no new provider, no account. The reviewer runs as a
separate TECHNICAL_TASK through the SAME factory/process_claimed path with the
existing FreeCloudAdapter. Installation is explicit and per-service via the
F-11 instance-hook binding; task payload and model answers can never turn it
on, change the model, or fall back to a deterministic PASS.

Codex review01 (message 20261123T003144Z-d10675c3650f) is addressed here:
trusted prompt is used in full, the parent is checked with a fresh VERIFYING
snapshot (lease/worker/version/root binding) before AND after the call, the
child artifact is anchored to artifacts/<child_id>/ with symlink/wrong-folder
guards, lease grace is not truncated, agent/model gates are strict, and the
binding is re-checked so a late reference after close() cannot call a model.
"""
from __future__ import annotations

import hashlib
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agent_runtime import FreeCloudAdapter
from .ids import utc_now
from .lifecycle_status import TECHNICAL_TASK_TYPE

REVIEWER_AGENT_ID = "reviewer-agent"
REVIEWER_ROLE = "Reviewer"
VERIFIED_STATUSES = frozenset({"CONNECTED", "TESTED", "ACTIVE"})
REQUIRED_AVAILABILITY = "available"
REQUIRED_PARENT_STATUS = "VERIFYING"
MAX_ARTIFACT_TEXT_BYTES = 256 * 1024
MAX_REVIEW_TEXT_BYTES = 256 * 1024
DEFAULT_TIMEOUT_S = 180
MAX_TIMEOUT_S = 300
LEASE_GRACE_S = 60
REVIEW_WORKER = "model-reviewer-worker"


class ReviewerUnavailable(RuntimeError):
    """Honest failure: the lifecycle must BLOCK, never silently PASS."""


@dataclass(frozen=True)
class ReviewerRequest:
    """Trusted metadata passed from the lifecycle to a typed model reviewer.

    ``prompt`` is the FULL trusted role prompt built by the lifecycle: role
    instruction + mandatory approved context + DIFF + TEST OUTPUT. It is never
    reconstructed from the artifact and never silently truncated. The identity
    fields are an explicit capability check, not data the model can influence.
    """

    task_id: str
    correlation_id: str
    prompt: str
    artifact_text: str
    requirements: tuple[Any, ...] | list[Any]
    criteria: tuple[Any, ...] | list[Any]
    artifact_index: tuple[Any, ...] | list[Any]
    task_version: int | None = None          # version captured AFTER VERIFYING
    lease_token: str | None = None           # parent's active held lease token
    worker_id: str | None = None             # parent's lease owner
    root_bound_identity: str | None = None   # str(Path(factory.db.root).resolve())


class ModelReviewer:
    """Narrow typed interface used by integrated_lifecycle."""


# ---------------------------------------------------------------------------
# Gate helpers — re-checked on EVERY call, never only at install time.
# ---------------------------------------------------------------------------

def _cost_is_free(value: Any, field: str) -> None:
    """Reject bool / NaN / Infinity / negative / paid costs.

    ``None`` means "no price declared in the registry"; it is tolerated only
    because the trusted install + service.free_cloud_enabled already gates the
    channel. It is never reported as a confirmed zero cost.
    """
    if value is None:
        return
    if isinstance(value, bool):
        raise ReviewerUnavailable(f"{field} is boolean, not a numeric cost")
    if not isinstance(value, (int, float)):
        raise ReviewerUnavailable(f"{field} is not numeric")
    number = float(value)
    if not math.isfinite(number) or number < 0 or number > 0:
        raise ReviewerUnavailable(f"{field} is not a free (zero) cost")


def _validate_model(service: Any, model_id: str) -> dict[str, Any]:
    """Re-check every gate before EACH call, not only at install time.

    The legacy router constant ``model_policy.EXTERNAL_CALLS_ENABLED`` is
    deliberately NOT read and NOT written: it stays False and is never claimed
    as an owner GO. The trusted explicit install plus the service free-cloud
    flag and the live registry state are the only gates here.
    """
    if not getattr(service, "free_cloud_enabled", False):
        raise ReviewerUnavailable("free cloud is disabled for this service")
    if (not isinstance(model_id, str)
            or not model_id.startswith("opencode/") or not model_id.endswith("-free")):
        raise ReviewerUnavailable("reviewer model must be a registered opencode/*-free model")
    try:
        record = service.store.get_model(model_id)
    except KeyError as exc:
        raise ReviewerUnavailable("reviewer model is not registered") from exc
    if record.get("provider") != "opencode" or record.get("kind") != "cloud":
        raise ReviewerUnavailable("reviewer model has an unexpected provider")
    _cost_is_free(record.get("cost_input"), "cost_input")
    _cost_is_free(record.get("cost_output"), "cost_output")
    if record.get("availability") != REQUIRED_AVAILABILITY:
        raise ReviewerUnavailable("reviewer model has no current registered availability")
    if record.get("connection_status") not in VERIFIED_STATUSES:
        raise ReviewerUnavailable("reviewer model has no verified router status")
    return record


def _allowed_free_models(service: Any) -> set[str]:
    allowed = set()
    for record in service.store.list_models():
        model_id = str(record.get("model_id") or "")
        try:
            _validate_model(service, model_id)
        except ReviewerUnavailable:
            continue
        if record.get("provider") == "opencode" and model_id.endswith("-free"):
            allowed.add(model_id)
    return allowed


def _check_binding(reviewer: "_InstalledModelReviewer", factory: Any) -> None:
    """Refuse a late captured reference after close() masked this service hooks."""
    from .integrated_lifecycle import SERVICE_HOOKS_ATTR
    hooks = getattr(factory, SERVICE_HOOKS_ATTR, None)
    if not isinstance(hooks, dict) or hooks.get("reviewer") is not reviewer:
        raise ReviewerUnavailable("reviewer is no longer bound to this service factory")
    root = str(Path(factory.db.root).resolve())
    if getattr(reviewer, "_root", None) != root:
        raise ReviewerUnavailable("reviewer root binding does not match this factory")


def _parent_is_active(factory: Any, request: ReviewerRequest) -> dict[str, Any]:
    """Only a VERIFYING parent with a held, owned, unexpired lease qualifies."""
    root = str(Path(factory.db.root).resolve())
    if request.root_bound_identity != root:
        raise ReviewerUnavailable("reviewer request is not bound to this factory root")
    try:
        parent = factory.get_task(request.task_id)
    except KeyError as exc:
        raise ReviewerUnavailable("origin task no longer exists") from exc
    if parent.get("correlation_id") != request.correlation_id:
        raise ReviewerUnavailable("origin correlation does not match")
    if parent.get("status") != REQUIRED_PARENT_STATUS:
        raise ReviewerUnavailable("origin task is not in VERIFYING")
    if request.task_version is None or parent.get("version") != request.task_version:
        raise ReviewerUnavailable("origin task version changed")
    if not request.lease_token or parent.get("lease_token") != request.lease_token:
        raise ReviewerUnavailable("origin task lease token changed or is missing")
    if not request.worker_id or parent.get("worker_id") != request.worker_id:
        raise ReviewerUnavailable("origin task lease owner changed or is missing")
    expiry = parent.get("lease_expires_at")
    if not expiry or str(expiry) <= utc_now():
        raise ReviewerUnavailable("origin task lease expired")
    return parent


def _reviewer_role(factory: Any) -> str:
    """The trusted reviewer agent must be enabled and carry the Reviewer role."""
    from .agent_runtime import AgentRegistry
    try:
        spec = AgentRegistry(factory.db, factory.gate).get(REVIEWER_AGENT_ID)
    except KeyError as exc:
        raise ReviewerUnavailable("trusted reviewer agent is not registered") from exc
    if not spec.enabled:
        raise ReviewerUnavailable("trusted reviewer agent is disabled")
    if REVIEWER_ROLE not in spec.roles:
        raise ReviewerUnavailable("trusted reviewer agent has no Reviewer role")
    return REVIEWER_ROLE


def _read_child_report(factory: Any, child_task_id: str) -> str:
    """Read ONLY the fresh artifact under artifacts/<child_task_id>/.

    Symlink components are rejected BEFORE any resolve(); the file is opened
    with a bounded read (max+1) so oversized content cannot be pulled into
    memory. Wrong task folder, symlink, missing file and SHA mismatch are all
    honest refusals.
    """
    child = factory.get_task(child_task_id)
    stored = child.get("artifact_path")
    if not stored:
        raise ReviewerUnavailable("review child has no artifact")
    root = Path(factory.db.root).resolve()
    artifacts_root = root / "artifacts"
    expected_dir = artifacts_root / child_task_id
    candidate = Path(os.path.normpath(str(stored)))
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = Path(os.path.normpath(str(candidate)))
    if not candidate.is_relative_to(expected_dir):
        raise ReviewerUnavailable("review artifact is outside the child task folder")

    # Reject symlinks on EVERY component from the child folder down to the
    # file BEFORE resolving anything. The expected directory itself must be a
    # real directory, not a link planted by a previous run.
    walked = candidate
    while True:
        if walked.is_symlink():
            raise ReviewerUnavailable("review artifact path contains a symlink")
        if walked == expected_dir or walked == walked.parent:
            break
        walked = walked.parent
    if not expected_dir.is_dir():
        raise ReviewerUnavailable("review child artifact folder is missing")
    if not candidate.is_file():
        raise ReviewerUnavailable("review artifact is missing")
    if not candidate.resolve().is_relative_to(expected_dir.resolve()):
        raise ReviewerUnavailable("review artifact resolves outside the child task folder")

    with candidate.open("rb") as handle:
        data = handle.read(MAX_REVIEW_TEXT_BYTES + 1)
    if not data or len(data) > MAX_REVIEW_TEXT_BYTES:
        raise ReviewerUnavailable("review artifact size outside limits")
    expected = child.get("artifact_sha256") or ""
    if hashlib.sha256(data).hexdigest() != expected:
        raise ReviewerUnavailable("review artifact SHA mismatch")
    return data.decode("utf-8", errors="strict")


class _InstalledModelReviewer(ModelReviewer):
    def __init__(self, service: Any, model_id: str, timeout_seconds: int):
        self.service = service
        self.factory = service.factory
        self.model_id = model_id
        self.timeout_seconds = timeout_seconds
        self._root = str(Path(service.factory.db.root).resolve())

    def review(self, request: ReviewerRequest) -> str:
        # The binding must STILL be active: a late reference captured before
        # close() must not start a model call after hooks were masked.
        _check_binding(self, self.factory)
        _validate_model(self.service, self.model_id)
        parent = _parent_is_active(self.factory, request)
        role = _reviewer_role(self.factory)

        factory = self.factory
        # review_request carries trusted origin metadata only; the model never
        # sees a payload switch. The FULL trusted prompt becomes the child's
        # instruction so DIFF / mandatory decisions / TEST OUTPUT reach it.
        payload = {
            "instruction": request.prompt,
            "integrated_review": False,
            "review_request": {
                "origin_task_id": request.task_id,
                "origin_correlation_id": request.correlation_id,
                "model": self.model_id,
                "expected_parent_version": request.task_version,
                "root_bound_identity": request.root_bound_identity,
            },
        }
        child = factory.create_task(
            task_id=None, task_type=TECHNICAL_TASK_TYPE,
            payload=payload, priority="P0", max_attempts=1,
            agent_id=REVIEWER_AGENT_ID, agent_role=role,
        )
        child_id = child["task_id"]
        factory.events.append(
            "model_review.requested",
            correlation_id=request.correlation_id, task_id=request.task_id,
            actor=REVIEW_WORKER,
            detail={"origin_task_id": request.task_id,
                    "origin_correlation_id": request.correlation_id,
                    "child_task_id": child_id, "model": self.model_id,
                    "report_sha256": None, "source": "model_reviewer",
                    "cost_usd": None, "cost_confirmed": False},
        )
        try:
            # Re-check immediately before and after the model call.
            _check_binding(self, self.factory)
            _validate_model(self.service, self.model_id)
            _parent_is_active(self.factory, request)
            # timeout+60 with the bound raised to MAX_TIMEOUT_S+60 so a
            # 300s timeout gets the full 360s lease, not a truncated grace.
            lease_seconds = min(self.timeout_seconds + LEASE_GRACE_S,
                                MAX_TIMEOUT_S + LEASE_GRACE_S)
            claimed = factory.claim_task(child_id, REVIEW_WORKER,
                                         lease_seconds=lease_seconds)
            if not claimed:
                raise ReviewerUnavailable("could not claim review child")
            adapter = FreeCloudAdapter(
                factory, model=self.model_id,
                allowed_models=_allowed_free_models(self.service),
                timeout_seconds=self.timeout_seconds)
            result = factory.process_claimed(claimed, REVIEW_WORKER, adapter=adapter)
            text = _read_child_report(factory, child_id)
            # Final identity/state check BEFORE returning any review text.
            _check_binding(self, self.factory)
            _validate_model(self.service, self.model_id)
            _parent_is_active(self.factory, request)
            child_row = factory.get_task(child_id)
            report_sha = child_row.get("artifact_sha256") or ""
            factory.events.append(
                "model_review.completed",
                correlation_id=request.correlation_id, task_id=request.task_id,
                actor=REVIEW_WORKER,
                detail={"origin_task_id": request.task_id,
                        "origin_correlation_id": request.correlation_id,
                        "child_task_id": child_id, "model": self.model_id,
                        "report_sha256": report_sha, "source": "model_reviewer",
                        "child_status": result.get("status"),
                        "cost_usd": None, "cost_confirmed": False},
                evidence_ref=child_row.get("artifact_path"),
            )
            return text
        except Exception as exc:
            factory.events.append(
                "model_review.failed",
                correlation_id=request.correlation_id, task_id=request.task_id,
                actor=REVIEW_WORKER,
                detail={"origin_task_id": request.task_id,
                        "origin_correlation_id": request.correlation_id,
                        "child_task_id": child_id, "model": self.model_id,
                        "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                        "source": "model_reviewer",
                        "cost_usd": None, "cost_confirmed": False},
            )
            raise ReviewerUnavailable(f"model reviewer failed: {exc}") from exc


def install_model_reviewer(service: Any, model_id: str, *,
                           timeout_seconds: int = DEFAULT_TIMEOUT_S) -> ModelReviewer:
    """Explicit trusted opt-in. No model call is made at installation."""
    if isinstance(timeout_seconds, bool) or not 1 <= int(timeout_seconds) <= MAX_TIMEOUT_S:
        raise ReviewerUnavailable("reviewer timeout outside bounds")
    _validate_model(service, model_id)
    from . import integrated_lifecycle as lifecycle
    if not hasattr(lifecycle, "bind_service_hooks"):
        raise ReviewerUnavailable("F-11 per-instance hook binding is required")
    reviewer = _InstalledModelReviewer(service, model_id, int(timeout_seconds))
    lifecycle.bind_service_hooks(service.factory, {"reviewer": reviewer})
    return reviewer

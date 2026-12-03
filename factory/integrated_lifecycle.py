"""P0-C: minimal integration of P0-A context + P0-B review into Orchestrator.

No second orchestrator: this module is called from the existing
Orchestrator.process_claimed() when the task payload carries
`integrated_review: true`. The old hash-only path remains untouched for tasks
that do not opt in.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable

from .agent_context import validate_delivered_context
from . import code_workspace
from .design_check import check_design
from .evidence_review import check_evidence
from .ids import utc_now
from .lifecycle_status import (
    OWNER_DECISIONS, STATES, human_agent_name, label, requires_owner_decision,
)
from .review import INVALID, Verdict, parse_verdict, render_feedback
from .role_prompts import build_role_prompt, context_for_role
from .test_runner import run_allowed

# ---------------------------------------------------------------------------
# F-11 hook resolution: every lifecycle hook (reviewer, tester, owner decision
# store, memory callback) is looked up through ``_get_hook(factory, name)``.
# The resolver prefers a PER-INSTANCE binding attached to the Orchestrator
# (``factory._service_hooks[name]``) and only falls back to the module-level
# global for direct Orchestrator/CLI callers and legacy tests that still set
# the module slot explicitly. Two ControlCenterService instances now hold
# independent bindings on their own Orchestrator; service A can never
# redirect service B's owner decisions or project memory via globals.
#
# Module slots are kept as the documented legacy contract (``il.MEMORY_ADD_HOOK
# = ...`` in older tests still works). Service-owned bindings never touch the
# module slots: closing service A cannot break service B.
# ---------------------------------------------------------------------------

REVIEWER_HOOK: Callable[..., str] | None = None
TESTER_HOOK: Callable[..., dict[str, Any]] | None = None
# Legacy module slot for owner decisions. The service-owned binding lives on
# ``factory._service_hooks["owner_decision_create"]`` and wins when present.
OWNER_DECISION_CREATE_HOOK: Callable[..., dict[str, Any]] | None = None
OWNER_DECISION_STATUS_HOOK: Callable[[str], str | None] | None = None
# Legacy module slot for project memory. Per-service callback on
# ``factory._service_hooks["memory_add"]`` wins when present.
MEMORY_ADD_HOOK: Callable[..., None] | None = None


# Attribute name the service uses on its Orchestrator to publish per-instance
# bindings. Kept as a constant so tests can look it up without importing a
# private symbol.
SERVICE_HOOKS_ATTR = "_service_hooks"

_HOOK_MODULE_NAMES: dict[str, str] = {
    "reviewer": "REVIEWER_HOOK",
    "tester": "TESTER_HOOK",
    "owner_decision_create": "OWNER_DECISION_CREATE_HOOK",
    "owner_decision_status": "OWNER_DECISION_STATUS_HOOK",
    "memory_add": "MEMORY_ADD_HOOK",
}


def _get_hook(factory: Any, name: str):
    """Resolve a lifecycle hook with membership-based instance precedence.

    Rule (Codex F-11 architecture note 20261122T200152Z-534e31f27851):
      * If the factory carries ``factory._service_hooks`` as a dict AND the
        hook name is PRESENT in it, the stored value wins — even when that
        value is explicit ``None``. An explicit ``None`` masks the legacy
        global so an unrelated test cannot grant a closed service a reviewer.
      * Only when the factory has no per-instance binding at all does the
        resolver fall back to the module-level global, preserving the direct
        ``Orchestrator``/CLI legacy contract.
    """
    if factory is not None:
        instance = getattr(factory, SERVICE_HOOKS_ATTR, None)
        if isinstance(instance, dict) and name in instance:
            return instance[name]
    module_key = _HOOK_MODULE_NAMES.get(name)
    if module_key is None:
        return None
    return globals().get(module_key)


def bind_service_hooks(factory: Any, hooks: dict[str, Any]) -> None:
    """Attach per-instance lifecycle hooks on a concrete ``Orchestrator``.

    Every key given in ``hooks`` is stored in the instance dict, including
    explicit ``None``. An explicit ``None`` is NOT dropped: it masks the
    legacy module slot for this factory so a reviewer/tester cannot be
    silently reactivated through a global mutation. Keys that are absent
    from ``hooks`` are left untouched.
    """
    if factory is None:
        return
    existing = getattr(factory, SERVICE_HOOKS_ATTR, None)
    if not isinstance(existing, dict):
        existing = {}
    for key, value in hooks.items():
        if key not in _HOOK_MODULE_NAMES:
            raise ValueError(f"unknown lifecycle hook: {key}")
        existing[key] = value
    setattr(factory, SERVICE_HOOKS_ATTR, existing)


def mask_service_hooks(factory: Any) -> None:
    """Replace every known hook on the factory with an explicit ``None``.

    Used on ``ControlCenterService.close``. The order forbids resetting to
    ``{}`` because that would expose the module-level fallback to a late
    callback; masking with explicit ``None`` keeps the instance binding in
    place but makes every late ``_get_hook`` return ``None``.
    """
    if factory is None:
        return
    existing = getattr(factory, SERVICE_HOOKS_ATTR, None)
    if not isinstance(existing, dict):
        existing = {}
    for key in _HOOK_MODULE_NAMES:
        existing[key] = None
    setattr(factory, SERVICE_HOOKS_ATTR, existing)


# Alias retained for backward compatibility with the earlier F-11 iteration;
# new code should call ``mask_service_hooks`` to make the masking intent
# explicit.
unbind_service_hooks = mask_service_hooks


def default_reviewer(prompt: str, artifact_text: str,
                     requirements: list[dict[str, Any]],
                     criteria: list[str]) -> str:
    """Deterministic reviewer: checks the actual artifact against requirements."""
    low = artifact_text.lower()
    violated: list[str] = []
    for req in requirements:
        fact = str(req.get("fact") or "")
        token = fact.lower().split()[-1].strip(".,") if fact else ""
        if token and token not in low and token not in {"logo", "layout", "mockup", "approved"}:
            violated.append(f"REQ: {fact}")
    for criterion in criteria or []:
        text = (criterion.get("text") or criterion.get("fact") or criterion.get("title")
                if isinstance(criterion, dict) else str(criterion))
        if not text:
            continue
        token = text.lower().split()[-1].strip(".,")
        if token and token not in low and token not in {"layout", "logo", "positions", "approved"}:
            violated.append(f"AC: {text}")
    if "OLD-LAYOUT" in artifact_text or "white backing" in low and "no white backing" not in low:
        violated.append("approved mockup: forbidden layout or white backing")
    if violated:
        return (
            "VERDICT: FAIL\n"
            "VIOLATED REQUIREMENTS: " + "; ".join(violated) + "\n"
            "REASON: actual artifact text does not satisfy the approved requirements\n"
            "EVIDENCE: artifact excerpt: " + artifact_text[:160] + "\n"
            "REQUIRED FIXES: remove every listed violation\n"
            "SOURCE REFS: " + ", ".join(str(r.get("source_ref") or "approved-context") for r in requirements)
        )
    return (
        "VERDICT: PASS\n"
        "VIOLATED REQUIREMENTS: none\n"
        "REASON: artifact satisfies the approved requirements and criteria\n"
        "EVIDENCE: sha256:" + hashlib.sha256(artifact_text.encode("utf-8")).hexdigest()
        + " (hash of reviewed artifact text)\n"
        "REQUIRED FIXES: none\n"
        "SOURCE REFS: " + ", ".join(str(r.get("source_ref") or "approved-context") for r in requirements)
    )


def _artifact_fields_for_transition(artifact_path: Path, artifact: dict[str, Any],
                                    root: Path, task: dict[str, Any],
                                    agent_run_id: str | None) -> dict[str, Any]:
    """F-07: resolve the on-disk artifact into stable task row fields.

    Stored path is relative to runtime root when the artifact lives under it
    (consistent with F-20); legacy absolute paths continue to be accepted by
    verify_task().
    """
    try:
        if artifact_path.is_relative_to(root):
            stored_path = str(artifact_path.relative_to(root))
        else:
            stored_path = str(artifact_path)
    except AttributeError:
        stored_path = str(artifact_path)
    return {
        "artifact_path": stored_path,
        "artifact_sha256": artifact.get("sha256") or "",
        "canonical_sha256": artifact.get("canonical_sha256") or "",
        "owner": task.get("agent_id") or "executor",
        "verifier": "verifier",
        "agent_run_id": agent_run_id,
    }


def _resolve_tester_workspace(root: Path, payload: dict[str, Any],
                              task_id: str | None) -> Path | None:
    """F-08 + BR1-003 R2: derive the trusted workspace or return None.

    Returns ``None`` when the workspace cannot be anchored to a safe
    ``workspaces/<task_id>`` path. The caller (``default_tester``) MUST treat
    ``None`` as an honest FAIL for code deliverables; it may never fall back
    to the runtime root, because that would let ``compileall`` pick up
    unrelated Python sources sitting at the root.

    Accepted inputs:
      * ``task_id`` validated by ``code_workspace._safe_task_id`` — safe single
        identifier without slashes, traversal, absolute paths or empty value.
      * ``payload["workspace_report"]["root"]`` only when it resolves exactly
        to ``workspaces/<task_id>``; any other value is ignored (the trusted
        path wins; if that path is empty the tester fails cleanly).
    """
    if not task_id:
        return None
    root = Path(root).resolve()
    try:
        trusted = code_workspace.workspace_for(root, str(task_id)).resolve()
    except Exception:
        return None
    report = payload.get("workspace_report") if isinstance(payload, dict) else None
    if isinstance(report, dict):
        wr_root = report.get("root")
        if wr_root:
            try:
                if Path(wr_root).resolve() != trusted:
                    # Payload tried to point the tester at a different
                    # directory. Keep the trusted workspace.
                    return trusted
            except Exception:
                return trusted
    return trusted


def default_tester(root: Path, payload: dict[str, Any],
                   *, task_id: str | None = None) -> dict[str, Any]:
    """F-08: run the allow-listed command in the task workspace, not runtime root.

    * Workspace resolution: an existing ``workspace_report.root`` wins (the
      developer already produced source files there); otherwise
      ``workspaces/<task_id>``; last resort — runtime root.
    * A code deliverable with an empty workspace never produces ok=True; the
      tester returns an explicit failure with a readable note.
    * A non-code deliverable (report/visual) does not need source files, so the
      tester records ``applicable=False`` and does not reject the task for
      having no Python sources. This mirrors the design_check contract, which
      is only applicable when a design reference is attached.
    * TESTER_HOOK signature (root, payload) stays the same for external
      overrides; the task_id kwarg is only used by the integrated path.
    """
    tid = task_id or (payload.get("task_id") if isinstance(payload, dict) else None)
    deliverable_type = str(payload.get("deliverable_type") or "report") if isinstance(payload, dict) else "report"
    workspace = _resolve_tester_workspace(Path(root), payload, tid)
    # BR1-003 R2: a code deliverable MUST have a trusted, anchored workspace.
    # An invalid/missing task_id (``..``, ``../other``, absolute path, empty,
    # or any value rejected by ``_safe_task_id``) results in ``workspace is
    # None`` — the tester must NOT silently compile the runtime root, because
    # that would let unrelated Python files produce a false PASS.
    if deliverable_type == "code" and workspace is None:
        return {
            "ok": False,
            "command": "python_compile_workspace",
            "returncode": -3,
            "note": ("code deliverable requires a trusted task_id for workspace "
                     "anchoring; refusing to compile the runtime root"),
            "workspace": None,
            "applicable": True,
        }
    if workspace is None:
        # Non-code deliverable without a trusted anchor: report applicability
        # explicitly instead of pretending the compile proved anything.
        return {
            "ok": True,
            "command": "python_compile_workspace",
            "returncode": 0,
            "note": f"no trusted workspace anchor; deliverable_type={deliverable_type}",
            "workspace": None,
            "applicable": False,
        }
    has_code = code_workspace.has_sources(workspace)
    if deliverable_type == "code":
        if not has_code:
            return {
                "ok": False,
                "command": "python_compile_workspace",
                "returncode": -2,
                "note": "empty workspace: no Python sources to compile",
                "workspace": str(workspace),
                "applicable": True,
            }
        # BR1-003: compile every Python source in the task workspace (not just
        # a hardcoded `factory` subtree). This catches broken files written
        # at the workspace root — `python_compile` with its "factory" argv
        # silently exited 0 with "Can't list factory" on such workspaces.
        result = run_allowed("python_compile_workspace", workspace, timeout=30)
        result.setdefault("workspace", str(workspace))
        result.setdefault("applicable", True)
        return result
    # Non-code deliverable: the artifact is the text/visual report itself and
    # there is nothing to compile. Do not mask the check as PASS of a run that
    # never happened — record applicable=False so the reviewer cannot rely on
    # tester.ok to prove code quality.
    if has_code:
        result = run_allowed("python_compile_workspace", workspace, timeout=30)
        result.setdefault("workspace", str(workspace))
        result.setdefault("applicable", True)
        return result
    return {
        "ok": True,
        "command": "python_compile_workspace",
        "returncode": 0,
        "note": f"no code to compile; deliverable_type={deliverable_type}",
        "workspace": str(workspace),
        "applicable": False,
    }


def _read_payload(factory: Any, task_id: str) -> dict[str, Any]:
    with factory.db.connect() as conn:
        row = conn.execute("SELECT payload FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(task_id)
    try:
        return json.loads(row["payload"] or "{}")
    except (ValueError, TypeError):
        return {}


def _write_payload(factory: Any, task_id: str, payload: dict[str, Any]) -> None:
    from .db import StaleVersionError
    with factory.db.connect() as conn:
        row = conn.execute("SELECT version FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            raise KeyError(task_id)
        cursor = conn.execute(
            "UPDATE tasks SET payload = ?, updated_at = ? WHERE task_id = ? AND version = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), utc_now(),
             task_id, row["version"]),
        )
        if cursor.rowcount != 1:
            raise StaleVersionError(f"task {task_id} payload version conflict")


def _transition(factory: Any, task_id: str, status: str, *, graph_state: str | None = None,
                reason: str = "", clear_lease: bool = False,
                extra: dict[str, Any] | None = None,
                expected_version: int | None = None) -> None:
    merged: dict[str, Any] = dict(extra or {})
    if graph_state:
        merged["graph_state"] = graph_state
    if clear_lease:
        merged.update({"worker_id": None, "lease_token": None, "lease_expires_at": None})
    factory._transition(task_id, status, extra=merged, actor="integrated-lifecycle",
                        detail={"status_label": label(status), "reason": reason},
                        expected_version=expected_version)
    factory.events.append(
        "task.lifecycle.status", task_id=task_id,
        detail={"status": status, "label": label(status), "reason": reason},
    )


def _record_task_memory(factory: Any, task_id: str, payload: dict[str, Any],
                        status: str, verdict: Any, artifact_path: Path, tests: dict[str, Any]) -> None:
    """Idempotently record one verified project fact after a task finishes."""
    memory_hook = _get_hook(factory, "memory_add")
    if memory_hook is None:
        return
    # A later owner rejection must still record its own verified failure fact,
    # even though the review already recorded a success fact for this task.
    if payload.get("memory_recorded") and status not in {"REJECTED", "BLOCKED"}:
        return
    try:
        memory_hook(
            task_id=task_id,
            project_id=str(payload.get("project_id") or Path(factory.db.root).name),
            status=status,
            verdict=str(getattr(verdict, "status", "UNKNOWN")),
            reason=str(getattr(verdict, "reason", "") or "")[:300],
            artifact_path=str(artifact_path),
            tests_ok=bool(tests.get("ok")),
        )
        payload["memory_recorded"] = True
        _write_payload(factory, task_id, payload)
    except Exception:
        pass


def handle_integrated_review(factory: Any, *, task: dict[str, Any], task_message: Any,
                             artifact: dict[str, Any], agent_run_id: str | None,
                             worker_id: str, clear_lease: dict[str, Any], attempt: int) -> dict[str, Any]:
    """Called from Orchestrator.process_claimed after the developer produced an artifact."""
    task_id = task["task_id"]
    root = Path(factory.db.root)
    payload = _read_payload(factory, task_id)
    factory.mail.complete_cycle(task_message["message_id"])

    # P0-A: validate the delivered context; missing mandatory data blocks.
    ctx = None
    try:
        raw_ctx = payload.get("agent_context")
        if raw_ctx is not None:
            ctx = validate_delivered_context(raw_ctx)
    except Exception as exc:
        reason = f"mandatory context invalid: {exc}"
        _transition(factory, task_id, "BLOCKED", graph_state="FAILED", reason=reason, clear_lease=True)
        return {"task_id": task_id, "status": "BLOCKED", "reason": reason}

    rendered = ctx.rendered if ctx else ""
    constraints = []
    criteria = list(payload.get("acceptance_criteria") or [])
    requirements = list(payload.get("requirements") or [])
    if ctx:
        constraints = [line for line in rendered.splitlines() if line.startswith("MANDATORY REQUIREMENT")]
    _transition(factory, task_id, "VERIFYING", reason="independent review started",
                expected_version=task.get("version"))

    artifact_path = Path(artifact["artifact_path"])
    if not artifact_path.is_absolute():
        artifact_path = root / artifact_path
    artifact_text = artifact_path.read_text(encoding="utf-8", errors="replace") if artifact_path.is_file() else ""

    deliverable_type = str(payload.get("deliverable_type") or "report")
    workspace_report = payload.get("workspace_report")
    artifact_index = [{"path": str(artifact_path), "sha256": artifact.get("sha256")}]

    # A code task with only a text report has no verifiable product.
    if deliverable_type == "code":
        produced = (workspace_report or {}).get("files") or []
        workspace_tests = (workspace_report or {}).get("tests") or {}
        if not produced or not workspace_tests.get("ok"):
            reason = "code task rejected: no saved source files or no passing automatic tests"
            _transition(factory, task_id, "REVIEW_FAILED", reason=reason, clear_lease=True)
            return {"task_id": task_id, "status": "REVIEW_FAILED", "reason": reason}
        reviewer_hook = _get_hook(factory, "reviewer")
        if reviewer_hook is None:
            reason = "code task requires an independent model reviewer; deterministic keyword review is not allowed"
            _transition(factory, task_id, "BLOCKED", graph_state="FAILED", reason=reason, clear_lease=True)
            return {"task_id": task_id, "status": "BLOCKED", "reason": reason}
        artifact_index.extend(produced)

    reviewer = _get_hook(factory, "reviewer") or default_reviewer
    review_body = f"Review the actual artifact for task {task_id}:\n{artifact_text}"
    if deliverable_type == "code" and workspace_report:
        review_body += (
            "\n\nSAVED FILES:\n" + json.dumps(workspace_report.get("files", []), ensure_ascii=False)
            + "\nDIFF:\n" + str(workspace_report.get("diff", ""))
            + "\nTEST OUTPUT:\n" + json.dumps(workspace_report.get("tests", {}), ensure_ascii=False)
            + "\nEvidence MUST cite sha256/file/test references, not phrases."
        )
    review_prompt = build_role_prompt("Reviewer", review_body, context_for_role("Reviewer", rendered))
    expected_version: int | None = None
    try:
        # F-05: ONLY the narrow ModelReviewer type gets the typed request. An
        # arbitrary object with a .review() attribute stays on the legacy
        # four-argument contract. Legacy hooks are otherwise untouched.
        from .model_reviewer import ModelReviewer, ReviewerRequest
        if isinstance(reviewer, ModelReviewer):
            # Fresh snapshot AFTER the VERIFYING transition and before the
            # call: expected version + held lease token/worker + root identity.
            current_parent = factory.get_task(task_id)
            expected_version = current_parent.get("version")
            request = ReviewerRequest(
                task_id=task_id,
                correlation_id=str(task.get("correlation_id") or ""),
                prompt=review_prompt,
                artifact_text=artifact_text,
                requirements=list(requirements),
                criteria=list(criteria),
                artifact_index=list(artifact_index),
                task_version=expected_version,
                lease_token=current_parent.get("lease_token"),
                worker_id=worker_id,
                root_bound_identity=str(Path(factory.db.root).resolve()),
            )
            review_text = str(reviewer.review(request) or "")
        else:
            review_text = str(reviewer(review_prompt, artifact_text, requirements, criteria) or "")
    except Exception as exc:
        reason = f"reviewer unavailable: {type(exc).__name__}: {exc}"
        from .db import StaleVersionError
        try:
            # CAS: never overwrite a terminal/concurrent state written while
            # the model was blocked (e.g. a cancellation).
            _transition(factory, task_id, "BLOCKED", graph_state="FAILED", reason=reason,
                        clear_lease=True, expected_version=expected_version)
        except StaleVersionError:
            # The concurrent terminal state (e.g. CANCELLED) is preserved;
            # report what is actually stored instead of claiming BLOCKED.
            current = factory.get_task(task_id)
            return {"task_id": task_id, "status": current["status"], "reason": reason,
                    "note": "concurrent terminal state preserved"}
        return {"task_id": task_id, "status": "BLOCKED", "reason": reason}
    verdict = parse_verdict(review_text)
    evidence = check_evidence(
        verdict, deliverable_type=deliverable_type,
        workspace_report=workspace_report, artifact_index=artifact_index,
    )
    if verdict.is_pass and not evidence.ok:
        verdict = Verdict(
            status=INVALID, valid=False,
            reason="verifiable evidence check failed: " + "; ".join(evidence.reasons),
            raw=verdict.raw,
        )

    # F-08: integrated path binds the task-specific workspace into the default
    # tester. An external TESTER_HOOK still receives (root, payload) unchanged.
    tester = _get_hook(factory, "tester") or (
        lambda r, p: default_tester(Path(r), p, task_id=task_id))
    tests = dict(tester(root, payload) or {})
    design = check_design(root, payload, screenshot_path=payload.get("screenshot_path")) \
        if payload.get("design_reference") else {"ok": True, "applicable": False, "diagnostics": []}

    passed = verdict.is_pass and bool(tests.get("ok")) and bool(design.get("ok"))
    reasons: list[str] = []
    if not verdict.valid:
        reasons.append("invalid or missing VERDICT")
    elif not verdict.is_pass:
        reasons.append("reviewer FAIL: " + ", ".join(verdict.violated_requirements))
    if not tests.get("ok"):
        reasons.append("tester failed: " + str(tests.get("returncode")))
    if not design.get("ok"):
        reasons.extend(design.get("diagnostics") or [])

    history = list(payload.get("review_history") or [])
    record = {
        "attempt": attempt,
        "artifact_path": str(artifact_path),
        "artifact_sha256": artifact.get("sha256"),
        "verdict": verdict.to_dict(),
        "evidence_check": {"ok": evidence.ok, "reasons": evidence.reasons,
                           "tokens": evidence.tokens, "deliverable_type": deliverable_type},
        "tests": {k: tests.get(k) for k in ("ok", "command", "returncode", "log_path", "duration_s")},
        "design": {"ok": design.get("ok"), "diagnostics": design.get("diagnostics"),
                   "visual": design.get("visual")},
        "passed": passed,
        "reason": "; ".join(reasons),
        "at": utc_now(),
    }
    history.append(record)
    payload["review_history"] = history
    payload["attempt_history"] = history  # P0-B compatible
    payload["review_last_status"] = "REVIEWED" if passed else "REVIEW_FAILED"

    if expected_version is not None:
        # The typed model path may spend minutes in review/tests. Commit its
        # payload, artifact, status events and pending owner decision together,
        # fenced by the original VERIFYING claim. A concurrent cancel wins.
        from .review_publication import finalize_typed_review
        return finalize_typed_review(
            factory, reviewer, request, task=task, payload=payload,
            passed=passed, verdict=verdict, tests=tests, design=design,
            reasons=reasons, attempt=attempt, artifact_path=artifact_path,
            artifact_fields=_artifact_fields_for_transition(
                artifact_path, artifact, root, task, agent_run_id))

    if passed:
        payload["screenshot_path"] = payload.get("screenshot_path")
        # F-07: bind the verified artifact to the task row on the first successful
        # transition so verify_task() can resolve it later. The path is stored
        # relative to runtime root when it lives inside it (consistent with F-20
        # restore), otherwise the absolute path is preserved.
        artifact_fields = _artifact_fields_for_transition(
            artifact_path, artifact, root, task, agent_run_id)
        _transition(factory, task_id, "REVIEWED",
                    reason="reviewer PASS + tests + design checks",
                    extra=artifact_fields)
        if requires_owner_decision(task):
            decision_id = None
            decision_create_hook = _get_hook(factory, "owner_decision_create")
            if decision_create_hook is not None:
                instruction = str(payload.get("instruction") or "Задача фабрики")
                title = str(payload.get("task_title") or instruction[:100])
                executor = human_agent_name(task.get("agent_id"), task.get("agent_role"))
                proposal = (
                    f"Задача «{title}». Проверяющий: {verdict.status}. "
                    f"Обоснование: {verdict.reason or 'не указано'}. "
                    f"Исправления: {', '.join(verdict.required_fixes) or 'не требовались'}."
                )
                consequences = (
                    "После одобрения задача получит статус «Принята владельцем» и будет "
                    "закрыта; при отказе — перейдёт в «Заблокирована»."
                )
                linked_artifacts = [str(artifact_path)]
                if payload.get("design_reference"):
                    linked_artifacts.append(str(payload["design_reference"].get("path") or ""))
                created_decision = decision_create_hook(
                    question=f"Одобрить результат задачи «{title}»",
                    status="PENDING", decision_text=None,
                    source_ref=f"factory.db:tasks/{task_id}",
                    task_id=task_id, task_title=title, executor=executor,
                    proposal=proposal, consequences=consequences,
                    artifacts=[a for a in linked_artifacts if a],
                )
                decision_id = created_decision.get("decision_id")
                factory.events.append(
                    "owner.decision.prepared", task_id=task_id,
                    detail={"decision_id": decision_id, "status": "PENDING"},
                )
            payload["owner_decision_id"] = decision_id
            payload["review_last_status"] = "AWAITING_OWNER"
            _record_task_memory(factory, task_id, payload, "REVIEWED", verdict, artifact_path, tests)
            _write_payload(factory, task_id, payload)
            _transition(factory, task_id, "AWAITING_OWNER", graph_state="PENDING",
                        reason="agent checks complete; real owner decision required")
            return {
                "task_id": task_id, "status": "AWAITING_OWNER", "attempts": attempt,
                "verdict": verdict.status, "tests": tests, "design": design,
                "owner_decision_id": decision_id,
                "agent_decisions_only": True,
            }
        # Automatic task: technical completion only, never owner consent.
        payload["review_last_status"] = "TECHNICALLY_COMPLETE"
        _record_task_memory(factory, task_id, payload, "TECHNICALLY_COMPLETE", verdict, artifact_path, tests)
        _write_payload(factory, task_id, payload)
        _transition(factory, task_id, "TECHNICALLY_COMPLETE", graph_state="COMPLETED",
                    reason="agent checks complete; automatic task, no owner consent implied")
        # F-02: technical dependencies are allowed to open on technical completion.
        factory._unblock_dependents(task_id)
        return {
            "task_id": task_id, "status": "TECHNICALLY_COMPLETE", "attempts": attempt,
            "verdict": verdict.status, "tests": tests, "design": design,
            "owner_consent": False,
        }

    _write_payload(factory, task_id, payload)
    _transition(factory, task_id, "REVIEW_FAILED", reason="; ".join(reasons), clear_lease=True)
    if attempt >= int(task.get("max_attempts") or 3):
        reason = "; ".join(reasons) + " - attempts exhausted"
        _record_task_memory(factory, task_id, payload, "BLOCKED", verdict, artifact_path, tests)
        _transition(factory, task_id, "BLOCKED", graph_state="FAILED", reason=reason, clear_lease=True)
        return {"task_id": task_id, "status": "BLOCKED", "reason": reason, "attempts": attempt,
                "tests": tests, "design": design}

    feedback = render_feedback(verdict, attempt,
                              tester_findings=[str(f) for f in (tests.get("findings") or [])])
    payload["rework_feedback"] = feedback
    _write_payload(factory, task_id, payload)
    _transition(factory, task_id, "RETRYING", graph_state="READY",
                reason="structured rework feedback attached", clear_lease=True)
    return {"task_id": task_id, "status": "RETRYING", "reason": "; ".join(reasons),
            "attempts": attempt, "feedback": feedback, "tests": tests, "design": design}


def finish_legacy_verification(factory: Any, *, task: dict[str, Any],
                               artifact: dict[str, Any], verification: dict[str, Any],
                               clear_lease: dict[str, Any], attempt: int,
                               worker_id: str, correlation_id: str,
                               agent_run_id: str | None) -> dict[str, Any]:
    """Finish the legacy (non-integrated) path without owner self-acceptance.

    The policy comes from the TRUSTED task_type, never from the payload flag.
      * OWNER_TASK -> AWAITING_OWNER with a PENDING owner decision; only
        owner_decide_atomic may produce ACCEPTED.
      * TECHNICAL_TASK / default legacy TASK -> TECHNICALLY_COMPLETE.
    Neither branch writes ACCEPTED/CLOSED or emits task.accepted.
    """
    task_id = task["task_id"]
    payload = _read_payload(factory, task_id)
    owner_required = requires_owner_decision(task, legacy=True)
    result: dict[str, Any] = {
        "task_id": task_id,
        "attempts": attempt,
        "artifact_path": artifact["artifact_path"],
        "sha256": artifact["sha256"],
        "canonical_sha256": artifact.get("canonical_sha256", ""),
        "verification": verification,
        "worker_id": worker_id,
        "agent_id": task.get("agent_id"),
        "agent_run_id": agent_run_id,
        "owner_consent": False,
    }

    if owner_required:
        decision_id = None
        decision_create_hook = _get_hook(factory, "owner_decision_create")
        if decision_create_hook is not None:
            title = str(payload.get("instruction") or payload.get("content") or task_id)[:100]
            created = decision_create_hook(
                question=f"Одобрить результат задачи «{title}»",
                status="PENDING", decision_text=None,
                source_ref=f"factory.db:tasks/{task_id}",
                task_id=task_id, task_title=title,
                executor=human_agent_name(task.get("agent_id"), task.get("agent_role")),
                proposal=(
                    "Техническая проверка пройдена: verifier подтвердил SHA256 артефакта "
                    f"{artifact['sha256']}. Решение владельца требуется для принятия."
                ),
                consequences=(
                    "До решения владельца задача остаётся в статусе «Ожидает решения "
                    "владельца»; техническое завершение не является согласием."
                ),
                artifacts=[str(artifact["artifact_path"])],
            )
            decision_id = created.get("decision_id")
        payload["owner_decision_id"] = decision_id
        payload["review_last_status"] = "AWAITING_OWNER"
        _write_payload(factory, task_id, payload)
        factory.events.append(
            "owner.decision.prepared", task_id=task_id, actor="orchestrator",
            detail={"decision_id": decision_id, "status": "PENDING",
                    "reason": "legacy technical verification complete"},
        )
        _transition(factory, task_id, "AWAITING_OWNER", graph_state="PENDING",
                    reason="technical verification complete; owner decision required",
                    clear_lease=True)
        result["status"] = "AWAITING_OWNER"
        result["owner_decision_id"] = decision_id
    else:
        payload["review_last_status"] = "TECHNICALLY_COMPLETE"
        payload["owner_consent"] = False
        _write_payload(factory, task_id, payload)
        _transition(factory, task_id, "TECHNICALLY_COMPLETE", graph_state="COMPLETED",
                    reason="technical verification complete; no owner consent implied",
                    clear_lease=True)
        factory._unblock_dependents(task_id)
        factory.events.append(
            "task.technically_complete", correlation_id=correlation_id,
            task_id=task_id, actor=worker_id,
            detail={"attempts": attempt, "sha256": artifact["sha256"],
                    "owner_consent": False},
            evidence_ref=str(artifact["artifact_path"]),
        )
        result["status"] = "TECHNICALLY_COMPLETE"

    factory._notify_reporter(task_id, correlation_id, result["status"], result)
    return result


def owner_decide_atomic(factory: Any, task_id: str, decision: str, *,
                        decision_id: str, owner: str = "owner",
                        decision_text: str | None = None,
                        already_decided: bool = False) -> dict[str, Any]:
    """Atomically apply a real owner decision to decision record and task.

    A single SQLite transaction covers both updates. A crash before commit
    leaves both unchanged; after commit both are final. Duplicate requests are
    refused because neither the decision nor the task is in the initial state.
    """
    if decision not in OWNER_DECISIONS:
        raise ValueError(f"unknown owner decision: {decision}")
    expected_decision = "APPROVED" if decision == "APPROVE" else "REJECTED"
    task_status = "ACCEPTED" if decision == "APPROVE" else "BLOCKED"
    graph_state = "COMPLETED" if decision == "APPROVE" else "FAILED"
    db = factory.db
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        task_row = conn.execute(
            "SELECT status,payload,version,correlation_id FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if not task_row:
            conn.rollback()
            raise KeyError(task_id)
        # F-10: read the payload from the same transaction snapshot instead of
        # opening a nested connection while BEGIN IMMEDIATE is held.
        try:
            payload = json.loads(task_row["payload"] or "{}")
        except (ValueError, TypeError):
            payload = {}
        if task_row["status"] != "AWAITING_OWNER":
            conn.rollback()
            return {"task_id": task_id, "status": task_row["status"],
                    "reason": "owner decision is only valid from AWAITING_OWNER"}
        if payload.get("owner_decision_id") != decision_id:
            conn.rollback()
            return {"task_id": task_id, "status": task_row["status"],
                    "reason": "decision_id does not match the task"}
        if payload.get("owner_decision_applied"):
            conn.rollback()
            return {"task_id": task_id, "status": payload["owner_decision"]["decision"],
                    "idempotent": True, "reason": "owner decision already applied"}
        decision_row = conn.execute(
            "SELECT status FROM owner_decisions WHERE decision_id=? AND task_id=?",
            (decision_id, task_id),
        ).fetchone()
        if not decision_row:
            conn.rollback()
            return {"task_id": task_id, "status": task_row["status"],
                    "reason": "linked owner decision record is missing"}
        if not already_decided:
            if decision_row["status"] != "PENDING":
                conn.rollback()
                return {"task_id": task_id, "status": task_row["status"],
                        "reason": f"decision is {decision_row['status']}, not PENDING"}
        payload["owner_decision"] = {
            "decision": decision, "owner": owner, "at": utc_now(),
            "decision_id": decision_id,
        }
        payload["owner_decision_applied"] = True
        if not already_decided:
            decision_update = conn.execute(
                "UPDATE owner_decisions SET status=?, decision_text=? "
                "WHERE decision_id=? AND status='PENDING'",
                (expected_decision, decision_text or f"{decision} by owner", decision_id),
            )
            if decision_update.rowcount != 1:
                conn.rollback()
                return {"task_id": task_id, "status": task_row["status"],
                        "reason": "owner decision was changed concurrently"}
        task_update = conn.execute(
            "UPDATE tasks SET status=?, graph_state=?, payload=?, version=version+1, updated_at=? "
            "WHERE task_id=? AND version=? AND status='AWAITING_OWNER'",
            (task_status, graph_state,
             json.dumps(payload, ensure_ascii=False, sort_keys=True),
             utc_now(), task_id, task_row["version"]),
        )
        if task_update.rowcount != 1:
            conn.rollback()
            return {"task_id": task_id, "status": task_row["status"],
                    "reason": "task version conflict; owner decision not applied"}
        # F-10: decision, task and both journal events share one transaction.
        factory.events.append_with_conn(
            conn, "owner.decision.decided", actor="human-owner", task_id=task_id,
            correlation_id=task_row["correlation_id"],
            detail={"decision_id": decision_id, "status": decision, "atomic": True},
        )
        factory.events.append_with_conn(
            conn, "task.lifecycle.status", task_id=task_id,
            correlation_id=task_row["correlation_id"],
            detail={"status": task_status, "label": label(task_status),
                    "reason": f"owner decision {decision_id} {expected_decision}"},
        )
    if decision == "APPROVE":
        # F-02: dependents may open only after a real APPROVE. REJECT, cancel,
        # block and dead-letter deliberately never reach this call.
        factory._unblock_dependents(task_id)
    if decision == "REJECT":
        # Record only a verified failure fact; no agent result claim is stored.
        history = payload.get("review_history") or []
        artifact_path = Path(
            (history[-1].get("artifact_path") if history else "")
            or Path(factory.db.root) / "artifacts" / task_id / "final.txt"
        )
        _record_task_memory(
            factory, task_id, payload, "REJECTED",
            Verdict(status="REJECTED", valid=True, reason="owner rejected"),
            artifact_path, {"ok": False},
        )
    return {"task_id": task_id, "status": decision, "decision_id": decision_id,
            "owner_decision_applied": True, "atomic": True}


def reconcile_owner_decisions(factory: Any) -> list[dict[str, Any]]:
    """P0-E crash recovery: finish transitions for already-decided tasks."""
    applied: list[dict[str, Any]] = []
    with factory.db.connect() as conn:
        rows = conn.execute(
            "SELECT decision_id,task_id,status FROM owner_decisions "
            "WHERE status IN ('APPROVED','REJECTED') AND task_id IS NOT NULL"
        ).fetchall()
    for row in rows:
        with factory.db.connect() as conn:
            task = conn.execute("SELECT status FROM tasks WHERE task_id=?", (row["task_id"],)).fetchone()
        if not task or task["status"] != "AWAITING_OWNER":
            continue
        payload = _read_payload(factory, row["task_id"])
        if payload.get("owner_decision_id") != row["decision_id"]:
            continue
        decision = "APPROVE" if row["status"] == "APPROVED" else "REJECT"
        result = owner_decide_atomic(
            factory, row["task_id"], decision,
            decision_id=row["decision_id"], owner="recovery", already_decided=True,
        )
        if result.get("owner_decision_applied"):
            applied.append(result)
    return applied


def owner_decide(factory: Any, task_id: str, decision: str, *, owner: str = "owner",
                 decision_id: str | None = None, require_decision: bool = False) -> dict[str, Any]:
    """Explicit owner gate. A real decision record is required when enforced."""
    if decision not in OWNER_DECISIONS:
        raise ValueError(f"unknown owner decision: {decision}")
    payload = _read_payload(factory, task_id)
    with factory.db.connect() as conn:
        row = conn.execute("SELECT status FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if not row:
        raise KeyError(task_id)
    if row["status"] != "AWAITING_OWNER":
        return {"task_id": task_id, "status": row["status"],
                "reason": "owner decision is only valid from AWAITING_OWNER"}
    if payload.get("owner_decision_applied"):
        return {"task_id": task_id, "status": payload["owner_decision"]["decision"],
                "idempotent": True, "reason": "owner decision already applied"}
    expected = "APPROVED" if decision == "APPROVE" else "REJECTED"
    if require_decision:
        linked = payload.get("owner_decision_id")
        if not decision_id or not linked or decision_id != linked:
            return {"task_id": task_id, "status": row["status"],
                    "reason": "no matching pending owner decision for this task"}
        decision_status_hook = _get_hook(factory, "owner_decision_status")
        if decision_status_hook is None:
            return {"task_id": task_id, "status": row["status"],
                    "reason": "owner decision store unavailable"}
        actual = decision_status_hook(decision_id)
        if actual != expected:
            return {"task_id": task_id, "status": row["status"],
                    "reason": f"decision record status is {actual}, expected {expected}"}
    payload["owner_decision"] = {"decision": decision, "owner": owner, "at": utc_now(),
                                 "decision_id": decision_id}
    payload["owner_decision_applied"] = True
    if decision == "APPROVE":
        _transition(factory, task_id, "ACCEPTED", graph_state="COMPLETED",
                    reason=f"owner decision {decision_id or 'explicit'} APPROVED")
    else:
        _transition(factory, task_id, "BLOCKED", graph_state="FAILED",
                    reason=f"owner decision {decision_id or 'explicit'} REJECTED")
    _write_payload(factory, task_id, payload)
    return {"task_id": task_id, "status": decision, "decision_id": decision_id,
            "owner_decision_applied": True}

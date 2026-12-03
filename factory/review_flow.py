"""P0-B: independent review, structured verdict and bounded rework loop.

The developer never accepts its own work. Only this flow may transition a task
to ACCEPTED, and only after a valid reviewer PASS *and* independent tests.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .agent_context import build_delivered_context, MandatoryContextError
from .ids import utc_now
from .review import Verdict, parse_verdict, render_feedback, INVALID, FAIL, PASS
from .role_prompts import build_role_prompt, context_for_role


class ReviewerUnavailable(RuntimeError):
    pass


@dataclass
class AttemptRecord:
    attempt: int
    developer_output: str
    developer_claim: str
    artifact_path: str
    artifact_sha256: str
    verdict: dict[str, Any]
    tests: dict[str, Any]
    outcome: str
    feedback: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt, "developer_output": self.developer_output[:2000],
            "developer_claim": self.developer_claim,
            "artifact_path": self.artifact_path, "artifact_sha256": self.artifact_sha256,
            "verdict": self.verdict, "tests": self.tests, "outcome": self.outcome,
            "feedback": self.feedback,
        }


def default_behavioral_checks(artifact_text: str, criteria: list[str], *,
                              required_tokens: list[str] | None = None,
                              forbidden_tokens: list[str] | None = None) -> dict[str, Any]:
    """Deterministic tester: checks actual artifact content, not a claim."""
    findings: list[str] = []
    low = artifact_text.lower()
    for token in required_tokens or []:
        if token.lower() not in low:
            findings.append(f"missing required token: {token}")
    for token in forbidden_tokens or []:
        if token.lower() in low:
            findings.append(f"forbidden token present: {token}")
    for criterion in criteria or []:
        text = (criterion.get("text") or criterion.get("fact") or criterion.get("title")
                if isinstance(criterion, dict) else str(criterion))
        if not text:
            continue
        marker = f"[{text}]"
        if marker in artifact_text and "FAIL" in artifact_text:
            findings.append(f"criterion self-reported as FAIL: {text}")
    return {"ok": not findings, "findings": findings, "checks": len(required_tokens or []) + len(forbidden_tokens or [])}


class ReviewFlow:
    def __init__(self, factory: Any, *, max_attempts: int = 3, root: Path,
                 developer: Callable[[str, int], str],
                 reviewer: Callable[[str, str, int], str],
                 tester: Callable[[str, list[str]], dict[str, Any]] | None = None,
                 required_tokens: list[str] | None = None,
                 forbidden_tokens: list[str] | None = None):
        self.factory = factory
        self.max_attempts = max_attempts
        self.root = Path(root)
        self.developer = developer
        self.reviewer = reviewer
        self.tester = tester
        self.required_tokens = required_tokens or []
        self.forbidden_tokens = forbidden_tokens or []

    # ---------- persistence ----------

    def _load_payload(self, task_id: str) -> dict[str, Any]:
        with self.factory.db.connect() as conn:
            row = conn.execute("SELECT payload FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            raise KeyError(task_id)
        try:
            return json.loads(row["payload"] or "{}")
        except (ValueError, TypeError):
            return {}

    def _save_payload(self, task_id: str, payload: dict[str, Any]) -> None:
        with self.factory.db.connect() as conn:
            conn.execute(
                "UPDATE tasks SET payload = ?, updated_at = ? WHERE task_id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), utc_now(), task_id),
            )

    # ---------- main loop ----------

    def run(self, *, task_id: str, instruction: str,
            requirements: list[dict[str, Any]] | None = None,
            decisions: list[dict[str, Any]] | None = None,
            acceptance_criteria: list[str] | None = None,
            artifacts: list[dict[str, Any]] | None = None,
            budget_chars: int = 12000) -> dict[str, Any]:
        criteria = list(acceptance_criteria or [])
        payload = self._load_payload(task_id)
        history: list[dict[str, Any]] = list(payload.get("attempt_history") or [])

        attempts: list[AttemptRecord] = []
        feedback = ""
        final_status = "BLOCKED"
        final_reason = "not started"

        for attempt in range(1, self.max_attempts + 1):
            # The developer's instruction grows with structured feedback.
            developer_instruction = instruction + ("\n\n" + feedback if feedback else "")
            try:
                context = build_delivered_context(
                    trace_id=f"{task_id}-attempt-{attempt}",
                    project_id=str(payload.get("project_id") or self.root.name),
                    instruction=instruction,
                    requirements=requirements or [],
                    decisions=decisions or [],
                    acceptance_criteria=criteria,
                    artifacts=artifacts or [],
                    budget_chars=budget_chars,
                    root=self.root,
                )
            except MandatoryContextError as exc:
                final_reason = f"mandatory context blocked: {exc}"
                break

            dev_prompt = build_role_prompt("Developer", developer_instruction, context.rendered)
            dev_output = str(self.developer(dev_prompt, attempt) or "")
            claim = "ACCEPTED" if "ACCEPTED" in dev_output.upper() else (
                "VERDICT" if "VERDICT:" in dev_output.upper() else "DRAFT")
            # A developer claim is recorded but NEVER used for acceptance.
            artifact_dir = self.root / "artifacts" / task_id
            artifact_dir.mkdir(parents=True, exist_ok=True)
            artifact_path = artifact_dir / f"attempt-{attempt}.txt"
            artifact_path.write_text(dev_output, encoding="utf-8")
            sha = hashlib.sha256(artifact_path.read_bytes()).hexdigest()

            review_prompt = build_role_prompt(
                "Reviewer",
                f"Review this artifact for task {task_id}:\n{dev_output}",
                context_for_role("Reviewer", context.rendered),
            )
            try:
                review_text = str(self.reviewer(review_prompt, dev_output, attempt) or "")
            except Exception as exc:  # reviewer unavailable -> never a pass
                final_reason = f"reviewer unavailable: {type(exc).__name__}: {exc}"
                self.factory.events.append(
                    "review.unavailable", task_id=task_id,
                    detail={"attempt": attempt, "reason": final_reason},
                )
                break
            verdict = parse_verdict(review_text)

            tests: dict[str, Any] = {"ok": False, "findings": ["tests not run"], "checks": 0}
            if verdict.is_pass:
                if self.tester is not None:
                    tests = dict(self.tester(dev_output, criteria) or {})
                else:
                    tests = default_behavioral_checks(
                        dev_output, criteria,
                        required_tokens=self.required_tokens,
                        forbidden_tokens=self.forbidden_tokens,
                    )

            if verdict.is_pass and tests.get("ok"):
                outcome = PASS
                final_status = "ACCEPTED"
                final_reason = "reviewer PASS and independent tests PASS"
            elif not verdict.valid:
                outcome = INVALID
                final_reason = "invalid or missing VERDICT"
            elif not verdict.is_pass:
                outcome = FAIL
                final_reason = "reviewer FAIL"
            else:
                outcome = FAIL
                final_reason = "independent tests FAIL after reviewer PASS"

            record = AttemptRecord(
                attempt=attempt, developer_output=dev_output, developer_claim=claim,
                artifact_path=str(artifact_path), artifact_sha256=sha,
                verdict=verdict.to_dict(), tests=tests, outcome=outcome, feedback=feedback,
            )
            attempts.append(record)
            history.append(record.to_dict())
            payload["attempt_history"] = history
            payload["review_final_status"] = final_status
            payload["review_final_reason"] = final_reason
            self._save_payload(task_id, payload)
            self.factory.events.append(
                "review.attempt", task_id=task_id,
                detail={"attempt": attempt, "outcome": outcome,
                        "verdict": verdict.status, "tests_ok": bool(tests.get("ok"))},
            )

            if outcome == PASS:
                break

            if attempt >= self.max_attempts:
                final_status = "BLOCKED"
                final_reason += " - attempts exhausted"
                break

            feedback = render_feedback(
                verdict, attempt,
                tester_findings=[str(f) for f in (tests.get("findings") or [])],
            )
            if not verdict.valid:
                feedback += "\nYour previous VERDICT was invalid; supply a structured one if you review."

        self.factory._transition(
            task_id, final_status,
            graph_state="COMPLETED" if final_status == "ACCEPTED" else "FAILED",
            actor="review-flow",
            detail={"reason": final_reason, "attempts": len(attempts)},
        )
        return {
            "task_id": task_id,
            "status": final_status,
            "reason": final_reason,
            "attempts": [a.to_dict() for a in attempts],
            "developer_claims": [a.developer_claim for a in attempts],
        }

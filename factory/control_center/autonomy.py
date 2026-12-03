"""Autonomous development cycle through the factory's own Orchestrator and Agent Runtime."""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..agent_runtime import FreeCloudAdapter, OllamaAdapter
from ..ids import new_id
from ..lifecycle_status import TECHNICAL_TASK_TYPE
from ..review import parse_verdict

ALLOWED_PREFIXES = ("factory/", "tests/")
WORKER = "autonomy-worker"
FREE_MODEL_BY_ROLE = {
    "director": "opencode/deepseek-v4.1-flash-free",
    "architect": "opencode/mimo-v2.6-flash-free",
    "developer": "opencode/hy4-flash-free",
    "auditor": "opencode/longcat-2.5-free",
    "tester": "ollama/qwen3:4b",
}


def _cost_summary(records: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Honest cost accounting: unknown cost is never silently zero (F06)."""
    confirmed = 0.0
    unknown = 0
    for rec in records.values():
        for run in rec.get("runs") or []:
            try:
                usage = json.loads(run.get("usage_json") or "{}")
            except (ValueError, TypeError):
                unknown += 1
                continue
            if not isinstance(usage, dict):
                unknown += 1
                continue
            cost = usage.get("cost_usd")
            if (usage.get("cost_confirmed") is not True
                    or isinstance(cost, bool)
                    or not isinstance(cost, (int, float))):
                unknown += 1
                continue
            value = float(cost)
            if not math.isfinite(value) or value < 0:
                unknown += 1
                continue
            confirmed += value
    complete = unknown == 0
    return {
        "cost_usd": confirmed if complete else None,
        "confirmed_cost_usd": confirmed,
        "cost_complete": complete,
        "unknown_cost_count": unknown,
    }


class PipelineAdapter:
    """Replaces task instruction with a prepared prompt, then delegates to a real model adapter."""

    def __init__(self, inner, instruction: str):
        self.inner = inner
        self.instruction = instruction

    def build_input(self, **kwargs):
        return self.inner.build_input(**kwargs)

    def execute(self, task_input):
        return self.inner.execute(replace(task_input, instruction=self.instruction))

    def accept_result(self, output, task):
        return self.inner.accept_result(output, task)


class AutonomyEngine:
    def __init__(self, service, *, app_root: str | Path, workspace: str | Path):
        self.service = service
        self.factory = service.factory
        self.app_root = Path(app_root).resolve()
        self.workspace = Path(workspace).resolve()
        self.artifact_dir = service.root / "artifacts" / "autonomy"
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.records: dict[str, dict[str, Any]] = {}
        self.files_read: list[str] = []
        self.applied_diff: str | None = None
        self.test_output: str | None = None
        self.test_returncode: int | None = None
        self.test_ok: bool = False

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "LC_ALL": "C"}
        return subprocess.run(
            ["git", *args], cwd=self.workspace, env=env, shell=False,
            check=False, capture_output=True, text=True, timeout=60,
        )

    def prepare_workspace(self, target_file: str) -> str:
        if not self.workspace.exists():
            shutil.copytree(self.app_root, self.workspace,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"))
        if not (self.workspace / ".git").exists():
            self._git("init", "-q")
            self._git("add", ".")
            self._git("-c", "user.name=AISI FACTORY", "-c", "user.email=factory@local",
                      "commit", "-q", "-m", "baseline isolated autonomy workspace")
        path = self.workspace / target_file
        if not path.is_file() or not path.resolve().is_relative_to(self.workspace):
            raise PermissionError("target file is outside the isolated workspace")
        if not target_file.startswith(ALLOWED_PREFIXES):
            raise PermissionError("target file is not in the allowlist")
        self.files_read.append(target_file)
        return path.read_text(encoding="utf-8")

    def _model_id(self, role: str) -> str:
        policy = {e["role"]: e for e in self.service.model_policy()}
        entry = policy.get(role)
        if not entry or not entry["active_local_model"]:
            raise RuntimeError(f"no active model for role {role}")
        return entry["active_local_model"]

    def _adapter(self, role: str, model_id: str, prompt: str) -> PipelineAdapter:
        if model_id.startswith("ollama/"):
            inner = OllamaAdapter(
                self.factory, model=model_id, timeout_seconds=600,
            )
        elif model_id.startswith("opencode/"):
            allowed = {m["model_id"] for m in self.service.store.list_models()
                       if m["provider"] == "opencode" and "-free" in m["model_id"]}
            inner = FreeCloudAdapter(
                self.factory, model=model_id, allowed_models=allowed, timeout_seconds=300,
            )
        else:
            raise RuntimeError(f"unsupported provider for {model_id}")
        return PipelineAdapter(inner, prompt)

    def _create(self, task_id: str, instruction: str, role: str, agent_id: str,
                depends_on: list[str]) -> dict[str, Any]:
        spec = self.service.registry.get(agent_id)
        agent_role = spec.roles[0] if spec.roles else role
        return self.factory.create_task(
            task_id=task_id,
            task_type=TECHNICAL_TASK_TYPE,
            payload={"instruction": instruction, "content": instruction,
                     "autonomy_role": role, "source": "autonomy-engine"},
            priority="P1", depends_on=depends_on,
            agent_id=agent_id, agent_role=agent_role,
        )

    def _run_task(self, task_id: str, adapter: PipelineAdapter) -> dict[str, Any]:
        claimed = self.factory.claim_task(task_id, WORKER, lease_seconds=120)
        if not claimed:
            raise RuntimeError(f"cannot claim {task_id}")
        result = self.factory.process_claimed(claimed, WORKER, adapter=adapter)
        detail = self.service.task_detail(task_id)
        self.records[task_id] = {
            "task": detail["task"], "runs": detail["runs"],
            "events": [e["event_type"] for e in detail["events"]],
            "artifacts": [a["path"] for a in detail["artifacts"]],
            "result": result,
        }
        return result

    @staticmethod
    def _extract_diff(text: str) -> str:
        blocks = re.findall(r"```(?:diff|patch)?\n(.*?)```", text, flags=re.DOTALL)
        candidates = blocks or [text]
        for block in candidates:
            if "diff --git" in block:
                return block.strip()
        raise ValueError("model did not return a unified diff")

    def _apply_diff(self, diff: str) -> None:
        for line in diff.splitlines():
            if line.startswith("+++ b/") or line.startswith("--- a/"):
                rel = line[6:] if line.startswith("+++ b/") else line[6:]
                if rel and not rel.startswith(ALLOWED_PREFIXES):
                    raise PermissionError(f"diff touches forbidden path: {rel}")
        patch = self.artifact_dir / "autonomy.patch"
        patch.write_text(diff + "\n", encoding="utf-8")
        check = self._git("apply", "--check", str(patch))
        if check.returncode != 0:
            raise RuntimeError(f"patch check failed: {check.stderr[-400:]}")
        applied = self._git("apply", str(patch))
        if applied.returncode != 0:
            raise RuntimeError(f"patch apply failed: {applied.stderr[-400:]}")
        self.applied_diff = diff
        self._git("add", ".")
        self._git("-c", "user.name=AISI FACTORY", "-c", "user.email=factory@local",
                  "commit", "-q", "-m", "autonomous agent change")

    def _run_tests(self) -> str:
        from ..test_runner import run_allowed, CommandNotAllowed
        self.test_output = ""
        self.test_returncode = None
        self.test_ok = False
        try:
            result = run_allowed("python_unittest", self.workspace, timeout=90)
            output = Path(result["log_path"]).read_text(encoding="utf-8")
            returncode = result["returncode"]
        except (OSError, CommandNotAllowed) as exc:
            output = "Isolated tests could not start: " + type(exc).__name__
            returncode = -125
        self.test_output = output
        self.test_returncode = returncode
        # F06 review: exit 0 alone is not proof. Zero discovered tests or all
        # skipped tests must never set test_ok=True.
        count_match = re.search(r"^Ran (\d+) tests?", output, re.MULTILINE)
        test_count = int(count_match.group(1)) if count_match else 0
        skipped_match = re.search(r"skipped=(\d+)", output)
        skipped = int(skipped_match.group(1)) if skipped_match else 0
        self.test_ok = (
            returncode == 0 and test_count > 0 and skipped < test_count
            and "OK" in output and "FAILED" not in output and "ERROR" not in output
        )
        artifact = self.artifact_dir / "autonomy_tests.txt"
        artifact.write_text(output, encoding="utf-8")
        return output

    def _finish_tasks_as_blocked(self, task_ids: list[str], reason: str) -> None:
        """Mark quality-gate failures terminal without touching owner-gate code."""
        for task_id in task_ids:
            current = self.factory.get_task(task_id)
            if current["status"] in {"PENDING", "READY", "RETRYING", "DISPATCHED", "VERIFYING", "TECHNICALLY_COMPLETE"}:
                self.factory._transition(
                    task_id, "BLOCKED", graph_state="FAILED",
                    detail={"reason": reason, "source": "autonomy-quality-gate"},
                )
            # F06 review: report snapshots must reflect the real DB state after
            # the gate. Runs/results/event history are not rewritten.
            record = self.records.get(task_id)
            if record is not None:
                record["task"] = self.factory.get_task(task_id)
                record["events"] = [e["event_type"] for e in
                                    self.factory.events.for_task(task_id)]

    def run(self, owner_instruction: str, target_file: str = "factory/ids.py") -> dict[str, Any]:
        source = self.prepare_workspace(target_file)
        run_prefix = new_id("AUTO")
        dir_id = f"{run_prefix}-DIR"
        arch_id = f"{run_prefix}-ARCH"
        dev_id = f"{run_prefix}-DEV"
        rev_id = f"{run_prefix}-REV"
        test_id = f"{run_prefix}-TEST"
        roles = [
            (dir_id, "director", "director-agent", [], FREE_MODEL_BY_ROLE["director"]),
            (arch_id, "architect", "architect-agent", [dir_id], FREE_MODEL_BY_ROLE["architect"]),
            (dev_id, "developer", "developer-agent", [arch_id], FREE_MODEL_BY_ROLE["developer"]),
            (rev_id, "auditor", "reviewer-agent", [dev_id], FREE_MODEL_BY_ROLE["auditor"]),
            (test_id, "tester", "tester-agent", [rev_id], FREE_MODEL_BY_ROLE["tester"]),
        ]
        for task_id, role, agent_id, deps, _ in roles:
            self._create(task_id, owner_instruction, role, agent_id, deps)

        prompts = {
            dir_id: (
                f"OWNER INSTRUCTION: {owner_instruction}\n"
                "You are the factory director. Produce a concrete Russian plan with 4 steps: "
                "research source, implement change, review diff, run tests. Name the target file."
            ),
            arch_id: (
                f"OWNER INSTRUCTION: {owner_instruction}\n"
                f"TARGET FILE: {target_file}\nACTUAL SOURCE:\n{source[:6000]}\n"
                "You are the architect. Analyze this exact source. State what should change and why. "
                "Do not edit files."
            ),
            dev_id: (
                f"OWNER INSTRUCTION: {owner_instruction}\n"
                f"TARGET FILE: {target_file}\nACTUAL SOURCE:\n{source[:6000]}\n"
                "You are the developer. Return ONLY a unified git diff that implements the OWNER "
                "INSTRUCTION above in the TARGET FILE. Do not invent a different task. Do not modify "
                "any other file. Wrap the diff in ```diff fences."
            ),
            rev_id: None,
            test_id: "Run the real tests in the isolated workspace and report the result.",
        }

        for task_id, role, _, _, model_id in roles:
            if task_id == rev_id:
                diff = self._extract_diff(
                    self.records[dev_id]["artifacts"] and
                    Path(self.records[dev_id]["artifacts"][-1]).read_text(encoding="utf-8")
                    or ""
                )
                self._apply_diff(diff)
                after = (self.workspace / target_file).read_text(encoding="utf-8")
                prompts[task_id] = (
                    "You are the independent reviewer. Review this actual diff:\n" + diff +
                    "\nResulting file:" + after[:4000] +
                    "\nReply with the factory review contract:"
                    "\nVERDICT: PASS or FAIL"
                    "\nVIOLATED REQUIREMENTS: <ids or none>"
                    "\nREASON: <short justification>"
                    "\nEVIDENCE: <sha256/file/test references, not phrases>"
                    "\nREQUIRED FIXES: <specific actions>"
                    "\nSOURCE REFS: <approved source_ref or version>"
                    "\nCHANGES_REQUIRED is not a valid factory verdict; use FAIL with REQUIRED FIXES."
                )
            adapter = self._adapter(role, model_id, prompts[task_id] or owner_instruction)
            self._run_task(task_id, adapter)

        output = self._run_tests()
        changed = self._git("diff", "HEAD~1", "HEAD", "--", target_file)

        # F-06: a structured review verdict and the real test exit code decide
        # the final status. CHANGES_REQUIRED/FAIL/INVALID or a failed test never
        # become COMPLETED. parse_verdict is the existing factory contract.
        reviewer_artifacts = self.records.get(rev_id, {}).get("artifacts") or []
        reviewer_text = ""
        if reviewer_artifacts:
            try:
                reviewer_text = Path(reviewer_artifacts[-1]).read_text(encoding="utf-8", errors="replace")
            except OSError:
                reviewer_text = ""
        verdict = parse_verdict(reviewer_text)
        quality_ok = bool(verdict.is_pass and self.test_ok)
        gate = {
            "ok": quality_ok,
            "verdict": verdict.to_dict(),
            "tests_ok": self.test_ok,
            "test_returncode": self.test_returncode,
            "reason": ("review and tests passed" if quality_ok else
                       "; ".join(filter(None, [
                           f"review verdict {verdict.status}"
                           + ("" if verdict.valid else " (INVALID)"),
                           f"test exit {self.test_returncode}" if not self.test_ok else "",
                       ]))),
        }
        if not quality_ok:
            self._finish_tasks_as_blocked([rev_id, test_id], gate["reason"])
        report = {
            "status": "COMPLETED" if quality_ok else "BLOCKED",
            "quality_gate": gate,
            "owner_instruction": owner_instruction,
            "workspace": str(self.workspace),
            "target_file": target_file,
            "files_read": self.files_read,
            "models": {task_id: model_id for task_id, _, _, _, model_id in roles},
            "tasks": self.records,
            "diff": self.applied_diff,
            "git_diff": changed.stdout[:12000],
            "tests": output[-4000:],
            **_cost_summary(self.records),
        }
        artifact = self.artifact_dir / "autonomy_report.json"
        artifact.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        report["report_artifact"] = str(artifact)
        return report

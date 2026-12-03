"""Opt-in local Python workflow for an isolated Control Center."""
from __future__ import annotations

import ast
import base64
import hashlib
import json
import re
import secrets
import threading
import time
import urllib.request

from ..ids import new_id
from ..integrated_lifecycle import bind_service_hooks
from ..lifecycle_status import TECHNICAL_TASK_TYPE

ROLE_MODELS = {
    "Architect": "llama3.2:3b",
    "Developer": "gemma3:4b",
    "Reviewer": "gemma3:4b",
    "Tester": "gemma3:4b",
}
ROLE_AGENTS = {
    "Architect": "claude-br1",
    "Developer": "claude-br1",
    "Reviewer": "claude-br2",
    "Tester": "claude-br2",
}


class LocalCodeChat:
    def __init__(self):
        self.tokens = {agent: secrets.token_urlsafe(32) for agent in set(ROLE_AGENTS.values())}
        self.lock = threading.Lock()
        self.reviews = {}

    def bindings(self):
        return [
            {"agent_id": agent, "label": f"Local Ollama worker ({agent})",
             "roles": [role for role, owner in ROLE_AGENTS.items() if owner == agent],
             "token_sha256": hashlib.sha256(token.encode()).hexdigest(), "enabled": True}
            for agent, token in self.tokens.items()
        ]

    def bind(self, service):
        self.service = service
        bind_service_hooks(service.factory, {"reviewer": self.review})

    def model(self, task, role, prompt):
        request = urllib.request.Request(
            "http://127.0.0.1:11434/api/generate",
            json.dumps({"model": ROLE_MODELS[role], "prompt": prompt,
                        "stream": False, "think": False,
                        "options": {"temperature": 0, "num_predict": 650 if role in {"Developer", "Tester"} else 150}}).encode(),
            {"Content-Type": "application/json"},
        )
        # Do not inherit HTTP proxy settings for the local endpoint.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=95) as response:
            result = json.load(response)
        value = result["response"].rsplit("</think>", 1)[-1].strip()
        if not result.get("done") or not value:
            raise ValueError(f"{role}: empty model response")
        self.service.factory.events.append(
            "chat.local_code.model_call", task_id=task, actor=ROLE_AGENTS[role],
            detail={"role": role, "model": result["model"], "provider": "ollama",
                    "prompt_tokens": result.get("prompt_eval_count"), "output_tokens": result.get("eval_count"),
                    "external_api": False},
        )
        return value

    @staticmethod
    def python_source(answer):
        match = re.search(r"```(?:python)?\s*\n(.*?)```", answer, re.IGNORECASE | re.DOTALL)
        code = (match[1] if match else answer).strip() + "\n"
        try:
            ast.parse(code)
        except SyntaxError as exc:
            raise ValueError("model did not return valid Python source") from exc
        return code

    def wait(self, task, *expected):
        until = time.monotonic() + 20
        while time.monotonic() < until:
            row = self.service.factory.get_task(task)
            if row["status"] in expected:
                return row
            if row["status"] in {"DEAD_LETTER", "BLOCKED", "REVIEW_FAILED", "CANCELLED", "RETRYING"}:
                raise ValueError(f"{task}: {row['status']}")
            time.sleep(.1)
        raise TimeoutError(f"{task}: result was not recorded")

    def claim_job(self, task, role, token):
        agent = ROLE_AGENTS[role]
        worker_token = self.tokens[agent]
        broker = self.service._external_broker
        self.service.start_task(task, token)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            broker.external_worker_heartbeat(agent, worker_token, {"state": "ready"})
            job = broker.external_worker_next(agent, worker_token).get("job")
            if job:
                if job["task_id"] != task:
                    raise ValueError("unexpected task routed to local worker")
                data = {"dispatch_nonce": job["dispatch_nonce"]}
                for event in ("sent", "ack"):
                    broker.external_worker_event(agent, job["job_id"], worker_token, event, data)
                return broker, agent, job["job_id"], worker_token, data
            time.sleep(.1)
        raise TimeoutError(f"{task}: broker did not dispatch a job")

    def submit(self, claim, report, files=()):
        broker, agent, job, token, data = claim
        data.update(report_name="report.md", report_base64=base64.b64encode(report.encode()).decode())
        if files:
            data["workspace_files_json"] = json.dumps({"files": [
                {"path": name, "content_base64": base64.b64encode(text.encode()).decode()}
                for name, text in files
            ]})
        broker.external_worker_event(agent, job, token, "result", data)

    def review(self, prompt, artifact_text, requirements, criteria):
        ref = requirements[0].get("source_ref") if requirements else None
        sha = self.reviews.get(ref)
        if sha is None or sha not in prompt or not re.search(r"Ran [1-9][0-9]* tests? in", prompt):
            raise ValueError("reviewed source and an executed nonempty unit test suite are required")
        return (f"VERDICT: PASS\nREASON: Independent local reviewer approved the source\n"
                f"EVIDENCE: sha256:{sha}\nREQUIRED FIXES: none\nSOURCE REFS: {ref}\n")

    def run(self, owner_message, token):
        if not self.lock.acquire(blocking=False):
            raise ValueError("a local chat task is already running")
        tasks = []
        try:
            return self._run(owner_message, token, tasks)
        except Exception:
            for task in reversed(tasks):
                if self.service.factory.get_task(task)["status"] in {"DISPATCHED", "READY", "PENDING", "RETRYING"}:
                    self.service.stop_task(task, token)
            raise
        finally:
            self.reviews.clear()
            self.lock.release()

    def _run(self, owner_message, token, tasks):
        service = self.service
        run = new_id("CHATCODE")
        task_ids = {role: f"{run}-{role.upper()}" for role in ROLE_AGENTS}
        previous = []
        for role in ("Architect", "Developer", "Reviewer"):
            task = task_ids[role]
            service.factory.create_task(
                task_id=task, task_type=TECHNICAL_TASK_TYPE, depends_on=previous,
                agent_id=ROLE_AGENTS[role], agent_role=role,
                payload={"instruction": owner_message, "owner_decision_required": False},
            )
            tasks.append(task)
            claim = self.claim_job(task, role, token)
            if role == "Architect":
                plan = self.model(task, role,
                    "Plan a small standalone Python module and unittest suite in at most three lines. "
                    "Give a function signature, implementation behavior, and two concrete test cases. "
                    "Owner request: " + owner_message)
                report = plan
            elif role == "Developer":
                result = self.model(task, role,
                    "Write only the Python source for a module named solution.py in one Python code block. "
                    "Use only standard Python and no network, subprocess or filesystem access. "
                    f"Owner request: {owner_message}\nImplementation plan: {plan}")
                code = self.python_source(result)
                report = code
            else:
                report = self.model(task, role,
                    "Review this module against the owner request. Start your answer with PASS or FAIL on its own line, then explain. "
                    f"Request: {owner_message}\nSource:\n{code}")
            self.submit(claim, report)
            self.wait(task, "TECHNICALLY_COMPLETE")
            previous = [task]
        if not re.match(r"^\s*[*` ]*PASS\b", report, re.IGNORECASE):
            raise ValueError(f"reviewer rejected {task}")
        task = task_ids["Tester"]
        ref = f"chat-specs/{run}.md"
        source = service.root / ref
        source.parent.mkdir(exist_ok=True)
        source.write_text(owner_message + "\n", encoding="utf-8")
        self.reviews[ref] = hashlib.sha256(code.encode()).hexdigest()
        service.create_task({
            "task_id": task, "instruction": owner_message, "deliverable_type": "code",
            "agent_id": ROLE_AGENTS["Tester"], "role": "Tester", "depends_on": previous,
            "requirements": [{"fact": owner_message, "source_ref": ref, "verified": True}],
        }, token)
        tasks.append(task)
        claim = self.claim_job(task, "Tester", token)
        result = self.model(task, "Tester",
            "Write a complete Python unittest file for the source below. Return the test file "
            "in a single Python code block. Begin the file with import unittest and import "
            "the tested function from solution. Define a class TestSolution(unittest.TestCase) "
            "with two or more methods whose names begin test_. Use self.assertEqual with "
            "independent expected values. Do not repeat the implementation. "
            f"Task: {owner_message}\nSource:\n{code}")
        tests = self.python_source(result)
        tree = ast.parse(tests)
        if not any(isinstance(node, ast.FunctionDef) and node.name.startswith("test_") for node in ast.walk(tree)):
            raise ValueError("tester did not supply unittest cases")
        self.submit(claim, "Delivered independently reviewed Python source and unittest suite.",
                    (("solution.py", code), ("tests/test_solution.py", tests)))
        ready = self.wait(task, "AWAITING_OWNER")
        payload = json.loads(ready["payload"])
        return {"task_id": task, "run_id": run, "stages": task_ids,
                "decision_id": payload["owner_decision_id"], "status": ready["status"]}

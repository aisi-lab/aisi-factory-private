#!/usr/bin/env python3
"""Local deterministic test worker implementing the Agent Runtime contract.

Reads one AgentTaskInput JSON from stdin, writes one AgentTaskOutput JSON to stdout.
No network, no shell, no arbitrary command execution.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

CALCULATOR = '''"""Simple calculator library."""


def add(a, b):
    return a + b


def subtract(a, b):
    return a - b


def multiply(a, b):
    return a * b


def divide(a, b):
    if b == 0:
        raise ValueError("division by zero")
    return a / b
'''

TESTS = '''"""Tests for the simple calculator library."""

import unittest

from calculator import add, subtract, multiply, divide


class TestCalculator(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)

    def test_subtract(self):
        self.assertEqual(subtract(5, 3), 2)

    def test_multiply(self):
        self.assertEqual(multiply(4, 3), 12)

    def test_divide(self):
        self.assertEqual(divide(10, 2), 5)

    def test_divide_by_zero(self):
        with self.assertRaises(ValueError):
            divide(1, 0)


if __name__ == "__main__":
    unittest.main()
'''

DESIGN = '''# Calculator Library Design

Scope: local deterministic test artifact for AISI FACTORY M4 integration.

Functions: add, subtract, multiply, divide. Division by zero raises ValueError.
Automatic tests use unittest. No external dependencies.
'''

TEST_REPORT = '''# Test Report

Static contract check: calculator library and unittest suite are present.
This artifact is produced by a deterministic local test process, not by a real LLM.
'''

REVIEW_REPORT = '''# Review Report

Reviewed previous artifacts by path and SHA-256. All referenced files exist.
This review is a deterministic local imitation, not a real AI reviewer.
'''

FINAL_REPORT = '''# Final Result

The deterministic local imitation pipeline completed Architect → Developer → Tester → Reviewer.
No real LLM was called.
'''


def write_artifact(artifact_dir: Path, name: str, content: str) -> dict:
    path = artifact_dir / name
    path.write_text(content, encoding="utf-8")
    return {
        "path": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def main() -> None:
    try:
        task = json.loads(sys.stdin.read())
    except json.JSONDecodeError as exc:
        print(json.dumps({"error": f"invalid input: {exc}"}))
        sys.exit(2)

    required = ("task_id", "correlation_id", "agent_id", "role", "lease_token", "artifact_dir")
    if any(key not in task for key in required):
        print(json.dumps({"error": "missing contract fields"}))
        sys.exit(2)

    artifact_dir = Path(task["artifact_dir"])
    artifact_dir.mkdir(parents=True, exist_ok=True)
    role = task["role"]
    artifacts = []

    if role == "Architect":
        artifacts.append(write_artifact(artifact_dir, "design.md", DESIGN))
    elif role == "Developer":
        artifacts.append(write_artifact(artifact_dir, "calculator.py", CALCULATOR))
        artifacts.append(write_artifact(artifact_dir, "test_calculator.py", TESTS))
    elif role == "Tester":
        for previous in task.get("previous_artifacts", []):
            if not Path(previous["path"]).is_file():
                print(json.dumps({"error": "missing previous artifact"}))
                sys.exit(3)
        artifacts.append(write_artifact(artifact_dir, "test_report.md", TEST_REPORT))
    elif role == "Reviewer":
        for previous in task.get("previous_artifacts", []):
            path = Path(previous["path"])
            if not path.is_file():
                print(json.dumps({"error": "missing previous artifact"}))
                sys.exit(3)
            expected = previous.get("sha256")
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if expected and expected != actual:
                print(json.dumps({"error": "previous artifact SHA mismatch"}))
                sys.exit(4)
        artifacts.append(write_artifact(artifact_dir, "review_report.md", REVIEW_REPORT))
    elif role == "Result":
        for previous in task.get("previous_artifacts", []):
            if not Path(previous["path"]).is_file():
                print(json.dumps({"error": "missing previous artifact"}))
                sys.exit(3)
        artifacts.append(write_artifact(artifact_dir, "final_report.md", FINAL_REPORT))
    else:
        print(json.dumps({"error": f"unknown role: {role}"}))
        sys.exit(5)

    output = {
        "task_id": task["task_id"],
        "correlation_id": task["correlation_id"],
        "agent_id": task["agent_id"],
        "role": role,
        "lease_token": task["lease_token"],
        "status": "SUCCESS",
        "artifacts": artifacts,
        "usage": {
            "model": "local-test",
            "cost_usd": 0.0,
            "cost_confirmed": True,
            "tokens": 0,
            "note": "deterministic local imitation; no real LLM call",
        },
        "error": None,
        "run_id": "run-" + task["task_id"],
    }
    print(json.dumps(output, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()

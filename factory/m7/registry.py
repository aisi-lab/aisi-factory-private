"""Project Registry: allowed roots, Git facts, source/test dirs and deny rules."""

from __future__ import annotations

import fnmatch
import json
import subprocess
from pathlib import Path
from typing import Any

from ..ids import utc_now

DEFAULT_DENY = [
    ".git/**", ".opencode/**", "__pycache__/**", "*.pyc", "*.pyo",
    ".env", "*.env", ".env.*", "*.pem", "*.key", "*secret*", "*token*",
    "*.db", "*.db-wal", "*.db-shm", "*.sqlite", "*.sqlite3",
    "demo_runtime/**", "artifacts/**", "node_modules/**", ".venv/**", "venv/**",
    ".mypy_cache/**", ".pytest_cache/**", "*.log",
]


class PathViolation(PermissionError):
    pass


def safe_resolve(path: str | Path, root: str | Path, *, must_exist: bool = True) -> Path:
    """Resolve symlinks and require the final path to stay inside the allowed root."""
    base = Path(root).resolve(strict=True)
    candidate = Path(path)
    if must_exist:
        resolved = candidate.resolve(strict=True)
    else:
        resolved = (candidate if candidate.is_absolute() else base / candidate).resolve()
    if not resolved.is_relative_to(base):
        raise PathViolation(f"path escapes allowed root: {path}")
    return resolved


def is_denied(relative_path: str, patterns: list[str]) -> bool:
    normalized = relative_path.replace("\\", "/")
    parts = normalized.split("/")
    for pattern in patterns:
        p = pattern.replace("\\", "/")
        if fnmatch.fnmatch(normalized, p):
            return True
        if p.endswith("/**") and (normalized.startswith(p[:-3] + "/") or parts[0] == p[:-3]):
            return True
        if fnmatch.fnmatch(parts[-1], p):
            return True
    return False


def git_facts(root: str | Path) -> dict[str, str | None]:
    """Read-only Git metadata. Missing commit is reported as None, never invented."""
    base = Path(root).resolve(strict=True)
    facts: dict[str, str | None] = {"branch": None, "commit_sha": None}
    env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(Path.home()), "LC_ALL": "C"}
    for key, args in (
        ("branch", ["git", "rev-parse", "--abbrev-ref", "HEAD"]),
        ("commit_sha", ["git", "rev-parse", "HEAD"]),
    ):
        try:
            done = subprocess.run(
                args, cwd=base, env=env, shell=False, check=False,
                capture_output=True, text=True, timeout=8,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if done.returncode == 0:
            value = done.stdout.strip().splitlines()
            facts[key] = value[0] if value else None
    return facts


class ProjectRegistry:
    def __init__(self, store):
        self.store = store

    def register(
        self,
        project_id: str,
        root: str | Path,
        *,
        source_dirs: list[str] | None = None,
        test_dirs: list[str] | None = None,
        deny_patterns: list[str] | None = None,
    ) -> dict[str, Any]:
        base = safe_resolve(root, root)
        sources = source_dirs or ["."]
        tests = test_dirs or ["tests"]
        for directory in sources + tests:
            safe_resolve(base / directory, base)
        deny = list(dict.fromkeys((deny_patterns or []) + DEFAULT_DENY))
        facts = git_facts(base)
        now = utc_now()
        row = {
            "project_id": project_id,
            "root_path": str(base),
            "branch": facts.get("branch"),
            "commit_sha": facts.get("commit_sha"),
            "source_dirs": json.dumps(sources),
            "test_dirs": json.dumps(tests),
            "deny_patterns": json.dumps(deny),
            "created_at": now,
            "updated_at": now,
        }
        with self.store.connect() as conn:
            conn.execute(
                """
                INSERT INTO projects (project_id, root_path, branch, commit_sha, source_dirs,
                                      test_dirs, deny_patterns, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(project_id) DO UPDATE SET
                    root_path = excluded.root_path,
                    branch = excluded.branch,
                    commit_sha = excluded.commit_sha,
                    source_dirs = excluded.source_dirs,
                    test_dirs = excluded.test_dirs,
                    deny_patterns = excluded.deny_patterns,
                    updated_at = excluded.updated_at
                """,
                (row["project_id"], row["root_path"], row["branch"], row["commit_sha"],
                 row["source_dirs"], row["test_dirs"], row["deny_patterns"],
                 row["created_at"], row["updated_at"]),
            )
        return self.get(project_id)

    def get(self, project_id: str) -> dict[str, Any]:
        with self.store.connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
        if not row:
            raise KeyError(project_id)
        result = dict(row)
        for key in ("source_dirs", "test_dirs", "deny_patterns"):
            result[key] = json.loads(result[key])
        return result

    def list(self) -> list[dict[str, Any]]:
        with self.store.connect() as conn:
            rows = conn.execute("SELECT project_id, root_path, branch, commit_sha FROM projects ORDER BY project_id").fetchall()
        return [dict(r) for r in rows]

"""Read-only discovery of OpenCode agent configs and local project metadata.

Nothing in this module writes to discovered repositories, changes Git state,
reads remote URLs (which may contain credentials), or grants runtime access.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

_PRUNE = {
    "Library", ".Trash", "node_modules", ".npm", ".cargo", ".rustup", ".pyenv",
    ".nvm", "Pictures", "Music", "Movies", "Applications", ".cache", "venv", ".venv",
}

_GIT_ENV = {
    "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
    "HOME": str(Path.home()),
    "LC_ALL": "C",
}


def classify_project_path(path: str | Path) -> str:
    """Classify a local path as REAL, DEMO or TEST by path semantics only."""
    p = str(Path(path).resolve())
    if "/demo_runtime" in p or p.rstrip("/").endswith("_demo"):
        return "DEMO"
    if any(token in p for token in ("m1_sandbox", "/tests", "/.tmp/", "/.gemini/history/")):
        return "TEST"
    return "REAL"


def parse_agent_configs(agents_dir: str | Path) -> list[dict[str, Any]]:
    """Parse frontmatter of OpenCode agent .md files without modifying them."""
    directory = Path(agents_dir)
    if not directory.is_dir():
        return []
    result: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.md")):
        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        frontmatter: dict[str, str] = {}
        in_frontmatter = False
        for line in lines:
            if line.strip() == "---":
                if in_frontmatter:
                    break
                in_frontmatter = True
                continue
            if in_frontmatter and ":" in line and not line.startswith((" ", "\t", "-")):
                key, value = line.split(":", 1)
                frontmatter[key.strip()] = value.strip()
        description = frontmatter.get("description", "")
        role_title = description.split("—", 1)[0].strip() or path.stem
        result.append({
            "agent_id": path.stem,
            "role_title": role_title,
            "description": description,
            "model": frontmatter.get("model"),
            "mode": frontmatter.get("mode"),
            "source": "opencode config",
            "config_path": str(path.resolve()),
        })
    return result


def _git_metadata(path: Path) -> tuple[str | None, str | None]:
    """Read branch and short HEAD only. No network, no file content, no writes."""
    branch = None
    head = None
    for args, target in (
        (["git", "symbolic-ref", "--short", "HEAD"], "branch"),
        (["git", "rev-parse", "--short", "HEAD"], "head"),
    ):
        try:
            completed = subprocess.run(
                args, cwd=path, env=_GIT_ENV, shell=False, check=False,
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if completed.returncode == 0:
            value = completed.stdout.strip().splitlines()[0] if completed.stdout.strip() else None
            if target == "branch":
                branch = value
            else:
                head = value
    return branch, head


def scan_git_projects(home: str | Path, max_depth: int = 4) -> list[dict[str, Any]]:
    """Discover git repositories under a home directory (metadata only)."""
    base = Path(home).resolve()
    result: list[dict[str, Any]] = []
    if not base.is_dir():
        return result
    for current, dirs, files in os.walk(base):
        depth = Path(current).relative_to(base).parts
        if len(depth) >= max_depth:
            dirs[:] = []
        has_git = ".git" in dirs
        dirs[:] = [d for d in dirs if d not in _PRUNE and d != ".git"]
        if not has_git:
            continue
        path = Path(current)
        branch, head = _git_metadata(path)
        result.append({
            "path": str(path.resolve()),
            "name": path.name,
            "kind": classify_project_path(path),
            "branch": branch,
            "head_sha": head,
            "source": "git metadata",
        })
    return result


def scan_runtime_dirs(opencode_base: str | Path, extra: str | Path | None = None) -> list[dict[str, Any]]:
    """Register demo/test runtime directories as metadata-only catalog rows."""
    base = Path(opencode_base)
    result: list[dict[str, Any]] = []
    if base.is_dir():
        for path in sorted(base.iterdir()):
            if not path.is_dir() or path.name.startswith("."):
                continue
            if not (path / "factory.db").is_file():
                continue
            kind = classify_project_path(path)
            if kind == "REAL":
                continue
            result.append({
                "path": str(path.resolve()),
                "name": path.name,
                "kind": kind,
                "branch": None,
                "head_sha": None,
                "source": "runtime directory",
            })
    if extra:
        path = Path(extra).resolve()
        kind = classify_project_path(path)
        if path.is_dir() and kind != "REAL":
            result.append({
                "path": str(path),
                "name": path.name,
                "kind": kind,
                "branch": None,
                "head_sha": None,
                "source": "runtime directory",
            })
    return result

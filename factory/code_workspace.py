"""P0 quality: isolated, file-based work area for development tasks.

Agents never write into the main repository. Only explicit relative paths are
allowed; no shell execution and no arbitrary command from a model answer.
"""
from __future__ import annotations

import difflib
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .test_runner import run_allowed

MAX_FILE_BYTES = 200_000


class UnsafePath(ValueError):
    pass


import re as _re

# BR1-003 R2: a task_id drives the trusted workspace path; anything that could
# escape `workspaces/<task_id>` (traversal, absolute, slashes, null bytes,
# empty, dot-only) MUST be rejected before the path is composed.
_SAFE_TASK_ID_RE = _re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _safe_task_id(task_id: str) -> bool:
    """True when ``task_id`` is a single, non-traversing identifier.

    Allowed characters: ASCII letters, digits, ``_``, ``-``, ``.`` (except as
    the only character); the first character must be alphanumeric. Length
    capped at 128 bytes. Rejects slashes, backslashes, null bytes, leading
    dots, absolute paths, ``..`` and empty strings.
    """
    if not isinstance(task_id, str) or not task_id:
        return False
    if task_id in {".", ".."}:
        return False
    if "/" in task_id or "\\" in task_id or "\x00" in task_id:
        return False
    return bool(_SAFE_TASK_ID_RE.fullmatch(task_id))


def workspace_for(runtime_root: Path, task_id: str) -> Path:
    if not _safe_task_id(task_id):
        raise UnsafePath(f"unsafe task_id for workspace: {task_id!r}")
    root = Path(runtime_root).resolve()
    base = (root / "workspaces" / task_id).resolve()
    # Defence in depth: the resolved path must sit strictly inside
    # <root>/workspaces/, even if `_safe_task_id` ever regressed.
    workspaces_root = (root / "workspaces").resolve()
    if base == workspaces_root or workspaces_root not in base.parents:
        raise UnsafePath("workspace must live inside the isolated runtime")
    base.mkdir(parents=True, exist_ok=True)
    return base


def has_sources(workspace: Path) -> bool:
    """F-08: True only if the workspace contains at least one .py file.

    An empty workspace must never let the tester fall through to a silent PASS.
    """
    ws = Path(workspace)
    if not ws.is_dir():
        return False
    for path in ws.rglob("*.py"):
        if path.is_file() and not path.name.startswith("._"):
            return True
    return False


def _safe_target(workspace: Path, relative: str) -> Path:
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts or rel.name.startswith("._"):
        raise UnsafePath(f"forbidden relative path: {relative}")
    target = (workspace / rel).resolve()
    if workspace not in target.parents and target != workspace:
        raise UnsafePath(f"path escapes workspace: {relative}")
    return target


def write_files(workspace: Path, files: dict[str, str]) -> list[dict[str, Any]]:
    """Write only explicit relative files; return path+sha+size records."""
    saved: list[dict[str, Any]] = []
    for relative, content in files.items():
        target = _safe_target(workspace, relative)
        data = str(content).encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise UnsafePath(f"file too large: {relative}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        saved.append({
            "path": relative,
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        })
    return saved


def build_diff(workspace: Path, files: list[dict[str, Any]]) -> str:
    """Unified diff of produced files against an empty baseline."""
    chunks: list[str] = []
    for item in sorted(files, key=lambda x: x["path"]):
        path = _safe_target(workspace, item["path"])
        target_lines = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        chunks.extend(difflib.unified_diff(
            [], target_lines, fromfile="/dev/null", tofile=item["path"], n=3,
        ))
    return "".join(chunks)


def run_workspace_tests(workspace: Path, suite: str = "tests") -> dict[str, Any]:
    return run_allowed("python_unittest", workspace, timeout=60, suite=suite)


@dataclass
class WorkspaceReport:
    root: str
    files: list[dict[str, Any]]
    diff: str
    tests: dict[str, Any]
    errors: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root, "files": self.files, "diff": self.diff,
            "tests": self.tests, "errors": self.errors,
        }


def make_workspace_report(runtime_root: Path, task_id: str,
                          files: dict[str, str], *, suite: str = "tests") -> WorkspaceReport:
    errors: list[str] = []
    workspace = workspace_for(runtime_root, task_id)
    saved: list[dict[str, Any]] = []
    try:
        saved = write_files(workspace, files)
    except UnsafePath as exc:
        errors.append(str(exc))
    diff = build_diff(workspace, saved) if saved else ""
    tests: dict[str, Any] = {"ok": False, "returncode": -1, "note": "not run"}
    if saved and not errors:
        tests = run_workspace_tests(workspace, suite=suite)
    (workspace / "workspace_report.json").write_text(
        json.dumps({"files": saved, "tests": tests, "errors": errors},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return WorkspaceReport(str(workspace), saved, diff, tests, errors)

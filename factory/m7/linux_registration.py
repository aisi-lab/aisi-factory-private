"""Linux-side registration helpers for M7 Project Memory.

OpenCode's DEEP_CORE_INVENTORY §1 observed:

* every active production task belongs to a synthetic project id
  ``runtime`` that is **not registered** in ``projects``;
* the only registered project ``aisi`` points at ``/Users/owner/AISI-FACTORY``
  (a macOS path that never existed on the Linux host) — so
  ``_file_freshness``, ``m7_source``, ``m7_context`` and ``m7_handoff``
  are forcibly ``DENIED`` on production;
* there is no HTTP route for re-indexing.

This module adds helper functions that let the owner (or a one-shot CLI
run) register the ``runtime`` project with the correct Linux root and
rebind the stale ``aisi`` project to a Linux path **without** editing
the M7 store, registry or server modules.  Nothing is called from
import; callers decide when to invoke them.  All paths are validated
before being accepted.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

from .registry import ProjectRegistry

DEFAULT_RUNTIME_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RUNTIME_SOURCE_DIRS = ("factory",)
DEFAULT_RUNTIME_TEST_DIRS = ("tests",)
DEFAULT_DENY_PATTERNS = (
    # Secrets, local config and third-party assets never belong in an
    # indexed project view.
    "*/__pycache__/*",
    "*/.venv/*",
    "*/node_modules/*",
    "*.db",
    "*.sqlite",
    "*.env",
    "secrets.*",
    "*.pem",
    "*.key",
    ".git/**",
)


class RuntimeRegistrationError(RuntimeError):
    """Raised when runtime registration is refused for safety reasons."""


def normalize_root(root: str | Path) -> Path:
    """Reject macOS-only placeholders (``/Users/...``) on Linux.

    The historical ``aisi`` project points at ``/Users/owner/...`` which
    is meaningless on the Linux factory host — accept only absolute
    paths that exist on this OS.
    """
    raw = Path(root).expanduser()
    if not raw.is_absolute():
        raise RuntimeRegistrationError(f"root must be absolute: {root}")
    p = raw.resolve()
    if str(p).startswith("/Users/") and os.name != "posix":
        # Windows shim: refuse unless explicitly on Linux POSIX.
        raise RuntimeRegistrationError(
            f"path {p} is a macOS placeholder — provide a Linux root instead")
    if str(p).startswith("/Users/") and not p.exists():
        raise RuntimeRegistrationError(
            f"macOS placeholder {p} does not exist on this host; provide a Linux root")
    if not p.is_absolute():
        raise RuntimeRegistrationError(f"root must be absolute: {root}")
    if not p.exists():
        raise RuntimeRegistrationError(f"root does not exist: {p}")
    if not p.is_dir():
        raise RuntimeRegistrationError(f"root is not a directory: {p}")
    return p


def register_runtime_project(
    registry: ProjectRegistry,
    *,
    project_id: str = "runtime",
    root_path: str | Path = DEFAULT_RUNTIME_ROOT,
    source_dirs: tuple[str, ...] = DEFAULT_RUNTIME_SOURCE_DIRS,
    test_dirs: tuple[str, ...] = DEFAULT_RUNTIME_TEST_DIRS,
    deny_patterns: tuple[str, ...] = DEFAULT_DENY_PATTERNS,
) -> dict[str, Any]:
    """Register the production ``runtime`` project with Linux paths.

    Safe to call repeatedly: when the registry already carries the same
    ``project_id`` the call just rewrites the metadata (same semantics
    as ``ProjectRegistry.register`` which upserts).  Returns the stored
    row (without secrets) so the caller can log the action.
    """
    root = normalize_root(root_path)
    _validate_subdirs(root, source_dirs, "source")
    _validate_subdirs(root, test_dirs, "test")
    return _register(registry, project_id=project_id, root=root,
                     source_dirs=source_dirs, test_dirs=test_dirs,
                     deny_patterns=deny_patterns)


def rebind_project_to_linux(
    registry: ProjectRegistry,
    project_id: str,
    *,
    root_path: str | Path,
    source_dirs: tuple[str, ...] | None = None,
    test_dirs: tuple[str, ...] | None = None,
    deny_patterns: tuple[str, ...] = DEFAULT_DENY_PATTERNS,
) -> dict[str, Any]:
    """Rebind an existing project to a verified Linux path.

    Used to move ``aisi`` away from ``/Users/owner/AISI-FACTORY`` without
    touching the registry schema or rewriting event history.  Fails if
    the project doesn't already exist, so this never accidentally
    creates a mistyped project id.
    """
    try:
        existing = registry.get(project_id)
    except KeyError:
        raise RuntimeRegistrationError(
            f"project '{project_id}' is not registered yet")
    root = normalize_root(root_path)
    sources = source_dirs if source_dirs is not None else tuple(existing.get("source_dirs", ()))
    tests = test_dirs if test_dirs is not None else tuple(existing.get("test_dirs", ()))
    _validate_subdirs(root, sources, "source")
    _validate_subdirs(root, tests, "test")
    return _register(registry, project_id=project_id, root=root,
                     source_dirs=sources, test_dirs=tests,
                     deny_patterns=deny_patterns)


# ---------- internals ----------

def _register(registry: ProjectRegistry, *, project_id: str, root: Path,
              source_dirs: tuple[str, ...], test_dirs: tuple[str, ...],
              deny_patterns: tuple[str, ...]) -> dict[str, Any]:
    stored = registry.register(
        project_id,
        str(root),
        source_dirs=list(source_dirs),
        test_dirs=list(test_dirs),
        deny_patterns=list(deny_patterns),
    )
    row = dict(stored) if isinstance(stored, Mapping) else {}
    row.setdefault("project_id", project_id)
    row["root_path"] = str(root)
    row["source_dirs"] = list(source_dirs)
    row["test_dirs"] = list(test_dirs)
    row["deny_patterns"] = list(deny_patterns)
    return row


def _validate_subdirs(root: Path, dirs: tuple[str, ...], label: str) -> None:
    for d in dirs:
        candidate = (root / d).resolve()
        if not candidate.is_relative_to(root.resolve()):
            raise RuntimeRegistrationError(
                f"{label} dir {d!r} escapes the project root")
        if not candidate.exists():
            raise RuntimeRegistrationError(
                f"{label} dir does not exist: {candidate}")

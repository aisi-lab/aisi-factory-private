"""P0-C: versioned approved-mockup check with visual diagnostics.

A file hash alone is never sufficient for a PASS. Interface tasks must provide
an actual screenshot; the approved visual_diff tool supplies measurable
differences and the checker records concrete diagnostics.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_MAX_CHANGED_RATIO = 0.15
DEFAULT_MAX_MEAN_DIFFERENCE = 20.0


@dataclass
class DesignReference:
    path: str
    sha256: str
    version_id: str
    approved: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "sha256": self.sha256,
                "version_id": self.version_id, "approved": self.approved}


def register_design_reference(root: Path, reference_path: str | Path,
                              version_id: str) -> DesignReference:
    root = Path(root).resolve()
    candidate = Path(reference_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    if root not in candidate.parents:
        raise PermissionError("approved mockup must live inside the isolated project root")
    if not candidate.is_file():
        raise FileNotFoundError(candidate)
    return DesignReference(
        path=str(candidate.relative_to(root)),
        sha256=hashlib.sha256(candidate.read_bytes()).hexdigest(),
        version_id=version_id,
    )


def _resource_checks(root: Path, ref: DesignReference) -> list[str]:
    """Deterministic source-level checks for correct approved resources."""
    findings: list[str] = []
    ui = root / "factory" / "clients" / "Sources" / "AISIFactoryUI"
    if not ui.is_dir():
        return ["UI sources unavailable for resource inspection"]
    sources = "\n".join(p.read_text(encoding="utf-8", errors="replace")
                        for p in ui.glob("*.swift"))
    if "AISI_LAB_FACTORY_logo_white" not in sources:
        findings.append("approved transparent logo resource is not referenced")
    if "AISI_LAB_FACTORY_logo_v1" in sources:
        findings.append("legacy white-backed logo v1 is still referenced")
    if "home_mountain" not in sources:
        findings.append("approved mountain banner resource is not referenced")
    for required in ("HeaderBanner", "HomeMetricsView", "AgentFlowStrip"):
        if required not in sources:
            findings.append(f"approved composition block missing: {required}")
    return findings


_VISUAL_DIFF_TIMEOUT_S = 120


import math


def _finite_float(value: Any) -> float | None:
    """PORT-01 shape guard: accept only finite, non-boolean numeric values.

    Returns the number as float, or None if the value is a bool (``True``
    and ``False`` are instances of ``int`` but are never a valid metric),
    a non-numeric string, NaN or ±Infinity.
    """
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _validate_checker_payload(raw: Any) -> dict[str, Any]:
    """PORT-01 shape guard for the checker reply.

    Requirements:
      * JSON root must be an object (dict), not a list or a scalar.
      * ``changed_ratio`` is a finite number in [0.0, 1.0].
      * ``mean_difference`` is a finite non-negative number.
      * Both keys must be present; booleans are rejected as metrics.
    Any failure produces ``{"error": "<reason>"}`` so check_design records it
    in diagnostics and the task state never becomes a false PASS on
    nonsensical metrics.
    """
    if not isinstance(raw, dict):
        return {"error": f"visual_diff returned non-object JSON: {type(raw).__name__}"}
    missing = [k for k in ("changed_ratio", "mean_difference") if k not in raw]
    if missing:
        return {"error": f"visual_diff reply is missing required fields: {', '.join(missing)}"}
    ratio = _finite_float(raw.get("changed_ratio"))
    if ratio is None:
        return {"error": f"visual_diff reply has non-finite changed_ratio: {raw.get('changed_ratio')!r}"}
    if ratio < 0.0 or ratio > 1.0:
        return {"error": f"visual_diff reply has changed_ratio out of [0,1]: {ratio}"}
    mean = _finite_float(raw.get("mean_difference"))
    if mean is None:
        return {"error": f"visual_diff reply has non-finite mean_difference: {raw.get('mean_difference')!r}"}
    if mean < 0.0:
        return {"error": f"visual_diff reply has negative mean_difference: {mean}"}
    validated: dict[str, Any] = dict(raw)
    validated["changed_ratio"] = ratio
    validated["mean_difference"] = mean
    return validated


def _visual_backend(root: Path) -> tuple[str, list[str]] | None:
    """PORT-02: choose an available checker backend, never from task payload."""
    swift_tool = root / "factory" / "clients" / "Tools" / "visual_diff.swift"
    if swift_tool.is_file() and shutil.which("swift"):
        return "swift", ["swift", str(swift_tool)]
    python_tool = root / "factory" / "clients" / "Tools" / "visual_diff.py"
    if python_tool.is_file():
        python = sys.executable or "/usr/bin/python3"
        return "python-pillow", [python, str(python_tool)]
    return None


def _visual_diff(root: Path, reference: Path, screenshot: Path,
                 out_dir: Path) -> dict[str, Any]:
    """Run an available real visual checker with fresh, per-call evidence.

    PORT-01 error/shape guards are preserved. PORT-02 adds a local Pillow
    backend for hosts without Swift. Evidence lives in a unique run directory,
    so a stale JSON/PNG from a previous call can never be accepted.
    """
    backend = _visual_backend(root)
    if backend is None:
        return {"error": "no visual checker backend available (swift and python-pillow both unavailable)"}
    backend_name, argv_prefix = backend
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"error": f"visual_diff output dir unavailable: {exc}"}

    run_id = uuid.uuid4().hex
    run_dir = out_dir / f"run-{run_id}"
    try:
        run_dir.mkdir(parents=False, exist_ok=False)
    except OSError as exc:
        return {"error": f"visual_diff run dir unavailable: {exc}"}
    diff_png = run_dir / "design_diff.png"
    report_json = run_dir / "design_diff.json"

    argv = list(argv_prefix) + [str(reference), str(screenshot),
                                str(diff_png), str(report_json)]
    try:
        proc = subprocess.run(
            argv, cwd=str(root), capture_output=True, text=True,
            timeout=_VISUAL_DIFF_TIMEOUT_S,
        )
    except FileNotFoundError as exc:
        missing = exc.filename or (argv[0] if argv else backend_name)
        return {"error": f"visual_diff checker not installed: {missing}",
                "backend": backend_name, "argv": argv}
    except subprocess.TimeoutExpired:
        return {"error": f"visual_diff timed out after {_VISUAL_DIFF_TIMEOUT_S}s",
                "backend": backend_name, "argv": argv}
    except OSError as exc:
        return {"error": f"visual_diff OS error: {exc}",
                "backend": backend_name, "argv": argv}

    stderr_tail = (proc.stderr or "")[-500:]
    context = {"backend": backend_name, "argv": argv,
               "exit_code": proc.returncode, "run_id": run_id,
               "diff_image": str(diff_png), "report_json": str(report_json)}
    if proc.returncode != 0:
        return {**context, "error": f"visual_diff failed: {stderr_tail}"}
    if not report_json.is_file():
        return {**context, "error": "visual_diff exited 0 without writing a fresh report"}
    if not diff_png.is_file() or diff_png.stat().st_size == 0:
        return {**context, "error": "visual_diff exited 0 without writing a fresh diff image"}
    try:
        raw = json.loads(report_json.read_text())
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        return {**context, "error": f"visual_diff returned malformed JSON: {exc}"}
    validated = _validate_checker_payload(raw)
    return {**validated, **context}


def check_design(root: Path, task_payload: dict[str, Any], *,
                 screenshot_path: str | Path | None = None,
                 max_changed_ratio: float = DEFAULT_MAX_CHANGED_RATIO,
                 max_mean_difference: float = DEFAULT_MAX_MEAN_DIFFERENCE) -> dict[str, Any]:
    root = Path(root).resolve()
    ref_data = task_payload.get("design_reference") or {}
    if not ref_data:
        return {"ok": False, "applicable": True,
                "diagnostics": ["no versioned approved mockup linked to the task"]}
    ref = DesignReference(
        path=str(ref_data.get("path") or ""),
        sha256=str(ref_data.get("sha256") or ""),
        version_id=str(ref_data.get("version_id") or ""),
        approved=bool(ref_data.get("approved")),
    )
    diagnostics: list[str] = []
    if not ref.approved:
        diagnostics.append("mockup is not marked approved by owner")
    reference = (root / ref.path).resolve()
    if not reference.is_file():
        diagnostics.append(f"approved mockup missing: {ref.path}")
    else:
        actual = hashlib.sha256(reference.read_bytes()).hexdigest()
        if actual != ref.sha256:
            diagnostics.append(f"approved mockup SHA mismatch: expected {ref.sha256[:12]}, got {actual[:12]}")
        diagnostics.extend(_resource_checks(root, ref))

    visual: dict[str, Any] = {}
    if screenshot_path and reference.is_file():
        shot = Path(screenshot_path)
        if not shot.is_absolute():
            shot = root / shot
        if not shot.is_file():
            diagnostics.append("actual screenshot is missing")
        else:
            visual = _visual_diff(root, reference, shot, root / "artifacts" / "design")
            if "error" in visual:
                diagnostics.append(visual["error"])
            else:
                ratio = float(visual.get("changed_ratio", 1.0))
                mean = float(visual.get("mean_difference", 999.0))
                visual["thresholds"] = {"changed_ratio": max_changed_ratio,
                                        "mean_difference": max_mean_difference}
                if ratio > max_changed_ratio:
                    diagnostics.append(f"visual difference too large: changed_ratio={ratio:.4f} > {max_changed_ratio}")
                if mean > max_mean_difference:
                    diagnostics.append(f"visual difference too large: mean_difference={mean:.2f} > {max_mean_difference}")
    else:
        diagnostics.append("interface task has no actual screenshot; visual conformity not proven")

    return {
        "ok": not diagnostics,
        "applicable": True,
        "reference": ref.to_dict(),
        "visual": visual,
        "diagnostics": diagnostics,
        "sha_only_pass": False,
    }

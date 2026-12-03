"""P0 quality: verifiable evidence for an independent reviewer verdict.

A PASS is not accepted when it rests on phrases or file names in the model's
answer. Every criterion must point to something that exists and can be checked.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SHA_RE = re.compile(r"sha256:([0-9a-f]{64})")
FILE_RE = re.compile(r"file:([^\s:]+)(?::(\d+))?")
TEST_RE = re.compile(r"test:([^\s]+)")
IMAGE_RE = re.compile(r"image:([^\s]+)")


@dataclass
class EvidenceCheck:
    ok: bool
    reasons: list[str]
    tokens: list[str]


def _workspace_root(workspace_report: dict[str, Any] | None) -> Path | None:
    if not workspace_report:
        return None
    root = workspace_report.get("root")
    return Path(root) if root else None


def check_evidence(verdict: Any, *, deliverable_type: str,
                   workspace_report: dict[str, Any] | None = None,
                   artifact_index: list[dict[str, Any]] | None = None) -> EvidenceCheck:
    """Validate that the reviewer's EVIDENCE section contains real, checkable refs."""
    reasons: list[str] = []
    tokens: list[str] = []
    evidence = " ".join(str(x) for x in (getattr(verdict, "evidence", None) or []))
    if not evidence.strip():
        return EvidenceCheck(False, ["PASS has no EVIDENCE section"], tokens)

    ws = _workspace_root(workspace_report)
    shas = {str(f.get("sha256")) for f in (workspace_report or {}).get("files", []) if f.get("sha256")}
    shas.update(str(a.get("sha256")) for a in (artifact_index or []) if a.get("sha256"))

    sha_hits = SHA_RE.findall(evidence)
    for digest in sha_hits:
        tokens.append(f"sha256:{digest[:12]}")
        if digest not in shas:
            reasons.append(f"evidence sha256 not found in delivered artifacts: {digest[:12]}")
    file_hits = FILE_RE.findall(evidence)
    for rel, _line in file_hits:
        tokens.append(f"file:{rel}")
        if not ws or not (ws / rel).is_file():
            reasons.append(f"evidence file does not exist in isolated workspace: {rel}")
    test_hits = TEST_RE.findall(evidence)
    for path in test_hits:
        tokens.append(f"test:{Path(path).name}")
        if not Path(path).is_file():
            reasons.append(f"evidence test log does not exist: {path}")
    image_hits = IMAGE_RE.findall(evidence)
    for path in image_hits:
        tokens.append(f"image:{Path(path).name}")
        if not Path(path).is_file():
            reasons.append(f"evidence image does not exist: {path}")

    verifiable = bool(sha_hits or file_hits or test_hits or image_hits)
    if not verifiable:
        reasons.append("EVIDENCE contains only prose; no verifiable reference")

    if deliverable_type == "code":
        if not file_hits and not sha_hits:
            reasons.append("code task requires file/sha evidence, not prose")
        test_report = (workspace_report or {}).get("tests") or {}
        if not test_report.get("ok") or test_report.get("returncode") != 0:
            reasons.append("code task requires passing automatic tests")
        if not (workspace_report or {}).get("files"):
            reasons.append("code task has no saved files in the isolated workspace")
    elif deliverable_type == "visual":
        if not image_hits:
            reasons.append("visual task requires a real screenshot as evidence")

    return EvidenceCheck(not reasons, reasons, tokens)

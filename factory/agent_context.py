"""P0-A: deterministic, budgeted, evidence-backed context delivery to agents.

This module is the single place where an approved Context Pack, the original
owner instruction, verified decisions, requirements and acceptance criteria
are merged into one bounded text block that is placed into the LLM prompt.

Design rules (from owner directive P0-A):
  * mandatory items are never silently dropped - their absence blocks the run;
  * rejected / unverified decisions are excluded, never used as instructions;
  * secrets, other projects and raw event logs are excluded;
  * every mandatory item carries a stable source version (path + sha256 + id);
  * the budget is hard: rendered length never exceeds it.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .m7.registry import DEFAULT_DENY, is_denied

# Markers used both by the renderer and by the automated tests.
MANDATORY_MARKERS = (
    "MANDATORY REQUIREMENT:",
    "APPROVED DECISION:",
    "ACCEPTANCE CRITERION:",
    "ORIGINAL OWNER INSTRUCTION:",
)
OPTIONAL_MARKERS = (
    "CONTEXT PACK",
    "LAST CONFIRMED CHECKPOINT",
    "NEXT STEP",
    "PREVIOUS VERIFICATION RESULTS",
    "EXACT LOCATIONS",
    "CODE SNIPPETS",
    "RELEVANT ARTIFACT:",
)


class MandatoryContextError(RuntimeError):
    """Mandatory requirements cannot be delivered - task execution must be blocked."""


@dataclass
class VersionRef:
    path: str
    sha256: str
    version_id: str
    label: str

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "sha256": self.sha256,
                "version_id": self.version_id, "label": self.label}


@dataclass
class DeliveredContext:
    trace_id: str
    pack_id: str | None
    project_id: str
    rendered: str
    mandatory_ids: list[str] = field(default_factory=list)
    version_refs: list[dict[str, Any]] = field(default_factory=list)
    used_chars: int = 0
    budget_chars: int = 0
    omitted: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "pack_id": self.pack_id,
            "project_id": self.project_id,
            "rendered": self.rendered,
            "mandatory_ids": list(self.mandatory_ids),
            "version_refs": [dict(v) for v in self.version_refs],
            "used_chars": self.used_chars,
            "budget_chars": self.budget_chars,
            "omitted": list(self.omitted),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DeliveredContext":
        return cls(
            trace_id=str(data.get("trace_id") or ""),
            pack_id=data.get("pack_id"),
            project_id=str(data.get("project_id") or ""),
            rendered=str(data.get("rendered") or ""),
            mandatory_ids=list(data.get("mandatory_ids") or []),
            version_refs=[dict(v) for v in (data.get("version_refs") or [])],
            used_chars=int(data.get("used_chars") or 0),
            budget_chars=int(data.get("budget_chars") or 0),
            omitted=list(data.get("omitted") or []),
        )


def _secretish(ref: str) -> bool:
    low = (ref or "").lower()
    if is_denied(ref, DEFAULT_DENY):
        return True
    return any(tok in low for tok in (
        ".env", "secret", "token", "password", ".pem", ".key", ".db",
        "sessions.db", "id_rsa", "credentials", "cred",
    ))


def _source_hash(root: Path | None, ref: str) -> str:
    if not root or not ref:
        return "UNKNOWN"
    candidate = Path(ref.split(":", 1)[0])
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        candidate = candidate.resolve()
        root_resolved = root.resolve()
        if root_resolved not in candidate.parents and candidate != root_resolved:
            return "FORBIDDEN"
        return hashlib.sha256(candidate.read_bytes()).hexdigest() if candidate.is_file() else "MISSING"
    except (OSError, ValueError):
        return "UNKNOWN"


def _clean_items(items: Iterable[dict[str, Any]], project_id: str, *,
                 verdict_fields: tuple[str, ...] = ("status", "verdict")) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get("project_id") and item["project_id"] != project_id:
            continue
        verdict = str(item.get("status") or item.get("verdict") or "").upper()
        if verdict in {"REJECTED", "CHANGES_REQUIRED", "TAMPERED", "DENIED", "DRAFT"}:
            continue
        if item.get("verified") is False or item.get("verified") == 0:
            continue
        ref = str(item.get("source_ref") or "")
        if ref and _secretish(ref):
            continue
        out.append(item)
    return out


def build_delivered_context(
    *,
    trace_id: str,
    project_id: str,
    instruction: str,
    requirements: Iterable[dict[str, Any]] = (),
    decisions: Iterable[dict[str, Any]] = (),
    acceptance_criteria: Iterable[str] = (),
    artifacts: Iterable[dict[str, Any]] = (),
    project_facts: Iterable[dict[str, Any]] = (),
    pack: dict[str, Any] | None = None,
    budget_chars: int = 12000,
    root: Path | None = None,
    require_source_exists: bool = True,
) -> DeliveredContext:
    """Build a bounded context block or raise MandatoryContextError."""
    if not instruction or not instruction.strip():
        raise MandatoryContextError("empty original owner instruction")
    if budget_chars < 256:
        raise MandatoryContextError(f"context budget too small: {budget_chars}")

    reqs = _clean_items(requirements, project_id)
    decs = _clean_items(decisions, project_id)
    # P0-stabilization: criteria may be plain strings (legacy) or structured
    # dicts carrying a REAL saved source and version. Never invent a ref.
    criteria: list[tuple[str, str, str]] = []
    for item in (acceptance_criteria or []):
        if isinstance(item, dict):
            text = str(item.get("text") or item.get("fact") or item.get("title") or "").strip()
            ref = str(item.get("source_ref") or "").strip()
            version = str(item.get("version_id") or "").strip()
        else:
            text, ref, version = str(item).strip(), "", ""
        if text:
            criteria.append((text, ref, version))

    mandatory_lines: list[str] = []
    mandatory_ids: list[str] = []
    version_refs: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add_mandatory(marker: str, item_id: str, text: str, ref: str = "",
                      version_id: str = "", label: str = "") -> None:
        if item_id in seen:
            return
        seen.add(item_id)
        sha = _source_hash(root, ref) if ref else "UNKNOWN"
        if ref and sha == "MISSING" and require_source_exists:
            raise MandatoryContextError(
                f"mandatory source is missing for {item_id}: {ref}")
        if sha == "FORBIDDEN":
            raise MandatoryContextError(f"mandatory source is outside project root: {ref}")
        mandatory_lines.append(f"{marker} [{item_id}] {text}")
        if ref:
            version = VersionRef(path=ref, sha256=sha, version_id=version_id or "UNKNOWN", label=label)
            version_refs.append(version.to_dict())
            mandatory_lines.append(
                f"  SOURCE path={ref} sha256={sha} version={version_id or 'UNKNOWN'}")
        mandatory_ids.append(item_id)

    for i, req in enumerate(reqs):
        add_mandatory(
            "MANDATORY REQUIREMENT:", f"REQ-{i}",
            str(req.get("fact") or req.get("text") or req.get("title") or ""),
            str(req.get("source_ref") or ""), str(req.get("version_id") or ""),
            str(req.get("title") or ""),
        )
    for i, dec in enumerate(decs):
        add_mandatory(
            "APPROVED DECISION:", f"DEC-{i}",
            str(dec.get("fact") or dec.get("decision_text") or dec.get("title") or ""),
            str(dec.get("source_ref") or ""), str(dec.get("version_id") or ""),
            str(dec.get("title") or ""),
        )
    for i, (criterion, ref, version) in enumerate(criteria):
        if ref:
            sha = _source_hash(root, ref)
            version = version or (f"sha256:{sha[:16]}"
                                  if sha not in ("UNKNOWN", "MISSING", "FORBIDDEN") else "UNKNOWN")
        add_mandatory("ACCEPTANCE CRITERION:", f"AC-{i}", criterion,
                      ref, version, criterion[:60])
        if not ref:
            mandatory_lines.append(
                "  SOURCE: NOT PROVIDED (criterion is not independently verifiable)")

    if not mandatory_ids:
        # No approved requirements exist in the system. Do not invent them:
        # mark the absence explicitly and let the agent ask the owner. Tasks
        # that DO declare mandatory facts still block if those facts cannot
        # be delivered (missing source, tiny budget, rejected decision).
        mandatory_lines.append(
            "REQUIREMENTS STATUS: NONE DECLARED - ask the owner for acceptance criteria before claiming completion")
        mandatory_ids.append("NO-REQUIREMENTS-DECLARED")

    instruction_block = f"ORIGINAL OWNER INSTRUCTION:\n{instruction.strip()}\n"

    omitted: list[str] = []
    rendered_parts = ["APPROVED CONTEXT (authoritative - do not violate):"]
    rendered_parts.extend(mandatory_lines)
    rendered_parts.append(instruction_block.rstrip())

    used = len("\n".join(rendered_parts))
    if used > budget_chars:
        raise MandatoryContextError(
            f"mandatory context does not fit budget: {used} > {budget_chars}")

    # Verified, project-scoped M7 memory. Never mix projects and never invent
    # a source: facts whose saved source no longer exists are skipped.
    memory_lines: list[str] = []
    for fact in _clean_items(project_facts, project_id):
        kind = str(fact.get("kind") or "fact")
        title = str(fact.get("title") or "")
        text = str(fact.get("fact") or fact.get("title") or "")
        ref = str(fact.get("source_ref") or "")
        if not text or not ref:
            continue
        sha = _source_hash(root, ref)
        if sha in ("MISSING", "FORBIDDEN", "UNKNOWN"):
            continue
        version = str(fact.get("version_id") or f"sha256:{sha[:16]}")
        memory_lines.append(f"PROJECT MEMORY [{kind}]: {title}: {text}")
        memory_lines.append(f"  SOURCE path={ref} sha256={sha} version={version}")
    if memory_lines:
        memory_block = "PROJECT MEMORY (verified, this project only):\n" + "\n".join(memory_lines)
        candidate = "\n".join(rendered_parts + [memory_block])
        if len(candidate) <= budget_chars:
            rendered_parts.append(memory_block)
        else:
            omitted.append("project memory (context budget)")
    else:
        rendered_parts.append("PROJECT MEMORY: none verified for this project")

    # Optional sections, in fixed priority. Mandatory content is never touched.
    optional_blocks: list[tuple[str, str]] = []
    if pack:
        pack_rendered = str(pack.get("rendered") or "")
        keep: list[str] = []
        current: str | None = None
        for line in pack_rendered.splitlines():
            stripped = line.strip()
            if any(stripped.startswith(m) for m in OPTIONAL_MARKERS) or stripped.startswith("SMART CONTEXT PACK"):
                current = line
                keep.append(line)
            elif current is not None:
                keep.append(line)
        if keep:
            optional_blocks.append(("context pack", "\n".join(keep)))
        for ref in pack.get("source_refs") or []:
            optional_blocks.append((
                "pack source reference",
                f"RELEVANT ARTIFACT: path={ref.get('path')} sha256={ref.get('sha256')} version={ref.get('version_id')}",
            ))
    for art in artifacts or []:
        if art.get("project_id") and art["project_id"] != project_id:
            continue
        ref = str(art.get("path") or art.get("source_ref") or "")
        if ref and _secretish(ref):
            continue
        optional_blocks.append((
            "relevant artifact",
            f"RELEVANT ARTIFACT: path={ref} sha256={art.get('sha256', 'UNKNOWN')} "
            f"version={art.get('version_id', 'UNKNOWN')}",
        ))

    for label, block in optional_blocks:
        candidate = "\n".join(rendered_parts + [block])
        if len(candidate) <= budget_chars:
            rendered_parts.append(block)
        else:
            omitted.append(label)

    rendered = "\n".join(rendered_parts)
    rendered += f"\nCONTEXT TRACE: {trace_id}"
    if len(rendered) > budget_chars:
        # The trace line is tiny; if it still does not fit, mandatory already
        # failed above - drop optional blocks until it fits, never mandatory.
        while len(rendered) > budget_chars and len(rendered_parts) > len(mandatory_lines) + 2:
            removed = rendered_parts.pop()
            omitted.append(removed.split("\n", 1)[0][:64])
            rendered = "\n".join(rendered_parts) + f"\nCONTEXT TRACE: {trace_id}"

    return DeliveredContext(
        trace_id=trace_id,
        pack_id=str(pack.get("pack_id")) if pack and pack.get("pack_id") else None,
        project_id=project_id,
        rendered=rendered,
        mandatory_ids=mandatory_ids,
        version_refs=version_refs,
        used_chars=len(rendered),
        budget_chars=budget_chars,
        omitted=omitted,
    )


def validate_delivered_context(data: dict[str, Any] | None) -> DeliveredContext | None:
    """Validate at the agent boundary. Missing mandatory data blocks the run."""
    if data is None:
        return None
    ctx = DeliveredContext.from_dict(data)
    has_mandatory = any(marker in ctx.rendered for marker in MANDATORY_MARKERS[:3])
    has_explicit_none = "REQUIREMENTS STATUS: NONE DECLARED" in ctx.rendered
    if not has_mandatory and not has_explicit_none:
        raise MandatoryContextError("mandatory section missing from delivered context")
    # Every declared mandatory id must still be present. Removing a single
    # requirement line must block the run, not be silently tolerated.
    for mid in ctx.mandatory_ids:
        if mid == "NO-REQUIREMENTS-DECLARED":
            if not has_explicit_none:
                raise MandatoryContextError("NO-REQUIREMENTS marker removed from delivered context")
            continue
        if f"[{mid}]" not in ctx.rendered:
            raise MandatoryContextError(f"mandatory item removed from delivered context: {mid}")
    if "ORIGINAL OWNER INSTRUCTION:" not in ctx.rendered:
        raise MandatoryContextError("original owner instruction missing from delivered context")
    if not ctx.mandatory_ids:
        raise MandatoryContextError("delivered context has no mandatory requirement ids")
    if ctx.used_chars and ctx.used_chars > ctx.budget_chars:
        raise MandatoryContextError(
            f"delivered context exceeds budget: {ctx.used_chars} > {ctx.budget_chars}")
    return ctx


def render_prompt_context(ctx: DeliveredContext | None) -> str:
    if ctx is None:
        return ""
    return ctx.rendered

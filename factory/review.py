"""P0-B: structured, machine-parsable reviewer verdict.

An absent, ambiguous or malformed verdict is NEVER treated as PASS.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

PASS = "PASS"
FAIL = "FAIL"
INVALID = "INVALID"


@dataclass
class Verdict:
    status: str
    valid: bool
    violated_requirements: list[str] = field(default_factory=list)
    reason: str = ""
    evidence: list[str] = field(default_factory=list)
    required_fixes: list[str] = field(default_factory=list)
    source_refs: list[str] = field(default_factory=list)
    raw: str = ""

    @property
    def is_pass(self) -> bool:
        return self.valid and self.status == PASS

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status, "valid": self.valid,
            "violated_requirements": list(self.violated_requirements),
            "reason": self.reason, "evidence": list(self.evidence),
            "required_fixes": list(self.required_fixes),
            "source_refs": list(self.source_refs), "raw": self.raw[:2000],
        }


_SECTIONS = {
    "violated_requirements": "VIOLATED REQUIREMENTS",
    "reason": "REASON",
    "evidence": "EVIDENCE",
    "required_fixes": "REQUIRED FIXES",
    "source_refs": "SOURCE REFS",
}


def _split_items(value: str) -> list[str]:
    value = value.strip()
    if not value or value.lower() in {"none", "n/a", "-", "нет"}:
        return []
    parts = re.split(r"\n\s*[-*] |\s*;\s*|\s*,\s*", value)
    return [p.strip().lstrip("-* ").strip() for p in parts if p.strip()]


def parse_verdict(text: str | None) -> Verdict:
    """Parse a reviewer response. Only an explicit, valid PASS is a pass."""
    raw = text or ""
    match = re.search(r"VERDICT\s*:\s*(PASS|FAIL)\b", raw, re.IGNORECASE)
    if not match:
        return Verdict(status=INVALID, valid=False, reason="missing VERDICT field", raw=raw)
    status = match.group(1).upper()
    if match.group(1).upper() not in (PASS, FAIL):
        return Verdict(status=INVALID, valid=False, reason="unrecognized VERDICT value", raw=raw)

    sections: dict[str, str] = {}
    header_pattern = re.compile(
        r"^\s*(" + "|".join(re.escape(v) for v in _SECTIONS.values()) + r")\s*:\s*(.*)$",
        re.IGNORECASE,
    )
    current: str | None = None
    for line in raw.splitlines():
        m = header_pattern.match(line)
        if m:
            for key, header in _SECTIONS.items():
                if header.lower() == m.group(1).lower():
                    current = key
                    sections[current] = m.group(2)
                    break
            else:
                current = None
        elif current is not None:
            sections[current] += "\n" + line

    # An explicit PASS must carry reason, source references AND verifiable
    # evidence. Prose-only evidence is rejected by check_evidence() later.
    if status == PASS:
        missing = [
            name for name in ("reason", "source_refs", "evidence")
            if not sections.get(name, "").strip()
        ]
        if missing:
            return Verdict(
                status=INVALID, valid=False,
                reason="PASS without " + " or ".join(m.upper() for m in missing) + " is not accepted",
                raw=raw,
            )

    return Verdict(
        status=status,
        valid=True,
        violated_requirements=_split_items(sections.get("violated_requirements", "")),
        reason=sections.get("reason", "").strip(),
        evidence=_split_items(sections.get("evidence", "")),
        required_fixes=_split_items(sections.get("required_fixes", "")),
        source_refs=_split_items(sections.get("source_refs", "")),
        raw=raw,
    )


def render_feedback(verdict: Verdict, attempt: int, *, tester_findings: list[str] | None = None) -> str:
    """Structured rejection reason fed back into the next developer attempt."""
    lines = [
        f"PREVIOUS ATTEMPT {attempt} DID NOT PASS REVIEW.",
        "Do not repeat the same result. Fix every item below.",
        f"VERDICT: {verdict.status}" + ("" if verdict.valid else " (INVALID - not accepted as PASS)"),
        "VIOLATED REQUIREMENTS: " + (", ".join(verdict.violated_requirements) or "not specified"),
        "REASON: " + (verdict.reason or "not specified"),
        "EVIDENCE: " + (", ".join(verdict.evidence) or "not specified"),
        "REQUIRED FIXES: " + (", ".join(verdict.required_fixes) or "not specified"),
        "SOURCE REFS: " + (", ".join(verdict.source_refs) or "not specified"),
    ]
    if tester_findings:
        lines.append("TESTER FINDINGS: " + ", ".join(tester_findings))
    lines.append("You must NOT declare ACCEPTED. Only the review flow may do that.")
    return "\n".join(lines)


def verdict_from_dict(data: dict[str, Any] | None) -> Verdict | None:
    if not data:
        return None
    return Verdict(
        status=str(data.get("status") or INVALID),
        valid=bool(data.get("valid")),
        violated_requirements=list(data.get("violated_requirements") or []),
        reason=str(data.get("reason") or ""),
        evidence=list(data.get("evidence") or []),
        required_fixes=list(data.get("required_fixes") or []),
        source_refs=list(data.get("source_refs") or []),
        raw=str(data.get("raw") or ""),
    )

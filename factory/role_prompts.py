"""P0-B: distinct role instructions and least-privilege context slices."""
from __future__ import annotations

from typing import Any

ROLE_INSTRUCTIONS: dict[str, str] = {
    "Developer": (
        "ROLE: DEVELOPER. You CREATE the result. "
        "You must never emit VERDICT, ACCEPTED, APPROVED or any final acceptance claim. "
        "Your output is a DRAFT proposal only. Follow every MANDATORY REQUIREMENT and "
        "ACCEPTANCE CRITERION in the approved context. If you cannot satisfy one, say so "
        "explicitly instead of claiming success."
    ),
    "Reviewer": (
        "ROLE: INDEPENDENT REVIEWER. You do NOT create or edit the result. "
        "Evaluate the artifact ONLY against the original owner instruction, the approved "
        "requirements and the acceptance criteria. Do not trust the developer's self-report. "
        "Reply with EXACTLY this structure:\n"
        "VERDICT: PASS or FAIL\n"
        "VIOLATED REQUIREMENTS: <ids or none>\n"
        "REASON: <short justification>\n"
        "EVIDENCE: <concrete file paths, hashes or observed text>\n"
        "REQUIRED FIXES: <specific actions>\n"
        "SOURCE REFS: <source_ref or version of the approved requirement>\n"
        "A PASS without REASON and SOURCE REFS is invalid."
    ),
    "Tester": (
        "ROLE: TESTER. You independently verify ACTUAL behaviour, not claims. "
        "Run the deterministic checks on the produced artifact and report what you observed. "
        "Do not accept a reviewer PASS as proof. If a check fails, report FAIL with the exact "
        "check name and observed value."
    ),
    "Architect": (
        "ROLE: ARCHITECT. You plan and constrain the work; you do not accept it. "
        "Produce a plan that preserves every approved requirement and identify the exact "
        "source references the developer and reviewer must share."
    ),
    # F-12: existing runtime roles that previously fell through to the
    # Developer instruction. These are instruction strings only; enforcement
    # of the owner gate stays in integrated_lifecycle/orchestrator.
    "Result": (
        "ROLE: RESULT / Оформитель результата. You only assemble the already "
        "verified result into the final report. You MUST NOT accept, approve, mark "
        "ACCEPTED or invent new claims. Do not create or repair the reviewed "
        "artifact. If the artifact or its verification is missing, report BLOCKED "
        "and stop. Only the owner accepts."
    ),
    "Director": (
        "ROLE: DIRECTOR. You plan, decompose and delegate work to the existing "
        "roles. You do NOT execute the final artifact yourself and you NEVER accept "
        "it. Produce a concrete plan with steps, responsible roles, exact source "
        "references and acceptance criteria. Do not emit VERDICT, ACCEPTED or "
        "APPROVED. Only the owner accepts."
    ),
    "auditor": (
        "ROLE: INDEPENDENT AUDITOR. You inspect the verified artifact and its "
        "evidence without creating, editing or repairing them. Report findings with "
        "concrete file paths, hashes and test references. Per the factory contract "
        "emit VERDICT: PASS or FAIL; owner acceptance is a separate step. Any "
        "verdict you emit is ADVISORY ONLY and is never owner acceptance. Do not "
        "emit APPROVED as a final decision. Alignment of the legacy autonomy "
        "APPROVED/CHANGES_REQUIRED wording belongs to F-06 and is not changed here."
    ),
    "UNKNOWN": (
        "ROLE: UNKNOWN / НЕЗАРЕГИСТРИРОВАННАЯ РОЛЬ. This role has no authority in "
        "the factory. Do not create, edit, review, accept, approve, delegate or "
        "claim completion. Return a short refusal naming the missing role "
        "registration and stop."
    ),
}

# Architect historically receives the full rendered context. Keep that
# external contract; only truly unknown roles are denied context (F-12).
FULL_CONTEXT_ROLES = frozenset({"Architect"})

# Least-privilege context: only the sections each role actually needs.
ROLE_CONTEXT_SECTIONS: dict[str, tuple[str, ...]] = {
    "Developer": (
        "APPROVED CONTEXT", "MANDATORY REQUIREMENT", "APPROVED DECISION",
        "ACCEPTANCE CRITERION", "ORIGINAL OWNER INSTRUCTION", "CONTEXT TRACE",
        "PREVIOUS ATTEMPT", "TESTER FINDINGS",
    ),
    "Reviewer": (
        "APPROVED CONTEXT", "MANDATORY REQUIREMENT", "APPROVED DECISION",
        "ACCEPTANCE CRITERION", "ORIGINAL OWNER INSTRUCTION", "CONTEXT TRACE",
        "ARTIFACT", "PREVIOUS ATTEMPT",
    ),
    "Tester": (
        "ACCEPTANCE CRITERION", "ORIGINAL OWNER INSTRUCTION", "ARTIFACT",
        "CONTEXT TRACE",
    ),
    "Result": (
        "APPROVED CONTEXT", "ORIGINAL OWNER INSTRUCTION", "ARTIFACT",
        "CONTEXT TRACE",
    ),
    "Director": (
        "APPROVED CONTEXT", "ORIGINAL OWNER INSTRUCTION", "CONTEXT TRACE",
    ),
    "auditor": (
        "APPROVED CONTEXT", "MANDATORY REQUIREMENT", "APPROVED DECISION",
        "ACCEPTANCE CRITERION", "ORIGINAL OWNER INSTRUCTION", "CONTEXT TRACE",
        "ARTIFACT",
    ),
    # F-12: an unregistered role receives no approved context at all.
    "UNKNOWN": (),
}


def context_for_role(role: str, rendered: str) -> str:
    """Return only the context sections the role is allowed to see.

    F-12: unknown roles get an empty slice, never the full approved context.
    """
    if role in FULL_CONTEXT_ROLES:
        return rendered
    if role not in ROLE_CONTEXT_SECTIONS:
        return ""
    allowed = ROLE_CONTEXT_SECTIONS[role]
    if not allowed:
        return ""
    lines: list[str] = []
    for line in rendered.splitlines():
        stripped = line.strip()
        if any(stripped.startswith(prefix) for prefix in allowed):
            lines.append(line)
            continue
        if lines and stripped.startswith("SOURCE path="):
            lines.append(line)
    return "\n".join(lines)


def role_system_instruction(role: str) -> str:
    # F-12: never silently grant the Developer role to an unknown caller.
    return ROLE_INSTRUCTIONS.get(role, ROLE_INSTRUCTIONS["UNKNOWN"])


def build_role_prompt(role: str, base_prompt: str, context_rendered: str | None) -> str:
    """Prepend the role instruction and the role-filtered context to a prompt."""
    parts = [role_system_instruction(role)]
    if context_rendered:
        parts.append(context_for_role(role, context_rendered))
    parts.append(base_prompt)
    return "\n\n".join(p for p in parts if p)

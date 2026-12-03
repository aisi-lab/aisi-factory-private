"""Shared lossless review contract for planning and completed deliverables.

Owner GO 20261129T192402Z closes principle P4 (severity on issues) and
keeps every prior guarantee:
  * lossless — all author-supplied issue fields preserved;
  * consistency — accept forbids blockers; revise requires at least one
    blocker; a reviewer returning only advisories with verdict=revise
    is a contract violation and is refused (no silent downgrade);
  * one bounded format retry; a rejection never becomes acceptance.

Severity vocabulary:
  * ``blocker``     — a substantive defect that must be fixed before
    acceptance (missing requirement, unsupported factual claim, wrong
    calculation, fake source, unauthorized action).
  * ``improvement`` — an optional, useful change that does not block;
    preserved verbatim in the record so the author can act on it later.
  * ``preference``  — reviewer style / alternative-but-equivalent
    choice; never blocks; still preserved.

A plain string issue defaults to ``blocker``.  This keeps strict
backward compatibility with any saved reviewer response and with
callers that check only for "any issues".
"""
import json


class ReviewReplyInvalid(ValueError):
    """Reviewer failed the bounded representation repair; never an acceptance."""


SEVERITIES = ("blocker", "improvement", "preference")
DEFAULT_SEVERITY = "blocker"


def _normalize_one(issue):
    """Return ``{severity, text}`` from a string or an object issue.

    Idempotent: a ``{severity, text}`` already produced by this
    function is accepted unchanged, so merging per-scope reviews that
    were themselves passed through ``normalize_review`` is safe.
    """
    if isinstance(issue, dict):
        if set(issue.keys()) == {"severity", "text"} \
                and issue.get("severity") in SEVERITIES \
                and isinstance(issue.get("text"), str) \
                and issue["text"].strip() \
                and len(issue["text"]) <= 4000:
            return {"severity": issue["severity"], "text": issue["text"]}
        if not any(isinstance(issue.get(k), str) and issue[k].strip()
                   for k in ("issue", "description", "message", "explanation")):
            raise ValueError("Structured issue requires a concrete description")
        severity = issue.get("severity", DEFAULT_SEVERITY)
        if severity not in SEVERITIES:
            raise ValueError(
                f"Issue severity must be one of {SEVERITIES}; got {severity!r}"
            )
        text = json.dumps(issue, ensure_ascii=False, sort_keys=True, allow_nan=False)
    else:
        severity = DEFAULT_SEVERITY
        text = issue
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        raise ValueError("Review issue must contain bounded nonempty text")
    return {"severity": severity, "text": text}


def normalize_review(review, *, max_issues=12):
    if not isinstance(review, dict) or review.get("verdict") not in ("accept", "revise"):
        raise ValueError("Review requires verdict accept or revise")
    raw = review.get("issues")
    if not isinstance(raw, list) or len(raw) > max_issues:
        raise ValueError(
            f"Review requires an issues array with at most {max_issues} items"
        )
    issues = [_normalize_one(item) for item in raw]
    blockers = [item for item in issues if item["severity"] == "blocker"]
    if review["verdict"] == "accept" and blockers:
        raise ValueError(
            "Accept requires no blocker issues; downgrade to revise or "
            "re-mark the issue as improvement / preference"
        )
    if review["verdict"] == "revise" and not blockers:
        raise ValueError(
            "Revise requires at least one blocker; report-only preferences "
            "or improvements must be returned under verdict accept"
        )
    return {**review, "issues": issues}


def blockers_of(review):
    """Texts of the blocker issues from a normalized review."""
    return [item["text"] for item in review.get("issues", [])
            if item.get("severity") == "blocker"]


def advisories_of(review):
    """Non-blocker issues from a normalized review, with severity kept."""
    return [item for item in review.get("issues", [])
            if item.get("severity") != "blocker"]


def request_review(call, model, messages, name, *, role, instruction, exclusions, save, emit):
    """One representation-only retry; never convert a rejection into acceptance."""
    original = list(messages)
    for attempt in range(2):
        suffix = name if attempt == 0 else name + "-format-retry"
        text, model = call(model, messages, suffix, role=role,
                           instruction=instruction, exclusions=exclusions)
        try:
            raw = text.strip()
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            return normalize_review(json.loads(raw)), model
        except (ValueError, TypeError, IndexError) as exc:
            save(suffix + "-format-error.json", {"error": str(exc)[:500], "attempt": attempt})
            if attempt:
                raise ReviewReplyInvalid("Reviewer response invalid after one format retry") from exc
            emit("director.review.format_retry", {"call": name, "reason": str(exc)[:500]})
            messages = original + [
                {"role": "assistant", "content": text},
                {"role": "user", "content":
                 "Your review failed structural validation: " + str(exc)[:500] +
                 ". Re-express the same assessment as one JSON object with verdict accept or revise "
                 "and issues as an array of concrete text discrepancies or objects with a description "
                 "and optional severity in {blocker, improvement, preference}. "
                 "Preserve your substantive verdict and all findings. Do not solve the task or change "
                 "the original request. Accept forbids blocker issues; revise requires at least one "
                 "blocker."}]

"""Bounded author rebuttal + reviewer reconsideration.

Owner GO 20261129T192402Z, principle P3 as explicit dialog:
  * before re-running a full author revision, the current author is
    given ONE bounded turn to pick between defending the delivered
    result (``rebut``) or submitting a revised result (``revise``);
  * when the author rebuts, the reviewer MUST reconsider the actual
    current answer in light of the rebuttal and declare, for every
    originally raised blocker, one of:
        * withdrawn — the blocker is retracted;
        * narrowed  — reviewer keeps a related but strictly smaller
                       issue (with new description/severity);
        * upheld    — reviewer confirms the original blocker despite
                       the rebuttal and must explain why the rebuttal
                       does not resolve it;
  * no auto-acceptance on budget exhaustion; no silent downgrade of a
    blocker to a preference.

The author-side format uses the same lossless JSON-only contract as
``review_contract.request_review``:
  {"action": "rebut",  "rebuttal":  "<<= 2000 chars, nonempty>>"}
  {"action": "revise", "revised_answer": { ... same shape as the
                                            current answer ... }}

The reviewer-side reconsideration is a normalized review in the same
shape as ``review_contract.normalize_review`` plus a ``dispositions``
array of ``{blocker_index, blocker_text, disposition, note}`` records,
one per originally-raised blocker.  The caller uses ``dispositions``
only for the journal; the authoritative acceptance decision is still
read from ``blockers_of(new_review)``.
"""
import json

from .review_contract import blockers_of, normalize_review

MAX_REBUTTAL_CHARS = 2000
DISPOSITIONS = ("withdrawn", "narrowed", "upheld")


class AuthorReplyInvalid(ValueError):
    """Author rebuttal/revision envelope failed structural validation."""


def _parse_envelope(text):
    raw = text.strip()
    if raw.startswith("```"):
        # A truncated fence (just "```" or "```json" without a body
        # and without a closing fence) would otherwise raise
        # IndexError and escape the format-retry.  Treat any shape
        # that cannot carry a JSON object as a representation
        # failure.
        parts = raw.split("\n", 1)
        if len(parts) < 2:
            raise AuthorReplyInvalid("Truncated code fence; no JSON body")
        raw = parts[1].rsplit("```", 1)[0].strip()
    if not raw:
        raise AuthorReplyInvalid("Empty envelope after fence stripping")
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise AuthorReplyInvalid("Expected a JSON object")
    action = obj.get("action")
    if action not in ("rebut", "revise"):
        raise AuthorReplyInvalid("action must be 'rebut' or 'revise'")
    if action == "rebut":
        rebuttal = obj.get("rebuttal")
        if not isinstance(rebuttal, str) or not rebuttal.strip():
            raise AuthorReplyInvalid("rebut requires a nonempty rebuttal string")
        if len(rebuttal) > MAX_REBUTTAL_CHARS:
            raise AuthorReplyInvalid(
                f"rebuttal must be at most {MAX_REBUTTAL_CHARS} characters"
            )
        if "revised_answer" in obj:
            raise AuthorReplyInvalid(
                "rebut must not carry a revised_answer; choose one action"
            )
        return {"action": "rebut", "rebuttal": rebuttal.strip()}
    revised = obj.get("revised_answer")
    if not isinstance(revised, dict) or not revised:
        raise AuthorReplyInvalid("revise requires a nonempty revised_answer object")
    if "rebuttal" in obj:
        raise AuthorReplyInvalid(
            "revise must not carry a rebuttal field; choose one action"
        )
    return {"action": "revise", "revised_answer": revised}


def request_rebuttal_or_revision(call, author_model, messages, name, *,
                                   role, instruction, exclusions, save, emit):
    """One format-retry; rejection never becomes acceptance.

    Returns ``(envelope, author_model_used)`` where envelope is one of
    ``{"action":"rebut", ...}`` or ``{"action":"revise", ...}``.
    Raises :class:`AuthorReplyInvalid` after the single format retry
    fails.  Callers treat the ensuing ValueError as "rebuttal absent";
    the review verdict stands.
    """
    original = list(messages)
    for attempt in range(2):
        suffix = name if attempt == 0 else name + "-format-retry"
        text, author_model = call(author_model, messages, suffix, role=role,
                                    instruction=instruction, exclusions=exclusions)
        try:
            envelope = _parse_envelope(text)
            return envelope, author_model
        except (AuthorReplyInvalid, ValueError, TypeError, IndexError) as exc:
            save(suffix + "-format-error.json", {"error": str(exc)[:500], "attempt": attempt})
            if attempt:
                raise AuthorReplyInvalid(
                    "Author rebuttal envelope invalid after one format retry"
                ) from exc
            emit("director.rebuttal.format_retry", {"call": name, "reason": str(exc)[:500]})
            messages = original + [
                {"role": "assistant", "content": text},
                {"role": "user", "content":
                 "Your reply failed structural validation: " + str(exc)[:500] +
                 ". Re-express it as ONE JSON object: "
                 "{\"action\":\"rebut\",\"rebuttal\":\"...<=2000 chars nonempty\"} "
                 "or {\"action\":\"revise\",\"revised_answer\":{...}}. "
                 "Do not combine the two forms.  Do not change the original request."},
            ]


def _normalize_dispositions(raw, blockers):
    if not isinstance(raw, list):
        raise ValueError("dispositions must be an array")
    if len(raw) != len(blockers):
        raise ValueError(
            f"dispositions must have exactly {len(blockers)} entries, "
            f"one per originally-raised blocker"
        )
    out = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError("every disposition must be an object")
        disposition = item.get("disposition")
        if disposition not in DISPOSITIONS:
            raise ValueError(
                f"disposition[{index}] must be one of {DISPOSITIONS}; "
                f"got {disposition!r}"
            )
        note = item.get("note", "")
        if not isinstance(note, str) or len(note) > 2000:
            raise ValueError(
                f"disposition[{index}] note must be a bounded string "
                f"(<= 2000 chars)"
            )
        if disposition == "upheld" and not note.strip():
            raise ValueError(
                f"disposition[{index}] upheld requires a note explaining "
                f"why the rebuttal does not resolve it"
            )
        out.append({
            "blocker_index": index,
            "blocker_text": blockers[index],
            "disposition": disposition,
            "note": note,
        })
    return out


def _enforce_disposition_consistency(review, dispositions):
    """Structural cross-check between the new verdict and the per-
    blocker dispositions.  The checks are rule-level, not semantic:
    they refuse machine-contract contradictions, not variations of
    wording.

    * ``upheld``: reviewer confirms the original blocker in the face of
      the rebuttal.  Must appear as at least one blocker in the new
      issues; ``upheld`` is incompatible with ``verdict=accept``.
    * ``narrowed``: reviewer keeps a strictly smaller related concern.
      The surviving concern MAY land as a blocker or as an advisory.
      Narrowed-to-advisory is an owner-required downgrade path (owner
      GO follow-up 20261129T195956Z / 20261129T200451Z: suggestions
      must not block).  Only the ``upheld`` + accept pair is refused.
    * ``withdrawn``: fully retracted.  The same text may return as an
      advisory (explicit downgrade); it cannot return as a blocker
      verbatim.  Structural text match only; the reviewer remains free
      to raise a genuinely different new blocker.
    """
    from .review_contract import blockers_of  # local to avoid cycles

    upheld = [d for d in dispositions if d["disposition"] == "upheld"]
    if upheld and review["verdict"] == "accept":
        raise ValueError(
            "accept is incompatible with upheld disposition: "
            f"{len(upheld)} original blocker(s) remain upheld"
        )
    if upheld and not blockers_of(review):
        raise ValueError(
            "an upheld disposition requires at least one blocker in the "
            "revised issues list"
        )
    # A silent re-raise is only a contradiction when the same text comes
    # back as a BLOCKER after being withdrawn.  An explicit downgrade to
    # improvement or preference is allowed and owner-required.
    withdrawn_texts = {d["blocker_text"] for d in dispositions
                        if d["disposition"] == "withdrawn"}
    if withdrawn_texts:
        for item in review.get("issues", []):
            if item["severity"] == "blocker" and item["text"] in withdrawn_texts:
                raise ValueError(
                    "withdrawn blocker re-raised verbatim as a blocker; "
                    "a retraction cannot be silently re-raised at the "
                    "same severity.  Downgrade to improvement or "
                    "preference is allowed."
                )


def reconsider_review(call, reviewer_model, messages, name, *, role,
                       instruction, exclusions, save, emit, original_blockers,
                       max_issues=36):
    """Reviewer re-evaluates the actual result + rebuttal.

    Expects a JSON object of shape
        {"verdict": "accept"|"revise",
         "issues":  [... same shape as normalize_review ...],
         "dispositions": [{disposition, note}, ...  one per blocker]}
    Returns ``(normalized_review, dispositions, reviewer_model_used)``.

    ``max_issues`` defaults to 36 to match the aggregate contract of
    the three-scope final review so a wide reconsideration is not
    silently refused on form.

    ``dispositions`` is a parallel array to ``original_blockers``; the
    caller stores it in the journal but reads acceptance from
    ``blockers_of(normalized_review)``.  Machine-contract
    contradictions (``upheld``+accept, silent echo of a withdrawn
    blocker) are refused here; they are not variations of wording.
    """
    original = list(messages)
    for attempt in range(2):
        suffix = name if attempt == 0 else name + "-format-retry"
        text, reviewer_model = call(reviewer_model, messages, suffix, role=role,
                                      instruction=instruction, exclusions=exclusions)
        try:
            raw = text.strip()
            if raw.startswith("```"):
                raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                raise ValueError("Reconsideration must be a JSON object")
            dispositions = _normalize_dispositions(
                obj.get("dispositions"), original_blockers)
            review = normalize_review({"verdict": obj.get("verdict"),
                                         "issues": obj.get("issues", [])},
                                        max_issues=max_issues)
            _enforce_disposition_consistency(review, dispositions)
            return review, dispositions, reviewer_model
        except (ValueError, TypeError, IndexError) as exc:
            save(suffix + "-format-error.json", {"error": str(exc)[:500], "attempt": attempt})
            if attempt:
                raise ValueError(
                    "Reviewer reconsideration invalid after one format retry"
                ) from exc
            emit("director.reconsider.format_retry",
                 {"call": name, "reason": str(exc)[:500]})
            messages = original + [
                {"role": "assistant", "content": text},
                {"role": "user", "content":
                 "Your reconsideration failed structural validation: " + str(exc)[:500] +
                 ". Return ONE JSON object: verdict (accept|revise), "
                 "issues (same contract as a normal review, severity "
                 "in {blocker, improvement, preference}), and "
                 "dispositions — exactly one entry per originally-raised "
                 "blocker with disposition in {withdrawn, narrowed, "
                 "upheld} and a short note (required when upheld). "
                 "Do not solve the task or change the original request."},
            ]

"""Open dialog with the director: questions get a quick answer, only real work becomes a job.

One short call to a cheap capable model decides whether the owner's message is
a new piece of work ("task") or a question/remark about the factory or its
current and past jobs ("answer"). Answers come from what the factory already
knows about this chat's jobs (plan, steps, models and reasons, spend), so a
question like "why 8 steps?" never starts a whole new job.
"""

from __future__ import annotations

import json
import re

from . import circuit_activity, model_skills

PROMPT = (
    "You are the AI director of AISI Factory talking with its owner in a work chat. "
    "Decide what the owner's latest message is.\n"
    "- \"task\": the owner asks the factory to produce or do new work (write, research, build, draw, "
    "analyse files, change or extend the deliverable of a job). When unsure whether it is work, choose task.\n"
    "- \"answer\": a question, remark, greeting or request for explanation about the factory, about how a "
    "current or past job is going, why it was planned or staffed that way, what it costs, what is left.\n"
    "For \"answer\" reply in Russian in 2-6 short sentences, concretely; name steps by their Russian role and meaning, "
    "never by internal step ids; round money to cents ($0.04). Reply as the director, using ONLY the facts in "
    "factory_context (plan summary, steps, their dependencies, models and the director's reasons, status, "
    "spend). If a fact is not there, say you do not know it. Never invent progress, results or numbers. "
    "Mention that the owner can press «■ Стоп» only if they ask how to stop.\n"
    "Return only JSON: {\"kind\": \"task\" | \"answer\", \"answer\": \"text for the owner, empty for task\"}."
)


def _jobs(service, conversation_id, limit=3):
    records = [r for r in circuit_activity.records(service) if r.get("conversation_id") == conversation_id]
    records.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    out = []
    for r in records[:limit]:
        plan = {}
        try:
            plan = json.loads((service.root / "artifacts" / r["task_id"] / "plan.json").read_text())
        except (OSError, ValueError, KeyError):
            pass
        steps = [{"step": sid, "role": s.get("role"), "status": s.get("status"), "model": s.get("model"),
                  "depends_on": s.get("depends_on"), "why_this_model": (s.get("reason") or "")[:300],
                  "cost_usd": s.get("cost_usd")} for sid, s in (r.get("steps") or {}).items()]
        out.append({"task": (r.get("title") or "")[:400], "status": r.get("status"),
                    "now": r.get("operation"), "director_model": r.get("model"),
                    "spent_usd": r.get("cost_usd"), "updated_at": r.get("updated_at"),
                    "plan_summary": (plan.get("summary") or "")[:1500], "steps": steps,
                    "note": "steps whose dependencies are all finished run at the same time (up to 3 in parallel); a step waits only for the steps listed in its depends_on"})
    return out


def pick_model(catalogue, skills, paid):
    models = pick_models(catalogue, skills, paid)
    return models[0] if models else None


def pick_models(catalogue, skills, paid, n=3):
    """Cheapest models with a solid general score; free ones only if no paid models are allowed."""
    scored = []
    for mid, profile in catalogue.items():
        ii = model_skills.summary(skills, mid).get("intelligence")
        if ii is None or ii < 30:
            continue
        price = float((profile.get("pricing") or {}).get("prompt") or 0)
        free = price == 0
        if paid and free:
            continue  # free models queue for minutes; a chat answer must be quick
        scored.append((price, -ii, mid))
    scored.sort()
    out = []
    for _, _, mid in scored:
        if mid.split("/")[0] not in {m.split("/")[0] for m in out}:
            out.append(mid)  # different providers: one rate limit does not block all
        if len(out) == n:
            break
    return out


def classify_and_answer(circuit, service, conversation_id, text, history):
    """{'kind': 'task'|'answer', 'answer': str, 'model': str, 'cost_usd': float} or None on any failure."""
    from .director_circuit import approved_catalogue, call_quote, reasoning_allocation
    catalogue = approved_catalogue(circuit.fetch("https://openrouter.ai/api/v1/models"), circuit.paid_executors)
    models = pick_models(catalogue, model_skills.load(circuit.root), circuit.paid_executors)
    if not models:
        return None
    context = {"jobs_in_this_chat": _jobs(service, conversation_id),
               "recent_chat": [{"who": m.get("role"), "text": (m.get("text") or "")[:500]} for m in history[-6:]]}
    messages = [{"role": "system", "content": PROMPT},
                {"role": "user", "content": json.dumps({"factory_context": context, "owner_message": text},
                                                       ensure_ascii=False)}]
    response, model = None, None
    for candidate in models:
        profile, limit = catalogue[candidate], 1500
        quote, _ = call_quote(profile, messages, limit)
        reservation = circuit.ledger.reserve(quote, "dialog") if circuit.paid_executors else None
        payload = {"model": candidate, "messages": messages, "max_tokens": limit, "stream": False,
                   "provider": {"allow_fallbacks": False}}
        allocation = reasoning_allocation(profile, limit, "low")
        if allocation is not None:
            payload["reasoning"] = allocation
        try:
            response = circuit.fetch("https://openrouter.ai/api/v1/chat/completions", payload, circuit.openrouter_key)
        except Exception as exc:
            if "Остановлено" in str(exc) or type(exc).__name__ == "CircuitBlocked" and "лимит" in str(exc).lower():
                raise
            continue
        if reservation is not None:
            circuit.ledger.settle(reservation, response)
        model = candidate
        break
    if response is None:
        return None
    content = ((response.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    match = re.search(r"\{.*\}", content, re.S)
    try:
        data = json.loads(match.group(0)) if match else {}
    except ValueError:
        data = {}
    kind = data.get("kind")
    answer = str(data.get("answer") or "").strip()
    if kind not in ("task", "answer") or (kind == "answer" and not answer):
        return None
    return {"kind": kind, "answer": answer[:4000], "model": model,
            "cost_usd": float((response.get("usage") or {}).get("cost") or 0)}

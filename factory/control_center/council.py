"""Council of models («Совет моделей»): independent answers, then a judge's decision.

Members: 3 models from different providers that pass the reviewer floor, cheapest
first (or the owner's reviewer models). Judge: the cheapest model passing the
acceptor floor that is not a member. Every call is priced, reserved and settled in
the shared spend ledger; every answer and the decision are saved and emitted.
"""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor

from . import model_skills
from .actor import bind

MEMBER_PROMPT = ("You are one independent member of the AISI Factory model council. Answer the owner's question "
                 "on its merits, without knowing the other members' answers. Be concrete. Reply in the owner's "
                 "language with one JSON object: {\"position\": short answer, \"reasons\": [up to 4 short reasons], "
                 "\"risks\": [up to 2], \"confidence\": number 0..1}.")
JUDGE_PROMPT = ("You are the judge of the AISI Factory model council. You receive the owner's question and the "
                "members' independent answers. Weigh the arguments, not the number of votes alone. Reply in the "
                "owner's language with one JSON object: {\"decision\": the decision, \"tally\": e.g. \"2 из 3\", "
                "\"why\": 1-3 sentences, \"dissent\": the strongest objection that remains, or \"\"}.")


def provider(model_id):
    return model_id.split("/", 1)[0]


def pick(catalogue, skills, owner_members=None, size=3):
    """Members from different providers passing the reviewer floor, cheapest first; then a judge."""
    def price(m):
        return float((catalogue[m].get("pricing") or {}).get("prompt") or 0)
    usable = lambda m: m in catalogue and not m.endswith(":batch")
    pool = sorted((m for m in catalogue if usable(m) and model_skills.check("reviewer", m, skills)[0]), key=price)
    judges = sorted((m for m in catalogue if usable(m) and model_skills.check("acceptor", m, skills)[0]
                     and m not in (owner_members or [])), key=price)
    # The judge is chosen first so that a small pool still yields a council of at least two members.
    for judge in judges or [None]:
        members, used = [], set()
        for m in list(owner_members or []) + pool:
            if usable(m) and m != judge and provider(m) not in used and len(members) < size:
                members.append(m); used.add(provider(m))
        if judge and len(members) >= 2:
            return members, judge
    raise ValueError("Не хватает моделей, проходящих планку, для совета")


def _json(text):
    match = re.search(r"\{.*\}", text or "", re.S)
    try:
        return json.loads(match.group(0)) if match else {}
    except ValueError:
        return {}


def run(circuit, question, folder, emit, *, owner_members=None, context=None):
    """Convene the council. Returns {members:[...], judge:{...}, cost_usd}."""
    from .director_circuit import approved_catalogue, call_quote, CircuitBlocked
    folder.mkdir(parents=True, exist_ok=True)
    save = lambda name, data: (folder / name).write_text(json.dumps(data, ensure_ascii=False, indent=1))
    catalogue = approved_catalogue(circuit.fetch("https://openrouter.ai/api/v1/models"), circuit.paid_executors)
    skills = model_skills.load(circuit.root)
    members, judge = pick(catalogue, skills, owner_members)
    emit("council.convened", {"question": question[:500], "members": members, "judge": judge})
    total = [0.0]

    def ask(model, messages, name, limit=4000):
        from .director_circuit import reasoning_allocation
        profile = catalogue[model]
        top = (profile.get("top_provider") or {}).get("max_completion_tokens")
        limit = min(limit, top) if isinstance(top, int) and top > 0 else limit
        quote, _ = call_quote(profile, messages, limit)
        reservation = circuit.ledger.reserve(quote, "council") if circuit.paid_executors else None
        payload = {"model": model, "messages": messages, "max_tokens": limit, "stream": False,
                   "provider": {"allow_fallbacks": False}}
        allocation = reasoning_allocation(profile, limit)
        if allocation is not None:
            payload["reasoning"] = allocation
        save(name + "-request.json", payload)
        response = circuit.fetch("https://openrouter.ai/api/v1/chat/completions", payload, circuit.openrouter_key)
        save(name + "-response.json", response)
        if reservation is not None:
            circuit.ledger.settle(reservation, response)
        cost = float((response.get("usage") or {}).get("cost") or 0)
        total[0] += cost
        choice = (response.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        if choice.get("finish_reason") == "length" and not _json(text) and limit < 8000 and not name.endswith("-retry"):
            # Reasoning models can spend the answer budget on thinking: one retry with more room.
            more_text, more_cost = ask(model, messages, name + "-retry", limit=8000)
            return more_text, cost + more_cost
        return text, cost

    language = "Russian" if re.search(r"[А-Яа-яЁё]", question) else "the language of the question"
    must = " Write every human-readable field strictly in " + language + "."
    # Facts the factory knows about models named in the question: price and public scores.
    lowered = question.lower()
    named = {m: {"price_per_1M_input": round(float((catalogue[m].get("pricing") or {}).get("prompt") or 0) * 1e6, 4),
                 "price_per_1M_output": round(float((catalogue[m].get("pricing") or {}).get("completion") or 0) * 1e6, 4),
                 "scores": model_skills.summary(skills, m)}
             for m in catalogue if m.split("/")[-1].split(":")[0].lower() in lowered}
    base = [{"role": "system", "content": MEMBER_PROMPT + must},
            {"role": "user", "content": json.dumps({"question": question, "project_context": context or "",
                                                    "factory_model_facts": named}, ensure_ascii=False)}]

    def member(model):
        try:
            text, cost = ask(model, base, "member-" + re.sub(r"[^A-Za-z0-9_-]", "-", model)[:60])
            answer = _json(text) or {"position": text.strip()[:800], "reasons": [], "confidence": None}
            item = {"model": model, "cost_usd": cost, **{k: answer.get(k) for k in ("position", "reasons", "risks", "confidence")}}
        except Exception as exc:
            item = {"model": model, "error": type(exc).__name__}
        emit("council.member.answered", item)
        return item

    with ThreadPoolExecutor(max_workers=len(members)) as pool:
        # bind(): each member call is charged to the account that convened the council.
        answers = [f.result() for f in [pool.submit(bind(member), m) for m in members]]
    usable = [a for a in answers if a.get("position")]
    if len(usable) < 2:
        raise CircuitBlocked("Совет не собрал хотя бы два ответа")
    judge_messages = [{"role": "system", "content": JUDGE_PROMPT + must},
                      {"role": "user", "content": json.dumps({"question": question, "answers": [
                          {"member": i + 1, "position": a["position"], "reasons": a.get("reasons"),
                           "confidence": a.get("confidence")} for i, a in enumerate(usable)]}, ensure_ascii=False)}]
    text, cost = ask(judge, judge_messages, "judge")
    verdict = _json(text) or {"decision": text.strip()[:800]}
    result = {"question": question, "members": answers,
              "judge": {"model": judge, "cost_usd": cost, **{k: verdict.get(k) for k in ("decision", "tally", "why", "dissent")}},
              "cost_usd": round(total[0], 6)}
    save("council.json", result)
    emit("council.decided", {"judge": judge, "decision": str(result["judge"].get("decision"))[:600],
                             "tally": result["judge"].get("tally"), "cost_usd": result["cost_usd"]})
    return result


def report(result):
    """Chat message text for the owner."""
    lines = ["**Совет моделей**", "", "Вопрос: " + result["question"], ""]
    for i, a in enumerate(result["members"], 1):
        if a.get("error"):
            lines.append(str(i) + ". `" + a["model"] + "` — не ответил (" + a["error"] + ")")
            continue
        conf = a.get("confidence")
        lines.append(str(i) + ". `" + a["model"] + "`: **" + str(a.get("position")) + "**"
                     + (" (уверенность " + str(round(float(conf) * 100)) + "%)" if isinstance(conf, (int, float)) else ""))
        for r in (a.get("reasons") or [])[:4]:
            lines.append("   - " + str(r))
    j = result["judge"]
    lines += ["", "**Решение судьи** (`" + j["model"] + "`" + (", " + str(j.get("tally")) if j.get("tally") else "") + "): " + str(j.get("decision"))]
    if j.get("why"):
        lines.append(str(j["why"]))
    if j.get("dissent"):
        lines.append("Особое мнение: " + str(j["dissent"]))
    lines += ["", "Стоимость совета: $" + ("%.4f" % result["cost_usd"])]
    return "\n".join(lines)

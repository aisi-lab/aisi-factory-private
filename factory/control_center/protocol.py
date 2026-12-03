"""Project protocol: the director's decisions in plain Russian, in time order.

Read-only view over the factory event log (no new state). Every line says who
decided, what, why and at what price; rule violations and failures are marked.
"""
from __future__ import annotations

import json
from datetime import datetime

SKIP = {"director.model.started", "director.tool.completed", "director.tool.reused",
        "director.workload.assessed", "director.models.assessed", "director.response.retry",
        "director.plan.semantic_reviewed"}

SOURCE = {"owner": "твой выбор", "director": "выбор директора", "jev_fallback": "запасной выбор (JEV)",
          "factory": "фабрика", "owner_fallback": "временная замена твоей модели"}

FAILURE = {"empty_final_answer": "пустой ответ", 404: "модель не найдена", 429: "лимит запросов",
           502: "ошибка провайдера", 503: "провайдер недоступен", 504: "провайдер не ответил вовремя"}


def _usd(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return "$" + (("%.4f" % v) if v < 0.01 else ("%.2f" % v))


def _who(d):
    return d.get("role") or d.get("step_id") or "директор"


def line(kind, d, step_costs):
    """(level, text) or None. level: info | ok | warn | bad."""
    if kind == "director.plan.ready":
        steps = d.get("steps") or []
        return "info", "План: " + str(len(steps)) + " шаг(ов) — " + "; ".join(
            (s.get("role") or "") + (" [" + s["factory_role"] + "]" if s.get("factory_role") else "") for s in steps)[:600]
    if kind == "director.model.selected":
        text = _who(d) + ": " + str(d.get("selected")) + " — " + SOURCE.get(d.get("selection_source"), d.get("selection_source") or "выбор")
        if d.get("reason"):
            text += ". Почему: " + str(d["reason"])[:300]
        level = "warn" if d.get("selection_source") in ("jev_fallback", "owner_fallback") else "info"
        if "ниже планки" in str(d.get("reason", "")):
            level = "bad"
        return level, text
    if kind == "director.model.below_floor":
        return "bad", "Отклонено правилом: " + str(d.get("model")) + " ниже планки роли «" + str(d.get("factory_role")) + "» (" + str(d.get("reason")) + ")"
    if kind == "director.model.unavailable":
        why = FAILURE.get(d.get("reason")) or FAILURE.get(d.get("http_status")) or str(d.get("reason") or d.get("http_status") or "сбой")
        return "bad", "Сбой модели " + str(d.get("model")) + " (" + _who(d) + "): " + why + " — переход к следующей"
    if kind == "director.handoff":
        kb = lambda v: str(round((v or 0) / 1024)) + " КБ"
        return "info", ("Шаг " + str(d.get("step_id")) + ": работу продолжает " + str(d.get("to_model")) +
                        (" вместо " + str(d.get("from_model")) if d.get("from_model") else "") +
                        " по записке шага (" + kb(d.get("handoff_bytes")) + " вместо " + kb(d.get("transcript_bytes")) + " переписки)")
    if kind == "director.model.pinned_retry":
        return "warn", "Твоя модель " + str(d.get("model")) + " ошиблась — даём ещё одну попытку"
    if kind == "director.model.pinned_fallback":
        return "bad", "Твоя модель " + str(d.get("pinned")) + " не справилась дважды → временная замена " + str(d.get("replacement")) + " (самая дешёвая из проходящих планку)"
    if kind == "director.model.repick_requested":
        return "warn", "Модели шага не справились (" + ", ".join(d.get("failed") or []) + ") — директор выбирает замену"
    if kind == "director.model.repicked":
        return "info", "Директор выбрал замену: " + " → ".join(d.get("models") or []) + (". " + str(d.get("reason")) if d.get("reason") else "")
    if kind == "director.model.repick_failed":
        return "bad", "Директор не смог выбрать замену — сработает запасной выбор"
    if kind == "director.model.owner_role_exhausted":
        return "warn", "Твоя модель на роль «" + str(d.get("factory_role")) + "» сейчас не подходит (" + ", ".join(d.get("models") or []) + ": занята как директор, упала или недоступна) — выбор директора"
    if kind == "director.model.assignment_exhausted":
        return "warn", "Все предложенные директором модели шага недоступны: " + ", ".join(d.get("models") or [])
    if kind == "director.image.selected":
        return "info", "Генератор картинки: " + str(d.get("model")) + ", не дороже " + str(_usd(d.get("reserved_upper_usd"))) + ". Почему: " + str(d.get("reason", ""))[:400]
    if kind == "director.image.generated":
        return "ok", "Картинка готова: " + str(d.get("model")) + ", стоимость " + str(_usd((d.get("usage") or {}).get("cost")))
    if kind == "director.image.refused":
        return "bad", "Картинка отклонена правилом: " + str(d.get("model")) + " до " + str(_usd(d.get("upper_usd"))) + " — выше лимита " + str(_usd(d.get("limit_usd")))
    if kind == "director.step.started":
        return "info", "Начат шаг: " + _who(d) + (" (параллельно: " + str(d["parallel"]) + ")" if (d.get("parallel") or 0) > 1 else "")
    if kind == "director.step.completed":
        cost = step_costs.get(d.get("step_id"))
        return "ok", "Шаг готов: " + _who(d) + " — " + str(d.get("model")) + (" · " + _usd(cost) if cost is not None else "")
    if kind == "director.plan.reviewed":
        decision = d.get("decision") or d.get("verdict")
        names = {"accept": "принят", "redundant": "лишние роли или шаги", "unsupported_claims": "непроверенные утверждения",
                 "missing_requirement": "упущено требование", "changed_deliverable": "изменён результат",
                 "wrong_language": "не тот язык", "invalid_model_delegation": "неверно указано, кто выбирает исполнителей"}
        text = "Проверка плана (попытка " + str((d.get("attempt") or 0) + 1) + "): " + names.get(decision, str(decision or "выполнена"))
        if d.get("confidence") is not None:
            text += ", уверенность " + str(round(float(d["confidence"]) * 100)) + "%"
        return ("ok" if decision == "accept" else "warn"), text
    if kind == "director.review.accepted":
        return "ok", "Независимая проверка результата: принято"
    if kind == "chat.director.result_ready":
        return "ok", "Результат доставлен в чат"
    if kind == "chat.director.blocked":
        return "bad", "Задача остановлена: " + str(d.get("reason"))[:400]
    if kind == "council.convened":
        return "info", "Совет созван: " + ", ".join(d.get("members") or []) + "; судья " + str(d.get("judge"))
    if kind == "council.member.answered":
        if d.get("error"):
            return "bad", "Член совета " + str(d.get("model")) + " не ответил (" + str(d["error"]) + ")"
        return "info", str(d.get("model")) + ": " + str(d.get("position"))[:300] + (" · " + _usd(d.get("cost_usd")) if d.get("cost_usd") is not None else "")
    if kind == "council.decided":
        return "ok", "Решение судьи " + str(d.get("judge")) + (" (" + str(d.get("tally")) + ")" if d.get("tally") else "") + ": " + str(d.get("decision"))[:400]
    if kind == "director.skills.refreshed":
        return "info", "Обновлены оценки моделей из публичных рейтингов (" + str(d.get("models")) + " моделей)"
    if kind == "director.skills.refresh_failed":
        return "warn", "Не удалось обновить оценки моделей — использованы прежние"
    return None


def entries(service, conversation_id, limit=800):
    from .circuit_activity import records
    tasks = [r for r in records(service) if r.get("conversation_id") == conversation_id]
    titles = {r["task_id"]: r.get("title", "") for r in tasks}
    totals = {r["task_id"]: r.get("cost_usd") for r in tasks}
    if not titles:
        return []
    marks = ",".join("?" * len(titles))
    with service.factory.db.connect() as conn:
        rows = conn.execute("SELECT task_id, event_type, detail, timestamp FROM events WHERE task_id IN (" + marks + ") "
                            "ORDER BY event_id", list(titles)).fetchall()
    step_costs = {}
    for row in rows:
        if row["event_type"] == "director.model.responded":
            d = json.loads(row["detail"] or "{}")
            sid = str(d.get("step_id") or "")
            base = sid.rsplit("-", 1)[0] if sid.rsplit("-", 1)[-1].isdigit() else sid
            try:
                step_costs[base] = step_costs.get(base, 0) + float(d.get("cost") or 0)
            except (TypeError, ValueError):
                pass
    out = []
    for row in rows:
        kind = row["event_type"]
        if kind in SKIP or kind == "director.model.responded":
            continue
        d = json.loads(row["detail"] or "{}")
        made = line(kind, d, step_costs)
        if made:
            level, text = made
            out.append({"task_id": row["task_id"], "task": titles[row["task_id"]][:120], "at": row["timestamp"],
                        "level": level, "text": text, "kind": kind})
    for tid, total in totals.items():
        if total is not None and any(e["task_id"] == tid for e in out):
            last = max(i for i, e in enumerate(out) if e["task_id"] == tid)
            out.insert(last + 1, {"task_id": tid, "task": titles[tid][:120], "at": out[last]["at"], "level": "info",
                                  "text": "Итого по задаче: " + _usd(total), "kind": "total"})
    return out[-limit:]


def markdown(service, conversation_id, title):
    mark = {"bad": "🔴", "warn": "🟠", "ok": "🟢", "info": "•"}
    lines = ["# Протокол проекта «" + title + "»", "", "Выгружено: " + datetime.now().strftime("%d.%m.%Y %H:%M"), ""]
    current = None
    for e in entries(service, conversation_id, limit=5000):
        if e["task_id"] != current:
            current = e["task_id"]
            lines += ["", "## " + e["task"], ""]
        lines.append("- " + e["at"][11:19] + " " + mark[e["level"]] + " " + e["text"])
    return "\n".join(lines) + "\n"

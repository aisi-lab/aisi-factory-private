"""Data for the approved package-E screens (header, right panel, event stream).

Read-only projections of what the server really has: director-activity/*.json,
the Runtime events table, chat_messages and artifacts/<task_id>/*.json.
No data means "no data" (None / connected: False), never a made-up zero.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from . import circuit_activity

CREDITS_URL = "https://openrouter.ai/api/v1/credits"
CREDITS_TTL = 60
SUBSCRIPTIONS = ("claude", "chatgpt", "kimi")
_CREDITS_LOCK = threading.Lock()


# ---------- header: what really runs on the server ----------

def runtime_status(service):
    records = circuit_activity.records(service)
    last_event_at = None
    events_seen = False
    try:
        with service.factory.db.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n, MAX(timestamp) AS at FROM events").fetchone()
        events_seen = bool(row["n"])
        last_event_at = row["at"]
    except Exception:
        events_seen = False
    for record in records:
        at = record.get("updated_at")
        if at and (last_event_at is None or at > last_event_at):
            last_event_at = at
    if not records and not events_seen:
        return {"connected": False, "jobs_running": None, "agents_working": None,
                "last_event_at": None, "state": "нет связи"}
    running = [r for r in records if r.get("status") == "RUNNING"]
    agents = set()
    for record in running:
        for role, agent in (record.get("agents") or {}).items():
            if agent.get("status") == "RUNNING":
                agents.add((record["task_id"], role))
        for step in (record.get("steps") or {}).values():
            if step.get("status") == "RUNNING":
                agents.add((record["task_id"], step.get("role")))
    return {"connected": True, "jobs_running": len(running), "agents_working": len(agents),
            "last_event_at": last_event_at, "state": "работает" if running else "простаивает",
            "jobs": [{"task_id": r["task_id"], "conversation_id": r.get("conversation_id"),
                      "title": r.get("title"), "operation": r.get("operation")} for r in running]}


# ---------- header + team tab: provider limits ----------

def _http_get_json(url, key, timeout=10):
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _openrouter_key(service):
    key = os.environ.get("FACTORY_OPENROUTER_API_KEY", "")
    if not key:
        key = getattr(getattr(service, "director_circuit", None), "openrouter_key", "") or ""
    return key


def _level(remaining, total):
    if remaining is None:
        return None
    if remaining <= 0:
        return "исчерпан"
    if total and remaining / total < 0.2:
        return "мало"
    return "норма"


def openrouter_credits(service, now=None):
    """Exact balance from OpenRouter (server-side key, 60 s cache). The key never leaves the server."""
    now = time.time() if now is None else now
    with _CREDITS_LOCK:
        cached = getattr(service, "_ui_credits_cache", None)
        if cached and now - cached[0] < CREDITS_TTL:
            return dict(cached[1], cached=True)
        key = _openrouter_key(service)
        if not key:
            result = {"provider": "openrouter", "status": "нет ключа фабрики", "accuracy": None}
        else:
            try:
                data = (_http_get_json(CREDITS_URL, key) or {}).get("data") or {}
                total = float(data["total_credits"])
                used = float(data["total_usage"])
                remaining = round(total - used, 6)
                result = {"provider": "openrouter", "status": "подключено", "accuracy": "точно",
                          "total_credits_usd": total, "total_usage_usd": used,
                          "remaining_usd": remaining, "remaining_pct": round(remaining / total * 100, 1) if total else None,
                          "level": _level(remaining, total), "source": CREDITS_URL}
            except urllib.error.HTTPError as exc:
                result = {"provider": "openrouter", "status": "ошибка провайдера", "accuracy": None,
                          "error": "HTTP " + str(exc.code)}
            except Exception as exc:
                result = {"provider": "openrouter", "status": "ошибка провайдера", "accuracy": None,
                          "error": type(exc).__name__}
        result["checked_at"] = datetime.fromtimestamp(now, timezone.utc).isoformat()
        service._ui_credits_cache = (now, result)
        return dict(result, cached=False)


def _is_free(model):
    return isinstance(model, str) and model.endswith(":free")


def _free_model_of(kind, detail):
    """The free model a recorded call went to, or None (each provider request counts once)."""
    if kind == "director.model.responded":
        model = detail.get("requested_model") or detail.get("served_model")
    elif kind in ("director.model.unavailable", "council.member.answered"):
        model = detail.get("model")
    elif kind == "council.decided":
        model = detail.get("judge")
    else:
        return None
    return model if _is_free(model) else None


def free_usage(service, now=None):
    """Own count of free-model requests in the current UTC day — an estimate, the provider gives no remainder."""
    now = datetime.now(timezone.utc) if now is None else now
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    by_model = {}
    with service.factory.db.connect() as conn:
        rows = conn.execute(
            "SELECT event_type, detail FROM events WHERE timestamp >= ? AND event_type IN "
            "('director.model.responded','director.model.unavailable','council.member.answered','council.decided')",
            (day.isoformat(),)).fetchall()
    for row in rows:
        try:
            detail = json.loads(row["detail"] or "{}")
        except ValueError:
            continue
        model = _free_model_of(row["event_type"], detail)
        if model:
            by_model[model] = by_model.get(model, 0) + 1
    return {"provider": "openrouter-free", "status": "подключено", "accuracy": "оценка",
            "requests_today": sum(by_model.values()), "by_model": by_model,
            "window": "сутки UTC", "since": day.isoformat(), "resets_at": (day + timedelta(days=1)).isoformat(),
            "note": "Фабрика считает свои запросы к :free моделям; провайдер остаток не отдаёт."}


def provider_limits(service):
    credits = openrouter_credits(service)
    free = free_usage(service)
    total = credits.get("total_credits_usd")
    if total is not None:
        # OpenRouter rule for :free models: ≥10 purchased credits → 1000 requests/day, otherwise 50.
        free["daily_limit"] = 1000 if total >= 10 else 50
        free["daily_limit_source"] = "правило OpenRouter для :free моделей по купленным кредитам"
        free["remaining_estimate"] = max(0, free["daily_limit"] - free["requests_today"])
        free["level"] = _level(free["remaining_estimate"], free["daily_limit"])
    else:
        free["daily_limit"] = None
    providers = [credits, free] + [{"provider": name, "status": "не подключено к фабрике", "accuracy": None}
                                   for name in SUBSCRIPTIONS]
    return {"providers": providers, "at": datetime.now(timezone.utc).isoformat()}


# ---------- right panel: steps and agents of one job ----------

def _record(service, task_id):
    target = circuit_activity.path(service, task_id)  # ValueError on a bad id
    if not target.is_file():
        raise KeyError(task_id)
    record = _read_json(target)
    if not isinstance(record, dict) or "status" not in record:
        raise KeyError(task_id)
    if record["status"] == "RUNNING" and record.get("boot") != circuit_activity.boot(service):
        # Same rule as circuit_activity.records(): a run from before a restart is not running.
        record.update(status="STOPPED", graph_state="BLOCKED", operation="Запуск прерван перезапуском сервера")
    if record["status"] != "RUNNING":
        for agent in (record.get("agents") or {}).values():
            agent["status"] = "IDLE"
    return record


def _step_base(steps, call):
    name = str(call)
    for prefix in ("execution-", "executor-"):
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return next((k for k in sorted(steps, key=len, reverse=True) if name == k or name.startswith(k + "-")), None)


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _usage_by_call(service, task_id, steps):
    """Token usage per step (and 'director' for plan/review/council calls) from saved provider responses."""
    folder = service.root / "artifacts" / task_id
    buckets = {}
    if not folder.is_dir():
        return buckets
    for path in sorted(folder.glob("*-response.json"), key=lambda p: p.stat().st_mtime):
        response = _read_json(path)
        if not isinstance(response, dict):
            continue
        usage = response.get("usage") or {}
        call = path.name[:-len("-response.json")]
        key = _step_base(steps, call) or "director"
        bucket = buckets.setdefault(key, {"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0,
                                          "calls": 0, "context_used_tokens": None, "served_model": None})
        details = usage.get("completion_tokens_details") or {}
        reasoning = details.get("reasoning_tokens", usage.get("reasoning_tokens"))
        for field, value in (("prompt_tokens", usage.get("prompt_tokens")),
                             ("completion_tokens", usage.get("completion_tokens")),
                             ("reasoning_tokens", reasoning)):
            if isinstance(value, (int, float)):
                bucket[field] += int(value)
        bucket["calls"] += 1
        if isinstance(usage.get("prompt_tokens"), (int, float)):
            bucket["context_used_tokens"] = int(usage["prompt_tokens"])  # the latest call holds the current context
        if response.get("model"):
            bucket["served_model"] = response["model"]
    return buckets


def _context_length(catalogue, model):
    if not model or not isinstance(catalogue, dict):
        return None
    for candidate in (model, model.removesuffix(":free"), model + ":free"):
        profile = catalogue.get(candidate)
        if isinstance(profile, dict) and isinstance(profile.get("context_length"), int):
            return profile["context_length"]
    return None


def _with_tokens(item, usage, catalogue):
    tokens = usage or {}
    item["tokens"] = {k: tokens.get(k) for k in ("prompt_tokens", "completion_tokens", "reasoning_tokens")} if usage else None
    item["token_calls"] = tokens.get("calls", 0)
    item["served_model"] = tokens.get("served_model")
    length = _context_length(catalogue, item.get("model") or tokens.get("served_model"))
    used = tokens.get("context_used_tokens")
    item["context_length"] = length
    item["context_used_tokens"] = used
    item["context_used_pct"] = round(used / length * 100, 1) if length and used is not None else None
    return item


def job_steps(service, task_id):
    record = _record(service, task_id)
    steps = record.get("steps") or {}
    usage = _usage_by_call(service, task_id, steps)
    catalogue = _read_json(service.root / "artifacts" / task_id / "catalogue.json")
    stopped = record.get("status") != "RUNNING"
    result = []
    for sid, step in steps.items():
        status = step.get("status")
        if stopped and status in ("WAITING", "RUNNING"):
            status = "STOPPED"
        item = {"step_id": sid, "role": step.get("role"), "factory_role": step.get("factory_role"),
                "instruction": step.get("instruction"), "depends_on": step.get("depends_on", []),
                "model": step.get("model"), "status": status, "replaced": bool(step.get("replaced")),
                "cost_usd": step.get("cost_usd", 0), "calls": step.get("calls", 0),
                "failures": step.get("failures", []), "director_models": step.get("director_models", []),
                "reason": step.get("reason"), "selection_source": step.get("selection_source")}
        result.append(_with_tokens(item, usage.get(sid), catalogue))
    return {"task_id": task_id, "conversation_id": record.get("conversation_id"), "status": record.get("status"),
            "title": record.get("title"), "cost_usd": record.get("cost_usd", 0), "steps": result,
            "summary": (_read_json(service.root / "artifacts" / task_id / "plan.json") or {}).get("summary"),
            "director_tokens": usage.get("director")}


def job_agents(service, task_id):
    data = job_steps(service, task_id)
    record = _record(service, task_id)
    agents = []
    observed = record.get("agents") or {}
    director = observed.get("director") or {}
    usage = data["director_tokens"]
    catalogue = _read_json(service.root / "artifacts" / task_id / "catalogue.json")
    director_item = {"agent_id": task_id + ":director", "role": "director", "factory_role": "director",
                     "step_id": None, "task": record.get("title"), "model": director.get("model") or record.get("model"),
                     "status": director.get("status") or ("RUNNING" if record.get("status") == "RUNNING" else "IDLE"),
                     "operation": record.get("operation"), "cost_usd": None}
    agents.append(_with_tokens(director_item, usage, catalogue))
    for step in data["steps"]:
        agents.append({"agent_id": task_id + ":" + step["step_id"], "role": step["role"],
                       "factory_role": step["factory_role"], "step_id": step["step_id"], "task": step["instruction"],
                       "model": step["model"], "status": step["status"], "operation": None,
                       "cost_usd": step["cost_usd"], "tokens": step["tokens"], "token_calls": step["token_calls"],
                       "served_model": step["served_model"], "context_length": step["context_length"],
                       "context_used_tokens": step["context_used_tokens"], "context_used_pct": step["context_used_pct"],
                       "limit_provider": "openrouter-free" if _is_free(step["model"]) else ("openrouter" if step["model"] else None)})
    director_model = agents[0]["model"]
    agents[0]["limit_provider"] = "openrouter-free" if _is_free(director_model) else ("openrouter" if director_model else None)
    return {"task_id": task_id, "conversation_id": data["conversation_id"], "status": data["status"], "agents": agents}


# ---------- event stream ----------

JOB_EVENTS = {
    "director.plan.ready": "job.planned",
    "chat.director.result_ready": "job.done",
    "chat.director.assignments_ready": "job.done",
    "chat.director.blocked": "job.failed",
    "director.review.escalated": "job.awaiting_owner",
    "director.plan.escalated": "job.awaiting_owner",
}
STEP_EVENTS = {
    "director.step.started": "step.started",
    "director.step.completed": "step.done",
    "director.step.restored": "step.done",
    "director.executor.reassigned": "step.replaced",
}
LIMIT_EVENTS = {"director.model.responded", "director.model.unavailable", "director.image.generated",
                "council.member.answered", "council.decided"}
_SECRET = re.compile(r"secret|token|password|credential|api_key", re.I)


def _clean(value):
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if _SECRET.search(str(k)) and not str(k).endswith("_tokens") else _clean(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def stream_type(kind, detail):
    if kind in JOB_EVENTS:
        return JOB_EVENTS[kind]
    if kind in STEP_EVENTS:
        return STEP_EVENTS[kind]
    if kind.startswith("council."):
        return kind
    if kind.startswith("director."):
        return "step.progress" if detail.get("step_id") or detail.get("role") else "job.progress"
    return None


def stream_cursor(service):
    """The current tail: a new client gets only lines written from now on."""
    with service.factory.db.connect() as conn:
        event = conn.execute("SELECT COALESCE(MAX(event_id), 0) AS n FROM events").fetchone()["n"]
    with service.store.db.connect() as conn:
        message = conn.execute("SELECT COALESCE(MAX(rowid), 0) AS n FROM chat_messages").fetchone()["n"]
    return {"e": int(event), "m": int(message)}


def parse_cursor(raw):
    match = re.fullmatch(r"(\d+):(\d+)", str(raw or "").strip())
    return {"e": int(match.group(1)), "m": int(match.group(2))} if match else None


def format_cursor(cursor):
    return "%d:%d" % (cursor["e"], cursor["m"])


def _conversation_of(service, task_id, cache):
    if not task_id:
        return None
    if task_id not in cache:
        conversation = None
        try:
            record = _read_json(circuit_activity.path(service, task_id))
            conversation = (record or {}).get("conversation_id")
        except ValueError:
            pass
        if conversation is None:
            return None  # not cached: the record may appear a moment later
        cache[task_id] = conversation
    return cache[task_id]


def stream_batch(service, conversation_id, cursor, cache=None, limit=500):
    """New chat messages and events after the cursor, as UI events. Returns (events, new_cursor)."""
    cache = {} if cache is None else cache
    out = []
    cursor = dict(cursor)
    with service.store.db.connect() as conn:
        sql = "SELECT rowid AS rid, * FROM chat_messages WHERE rowid > ?"
        args = [cursor["m"]]
        if conversation_id:
            sql += " AND conversation_id = ?"
            args.append(conversation_id)
        rows = conn.execute(sql + " ORDER BY rowid LIMIT ?", args + [limit]).fetchall()
        if len(rows) < limit:
            # Rows of other conversations are skipped too: move the cursor to the real tail.
            tail = conn.execute("SELECT COALESCE(MAX(rowid), 0) AS n FROM chat_messages").fetchone()["n"]
        else:
            tail = rows[-1]["rid"]
    for row in rows:
        message = {k: row[k] for k in row.keys() if k != "rid"}
        out.append({"type": "message.created", "conversation_id": message["conversation_id"],
                    "at": message["created_at"], "message": message})
    cursor["m"] = max(cursor["m"], int(tail))
    with service.factory.db.connect() as conn:
        rows = conn.execute("SELECT * FROM events WHERE event_id > ? ORDER BY event_id LIMIT ?",
                            (cursor["e"], limit)).fetchall()
    for row in rows:
        cursor["e"] = row["event_id"]
        try:
            detail = json.loads(row["detail"] or "{}")
        except ValueError:
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        kind = row["event_type"]
        ui_type = stream_type(kind, detail)
        if ui_type is None:
            continue
        task_id = row["task_id"] or row["correlation_id"]
        owner = detail.get("conversation_id") or _conversation_of(service, task_id, cache)
        if conversation_id and owner != conversation_id:
            continue
        base = {"event_id": row["event_id"], "task_id": task_id, "conversation_id": owner,
                "at": row["timestamp"], "actor": row["actor"], "source_type": kind}
        out.append(dict(base, type=ui_type, step_id=detail.get("step_id"), detail=_clean(detail)))
        if kind in LIMIT_EVENTS:
            model = _free_model_of(kind, detail) or detail.get("requested_model") or detail.get("model") or detail.get("judge")
            out.append(dict(base, type="limits.updated", model=model, free=_is_free(model),
                            cost_usd=detail.get("cost") if kind == "director.model.responded" else detail.get("cost_usd"),
                            refetch="/api/providers/limits"))
    return out, cursor

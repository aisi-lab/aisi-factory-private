"""Owner-owned routing settings, independent of prompts and model output."""
from __future__ import annotations

DEFAULT_SELECTION = {"director_model": None, "executor_mode": "auto",
                     "executor_model": None, "reviewer_model": None}

# Fixed factory roles. The director tags every plan step with one of them, so the
# owner's per-role model choice survives any wording the director gives a step.
FACTORY_ROLES = {
    "architect": "Архитектор", "designer": "Дизайнер", "developer": "Разработчик",
    "tester": "Тестировщик", "reviewer": "Ревьюер", "acceptor": "Приёмщик",
    "editor": "Монтажёр", "researcher": "Исследователь", "writer": "Автор текстов",
    "artist": "Художник",
}


def _model_id(mid):
    return isinstance(mid, str) and mid.strip() and len(mid) <= 200 and not any(c.isspace() for c in mid)


def normalize_role_models(value):
    """{role: [1..3 model ids]} — the owner's pinned models per factory role."""
    if value is None:
        return {}
    if not isinstance(value, dict) or set(value) - set(FACTORY_ROLES):
        raise ValueError("Unknown factory role")
    result = {}
    for role, models in value.items():
        if models in (None, []):
            continue
        if (not isinstance(models, list) or not 1 <= len(models) <= 3
                or not all(_model_id(m) for m in models) or len(set(models)) != len(models)):
            raise ValueError("Each role takes 1..3 different model IDs")
        result[role] = list(models)
    return result


def normalize_selection(value):
    if isinstance(value, dict) and "max_image_usd" in value:
        from decimal import Decimal, InvalidOperation
        raw = value["max_image_usd"]
        rest = normalize_selection({k: v for k, v in value.items() if k != "max_image_usd"})
        if raw in (None, ""):
            return rest
        try:
            limit = Decimal(str(raw))
        except InvalidOperation:
            raise ValueError("Image limit must be a number") from None
        if not Decimal("0") <= limit <= Decimal("2"):
            raise ValueError("Image limit must be $0..$2")
        return {**rest, "max_image_usd": str(limit)}
    if isinstance(value, dict) and "role_models" in value:
        roles = normalize_role_models(value["role_models"])
        rest = normalize_selection({k: v for k, v in value.items() if k != "role_models"})
        return {**rest, "role_models": roles} if roles else rest
    if not isinstance(value, dict) or set(value) - set(DEFAULT_SELECTION):
        raise ValueError("Invalid model selection settings")
    result = {**DEFAULT_SELECTION, **value}
    if result["executor_mode"] not in ("auto", "manual"):
        raise ValueError("Executor mode must be auto or manual")
    for key in ("director_model", "executor_model", "reviewer_model"):
        mid = result[key]
        if mid is not None and (not isinstance(mid, str) or not mid.strip()
                                or len(mid) > 200 or any(c.isspace() for c in mid)):
            raise ValueError("Invalid model ID")
    if result["executor_mode"] == "manual":
        if not result["executor_model"] or not result["reviewer_model"]:
            raise ValueError("Choose executor and independent reviewer models")
        if result["reviewer_model"].removesuffix(":free") in tuple(
                m.removesuffix(":free") for m in (result["executor_model"], result["director_model"]) if m):
            raise ValueError("Reviewer must differ from author models")
    return result


def pinned_model(selection, role):
    if role == "director":
        return selection["director_model"]
    if selection["executor_mode"] == "auto":
        return None
    if role in ("plan_reviewer", "result_reviewer"):
        return selection["reviewer_model"]
    return selection["executor_model"]


def delegation_quote(plan, owner_text):
    """Meaning is interpreted by the director and checked by the plan reviewer.

    Never infer permission from source pages or invent an owner quotation.
    """
    quote = plan.get("delegate_executors", "")
    if not isinstance(quote, str) or (quote and (not quote.strip() or quote not in owner_text)):
        raise ValueError("Executor delegation must quote the unchanged owner request")
    return quote

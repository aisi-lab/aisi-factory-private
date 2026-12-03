"""Independent local Model Router: selection, fallback and context persistence."""

from __future__ import annotations

from typing import Any

from .model_policy import EXTERNAL_CALLS_ENABLED, ROLE_POLICY

STATUS_RANK = {
    "UNAVAILABLE": 0,
    "REGISTERED": 1,
    "AVAILABLE": 2,
    "CONNECTED": 3,
    "TESTED": 4,
    "ACTIVE": 5,
}


class ModelRouter:
    def __init__(self, service):
        self.service = service
        self.store = service.store

    def status_map(self) -> list[dict[str, Any]]:
        result = []
        for model in self.store.list_models():
            status = model.get("connection_status") or (
                "AVAILABLE" if model["availability"] == "available" else "REGISTERED"
            )
            result.append({
                "model_id": model["model_id"],
                "provider": model["provider"],
                "kind": model["kind"],
                "availability": model["availability"],
                "status": status,
                "rank": STATUS_RANK.get(status, 0),
                "tested_at": model.get("tested_at"),
                "last_test": model.get("last_test_json"),
                "capabilities": model.get("capabilities_json"),
                "cost_input": model.get("cost_input"),
                "cost_output": model.get("cost_output"),
                "cost_confirmed": bool(model["cost_confirmed"]),
                "callable_local": model["provider"] == "ollama" and model["availability"] == "installed",
                "external_allowed": EXTERNAL_CALLS_ENABLED,
            })
        return result

    def choose(self, role: str, *, intent: str = "chat", context: dict[str, Any] | None = None,
               exclude: tuple[str, ...] = ()) -> dict[str, Any]:
        policy = ROLE_POLICY.get(role)
        if not policy:
            raise PermissionError(f"unknown role: {role}")
        route = self.store.get_route(role)
        primary = route["primary_model"] if route else policy["primary"]
        fallbacks = route["fallback_models"] if route else list(policy["fallbacks"])
        candidates = [primary] + [m for m in fallbacks if m]
        statuses = {m["model_id"]: m for m in self.status_map()}
        reasons = []
        chosen = None
        for model_id in candidates:
            if model_id in exclude:
                reasons.append(f"{model_id}: failed this request")
                continue
            info = statuses.get(model_id)
            if not info:
                reasons.append(f"{model_id}: REGISTERED but absent from registry")
                continue
            if info["provider"] != "ollama":
                reasons.append(f"{model_id}: external provider disabled")
                continue
            if not info["callable_local"]:
                reasons.append(f"{model_id}: not installed locally")
                continue
            if info["rank"] < STATUS_RANK["CONNECTED"]:
                reasons.append(f"{model_id}: status {info['status']} not connected/tested")
                continue
            chosen = model_id
            break
        if not chosen:
            raise PermissionError(f"no callable local model for role {role}: {'; '.join(reasons)}")
        snapshot = {
            "role": role,
            "intent": intent,
            "primary": primary,
            "fallbacks": fallbacks,
            "candidates": candidates,
            "rejected": reasons,
            **(context or {}),
        }
        decision = self.store.record_router_decision(
            role, chosen, "first callable local candidate" if chosen == primary else "fallback", snapshot
        )
        return {"model": chosen, "decision_id": decision["decision_id"], "reason": decision["reason"],
                "context": snapshot}

"""Night-mode free-model fallback with checkpoints and provider-limit respect."""

from __future__ import annotations

import json
import time
from typing import Any

from ..agent_runtime import AgentTaskInput, AgentTaskOutput, FreeCloudAdapter, FreeCloudError
from ..ids import new_id

FALLBACK_CHAIN = [
    "opencode/glm-5.3-flash-free",
    "opencode/deepseek-v4.1-flash-free",
    "opencode/mimo-v2.6-flash-free",
    "opencode/minimax-m3.1-flash-free",
    "opencode/hy4-flash-free",
    "opencode/longcat-2.5-free",
]

MAX_ATTEMPTS_PER_MODEL = 2
TERMINAL = {"CLOSED", "ACCEPTED", "DEAD_LETTER", "CANCELLED"}


class ProviderLimit(Exception):
    pass


class FallbackTaskAdapter:
    """Adapter facade compatible with process_claimed(); delegates execution to the fallback chain."""

    def __init__(self, executor: FallbackExecutor, sample_adapter):
        self.executor = executor
        self.sample_adapter = sample_adapter

    def build_input(self, **kwargs) -> AgentTaskInput:
        return self.sample_adapter.build_input(**kwargs)

    def execute(self, task_input: AgentTaskInput) -> AgentTaskOutput:
        return self.executor.execute(task_input)

    def accept_result(self, output: AgentTaskOutput, task):
        return self.sample_adapter.accept_result(output, task)


class FallbackExecutor:
    def __init__(self, service, *, adapter_factory=None, chain: list[str] | None = None):
        self.service = service
        self.store = service.store
        self.chain = chain or list(FALLBACK_CHAIN)
        self.factory = service.factory
        self.adapter_factory = adapter_factory or self._default_adapter

    def _default_adapter(self, model_id: str) -> FreeCloudAdapter:
        allowed = {
            m["model_id"] for m in self.store.list_models()
            if m["provider"] == "opencode"
            and "-free" in m["model_id"]
            and (m["cost_input"] in (None, 0))
            and (m["cost_output"] in (None, 0))
        }
        return FreeCloudAdapter(self.factory, model=model_id, allowed_models=allowed)

    def _task_open(self, task_id: str) -> bool:
        try:
            task = self.factory.get_task(task_id)
        except KeyError:
            return False
        return task["status"] not in TERMINAL

    def _checkpoint(self, task_id: str, model_id: str, reason: str,
                    task_input: AgentTaskInput, detail: dict[str, Any]) -> str:
        checkpoint_id = new_id("ckpt")
        self.store.save_fallback_checkpoint(
            checkpoint_id, task_id, model_id,
            {
                "reason": reason,
                "task_id": task_id,
                "correlation_id": task_input.correlation_id,
                "workspace": task_input.workspace,
                "artifact_dir": task_input.artifact_dir,
                "detail": detail,
            },
            f"fallback:{checkpoint_id}",
        )
        return checkpoint_id

    def execute(self, task_input: AgentTaskInput) -> AgentTaskOutput:
        task_id = task_input.task_id
        models = {m["model_id"]: m for m in self.store.list_models()}
        statuses = {m["model_id"]: m for m in self.service.router().status_map()}
        capabilities = {m["model_id"]: json.loads(m.get("capabilities_json") or "{}") for m in models.values()}
        last_error: Exception | None = None

        for model_id in self.chain:
            if not self._task_open(task_id):
                raise FreeCloudError("task already finished; no repeated action", scope="model")
            cooldown = self.store.provider_cooldown("opencode")
            if cooldown:
                self.store.fallback_event(task_id, model_id, 0, "provider_paused",
                                          {"until": cooldown["cooldown_until"],
                                           "retry_after_s": cooldown["retry_after_s"]})
                raise ProviderLimit(f"provider cooldown active for {cooldown['retry_after_s']}s")
            record = models.get(model_id)
            info = statuses.get(model_id)
            caps = capabilities.get(model_id, {})
            if not record or not info:
                self.store.fallback_event(task_id, model_id, 0, "skipped", {"reason": "not registered"})
                continue
            if info["status"] in {"UNAVAILABLE", "UNKNOWN", "REGISTERED", "AVAILABLE"}:
                self.store.fallback_event(task_id, model_id, 0, "skipped",
                                          {"reason": f"status {info['status']} not callable"})
                continue
            if info["status"] in {"TESTED", "ACTIVE", "CONNECTED"} and info["external_allowed"]:
                pass
            if not record["model_id"].endswith("-free"):
                self.store.fallback_event(task_id, model_id, 0, "skipped", {"reason": "not free"})
                continue
            if caps.get("json_mode") is not True:
                self.store.fallback_event(task_id, model_id, 0, "skipped",
                                          {"reason": "json_mode capability unverified"})
                continue
            for attempt in range(1, MAX_ATTEMPTS_PER_MODEL + 1):
                try:
                    adapter = self.adapter_factory(model_id)
                    output = adapter.execute(task_input)
                    self.store.mark_model(model_id, status="ACTIVE", metrics={
                        "cost_usd": output.usage.get("cost_usd", 0),
                        "tokens": output.usage.get("tokens"),
                    })
                    self.store.fallback_event(task_id, model_id, attempt, "success",
                                              {"cost_usd": output.usage.get("cost_usd", 0),
                                               "tokens": output.usage.get("tokens")})
                    self._checkpoint(task_id, model_id, "completed", task_input,
                                     {"run_id": output.run_id, "attempt": attempt})
                    return output
                except FreeCloudError as exc:
                    last_error = exc
                    self.store.fallback_event(task_id, model_id, attempt, "failure",
                                              {"error": str(exc), "scope": exc.scope,
                                               "retry_after": exc.retry_after, "code": exc.code})
                    self._checkpoint(task_id, model_id, "switch", task_input,
                                     {"error": str(exc), "attempt": attempt, "scope": exc.scope})
                    if exc.scope == "provider":
                        self.store.set_provider_cooldown(
                            "opencode", "provider", exc.retry_after,
                            {"error": str(exc), "model": model_id},
                        )
                        raise ProviderLimit(str(exc)) from exc
                    if exc.retry_after:
                        self.store.set_provider_cooldown(
                            "opencode", "model", exc.retry_after,
                            {"error": str(exc), "model": model_id},
                        )
                        time.sleep(min(exc.retry_after, 60))
                    break
        raise FreeCloudError(f"all free fallbacks failed: {last_error}") from last_error

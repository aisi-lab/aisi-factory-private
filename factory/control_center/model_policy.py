"""Declared role model policy. No model is called from this module."""

ROLE_POLICY = {
    "director": {
        "primary": "opencode/hy4-flash-free",
        "fallbacks": ["opencode/glm-5.3-flash-free", "ollama/qwen3:4b", "ollama/gemma3:4b"],
        "note": "Более мощная модель объявлена, но не активирована: внешние вызовы запрещены.",
    },
    "chief-architect": {
        "primary": "opencode/hy4-flash-free",
        "fallbacks": ["opencode/longcat-2.5-free", "ollama/qwen3:4b"],
        "note": "Требуется GO владельца на внешнюю модель.",
    },
    "architect": {
        "primary": "ollama/qwen3:4b",
        "fallbacks": ["ollama/gemma3:4b", "ollama/llama3.2:3b"],
        "note": "Локальная модель для подходящих задач.",
    },
    "designer": {
        "primary": "ollama/gemma3:4b",
        "fallbacks": ["ollama/qwen3:4b"],
        "note": "Локальная модель.",
    },
    "developer": {
        "primary": "ollama/qwen3:4b",
        "fallbacks": ["ollama/gemma3:4b"],
        "note": "Локальная модель.",
    },
    "auditor": {
        "primary": "ollama/llama3.2:3b",
        "fallbacks": ["ollama/qwen3:4b"],
        "note": "Локальная модель.",
    },
}

EXTERNAL_CALLS_ENABLED = False

"""The owner's OpenRouter key: shown masked with its balance, changed only after
OpenRouter accepts it, swapped into the running director without a restart.

The key is never returned in a response, written to an event or a log: callers
get only the last four characters.  It lives in one file with mode 600; the
file may be a bare key or an env file (``OPENROUTER_API_KEY=…``), whose other
lines are kept when the key is replaced.
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
import threading
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

CREDITS_URL = "https://openrouter.ai/api/v1/credits"
KEY_RE = re.compile(r"sk-or-[A-Za-z0-9_-]{20,200}")
ENV_NAMES = ("FACTORY_OPENROUTER_API_KEY", "OPENROUTER_API_KEY")


class KeyRejected(ValueError):
    """Safe to show the owner: never contains the key."""


class KeyStorageError(RuntimeError):
    """The key file cannot be used (permissions, not configured)."""


def last4(key: str | None) -> str | None:
    return key[-4:] if key else None


def _credits_fetch(url: str, key: str) -> dict[str, Any]:
    from .director_circuit import http_json
    return http_json(url, None, key, timeout=15)


class OpenRouterKeyManager:
    def __init__(self, path: str | Path | None = None, *, circuit: Any = None,
                 fetch: Callable[[str, str], dict[str, Any]] | None = None, env_key: str | None = None):
        self.path = Path(path) if path else None
        self.circuit = circuit
        self.fetch = fetch or _credits_fetch
        self.lock = threading.Lock()
        from_file = self._read()
        if from_file:
            self.key, self.source = from_file, "file"
        else:
            fallback = env_key if env_key is not None else getattr(circuit, "openrouter_key", "") or ""
            self.key, self.source = fallback.strip() or None, ("environment" if fallback.strip() else None)
        if self.key:
            self._apply(self.key)

    # --- file ---
    def _read(self) -> str | None:
        if self.path is None:
            return None
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077:
                raise KeyStorageError("OpenRouter key file must be a regular private file with mode 600")
            with os.fdopen(os.dup(fd), "r", encoding="utf-8") as stream:
                text = stream.read(4097)
            if len(text) > 4096:
                raise KeyStorageError("OpenRouter key file is too large")
        finally:
            os.close(fd)
        if "=" not in text:
            return text.strip() or None
        for line in text.splitlines():
            name, _, value = line.strip().partition("=")
            if name.removeprefix("export ").strip() in ENV_NAMES:
                return value.strip().strip("'\"") or None
        return None

    def _write(self, key: str) -> None:
        if self.path is None:
            raise KeyStorageError("Сохранение ключа не настроено: сервер запущен без --openrouter-key-file")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.exists() and (self.path.is_symlink() or self.path.stat().st_nlink != 1):
            raise KeyStorageError("Refusing linked key storage")
        if self.path.is_file() and "=" in self.path.read_text(encoding="utf-8"):
            # An env file: replace only the key line, keep the rest.
            lines, done = [], False
            for line in self.path.read_text(encoding="utf-8").splitlines():
                name = line.strip().partition("=")[0].removeprefix("export ").strip()
                if name in ENV_NAMES:
                    lines.append(name + "=" + key)
                    done = True
                else:
                    lines.append(line)
            if not done:
                lines.append("FACTORY_OPENROUTER_API_KEY=" + key)
            text = "\n".join(lines) + "\n"
        else:
            text = key + "\n"
        fd, tmp = tempfile.mkstemp(prefix=".openrouter-", dir=self.path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # --- running factory ---
    def _apply(self, key: str) -> None:
        circuit = self.circuit
        if circuit is None:
            return
        circuit.openrouter_key = key
        if getattr(circuit, "jev_backend", None) == "openrouter" and hasattr(getattr(circuit, "jev", None), "api_key"):
            circuit.jev.api_key = key

    # --- OpenRouter ---
    def credits(self, key: str) -> dict[str, str]:
        """Balance by GET /api/v1/credits (free, no model call). Raises KeyRejected."""
        from .director_circuit import ProviderCallError
        try:
            data = (self.fetch(CREDITS_URL, key) or {}).get("data") or {}
            total = Decimal(str(data["total_credits"]))
            used = Decimal(str(data["total_usage"]))
        except ProviderCallError as exc:
            if exc.status in (401, 403):
                raise KeyRejected("OpenRouter не принял ключ (код " + str(exc.status) + ")") from None
            raise KeyRejected("Не удалось проверить ключ: OpenRouter ответил кодом " + str(exc.status)) from None
        except (KeyError, TypeError, InvalidOperation, AttributeError):
            raise KeyRejected("Не удалось проверить ключ: непонятный ответ OpenRouter") from None
        except Exception as exc:
            raise KeyRejected("Не удалось проверить ключ: OpenRouter недоступен (" + type(exc).__name__ + ")") from None
        return {"total_usd": str(total), "used_usd": str(used), "remaining_usd": str(total - used)}

    def status(self, *, check: bool = True) -> dict[str, Any]:
        key = self.key
        result: dict[str, Any] = {"saved": bool(key), "last4": last4(key), "source": self.source,
                                  "can_change": self.path is not None, "credits": None, "credits_error": None}
        if key and check:
            try:
                result["credits"] = self.credits(key)
            except KeyRejected as exc:
                result["credits_error"] = str(exc)
        return result

    def change(self, new_key: Any) -> dict[str, Any]:
        if not isinstance(new_key, str) or not KEY_RE.fullmatch(new_key.strip()):
            raise KeyRejected("Это не похоже на ключ OpenRouter: он начинается с sk-or-")
        new_key = new_key.strip()
        if self.path is None:
            raise KeyStorageError("Сохранение ключа не настроено: сервер запущен без --openrouter-key-file")
        credits = self.credits(new_key)          # verify before anything is saved
        with self.lock:
            self._write(new_key)
            self.key, self.source = new_key, "file"
            self._apply(new_key)
        return {**self.status(check=False), "credits": credits}

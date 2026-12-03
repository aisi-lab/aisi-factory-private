"""CB-CLIENT: fixed-pane tmux transport for the existing Claude Br1 pane.

No shell, no user text on a command line, no input clearing, no kill/escape.
Only one pre-validated Russian line with a generated manifest path is sent,
with ``send-keys -l`` (literal) and a separate Enter.
"""
from __future__ import annotations
from pathlib import Path

import re
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Sequence

SAFE_LINE_RE = re.compile(r"^[A-Za-zА-Яа-яЁё0-9 ._/:\-]+$")
FORBIDDEN = set("$`;|&<>\n\r\t\\\"'")
FIXED_PANE_ID = "%104"
BUSY_MARKERS = (
    "bypass permissions", "esc to interrupt", "thinking", "working",
    "question", "permission required", "do you want to", "allow this", "searching",
)


@dataclass
class DispatchResult:
    delivered: bool
    ambiguous: bool
    detail: str = ""


@dataclass
class TmuxStatus:
    ready: bool
    command: str
    reason: str


class TmuxWorkerTransport:
    """Fixed session + fixed pane ID; every subprocess call uses shell=False."""

    def __init__(self, session: str = "Br1-Claude-AuraTiflis",
                 pane_id: str = FIXED_PANE_ID, *,
                 runner: Callable[..., subprocess.CompletedProcess] | None = None):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", session):
            raise ValueError("unsafe tmux session")
        if not re.fullmatch(r"%[0-9]{1,6}", pane_id):
            raise ValueError("unsafe tmux pane id")
        self.session = session
        self.pane_id = pane_id
        self._runner = runner or self._default_runner

    @staticmethod
    def _default_runner(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess:
        env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "LC_ALL": "C"}
        return subprocess.run(
            list(argv), check=False, capture_output=True,
            text=True, timeout=10, env=env, **kwargs)

    def _run(self, *argv: str) -> subprocess.CompletedProcess:
        return self._runner(list(argv), shell=False)

    def status(self) -> TmuxStatus:
        panes = self._run("tmux", "list-panes", "-t", self.session,
                          "-F", "#{pane_id} #{pane_current_command}")
        if panes.returncode != 0:
            return TmuxStatus(False, "", "cannot list session panes")
        command = ""
        found = False
        for line in (panes.stdout or "").splitlines():
            parts = line.strip().split(maxsplit=1)
            if len(parts) == 2 and parts[0] == self.pane_id:
                command = parts[1]
                found = True
                break
        if not found:
            return TmuxStatus(False, "", "fixed pane not present in session")
        if command != "claude":
            return TmuxStatus(False, command, "pane is not running claude")
        capture = self._run("tmux", "capture-pane", "-p", "-t", self.pane_id)
        if capture.returncode != 0:
            return TmuxStatus(False, command, "cannot inspect pane")
        lines = [line.rstrip() for line in (capture.stdout or "").splitlines()]
        tail = lines[-15:]
        activity = "\n".join(line for line in tail if not re.fullmatch(
            r"\s*⏵⏵ bypass permissions on \(shift\+tab to cycle\)(?:\s+new task\? /clear to save .* tokens)?\s*", line))
        if any(marker in activity.lower() for marker in BUSY_MARKERS):
            return TmuxStatus(False, command, "claude pane is busy or awaiting permission")
        nonempty = [line.strip() for line in lines if line.strip()]
        if not nonempty:
            return TmuxStatus(False, command, "pane state unknown")
        prompts = [i for i, line in enumerate(nonempty) if re.match(r"^[❯>]", line)]
        if not prompts:
            return TmuxStatus(False, command, "no positively identified empty prompt")
        prompt_index = prompts[-1]
        last = nonempty[prompt_index]
        # Positive recognition of an EMPTY Claude prompt only.
        if not re.fullmatch(r"[❯>]\s*", last) and not self._is_empty_ghost_prompt(last):
            return TmuxStatus(False, command, "no positively identified empty prompt")
        # Claude renders separators and a permissions-mode footer BELOW its
        # input prompt even while idle. Neither proves work is in progress.
        for footer in nonempty[prompt_index + 1:]:
            if re.fullmatch(r"[─━]+", footer):
                continue
            if re.fullmatch(r"⏵⏵ bypass permissions on \(shift\+tab to cycle\)(?:\s+new task\? /clear to save .* tokens)?", footer):
                continue
            return TmuxStatus(False, command, "unknown content after prompt")
        return TmuxStatus(True, command, "ready")

    def _is_empty_ghost_prompt(self, visible_prompt: str) -> bool:
        """Recognise only Claude's exact dim suggestion rendering at cursor 2.

        Plain user input, an unknown style, changed captures or a moved cursor
        remain blocked. No key is sent and no input is cleared for this probe.
        """
        capture = self._run("tmux", "capture-pane", "-p", "-e", "-t", self.pane_id)
        cursor = self._run("tmux", "display-message", "-p", "-t", self.pane_id,
                           "#{cursor_x}:#{cursor_y}")
        if capture.returncode != 0 or cursor.returncode != 0:
            return False
        position = re.fullmatch(r"2:([0-9]+)", (cursor.stdout or "").strip())
        if not position:
            return False
        lines = (capture.stdout or "").splitlines()
        row = int(position.group(1))
        if row >= len(lines):
            return False
        # Observed Claude rendering: cursor reverses the first ghost letter,
        # the remainder is dim. Actual editable text has a normal remainder.
        pattern = r"(?:\x1b\[39m)?[❯>][ \u00a0]\x1b\[7m[^\x1b]\x1b\[0;2m[^\x1b]*\x1b\[0m"
        line = lines[row].rstrip()
        if not re.fullmatch(pattern, line):
            return False
        plain = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
        return plain == visible_prompt.strip()

    @staticmethod
    def validate_instruction(line: str) -> str:
        if not line or "\n" in line or "\r" in line:
            raise ValueError("tmux instruction must be a single non-empty line")
        if any(ch in FORBIDDEN for ch in line):
            raise ValueError("tmux instruction contains shell/control characters")
        if not SAFE_LINE_RE.fullmatch(line):
            raise ValueError("tmux instruction is not a safe prompt line")
        return line

    def send_instruction(self, line: str) -> DispatchResult:
        safe = self.validate_instruction(line)  # reject before any tmux call
        ready = self.status()
        if not ready.ready:
            return DispatchResult(False, False, f"not sent: {ready.reason}")
        line_call = self._run("tmux", "send-keys", "-t", self.pane_id, "-l", "--", safe)
        if line_call.returncode != 0:
            return DispatchResult(False, True, "literal line send failed; delivery ambiguous")
        enter_call = self._run("tmux", "send-keys", "-t", self.pane_id, "Enter")
        if enter_call.returncode != 0:
            return DispatchResult(False, True, "Enter failed; line may be typed but not submitted")
        return DispatchResult(True, False, "delivered")

    def clear_input(self) -> None:
        raise RuntimeError("input clearing is forbidden for the shared Claude pane")

    def kill_pane(self) -> None:
        raise RuntimeError("killing the shared Claude pane is forbidden")

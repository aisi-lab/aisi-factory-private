"""P0-C: sandboxed tester with a fixed command whitelist.

Model output is NEVER executed. The tester selects a named allowed command;
no arbitrary shell string can reach subprocess.
"""
from __future__ import annotations

import os
import resource
import subprocess
import time
import tempfile
import signal
from pathlib import Path
from typing import Any

ALLOWED_COMMANDS: dict[str, tuple[str, ...]] = {
    "python_unittest": ("/usr/bin/python3", "-I", "-c", "import sys,runpy; sys.path.insert(0,'.'); runpy.run_module('unittest',run_name='__main__')", "discover", "-s", "tests"),
    # -x excludes macOS AppleDouble service files (._*.py). They are not
    # Python sources and make compileall fail with null-byte SyntaxErrors.
    "python_compile": ("/usr/bin/python3", "-I", "-m", "compileall", "-q", "-x", r"(^|/)\._", "factory"),
    # BR1-003 (F-08 follow-up): whitelist compilation of every Python source in
    # the task workspace, not just a hardcoded `factory` subtree. compileall
    # over "." walks the whole cwd; combined with cwd=workspace this covers
    # files at the workspace root (which `python_compile` used to miss, letting
    # a broken answer.py sneak through with a spurious exit 0). AppleDouble
    # files remain excluded.
    "python_compile_workspace": ("/usr/bin/python3", "-I", "-m", "compileall", "-q", "-x", r"(^|/)\._", "."),
}

MAX_TIMEOUT_S = 90
MAX_OUTPUT_BYTES = 200_000
MAX_CPU_S = 60
MAX_ADDRESS_SPACE = 1_500_000_000

# Every command can load worker code, including Python startup hooks.
BWRAP_PATH = "/usr/bin/bwrap"
BWRAP_REQUIRED = True
G09_SANDBOXED_COMMANDS = frozenset(ALLOWED_COMMANDS)


class CommandNotAllowed(PermissionError):
    pass


def _bwrap_available() -> bool:
    return os.path.isfile(BWRAP_PATH) and os.access(BWRAP_PATH, os.X_OK)


def _bwrap_argv(inner_argv: list[str], cwd_path: Path, log_dir_path: Path) -> list[str]:
    """Unprivileged isolated user: no sudo, no host network, no host secrets."""
    if not _bwrap_available():
        raise CommandNotAllowed("bubblewrap is required; host execution is forbidden")
    cmd = [BWRAP_PATH, "--unshare-all", "--clearenv", "--cap-drop", "ALL",
           "--new-session", "--die-with-parent",
           "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/work",
           "--setenv", "LANG", "C.UTF-8"]
    for path in ("/usr", "/bin", "/lib", "/lib64", "/etc/alternatives", "/etc/python3"):
        if Path(path).exists():
            cmd += ["--ro-bind", path, path]
    cmd += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--bind", str(cwd_path), "/work", "--chdir", "/work", "--"]
    return cmd + list(inner_argv)


def _sandbox_available() -> bool:
    try:
        from .sandbox_exec import libraries
        libraries()
        return True
    except (OSError, RuntimeError):
        return False


def _cleanup_sandbox_outputs(paths: list[Path]) -> None:
    # The unprivileged user owns its own output. No privileged recursive chown.
    return


def _limits() -> None:
    # Some platforms reject specific rlimits; apply what is available.
    for limit, value in (
        (getattr(resource, "RLIMIT_CPU", None), MAX_CPU_S),
        (getattr(resource, "RLIMIT_AS", None), MAX_ADDRESS_SPACE),
        (getattr(resource, "RLIMIT_FSIZE", None), MAX_OUTPUT_BYTES),
    ):
        if limit is None:
            continue
        try:
            soft, hard = resource.getrlimit(limit)
            resource.setrlimit(limit, (min(value, hard) if hard != resource.RLIM_INFINITY else value, hard))
        except (OSError, ValueError):
            continue


def run_allowed(name: str, cwd: Path, *, timeout: int = 60,
                suite: str = "tests") -> dict[str, Any]:
    """Run an allow-listed command in an isolated cwd; store real output+exit code."""
    if os.environ.get("AISI_SELFHOSTED_CODE_EXECUTION") == "0":
        raise CommandNotAllowed("Code execution is disabled by the installation owner")
    if name not in ALLOWED_COMMANDS:
        raise CommandNotAllowed(f"command is not in the tester whitelist: {name}")
    if timeout > MAX_TIMEOUT_S or timeout <= 0:
        raise CommandNotAllowed(f"timeout outside permitted range: {timeout}")
    root = Path(cwd).resolve()
    if not root.is_dir():
        raise CommandNotAllowed(f"cwd does not exist: {root}")

    argv = list(ALLOWED_COMMANDS[name])
    if name == "python_unittest":
        # A suite is a simple identifier from a fixed whitelist. Never accept
        # a path or any text coming from a model response.
        allowed_suites = {"tests", "test_p0c_fixture"}
        if suite not in allowed_suites or not suite.isidentifier():
            raise CommandNotAllowed(f"unittest suite not allowed: {suite}")
        argv[-1] = suite
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(root),
        "PYTHONPATH": str(root),
        "LANG": "en_US.UTF-8",
    }
    log_dir = root / "artifacts" / "test_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{name}-{int(time.time() * 1000)}.txt"
    started = time.monotonic()
    if not _sandbox_available():
        raise CommandNotAllowed("Landlock + seccomp are required; host execution is forbidden")
    sandboxed_argv = ["/usr/bin/python3", "-I", str(Path(__file__).with_name("sandbox_exec.py")), str(root), "--"] + argv
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(sandboxed_argv, env=env, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=err, start_new_session=True,
                                preexec_fn=_limits)
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            code = -124
        finally:
            # Descendants cannot setsid/setpgid; kill the entire task group,
            # including background children after a successful parent exit.
            try: os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            proc.wait()
        out.seek(0); err.seek(0)
        stdout = out.read(MAX_OUTPUT_BYTES).decode("utf-8", errors="replace")
        stderr = err.read(MAX_OUTPUT_BYTES).decode("utf-8", errors="replace")
    duration = round(time.monotonic() - started, 3)
    stdout = stdout[-MAX_OUTPUT_BYTES:]
    stderr = stderr[-MAX_OUTPUT_BYTES:]
    log_path.write_text(f"COMMAND: {' '.join(argv)}\nEXIT: {code}\n--- STDOUT ---\n{stdout}\n--- STDERR ---\n{stderr}\n")
    return {
        "ok": code == 0,
        "command": name,
        "argv": argv,
        "sandbox": "landlock+seccomp",
        "returncode": code,
        "stdout_excerpt": stdout[-1500:],
        "stderr_excerpt": stderr[-1500:],
        "log_path": str(log_path),
        "duration_s": duration,
        "limits": {"timeout_s": timeout, "cpu_s": MAX_CPU_S,
                   "address_space_bytes": MAX_ADDRESS_SPACE, "output_bytes": MAX_OUTPUT_BYTES},
    }

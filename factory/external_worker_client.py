"""CB-CLIENT: isolated pull client for an existing Claude worker (Br1).

This is not an orchestrator and not a service. It runs as the worker executor
under the local user, polls a narrow loopback API and relays local markers
written by the worker helper. No model is called from this module; no Claude,
OAuth, SSH or API credential is read or copied into a project.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import fcntl
import json
import os
import re
import secrets
import subprocess
import time
import urllib.error
import urllib.request
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .tmux_worker_transport import TmuxWorkerTransport as TmuxTransport

SAFE_JOB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
WORKER_EVENTS = {"sent", "ack", "progress", "result", "failed"}
TERMINAL = {"RESULT_SUBMITTED", "FAILED", "CANCELLED"}
MAX_MARKER_BYTES = 2 * 1024 * 1024  # base64 of bounded report
# Trusted brigade sessions. Br1 kept for backward compatibility with existing
# worker configs; aisi-factory-worker is the dedicated, isolated session that
# lets the factory executor run in its own tmux window instead of hijacking
# an engineering pane.  Br2-/Br3-Claude-AuraTiflis belong to the TiFLiS hotel
# brigades and are deliberately excluded.
ALLOWED_WORKER_SESSIONS = {
    "Br1-Claude-AuraTiflis",
    "aisi-factory-worker",
}
PANE_ID_RE = re.compile(r"^%[0-9]{1,6}$")


class WorkerAlreadyRunning(RuntimeError):
    pass


class StateCorrupt(RuntimeError):
    pass


class WorkerHTTPError(RuntimeError):
    def __init__(self, code: int, body: str):
        super().__init__(f"worker HTTP {code}: {body[:200]}")
        self.code = code
        self.body = body


@dataclass
class WorkerConfig:
    server_url: str
    agent_id: str
    token: str
    token_path: Path
    state_path: Path
    workspace_root: Path
    source_repo: str
    session: str
    pane_id: str = "%104"
    poll_interval: float = 1.0
    max_report_bytes: int = 512 * 1024
    marker_wait_seconds: float = 30.0

    @classmethod
    def from_file(cls, path: str | Path) -> "WorkerConfig":
        path = Path(path)
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("worker config must not be a symlink")
        if (path.stat().st_mode & 0o077 or path.parent.stat().st_mode & 0o077
                or path.stat().st_uid != os.getuid()):
            raise ValueError("worker config and parent must be private and owned by this user")
        data = json.loads(path.read_text(encoding="utf-8"))
        token = data.pop("token", "")
        if not token or not data.get("agent_id"):
            raise ValueError("worker config is incomplete")
        parsed = urllib.parse.urlparse(str(data.get("server_url", "")))
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}
                or parsed.port is None or parsed.username or parsed.password
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
            raise ValueError("worker server_url must be plain loopback HTTP without userinfo/path")
        if data.get("session") not in ALLOWED_WORKER_SESSIONS:
            raise ValueError("worker session is not in the trusted brigade allowlist")
        pane_id = data.get("pane_id", "%104")
        if not PANE_ID_RE.fullmatch(str(pane_id)):
            raise ValueError("worker pane_id must match %<digits>")
        return cls(
            token=token, token_path=path,
            state_path=Path(data["state_path"]),
            workspace_root=Path(data["workspace_root"]),
            pane_id=pane_id,
            **{k: v for k, v in data.items()
               if k in {"server_url", "agent_id", "source_repo", "session",
                        "poll_interval", "max_report_bytes", "marker_wait_seconds"}},
        )


def provision_config(path: str | Path, *, token: str, agent_id: str,
                     server_url: str, workspace_root: str | Path,
                     state_path: str | Path,
                     source_repo: str = str(Path.home() / "factory-source.git"),
                     session: str = "Br1-Claude-AuraTiflis",
                     pane_id: str = "%104") -> Path:
    """Create a scoped worker config 0600 in a 0700 parent. Prints no secrets."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    if os.stat(path.parent).st_mode & 0o077:
        raise ValueError("worker config parent must be private")
    if session not in ALLOWED_WORKER_SESSIONS:
        raise ValueError("worker session is not in the trusted brigade allowlist")
    if not PANE_ID_RE.fullmatch(pane_id):
        raise ValueError("worker pane_id must match %<digits>")
    data = {
        "token": token,
        "agent_id": agent_id,
        "server_url": server_url,
        "workspace_root": str(Path(workspace_root)),
        "state_path": str(Path(state_path)),
        "source_repo": source_repo,
        "session": session,
        "pane_id": pane_id,
    }
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    return path


class LoopbackHTTP:
    def __init__(self, server_url: str, token: str, timeout: float = 10.0):
        self.base = server_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"X-Factory-Worker-Token": self.token,
                     "Content-Type": "application/json"},
        )
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect)
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise WorkerHTTPError(exc.code, exc.read().decode("utf-8", errors="replace")) from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise WorkerHTTPError(0, "loopback connection unavailable") from exc


@contextlib.contextmanager
def singleton_lock(path: str | Path) -> Iterator[None]:
    """One worker client process only; prevents duplicate Enter after restart."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except BlockingIOError as exc:
        raise WorkerAlreadyRunning("another external worker client holds the lock") from exc
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def load_state(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise StateCorrupt(f"corrupt worker state: {path.name}") from exc
    if not isinstance(data, dict):
        raise StateCorrupt(f"corrupt worker state: {path.name}")
    return data


def save_state(path: str | Path, state: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    data = json.dumps(state, ensure_ascii=False, sort_keys=True).encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, data); os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def safe_prompt_line(manifest_path: str | Path) -> str:
    """Exactly one safe Russian line; never model/user text or shell syntax."""
    path = str(manifest_path)
    if "\n" in path or "\r" in path or any(ch in path for ch in "$`;|&<>"):
        raise ValueError("unsafe manifest path for tmux prompt")
    line = f"Новое поручение доступно: {path}. Откройте файл и следуйте инструкции."
    if "\n" in line or any(ch in line for ch in "$`;|&<>"):
        raise ValueError("unsafe tmux prompt line")
    return line


class ExternalWorkerClient:
    def __init__(self, config: WorkerConfig, transport: TmuxTransport | None = None,
                 http: LoopbackHTTP | None = None):
        self.config = config
        self.transport = transport or TmuxTransport(config.session, pane_id=config.pane_id)
        self.http = http or LoopbackHTTP(config.server_url, config.token)
        self.state_path = config.state_path
        self.lock_path = Path(str(config.state_path) + ".lock")
        self._stop = __import__("threading").Event()

    # ---------- durable state and workspace ----------

    def state(self) -> dict[str, Any]:
        return load_state(self.state_path)

    def _write_state(self, **updates: Any) -> dict[str, Any]:
        state = self.state()
        state.update(updates)
        state["updated_at"] = time.time()
        save_state(self.state_path, state)
        return state

    def _clear_state(self) -> None:
        save_state(self.state_path, {})

    def _clone_workspace(self, job_id: str, nonce: str) -> Path:
        target = self.config.workspace_root / "jobs" / f"{job_id}-{nonce[:12]}"
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            # AUTONOMY-READINESS: harden ``git clone`` against hostile
            # ``source_repo`` configurations. A trusted but compromised
            # repo could ship post-checkout / post-merge hooks that
            # execute as the worker uid. Defence:
            #   * ``core.hooksPath=/dev/null`` disables ALL hooks for
            #     this clone invocation;
            #   * ``protocol.allow=never`` + ``protocol.file.allow=always``
            #     restricts allowed URL schemes to ``file://`` only
            #     (and local paths, which git treats as file://);
            #   * ``--no-tags`` skips arbitrary tag fetching;
            #   * ``--depth 1`` reduces attack surface to a single
            #     commit tree. For the smoke demo-repo (single commit)
            #     this is lossless.
            subprocess.run(
                [
                    "git",
                    "-c", "core.hooksPath=/dev/null",
                    "-c", "protocol.allow=never",
                    "-c", "protocol.file.allow=always",
                    "clone", "--quiet", "--no-local", "--no-tags",
                    "--depth", "1", "--",
                    self.config.source_repo, str(target),
                ],
                shell=False, check=True, capture_output=True, timeout=120,
            )
        return target

    def _write_manifest(self, workspace: Path, job: dict[str, Any], nonce: str) -> Path:
        # Worker token is NEVER included. The model sees only the dispatch nonce.
        manifest = {
            "kind": "factory-external-job",
            "agent_id": self.config.agent_id,
            "job_id": job.get("job_id"),
            "dispatch_nonce": nonce,
            "task_id": job.get("task_id"),
            "role": job.get("role") or "Developer",
            "instruction": job.get("instruction") or job.get("content") or "",
            "requirements": job.get("requirements") or [],
            "delivered_context": job.get("delivered_context"),
            "session": self.config.session,
            "helper": {
                "ack": "markers/ack.json",
                "progress": "markers/progress.json",
                "result": "markers/result.json",
                "cancel": "markers/cancel.json",
                "stop_ack": "markers/stop_ack.json",
            },
            "protocol": {
                "events": {"sent": ["dispatch_nonce"], "ack": ["dispatch_nonce"],
                           "progress": ["dispatch_nonce", "text"],
                           "result": ["dispatch_nonce", "report_base64", "report_name"]},
                "helpers": {
                    "ack": "python3 -m factory.external_worker_client helper ack --workspace <workspace> --nonce <nonce>",
                    "progress": "python3 -m factory.external_worker_client helper progress --workspace <workspace> --nonce <nonce> --note <text>",
                    "report": "python3 -m factory.external_worker_client helper report --workspace <workspace> --nonce <nonce> --report <file>",
                    "cancel": "python3 -m factory.external_worker_client helper cancel-ack --workspace <workspace> --job-id <job_id> --nonce <nonce>",
                },
                "finish": "ACK first, then RESULT marker; relay sends result with its own token. Wait for the next job. Do not call any model from the helper.",
                "max_report_bytes": self.config.max_report_bytes,
            },
        }
        path = workspace / "request_manifest.json"
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def _marker(self, workspace: Path, name: str) -> Path:
        return workspace / "markers" / name

    @staticmethod
    def _read_marker(path: Path) -> dict[str, Any] | None:
        """Read a bounded local marker; reject symlinks and traversal."""
        if path.is_symlink() or not path.is_file():
            return None
        markers = path.parent.resolve()
        if path.resolve().parent != markers or path.stat().st_size > MAX_MARKER_BYTES:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _post_event(self, job_id: str, event: str, data: dict[str, Any]) -> dict[str, Any]:
        if event not in WORKER_EVENTS:
            raise ValueError(f"unknown worker event: {event}")
        if not data.get("dispatch_nonce"):
            raise ValueError("dispatch_nonce is required for every worker event")
        return self.http.request(
            "POST",
            f"/api/external-workers/{self.config.agent_id}/jobs/{job_id}/events",
            {"event": event, "data": data},
        )

    def _heartbeat(self, state: str, job_id: str | None = None) -> dict[str, Any]:
        if state not in {"ready", "busy", "unknown", "offline"}:
            raise ValueError(f"invalid heartbeat state: {state}")
        data: dict[str, Any] = {"state": state}
        if job_id:
            data["job_id"] = job_id
        return self.http.request(
            "POST", f"/api/external-workers/{self.config.agent_id}/heartbeat", data)

    # ---------- main cycle ----------

    def _run_once_locked(self) -> dict[str, Any]:
        state = self.state()
        active_job = state.get("job_id")
        phase = state.get("phase")
        if active_job and phase not in TERMINAL:
            # Restart / network error with an active job: never re-send Enter.
            if phase in {"SENDING", "SENT", "ACKNOWLEDGED", "CANCEL_REQUESTED"}:
                return self._follow_active(state)
            return {"status": "waiting", "job_id": active_job, "phase": phase}

        replay = self._post_event_safe_clear(state)
        if replay is not None:
            return replay
        # Contract sync: readiness heartbeat BEFORE next. A busy/unknown pane
        # must never pull a new job, otherwise the first job can deadlock when
        # the backend requires a positive ready signal before dispatch.
        transport_status = self.transport.status()
        if not transport_status.ready:
            signal = "busy" if transport_status.command == "claude" else "unknown"
            self._heartbeat(signal)
            return {"status": "transport_busy", "reason": transport_status.reason}
        self._heartbeat("ready")
        next_result = self.http.request(
            "GET", f"/api/external-workers/{self.config.agent_id}/next")
        job = next_result.get("job") if isinstance(next_result, dict) else None
        if not job:
            return {"status": "idle"}

        job_id = str(job.get("job_id") or "")
        nonce = str(job.get("dispatch_nonce") or "")
        if not SAFE_JOB_RE.fullmatch(job_id) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", nonce):
            self._post_event(job_id, "failed", {"dispatch_nonce": nonce, "reason": "unsafe job identifiers"})
            self._clear_state()
            return {"status": "rejected"}

        workspace = self._clone_workspace(job_id, nonce)
        manifest = self._write_manifest(workspace, job, nonce)
        # Durable SENDING BEFORE any tmux action.
        self._write_state(job_id=job_id, nonce=nonce, phase="SENDING",
                          workspace=str(workspace), manifest=str(manifest))
        result = self.transport.send_instruction(safe_prompt_line(manifest))
        if result.ambiguous:
            # No resend, no clear: explicit verification is required.
            return {"status": "uncertain", "job_id": job_id}
        if not result.delivered:
            self._post_event(job_id, "failed", {"dispatch_nonce": nonce, "reason": "transport refused dispatch"})
            self._write_state(phase="FAILED")
            return {"status": "failed", "job_id": job_id}

        self._write_state(phase="SENT")
        self._post_event(job_id, "sent", {"dispatch_nonce": nonce})
        self._heartbeat("busy", job_id)
        return self._follow_active(self.state())

    def _follow_active(self, state: dict[str, Any]) -> dict[str, Any]:
        job_id = str(state["job_id"])
        nonce = str(state["nonce"])
        workspace = Path(state["workspace"])
        deadline = time.time() + self.config.marker_wait_seconds
        while True:
            if state.get("phase") == "CANCEL_REQUESTED":
                stop_ack = self._read_marker(self._marker(workspace, "stop_ack.json"))
                if (stop_ack and stop_ack.get("job_id") == job_id
                        and stop_ack.get("dispatch_nonce") == nonce
                        and self.transport.status().ready):
                    self._write_state(phase="CANCELLED")
                    return {"status": "cancelled_confirmed", "job_id": job_id}
                # No actual CLI stop proof: remain nonterminal, never dispatch next.
                return {"status": "cancel_requested", "job_id": job_id}

            cancel = self._read_marker(self._marker(workspace, "cancel.json"))
            if cancel and cancel.get("job_id") in (None, job_id):
                self._write_state(phase="CANCEL_REQUESTED")
                self._post_event(job_id, "progress", {
                    "dispatch_nonce": nonce,
                    "text": "cancel requested; CLI stop not proven"})
                return {"status": "cancel_requested", "job_id": job_id}

            ack = self._read_marker(self._marker(workspace, "ack.json"))
            if ack and state.get("phase") != "ACKNOWLEDGED":
                if ack.get("dispatch_nonce") == nonce:
                    self._post_event(job_id, "ack", {"dispatch_nonce": nonce})
                    self._write_state(phase="ACKNOWLEDGED")
                    self._heartbeat("busy", job_id)

            progress = self._read_marker(self._marker(workspace, "progress.json"))
            if progress and progress.get("dispatch_nonce") == nonce:
                text = progress.get("text")
                if isinstance(text, str) and len(text.encode("utf-8")) <= 4096:
                    digest = __import__("hashlib").sha256(text.encode("utf-8")).hexdigest()
                    if state.get("progress_sha256") != digest:
                        self._post_event(job_id, "progress", {"dispatch_nonce": nonce, "text": text})
                        self._write_state(progress_sha256=digest)

            if state.get("phase") != "ACKNOWLEDGED":
                if time.time() >= deadline:
                    return {"status": "awaiting_marker", "job_id": job_id,
                            "phase": state.get("phase")}
                time.sleep(0.05)
                state = self.state()
                continue

            result_marker = self._marker(workspace, "result.json")
            if result_marker.exists():
                data = self._read_marker(result_marker)
                if data is None:
                    return {"status": "invalid_result", "job_id": job_id}
                if data.get("dispatch_nonce") != nonce:
                    return {"status": "invalid_result", "job_id": job_id}
                name = str(data.get("report_name") or "report.txt")
                if not SAFE_NAME_RE.fullmatch(name):
                    self._post_event(job_id, "failed", {"dispatch_nonce": nonce,
                                                        "reason": "unsafe report name"})
                    self._write_state(phase="FAILED")
                    return {"status": "failed", "job_id": job_id}
                encoded = str(data.get("report_base64") or "")
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except (binascii.Error, ValueError):
                    self._post_event(job_id, "failed", {"dispatch_nonce": nonce,
                                                        "reason": "invalid report encoding"})
                    self._write_state(phase="FAILED")
                    return {"status": "failed", "job_id": job_id}
                if not raw or len(raw) > self.config.max_report_bytes:
                    self._post_event(job_id, "failed", {"dispatch_nonce": nonce,
                                                        "reason": "report size outside limits"})
                    self._write_state(phase="FAILED")
                    return {"status": "failed", "job_id": job_id}
                result_data = {"dispatch_nonce": nonce, "report_base64": encoded,
                               "report_name": name}
                # FACTORY-HANDS-01: pass through the optional workspace
                # files payload unchanged — the broker re-validates size,
                # schema, paths and base64, so a tampered marker fails
                # closed server-side.
                wf_blob = data.get("workspace_files_json")
                if isinstance(wf_blob, str) and wf_blob:
                    if len(wf_blob.encode("utf-8")) > 256 * 1024:
                        self._post_event(job_id, "failed", {
                            "dispatch_nonce": nonce,
                            "reason": "workspace files blob too large"})
                        self._write_state(phase="FAILED")
                        return {"status": "failed", "job_id": job_id}
                    result_data["workspace_files_json"] = wf_blob
                try:
                    self._post_event(job_id, "result", result_data)
                except WorkerHTTPError:
                    # Response lost: replay the SAME payload later, never re-run model.
                    self._write_state(phase="RESULT_SUBMITTED", result_data=result_data)
                    return {"status": "result_replay_pending", "job_id": job_id}
                self._clear_state()
                return {"status": "completed", "job_id": job_id}

            if time.time() >= deadline:
                return {"status": "awaiting_marker", "job_id": job_id,
                        "phase": state.get("phase")}
            time.sleep(0.05)
            state = self.state()

    def _post_event_safe_clear(self, state: dict[str, Any]) -> None:
        if state.get("phase") == "RESULT_SUBMITTED" and state.get("result_data"):
            # Replay the SAME result payload idempotently after a lost response.
            self._post_event(str(state["job_id"]), "result", state["result_data"])
            self._clear_state()
            return {"status": "duplicate", "job_id": state.get("job_id")}
        if state.get("phase") in TERMINAL:
            self._clear_state()
        return None

    def request_cancel(self, job_id: str) -> dict[str, Any]:
        state = self.state()
        if state.get("job_id") != job_id:
            raise ValueError("cancel job_id does not match active state")
        workspace = Path(state["workspace"])
        marker = self._marker(workspace, "cancel.json")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"job_id": job_id, "requested_at": time.time()}),
                          encoding="utf-8")
        return {"status": "cancel_requested", "job_id": job_id,
                "note": "soft request only; CLI stop is not proven"}

    def run_once(self) -> dict[str, Any]:
        with singleton_lock(self.lock_path):
            return self._run_once_locked()

    def stop(self) -> None:
        self._stop.set()

    def run_loop(self, *, max_iterations: int | None = None,
                 max_jobs: int | None = None) -> list[dict[str, Any]]:
        """Persistent dispatcher: idle/wait/outage continue with bounded backoff."""
        results: list[dict[str, Any]] = []
        completed = 0
        iterations = 0
        backoff = 0
        with singleton_lock(self.lock_path):
            while not self._stop.is_set():
                if max_iterations is not None and iterations >= max_iterations:
                    break
                if max_jobs is not None and completed >= max_jobs:
                    break
                iterations += 1
                try:
                    outcome = self._run_once_locked()
                    backoff = 0
                except WorkerHTTPError as exc:
                    if exc.code in {403, 404, 409}:
                        self._write_state(phase="FENCED", error_code=exc.code)
                        outcome = {"status": "fenced", "code": exc.code}
                        results.append(outcome)
                        break
                    outcome = {"status": "network_error", "code": exc.code}
                    backoff = min(backoff + 1, 6)
                results.append(outcome)
                results[:] = results[-100:]
                if outcome.get("status") in {"completed", "duplicate"}:
                    completed += 1
                if outcome.get("status") in {"uncertain", "invalid_result"}:
                    break
                delay = self.config.poll_interval * (2 ** backoff)
                self._stop.wait(min(delay, 30.0))
        return results


def main(argv: list[str] | None = None) -> None:
    """Manual CLI only. No daemon/autoactivation, no token on stdout."""
    parser = argparse.ArgumentParser(prog="python3 -m factory.external_worker_client")
    sub = parser.add_subparsers(dest="command", required=True)

    provision = sub.add_parser("provision", help="create private worker config outside Git")
    provision.add_argument("--config", required=True)
    provision.add_argument("--agent-id", default="claude-br1")
    provision.add_argument("--server-url", default="http://127.0.0.1:18766")
    provision.add_argument("--workspace-root", required=True)
    provision.add_argument("--state-path", required=True)
    provision.add_argument("--source-repo",
                           default=str(Path.home() / "factory-source.git"))
    provision.add_argument("--session", default="Br1-Claude-AuraTiflis")
    provision.add_argument("--pane-id", default="%104")

    for name in ("run", "once"):
        cmd = sub.add_parser(name, help="manual pull cycle (not a daemon)")
        cmd.add_argument("--config", required=True)
        if name == "run":
            cmd.add_argument("--max-jobs", type=int, default=None)

    helper = sub.add_parser("helper", help="per-job local markers; never reads worker config")
    helper_sub = helper.add_subparsers(dest="helper_command", required=True)
    for name in ("ack", "progress", "report", "cancel-ack"):
        cmd = helper_sub.add_parser(name)
        cmd.add_argument("--workspace", required=True)
        cmd.add_argument("--nonce", required=True)
        if name == "progress":
            cmd.add_argument("--note", default="progress")
        if name == "report":
            cmd.add_argument("--report", required=True)
            # FACTORY-HANDS-01: optional. Points at a JSON file whose
            # contents follow the schema ``{"files": [{"path":..., "content_base64":...}], "diff": optional}``.
            cmd.add_argument("--workspace-files-json", default=None,
                              help="optional JSON file with source files to "
                                   "attach as workspace artifacts (code tasks)")
        if name == "cancel-ack":
            cmd.add_argument("--job-id", required=True)

    args = parser.parse_args(argv)
    if args.command == "provision":
        path = provision_config(
            args.config, token=secrets.token_urlsafe(32), agent_id=args.agent_id,
            server_url=args.server_url, workspace_root=args.workspace_root,
            state_path=args.state_path, source_repo=args.source_repo,
            session=args.session, pane_id=args.pane_id)
        print(f"worker config: {path}")  # path only, never the token
        return

    if args.command in {"run", "once"}:
        client = ExternalWorkerClient(WorkerConfig.from_file(args.config))
        outcome = (client.run_loop(max_jobs=args.max_jobs)
                   if args.command == "run" else client.run_once())
        print(json.dumps(outcome, ensure_ascii=False))
        return

    workspace = Path(args.workspace)
    markers = workspace / "markers"
    markers.mkdir(parents=True, exist_ok=True)
    if args.helper_command == "ack":
        target = markers / "ack.json"
        data = {"dispatch_nonce": args.nonce, "at": time.time()}
    elif args.helper_command == "progress":
        target = markers / "progress.json"
        data = {"dispatch_nonce": args.nonce, "text": args.note, "at": time.time()}
    elif args.helper_command == "cancel-ack":
        target = markers / "stop_ack.json"
        data = {"job_id": args.job_id, "dispatch_nonce": args.nonce, "stopped_at": time.time()}
    else:
        report_path = Path(args.report)
        if (report_path.is_symlink() or not report_path.is_file()
                or report_path.stat().st_size > 512 * 1024
                or not report_path.resolve().is_relative_to(workspace.resolve())
                or report_path.suffix.lower() not in {".txt", ".md"}):
            raise SystemExit("report must be a bounded text file inside the job workspace")
        raw = report_path.read_bytes()
        raw.decode("utf-8")
        if not raw or len(raw) > 512 * 1024:
            raise SystemExit("report must be 1..524288 bytes")
        target = markers / "result.json"
        data = {
            "dispatch_nonce": args.nonce,
            "report_name": SAFE_NAME_RE.fullmatch(report_path.name) and report_path.name or "report.txt",
            "report_base64": base64.b64encode(raw).decode("ascii"),
        }
        # FACTORY-HANDS-01: attach the workspace files JSON, if provided,
        # so the broker can write real source files into the task workspace.
        wf_path_arg = getattr(args, "workspace_files_json", None)
        if wf_path_arg:
            wf_path = Path(wf_path_arg)
            if (wf_path.is_symlink() or not wf_path.is_file()
                    or wf_path.stat().st_size > 256 * 1024
                    or not wf_path.resolve().is_relative_to(workspace.resolve())
                    or wf_path.suffix.lower() != ".json"):
                raise SystemExit("workspace-files-json must be a bounded .json file inside the job workspace")
            wf_raw = wf_path.read_bytes()
            try:
                wf_raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SystemExit(f"workspace-files-json must be UTF-8: {exc}")
            # Server re-validates the schema; this is just a safety hint.
            try:
                parsed = json.loads(wf_raw)
            except (ValueError, TypeError) as exc:
                raise SystemExit(f"workspace-files-json is not JSON: {exc}")
            if not isinstance(parsed, dict) or not isinstance(parsed.get("files"), list):
                raise SystemExit("workspace-files-json must be {files:[...]}")
            data["workspace_files_json"] = wf_raw.decode("utf-8")
    if markers.is_symlink():
        raise SystemExit("marker directory must not be a symlink")
    # A polling relay must never observe half of a report or acknowledgement.
    save_state(target, data)
    print(f"marker: {target}")


if __name__ == "__main__":
    main()

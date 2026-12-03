"""Local-only HTTP server for the Control Center."""

from __future__ import annotations

import json
import re
import ssl
import stat
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse, quote

from ..agent_runtime import RESERVED_EXTERNAL_AGENT_IDS
from .owner_workspace import NotVisible, WorkspaceInputError
from .chat_attachments import AttachmentError, AttachmentNotFound
from .actor import CURRENT_ACTOR, MEMBER_SCOPE
from .auth import AuthError, AuthManager, CredentialStore, SpendLimitReached
from .brand import STATIC_BRAND, is_brand_asset
from .openrouter_key import KeyRejected, KeyStorageError, OpenRouterKeyManager
from .service import AuthorizationError, ControlCenterService

STATIC_DIR = Path(__file__).with_name("static")
STATIC_FILES = {
    "index.html", "styles.css", "app.js",
    "manifest.webmanifest", "sw.js", "icon.svg",
    # New owner workspace (one UI for Mac, phone and browser).
    "w.html", "w.css", "w.js",
    # Package E: the approved design (Main/Kit/Brain) — built by Codex/Claude per the owner's spec.
    "app.html", "app.css", "app.js", "brain.html", "brain.css", "brain.js", "kit.css",
}
UI_STREAM_SECONDS = 120  # one bounded SSE response; EventSource reconnects with Last-Event-ID
UI_STREAM_POLL = 1.0      # the events table is polled once a second
MAX_WORKER_BODY_BYTES = 2 * 1024 * 1024  # base64 of 512KB report + envelope
WORKER_AGENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
WORKER_JOB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


def _token(handler: BaseHTTPRequestHandler) -> str | None:
    return handler.headers.get("X-AISI-Token")


def _body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    lengths = handler.headers.get_all("Content-Length") or []
    value = lengths[0].strip() if len(lengths) == 1 else "0" if not lengths else ""
    if handler.headers.get("Transfer-Encoding") or not value.isascii() or not value.isdigit():
        handler.close_connection = True
        raise ValueError("a single decimal Content-Length is required")
    length = int(value)
    if length > 1024 * 1024:
        handler.close_connection = True
        raise ValueError("JSON body exceeds 1 MiB")
    raw_bytes = handler.rfile.read(length) if length else b"{}"
    if length and len(raw_bytes) != length:
        raise ValueError("incomplete JSON body")
    raw = raw_bytes.decode("utf-8")
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("JSON body must be an object")
    return data


# Members work in the factory on the owner's OpenRouter key, but never see
# account management, keys/mail credentials or the owner's limits.
OWNER_ONLY_GET = ("/api/users", "/api/mail/", "/api/settings/")
OWNER_ONLY_POST = ("/api/users", "/api/mail/", "/api/finance/limits", "/api/owner/profile", "/api/owner/projects/budget",
                   "/api/models/fallback", "/api/autonomy/run", "/api/settings/")


# A member works only in their own projects: everything else (factory-wide
# tasks, events, graphs, M7/M8, agents, models, decisions) does not exist for
# them — 404, as for someone else's project id.  Owner-only admin stays 403.
MEMBER_GET = ("/api/auth/", "/api/brand", "/api/spend/by-user", "/api/owner/workspace",
              "/api/chat/conversations", "/api/chat/messages", "/api/chat/attachments/",
              "/api/chat/model-selection", "/api/chat/reconcile", "/api/council", "/api/project-graph",
              "/api/project-memory", "/api/protocol", "/api/protocol.md", "/api/tasks", "/api/tasks/",
              "/api/health", "/api/runtime/identity", "/api/model-policy", "/api/model-status")
MEMBER_POST = ("/api/auth/", "/api/owner/selection", "/api/owner/projects", "/api/owner/projects/archive", "/api/owner/projects/rename",
               "/api/owner/projects/conversation", "/api/project-memory",
               "/api/chat/messages", "/api/chat/uploads", "/api/chat/model-selection")


def _owner_only(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == p or (p.endswith("/") and path.startswith(p)) for p in prefixes)


def spend_by_user(service: ControlCenterService, owner_login: str = "owner") -> dict[str, Any]:
    """Spend per account from root/director-spend.sqlite (read only; absent → empty)."""
    circuit = getattr(service, "director_circuit", None)
    if circuit is not None:
        return circuit.ledger.by_user(owner_login)
    path = Path(service.root) / "director-spend.sqlite"
    if not path.is_file():
        return {"approved_usd": None, "users": []}
    from .director_circuit import SpendLedger
    return SpendLedger(service.root, "0").by_user(owner_login) | {"approved_usd": None}


def key_manager(service: ControlCenterService) -> OpenRouterKeyManager:
    """The configured key store, or a read-only view of the key the director already has."""
    manager = getattr(service, "openrouter_keys", None)
    if manager is None:
        manager = service.openrouter_keys = OpenRouterKeyManager(None, circuit=getattr(service, "director_circuit", None))
    return manager


def make_handler(service: ControlCenterService, auth: AuthManager | None = None, secure_cookie: bool = False):
    class Handler(BaseHTTPRequestHandler):
        session: dict[str, Any] | None = None
        server_version = "AISI-ControlCenter/0.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep logs minimal but real; no secrets are printed.
            print(f"[control-center] {self.command} {urlparse(self.path).path}")

        def setup(self):
            super().setup()
            self.connection.settimeout(20)

        def end_headers(self):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'")
            super().end_headers()

        def handle_one_request(self) -> None:
            # SSE clients disconnect abruptly; that is normal, not a server error.
            try:
                super().handle_one_request()
            except (ConnectionResetError, BrokenPipeError):
                self.close_connection = True

        def _send(self, code: int, payload: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _json(self, code: int, data: Any) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"), "application/json")

        def _cookies(self) -> dict[str, str]:
            result: dict[str, str] = {}
            for part in self.headers.get("Cookie", "").split(";"):
                if "=" in part:
                    key, value = part.strip().split("=", 1)
                    result[key] = value
            return result

        def _json_headers(self, code: int, data: Any, extra: list[tuple[str, str]]) -> None:
            payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            for key, value in extra:
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(payload)

        def _cookie(self, name: str, value: str, *, clear: bool = False) -> str:
            suffix = "; Secure" if secure_cookie else ""
            if clear:
                return f"{name}=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/{suffix}"
            # The session cookie survives closing the window (Mac app, phone); the server still bounds it.
            keep = "; Max-Age=2592000" if name == "cc_session" else ""
            return f"{name}={value}; HttpOnly; SameSite=Strict; Path=/{keep}{suffix}"

        def _auth_status(self) -> None:
            if not auth:
                self._json(200, {"auth_enabled": False, "authenticated": True, "csrf": None})
                return
            session = auth.session(self._cookies().get("cc_session"))
            if session:
                self._json(200, {"auth_enabled": True, "authenticated": True,
                                 "csrf": session["csrf_token"], "login": session["login"],
                                 "role": session["role"], "display_name": session["display_name"]})
                return
            token = auth.issue_bootstrap()
            self._json_headers(200,
                               {"auth_enabled": True, "authenticated": False, "csrf": token},
                               [("Set-Cookie", self._cookie("cc_bootstrap", token))])

        def _auth_guard_get(self, path: str) -> bool:
            if (path.startswith("/api/owner/") or path.startswith("/api/chat/attachments/")) and auth is None:
                self._json(401, {"error": "authentication is required"})
                return False
            if not auth or not path.startswith("/api/"):
                return True
            if path.startswith("/api/auth/") or path == "/api/brand":
                return True
            session = auth.session(self._cookies().get("cc_session"))
            if session:
                return self._bind_session(session, path, OWNER_ONLY_GET, MEMBER_GET)
            self._json(401, {"error": "authentication required"})
            return False

        def _bind_session(self, session: dict[str, Any], path: str, owner_only: tuple[str, ...],
                          member_allowed: tuple[str, ...]) -> bool:
            self.session = session
            CURRENT_ACTOR.set(session["login"])
            if session["role"] == "owner":
                return True
            MEMBER_SCOPE.set(session["login"])
            if _owner_only(path, owner_only):
                self._json(403, {"error": "only the owner can do this"})
                return False
            if not _owner_only(path, member_allowed):
                self._json(404, {"error": "not found"})
                return False
            return True

        def _is_owner(self) -> bool:
            return auth is None or (self.session or {}).get("role") == "owner"

        def _auth_guard_post(self, path: str) -> bool:
            if path.startswith("/api/owner/") and auth is None:
                self._json(401, {"error": "owner workspace requires authentication"})
                return False
            if not auth or path.startswith("/api/auth/"):
                return True
            try:
                session = auth.validate(self._cookies().get("cc_session"), self.headers.get("X-CSRF-Token"))
                return self._bind_session(session, path, OWNER_ONLY_POST, MEMBER_POST)
            except AuthError as exc:
                self._json(401, {"error": str(exc)})
                return False

        def _openrouter_key(self, body: dict[str, Any]) -> None:
            """Owner: change the key (verified by OpenRouter first) or keep the saved one."""
            manager = key_manager(service)
            action = body.get("action", "set")
            if action == "keep":
                self._json(200, {**manager.status(check=False), "kept": True})
                return
            if action != "set":
                self._json(400, {"error": "action must be set or keep"})
                return
            try:
                result = manager.change(body.get("key"))
            except KeyRejected as exc:
                self._json(400, {"error": str(exc)})
                return
            except KeyStorageError as exc:
                self._json(409, {"error": str(exc)})
                return
            except Exception as exc:
                # Never repr() here: the exception could carry the submitted key.
                self._json(500, {"error": "Не удалось сохранить ключ: " + type(exc).__name__})
                return
            service.factory.events.append("settings.openrouter_key.changed",
                                          actor=(self.session or {}).get("login", "owner"),
                                          detail={"last4": result["last4"]})
            self._json(200, result)

        def _sse(self, query: dict[str, list[str]], token: str | None) -> None:
            try:
                service._authorize_m8("m8.stream", token)
                since = int((query.get("since") or ["0"])[0])
                agent = (query.get("agent") or [None])[0]
                task_id = (query.get("task_id") or [None])[0]
            except AuthorizationError as exc:
                self._json(403, {"error": str(exc)})
                return
            except ValueError:
                self._json(400, {"error": "invalid since"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            # A bounded SSE response has no Content-Length. Close its socket
            # at the end so clients see EOF and resume from the last event.
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Runtime-Id", service.runtime_identity()["id"])
            self.end_headers()
            # Overlapping read prevents a gap between catch-up and subscription.
            SSE_OVERLAP = 50
            last = max(0, since - SSE_OVERLAP) if since else 0
            started = time.time()
            ticks = 0
            try:
                while time.time() - started < 120:
                    events = service.m8_events(token, agent=agent, task_id=task_id, since=last, limit=200)
                    for event in events:
                        frame = (
                            f"id: {event['event_id']}\n"
                            f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                        ).encode("utf-8")
                        self.wfile.write(frame)
                        last = event["event_id"]
                    self.wfile.flush()
                    ticks += 1
                    if ticks % 30 == 0:
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
                    time.sleep(0.5)
            except Exception:
                # The client disconnected or stopped reading; never try to send an
                # HTTP error over an already-open event stream.
                return
            finally:
                self.close_connection = True

        def _ui_stream(self, query: dict[str, list[str]], token: str | None) -> None:
            """GET /api/stream: one live feed for chat, process, team and counters (package E)."""
            from . import ui_data
            try:
                service.authorize("chat.read", token)
            except AuthorizationError as exc:
                self._json(403, {"error": str(exc)})
                return
            conversation = (query.get("conversation_id") or [None])[0] or None
            raw = (query.get("since") or [None])[0] or self.headers.get("Last-Event-ID")
            cursor = ui_data.parse_cursor(raw) if raw else ui_data.stream_cursor(service)
            if cursor is None:
                self._json(400, {"error": "invalid since: expected <event_id>:<message_rowid>"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            # Bounded response: the browser EventSource reconnects with Last-Event-ID.
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            cache: dict[str, str] = {}
            started = time.time()
            last_write = started
            try:
                ready = {"type": "stream.ready", "conversation_id": conversation, "cursor": ui_data.format_cursor(cursor)}
                self.wfile.write(("retry: 2000\nid: " + ui_data.format_cursor(cursor) + "\ndata: "
                                  + json.dumps(ready, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.flush()
                while time.time() - started < UI_STREAM_SECONDS:
                    events, cursor = ui_data.stream_batch(service, conversation, cursor, cache)
                    for index, event in enumerate(events):
                        frame = ("id: " + ui_data.format_cursor(cursor) + "\n" if index == len(events) - 1 else "")
                        frame += "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                        self.wfile.write(frame.encode("utf-8"))
                    if events:
                        last_write = time.time()
                    elif time.time() - last_write >= 15:
                        self.wfile.write(b": keep-alive\n\n")
                        last_write = time.time()
                    self.wfile.flush()
                    time.sleep(UI_STREAM_POLL)
            except Exception:
                # The client went away; never send an HTTP error into an open stream.
                return
            finally:
                self.close_connection = True

        def _static(self, name: str) -> None:
            if name not in STATIC_FILES:
                self._json(404, {"error": "not found"})
                return
            path = STATIC_DIR / name
            if not path.is_file():
                self._json(404, {"error": "missing static file"})
                return
            suffix = path.suffix
            target = "/index.html" if name == "index.html" else name
            self._send(200, path.read_bytes(), MIME.get(suffix, "application/octet-stream"))

        # --- CB-CLIENT: narrow external-worker routes (scoped token only) ---
        def _worker_path(self, path: str) -> tuple[str, str, str] | None:
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[:2] == ["api", "external-workers"] and parts[3] == "next":
                agent = parts[2]
                return ("next", agent, "") if WORKER_AGENT_RE.fullmatch(agent) else ("bad", "", "")
            if len(parts) == 4 and parts[:2] == ["api", "external-workers"] and parts[3] == "heartbeat":
                agent = parts[2]
                return ("heartbeat", agent, "") if WORKER_AGENT_RE.fullmatch(agent) else ("bad", "", "")
            if (len(parts) == 6 and parts[:2] == ["api", "external-workers"]
                    and parts[3] == "jobs" and parts[5] == "events"):
                agent, job = parts[2], parts[4]
                if WORKER_AGENT_RE.fullmatch(agent) and WORKER_JOB_RE.fullmatch(job):
                    return ("event", agent, job)
            return None

        def _worker_token(self) -> str | None:
            return self.headers.get("X-Factory-Worker-Token")

        def _worker_call(self, method: str, *args: Any) -> Any:
            fn = getattr(service, method, None)
            if fn is None:
                self._json(403, {"error": "external worker backend disabled"})
                return None
            try:
                return fn(*args)
            except AuthorizationError as exc:
                self._json(403, {"error": "worker credentials rejected"})
                return None
            except (KeyError, LookupError):
                self._json(404, {"error": "external worker job or binding not found"})
                return None
            except ValueError as exc:
                # Contract mapping by exception type/metadata, not by guessing
                # words in a message. Never echo a backend message/path.
                name = type(exc).__name__
                status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
                conflict = (name.endswith("Conflict") or status == 409)
                if conflict:
                    self._json(409, {"error": "external worker request conflict"})
                else:
                    self._json(400, {"error": "invalid external worker request"})
                return None
            except PermissionError:
                self._json(403, {"error": "worker credentials rejected"})
                return None

        def _worker_body(self) -> dict[str, Any] | None:
            if self.headers.get("Transfer-Encoding"):
                self._json(400, {"error": "Transfer-Encoding is not accepted"})
                return None
            values = self.headers.get_all("Content-Length") or []
            if len(values) > 1:
                self._json(400, {"error": "duplicate Content-Length"})
                return None
            raw_length = values[0].strip() if values else "0"
            if not raw_length.isdigit():
                self._json(400, {"error": "invalid Content-Length"})
                return None
            length = int(raw_length)
            if length < 0:
                self._json(400, {"error": "invalid Content-Length"})
                return None
            if length > MAX_WORKER_BODY_BYTES:
                # Drain before replying so the loopback client does not get a
                # connection reset while still sending the body.
                self.rfile.read(length)
                self._json(413, {"error": "body too large"})
                return None
            raw_bytes = self.rfile.read(length) if length else b"{}"
            if len(raw_bytes) != length:
                self._json(400, {"error": "incomplete body"})
                return None
            try:
                raw = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                self._json(400, {"error": "body is not UTF-8"})
                return None
            try:
                data = json.loads(raw or "{}")
            except json.JSONDecodeError:
                self._json(400, {"error": "invalid JSON"})
                return None
            if not isinstance(data, dict):
                self._json(400, {"error": "JSON body must be an object"})
                return None
            return data

        def _handle_worker_get(self, route: tuple[str, str, str]) -> bool:
            kind, agent, _job = route
            if kind == "bad":
                self._json(404, {"error": "not found"})
                return True
            token = self._worker_token()
            if not token:
                self._json(403, {"error": "worker token required"})
                return True
            result = self._worker_call("external_worker_next", agent, token)
            if result is None:
                return True
            self._json(200, result)
            return True

        def _handle_worker_post(self, route: tuple[str, str, str]) -> bool:
            kind, agent, job = route
            if kind == "bad":
                self._json(404, {"error": "not found"})
                return True
            token = self._worker_token()
            if not token:
                self._json(403, {"error": "worker token required"})
                return True
            data = self._worker_body()
            if data is None:
                return True
            if kind == "heartbeat":
                result = self._worker_call("external_worker_heartbeat", agent, token, data)
            else:
                event = data.get("event")
                if event not in {"sent", "ack", "progress", "result", "failed"}:
                    self._json(400, {"error": "unknown worker event"})
                    return True
                payload = data.get("data")
                if not isinstance(payload, dict):
                    self._json(400, {"error": "event data must be an object"})
                    return True
                result = self._worker_call(
                    "external_worker_event", agent, job, token, event, payload)
            if result is None:
                return True
            self._json(200, result)
            return True

        def do_GET(self) -> None:
            self.session = None
            CURRENT_ACTOR.set(None)
            MEMBER_SCOPE.set(None)
            parsed = urlparse(self.path)
            path = parsed.path
            worker_route = self._worker_path(path)
            if worker_route and worker_route[0] in {"next", "bad"}:
                self._handle_worker_get(worker_route)
                return
            if not self._auth_guard_get(path):
                return
            if path in ("/", "/w", "/w.html", "/old", "/index.html"):
                # Owner 02.12: the approved design (app.html) is the only screen; old
                # addresses lead to it. w.* and index.html stay on disk until Codex moves
                # the «Сотрудники/Ключ» windows into the new screen.
                self._static("app.html")
                return
            if path.startswith("/static/"):
                self._static(path.split("/", 2)[-1])
                return
            # Root-level static paths, as referenced by index.html and sw.js.
            name = path.lstrip("/")
            if name in STATIC_FILES:
                self._static(name)
                return
            if path.startswith("/brand/"):
                asset_name = path.split("/brand/", 1)[1]
                if not is_brand_asset(asset_name):
                    self._json(404, {"error": "not found"})
                    return
                asset = STATIC_BRAND / asset_name
                suffix = asset.suffix.lower()
                content_type = MIME.get(suffix, "image/x-icon" if suffix == ".ico" else "application/octet-stream")
                self._send(200, asset.read_bytes(), content_type)
                return
            query = parse_qs(parsed.query)
            try:
                if path == "/api/auth/status":
                    self._auth_status()
                elif path == "/api/users":
                    if not auth:
                        self._json(404, {"error": "authentication is not enabled"})
                        return
                    self._json(200, {"users": auth.users.list()})
                elif path == "/api/spend/by-user":
                    owner = auth.users.owner() if auth else None
                    data = spend_by_user(service, owner["login"] if owner else "owner")
                    # Every account with its monthly cap (members), even before its first paid call.
                    accounts = auth.users.list() if auth else []
                    limits = {u["login"]: u["spend_limit_usd"] for u in accounts}
                    for row in data["users"]:
                        row["spend_limit_usd"] = limits.get(row["actor"])
                    seen = {row["actor"] for row in data["users"]}
                    data["users"] += [{"actor": u["login"], "calls": 0, "confirmed_usd": "0",
                                       "accounted_upper_usd": "0", "month_upper_usd": "0",
                                       "spend_limit_usd": u["spend_limit_usd"]}
                                      for u in accounts if u["login"] not in seen]
                    if not self._is_owner():
                        # A member sees only their own line.
                        mine = self.session["login"]
                        data = {"approved_usd": None, "users": [u for u in data["users"] if u["actor"] == mine]}
                    self._json(200, data)
                elif path == "/api/settings/selfhosted":
                    from .release_settings import status
                    self._json(200, status(service))
                elif path == "/api/settings/openrouter-key":
                    # Only the last 4 characters and the balance; the key itself never leaves the server.
                    self._json(200, key_manager(service).status(check=(query.get("check") or ["1"])[0] != "0"))
                elif path == "/api/owner/workspace":
                    data = service.owner_workspace(_token(self))
                    if not self._is_owner():
                        data["owner"]["display_name"] = self.session["display_name"]
                        for p in data.get("projects", []):
                            p.pop("budget_usd", None)
                    else:
                        circuit = getattr(service, "director_circuit", None)
                        spent = circuit.ledger.by_project() if circuit is not None else {}
                        for p in data.get("projects", []):
                            if p.get("project_id") in spent:
                                p["spent_usd"] = spent[p["project_id"]]
                    self._json(200, data)
                elif path == "/api/brand":
                    self._json(200, service.brand())
                elif path == "/api/mail/status":
                    self._json(200, service.zoho_status(_token(self)))
                elif path == "/api/mail/pending":
                    self._json(200, service.zoho_pending(_token(self)))
                elif path == "/api/model-policy":
                    self._json(200, service.model_policy())
                elif path == "/api/model-status":
                    self._json(200, service.model_status())
                elif path == "/api/fallback/status":
                    self._json(200, service.fallback_status())
                elif path == "/api/router":
                    role = (query.get("role") or ["director"])[0]
                    self._json(200, service.router().status_map() if role == "all"
                               else (service.store.last_router_decision(role) or {"status": "UNKNOWN"}))
                elif path == "/api/chat/model-selection":
                    self._json(200, service.chat_model_selection(
                        (query.get("conversation_id") or ["director"])[0], _token(self)))
                elif path == "/api/chat/conversations":
                    self._json(200, service.chat_conversations(_token(self)))
                elif path.startswith("/api/chat/attachments/"):
                    match = re.fullmatch(r"/api/chat/attachments/(att-[0-9a-f]{32})/content", path)
                    if not match:
                        self._json(404, {"error": "Attachment not found"})
                        return
                    metadata, data = service.chat_attachment_content(match.group(1), _token(self))
                    self.send_response(200)
                    self.send_header("Content-Type", metadata["mime_type"])
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Content-Disposition", "attachment; filename=attachment; filename*=UTF-8''" + quote(metadata["name"], safe=""))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
                    self.end_headers()
                    self.wfile.write(data)
                elif path == "/api/chat/messages":
                    self._json(200, service.chat_messages(
                        (query.get("conversation_id") or ["director"])[0], _token(self),
                        view=(query.get("view") or ["all"])[0]))
                elif path == "/api/council":
                    self._json(200, service.council_sessions((query.get("conversation_id") or ["director"])[0], _token(self)))
                elif path == "/api/project-graph":
                    self._json(200, service.project_graph((query.get("conversation_id") or ["director"])[0], _token(self)))
                elif path == "/api/knowledge-graph":
                    try:
                        self._json(200, service.knowledge_graph({k: v[0] for k, v in query.items()}, _token(self)))
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                elif path == "/api/project-memory":
                    self._json(200, service.project_memory_view((query.get("conversation_id") or ["director"])[0], _token(self)))
                elif path == "/api/protocol":
                    self._json(200, service.protocol((query.get("conversation_id") or ["director"])[0], _token(self)))
                elif path == "/api/protocol.md":
                    text = service.protocol_markdown((query.get("conversation_id") or ["director"])[0], _token(self)).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/markdown; charset=utf-8")
                    self.send_header("Content-Length", str(len(text)))
                    self.send_header("Content-Disposition", "attachment; filename=protocol.md")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(text)
                elif path == "/api/chat/reconcile":
                    self._json(200, {"added": service.chat_reconcile(_token(self))})
                elif path == "/api/health":
                    # F-13: /api/health and server_status share one snapshot.
                    # The old payload always reported external_model_calls=
                    # DISABLED even on instances started with --local-models or
                    # --free-cloud. It now reflects the real flags of this
                    # service instance; separate booleans let clients tell
                    # local/free/paid apart without a provider call.
                    self._json(200, {
                        "ok": True,
                        "local_only": True,
                        **service._model_flags_snapshot(),
                    })
                elif path == "/api/state":
                    self._json(200, service.state())
                elif path == "/api/tasks":
                    self._json(200, service.tasks())
                elif path == "/api/graph":
                    self._json(200, service.graph())
                elif path == "/api/agents":
                    self._json(200, service.agents())
                elif path == "/api/models":
                    self._json(200, service.models())
                elif path == "/api/finance":
                    self._json(200, service.finance())
                elif path == "/api/decisions":
                    self._json(200, service.decisions())
                elif path == "/api/projects":
                    self._json(200, service.projects())
                elif path == "/api/projects/catalog":
                    self._json(200, service.project_catalog())
                elif path == "/api/models/local":
                    self._json(200, service.list_local_models())
                elif path == "/api/task-projects":
                    self._json(200, service.task_projects())
                elif path == "/api/m8/graph":
                    self._json(200, service.m8_graph(_token(self)))
                elif path == "/api/m8/mail":
                    self._json(200, service.m8_mail(
                        _token(self),
                        correlation_id=(query.get("correlation_id") or [None])[0],
                        task_id=(query.get("task_id") or [None])[0],
                        limit=int((query.get("limit") or ["100"])[0]),
                    ))
                elif path == "/api/m8/events":
                    since_raw = query.get("since") or [None]
                    since = int(since_raw[0]) if since_raw[0] is not None else None
                    self._json(200, service.m8_events(
                        _token(self),
                        agent=(query.get("agent") or [None])[0],
                        task_id=(query.get("task_id") or [None])[0],
                        since=since,
                        limit=int((query.get("limit") or ["200"])[0]),
                    ))
                elif path == "/api/m8/events/page":
                    since_raw = (query.get("since") or [None])[0]
                    self._json(200, service.m8_events_page(
                        _token(self),
                        since=int(since_raw) if since_raw is not None else None,
                        limit=int((query.get("limit") or ["200"])[0]),
                    ))
                elif path == "/api/runtime/identity":
                    static = Path(__file__).resolve().parent / "static"
                    ui = "-".join(str(int((static / f).stat().st_mtime)) for f in ("app.js", "brain.js") if (static / f).exists())
                    self._json(200, {"runtime_id": service.runtime_identity()["id"], "ui_version": ui})
                elif path == "/api/m8/stream":
                    self._sse(query, _token(self))
                    return
                elif path == "/api/m7/projects":
                    self._json(200, service.m7_projects(_token(self)))
                elif path == "/api/m7/map":
                    self._json(200, service.m7_map((query.get("project_id") or ["aisi"])[0], _token(self)))
                elif path == "/api/m7/impact":
                    self._json(200, service.m7_impact(
                        (query.get("project_id") or ["aisi"])[0],
                        (query.get("symbol") or [None])[0],
                        (query.get("file") or [None])[0], _token(self),
                    ))
                elif path == "/api/m7/memory":
                    self._json(200, service.m7_memory((query.get("project_id") or ["aisi"])[0], _token(self)))
                elif path == "/api/m7/context":
                    self._json(200, service.m7_context(
                        (query.get("project_id") or ["aisi"])[0],
                        (query.get("goal") or [""])[0],
                        symbol=(query.get("symbol") or [None])[0],
                        file=(query.get("file") or [None])[0],
                        level=(query.get("level") or ["L1"])[0],
                        budget=int((query.get("budget") or ["12000"])[0]),
                        checkpoint_id=(query.get("checkpoint") or [None])[0],
                        task_id=(query.get("task_id") or [None])[0],
                        role=(query.get("role") or [None])[0],
                        include_factory=(query.get("include_factory") or ["false"])[0] == "true",
                        token=_token(self),
                    ))
                elif path == "/api/m7/source":
                    self._json(200, service.m7_source(
                        (query.get("project_id") or ["aisi"])[0],
                        (query.get("path") or [""])[0],
                        (query.get("version") or [None])[0], _token(self),
                    ))
                elif path == "/api/runtime/status":
                    self._json(200, service.ui_runtime_status(_token(self)))
                elif path == "/api/providers/limits":
                    self._json(200, service.ui_provider_limits(_token(self)))
                elif path == "/api/factory/roles":
                    service.authorize("chat.read", _token(self))
                    from .factory_catalog import roles as _roles
                    self._json(200, _roles((service.chat_model_selection("director", _token(self)) or {}).get("selection")))
                elif path == "/api/factory/tools":
                    service.authorize("chat.read", _token(self))
                    from .factory_catalog import tools as _tools
                    self._json(200, _tools(service))
                elif path == "/api/stream":
                    self._ui_stream(query, _token(self))
                    return
                elif re.fullmatch(r"/api/jobs/[^/]+/(agents|steps)", path):
                    _, _, _, job_id, view = path.split("/")
                    try:
                        if view == "steps":
                            self._json(200, service.ui_job_steps(job_id, _token(self)))
                        else:
                            self._json(200, service.ui_job_agents(job_id, _token(self)))
                    except KeyError:
                        self._json(404, {"error": "job not found"})
                    except ValueError:
                        self._json(400, {"error": "invalid job id"})
                elif path.startswith("/api/tasks/"):
                    parts = path.split("/")
                    task_id = parts[3] if len(parts) > 3 else ""
                    if not self._is_owner() and task_id not in {t["task_id"] for t in service.tasks()}:
                        self._json(404, {"error": "task not found"})
                        return
                    try:
                        if len(parts) == 4 and task_id:
                            self._json(200, service.task_detail(task_id))
                        elif len(parts) == 5 and task_id and parts[4] == "run":
                            self._json(200, service.task_run_status(task_id))
                        elif len(parts) == 5 and task_id and parts[4] == "artifacts":
                            self._json(200, service.task_detail(task_id)["artifacts"])
                        elif len(parts) == 5 and task_id and parts[4] == "actions":
                            self._json(200, service.task_allowed_actions(task_id))
                        else:
                            self._json(404, {"error": "not found"})
                    except KeyError:
                        self._json(404, {"error": "task not found"})
                elif path == "/api/events":
                    correlation = (query.get("correlation_id") or [None])[0]
                    limit = int((query.get("limit") or ["100"])[0])
                    self._json(200, service.events(correlation, limit))
                elif path == "/api/server":
                    self._json(200, service.server_status())
                elif path == "/api/phase1/mail":
                    self._json(200, service.phase1_mail(_token(self)))
                elif path == "/api/phase1/watchdog":
                    self._json(200, service.phase1_watchdog(_token(self)))
                elif path == "/api/phase1/agents":
                    self._json(200, service.phase1_agents(_token(self)))
                elif path == "/api/phase1/m7":
                    self._json(200, service.phase1_m7(_token(self)))
                elif path == "/api/phase1/router":
                    self._json(200, service.phase1_router(_token(self)))
                else:
                    self._json(404, {"error": "not found"})
            except AuthorizationError as exc:
                self._json(403, {"error": str(exc)})
            except (AttachmentNotFound, NotVisible) as exc:
                self._json(404, {"error": str(exc)})
            except AttachmentError as exc:
                self._json(409, {"error": str(exc)})
            except Exception as exc:
                self._json(500, {"error": "Internal error: " + type(exc).__name__})

        def do_POST(self) -> None:
            self.session = None
            CURRENT_ACTOR.set(None)
            MEMBER_SCOPE.set(None)
            parsed = urlparse(self.path)
            path = parsed.path
            worker_route = self._worker_path(path)
            if worker_route and worker_route[0] in {"heartbeat", "event", "bad"}:
                self._handle_worker_post(worker_route)
                return
            if path == "/api/chat/uploads":
                # Raw file body: auth first (headers only), then a bounded read.
                if not self._auth_guard_post(path):
                    return
                values = self.headers.get_all("Content-Length") or []
                raw_length = values[0].strip() if len(values) == 1 else ""
                if self.headers.get("Transfer-Encoding") or not raw_length.isdigit():
                    self._json(400, {"error": "Content-Length required"})
                    return
                length = int(raw_length)
                if not 0 < length <= service.MAX_UPLOAD_BYTES:
                    self.close_connection = True
                    self._json(413, {"error": "file must be 1 byte..64 MB"})
                    return
                data = self.rfile.read(length)
                if len(data) != length:
                    self._json(400, {"error": "incomplete body"})
                    return
                try:
                    name = (parse_qs(parsed.query).get("name") or ["file"])[0]
                    self._json(200, service.chat_upload(name, data, _token(self)))
                except AuthorizationError as exc:
                    self._json(403, {"error": str(exc)})
                finally:
                    MEMBER_SCOPE.set(None)
                return
            if not self._auth_guard_post(path):
                self.close_connection = True
                return
            try:
                body = _body(self)
            except (ValueError, json.JSONDecodeError) as exc:
                self._json(400, {"error": f"invalid JSON: {exc}"})
                return
            token = _token(self)
            try:
                if path == "/api/auth/login":
                    if not auth:
                        self._json(404, {"error": "authentication is not enabled"})
                        return
                    try:
                        session = auth.login(
                            str(body.get("password", "")),
                            self._cookies().get("cc_bootstrap") or body.get("csrf"),
                            **({"login": body["login"]} if "login" in body else {}),
                        )
                    except AuthError as exc:
                        self._json(401, {"error": str(exc)})
                        return
                    headers = [
                        ("Set-Cookie", self._cookie("cc_session", session["session_id"])),
                        ("Set-Cookie", self._cookie("cc_bootstrap", "", clear=True)),
                    ]
                    self._json_headers(200, {"ok": True, "csrf": session["csrf_token"]}, headers)
                elif path == "/api/users":
                    if not auth:
                        self._json(404, {"error": "authentication is not enabled"})
                        return
                    action = body.get("action", "create")
                    try:
                        if action == "create":
                            user = auth.add_user(str(body.get("login", "")), str(body.get("password", "")),
                                                 body.get("display_name"))
                        elif action == "password":
                            user = auth.set_password(str(body.get("login", "")), str(body.get("password", "")))
                        elif action in ("disable", "enable"):
                            user = auth.set_disabled(str(body.get("login", "")), action == "disable")
                        elif action == "limit":
                            user = auth.set_spend_limit(str(body.get("login", "")), body.get("spend_limit_usd"))
                        else:
                            self._json(400, {"error": "action must be create, password, disable, enable or limit"})
                            return
                    except AuthError as exc:
                        self._json(400, {"error": str(exc)})
                        return
                    service.factory.events.append("auth.user." + action, actor=self.session["login"] if self.session else "owner",
                                                  detail={"login": user["login"]})
                    self._json(200, {"user": user})
                elif path == "/api/settings/selfhosted":
                    from .release_settings import change
                    self._json(200, change(service, body))
                elif path == "/api/settings/openrouter-key":
                    self._openrouter_key(body)
                elif path == "/api/auth/logout":
                    if not auth:
                        self._json(404, {"error": "authentication is not enabled"})
                        return
                    session_id = self._cookies().get("cc_session")
                    auth.logout(session_id)
                    self._json_headers(200, {"ok": True}, [
                        ("Set-Cookie", self._cookie("cc_session", "", clear=True)),
                    ])
                elif path == "/api/owner/profile":
                    self._json(200, service.owner_profile_update(body, token))
                elif path == "/api/owner/selection":
                    self._json(200, service.owner_selection_update(body, token))
                elif path == "/api/project-memory":
                    self._json(200, service.project_memory_add(body.get("conversation_id", ""), body, token))
                elif path == "/api/owner/projects/archive":
                    from .owner_workspace import set_project_archived
                    service.authorize("owner.selection.update", token)
                    self._json(200, set_project_archived(service.store.db, body, member_login=MEMBER_SCOPE.get()))
                elif path == "/api/owner/projects":
                    self._json(200, service.owner_create_project(body.get("name", ""), token))
                elif path in ("/api/owner/projects/conversation", "/api/owner/projects/rename", "/api/owner/projects/budget"):
                    from . import owner_workspace as ow
                    service.authorize("owner.selection.update", token)
                    if path.endswith("/budget"):
                        self._json(200, ow.set_project_budget(service.store.db, body))
                    elif path.endswith("/rename"):
                        self._json(200, ow.rename_project(service.store.db, body, member_login=MEMBER_SCOPE.get()))
                    else:
                        self._json(200, ow.new_project_conversation(service.store.db, body, member_login=MEMBER_SCOPE.get()))
                elif path == "/api/projects":
                    self._json(200, service.add_project(body["name"], body["path"], token))
                elif path == "/api/projects/discover":
                    self._json(200, service.discover_projects(token))
                elif path == "/api/tasks":
                    self._json(200, service.create_task(body, token))
                elif path == "/api/chat/model-selection":
                    self._json(200, service.set_chat_model_selection(
                        body["conversation_id"], body["selection"], token))
                elif path == "/api/chat/messages":
                    self._json(200, service.chat_post(
                        body["conversation_id"], body.get("text", ""), token,
                        uploads=body.get("uploads"), to=body.get("to", "director"), resume_job_id=body.get("resume_job_id")))
                elif path == "/api/autonomy/run":
                    self._json(200, service.run_autonomy(body["instruction"], token))
                elif path == "/api/mail/test":
                    self._json(200, service.zoho_test(token))
                elif path == "/api/mail/request":
                    self._json(200, service.zoho_request(body, token))
                elif path == "/api/mail/approve":
                    self._json(200, service.zoho_approve(body["confirmation_id"], token))
                elif path == "/api/mail/send":
                    self._json(200, service.zoho_send(body, token))
                elif path == "/api/m7/context":
                    self._json(200, service.m7_context(
                        body["project_id"], body["goal"],
                        symbol=body.get("symbol"), file=body.get("file"),
                        level=body.get("level", "L1"), budget=int(body.get("budget", 12000)),
                        checkpoint_id=body.get("checkpoint"), token=token,
                        task_id=body.get("task_id"), role=body.get("role"),
                        include_factory=body.get("include_factory", False),
                    ))
                elif path == "/api/m7/handoff":
                    self._json(200, service.m7_handoff(body, token))
                elif re.fullmatch(r"/api/jobs/[^/]+/stop", path):
                    try:
                        self._json(200, service.ui_job_stop(path.split("/")[3], token))
                    except KeyError:
                        self._json(404, {"error": "job not found"})
                    except ValueError:
                        self._json(400, {"error": "invalid job id"})
                elif path.startswith("/api/tasks/"):
                    parts = path.split("/")
                    task_id = parts[3] if len(parts) > 3 else ""
                    if len(parts) == 5 and task_id and parts[4] == "start":
                        self._json(200, service.start_task(task_id, token))
                    elif len(parts) == 5 and task_id and parts[4] == "stop":
                        self._json(200, service.stop_task(task_id, token))
                    elif len(parts) == 5 and task_id and parts[4] == "model-plan":
                        self._json(200, service.set_task_model_plan(task_id, body, token))
                    else:
                        self._json(404, {"error": "not found"})
                elif path == "/api/models":
                    self._json(200, service.upsert_model(body, token))
                elif path == "/api/models/discover":
                    self._json(200, service.discover_models(token))
                elif path == "/api/models/assign":
                    self._json(200, service.assign_model(body, token))
                elif path.startswith("/api/agents/") and path.endswith("/model"):
                    agent_id = path.split("/")[3]
                    self._json(200, service.set_agent_model(agent_id, body, token))
                elif path == "/api/models/fallback":
                    self._json(200, service.set_fallback(body, token))
                elif path == "/api/models/route/simulate":
                    self._json(200, service.simulate_route(body["agent_id"], token))
                elif path == "/api/models/route/recover":
                    self._json(200, service.recover_route(body["agent_id"], token))
                elif path == "/api/finance/limits":
                    self._json(200, service.set_limits(body, token))
                elif path == "/api/decisions":
                    self._json(200, service.add_decision(body, token))
                elif path.startswith("/api/decisions/") and path.endswith("/decide"):
                    decision_id = path.split("/")[3]
                    self._json(200, service.decide_decision(decision_id, body, token))
                elif path == "/api/actions/check":
                    self._json(200, service.check_action(body))
                else:
                    self._json(404, {"error": "not found"})
            except SpendLimitReached as exc:
                self._json(402, {"error": str(exc), "code": "member_limit"})
            except AuthorizationError as exc:
                self._json(403, {"error": str(exc)})
            except NotVisible as exc:
                self._json(404, {"error": str(exc)})
            except WorkspaceInputError as exc:
                self._json(400, {"error": str(exc)})
            except KeyError as exc:
                self._json(400, {"error": f"missing field: {exc}"})
            except Exception as exc:
                self._json(500, {"error": "Internal error: " + type(exc).__name__})

    return Handler


class ControlServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *args, **kwargs):
        import threading
        self._capacity = threading.BoundedSemaphore(64)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._capacity.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._capacity.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._capacity.release()


def serve(service: ControlCenterService, host: str = "127.0.0.1", port: int = 0,
          *, auth: AuthManager | None = None, secure_cookie: bool = False) -> ControlServer:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise AuthorizationError("Control Center may only bind to loopback")
    return ControlServer((host, port), make_handler(service, auth=auth, secure_cookie=secure_cookie))


MAX_BINDINGS_CONFIG_BYTES = 16 * 1024
BINDING_KEYS = {"agent_id", "label", "roles", "token_sha256", "enabled"}
BINDING_ROLES = {"Developer", "Architect"}
# Live-acceptance owner GO 20261127T144644Z: broker admits two
# independent external worker identities.  The allow-list reuses
# RESERVED_EXTERNAL_AGENT_IDS so there is one authoritative set in
# the codebase (agent_runtime owns the classification).
BINDING_AGENTS: frozenset[str] = RESERVED_EXTERNAL_AGENT_IDS


def load_external_worker_bindings(path: str | Path) -> list[dict[str, Any]]:
    """Opt-in, hash-only binding config. Fails closed on bad path/mode/content."""
    config = Path(path)
    if not config.is_file():
        raise ValueError("external worker binding config not found")
    mode = stat.S_IMODE(config.stat().st_mode)
    if mode & 0o077:
        raise ValueError("external worker binding config must be private (0600)")
    raw = config.read_bytes()
    if not raw or len(raw) > MAX_BINDINGS_CONFIG_BYTES:
        raise ValueError("external worker binding config size outside limits")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("external worker binding config is not valid UTF-8 JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("bindings"), list):
        raise ValueError("external worker binding config must contain a bindings list")
    bindings: list[dict[str, Any]] = []
    for item in data["bindings"]:
        if not isinstance(item, dict) or set(item) - BINDING_KEYS:
            raise ValueError("unexpected external worker binding fields")
        if any("token" in key and key != "token_sha256" for key in item):
            raise ValueError("raw worker tokens are not allowed in binding config")
        agent = item.get("agent_id")
        roles = item.get("roles")
        digest = item.get("token_sha256")
        if agent not in BINDING_AGENTS or not isinstance(item.get("label"), str):
            raise ValueError("invalid external worker binding metadata")
        if not isinstance(roles, list) or not roles or not set(roles) <= BINDING_ROLES:
            raise ValueError("external worker roles must be existing trusted roles")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("worker token_sha256 must be a 64-hex digest")
        bindings.append({
            "agent_id": agent, "label": item["label"],
            "roles": list(roles), "token_sha256": digest,
            "enabled": bool(item.get("enabled", True)),
        })
    return bindings


def main() -> None:  # pragma: no cover - manual entrypoint
    import argparse
    import os

    parser = argparse.ArgumentParser(prog="python3 -m factory.control_center.server")
    parser.add_argument("--root", required=True, help="existing AISI FACTORY runtime root")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1", "localhost", "::1"])
    parser.add_argument("--mode", default="work", choices=["work", "demo"], help="visual data mode")
    parser.add_argument("--agents-dir", default=None, help="directory with OpenCode agent .md configs")
    parser.add_argument("--auth", action="store_true", help="enable owner login and server sessions")
    parser.add_argument("--local-models", action="store_true",
                        help="allow real local Ollama models for assigned tasks (no external API)")
    parser.add_argument("--local-research", action="store_true", help="opt-in public research on a local-only demo")
    parser.add_argument("--local-code-chat", action="store_true",
                        help="enable the local Python workflow in the isolated demo director chat")
    parser.add_argument("--free-cloud", action="store_true",
                        help="allow verified zero-cost free cloud models with automatic fallback")
    parser.add_argument("--tls-cert", default=None, help="optional TLS certificate (loopback HTTPS)")
    parser.add_argument("--tls-key", default=None, help="optional TLS private key")
    parser.add_argument("--external-worker-bindings", default=None,
                        help="opt-in private hash-only external worker binding config (default: disabled)")
    # F-09: opt-in bounded managed queue. ``--worker-pool-size=0`` (the
    # default) keeps the legacy per-task-thread behaviour. Payload NEVER
    # enables the pool; only this trusted CLI/constructor flag does.
    parser.add_argument("--worker-pool-size", type=int, default=0,
                        help="F-09: 0 keeps the legacy per-task thread; 1..32 "
                             "enables a bounded pool with up to N concurrent "
                             "running tasks")
    parser.add_argument("--worker-pool-queue-capacity", type=int, default=32,
                        help="F-09: pending queue capacity when the pool is "
                             "enabled; new start_task returns QUEUE_FULL once "
                             "the queue is at this limit (default 32)")
    # FACTORY-HANDS-01 R2: trusted opt-in model reviewer. Default OFF —
    # code tasks stay BLOCKED with an honest "no reviewer" reason until
    # the operator provides a resolved model_id via this CLI flag or
    # the reviewer is installed programmatically.
    parser.add_argument("--model-reviewer-model", default=None,
                        help="FACTORY-HANDS-01: install a typed model reviewer "
                             "for integrated code tasks (model_id must resolve "
                             "via service.models() and be non-paid). Default OFF.")
    parser.add_argument("--model-reviewer-timeout", type=int, default=0,
                        help="FACTORY-HANDS-01: reviewer per-call timeout in "
                             "seconds (bounded). Used only when --model-reviewer-model "
                             "is set; default 0 uses the module default.")
    # FACTORY-HANDS-R2 §2: explicit trusted engineering source snapshot.
    # Payload paths are NOT trusted — only this flag drives the copy of
    # the baseline into each code-task workspace before dispatch.
    parser.add_argument("--source-snapshot-root", default=None,
                        help="FACTORY-HANDS-R2 §2: trusted engineering baseline "
                             "copied into each code task workspace before "
                             "dispatch. Default OFF — workspaces stay empty.")
    parser.add_argument("--director-circuit", action="store_true", help="isolated live Director/JEV routing; needs stand credentials")
    parser.add_argument("--director-execute", action="store_true", help="execute read-only research plans with model-selected public tools; stand only")
    parser.add_argument("--director-image-generation", action="store_true", help="enable model-selected image production in the existing authenticated stand within shared allowance")
    parser.add_argument("--director-paid-executors", action="store_true", help="explicit owner GO for metered paid text models within the same total cap")
    parser.add_argument("--director-fresh-execution", action="store_true", help="fresh acceptance run: do not reuse prior plans or role outputs; cumulative spend remains")
    parser.add_argument("--jev-backend", choices=("openrouter", "typesafe"), default="openrouter")
    parser.add_argument("--jev-approved-usd", default="0", help="explicit owner-approved shared JEV/executor cap; default denies paid calls")
    parser.add_argument("--openrouter-key-file", default=None,
                        help="mode-600 file with the owner's OpenRouter key (bare key or KEY=… env); the owner "
                             "can change it from the screen without a restart; overrides FACTORY_OPENROUTER_API_KEY")
    args = parser.parse_args()
    circuit = None
    if args.director_execute and not args.director_circuit:
        parser.error("--director-execute requires --director-circuit")
    if args.director_fresh_execution and not args.director_execute:
        parser.error("--director-fresh-execution requires --director-execute")
    if args.director_image_generation and not args.director_execute:
        parser.error("--director-image-generation requires --director-execute")
    if args.director_circuit:
        if args.mode != "demo" or not args.auth or args.host not in ("127.0.0.1", "::1"):
            parser.error("director circuit requires authenticated loopback demo")
        if args.local_research or args.local_code_chat:
            parser.error("director circuit must not be combined with canned chat workflows")
        from .director_circuit import DirectorCircuit
        circuit = DirectorCircuit(args.root, jev_limit_usd=args.jev_approved_usd, jev_backend=args.jev_backend, execute=args.director_execute, paid_executors=args.director_paid_executors, resume_execution=not args.director_fresh_execution, image_generation=args.director_image_generation)
    if isinstance(args.model_reviewer_timeout, bool):
        parser.error("--model-reviewer-timeout must be an integer, not a boolean")
    # ``type=int`` already rejects non-numeric input; explicitly reject the
    # bool-as-int edge case (True == 1) so operators do not accidentally
    # flip modes with a shell truth-string.
    if isinstance(args.worker_pool_size, bool):
        parser.error("--worker-pool-size must be an integer, not a boolean")
    if isinstance(args.worker_pool_queue_capacity, bool):
        parser.error("--worker-pool-queue-capacity must be an integer, not a boolean")
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error("--tls-cert and --tls-key must be provided together")
    auth = None
    if args.auth:
        if not CredentialStore(args.root).exists():
            parser.error("owner credentials are not initialized; run: python3 -m factory.control_center.auth init --root <runtime>")
        auth = AuthManager(args.root)
    bindings = []
    if args.external_worker_bindings:
        try:
            bindings = load_external_worker_bindings(args.external_worker_bindings)
        except ValueError as exc:
            parser.error(f"invalid external worker binding config: {exc}")
    if args.local_code_chat and not args.auth:
        parser.error("--local-code-chat requires --auth")
    service = ControlCenterService(
        args.root,
        token=os.environ.get("AISI_CC_TOKEN"),
        mode=args.mode,
        agents_dir=args.agents_dir,
        local_models_enabled=args.local_models,
        free_cloud_enabled=args.free_cloud,
        local_code_chat_enabled=args.local_code_chat,
        local_research_enabled=args.local_research,
        director_circuit=circuit,
        external_worker_bindings=bindings or None,
        # Automatic lease recovery in the long-running server process only.
        reaper_interval=5.0,
        worker_pool_size=int(args.worker_pool_size),
        worker_pool_queue_capacity=int(args.worker_pool_queue_capacity),
        source_snapshot_root=args.source_snapshot_root,
    )
    # FACTORY-HANDS-01 R2: install the model reviewer as a trusted opt-in
    # BEFORE the server starts accepting requests. Failure is fail-closed:
    # we bail with an honest error rather than silently serving code tasks
    # without a reviewer (which would strand them at BLOCKED).
    if args.model_reviewer_model:
        from ..model_reviewer import install_model_reviewer, ReviewerUnavailable, DEFAULT_TIMEOUT_S
        timeout = int(args.model_reviewer_timeout) or DEFAULT_TIMEOUT_S
        try:
            install_model_reviewer(service, args.model_reviewer_model,
                                    timeout_seconds=timeout)
        except ReviewerUnavailable as exc:
            service.close()
            parser.error(f"model reviewer install failed: {exc}")
        print(f"Model reviewer: INSTALLED (model={args.model_reviewer_model}, "
              f"timeout={timeout}s)")
    else:
        print("Model reviewer: DISABLED (code tasks stay BLOCKED)")
    try:
        service.openrouter_keys = OpenRouterKeyManager(args.openrouter_key_file, circuit=circuit)
    except (KeyStorageError, OSError) as exc:
        service.close()
        parser.error(f"OpenRouter key file: {exc}")
    server = serve(service, args.host, args.port, auth=auth, secure_cookie=bool(args.tls_cert))
    if args.tls_cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(args.tls_cert, args.tls_key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    address = server.server_address
    scheme = "https" if args.tls_cert else "http"
    print(f"AISI LAB FACTORY Control Center: {scheme}://{address[0]}:{address[1]}/")
    flags = service._model_flags_snapshot() if hasattr(service, "_model_flags_snapshot") else {}
    model_calls = flags.get("external_model_calls", "DISABLED")
    channel = (f"ENABLED ({len(bindings)} binding(s))" if bindings else "DISABLED")
    print(f"Mode: {args.mode.upper()}. Auth: {'ON' if auth else 'OFF'}. Bind: loopback only. "
          f"External model calls: {model_calls}. External worker channel: {channel}.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()
        server.server_close()
    finally:
        service.close()


if __name__ == "__main__":
    main()

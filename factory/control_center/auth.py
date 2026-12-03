"""M8-B1 local authentication: owner + member accounts, server sessions, CSRF.

The owner's original single password (auth/credentials.json) stays the
owner's account: login without a login name keeps working.  Members are
rows in auth/users.db and spend from the owner's OpenRouter key; every
reservation records the member's login (see director_circuit.SpendLedger).
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import getpass
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import sys
import time
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterator

SESSION_TTL = 7 * 24 * 3600      # idle: a session lives a week without activity
SESSION_MAX = 30 * 24 * 3600     # absolute: re-enter the password at least monthly
BOOTSTRAP_TTL = 300


class AuthError(PermissionError):
    pass


class _OSSL_PARAM(ctypes.Structure):
    _fields_ = [
        ("key", ctypes.c_char_p),
        ("data_type", ctypes.c_uint),
        ("data", ctypes.c_void_p),
        ("data_size", ctypes.c_size_t),
        ("return_size", ctypes.c_size_t),
    ]


def argon2id(password: str, salt: bytes, *, iterations: int = 3,
             memory_kib: int = 65536, lanes: int = 4, length: int = 32) -> bytes:
    """Argon2id via the local OpenSSL 3 libcrypto provider (no external service)."""
    try:
        return _argon2id_openssl(password, salt, iterations=iterations,
                                 memory_kib=memory_kib, lanes=lanes, length=length)
    except AuthError:
        # OpenSSL < 3.2 (Ubuntu 24.04 ships 3.0) has no ARGON2ID; the distro
        # package python3-argon2 provides the same KDF.  Same parameters,
        # same output, so a hash made by one path verifies with the other.
        try:
            from argon2.low_level import Type, hash_secret_raw
        except ImportError:
            raise AuthError("ARGON2ID is unavailable (no OpenSSL 3.2+ and no python3-argon2)") from None
        return hash_secret_raw(password.encode("utf-8"), salt, time_cost=iterations,
                               memory_cost=memory_kib, parallelism=lanes,
                               hash_len=length, type=Type.ID)


def _argon2id_openssl(password: str, salt: bytes, *, iterations: int, memory_kib: int,
                      lanes: int, length: int) -> bytes:
    library_name = ctypes.util.find_library("crypto")
    if not library_name:
        raise AuthError("libcrypto with ARGON2ID is required for Argon2id credentials")
    lib = ctypes.CDLL(library_name)
    lib.OSSL_PARAM_construct_octet_string.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t]
    lib.OSSL_PARAM_construct_octet_string.restype = _OSSL_PARAM
    lib.OSSL_PARAM_construct_uint.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint)]
    lib.OSSL_PARAM_construct_uint.restype = _OSSL_PARAM
    lib.OSSL_PARAM_construct_end.restype = _OSSL_PARAM
    lib.EVP_KDF_fetch.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.EVP_KDF_fetch.restype = ctypes.c_void_p
    lib.EVP_KDF_CTX_new.argtypes = [ctypes.c_void_p]
    lib.EVP_KDF_CTX_new.restype = ctypes.c_void_p
    lib.EVP_KDF_derive.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                   ctypes.POINTER(_OSSL_PARAM)]
    lib.EVP_KDF_derive.restype = ctypes.c_int
    lib.EVP_KDF_CTX_free.argtypes = [ctypes.c_void_p]
    lib.EVP_KDF_free.argtypes = [ctypes.c_void_p]

    pwd = password.encode("utf-8")
    it, mem, ln = (ctypes.c_uint(iterations), ctypes.c_uint(memory_kib), ctypes.c_uint(lanes))
    params = (_OSSL_PARAM * 7)(
        lib.OSSL_PARAM_construct_octet_string(b"pass", pwd, len(pwd)),
        lib.OSSL_PARAM_construct_octet_string(b"salt", salt, len(salt)),
        lib.OSSL_PARAM_construct_uint(b"iter", ctypes.byref(it)),
        lib.OSSL_PARAM_construct_uint(b"memcost", ctypes.byref(mem)),
        lib.OSSL_PARAM_construct_uint(b"lanes", ctypes.byref(ln)),
        lib.OSSL_PARAM_construct_end(),
        _OSSL_PARAM(),
    )
    kdf = lib.EVP_KDF_fetch(None, b"ARGON2ID", None)
    if not kdf:
        raise AuthError("ARGON2ID is unavailable in the local OpenSSL provider")
    ctx = lib.EVP_KDF_CTX_new(kdf)
    out = ctypes.create_string_buffer(length)
    try:
        if lib.EVP_KDF_derive(ctx, out, length, params) != 1:
            raise AuthError("Argon2id derivation failed")
        return out.raw
    finally:
        lib.EVP_KDF_CTX_free(ctx)
        lib.EVP_KDF_free(kdf)


MIN_PASSWORD = 10


def hash_password(password: str, *, scheme: str = "argon2id") -> dict[str, Any]:
    """Salted password record; never contains the password itself."""
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise AuthError(f"password must be at least {MIN_PASSWORD} characters")
    if scheme not in {"argon2id", "scrypt"}:
        raise AuthError("scheme must be argon2id or scrypt")
    salt = secrets.token_bytes(16)
    if scheme == "argon2id":
        try:
            digest = argon2id(password, salt)
        except AuthError:
            # Minimal, local-only fallback: some runtimes expose neither
            # OpenSSL ARGON2ID nor python3-argon2 (observed on the Debian/
            # Python 3.12 runtime).  scrypt is already a supported scheme in
            # verify_password(), so no security policy changes.
            scheme = "scrypt"
    if scheme == "argon2id":
        return {
            "scheme": "argon2id", "t": 3, "m": 65536, "p": 4, "len": 32,
            "salt": base64.b64encode(salt).decode("ascii"),
            "hash": base64.b64encode(digest).decode("ascii"),
        }
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return {
        "scheme": "scrypt", "n": 2**14, "r": 8, "p": 1,
        "salt": base64.b64encode(salt).decode("ascii"),
        "hash": base64.b64encode(digest).decode("ascii"),
    }


def verify_password(data: dict[str, Any], password: str) -> bool:
    scheme = data.get("scheme", "scrypt")
    salt = base64.b64decode(data["salt"])
    expected = base64.b64decode(data["hash"])
    if scheme == "scrypt":
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=salt,
            n=data["n"], r=data["r"], p=data["p"], dklen=len(expected),
        )
    elif scheme == "argon2id":
        actual = argon2id(password, salt, iterations=data["t"],
                          memory_kib=data["m"], lanes=data["p"], length=len(expected))
    else:
        raise AuthError(f"unsupported credential scheme: {scheme}")
    return hmac.compare_digest(actual, expected)


class CredentialStore:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.directory = self.root / "auth"
        self.path = self.directory / "credentials.json"

    def initialize(self, password: str, *, scheme: str = "argon2id") -> dict[str, Any]:
        data = hash_password(password, scheme=scheme)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        from ..release_config import atomic_json
        atomic_json(self.path, data)
        # Also invalidate owner sessions for CLI password changes / credential upgrades.
        sessions = self.directory / "sessions.db"
        if sessions.exists():
            with sqlite3.connect(sessions) as db:
                columns = {r[1] for r in db.execute("PRAGMA table_info(sessions)")}
                db.execute("DELETE FROM sessions WHERE role='owner'" if "role" in columns else "DELETE FROM sessions")
        return {"created": True, "scheme": data["scheme"], "path": "auth/credentials.json"}

    def exists(self) -> bool:
        return self.path.is_file()

    def record(self) -> dict[str, Any]:
        if not self.exists():
            raise AuthError("owner credentials are not initialized")
        return json.loads(self.path.read_text(encoding="utf-8"))

    def scheme(self) -> str:
        if not self.exists():
            return "none"
        return self.record().get("scheme", "scrypt")

    def verify(self, password: str) -> bool:
        return verify_password(self.record(), password)

    def upgrade(self, password: str, *, scheme: str = "argon2id") -> dict[str, Any]:
        if not self.verify(password):
            raise AuthError("current password is incorrect")
        return self.initialize(password, scheme=scheme)


LOGIN_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,31}")
ROLES = ("owner", "member")
DEFAULT_MEMBER_LIMIT_USD = 5.0   # a member's paid calls per calendar month (UTC) unless the owner sets otherwise
MAX_MEMBER_LIMIT_USD = 10000.0


class UserStore:
    """auth/users.db: one row per person who may log in.

    The owner row mirrors auth/credentials.json (the original single
    password), so the old password keeps working and changing the owner's
    password here rewrites that file too.  Hashes never leave this class.
    """

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.directory = self.root / "auth"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db_path = self.directory / "users.db"
        self.credentials = CredentialStore(self.root)
        with self.connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS users ("
                "login TEXT PRIMARY KEY, display_name TEXT NOT NULL, "
                "role TEXT NOT NULL CHECK (role IN ('owner','member')), "
                "password_hash TEXT NOT NULL, created_at REAL NOT NULL, "
                "disabled INTEGER NOT NULL DEFAULT 0)"
            )
            if "spend_limit_usd" not in {r[1] for r in conn.execute("PRAGMA table_info(users)")}:
                # Monthly cap for a member's paid calls on the owner's key; NULL for the owner.
                conn.execute("ALTER TABLE users ADD COLUMN spend_limit_usd REAL")
                conn.execute("UPDATE users SET spend_limit_usd=? WHERE role='member'", (DEFAULT_MEMBER_LIMIT_USD,))
        try:
            self.db_path.chmod(0o600)
        except OSError:
            pass
        self.migrate_owner()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _owner_profile(self) -> tuple[str, str]:
        """Owner login/name from the workspace profile, if the runtime has one."""
        db = self.root / "factory.db"
        if db.is_file():
            try:
                conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
                try:
                    row = conn.execute("SELECT login, display_name FROM installation_owner "
                                       "WHERE singleton=1").fetchone()
                finally:
                    conn.close()
                if row and row[0] and LOGIN_RE.fullmatch(str(row[0]).lower()):
                    return str(row[0]).lower(), str(row[1] or row[0])
            except sqlite3.Error:
                pass
        return "owner", "Владелец"

    def migrate_owner(self) -> None:
        """Existing single password → the owner account (idempotent)."""
        if not self.credentials.exists():
            return
        record = json.dumps(self.credentials.record(), sort_keys=True)
        with self.connect() as conn:
            row = conn.execute("SELECT login, password_hash FROM users WHERE role='owner'").fetchone()
            if row is None:
                login, name = self._owner_profile()
                if conn.execute("SELECT 1 FROM users WHERE login=?", (login,)).fetchone():
                    login = "owner"
                conn.execute("INSERT INTO users (login, display_name, role, password_hash, created_at, disabled) "
                             "VALUES (?,?,?,?,?,0)", (login, name, "owner", record, time.time()))
            elif row["password_hash"] != record:
                # credentials.json is the owner's source of truth (CLI init/upgrade write it).
                conn.execute("UPDATE users SET password_hash=? WHERE login=?", (record, row["login"]))

    @staticmethod
    def _public(row: sqlite3.Row) -> dict[str, Any]:
        return {"login": row["login"], "display_name": row["display_name"], "role": row["role"],
                "created_at": row["created_at"], "disabled": bool(row["disabled"]),
                "spend_limit_usd": row["spend_limit_usd"]}

    @staticmethod
    def normalize_login(login: Any) -> str:
        if not isinstance(login, str) or not LOGIN_RE.fullmatch(login.strip().lower()):
            raise AuthError("login must be 2-32 latin letters, digits, '.', '_' or '-'")
        return login.strip().lower()

    def owner(self) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE role='owner'").fetchone()
        return self._public(row) if row else None

    def get(self, login: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE login=?", (login,)).fetchone()
        return self._public(row) if row else None

    def list(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY role DESC, created_at, login").fetchall()
        return [self._public(r) for r in rows]

    def add(self, login: str, password: str, *, display_name: str | None = None,
            role: str = "member") -> dict[str, Any]:
        login = self.normalize_login(login)
        if role not in ROLES:
            raise AuthError("role must be owner or member")
        if role == "owner":
            raise AuthError("there is exactly one owner; it comes from the owner password")
        name = (display_name or login).strip()
        if not 1 <= len(name) <= 80 or any(ord(c) < 32 for c in name):
            raise AuthError("invalid display name")
        record = json.dumps(hash_password(password), sort_keys=True)
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM users WHERE login=?", (login,)).fetchone():
                raise AuthError("login already exists")
            conn.execute("INSERT INTO users (login, display_name, role, password_hash, created_at, disabled, "
                         "spend_limit_usd) VALUES (?,?,?,?,?,0,?)",
                         (login, name, role, record, time.time(), DEFAULT_MEMBER_LIMIT_USD))
        return self.get(login)

    def set_spend_limit(self, login: str, usd: Any) -> dict[str, Any]:
        user = self.get(login)
        if not user:
            raise AuthError("unknown login")
        if user["role"] == "owner":
            raise AuthError("the owner's spending is capped by the factory limit, not a per-account one")
        try:
            value = float(usd)
        except (TypeError, ValueError):
            raise AuthError("spend limit must be a number of dollars") from None
        if not 0 <= value <= MAX_MEMBER_LIMIT_USD:
            raise AuthError(f"spend limit must be 0..{MAX_MEMBER_LIMIT_USD:g} USD per month")
        with self.connect() as conn:
            conn.execute("UPDATE users SET spend_limit_usd=? WHERE login=?", (round(value, 2), login))
        return self.get(login)

    def set_password(self, login: str, password: str) -> dict[str, Any]:
        user = self.get(login)
        if not user:
            raise AuthError("unknown login")
        if user["role"] == "owner":
            self.credentials.initialize(password)
            self.migrate_owner()
        else:
            record = json.dumps(hash_password(password), sort_keys=True)
            with self.connect() as conn:
                conn.execute("UPDATE users SET password_hash=? WHERE login=?", (record, login))
        return self.get(login)

    def set_disabled(self, login: str, disabled: bool) -> dict[str, Any]:
        user = self.get(login)
        if not user:
            raise AuthError("unknown login")
        if user["role"] == "owner" and disabled:
            raise AuthError("the owner account cannot be disabled")
        with self.connect() as conn:
            conn.execute("UPDATE users SET disabled=? WHERE login=?", (1 if disabled else 0, login))
        return self.get(login)

    def authenticate(self, login: str | None, password: str) -> dict[str, Any] | None:
        """None login = the owner (old password-only form)."""
        self.migrate_owner()
        with self.connect() as conn:
            if login is None:
                row = conn.execute("SELECT * FROM users WHERE role='owner'").fetchone()
            else:
                row = conn.execute("SELECT * FROM users WHERE login=?", (login,)).fetchone()
        if row is None:
            # Burn comparable time so unknown logins are not cheaper to probe.
            hashlib.scrypt(password.encode("utf-8"), salt=b"0" * 16, n=2**14, r=8, p=1, dklen=32)
            return None
        ok = verify_password(json.loads(row["password_hash"]), password)
        if not ok or row["disabled"]:
            return None
        return self._public(row)


class SessionStore:
    def __init__(self, root: str | Path):
        self.directory = Path(root).resolve() / "auth"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        self.db_path = self.directory / "sessions.db"
        self.db_path.touch(mode=0o600, exist_ok=True)
        self.db_path.chmod(0o600)
        with self.connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS sessions ("
                "session_id TEXT PRIMARY KEY, csrf_token TEXT NOT NULL, actor TEXT NOT NULL, "
                "created_at REAL NOT NULL, expires_at REAL NOT NULL, last_seen REAL NOT NULL)"
            )
            columns = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
            # Sessions created before accounts existed belong to the owner.
            if "login" not in columns:
                conn.execute("ALTER TABLE sessions ADD COLUMN login TEXT")
            if "role" not in columns:
                conn.execute("ALTER TABLE sessions ADD COLUMN role TEXT NOT NULL DEFAULT 'owner'")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def create(self, actor: str = "owner", *, login: str | None = None,
               role: str = "owner") -> dict[str, Any]:
        now = time.time()
        row = {
            "session_id": secrets.token_urlsafe(32),
            "csrf_token": secrets.token_urlsafe(24),
            "actor": actor,
            "created_at": now,
            "expires_at": now + SESSION_TTL,
            "last_seen": now,
            "login": login,
            "role": role,
        }
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO sessions (session_id,csrf_token,actor,created_at,expires_at,last_seen,login,role) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (row["session_id"], row["csrf_token"], row["actor"],
                 row["created_at"], row["expires_at"], row["last_seen"], login, role),
            )
        return row
    def get(self, session_id: str | None) -> dict[str, Any] | None:
        if not session_id:
            return None
        now = time.time()
        with self.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ? AND expires_at > ?", (session_id, now)
            ).fetchone()
        return dict(row) if row else None

    def touch(self, session_id: str) -> None:
        with self.connect() as conn:
            now = time.time()
            # Sliding expiry: activity extends the session, never past SESSION_MAX from login.
            conn.execute("UPDATE sessions SET last_seen = ?, expires_at = MIN(created_at + ?, ? + ?) WHERE session_id = ?",
                         (now, SESSION_MAX, now, SESSION_TTL, session_id))

    def delete(self, session_id: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))

    def delete_for_login(self, login: str) -> int:
        with self.connect() as conn:
            return conn.execute("DELETE FROM sessions WHERE login = ?", (login,)).rowcount

    def count(self) -> int:
        with self.connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM sessions WHERE expires_at > ?", (time.time(),)).fetchone()[0]


_LOGIN_OMITTED = object()


class SpendLimitReached(PermissionError):
    """A member's monthly cap is used up: refuse before any paid call (HTTP 402)."""


def member_spend_limit(root: str | Path, login: str | None) -> Decimal | None:
    """A member's monthly cap in USD; None only for the owner or an unassigned internal reservation.

    Read-only and side-effect free: SpendLedger calls it before every paid reservation.
    """
    db = Path(root).resolve() / "auth" / "users.db"
    if not login:
        return None
    if not db.is_file():
        raise SpendLimitReached("Account database is unavailable; spending is blocked")
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        try:
            columns = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
            if "spend_limit_usd" not in columns:
                legacy = conn.execute("SELECT role FROM users WHERE login=?", (login,)).fetchone()
                row = (legacy[0], None) if legacy else None
            else:
                row = conn.execute("SELECT role, spend_limit_usd FROM users WHERE login=?", (login,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        raise SpendLimitReached("Account allowance is unavailable; spending is blocked") from None
    if row is None:
        raise SpendLimitReached("Unknown account; spending is blocked")
    if row[0] == "owner":
        return None
    if row[0] != "member":
        raise SpendLimitReached("Invalid account role; spending is blocked")
    return Decimal(str(DEFAULT_MEMBER_LIMIT_USD if row[1] is None else row[1]))


class AuthManager:
    def __init__(self, root: str | Path):
        self.credentials = CredentialStore(root)
        self.root = root
        self.sessions = SessionStore(root)
        self.users = UserStore(root)
        self.bootstrap: dict[str, float] = {}
        import threading
        from collections import deque
        self._login_lock = threading.Lock()
        self._login_attempts = deque()

    def _allow_login(self):
        # Global bound also protects a reverse-proxied loopback server and expensive hashes.
        with self._login_lock:
            now = time.monotonic()
            while self._login_attempts and self._login_attempts[0] <= now - 60:
                self._login_attempts.popleft()
            if len(self._login_attempts) >= 20:
                raise AuthError("Too many login attempts; try again in one minute")
            self._login_attempts.append(now)

    def issue_bootstrap(self) -> str:
        now = time.time()
        self.bootstrap = {k: v for k, v in self.bootstrap.items() if v > now}
        if len(self.bootstrap) >= 2048:
            self.bootstrap.pop(next(iter(self.bootstrap)))
        token = secrets.token_urlsafe(24)
        self.bootstrap[token] = now + BOOTSTRAP_TTL
        return token

    def validate_bootstrap(self, token: str | None) -> bool:
        if not token:
            return False
        expiry = self.bootstrap.get(token)
        return bool(expiry and expiry > time.time())

    def _profile_login(self) -> str | None:
        try:
            from .store import ControlStore
            from .owner_workspace import owner_profile
            return owner_profile(ControlStore(self.root).db)["login"]
        except Exception:
            return None

    def login(self, password: str, bootstrap_token: str | None, *, login=_LOGIN_OMITTED) -> dict[str, Any]:
        self._allow_login()
        if not self.validate_bootstrap(bootstrap_token):
            raise AuthError("invalid or expired login token")
        if login is _LOGIN_OMITTED:
            # The old password-only form: the owner's password.
            user = self.users.authenticate(None, password)
            if user is None:
                raise AuthError("invalid password")
        else:
            # Login is public profile data; compare strings without encoding untrusted Unicode.
            if not isinstance(login, str) or not login:
                raise AuthError("invalid login or password")
            profile_login = self._profile_login()
            if login == profile_login:
                user = self.users.authenticate(None, password)
            else:
                try:
                    name = UserStore.normalize_login(login)
                except AuthError:
                    raise AuthError("invalid login or password") from None
                user = self.users.authenticate(name, password)
                # The owner logs in by the current profile login only (a renamed
                # profile retires the old name); without a profile, by the row login.
                if user is not None and user["role"] == "owner" and profile_login is not None:
                    user = None
            if user is None:
                raise AuthError("invalid login or password")
        actor = "owner" if user["role"] == "owner" else user["login"]
        self.bootstrap.pop(bootstrap_token, None)
        return self.sessions.create(actor, login=user["login"], role=user["role"])

    def logout(self, session_id: str) -> None:
        self.sessions.delete(session_id)

    def session(self, session_id: str | None) -> dict[str, Any] | None:
        """Live session with its account; a disabled account has no session."""
        session = self.sessions.get(session_id)
        if not session:
            return None
        if not session.get("login"):
            owner = self.users.owner()
            session["login"] = owner["login"] if owner else "owner"
            session["role"] = "owner"
        user = self.users.get(session["login"])
        if session.get("role") != "owner" and (user is None or user["disabled"] or user["role"] != "member"):
            self.sessions.delete(session["session_id"])
            return None
        session["display_name"] = (user or {}).get("display_name", session["login"])
        return session

    def validate(self, session_id: str | None, csrf: str | None) -> dict[str, Any]:
        session = self.session(session_id)
        if not session:
            raise AuthError("session missing or expired")
        if not csrf or not hmac.compare_digest(csrf, session["csrf_token"]):
            raise AuthError("CSRF token mismatch")
        self.sessions.touch(session_id)
        return session

    # --- owner-only account management (server checks the role first) ---
    def add_user(self, login: str, password: str, display_name: str | None = None) -> dict[str, Any]:
        profile_login = self._profile_login()
        if (isinstance(login, str) and profile_login is not None
                and login.strip().lower() == str(profile_login).lower()):
            raise AuthError("login already exists")
        return self.users.add(login, password, display_name=display_name)

    def set_password(self, login: str, password: str) -> dict[str, Any]:
        user = self.users.set_password(UserStore.normalize_login(login), password)
        self.sessions.delete_for_login(user["login"])
        return user

    def set_spend_limit(self, login: str, usd: Any) -> dict[str, Any]:
        return self.users.set_spend_limit(UserStore.normalize_login(login), usd)

    def set_disabled(self, login: str, disabled: bool) -> dict[str, Any]:
        user = self.users.set_disabled(UserStore.normalize_login(login), disabled)
        if disabled:
            self.sessions.delete_for_login(user["login"])
        return user


def main() -> None:  # pragma: no cover - manual entrypoint
    import argparse

    parser = argparse.ArgumentParser(prog="python3 -m factory.control_center.auth")
    parser.add_argument("command", choices=["init", "status", "upgrade", "add-user", "passwd", "disable", "enable",
                                            "users", "limit"])
    parser.add_argument("--root", default="demo_runtime")
    parser.add_argument("--login", default=None, help="account login for add-user/passwd/disable/enable")
    parser.add_argument("--name", default=None, help="display name for add-user")
    parser.add_argument("--usd", default=None, help="limit: a member's monthly spend cap in USD (default 5)")
    parser.add_argument("--password", default=None, help="not recommended; visible in process list")
    parser.add_argument("--password-stdin", action="store_true", help="read the password from stdin")
    parser.add_argument("--scheme", default="argon2id", choices=["argon2id", "scrypt"])
    args = parser.parse_args()
    store = CredentialStore(args.root)
    if args.command == "status":
        users = UserStore(args.root).list() if store.exists() else []
        print(json.dumps({"initialized": store.exists(), "scheme": store.scheme(),
                          "sessions": SessionStore(args.root).count(),
                          "users": len(users)}, ensure_ascii=False, indent=2))
        return
    if args.command == "users":
        print(json.dumps(UserStore(args.root).list(), ensure_ascii=False, indent=2))
        return
    if args.command in {"add-user", "passwd", "disable", "enable", "limit"}:
        if not store.exists():
            parser.error("owner credentials are not initialized; run init first")
        if not args.login:
            parser.error("--login is required")
    if args.command == "limit":
        if args.usd is None:
            parser.error("--usd is required")
        print(json.dumps(AuthManager(args.root).set_spend_limit(args.login, args.usd), ensure_ascii=False, indent=2))
        return
    if args.command in {"disable", "enable"}:
        manager = AuthManager(args.root)
        result = manager.set_disabled(args.login, args.command == "disable")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\n")
    elif args.password is not None:
        password = args.password
    else:
        password = getpass.getpass("Password: ")
    if args.command == "init":
        result = store.initialize(password, scheme=args.scheme)
        UserStore(args.root)  # the password becomes the owner account
    elif args.command == "upgrade":
        result = store.upgrade(password, scheme=args.scheme)
        UserStore(args.root)
    elif args.command == "add-user":
        result = AuthManager(args.root).add_user(args.login, password, args.name)
    else:
        result = AuthManager(args.root).set_password(args.login, password)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

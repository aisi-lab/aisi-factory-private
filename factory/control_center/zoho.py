"""Zoho Mail integration with a dedicated secret store and owner-gated sending."""

from __future__ import annotations

import imaplib
import json
import os
import smtplib
import ssl
import time
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from ..ids import new_id, utc_now

DEFAULT_SMTP = ("smtp.zoho.com", 587)
DEFAULT_IMAP = ("imap.zoho.com", 993)


class SecretStore:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        override = os.environ.get("AISI_ZOHO_SECRET_PATH")
        self.directory = Path(override).resolve().parent if override else self.root / "secrets"
        self.path = Path(override).resolve() if override else self.directory / "zoho.json"

    def exists(self) -> bool:
        return self.path.is_file()

    def save(self, *, email: str, app_password: str,
             smtp_host: str = DEFAULT_SMTP[0], smtp_port: int = DEFAULT_SMTP[1],
             imap_host: str = DEFAULT_IMAP[0], imap_port: int = DEFAULT_IMAP[1],
             internal_domain: str | None = None) -> dict[str, Any]:
        if "@" not in email or not app_password:
            raise ValueError("email and app password are required")
        self.directory.mkdir(parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        payload = {
            "email": email,
            "app_password": app_password,
            "smtp_host": smtp_host,
            "smtp_port": smtp_port,
            "imap_host": imap_host,
            "imap_port": imap_port,
            "internal_domain": internal_domain or email.split("@", 1)[1],
            "updated_at": utc_now(),
        }
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(self.path, 0o600)
        return {"configured": True, "email": self.masked_email(), "path": "secrets/zoho.json"}

    def load(self) -> dict[str, Any]:
        if not self.exists():
            raise RuntimeError("Zoho secret is not configured")
        return json.loads(self.path.read_text(encoding="utf-8"))

    def masked_email(self) -> str:
        if not self.exists():
            return "NOT_CONFIGURED"
        email = self.load()["email"]
        name, domain = email.split("@", 1)
        return f"{name[:2]}***@{domain}"


class ZohoMailService:
    def __init__(self, service):
        self.service = service
        self.store = SecretStore(service.root)
        self.db = service.factory.db
        self.events = service.factory.events
        self.gate = service.factory.gate
        with self.db.connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS mail_confirmations ("
                "confirmation_id TEXT PRIMARY KEY, subject TEXT NOT NULL, recipients TEXT NOT NULL, "
                "body_sha256 TEXT NOT NULL, status TEXT NOT NULL, requested_by TEXT NOT NULL, "
                "approved_by TEXT, created_at TEXT NOT NULL, expires_at REAL NOT NULL)"
            )

    def status(self) -> dict[str, Any]:
        return {
            "configured": self.store.exists(),
            "email": self.store.masked_email(),
            "secret_path": "secrets/zoho.json (mode 0600)",
            "agents_have_secret_access": False,
        }

    def test_connection(self) -> dict[str, Any]:
        cfg = self.store.load()
        result: dict[str, Any] = {"smtp": False, "imap": False, "error": None}
        try:
            context = ssl.create_default_context()
            with smtplib.SMTP(cfg["smtp_host"], int(cfg["smtp_port"]), timeout=20) as smtp:
                smtp.starttls(context=context)
                smtp.login(cfg["email"], cfg["app_password"])
                result["smtp"] = True
            with imaplib.IMAP4_SSL(cfg["imap_host"], int(cfg["imap_port"]), ssl_context=context) as imap:
                imap.login(cfg["email"], cfg["app_password"])
                result["imap"] = True
        except Exception as exc:
            result["error"] = type(exc).__name__
        self.events.append(
            "zoho.connection_tested",
            actor="control-center",
            detail={"smtp": result["smtp"], "imap": result["imap"], "error": result["error"],
                    "password_disclosed": False},
        )
        return result

    def request_send(self, subject: str, body: str, recipients: list[str],
                     requested_by: str = "operator") -> dict[str, Any]:
        if not recipients:
            raise ValueError("recipients are required")
        import hashlib

        cfg = self.store.load()
        domain = cfg["internal_domain"]
        external = [r for r in recipients if not r.endswith("@" + domain)]
        confirmation_id = new_id("mailconf")
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO mail_confirmations (confirmation_id,subject,recipients,body_sha256,status,"
                "requested_by,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?)",
                (confirmation_id, subject, json.dumps(recipients),
                 hashlib.sha256(body.encode("utf-8")).hexdigest(),
                 "PENDING" if external else "READY", requested_by, utc_now(), time.time() + 3600),
            )
        self.events.append(
            "zoho.send_requested", actor=requested_by,
            detail={"confirmation_id": confirmation_id, "external_recipients": len(external),
                    "password_disclosed": False},
        )
        return {"confirmation_id": confirmation_id, "status": "PENDING" if external else "READY",
                "external_recipients": external}

    def pending(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT confirmation_id,subject,recipients,status,requested_by,created_at "
                "FROM mail_confirmations WHERE status IN ('PENDING','READY') ORDER BY created_at"
            ).fetchall()
        return [dict(r) for r in rows]

    def approve(self, confirmation_id: str) -> dict[str, Any]:
        self.gate.require("human-owner", "MAIL_EXTERNAL_APPROVE", confirmation_id)
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM mail_confirmations WHERE confirmation_id = ?", (confirmation_id,)
            ).fetchone()
            if not row or row["expires_at"] <= time.time():
                raise ValueError("confirmation not found or expired")
            conn.execute(
                "UPDATE mail_confirmations SET status='APPROVED', approved_by='owner' WHERE confirmation_id=?",
                (confirmation_id,),
            )
        self.events.append(
            "zoho.owner_approved", actor="owner",
            detail={"confirmation_id": confirmation_id, "password_disclosed": False},
        )
        return {"confirmation_id": confirmation_id, "status": "APPROVED"}

    def send(self, confirmation_id: str, body: str) -> dict[str, Any]:
        self.gate.require("human-owner", "MAIL_SEND", confirmation_id)
        cfg = self.store.load()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM mail_confirmations WHERE confirmation_id = ?", (confirmation_id,)
            ).fetchone()
            if not row or row["status"] not in {"READY", "APPROVED"}:
                raise ValueError("confirmation is missing or not approved")
            if row["expires_at"] <= time.time():
                raise ValueError("confirmation expired")
        import hashlib

        if hashlib.sha256(body.encode("utf-8")).hexdigest() != row["body_sha256"]:
            raise ValueError("message body changed after confirmation")
        recipients = json.loads(row["recipients"])
        message = EmailMessage()
        message["From"] = cfg["email"]
        message["To"] = ", ".join(recipients)
        message["Subject"] = row["subject"]
        message.set_content(body)
        with smtplib.SMTP(cfg["smtp_host"], int(cfg["smtp_port"]), timeout=30) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(cfg["email"], cfg["app_password"])
            smtp.send_message(message)
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE mail_confirmations SET status='SENT' WHERE confirmation_id=?", (confirmation_id,)
            )
        self.events.append(
            "zoho.sent", actor="control-center",
            detail={"confirmation_id": confirmation_id, "recipients": len(recipients),
                    "password_disclosed": False},
        )
        return {"confirmation_id": confirmation_id, "status": "SENT"}

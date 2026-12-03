"""Secure secret injection: password is read from stdin only, never from argv or logs."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..ids import utc_now
from .zoho import SecretStore


def main() -> None:  # pragma: no cover - manual entrypoint
    parser = argparse.ArgumentParser(prog="python3 -m factory.control_center.zoho_setup")
    parser.add_argument("--root", required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--password-stdin", action="store_true", required=True)
    parser.add_argument("--smtp-host", default=None)
    parser.add_argument("--smtp-port", type=int, default=None)
    parser.add_argument("--imap-host", default=None)
    parser.add_argument("--imap-port", type=int, default=None)
    parser.add_argument("--internal-domain", default=None)
    args = parser.parse_args()

    password = sys.stdin.readline().rstrip("\n")
    if not password:
        print("ERROR: empty password on stdin")
        return
    store = SecretStore(args.root)
    kwargs = {}
    if args.smtp_host:
        kwargs["smtp_host"] = args.smtp_host
    if args.smtp_port:
        kwargs["smtp_port"] = args.smtp_port
    if args.imap_host:
        kwargs["imap_host"] = args.imap_host
    if args.imap_port:
        kwargs["imap_port"] = args.imap_port
    if args.internal_domain:
        kwargs["internal_domain"] = args.internal_domain
    result = store.save(email=args.email, app_password=password, **kwargs)
    print(f"ZOHO_SECRET_SAVED email={result['email']} path={result['path']} at={utc_now()}")


if __name__ == "__main__":
    main()

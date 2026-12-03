"""One declarative self-hosted configuration; never execute shell configuration."""
from __future__ import annotations
import json
import os
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

DEFAULT_CONFIG = Path("/etc/aisi-selfhosted/settings.json")
DEFAULTS = {
    "schema": 1,
    "install_root": "/srv/aisi-selfhosted",
    "state_dir": "/srv/aisi-selfhosted/state",
    "runtime_image": "/srv/aisi-selfhosted/state/runtime.ext4",
    "runtime_quota_bytes": 4 * 1024**3,
    "runtime_reserve_bytes": 64 * 1024**2,
    "app_dir": "/srv/aisi-selfhosted/current",
    "release_dir": "/srv/aisi-selfhosted/releases",
    "runtime_dir": "/var/lib/aisi-selfhosted",
    "service_user": "aisi-selfhosted",
    "host": "127.0.0.1", "port": 8787,
    "spending_cap_usd": "1.00",
    "repository": "", "release_public_key": "",
    "github_token_file": "/etc/aisi-selfhosted/github-token",
    "openrouter_key_file": "/var/lib/aisi-selfhosted/private/openrouter",
    "code_execution": False,
}


def amount(value):
    if isinstance(value, bool):
        raise ValueError("Invalid spending limit")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Invalid spending limit") from None
    if not result.is_finite() or not 0 <= result <= 10000:
        raise ValueError("Spending limit must be 0..10000 USD")
    return result


def load(path=DEFAULT_CONFIG):
    path = Path(path)
    raw = path.read_bytes()
    if len(raw) > 16384:
        raise ValueError("Configuration is too large")
    return validate(json.loads(raw))


def validate(supplied):
    if not isinstance(supplied, dict) or set(supplied) - DEFAULTS.keys():
        raise ValueError("Unknown configuration fields")
    cfg = dict(DEFAULTS, **supplied)
    if any(not isinstance(cfg[k],str) for k in ('install_root','runtime_dir')):
        raise ValueError('Installation paths must be strings')
    derived = {"app_dir": str(Path(cfg["install_root"])/"current"),
               "release_dir": str(Path(cfg["install_root"])/"releases"),
               "state_dir": str(Path(cfg["install_root"])/"state"),
               "runtime_image": str(Path(cfg["install_root"])/"state/runtime.ext4"),
               "openrouter_key_file": str(Path(cfg["runtime_dir"])/"private/openrouter")}
    for key,value in derived.items():
        if key in supplied and supplied[key]!=value:
            raise ValueError("Inconsistent derived path: "+key)
        cfg[key]=value
    if type(cfg["schema"]) is not int or cfg["schema"] != 1 or cfg["host"] != "127.0.0.1":
        raise ValueError("Only authenticated loopback access is supported")
    if type(cfg["port"]) is not int or not 1024 <= cfg["port"] <= 65535:
        raise ValueError("Invalid port")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", cfg["service_user"]):
        raise ValueError("Invalid service user")
    for key in ("install_root", "state_dir", "runtime_image", "app_dir", "release_dir", "runtime_dir", "github_token_file", "openrouter_key_file"):
        value = cfg[key]
        if not isinstance(value, str) or not re.fullmatch(r"/[A-Za-z0-9_./-]+", value) or ".." in Path(value).parts:
            raise ValueError("Invalid configured path: " + key)
    if cfg["repository"] and not re.fullmatch(r"[A-Za-z0-9_.-]+/aisi-factory-private", cfg["repository"]):
        raise ValueError("Invalid GitHub repository")
    if type(cfg["code_execution"]) is not bool:
        raise ValueError("code_execution must be boolean")
    if cfg["service_user"] in {"root", "nobody"}:raise ValueError("Dedicated service user required")
    for key in ("install_root","runtime_dir"):
        value=Path(cfg[key])
        if not any(value.is_relative_to(base) and value!=Path(base) for base in ("/srv","/var/lib","/mnt")):
            raise ValueError("Install/runtime paths must be below /srv, /var/lib or /mnt")
    if Path(cfg["runtime_dir"]).is_relative_to(cfg["install_root"]) or Path(cfg["install_root"]).is_relative_to(cfg["runtime_dir"]):
        raise ValueError("Code and runtime must be disjoint")
    if cfg["github_token_file"] != str(DEFAULT_CONFIG.parent/"github-token"):
        raise ValueError("GitHub credential must stay in the root-owned config directory")
    size=cfg["runtime_quota_bytes"];reserve=cfg["runtime_reserve_bytes"]
    if type(size) is not int or not 1024**3<=size<=1024**4 or size%(1024**2):raise ValueError("Runtime quota must be 1..1024 GiB, in whole MiB")
    if type(reserve) is not int or not 16*1024**2<=reserve<=size//4:raise ValueError("Invalid storage reserve")
    amount(cfg["spending_cap_usd"])
    return cfg


def atomic_json(path, value, mode=0o600):
    import tempfile
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".writing-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def spending_cap(cfg):
    path = Path(cfg["runtime_dir"]) / "private" / "spending.json"
    if path.exists():
        return amount(json.loads(path.read_text())["total_cap_usd"])
    return amount(cfg["spending_cap_usd"])

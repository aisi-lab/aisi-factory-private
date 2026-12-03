"""Start the self-hosted application using one validated JSON settings file."""
from .selfhosted_settings import *
import os
from pathlib import Path


def server_arguments(cfg):
    return ["--root", cfg["runtime_dir"], "--host", cfg["host"], "--port", str(cfg["port"]),
            "--mode", "demo", "--auth", "--director-circuit", "--director-execute",
            "--director-paid-executors", "--director-image-generation", "--jev-backend", "openrouter",
            "--jev-approved-usd", str(spending_cap(cfg)), "--openrouter-key-file", cfg["openrouter_key_file"]]


def main():
    import sys
    cfg = load()
    from .control_center.storage_quota import verify_runtime_volume
    verify_runtime_volume(cfg)
    os.environ["TMPDIR"] = str(Path(cfg["runtime_dir"])/"tmp")
    # Never inherit provider credentials from the installing owner's shell.
    for key in list(os.environ):
        if any(s in key.upper() for s in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
            del os.environ[key]
    os.umask(0o077)
    os.environ["AISI_SELFHOSTED_CONFIG"] = str(DEFAULT_CONFIG)
    os.environ["AISI_SELFHOSTED_CODE_EXECUTION"] = "1" if cfg["code_execution"] else "0"
    sys.argv = ["factory"] + server_arguments(cfg)
    from .control_center.server import main as serve
    serve()


if __name__ == "__main__":
    main()

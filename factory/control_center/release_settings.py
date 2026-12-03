"""Owner-only self-hosted limits and update request. No privileged operations here."""
import json
import os
from pathlib import Path
from ..release_config import load, spending_cap, amount, atomic_json


def config(service):
    name = os.environ.get("AISI_SELFHOSTED_CONFIG")
    if not name:
        raise ValueError("Self-hosted settings are unavailable in this installation")
    cfg = load(name)
    if Path(cfg["runtime_dir"]).resolve() != Path(service.root).resolve():
        raise ValueError("Installation root mismatch")
    return cfg


def status(service):
    cfg = config(service)
    state = {"state": "idle", "message": "Обновления ещё не проверялись"}
    path = Path(cfg["state_dir"]) / "status.json"
    if path.exists():
        data = json.loads(path.read_text())
        state = {k: data.get(k) for k in ("state", "message", "at")}
    import shutil
    usage=shutil.disk_usage(cfg["runtime_dir"])
    return {"runtime_quota_bytes": cfg["runtime_quota_bytes"], "runtime_used_bytes": usage.used,
            "runtime_free_bytes": usage.free, "runtime_reserve_bytes": cfg["runtime_reserve_bytes"],
            "total_cap_usd": str(spending_cap(cfg)), "updates": state,
            "code_execution": cfg["code_execution"], "repository": cfg["repository"]}


def change(service, body):
    cfg = config(service)
    action = body.get("action")
    if action == "limit":
        cap = amount(body.get("total_cap_usd"))
        atomic_json(Path(cfg["runtime_dir"]) / "private/spending.json", {"total_cap_usd": str(cap)})
        service.director_circuit.ledger.limit = cap
    elif action == "update":
        if not cfg["repository"] or not cfg["release_public_key"]:
            raise ValueError("Signed release repository is not configured")
        path = Path(cfg["runtime_dir"]) / "update-request"
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            return {"state": "queued", "message": "Запрос уже ожидает обработки"}
        with os.fdopen(fd, "w") as f:
            f.write("check-and-apply\n")
        return {"state": "queued", "message": "Проверка обновления запрошена"}
    else:
        raise ValueError("Unknown self-hosted settings action")
    return status(service)

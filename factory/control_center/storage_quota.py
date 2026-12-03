"""Bound cumulative uploaded/published chat bytes; never follow storage links."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import shutil
import stat

CHAT_STORAGE_BYTES = 2 * 1024**3
MIN_FREE_BYTES = 256 * 1024**2


@contextmanager
def budget(root, incoming, error=ValueError):
    root = Path(root)
    check_runtime_capacity(root, incoming)
    fd = os.open(root / ".chat-storage.lock", os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        used = 0
        for folder in (root / "artifacts/uploads", root / "chat_attachments"):
            if folder.is_symlink():
                raise error("Unsafe chat storage")
            for base, directories, files in os.walk(folder, followlinks=False):
                directories[:] = [name for name in directories if not (Path(base)/name).is_symlink()]
                for name in files:
                    info = (Path(base)/name).lstat()
                    if stat.S_ISREG(info.st_mode):
                        used += info.st_size
        if incoming < 0 or used + incoming > CHAT_STORAGE_BYTES:
            raise error("Chat storage quota exceeded (2 GiB); remove unneeded files or contact the owner")
        if shutil.disk_usage(root).free - incoming < MIN_FREE_BYTES:
            raise error("Insufficient free space; at least 256 MiB must remain")
        yield
    finally:
        os.close(fd)


def verify_runtime_volume(cfg):
    """The installer mounts a fixed-size filesystem; never write below a lost mount."""
    root=Path(cfg["runtime_dir"])
    if not root.is_mount() or root.stat().st_dev==root.parent.stat().st_dev:
        raise ValueError("Runtime quota volume is not mounted; startup refused")
    info=os.statvfs(root)
    if info.f_blocks*info.f_frsize>cfg["runtime_quota_bytes"]:
        raise ValueError("Runtime filesystem exceeds configured hard quota")


def check_runtime_capacity(root, incoming=0):
    name=os.environ.get("AISI_SELFHOSTED_CONFIG")
    if not name:return
    from ..selfhosted_settings import load
    cfg=load(name)
    if Path(root).resolve()!=Path(cfg["runtime_dir"]).resolve():raise ValueError("Runtime quota root mismatch")
    verify_runtime_volume(cfg)
    free=shutil.disk_usage(root).free
    if incoming<0 or free-incoming<cfg["runtime_reserve_bytes"]:
        raise ValueError("Runtime storage quota nearly full; free space before starting another operation")

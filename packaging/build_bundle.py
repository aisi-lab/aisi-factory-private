#!/usr/bin/env python3
"""Build a clean release directly from source; never read runtime, credentials or Git history."""
from __future__ import annotations
import argparse
import ast
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile

REPO = Path(__file__).resolve().parents[1]
TOP = "aisi-factory"
MAX_TOTAL = 100 * 1024 * 1024
MAX_FILES = 2000
PACKAGING = {"build_installer.py", "build_bundle.py", "release.py", "installer.py", "install.sh", "first_run.py", "settings.example.json", "release-key.pub", "release-tests.py"}
SECRET = re.compile(rb"sk-(?:or-v1-|ant-|proj-)[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|AKIA[A-Z0-9]{16}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")
PERSONAL = re.compile((r"/(?:home|Users)/" + "le" + r"nar(?:/|\b)|/etc/aisi-" + r"factory(?:/|\b)|" + "lenarai" + r"-server|148\.251\.2\.145|" + "Ле" + "нар").encode())
FORBIDDEN = re.compile(r"(?:^|/)(?:\.git|runtime|artifacts|auth|logs?|__pycache__)(?:/|$)|\.(?:pyc|key|pem|p12|db|sqlite3?|env|log)$|(?:-wal|-shm)$",re.I)


class UnsafeBundle(ValueError):
    pass


def selected(rel):
    path = PurePosixPath(rel)
    if rel == "README.md":
        return True
    if path.parts[0] == "packaging":
        return len(path.parts) == 2 and path.name in PACKAGING
    if rel.startswith("factory/"):
        if path.parts[1] in ("clients", "deploy"):
            return False
        if path.suffix == ".py":
            return True
        if rel.startswith("factory/control_center/static/"):
            return path.suffix in (".js", ".css", ".html", ".svg", ".png", ".ico", ".webmanifest")
        return rel == "factory/brand_assets/BRAND_REGISTRY.json" or rel.startswith("factory/brand_assets/original/")
    return False


def tracked_files(repo=REPO):
    names = subprocess.check_output(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=repo).decode().split("\0")
    return sorted({n for n in names if n and selected(n)})


def check_member(name, data, secrets=None):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name or str(path) != name or FORBIDDEN.search(name):
        raise UnsafeBundle("Forbidden package path: " + name)
    if SECRET.search(data) or PERSONAL.search(data):
        raise UnsafeBundle("Secret/personal marker in file: " + name)
    if len(data) > 20 * 1024 * 1024:
        raise UnsafeBundle("File exceeds package limit: " + name)


def source_entries(repo=REPO):
    for rel in tracked_files(repo):
        path = repo / rel
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise UnsafeBundle("Non-regular source file: " + rel)
        data = path.read_bytes()
        check_member(rel, data)
        yield rel, data, 0o755 if rel.endswith(".sh") else 0o644


def verify_archive(path, secrets=None):
    seen=set();total=0
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            if not member.isfile() or member.name in seen or member.mode & 0o7022:
                raise UnsafeBundle("Unsafe archive member type/mode or duplicate")
            seen.add(member.name)
            if not member.name.startswith(TOP + "/"):
                raise UnsafeBundle("Invalid archive root")
            total += member.size
            if len(seen) > MAX_FILES or total > MAX_TOTAL or member.size > 20 * 1024 * 1024:
                raise UnsafeBundle("Archive exceeds limits")
            data = archive.extractfile(member).read()
            check_member(member.name, data)
            rel = member.name[len(TOP)+1:]
            if rel not in ("VERSION", "RELEASE.json") and not selected(rel):
                raise UnsafeBundle("Unexpected archive member: " + rel)
    return {"files":len(seen),"uncompressed_bytes":total}


def build(out, *, repo=REPO, version="0.1.0", sequence=1):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or type(sequence) is not int or sequence < 1:
        raise ValueError("Invalid release version/sequence")
    entries=list(source_entries(repo))
    entries += [("VERSION", (version + "\n").encode(), 0o644),
                ("RELEASE.json", json.dumps({"version":version,"sequence":sequence}).encode(),0o644)]
    out=Path(out);out.parent.mkdir(parents=True,exist_ok=True)
    tmp=out.with_name(out.name+".part")
    try:
        with tarfile.open(tmp,"w:gz") as archive:
            for name,data,mode in entries:
                info=tarfile.TarInfo(TOP+"/"+name);info.size=len(data);info.mode=mode;info.mtime=0
                archive.addfile(info,io.BytesIO(data))
        result=verify_archive(tmp)
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
    return dict(result,version=version,sequence=sequence,sha256=hashlib.sha256(out.read_bytes()).hexdigest())


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",required=True)
    parser.add_argument("--version",default="0.1.0")
    parser.add_argument("--sequence",default=1,type=int)
    args=parser.parse_args()
    print(json.dumps(build(args.out,version=args.version,sequence=args.sequence)))

#!/usr/bin/env python3
"""Assemble a self-contained, checksum-pinned installer. No network or installation."""
import argparse
import base64
import hashlib
from pathlib import Path
import re

ROOT=Path(__file__).resolve().parent


def build(out, repository=""):
    if repository and not re.fullmatch(r"[A-Za-z0-9_.-]+/aisi-factory-private", repository):
        raise ValueError("Invalid repository")
    public=(ROOT/"release-key.pub").read_text()
    if "PRIVATE" in public or not public.startswith("-----BEGIN PUBLIC KEY-----"):
        raise ValueError("Public verification key required")
    lines=["#!/usr/bin/env python3", "# Generated from reviewed source; verify this file's SHA256 before sudo.", "import base64, sys, types, argparse"]
    for name,file in [("selfhosted_settings","../factory/selfhosted_settings.py"),("build_bundle","build_bundle.py"),("release","release.py"),("aisi_installer","installer.py")]:
        encoded=base64.b64encode((ROOT/file).read_bytes()).decode()
        lines += [f"m=types.ModuleType({name!r}); m.__file__=__file__; sys.modules[{name!r}]=m", f"exec(compile(base64.b64decode({encoded!r}),{file!r},'exec'),m.__dict__)"]
    lines += ["m._release_verifier=sys.modules['release']",f"m.REPOSITORY={repository!r}",f"m.PUBLIC_KEY={public!r}",
              "p=argparse.ArgumentParser(); p.add_argument('--local-package'); p.add_argument('--settings'); a=p.parse_args()", "m.install(globals().get('_bootstrap_token'),a.local_package,a.settings)"]
    out=Path(out);out.write_text("\n".join(lines)+"\n");out.chmod(0o644)
    return hashlib.sha256(out.read_bytes()).hexdigest()


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--out',required=True);p.add_argument('--repository',default='');a=p.parse_args()
    print(build(a.out,a.repository))

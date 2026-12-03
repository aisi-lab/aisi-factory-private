#!/usr/bin/env python3
"""Signed self-hosted release verification and narrowly scoped updater."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

# This script is installed root-owned outside the writable application/runtime.
sys.path.insert(0,str(Path(__file__).resolve().parent))
from build_bundle import verify_archive
CONFIG=Path("/etc/aisi-selfhosted/settings.json")
try:
    from selfhosted_settings import load as load_settings
except ImportError:
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    from factory.selfhosted_settings import load as load_settings
MAX_DOWNLOAD=50*1024*1024


def run(argv):
    return subprocess.run(argv,check=True,capture_output=True,timeout=60,env={"PATH":"/usr/bin:/bin","LANG":"C"})


def verify_signature(manifest, signature, public_key):
    if len(manifest)>16384 or len(signature)!=64 or len(public_key)>4096:
        raise ValueError("Invalid signed manifest size")
    with tempfile.TemporaryDirectory(prefix="aisi-signature-") as name:
        root=Path(name);(root/"manifest").write_bytes(manifest);(root/"signature").write_bytes(signature);(root/"public").write_text(public_key)
        run(["/usr/bin/openssl","pkeyutl","-verify","-pubin","-rawin","-inkey",str(root/"public"),"-in",str(root/"manifest"),"-sigfile",str(root/"signature")])
    data=json.loads(manifest)
    expected={"version","sequence","sha256","size","expires","runtime_schema","archive"}
    if not isinstance(data,dict) or set(data)!=expected:
        raise ValueError("Invalid release manifest fields")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+",str(data["version"])):
        raise ValueError("Invalid release version")
    if type(data["sequence"]) is not int or data["sequence"]<1 or data["runtime_schema"]!=1:
        raise ValueError("Unsupported release/schema")
    if type(data["expires"]) is not int or data["expires"]<time.time():
        raise ValueError("Release manifest expired")
    if type(data["size"]) is not int or not 1<=data["size"]<=MAX_DOWNLOAD or not re.fullmatch(r"[a-f0-9]{64}",str(data["sha256"])):
        raise ValueError("Invalid release digest/size")
    if data["archive"]!="aisi-factory.tar.gz":
        raise ValueError("Unexpected archive name")
    return data


def verify_bundle(archive, manifest):
    path=Path(archive)
    if path.stat().st_size!=manifest["size"] or hashlib.sha256(path.read_bytes()).hexdigest()!=manifest["sha256"]:
        raise ValueError("Release digest mismatch")
    result=verify_archive(path)
    with tarfile.open(path,"r:gz") as tar:
        info=json.loads(tar.extractfile("aisi-factory/RELEASE.json").read())
    if info!={"version":manifest["version"],"sequence":manifest["sequence"]}:
        raise ValueError("Archive identity mismatch")
    return result


def extract_verified(archive, destination):
    # Validation rejects every non-regular entry, duplicate, traversal and link.
    verify_archive(archive)
    destination=Path(destination)
    destination.mkdir(mode=0o755,parents=True,exist_ok=False)
    destination.chmod(0o755)
    with tarfile.open(archive,"r:gz") as tar:
        for entry in tar:
            path=destination/entry.name.removeprefix("aisi-factory/")
            path.parent.mkdir(parents=True,exist_ok=True,mode=0o755)
            parent=path.parent
            while parent != destination:
                parent.chmod(0o755)
                parent=parent.parent
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,entry.mode)
            os.fchmod(fd,entry.mode)
            with os.fdopen(fd,"wb") as out:
                shutil.copyfileobj(tar.extractfile(entry),out)


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,request,fp,code,msg,headers,newurl):
        dest=urllib.parse.urlparse(newurl)
        if dest.scheme!="https" or dest.hostname not in {"api.github.com","release-assets.githubusercontent.com","objects.githubusercontent.com"} or dest.username or dest.password:
            raise ValueError("Untrusted release redirect")
        new=super().redirect_request(request,fp,code,msg,headers,newurl)
        if dest.hostname!="api.github.com":
            new.remove_header("Authorization")
        return new


def fetch(url, token, *, binary=False, limit=MAX_DOWNLOAD):
    parsed=urllib.parse.urlparse(url)
    if parsed.scheme!="https" or parsed.hostname!="api.github.com" or parsed.username or parsed.password:
        raise ValueError("Only the GitHub API may receive the repository credential")
    req=urllib.request.Request(url,headers={"Authorization":"Bearer "+token,"Accept":"application/octet-stream" if binary else "application/vnd.github+json","User-Agent":"AISI-Selfhosted-Updater","X-GitHub-Api-Version":"2022-11-28"})
    with urllib.request.build_opener(SafeRedirect()).open(req,timeout=30) as response:
        result=response.read(limit+1)
    if len(result)>limit:raise ValueError("Release response exceeds limit")
    return result


def latest(cfg, token):
    repo=cfg["repository"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/aisi-factory-private",repo):raise ValueError("Repository not configured")
    data=json.loads(fetch("https://api.github.com/repos/"+repo+"/releases/latest",token,limit=1024*1024))
    if data.get("draft") or data.get("prerelease"):raise ValueError("Only published stable releases may update")
    assets={a["name"]:a for a in data.get("assets",[])}
    base="https://api.github.com/repos/"+repo+"/releases/assets/"
    def asset(name,limit):
        item=assets[name]
        if type(item.get("id")) is not int or item["size"]>limit:raise ValueError("Invalid release asset")
        return fetch(base+str(item["id"]),token,binary=True,limit=limit)
    raw=asset("manifest.json",16384);signature=asset("manifest.sig",64)
    manifest=verify_signature(raw,signature,cfg["release_public_key"])
    return manifest, lambda:asset(manifest["archive"],manifest["size"])


def root_file(path):
    path=Path(path);s=path.lstat()
    if not path.is_file() or path.is_symlink() or s.st_nlink!=1 or s.st_uid!=0 or s.st_mode & 0o022:
        raise ValueError("Updater configuration must be a root-owned regular file")
    return path


def atomic_json(path,data,mode=0o600):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix=".state-")
    try:
        os.fchmod(fd,mode)
        with os.fdopen(fd,"w") as f:json.dump(data,f);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:Path(tmp).unlink(missing_ok=True)


def status(cfg,state,message):
    # Runtime never supplies paths or commands to the privileged updater.
    atomic_json(Path(cfg["state_dir"])/"status.json",{"state":state,"message":message,"at":int(time.time())},0o644)


def swap_link(link,target):
    link=Path(link);tmp=link.with_name(link.name+".next")
    tmp.unlink(missing_ok=True);tmp.symlink_to(target);os.replace(tmp,link)


def healthy(port):
    for _ in range(20):
        try:
            with urllib.request.urlopen("http://127.0.0.1:"+str(port)+"/api/auth/status",timeout=2) as r:
                if json.load(r).get("auth_enabled") is True:return True
        except (OSError,ValueError):pass
        time.sleep(1)
    return False


def update(local_package=None):
    if os.getuid()!=0:raise PermissionError("Updater requires root")
    cfg=load_settings(root_file(CONFIG))
    from installer import check_parents, verify_volume
    check_parents(cfg["state_dir"])
    verify_volume(cfg)
    state=Path(cfg["state_dir"])
    state.mkdir(mode=0o755,parents=True,exist_ok=True)
    import fcntl
    with (state/"lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        request=Path(cfg["runtime_dir"])/"update-request"
        request.unlink(missing_ok=True)
        status(cfg,"checking","Проверка подписанного релиза")
        if local_package:
            folder=Path(local_package).resolve()
            manifest=verify_signature((folder/"manifest.json").read_bytes(),(folder/"manifest.sig").read_bytes(),cfg["release_public_key"])
            download=lambda:(folder/manifest["archive"]).read_bytes()
        else:
            token_path=root_file(cfg["github_token_file"])
            if token_path.stat().st_mode & 0o077:raise ValueError("GitHub credential must have mode 600")
            token=token_path.read_text().strip()
            manifest,download=latest(cfg,token)
        installed=Path(cfg["app_dir"])/"RELEASE.json"
        current=json.loads(installed.read_text())
        state_path=state/"accepted.json"
        highest=json.loads(state_path.read_text())["sequence"] if state_path.exists() else current["sequence"]
        if manifest["sequence"]<=max(highest,current["sequence"]):
            status(cfg,"current","Установлена последняя принятая версия");return
        destination=Path(cfg["release_dir"])/str(manifest["sequence"])
        if destination.exists():raise ValueError("Release destination already exists; administrator review required")
        with tempfile.TemporaryDirectory(dir=state,prefix="download-") as temp:
            archive=Path(temp)/"release.tar.gz";archive.write_bytes(download());verify_bundle(archive,manifest)
            extract_verified(archive,destination)
        activate(cfg,destination,manifest,state_path)


def activate(cfg,destination,manifest,state_path):
    # Data format is explicitly unchanged (runtime_schema=1). No migrations permitted.
    previous=Path(cfg["app_dir"]).resolve()
    run(["/usr/bin/systemctl","stop","aisi-selfhosted.service"])
    try:
        swap_link(cfg["app_dir"],destination)
        run(["/usr/bin/systemctl","start","aisi-selfhosted.service"])
        if not healthy(cfg["port"]):raise RuntimeError("New release health check failed")
        atomic_json(state_path,{"sequence":manifest["sequence"],"previous":str(previous)})
    except BaseException:
        swap_link(cfg["app_dir"],previous)
        run(["/usr/bin/systemctl","restart","aisi-selfhosted.service"])
        status(cfg,"rolled_back","Обновление не прошло проверку; возвращена предыдущая версия")
        raise
    # A status-file failure must not undo an already accepted release.
    status(cfg,"updated","Обновлено до "+manifest["version"])


def sign(archive,key,out,sequence,version):
    archive=Path(archive);out=Path(out);out.mkdir(parents=True,exist_ok=True)
    key=Path(key)
    if key.is_symlink() or key.stat().st_mode & 0o077:raise ValueError("Signing key must be private")
    manifest={"version":version,"sequence":sequence,"sha256":hashlib.sha256(archive.read_bytes()).hexdigest(),"size":archive.stat().st_size,"expires":int(time.time())+90*86400,"runtime_schema":1,"archive":"aisi-factory.tar.gz"}
    verify_bundle(archive,manifest)
    (out/"manifest.json").write_text(json.dumps(manifest,sort_keys=True,separators=(",",":")))
    run(["/usr/bin/openssl","pkeyutl","-sign","-rawin","-inkey",str(key),"-in",str(out/"manifest.json"),"-out",str(out/"manifest.sig")])


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="command",required=True)
    u=sub.add_parser("update");u.add_argument("--local-package")
    s=sub.add_parser("sign");s.add_argument("archive");s.add_argument("--key",required=True);s.add_argument("--out",required=True);s.add_argument("--sequence",type=int,required=True);s.add_argument("--version",required=True)
    args=parser.parse_args()
    if args.command=="sign":sign(args.archive,args.key,args.out,args.sequence,args.version)
    else:
        try:update(args.local_package)
        except Exception as exc:
            # Never log exception contents: URLs and HTTP exceptions may contain credentials.
            try:
                cfg=load_settings(root_file(CONFIG))
                status(cfg,"failed","Обновление остановлено: "+type(exc).__name__)
            except Exception:
                pass
            raise SystemExit("Update refused: "+type(exc).__name__)

#!/usr/bin/env python3
"""Resumable recipient-only Ubuntu installer. Never run on the original server."""
from __future__ import annotations
import getpass, json, os, pwd, grp, re, shutil, socket, subprocess, sys, tempfile
from pathlib import Path
try:
    from selfhosted_settings import DEFAULT_CONFIG, validate, load, atomic_json
except ImportError:
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
    from factory.selfhosted_settings import DEFAULT_CONFIG, validate, load, atomic_json
REPOSITORY = ""
PUBLIC_KEY = ""
CONFIG = DEFAULT_CONFIG

def command(argv, **kwargs):
    return subprocess.run(argv, check=True, **kwargs)

def write(path, text, mode=0o644):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    if path.is_symlink():raise ValueError("Refusing symlink target")
    fd,tmp=tempfile.mkstemp(dir=path.parent,prefix='.install-')
    try:
        os.fchmod(fd,mode)
        with os.fdopen(fd,'w') as stream:stream.write(text);stream.flush();os.fsync(stream.fileno())
        os.replace(tmp,path)
    finally:Path(tmp).unlink(missing_ok=True)

def check_parents(path):
    for parent in Path(path).parents:
        if parent.exists():
            info=parent.lstat()
            if parent.is_symlink() or info.st_uid!=0 or info.st_mode & 0o022:
                raise ValueError('Installation parent must be root-owned and non-writable: '+str(parent))

def unit_texts(cfg, mount_name):
    root=cfg['runtime_dir'];app=cfg['app_dir'];user=cfg['service_user']
    mount=f'''[Unit]
Description=AISI bounded runtime volume
Before=aisi-selfhosted.service
[Mount]
What={cfg['runtime_image']}
Where={root}
Type=ext4
Options=loop,nodev,nosuid,noexec
[Install]
WantedBy=multi-user.target
'''
    service=f'''[Unit]
Description=AISI Factory self-hosted
After=network-online.target {mount_name}
Requires={mount_name}
BindsTo={mount_name}
[Service]
Type=simple
User={user}
Group={user}
WorkingDirectory={app}
Environment=HOME={root}
Environment=TMPDIR={root}/tmp
ExecStart=/usr/bin/python3 -m factory.release_config
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
TemporaryFileSystem=/tmp:rw,size=64M,nosuid,nodev,noexec /var/tmp:rw,size=64M,nosuid,nodev,noexec
ReadWritePaths={root}
InaccessiblePaths=-{cfg['github_token_file']} -{cfg['runtime_image']}
CapabilityBoundingSet=
RestrictSUIDSGID=yes
LockPersonality=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
TasksMax=128
MemoryMax=2G
LimitNOFILE=1024
StandardOutput=append:{root}/logs/service.log
StandardError=append:{root}/logs/service.log
[Install]
WantedBy=multi-user.target
'''
    update=f'''[Unit]
Description=Verify and apply signed AISI releases
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I {app}/packaging/release.py update
UMask=0077
TimeoutStartSec=300
'''
    watch=f'''[Unit]
Description=Watch authenticated owner update requests
After={mount_name}
Requires={mount_name}
[Path]
PathExists={root}/update-request
Unit=aisi-selfhosted-update.service
[Install]
WantedBy=multi-user.target
'''
    return {mount_name:mount,'aisi-selfhosted.service':service,'aisi-selfhosted-update.service':update,'aisi-selfhosted-update.path':watch}

def ensure_volume(cfg):
    """Fixed allocated extent, not sparse apparent quota; retries never format it."""
    image=Path(cfg['runtime_image']);quota=cfg['runtime_quota_bytes']
    image.parent.mkdir(parents=True,exist_ok=True,mode=0o755)
    if image.exists():
        info=image.lstat()
        if image.is_symlink() or not image.is_file() or info.st_uid!=0 or info.st_nlink!=1 or info.st_size!=quota or info.st_mode & 0o077:
            raise ValueError('Existing runtime volume does not match the recorded quota')
        return
    temp=image.with_name(image.name+'.building')
    if temp.exists():
        info=temp.lstat()
        if temp.is_symlink() or not temp.is_file() or info.st_uid!=0 or info.st_nlink!=1:
            raise ValueError('Unsafe unfinished runtime volume')
        temp.unlink()  # only unfinished, never-mounted image; no user data here
    if shutil.disk_usage(image.parent).free < quota+512*1024**2:
        raise ValueError('Not enough free disk for allocated runtime quota plus reserve')
    fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600);os.close(fd)
    command(['/usr/bin/fallocate','--length',str(quota),str(temp)])
    command(['/usr/sbin/mkfs.ext4','-F','-q','-m','0',str(temp)])
    os.replace(temp,image)

def verify_volume(cfg):
    root=Path(cfg['runtime_dir'])
    output=command(['/usr/bin/findmnt','-rn','-M',str(root),'-o','SOURCE,FSTYPE'],capture_output=True,text=True).stdout.split()
    if len(output)!=2 or output[1]!='ext4' or not re.fullmatch(r'/dev/loop[0-9]+',output[0]):
        raise ValueError('Configured runtime is not bounded ext4 loop volume')
    backing=command(['/usr/sbin/losetup','--list','--noheadings','--output','BACK-FILE',output[0]],capture_output=True,text=True).stdout.strip()
    if Path(backing).resolve()!=Path(cfg['runtime_image']).resolve():raise ValueError('Unexpected runtime backing file')
    info=os.statvfs(root)
    if info.f_blocks*info.f_frsize>cfg['runtime_quota_bytes']:raise ValueError('Runtime quota mismatch')

def stage_release(trust,archive,cfg,manifest):
    destination=Path(cfg['release_dir'])/str(manifest['sequence'])
    marker=destination/'.package-sha256'
    if destination.exists():
        if not marker.is_file() or marker.read_text().strip()!=manifest['sha256']:
            raise ValueError('Existing release is not recorded package')
        return destination
    temporary=destination.with_name(destination.name+'.installing')
    if temporary.exists():
        if temporary.is_symlink() or temporary.lstat().st_uid!=0:raise ValueError('Unsafe unfinished release')
        shutil.rmtree(temporary)  # root-only partial extraction; never active release
    trust.extract_verified(archive,temporary)
    write(temporary/'.package-sha256',manifest['sha256']+'\n')
    os.replace(temporary,destination)
    return destination

def load_record(cfg, trust):
    path=Path(cfg['state_dir'])/'install.json'
    if not path.exists():return None
    record=json.loads(trust.root_file(path).read_text())
    if record.get('settings')!=cfg:raise ValueError('Resume settings differ; existing data is not changed')
    if record.get('phase') not in {'preparing','complete'}:raise ValueError('Invalid installation journal')
    return record

def check_host():
    if os.getuid()!=0:raise SystemExit('Запустите установщик через sudo')
    os.umask(0o022)
    if Path('/opt/aisi-lab-factory').exists() or Path('/opt/tiflis').exists():
        raise SystemExit('Установка на действующем сервере владельца запрещена')
    release={}
    for line in Path('/etc/os-release').read_text().splitlines():
        if '=' in line:
            key,value=line.split('=',1);release[key]=value.strip('"')
    if release.get('ID')!='ubuntu' or release.get('VERSION_ID') not in {'22.04','24.04'}:
        raise SystemExit('Поддерживается Ubuntu 22.04 или 24.04')

def install(token=None, local_package=None, settings=None):
    check_host()
    trust=globals().get('_release_verifier')
    if trust is None or not PUBLIC_KEY or (not local_package and not REPOSITORY):
        raise SystemExit('Нужен подготовленный издателем автономный installer.py')
    if CONFIG.exists():
        cfg=load(trust.root_file(CONFIG))
        if settings:
            proposed=load(settings);proposed.update(repository=cfg['repository'],release_public_key=cfg['release_public_key'])
            if proposed!=cfg:raise ValueError('Existing settings must not be overwritten')
    else:
        cfg=load(settings) if settings else validate({})
        cfg.update(repository=REPOSITORY,release_public_key=PUBLIC_KEY)
    if cfg['release_public_key']!=PUBLIC_KEY:raise ValueError('Installer verification key changed')
    for path in (cfg['install_root'],cfg['runtime_dir'],str(CONFIG)):check_parents(path)
    record=load_record(cfg,trust)
    if CONFIG.exists() and record is None:raise ValueError('Missing installation ownership journal')
    if record and record['phase']=='complete':
        args=['/usr/bin/python3','-I',str(Path(cfg['app_dir'])/'packaging/release.py'),'update']
        if local_package:args += ['--local-package',str(Path(local_package).resolve())]
        command(args);print('Обновление проверено. Пароль, ключ и данные сохранены.');return
    if record is None:
        for path in (Path(cfg['install_root']),Path(cfg['runtime_dir']),CONFIG.parent):
            if path.exists() and (path.is_symlink() or not path.is_dir() or path.lstat().st_uid!=0 or path.lstat().st_mode & 0o022 or any(path.iterdir())):
                raise ValueError('Unclaimed non-empty/unsafe installation path already exists: '+str(path))
        for lookup in (pwd.getpwnam,grp.getgrnam):
            try:lookup(cfg['service_user'])
            except KeyError:pass
            else:raise ValueError('Dedicated service identity already exists')
        with socket.socket() as test:test.bind((cfg['host'],cfg['port']))
    token='' if local_package else token or getpass.getpass('Ваш GitHub токен только чтения (скрытый ввод): ').strip()
    command(['/usr/bin/apt-get','update'])
    command(['/usr/bin/apt-get','install','-y','python3','python3-pil','python3-argon2','libseccomp2','openssl','ca-certificates','e2fsprogs','util-linux'])
    if local_package:
        folder=Path(local_package).resolve()
        manifest=trust.verify_signature((folder/'manifest.json').read_bytes(),(folder/'manifest.sig').read_bytes(),PUBLIC_KEY)
        download=lambda:(folder/manifest['archive']).read_bytes()
    else:manifest,download=trust.latest(cfg,token)
    if record and record['sha256']!=manifest['sha256']:raise ValueError('Resume with the same signed package first')
    # Claim ownership before user/data creation; retries use this exact root-owned journal.
    if record is None:
        Path(cfg['install_root']).mkdir(mode=0o755,exist_ok=True)
        Path(cfg['state_dir']).mkdir(mode=0o755,exist_ok=True)
        record={'phase':'preparing','settings':cfg,'sha256':manifest['sha256'],'sequence':manifest['sequence']}
        atomic_json(Path(cfg['state_dir'])/'install.json',record)
    write(CONFIG,json.dumps(cfg,indent=2)+'\n')
    if token:write(cfg['github_token_file'],token+'\n',0o600)
    token=''
    Path(cfg['release_dir']).mkdir(mode=0o755,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cfg['state_dir'],prefix='download-') as name:
        archive=Path(name)/'release.tar.gz';archive.write_bytes(download());trust.verify_bundle(archive,manifest)
        destination=stage_release(trust,archive,cfg,manifest)
    try:account=pwd.getpwnam(cfg['service_user'])
    except KeyError:
        try:
            grp.getgrnam(cfg['service_user']);group_args=['--gid',cfg['service_user']]
        except KeyError:
            group_args=['--user-group']
        command(['/usr/sbin/useradd','--system',*group_args,'--home-dir',cfg['runtime_dir'],'--shell','/usr/sbin/nologin',cfg['service_user']]);account=pwd.getpwnam(cfg['service_user'])
    if account.pw_uid==0 or account.pw_shell!='/usr/sbin/nologin' or account.pw_dir!=cfg['runtime_dir']:
        raise ValueError('Recorded service identity has unexpected properties')
    ensure_volume(cfg)
    Path(cfg['runtime_dir']).mkdir(mode=0o755,exist_ok=True)
    mount_name=command(['/usr/bin/systemd-escape','--path','--suffix=mount',cfg['runtime_dir']],capture_output=True,text=True).stdout.strip()
    for name,text in unit_texts(cfg,mount_name).items():write(Path('/etc/systemd/system')/name,text)
    command(['/usr/bin/systemctl','daemon-reload'])
    command(['/usr/bin/systemctl','enable','--now',mount_name])
    verify_volume(cfg)  # never chown/write an unmounted host directory
    root=Path(cfg['runtime_dir']);root.chmod(0o700);os.chown(root,account.pw_uid,account.pw_gid)
    for name in ('tmp','logs'):
        folder=root/name;folder.mkdir(mode=0o700,exist_ok=True);os.chown(folder,account.pw_uid,account.pw_gid)
    trust.swap_link(cfg['app_dir'],destination)
    command(['/usr/sbin/runuser','-u',cfg['service_user'],'--','/usr/bin/env','-i','PATH=/usr/bin:/bin','HOME='+cfg['runtime_dir'],'PYTHONPATH='+str(destination),'/usr/bin/python3',str(destination/'packaging/first_run.py')])
    command(['/usr/bin/systemctl','enable','--now','aisi-selfhosted.service','aisi-selfhosted-update.path'])
    if not trust.healthy(cfg['port']):raise SystemExit('Вход пока недоступен. Повторите ту же команду: данные и пароль сохранятся.')
    record['phase']='complete';atomic_json(Path(cfg['state_dir'])/'install.json',record)
    print('Готово: http://127.0.0.1:'+str(cfg['port'])+'/; доступ через SSH. Квота runtime: '+str(cfg['runtime_quota_bytes']//1024**3)+' GiB.')

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--local-package');parser.add_argument('--settings');args=parser.parse_args()
    try:install(local_package=args.local_package,settings=args.settings)
    except Exception as exc:raise SystemExit('Установка остановлена: '+type(exc).__name__)

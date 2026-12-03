"""Unprivileged Linux executor: Landlock filesystem policy + seccomp, no userns.

This trusted launcher must live outside the worker-writable workspace. It never
runs a payload unless BOTH policies load successfully. No root/sudo fallback.
"""
import ctypes
import errno
import os
from pathlib import Path
import platform
import resource
import sys

DENIED = """socket socketpair socketcall connect bind listen accept accept4 sendto
sendmsg sendmmsg recvmsg recvmmsg ptrace process_vm_readv process_vm_writev
pidfd_open pidfd_getfd pidfd_send_signal kill tkill tgkill mount umount2 pivot_root
chroot setns unshare bpf perf_event_open userfaultfd io_uring_setup io_uring_enter
io_uring_register open_by_handle_at name_to_handle_at keyctl add_key request_key
init_module finit_module delete_module reboot kexec_load kexec_file_load swapon
swapoff sethostname setdomainname setpriority sched_setparam sched_setscheduler
sched_setaffinity prlimit64 personality setsid setpgid ioctl chmod fchmod fchmodat
fchmodat2 chown fchown lchown fchownat setxattr lsetxattr fsetxattr removexattr
lremovexattr fremovexattr utime utimes futimesat utimensat quotactl""".split()

class Ruleset(ctypes.Structure):
    _fields_ = [("fs", ctypes.c_uint64)]
class Beneath(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("access", ctypes.c_uint64), ("fd", ctypes.c_int32)]
class Compare(ctypes.Structure):
    _fields_ = [("arg",ctypes.c_uint), ("op",ctypes.c_uint),
                ("a",ctypes.c_uint64), ("b",ctypes.c_uint64)]


def libraries():
    if platform.machine() not in {"x86_64","aarch64"}:
        raise RuntimeError("Unsupported isolation architecture")
    libc=ctypes.CDLL(None,use_errno=True)
    abi=libc.syscall(444,0,0,1)
    if abi < 3:raise RuntimeError("Landlock ABI 3+ is required")
    sec=ctypes.CDLL("libseccomp.so.2",use_errno=True)
    sec.seccomp_init.argtypes=[ctypes.c_uint32];sec.seccomp_init.restype=ctypes.c_void_p
    sec.seccomp_syscall_resolve_name.argtypes=[ctypes.c_char_p];sec.seccomp_syscall_resolve_name.restype=ctypes.c_int
    sec.seccomp_rule_add.argtypes=[ctypes.c_void_p,ctypes.c_uint32,ctypes.c_int,ctypes.c_uint]
    sec.seccomp_rule_add_array.argtypes=[ctypes.c_void_p,ctypes.c_uint32,ctypes.c_int,ctypes.c_uint,ctypes.POINTER(Compare)]
    sec.seccomp_load.argtypes=[ctypes.c_void_p];sec.seccomp_release.argtypes=[ctypes.c_void_p]
    return libc,sec


def confine(workspace):
    libc,sec=libraries()
    if libc.prctl(38,1,0,0,0):raise OSError("no_new_privs failed")
    all_fs=(1<<15)-1
    attr=Ruleset(all_fs);rulefd=libc.syscall(444,ctypes.byref(attr),ctypes.sizeof(attr),0)
    if rulefd<0:raise OSError(ctypes.get_errno(),"Landlock ruleset failed")
    try:
        readonly=(1<<0)|(1<<2)|(1<<3)
        # No device creation/FIFOs/UNIX sockets in the workspace.
        writable=all_fs & ~((1<<6)|(1<<9)|(1<<10)|(1<<11))
        paths=[(workspace,writable)]+[(Path(x),readonly) for x in ('/usr/bin','/usr/lib','/bin','/lib','/lib64') if Path(x).exists()]
        paths += [(Path('/dev/null'),(1<<1)|(1<<2)),(Path('/dev/urandom'),1<<2)]
        for path,access in paths:
            fd=os.open(path,os.O_PATH|os.O_CLOEXEC)
            try:
                rule=Beneath(access,fd)
                if libc.syscall(445,rulefd,1,ctypes.byref(rule),0):raise OSError(ctypes.get_errno(),"Landlock rule failed")
            finally:os.close(fd)
        if libc.syscall(446,rulefd,0):raise OSError(ctypes.get_errno(),"Landlock activation failed")
    finally:os.close(rulefd)
    ctx=sec.seccomp_init(0x7fff0000)  # allow, except the explicitly denied kernel operations
    if not ctx:raise RuntimeError("seccomp_init failed")
    try:
        for name in DENIED:
            number=sec.seccomp_syscall_resolve_name(name.encode())
            if number>=0 and sec.seccomp_rule_add(ctx,0x50000|errno.EPERM,number,0):
                raise RuntimeError("seccomp rule failed")
        # clone3 has pointer-based flags: deny it so libc falls back to clone.
        number=sec.seccomp_syscall_resolve_name(b'clone3')
        if number>=0 and sec.seccomp_rule_add(ctx,0x50000|errno.ENOSYS,number,0):raise RuntimeError('clone3 rule failed')
        # Normal threads/fork may run; creation of any namespace is forbidden.
        number=sec.seccomp_syscall_resolve_name(b'clone')
        for flag in (0x80,0x20000,0x2000000,0x4000000,0x8000000,0x10000000,0x20000000,0x40000000):
            compare=Compare(0,7,flag,flag)  # SCMP_CMP_MASKED_EQ
            if sec.seccomp_rule_add_array(ctx,0x50000|errno.EPERM,number,1,ctypes.byref(compare)):
                raise RuntimeError('clone namespace rule failed')
        if sec.seccomp_load(ctx):raise RuntimeError("seccomp activation failed")
    finally:sec.seccomp_release(ctx)


def main():
    if len(sys.argv)<4 or sys.argv[2]!='--':raise ValueError('workspace -- command required')
    workspace=Path(sys.argv[1]).resolve(strict=True)
    if not workspace.is_dir() or workspace==Path('/') or Path(__file__).resolve().is_relative_to(workspace):
        raise ValueError('Untrusted workspace boundary')
    command=sys.argv[3:]
    if command[0]!='/usr/bin/python3':raise ValueError('Only the fixed Python interpreter is allowed')
    temp=workspace/'.sandbox-tmp';temp.mkdir(exist_ok=True,mode=0o700)
    if temp.is_symlink():raise ValueError('Unsafe temporary directory')
    os.chdir(workspace)
    os.environ.clear();os.environ.update(PATH='/usr/bin:/bin',HOME=str(workspace),TMPDIR=str(temp),LANG='C.UTF-8')
    resource.setrlimit(resource.RLIMIT_NPROC,(64,64))
    confine(workspace)
    os.execv(command[0],command)

if __name__=='__main__':
    try:main()
    except BaseException as exc:
        print('Isolated execution refused: '+type(exc).__name__,file=sys.stderr)
        sys.exit(125)

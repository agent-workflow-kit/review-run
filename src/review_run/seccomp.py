"""The seccomp filter of the code-run sandbox (issue #46, design D-47).

A classic BPF program, built here in pure Python (no dependency) and handed to ``bwrap`` through
``--seccomp FD``. Default allow, with a deny list of syscalls that reach kernel attack surface a
build or test run never uses (see ``docs/design.md``). The program is deterministic: the same
machine always yields the same bytes.

Layout (``struct sock_filter`` records, little endian)::

    load arch;  arch != this machine           -> KILL_PROCESS
    load nr;    x86_64 only: nr has bit 30 set -> KILL_PROCESS   (the x32 ABI)
    nr > MAX_KNOWN_SYSCALL                     -> ERRNO(ENOSYS)  (newer than the tables, D-53)
    clone3                                     -> ERRNO(ENOSYS)  (flags live in a struct)
    each denied number                         -> ERRNO(EPERM)
    clone / unshare with a CLONE_NEW* bit      -> ERRNO(EPERM)
    socket: domain not AF_UNIX/INET/INET6, nor  -> ERRNO(EPERM)  (D-53)
            AF_NETLINK with NETLINK_ROUTE;
            AF_INET/AF_INET6: type (masked with 0xf) not STREAM/DGRAM, or
            protocol not 0, 6 (TCP) or 17 (UDP)  -> ERRNO(EPERM)
    socketpair: domain not AF_UNIX             -> ERRNO(EPERM)
    personality other than the safe values     -> ERRNO(EPERM)
    everything else                            -> ALLOW

A machine without a table (anything but x86_64 and aarch64) has no filter: ``UnsupportedArch``.
Callers must then run nothing sandboxed; an unfiltered profile is never an option.

The numbers come from the kernel headers (``asm/unistd_64.h`` for x86_64; aarch64 uses the generic
table ``asm-generic/unistd.h``) and ``tests/test_seccomp.py`` compares them with the headers of the
machine it runs on.
"""

from __future__ import annotations

import fcntl
import os
import struct
from typing import Final

__all__ = [
    "DENIED", "MAX_KNOWN_SYSCALL", "NUMBERS", "UnsupportedArch", "arch_of", "build", "open_fd",
]  # fmt: skip

# EM_* | __AUDIT_ARCH_64BIT | __AUDIT_ARCH_LE (linux/audit.h)
AUDIT_ARCH: Final = {
    "x86_64": 62 | 0x80000000 | 0x40000000,
    "aarch64": 183 | 0x80000000 | 0x40000000,
}
_MACHINES: Final = {
    "x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64",
}  # fmt: skip

# seccomp return values (linux/seccomp.h)
RET_KILL_PROCESS: Final = 0x80000000
RET_ALLOW: Final = 0x7FFF0000
_RET_ERRNO: Final = 0x00050000
EPERM: Final = 1
ENOSYS: Final = 38

# classic BPF opcodes (linux/bpf_common.h)
_LD_W_ABS: Final = 0x20
_ALU_AND_K: Final = 0x54
_JEQ_K: Final = 0x15
_JGT_K: Final = 0x25
_JSET_K: Final = 0x45
_RET_K: Final = 0x06

# struct seccomp_data offsets: nr, arch, instruction_pointer, args[6]
_OFF_NR: Final = 0
_OFF_ARCH: Final = 4
_OFF_ARG0: Final = 16  # low 32 bits (little endian)
_OFF_ARG1: Final = 24
_OFF_ARG2: Final = 32
_X32_BIT: Final = 0x40000000

#: CLONE_NEWTIME, NEWNS, NEWCGROUP, NEWUTS, NEWIPC, NEWUSER, NEWPID, NEWNET: the eight low-word
#: namespace flags. 0x80 (NEWTIME) lies in ``clone``'s exit-signal byte but is never a valid
#: signal (the highest is 64), so one mask serves ``clone`` and ``unshare``.
NS_FLAGS: Final = (
    0x80 | 0x20000 | 0x02000000 | 0x04000000 | 0x08000000 | 0x10000000 | 0x20000000 | 0x40000000
)
#: The only ``personality`` values allowed: Linux, ``PER_LINUX32``, ``UNAME26`` (with and without
#: it) and the ``0xffffffff`` query; they are the values container runtimes allow.
PERSONALITY_ALLOWED: Final = (0x0, 0x8, 0x20000, 0x20008, 0xFFFFFFFF)

#: The highest syscall number of the kernel headers the tables below were made from
#: (``process_mrelease``, Linux 5.15, the same on both architectures; the tables' own highest
#: entry is ``quotactl_fd``, 443). Every number above it is newer than this file knows and gets
#: ``ENOSYS`` (D-53): the program never allows a call it has not been told about. Raising it is a
#: deliberate act: add the new numbers to the review first (a syscall that is safe to allow, or a
#: new entry in ``DENIED``).
MAX_KNOWN_SYSCALL: Final = 448

# socket address families (linux/socket.h) and the one netlink protocol (linux/netlink.h)
AF_UNIX: Final = 1
AF_INET: Final = 2
AF_INET6: Final = 10
AF_NETLINK: Final = 16
NETLINK_ROUTE: Final = 0
#: ``SOCK_TYPE_MASK`` (linux/net.h): the type without ``SOCK_CLOEXEC`` and ``SOCK_NONBLOCK``.
SOCK_TYPE_MASK: Final = 0xF
SOCK_STREAM: Final = 1
SOCK_DGRAM: Final = 2
#: The only protocols of an ``AF_INET``/``AF_INET6`` socket: 0 (the type's default), TCP and UDP.
IP_PROTOCOLS_ALLOWED: Final = (0, 6, 17)

#: Denied with ``EPERM``, in program order. A name an architecture does not have is left out.
DENIED: Final = (
    # rings, tracing, race-widening
    "io_uring_setup", "io_uring_enter", "io_uring_register", "bpf", "perf_event_open",
    "userfaultfd",
    # modules and kernel control
    "init_module", "finit_module", "delete_module", "kexec_load", "kexec_file_load", "reboot",
    "swapon", "swapoff", "acct", "quotactl", "quotactl_fd", "syslog", "lookup_dcookie",
    # mounts and roots
    "mount", "umount2", "pivot_root", "chroot", "open_tree", "move_mount", "fsopen", "fsconfig",
    "fsmount", "fspick", "mount_setattr",
    # other processes and handles
    "ptrace", "process_vm_readv", "process_vm_writev", "pidfd_getfd", "process_madvise", "kcmp",
    "name_to_handle_at", "open_by_handle_at",
    # keyrings, namespaces
    "keyctl", "add_key", "request_key", "setns",
    # hardware and legacy
    "fanotify_init", "iopl", "ioperm", "modify_ldt", "_sysctl", "uselib", "create_module",
    "get_kernel_syms", "query_module", "nfsservctl",
)  # fmt: skip

#: Syscall numbers of every name the filter mentions, per architecture, from the kernel headers.
NUMBERS: Final = {
    "x86_64": {
        "socket": 41, "socketpair": 53, "clone": 56, "ptrace": 101, "syslog": 103, "uselib": 134,
        "personality": 135,
        "modify_ldt": 154, "pivot_root": 155, "_sysctl": 156, "chroot": 161, "acct": 163,
        "mount": 165, "umount2": 166, "swapon": 167, "swapoff": 168, "reboot": 169, "iopl": 172,
        "ioperm": 173, "create_module": 174, "init_module": 175, "delete_module": 176,
        "get_kernel_syms": 177, "query_module": 178, "quotactl": 179, "nfsservctl": 180,
        "lookup_dcookie": 212, "kexec_load": 246, "add_key": 248, "request_key": 249,
        "keyctl": 250, "unshare": 272, "perf_event_open": 298, "fanotify_init": 300,
        "name_to_handle_at": 303, "open_by_handle_at": 304, "setns": 308,
        "process_vm_readv": 310, "process_vm_writev": 311, "kcmp": 312, "finit_module": 313,
        "kexec_file_load": 320, "bpf": 321, "userfaultfd": 323, "io_uring_setup": 425,
        "io_uring_enter": 426, "io_uring_register": 427, "open_tree": 428, "move_mount": 429,
        "fsopen": 430, "fsconfig": 431, "fsmount": 432, "fspick": 433, "clone3": 435,
        "pidfd_getfd": 438, "process_madvise": 440, "mount_setattr": 442, "quotactl_fd": 443,
    },
    "aarch64": {
        "lookup_dcookie": 18, "socket": 198, "socketpair": 199, "umount2": 39, "mount": 40,
        "pivot_root": 41, "nfsservctl": 42,
        "chroot": 51, "quotactl": 60, "acct": 89, "personality": 92, "unshare": 97,
        "kexec_load": 104, "init_module": 105, "delete_module": 106, "syslog": 116,
        "ptrace": 117, "reboot": 142, "add_key": 217, "request_key": 218, "keyctl": 219,
        "clone": 220, "swapon": 224, "swapoff": 225, "perf_event_open": 241, "fanotify_init": 262,
        "name_to_handle_at": 264, "open_by_handle_at": 265, "setns": 268,
        "process_vm_readv": 270, "process_vm_writev": 271, "kcmp": 272, "finit_module": 273,
        "bpf": 280, "userfaultfd": 282, "kexec_file_load": 294, "io_uring_setup": 425,
        "io_uring_enter": 426, "io_uring_register": 427, "open_tree": 428, "move_mount": 429,
        "fsopen": 430, "fsconfig": 431, "fsmount": 432, "fspick": 433, "clone3": 435,
        "pidfd_getfd": 438, "process_madvise": 440, "mount_setattr": 442, "quotactl_fd": 443,
    },
}  # fmt: skip


class UnsupportedArch(Exception):
    """The machine has no syscall table, so no filter can be built."""


def arch_of(machine: str | None = None) -> str | None:
    """The table name (``x86_64`` or ``aarch64``) for ``platform.machine()``-style text (default:
    this machine, from ``os.uname``), or None. Exact spellings only."""
    if machine is None:
        machine = os.uname().machine
    return _MACHINES.get(machine)


class _Program:
    """A tiny assembler: instructions with forward labels, resolved to relative offsets."""

    def __init__(self) -> None:
        self._ins: list[list[int | str]] = []
        self._labels: dict[str, int] = {}

    def op(self, code: int, k: int, jt: int | str = 0, jf: int | str = 0) -> None:
        self._ins.append([code, jt, jf, k])

    def label(self, name: str) -> None:
        self._labels[name] = len(self._ins)

    def assemble(self) -> bytes:
        out = bytearray()
        for index, (code, jt, jf, k) in enumerate(self._ins):
            offsets: list[int] = []
            for target in (jt, jf):
                if isinstance(target, str):
                    target = self._labels[target] - index - 1
                if not 0 <= target <= 255:
                    raise ValueError("jump out of range")
                offsets.append(target)
            assert isinstance(code, int) and isinstance(k, int)
            out += struct.pack("<HBBI", code, offsets[0], offsets[1], k)
        if len(out) // 8 > 4096:
            raise ValueError("program too long")
        return bytes(out)


def _errno(code: int) -> int:
    return _RET_ERRNO | code


def build(machine: str | None = None) -> bytes:
    """The filter program for ``machine`` (default: this one). Raises ``UnsupportedArch``."""
    arch = arch_of(machine)
    if arch is None:
        raise UnsupportedArch("no seccomp table for this machine")
    table = NUMBERS[arch]
    p = _Program()
    p.op(_LD_W_ABS, _OFF_ARCH)
    p.op(_JEQ_K, AUDIT_ARCH[arch], 1, 0)
    p.op(_RET_K, RET_KILL_PROCESS)
    p.op(_LD_W_ABS, _OFF_NR)
    if arch == "x86_64":
        p.op(_JSET_K, _X32_BIT, 0, 1)  # the x32 ABI shares the arch value: refuse its numbers
        p.op(_RET_K, RET_KILL_PROCESS)
    p.op(_JGT_K, MAX_KNOWN_SYSCALL, 0, 1)  # unsigned: a negative number is far above it
    p.op(_RET_K, _errno(ENOSYS))
    p.op(_JEQ_K, table["clone3"], 0, 1)
    p.op(_RET_K, _errno(ENOSYS))
    for name in DENIED:
        if name in table:
            p.op(_JEQ_K, table[name], 0, 1)
            p.op(_RET_K, _errno(EPERM))
    for name in ("clone", "unshare"):  # first argument: the flags word
        p.op(_LD_W_ABS, _OFF_NR)
        p.op(_JEQ_K, table[name], 0, f"end_{name}")
        p.op(_LD_W_ABS, _OFF_ARG0)
        p.op(_JSET_K, NS_FLAGS, 0, 1)
        p.op(_RET_K, _errno(EPERM))
        p.label(f"end_{name}")
    # the domain, type and protocol are 32-bit ints to the kernel: only the low word counts
    p.op(_LD_W_ABS, _OFF_NR)
    p.op(_JEQ_K, table["socket"], 0, "end_socket")
    p.op(_LD_W_ABS, _OFF_ARG0)
    p.op(_JEQ_K, AF_UNIX, "allow", 0)  # AF_UNIX: every type and protocol
    p.op(_JEQ_K, AF_INET, "ip_socket", 0)
    p.op(_JEQ_K, AF_INET6, "ip_socket", 0)
    p.op(_JEQ_K, AF_NETLINK, 0, "deny_socket")
    p.op(_LD_W_ABS, _OFF_ARG2)  # the netlink protocol
    p.op(_JEQ_K, NETLINK_ROUTE, "allow", 0)
    p.label("deny_socket")
    p.op(_RET_K, _errno(EPERM))
    p.label("ip_socket")  # IP: TCP and UDP only (D-53)
    p.op(_LD_W_ABS, _OFF_ARG1)  # the type with SOCK_CLOEXEC and SOCK_NONBLOCK masked off
    p.op(_ALU_AND_K, SOCK_TYPE_MASK)
    p.op(_JEQ_K, SOCK_STREAM, "ip_type_ok", 0)
    p.op(_JEQ_K, SOCK_DGRAM, "ip_type_ok", "deny_ip_socket")
    p.label("ip_type_ok")
    p.op(_LD_W_ABS, _OFF_ARG2)
    for protocol in IP_PROTOCOLS_ALLOWED:
        p.op(_JEQ_K, protocol, "allow", 0)
    p.label("deny_ip_socket")
    p.op(_RET_K, _errno(EPERM))
    p.label("end_socket")
    p.op(_LD_W_ABS, _OFF_NR)
    p.op(_JEQ_K, table["socketpair"], 0, "end_socketpair")
    p.op(_LD_W_ABS, _OFF_ARG0)
    p.op(_JEQ_K, AF_UNIX, "allow", 0)
    p.op(_RET_K, _errno(EPERM))
    p.label("end_socketpair")
    p.op(_LD_W_ABS, _OFF_NR)
    p.op(_JEQ_K, table["personality"], 0, "end_personality")
    p.op(_LD_W_ABS, _OFF_ARG0)
    for value in PERSONALITY_ALLOWED:
        p.op(_JEQ_K, value, "allow", 0)
    p.op(_RET_K, _errno(EPERM))
    p.label("end_personality")
    p.label("allow")
    p.op(_RET_K, RET_ALLOW)
    return p.assemble()


def open_fd(machine: str | None = None) -> int:
    """The read end of a pipe that holds the program (write end closed: EOF after it), for
    ``bwrap --seccomp FD``. The descriptor is at least 3 and close-on-exec; the caller passes it to
    the child with ``pass_fds`` and closes it. Raises ``UnsupportedArch`` or ``OSError``."""
    program = build(machine)  # at most 4096 bytes would be one atomic write; ours is far smaller
    read_fd, write_fd = os.pipe()
    try:
        if os.write(write_fd, program) != len(program):
            raise OSError("short write of the seccomp program")
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)
    try:
        high = fcntl.fcntl(read_fd, fcntl.F_DUPFD_CLOEXEC, 3)
    finally:
        os.close(read_fd)
    return high

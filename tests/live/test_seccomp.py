"""The seccomp filter of the code-run sandbox against the real ``bwrap`` and the real kernel
(issue #46, D-47). Every program here is tiny and inert and runs only inside the sandbox; the
denied calls get arguments that fail harmlessly even without the filter (all-ones: invalid
descriptors, pointers, flags and magic numbers), in a sandbox that has no capabilities.

Three runs are compared for the denied calls:

* the product's run (``Lab.run``): every denied call must return ``EPERM``;
* the same program with the product's filter whose ``EPERM`` is replaced by an unmistakable errno
  (``MARK``): the result proves the filter, not a capability check of the kernel, answered;
* the control without any filter: the kernel's own answer, to show the filter changes it.
"""

# ruff: noqa: E501

from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from review_run import sandbox, seccomp
from tests.live.harness import Lab

PY = "/usr/bin/python3"
EPERM, ENOSYS = 1, 38
MARK = 131  # ENOTRECOVERABLE: nothing else in these runs returns it
ALL_ONES = (1 << 64) - 1

# Runs inside the sandbox: call each syscall number with all-ones arguments, print name -> [ret, errno].
CALLS = r"""
import ctypes, json, sys
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
M = (1 << 64) - 1
out = {}
for name, nr in json.loads(sys.argv[1]).items():
    ctypes.set_errno(0)
    r = libc.syscall(ctypes.c_long(nr), *[ctypes.c_ulong(M)] * 6)
    out[name] = [r, ctypes.get_errno()]
print(json.dumps(out))
"""

# Runs inside the sandbox: one call with given arguments, prints [ret, errno].
ONE = r"""
import ctypes, json, sys
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
nr, *args = [int(a, 0) for a in sys.argv[1:]]
ctypes.set_errno(0)
r = libc.syscall(ctypes.c_long(nr), *[ctypes.c_ulong(a) for a in args])
print(json.dumps([r, ctypes.get_errno()]))
"""


def marked_program(machine: str | None = None, *, enosys: bool = False) -> bytes:
    """The product's program with ``ERRNO(EPERM)`` (and, with ``enosys``, ``ERRNO(ENOSYS)``)
    replaced by ``ERRNO(MARK)``."""
    program = seccomp.build(machine)
    arch = seccomp.arch_of(machine)
    assert arch is not None
    clone3 = seccomp.NUMBERS[arch]["clone3"]
    replaced = {0x00050000 | EPERM} | ({0x00050000 | ENOSYS} if enosys else set())
    out = bytearray()
    previous = (0, 0, 0, 0)
    for code, jt, jf, k in struct.iter_unpack("<HBBI", program):
        # clone3's own ENOSYS (the line after its number test) is part of the product's behavior,
        # not the number ceiling: it stays as it is
        is_clone3_answer = code == 0x06 and previous[0] == 0x15 and previous[3] == clone3
        previous = (code, jt, jf, k)
        if code == 0x06 and k in replaced and not is_clone3_answer:
            k = 0x00050000 | MARK
        out += struct.pack("<HBBI", code, jt, jf, k)
    return bytes(out)


def raw_run(
    lab: Lab, command: list[str], program: bytes | None, timeout: float = 60.0
) -> subprocess.CompletedProcess[str]:
    """The product's sandbox argv run directly, with ``program`` (or no filter at all) as the
    seccomp program. A probe of the kernel's answer, never a product path."""
    found = sandbox.probe()
    assert found.path is not None
    read_fd = -1
    if program is not None:
        r, w = os.pipe()
        os.write(w, program)
        os.close(w)
        read_fd = r
    argv = sandbox.build_argv(
        found.path, str(lab.work), command, seccomp_fd=read_fd if read_fd >= 3 else 99,
        wsl_dir=os.path.isdir(sandbox.WSL_DIR),
    )  # fmt: skip
    if program is None:
        i = argv.index("--seccomp")
        del argv[i : i + 2]
    env = sandbox.build_env({}, [])
    try:
        return subprocess.run(  # noqa: S603
            argv, capture_output=True, text=True, timeout=timeout, env=env,
            pass_fds=(read_fd,) if read_fd >= 0 else (), check=False, cwd="/",
        )  # fmt: skip
    finally:
        if read_fd >= 0:
            os.close(read_fd)


def script(lab: Lab, name: str, text: str) -> str:
    path = lab.work / name
    path.write_text(textwrap.dedent(text))
    return str(path)


def numbers() -> dict[str, int]:
    arch = seccomp.arch_of()
    assert arch is not None
    return seccomp.NUMBERS[arch]


#: What the design (D-47) promises, written out here so that dropping a name from
#: ``seccomp.DENIED`` fails this suite instead of silently shrinking what it tests.
MUST_DENY = frozenset(
    "io_uring_setup io_uring_enter io_uring_register bpf userfaultfd perf_event_open init_module "
    "finit_module delete_module kexec_load kexec_file_load reboot swapon swapoff acct quotactl "
    "syslog mount umount2 pivot_root chroot open_tree move_mount fsopen fsconfig fsmount fspick "
    "mount_setattr ptrace process_vm_readv process_vm_writev pidfd_getfd process_madvise kcmp "
    "name_to_handle_at open_by_handle_at keyctl add_key request_key setns fanotify_init".split()
)


def denied_numbers() -> dict[str, int]:
    assert MUST_DENY <= set(seccomp.DENIED)
    return {n: nr for n, nr in numbers().items() if n in seccomp.DENIED}


def calls_of(result_text: str) -> dict[str, list[int]]:
    return json.loads(result_text.strip().splitlines()[-1])


# -- the denied calls --------------------------------------------------------------------------------


def test_every_denied_call_returns_eperm_through_the_product(lab: Lab) -> None:
    path = script(lab, "calls.py", CALLS)
    result = lab.run([PY, path, json.dumps(denied_numbers())])
    assert result.doc["status"] == "ok", result.text
    got = calls_of(result.out)
    assert set(got) == set(denied_numbers())
    assert {n: v for n, v in got.items() if v != [-1, EPERM]} == {}


def test_every_denied_call_is_answered_by_the_filter_not_by_the_kernel(lab: Lab) -> None:
    path = script(lab, "calls.py", CALLS)
    done = raw_run(lab, [PY, path, json.dumps(denied_numbers())], marked_program())
    assert done.returncode == 0, done.stderr
    got = calls_of(done.stdout)
    assert {n: v for n, v in got.items() if v != [-1, MARK]} == {}


def test_the_control_without_a_filter_reaches_the_kernel(lab: Lab) -> None:
    """The filter changes the answer: without it many of these calls fail differently (so the
    EPERM above is the filter's) and none of them can succeed in this sandbox (no capabilities)."""
    path = script(lab, "calls.py", CALLS)
    done = raw_run(lab, [PY, path, json.dumps(denied_numbers())], None)
    assert done.returncode == 0, done.stderr
    got = calls_of(done.stdout)
    # nothing succeeded, filter or not (modify_ldt returns its error as an unsigned 32-bit value)
    assert all(ret == -1 or ret >= 2**32 - 4096 for ret, _ in got.values()), got
    differing = sorted(n for n, (_, e) in got.items() if e != EPERM)
    # the kernel answers EINVAL, EFAULT, EBADF, ENOSYS... for these: only the filter says EPERM
    wanted = {
        "io_uring_setup",
        "io_uring_enter",
        "perf_event_open",
        "userfaultfd",
        "mount",
        "chroot",
    }
    assert wanted <= set(differing), got
    assert len(differing) >= 15, got


def test_clone3_returns_enosys_which_the_kernel_does_not(lab: Lab) -> None:
    nr = str(numbers()["clone3"])
    path = script(lab, "one.py", ONE)
    filtered = lab.run([PY, path, nr, "0", "0"])
    assert json.loads(filtered.out) == [-1, ENOSYS]
    control = raw_run(lab, [PY, path, nr, "0", "0"], None)
    assert json.loads(control.stdout)[1] != ENOSYS, control.stdout  # EINVAL or EFAULT


# -- arguments ---------------------------------------------------------------------------------------

CLONE_NEW = {
    "CLONE_NEWNS": 0x00020000, "CLONE_NEWCGROUP": 0x02000000, "CLONE_NEWUTS": 0x04000000,
    "CLONE_NEWTIME": 0x00000080, "CLONE_NEWIPC": 0x08000000, "CLONE_NEWUSER": 0x10000000, "CLONE_NEWPID": 0x20000000,
    "CLONE_NEWNET": 0x40000000,
}  # fmt: skip


@pytest.mark.parametrize("call", ["unshare", "clone"])
def test_namespace_flags_are_denied_by_the_filter(lab: Lab, call: str) -> None:
    nr = str(numbers()[call])
    path = script(lab, "one.py", ONE)
    for name, flag in CLONE_NEW.items():
        args = [nr, hex(flag), "0", "0", "0", "0"]
        got = json.loads(lab.run([PY, path, *args]).out)
        assert got == [-1, EPERM], (name, got)
        marked = json.loads(raw_run(lab, [PY, path, *args], marked_program()).stdout)
        assert marked == [-1, MARK], (name, marked)  # the filter answered, not the kernel


def test_unshare_without_namespace_flags_still_works(lab: Lab) -> None:
    path = script(lab, "one.py", ONE)
    got = json.loads(lab.run([PY, path, str(numbers()["unshare"]), "0x400"]).out)  # CLONE_FILES
    assert got == [0, 0]


def test_personality_allows_the_safe_values_only(lab: Lab) -> None:
    nr = str(numbers()["personality"])
    path = script(lab, "one.py", ONE)
    assert json.loads(lab.run([PY, path, nr, "0xffffffff"]).out)[1] == 0  # the query
    assert json.loads(lab.run([PY, path, nr, "0"]).out)[1] == 0
    assert json.loads(lab.run([PY, path, nr, "0x0400000"]).out) == [-1, EPERM]  # READ_IMPLIES_EXEC
    control = json.loads(raw_run(lab, [PY, path, nr, "0x0400000"], None).stdout)
    assert control[1] == 0, control  # the kernel would have allowed it: the filter denied


# -- socket families (D-53) ------------------------------------------------------------------------

# Runs inside the sandbox: each [name, nr, a0, a1, a2] is one call of socket(2)/socketpair(2) made
# with the raw syscall; prints name -> [ret, errno] (a created descriptor is closed at once).
SOCKETS = r"""
import ctypes, json, os, sys
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
out = {}
fds = (ctypes.c_int * 2)()
for name, nr, a0, a1, a2 in json.loads(sys.argv[1]):
    ctypes.set_errno(0)
    if name.startswith("pair_"):
        r = libc.syscall(ctypes.c_long(nr), ctypes.c_ulong(a0), ctypes.c_ulong(a1), ctypes.c_ulong(a2), fds)
        if r == 0:
            os.close(fds[0]); os.close(fds[1])
    else:
        r = libc.syscall(ctypes.c_long(nr), ctypes.c_ulong(a0), ctypes.c_ulong(a1), ctypes.c_ulong(a2))
        if r >= 0:
            os.close(r)
    out[name] = [r, ctypes.get_errno()]
print(json.dumps(out))
"""

SOCK_STREAM, SOCK_DGRAM, SOCK_RAW, SOCK_SEQPACKET, SOCK_DCCP = 1, 2, 3, 5, 6
#: name -> (domain, type, protocol): the families the sandbox must not reach. Harmless even
#: without the filter (a socket that is created is closed at once and never used).
DENIED_SOCKETS = {
    "AF_NETLINK_generic": (16, SOCK_RAW, 16),
    "AF_NETLINK_netfilter": (16, SOCK_RAW, 12),
    "AF_NETLINK_audit": (16, SOCK_RAW, 9),
    "AF_NETLINK_crypto": (16, SOCK_RAW, 21),
    "AF_NETLINK_sock_diag": (16, SOCK_DGRAM, 4),
    "AF_PACKET": (17, SOCK_RAW, 0),
    "AF_KEY": (15, SOCK_RAW, 2),
    "AF_ALG": (38, SOCK_SEQPACKET, 0),
    "AF_VSOCK": (40, SOCK_STREAM, 0),
    "AF_BLUETOOTH": (31, SOCK_STREAM, 0),
    "AF_RDS": (21, SOCK_SEQPACKET, 0),
    "AF_TIPC": (30, 4, 0),
    "AF_X25": (9, SOCK_SEQPACKET, 0),
    "AF_PPPOX": (24, SOCK_STREAM, 0),
    "AF_SMC": (43, SOCK_STREAM, 0),
    "AF_QIPCRTR": (42, SOCK_DGRAM, 0),
    "AF_CAN": (29, SOCK_RAW, 1),
    "AF_UNSPEC": (0, SOCK_STREAM, 0),
    "AF_MAX_plus": (46, SOCK_STREAM, 0),
    "huge": (0xFFFFFFFF, SOCK_STREAM, 0),
    # IP sockets other than TCP and UDP (D-53): protocols the kernel would autoload modules for
    "AF_INET_stream_sctp": (2, SOCK_STREAM, 132),
    "AF_INET_seqpacket_0": (2, SOCK_SEQPACKET, 0),
    "AF_INET_seqpacket_sctp": (2, SOCK_SEQPACKET, 132),
    "AF_INET_dgram_udplite": (2, SOCK_DGRAM, 136),
    "AF_INET_dccp": (2, SOCK_DCCP, 0),
    "AF_INET_raw": (2, SOCK_RAW, 0),
    "AF_INET_raw_tcp": (2, SOCK_RAW, 6),
    "AF_INET_stream_mptcp": (2, SOCK_STREAM, 262),
    "AF_INET6_stream_sctp": (10, SOCK_STREAM, 132),
    "AF_INET6_seqpacket_0": (10, SOCK_SEQPACKET, 0),
    "AF_INET6_seqpacket_sctp": (10, SOCK_SEQPACKET, 132),
    "AF_INET6_dgram_udplite": (10, SOCK_DGRAM, 136),
    "AF_INET6_dccp": (10, SOCK_DCCP, 0),
    "AF_INET6_raw": (10, SOCK_RAW, 0),
}
ALLOWED_SOCKETS = {
    "AF_UNIX_stream": (1, SOCK_STREAM, 0),
    "AF_UNIX_dgram": (1, SOCK_DGRAM, 0),
    "AF_UNIX_seqpacket": (1, SOCK_SEQPACKET, 0),
    "AF_INET_stream": (2, SOCK_STREAM, 0),
    "AF_INET_dgram": (2, SOCK_DGRAM, 0),
    "AF_NETLINK_route": (16, SOCK_RAW, 0),
    "AF_INET_stream_tcp": (2, SOCK_STREAM, 6),
    "AF_INET_dgram_udp": (2, SOCK_DGRAM, 17),
    "AF_INET_stream_flags": (2, SOCK_STREAM | 0x80000 | 0x800, 0),
}
#: IPv6 may be disabled on a host: the kernel's EAFNOSUPPORT is fine, the filter's EPERM is not.
IPV6_SOCKETS = {
    "AF_INET6_stream": (10, SOCK_STREAM, 0),
    "AF_INET6_stream_tcp": (10, SOCK_STREAM, 6),
    "AF_INET6_dgram": (10, SOCK_DGRAM, 0),
    "AF_INET6_dgram_udp": (10, SOCK_DGRAM, 17),
}


def socket_calls() -> list[list[object]]:
    nums = numbers()
    calls: list[list[object]] = [
        [n, nums["socket"], *args] for n, args in {**DENIED_SOCKETS, **ALLOWED_SOCKETS}.items()
    ]
    calls += [[n, nums["socket"], *args] for n, args in IPV6_SOCKETS.items()]
    calls += [
        ["pair_AF_UNIX", nums["socketpair"], 1, SOCK_STREAM, 0],
        ["pair_AF_INET", nums["socketpair"], 2, SOCK_STREAM, 0],
        ["pair_AF_NETLINK", nums["socketpair"], 16, SOCK_RAW, 0],
        ["pair_AF_ALG", nums["socketpair"], 38, SOCK_SEQPACKET, 0],
    ]
    return calls


def test_the_denied_socket_families_return_eperm_through_the_product(lab: Lab) -> None:
    path = script(lab, "sockets.py", SOCKETS)
    result = lab.run([PY, path, json.dumps(socket_calls())])
    assert result.doc["status"] == "ok", result.text
    got = calls_of(result.out)
    wanted = [*DENIED_SOCKETS, "pair_AF_INET", "pair_AF_NETLINK", "pair_AF_ALG"]
    assert {n: got[n] for n in wanted if got[n] != [-1, EPERM]} == {}


def test_the_denied_socket_families_are_answered_by_the_filter_not_by_the_kernel(lab: Lab) -> None:
    path = script(lab, "sockets.py", SOCKETS)
    done = raw_run(lab, [PY, path, json.dumps(socket_calls())], marked_program())
    assert done.returncode == 0, done.stderr
    got = calls_of(done.stdout)
    wanted = [*DENIED_SOCKETS, "pair_AF_INET", "pair_AF_NETLINK", "pair_AF_ALG"]
    assert {n: got[n] for n in wanted if got[n] != [-1, MARK]} == {}
    # and nothing the sandbox needs was answered by the filter
    allowed = [*ALLOWED_SOCKETS, *IPV6_SOCKETS, "pair_AF_UNIX"]
    assert {n: got[n] for n in allowed if got[n][1] == MARK} == {}


def test_the_allowed_socket_families_still_work(lab: Lab) -> None:
    path = script(lab, "sockets.py", SOCKETS)
    result = lab.run([PY, path, json.dumps(socket_calls())])
    got = calls_of(result.out)
    for name in (*ALLOWED_SOCKETS, "pair_AF_UNIX"):
        assert got[name][0] >= 0, (name, got[name])
    # IPv6 is the kernel's to say (a host may have it disabled), never the filter's
    assert {n: got[n] for n in IPV6_SOCKETS if got[n][1] == EPERM} == {}


def test_the_control_without_a_filter_shows_the_families_were_reachable(lab: Lab) -> None:
    """Without the filter several of the denied families can be created in the sandbox's own
    network namespace (which is why D-53 exists); this pins that the denial is the filter's."""
    path = script(lab, "sockets.py", SOCKETS)
    done = raw_run(lab, [PY, path, json.dumps(socket_calls())], None)
    assert done.returncode == 0, done.stderr
    got = calls_of(done.stdout)
    created = sorted(n for n in DENIED_SOCKETS if got[n][0] >= 0)
    if not {"AF_NETLINK_audit", "AF_NETLINK_generic"} <= set(created):
        # keep the one thing that holds on every host: the filter did not answer
        assert all(got[n][1] != MARK for n in got)
        pytest.skip(
            f"this kernel cannot create the audit/generic netlink sockets unfiltered: {got}"
        )
    # raw netlink protocols are built into every kernel; the others depend on the host's modules
    assert {"AF_NETLINK_audit", "AF_NETLINK_generic"} <= set(created), got
    # none of them were answered by the filter (EPERM may still be the kernel's own capability check)
    assert all(got[n][1] != MARK for n in got)


def test_python_sees_the_denial_as_permission_error_and_loopback_still_works(lab: Lab) -> None:
    code = (
        "import socket\n"
        "for fam in (socket.AF_ALG, socket.AF_VSOCK, socket.AF_PACKET):\n"
        "    try:\n        socket.socket(fam, socket.SOCK_STREAM)\n    except PermissionError:\n        print('denied', int(fam))\n"
        "    except OSError as e:\n        print('other', int(fam), e.errno)\n"
        "try:\n    socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 12)\nexcept PermissionError:\n    print('denied netlink-12')\n"
        "ok = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE); ok.close(); print('route ok')\n"
    )
    result = lab.run([PY, "-c", code])
    assert result.out.split("\n")[:-1] == [
        "denied 38", "denied 40", "denied 17", "denied netlink-12", "route ok",
    ], result.out  # fmt: skip


NETWORK_WORKLOAD = r"""
import asyncio, http.server, json, multiprocessing, socket, socketserver, threading, urllib.request
ok = {}
# a threaded TCP echo server and client on loopback
class H(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.sendall(self.request.recv(16).upper())
srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H); srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
with socket.create_connection(srv.server_address, timeout=5) as c:
    c.sendall(b"abc"); ok["threading_tcp_server"] = c.recv(8) == b"ABC"
srv.shutdown()
# http.server + urllib on loopback
class Q(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"pong")
    def log_message(self, *a): pass
httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Q)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
ok["http"] = urllib.request.urlopen("http://127.0.0.1:%d/" % httpd.server_address[1], timeout=5).read() == b"pong"
httpd.shutdown()
# IPv4 and IPv6 loopback datagrams, a unix stream socket in the filesystem, an abstract one
a = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); a.bind(("127.0.0.1", 0))
b = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); b.sendto(b"u", a.getsockname()); ok["udp"] = a.recv(1) == b"u"
try:
    s6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM); s6.bind(("::1", 0)); ok["inet6"] = True
except OSError as e:
    ok["inet6"] = e.errno != 1  # a host without IPv6 says so itself; the filter says EPERM
us = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); us.bind("/tmp/rr.sock"); us.listen(1)
uc = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); uc.connect("/tmp/rr.sock"); ok["unix_path"] = us.accept()[0] is not None
ab = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); ab.bind("\0rr-abstract"); ab.listen(1)
ac = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); ac.connect("\0rr-abstract"); ok["unix_abstract"] = ab.accept()[0] is not None
# the address-resolution and interface calls that use netlink in the C library
ok["getaddrinfo_addrconfig"] = bool(socket.getaddrinfo("127.0.0.1", 80, flags=socket.AI_ADDRCONFIG))
ok["if_nameindex"] = (1, "lo") in socket.if_nameindex()
ok["gethostname"] = bool(socket.gethostname())
# asyncio (its loop wakes through a socketpair)
async def main():
    async def echo(r, w):
        w.write(await r.readexactly(3)); await w.drain(); w.close()
    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    r, w = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
    w.write(b"xyz"); await w.drain(); got = await r.readexactly(3); w.close(); server.close()
    return got
ok["asyncio"] = asyncio.run(main()) == b"xyz"
# multiprocessing: a pool, a manager-free queue and a listener connection
def sq(x): return x * x
if __name__ == "__main__":
    with multiprocessing.get_context("fork").Pool(2) as pool:
        ok["mp_pool"] = pool.map(sq, range(5)) == [0, 1, 4, 9, 16]
    from multiprocessing.connection import Client, Listener
    with Listener(("127.0.0.1", 0)) as lst:
        t = threading.Thread(target=lambda: Client(lst.address).send("hello")); t.start()
        with lst.accept() as conn:
            ok["mp_connection"] = conn.recv() == "hello"
        t.join()
    print(json.dumps(ok))
"""


def test_network_workloads_of_build_and_test_tools_run_under_the_filter(lab: Lab) -> None:
    path = script(lab, "netwl.py", NETWORK_WORKLOAD)
    result = lab.run([PY, path])
    assert result.doc["status"] == "ok", (result.text, result.out)
    ok = json.loads(result.out.strip().splitlines()[-1])
    assert len(ok) >= 12 and all(ok.values()), ok


def test_getifaddrs_of_the_c_library_works_for_the_route_protocol(lab: Lab) -> None:
    """glibc's ``getifaddrs`` (used by psutil, many test suites, Go and node wrappers) opens a
    ``NETLINK_ROUTE`` socket; D-53 keeps that one netlink protocol for it."""
    code = (
        "import ctypes\nlibc = ctypes.CDLL(None, use_errno=True)\np = ctypes.c_void_p()\n"
        "print(libc.getifaddrs(ctypes.byref(p)), ctypes.get_errno())\n"
    )
    result = lab.run([PY, "-c", code])
    assert result.out.split() == ["0", "0"], result.out


NEWLINK = r"""
import socket, struct
s = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE)
def attr(t, d):
    n = 4 + len(d)
    return struct.pack("HH", n, t) + d + b"\0" * (-n % 4)
body = struct.pack("BxHiII", 0, 0, 0, 0, 0) + attr(3, b"rrx0\0") + attr(18, attr(1, b"dummy\0"))
# RTM_NEWLINK, NLM_F_REQUEST | NLM_F_ACK | NLM_F_EXCL | NLM_F_CREATE: a dummy link in the sandbox's own namespace
s.send(struct.pack("IHHII", 16 + len(body), 16, 0x1 | 0x4 | 0x200 | 0x400, 1, 0) + body)
print(struct.unpack_from("i", s.recv(4096), 16)[0])
"""


def test_the_allowed_route_socket_cannot_change_the_network_without_capabilities(lab: Lab) -> None:
    path = script(lab, "newlink.py", NEWLINK)
    result = lab.run([PY, path])
    assert result.out.split() == ["-1"], result.out  # -EPERM from the kernel: no CAP_NET_ADMIN


def test_abstract_unix_sockets_of_the_host_are_not_reachable_from_the_sandbox(lab: Lab) -> None:
    """``--unshare-net`` gives the sandbox its own abstract socket namespace: AF_UNIX stays
    allowed (D-53) because a listener of the host's network namespace cannot be reached."""
    import socket as hostsocket

    name = f"\0review-run-test-{os.getpid()}-{os.urandom(4).hex()}"
    listener = hostsocket.socket(hostsocket.AF_UNIX, hostsocket.SOCK_STREAM)
    try:
        listener.bind(name)
        listener.listen(1)
        code = (
            "import socket\ns = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            f"try:\n    s.connect({name!r})\n    print('CONNECTED')\n"
            "except OSError as e:\n    print('refused', e.errno)\n"
        )
        result = lab.run([PY, "-c", code])
        assert result.out.split() == ["refused", "111"], result.out  # ECONNREFUSED
        control = raw_run(lab, [PY, "-c", code], None)  # no filter: the namespace alone refuses
        assert control.stdout.split() == ["refused", "111"], control.stdout
        # and the host can still reach its own listener, so the refusal is the namespace's
        probe = hostsocket.socket(hostsocket.AF_UNIX, hostsocket.SOCK_STREAM)
        probe.connect(name)
        probe.close()
    finally:
        listener.close()


# -- syscalls newer than the tables (D-53) ---------------------------------------------------------

NEWER = {"first_unknown": 449, "open_tree_attr": 467, "far": 1000, "very_far": 0x3FFFFFFF}


def test_numbers_beyond_the_tables_are_enosys_answered_by_the_filter(lab: Lab) -> None:
    path = script(lab, "calls.py", CALLS)
    arg = json.dumps(NEWER)
    result = lab.run([PY, path, arg])
    assert result.doc["status"] == "ok", result.text
    assert {n: v for n, v in calls_of(result.out).items() if v != [-1, ENOSYS]} == {}
    # the same program with ENOSYS marked: the filter, not an old kernel, is what answers
    done = raw_run(lab, [PY, path, arg], marked_program(enosys=True))
    assert {n: v for n, v in calls_of(done.stdout).items() if v != [-1, MARK]} == {}, done.stderr
    # the highest number of the tables is still the kernel's own (process_mrelease: EINVAL/EBADF)
    top = json.dumps({"process_mrelease": seccomp.MAX_KNOWN_SYSCALL})
    kept = calls_of(raw_run(lab, [PY, path, top], marked_program(enosys=True)).stdout)
    assert kept["process_mrelease"][1] != MARK, kept


# -- inheritance and the state of the process ----------------------------------------------------------

STATE = r"""
import ctypes, json, os, subprocess, sys, threading
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
NR = int(sys.argv[1])

def uring():
    ctypes.set_errno(0)
    r = libc.syscall(ctypes.c_long(NR), ctypes.c_ulong(8), ctypes.c_ulong(0))
    return [r, ctypes.get_errno()]

def status():
    keys = ("NoNewPrivs", "Seccomp", "Seccomp_filters")
    got = {}
    for line in open("/proc/self/status"):
        k, _, v = line.partition(":")
        if k in keys:
            got[k] = v.strip()
    return got

out = {"main": uring(), "status": status()}
box = []
t = threading.Thread(target=lambda: box.append(uring()))
t.start(); t.join()
out["thread"] = box[0]
pid = os.fork()
if pid == 0:
    r = uring()
    os.write(1, (json.dumps(["fork", r]) + "\n").encode())
    os._exit(0)
os.waitpid(pid, 0)
child = subprocess.run([sys.executable, "-c", "import sys,json;sys.path.insert(0,%r);" % os.path.dirname(os.path.abspath(__file__)) + "import ctypes;libc=ctypes.CDLL(None,use_errno=True);libc.syscall.restype=ctypes.c_long;r=libc.syscall(ctypes.c_long(%d),ctypes.c_ulong(8),ctypes.c_ulong(0));print(json.dumps(['exec',[r,ctypes.get_errno()]]))" % NR], capture_output=True, text=True)
out["exec"] = child.stdout.strip()
print(json.dumps(out))
"""


def test_the_filter_is_in_force_and_inherited_by_threads_forks_and_execs(lab: Lab) -> None:
    path = script(lab, "state.py", STATE)
    result = lab.run([PY, path, str(numbers()["io_uring_setup"])])
    assert result.doc["status"] == "ok", result.text
    lines = result.out.strip().splitlines()
    assert json.loads(lines[0]) == ["fork", [-1, EPERM]]
    doc = json.loads(lines[-1])
    assert doc["main"] == [-1, EPERM] and doc["thread"] == [-1, EPERM]
    assert json.loads(doc["exec"]) == ["exec", [-1, EPERM]]
    assert doc["status"]["Seccomp"] == "2"  # filter mode
    assert doc["status"]["NoNewPrivs"] == "1"  # so no setuid program can drop the filter
    assert int(doc["status"].get("Seccomp_filters", "1")) >= 1


ADD_FILTER = r"""
import ctypes, json, struct, sys
libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
libc.prctl.restype = ctypes.c_int
NR = int(sys.argv[1])
allow_all = struct.pack("<HBBI", 0x06, 0, 0, 0x7FFF0000)  # BPF_RET | ALLOW
buf = ctypes.create_string_buffer(allow_all)
class Prog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]
prog = Prog(1, ctypes.addressof(buf))
set_ok = libc.prctl(22, 2, ctypes.byref(prog), 0, 0)  # PR_SET_SECCOMP, SECCOMP_MODE_FILTER
set_errno = ctypes.get_errno()
ctypes.set_errno(0)
r = libc.syscall(ctypes.c_long(NR), ctypes.c_ulong(8), ctypes.c_ulong(0))
print(json.dumps({"added": set_ok, "added_errno": set_errno, "after": [r, ctypes.get_errno()]}))
"""


def test_the_command_can_add_a_filter_but_cannot_remove_ours(lab: Lab) -> None:
    path = script(lab, "add.py", ADD_FILTER)
    result = lab.run([PY, path, str(numbers()["io_uring_setup"])])
    doc = json.loads(result.out.strip().splitlines()[-1])
    assert doc["added"] == 0, doc  # allowed: filters only stack
    assert doc["after"] == [-1, EPERM], doc  # the allow-all filter did not lift ours


def test_the_filter_descriptor_does_not_reach_the_command(lab: Lab) -> None:
    result = lab.run([PY, "-c", "import os; print(sorted(set(os.listdir('/proc/self/fd'))))"])
    shown = eval(result.out.strip())  # noqa: S307 - our own list of digit strings
    assert set(shown) <= {"0", "1", "2", "3"}, shown  # 3 is the listing's own descriptor


# -- the foreign ABIs ---------------------------------------------------------------------------------


def test_the_x32_abi_and_i386_compat_kill_the_process(lab: Lab, tmp_path: Path) -> None:
    if seccomp.arch_of() != "x86_64":
        pytest.skip("x86_64 only")
    x32 = script(
        lab,
        "x32.py",
        """
        import ctypes, subprocess, sys
        code = ("import ctypes;l=ctypes.CDLL(None,use_errno=True);l.syscall.restype=ctypes.c_long;"
                "print('survived',l.syscall(ctypes.c_long(0x40000000|39)),ctypes.get_errno())")
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        print("returncode", done.returncode, repr(done.stdout.strip()))
        """,
    )
    result = lab.run([PY, x32])
    assert "returncode -31" in result.out and "survived" not in result.out, result.out  # SIGSYS
    control = raw_run(lab, [PY, x32], None)
    assert "returncode -31" not in control.stdout, control.stdout  # the kernel alone does not kill


def test_a_32_bit_system_call_kills_the_process(lab: Lab) -> None:
    if seccomp.arch_of() != "x86_64" or shutil.which("gcc") is None:
        pytest.skip("needs x86_64 and gcc")
    src = lab.outside / "int80.c"
    src.write_text(
        'int main(void){ long r; __asm__ volatile("int $0x80":"=a"(r):"a"(20)); return 0; }\n'
    )
    exe = lab.work / "int80"
    built = subprocess.run(  # noqa: S603
        ["/usr/bin/gcc", "-O0", "-o", str(exe), str(src)], capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip
    if built.returncode != 0:
        pytest.skip("gcc could not build the probe")
    result = lab.run([str(exe)])
    assert result.doc["exit_code"] == 128 + 31, (result.doc, result.out)  # SIGSYS
    control = raw_run(lab, [str(exe)], None)
    assert control.returncode == 0, control.returncode  # without the filter the call is made


ASAN_C = "int main(void){ return 0; }\n"


def test_a_clean_asan_binary_exits_1_under_the_filter_unless_leak_detection_is_off(
    lab: Lab,
) -> None:
    """LeakSanitizer needs ``ptrace``, which the filter denies (D-47 residual risk): even a clean
    AddressSanitizer program exits 1 with the LSan message, and 0 with ``detect_leaks=0``."""
    gcc = shutil.which("gcc")
    if gcc is None or seccomp.arch_of() is None:
        pytest.skip("needs gcc")
    src = lab.outside / "asan.c"
    src.write_text(ASAN_C)
    exe = lab.work / "asan"
    built = subprocess.run(  # noqa: S603
        [gcc, "-fsanitize=address", "-o", str(exe), str(src)],
        capture_output=True, text=True, check=False, timeout=120, cwd=str(lab.outside),
        env={"PATH": "/usr/bin:/bin", "HOME": str(lab.outside), "XDG_CONFIG_HOME": str(lab.outside)},
    )  # fmt: skip
    if built.returncode != 0:
        pytest.skip("this gcc cannot build with -fsanitize=address")
    control = raw_run(lab, [str(exe)], None)
    if control.returncode != 0:
        pytest.skip(f"the ASan binary does not run even without the filter: {control.stderr[:200]}")
    result = lab.run([str(exe)])
    assert result.doc["exit_code"] == 1, (result.doc, result.out)
    assert "LeakSanitizer has encountered a fatal error" in result.out + result.text
    quiet = lab.run(["env", "ASAN_OPTIONS=detect_leaks=0", str(exe)])
    assert quiet.doc["exit_code"] == 0, (quiet.doc, quiet.out)


# -- ordinary workloads still run ----------------------------------------------------------------------

WORKLOAD = r"""
import json, mmap, os, select, socket, subprocess, sys, threading, time
ok = {}
# threads and a lock contended through futexes
total = [0]; lock = threading.Lock()
def work():
    for _ in range(2000):
        with lock:
            total[0] += 1
ts = [threading.Thread(target=work) for _ in range(8)]
[t.start() for t in ts]; [t.join() for t in ts]
ok["threads"] = total[0] == 16000
# fork and exec
pid = os.fork()
if pid == 0:
    os._exit(7)
ok["fork"] = os.waitpid(pid, 0)[1] >> 8 == 7
ok["exec"] = subprocess.run(["/bin/echo", "hi"], capture_output=True, text=True).stdout == "hi\n"
ok["posix_spawn"] = os.waitpid(os.posix_spawn("/bin/true", ["true"], {}), 0)[1] == 0
# memory
m = mmap.mmap(-1, 1 << 20); m[0:4] = b"abcd"; ok["mmap"] = m[0:4] == b"abcd"; m.close()
ok["getrandom"] = len(os.urandom(64)) == 64 and len(os.getrandom(16)) == 16
ok["memfd"] = os.memfd_create("x") > 2
# sockets inside the (loopback only) network namespace
a, b = socket.socketpair(); a.send(b"x"); ok["socketpair"] = b.recv(1) == b"x"
srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
cli = socket.create_connection(srv.getsockname(), timeout=5); conn, _ = srv.accept()
cli.send(b"ping"); ok["tcp_loopback"] = conn.recv(4) == b"ping"
ep = select.epoll(); ep.register(conn.fileno(), select.EPOLLIN); cli.send(b"z")
ok["epoll"] = bool(ep.poll(2))
u = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); ok["af_unix"] = u is not None
try:
    socket.create_connection(("192.0.2.1", 9), timeout=2); ok["no_outside_network"] = False
except OSError:
    ok["no_outside_network"] = True
# signals and timers
import signal
got = []
signal.signal(signal.SIGUSR1, lambda *a: got.append(1)); os.kill(os.getpid(), signal.SIGUSR1)
ok["signal"] = got == [1]
print(json.dumps(ok))
"""


def test_a_python_workload_with_threads_forks_sockets_and_mmap_runs(lab: Lab) -> None:
    path = script(lab, "workload.py", WORKLOAD)
    result = lab.run([PY, path])
    assert result.doc["status"] == "ok", (result.text, result.out)
    ok = json.loads(result.out.strip().splitlines()[-1])
    assert ok and all(ok.values()), ok


def test_git_runs_in_the_sandbox(lab: Lab) -> None:
    if shutil.which("git") is None or not os.path.exists("/usr/bin/git"):
        pytest.skip("no /usr/bin/git on this host")
    result = lab.sh(
        'set -e; cd "$HOME"; git init -q repo; cd repo; echo hello > f; git add f; '
        "git -c user.name=t -c user.email=t@example.invalid commit -q -m first; "
        "git log --oneline | wc -l; git status --short | wc -l; git gc -q; echo done"
    )
    assert result.doc["status"] == "ok", (result.text, result.out)
    assert result.out.split() == ["1", "0", "done"], result.out


MAKEFILE = """
all: prog
\t./prog

prog: prog.c
\tgcc -O1 -pthread -o prog prog.c
"""

PROG_C = r"""
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <unistd.h>
static void *run(void *p) { *(int *)p = 41; return NULL; }
int main(void) {
    int v = 0; pthread_t t;
    pthread_create(&t, NULL, run, &v); pthread_join(t, NULL);
    char *m = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    m[0] = 1; void *big = malloc(1 << 24); free(big);
    pid_t pid = fork(); if (pid == 0) _exit(3);
    int st; waitpid(pid, &st, 0);
    printf("c-ok %d %d %d\n", v + m[0], WEXITSTATUS(st), getpid() > 0);
    return 0;
}
"""


def test_make_and_gcc_build_and_run_a_threaded_program(lab: Lab) -> None:
    if not (os.path.exists("/usr/bin/make") and os.path.exists("/usr/bin/gcc")):
        pytest.skip("needs /usr/bin/make and /usr/bin/gcc")
    (lab.work / "Makefile").write_text(MAKEFILE)
    (lab.work / "prog.c").write_text(PROG_C)
    result = lab.run(["/usr/bin/make", "-j2"])
    assert result.doc["status"] == "ok", (result.text, result.out)
    assert "c-ok 42 3 1" in result.out, result.out


def _pytest_packages() -> list[Path] | None:
    """This test process's own pure-Python pytest stack, to copy into the throwaway (the sandbox
    cannot see a user site or a virtual environment). Found from the running process (``find_spec``
    over ``sys.path``), so no home directory is read; what lives under /usr the sandbox sees itself."""
    names = ("pytest", "_pytest", "pluggy", "iniconfig", "packaging", "exceptiongroup", "tomli",
             "typing_extensions", "py")  # fmt: skip
    out: list[Path] = []
    for name in names:
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            continue
        if spec is None or spec.origin is None or not spec.origin.endswith(".py"):
            continue
        f = Path(spec.origin)
        if str(f).startswith("/usr/"):
            continue
        out.append(f.parent if f.name == "__init__.py" else f)
    return out if any(p.name == "pytest" for p in out) else None


def test_a_pytest_run_of_a_small_project_passes(lab: Lab) -> None:
    pkgs = _pytest_packages()
    if pkgs is None:
        pytest.skip("this test process has no pure-Python pytest stack to copy")
    sandbox_python = subprocess.run(  # noqa: S603
        [PY, "-I", "-c", "import sys; print(sys.version_info[0], sys.version_info[1])"],
        capture_output=True, text=True, check=False, timeout=30, cwd="/",
    ).stdout.split()  # fmt: skip
    if sandbox_python != [str(sys.version_info[0]), str(sys.version_info[1])]:
        pytest.skip(
            f"the test process runs Python {sys.version_info[0]}.{sys.version_info[1]} and "
            f"{PY} is {'.'.join(sandbox_python)}: the copied pytest stack would not match"
        )
    vendor = lab.work / "vendor"
    vendor.mkdir()
    for p in pkgs:
        if p.is_dir():
            shutil.copytree(p, vendor / p.name, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(p, vendor / p.name)
    (lab.work / "test_small.py").write_text(
        textwrap.dedent(
            """
            import os, subprocess, threading

            def test_add():
                assert 1 + 1 == 2

            def test_threads_and_subprocess(tmp_path):
                box = []
                t = threading.Thread(target=lambda: box.append(1)); t.start(); t.join()
                assert box == [1]
                out = subprocess.run(["/bin/echo", "x"], capture_output=True, text=True).stdout
                assert out == "x\\n"
                (tmp_path / "f").write_text("data")
                assert (tmp_path / "f").read_text() == "data"

            def test_environment():
                assert os.environ["HOME"] == "/home/sandbox"
            """
        )
    )
    code = (
        "import sys; sys.path.insert(0, 'vendor'); import pytest; "
        "sys.exit(pytest.main(['-q', '-p', 'no:cacheprovider', 'test_small.py']))"
    )
    result = lab.run([PY, "-c", code])
    assert result.doc["exit_code"] == 0, (result.out, result.text)
    assert "3 passed" in result.out, result.out


def test_a_unittest_run_of_a_small_project_passes(lab: Lab) -> None:
    """The stdlib test runner under the filter: needs no vendored package, so it runs on any host
    whose sandbox has a ``python3`` (unlike the pytest test, which skips on a Python mismatch)."""
    (lab.work / "test_small_unittest.py").write_text(
        textwrap.dedent(
            """
            import os, subprocess, tempfile, threading, unittest

            class Small(unittest.TestCase):
                def test_add(self):
                    self.assertEqual(1 + 1, 2)

                def test_threads_and_subprocess(self):
                    box = []
                    t = threading.Thread(target=lambda: box.append(1)); t.start(); t.join()
                    self.assertEqual(box, [1])
                    out = subprocess.run(["/bin/echo", "x"], capture_output=True, text=True).stdout
                    self.assertEqual(out, "x\\n")
                    with tempfile.TemporaryDirectory() as d:
                        path = os.path.join(d, "f")
                        with open(path, "w") as f:
                            f.write("data")
                        with open(path) as f:
                            self.assertEqual(f.read(), "data")

                def test_environment(self):
                    self.assertEqual(os.environ["HOME"], "/home/sandbox")
            """
        )
    )
    result = lab.run([PY, "-m", "unittest", "-v", "test_small_unittest"])
    assert result.doc["exit_code"] == 0, (result.out, result.text)
    assert "Ran 3 tests" in result.out, result.out
    assert "OK" in result.out, result.out


# -- fail closed -------------------------------------------------------------------------------------


def test_an_unsupported_machine_never_starts_a_sandbox(lab: Lab) -> None:
    from review_run.sandbox import SandboxSkip

    cfg = {"command": ["/usr/bin/true"], "sandbox": "required"}
    with pytest.raises(SandboxSkip) as info:
        with sandbox.prepare(
            cfg, str(lab.work), probe_fn=lambda: sandbox.probe(machine="riscv64"), host_env={}
        ):
            raise AssertionError("a plan for a machine without a filter must not exist")
    assert info.value.reason == "sandbox_unsupported"
    with pytest.raises(
        SandboxSkip
    ) as preferred:  # never lowered: bwrap works, the filter is missing
        sandbox.decide("preferred", lambda: sandbox.probe(machine="riscv64"))
    assert preferred.value.reason == "sandbox_unsupported"


@pytest.mark.parametrize("size", [0, 4, 7, 9])
def test_bwrap_refuses_a_malformed_filter_and_the_command_does_not_run(lab: Lab, size: int) -> None:
    marker = lab.work / "ran"
    done = raw_run(lab, ["/bin/sh", "-c", f"echo ran > {marker}"], seccomp.build()[:size])
    assert done.returncode != 0
    assert not marker.exists(), "the command ran although its filter could not be loaded"


def test_the_trial_run_of_the_probe_gets_the_real_filter_and_passes(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[list[str], str | None]] = []
    real = sandbox.gateway.run

    def spy(argv: object, **kwargs: object) -> object:
        seen.append((list(argv), kwargs.get("stdin")))  # type: ignore[call-overload]
        return real(argv, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(sandbox.gateway, "run", spy)
    assert sandbox.probe().state == "ok"
    argv, stdin = seen[-1]  # the trial is the last call
    assert argv[argv.index("--seccomp") :][:2] == ["--seccomp", "0"]
    assert stdin is not None and stdin.encode("utf-8", "surrogateescape") == seccomp.build()
    missing = sandbox.probe(machine="riscv64")
    assert missing.state == "unsupported" and missing.filter_missing and missing.path is not None


def test_bwrap_refuses_the_real_filter_cut_to_a_multiple_of_eight(lab: Lab) -> None:
    """A whole number of 8-byte instructions that is not the whole program: the program is cut
    mid-way (its jumps run off the end), which the kernel refuses; the command must not run."""
    marker = lab.work / "ran"
    program = seccomp.build()
    cut = program[: len(program) - 8]
    assert len(cut) % 8 == 0 and len(cut) < len(program)
    done = raw_run(lab, ["/bin/sh", "-c", f"echo ran > {marker}"], cut)
    assert done.returncode != 0
    assert not marker.exists(), "the command ran although its filter was refused"


def test_this_host_reports_its_architecture(lab: Lab) -> None:
    assert seccomp.arch_of() is not None, f"no seccomp table for {os.uname().machine}"
    assert sys.platform.startswith("linux") and ctypes.sizeof(ctypes.c_long) == 8

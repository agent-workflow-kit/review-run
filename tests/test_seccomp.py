"""The seccomp program (issue #46, D-47): structure, behavior under a small classic-BPF
interpreter, golden bytes and the syscall numbers against the kernel headers."""

# ruff: noqa: E501

from __future__ import annotations

import os
import re
import struct
from pathlib import Path

import pytest

from review_run import seccomp

ARCHES = ("x86_64", "aarch64")
ARCH_FIELD = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}
EPERM, ENOSYS = 1, 38
ALLOW = 0x7FFF0000
KILL_PROCESS = 0x80000000
CLONE_NEW_BITS = (
    0x80,
    0x20000,
    0x02000000,
    0x04000000,
    0x08000000,
    0x10000000,
    0x20000000,
    0x40000000,
)


def errno_ret(code: int) -> int:
    return 0x00050000 | code


def decode(program: bytes) -> list[tuple[int, int, int, int]]:
    assert len(program) % 8 == 0
    return [struct.unpack("<HBBI", program[i : i + 8]) for i in range(0, len(program), 8)]


def run_filter(program: bytes, nr: int, arch: int, args: tuple[int, ...] = ()) -> int:
    """A classic BPF interpreter for the instruction subset seccomp programs use. Raises when a
    program does something outside it, jumps out of range or does not end in a return."""
    ins = decode(program)
    data = struct.pack("<iIQ6Q", nr, arch, 0, *[*args, *([0] * (6 - len(args)))])
    assert len(data) == 64
    acc = 0
    pc = 0
    steps = 0
    while True:
        steps += 1
        assert steps <= len(ins), "a loop"
        assert 0 <= pc < len(ins), "ran off the program"
        code, jt, jf, k = ins[pc]
        cls = code & 0x07
        if cls == 0x00:  # BPF_LD
            assert code == 0x20, f"unexpected load {code:#x}"  # LD|W|ABS
            assert k % 4 == 0 and k + 4 <= 64
            acc = struct.unpack_from("<I", data, k)[0]
            pc += 1
        elif cls == 0x05:  # BPF_JMP
            op = code & 0xF0
            assert code & 0x08 == 0, "only constants"
            if op == 0x10:
                hit = acc == k
            elif op == 0x40:
                hit = bool(acc & k)
            else:
                raise AssertionError(f"unexpected jump {code:#x}")
            pc += 1 + (jt if hit else jf)
        elif cls == 0x06:  # BPF_RET
            assert code == 0x06
            return k
        else:
            raise AssertionError(f"unexpected class {code:#x}")


def nums(arch: str) -> dict[str, int]:
    return seccomp.NUMBERS[arch]


# -- structure ------------------------------------------------------------------------------------


@pytest.mark.parametrize("arch", ARCHES)
def test_the_program_is_well_formed(arch: str) -> None:
    program = seccomp.build(arch)
    ins = decode(program)
    assert 0 < len(ins) <= 4096
    for i, (code, jt, jf, _k) in enumerate(ins):
        if code & 0x07 == 0x05:
            assert i + 1 + jt < len(ins) and i + 1 + jf < len(ins)
    assert ins[-1][0] == 0x06 and ins[-1][3] == ALLOW  # default allow is the last instruction


@pytest.mark.parametrize("arch", ARCHES)
def test_the_architecture_check_comes_first_and_a_mismatch_kills(arch: str) -> None:
    ins = decode(seccomp.build(arch))
    assert ins[0] == (0x20, 0, 0, 4)  # load seccomp_data.arch
    assert ins[1][0] == 0x15 and ins[1][3] == ARCH_FIELD[arch] and ins[1][1:3] == (1, 0)
    assert ins[2] == (0x06, 0, 0, KILL_PROCESS)
    assert ins[3] == (0x20, 0, 0, 0)  # then the number


@pytest.mark.parametrize("arch", ARCHES)
@pytest.mark.parametrize(
    "other", [0, 0x40000003, 0x40000028, 0xC000003E ^ 1, 0xC00000B7 ^ 1, 0xFFFFFFFF]
)
def test_a_foreign_architecture_is_killed_for_any_call(arch: str, other: int) -> None:
    program = seccomp.build(arch)
    for nr in (0, 1, 60, 231, 435):
        assert run_filter(program, nr, other) == KILL_PROCESS


def test_the_x32_abi_is_killed_on_x86_64_only() -> None:
    program = seccomp.build("x86_64")
    assert run_filter(program, 0x40000000 | 1, ARCH_FIELD["x86_64"]) == KILL_PROCESS
    assert run_filter(program, 0x40000000 | 425, ARCH_FIELD["x86_64"]) == KILL_PROCESS
    assert run_filter(program, 1, ARCH_FIELD["x86_64"]) == ALLOW
    # aarch64 has no such ABI: the same bit is just an unknown number
    assert run_filter(seccomp.build("aarch64"), 0x40000000 | 1, ARCH_FIELD["aarch64"]) == ALLOW


@pytest.mark.parametrize("arch", ARCHES)
def test_every_denied_call_is_present_and_returns_eperm(arch: str) -> None:
    program = seccomp.build(arch)
    table = nums(arch)
    assert table, arch
    for name in seccomp.DENIED:
        if name not in table:
            continue  # the architecture has no such call
        assert run_filter(program, table[name], ARCH_FIELD[arch]) == errno_ret(EPERM), name
    assert {n for n in seccomp.DENIED if n in table} >= {
        "io_uring_setup", "io_uring_enter", "io_uring_register", "bpf", "userfaultfd",
        "perf_event_open", "kexec_load", "kexec_file_load", "init_module", "finit_module",
        "delete_module", "mount", "umount2", "pivot_root", "chroot", "open_tree", "move_mount",
        "fsopen", "fsconfig", "fsmount", "fspick", "mount_setattr", "ptrace", "process_vm_readv",
        "process_vm_writev", "keyctl", "add_key", "request_key", "setns", "reboot", "swapon",
        "swapoff", "acct", "quotactl", "syslog", "kcmp", "lookup_dcookie", "name_to_handle_at",
        "open_by_handle_at", "pidfd_getfd", "process_madvise", "fanotify_init",
    }  # fmt: skip


def test_the_x86_only_calls_are_denied_on_x86_64() -> None:
    table = nums("x86_64")
    for name in ("iopl", "ioperm", "modify_ldt", "_sysctl", "uselib", "create_module"):
        assert run_filter(seccomp.build("x86_64"), table[name], ARCH_FIELD["x86_64"]) == errno_ret(
            EPERM
        )


@pytest.mark.parametrize("arch", ARCHES)
def test_clone3_is_enosys_so_runtimes_fall_back_to_clone(arch: str) -> None:
    assert run_filter(seccomp.build(arch), nums(arch)["clone3"], ARCH_FIELD[arch]) == errno_ret(
        ENOSYS
    )


@pytest.mark.parametrize("arch", ARCHES)
def test_ordinary_calls_are_allowed(arch: str) -> None:
    program = seccomp.build(arch)
    denied = {nums(arch)[n] for n in (*seccomp.DENIED, "clone3") if n in nums(arch)}
    special = {nums(arch)[n] for n in ("clone", "unshare", "personality")}
    for nr in range(0, 500):
        if nr in denied or nr in special:
            continue
        assert run_filter(program, nr, ARCH_FIELD[arch]) == ALLOW, nr
    assert (
        run_filter(program, 0x3FFFFFFF, ARCH_FIELD[arch]) == ALLOW
    )  # unknown: the kernel says ENOSYS


@pytest.mark.parametrize("arch", ARCHES)
@pytest.mark.parametrize("call", ["clone", "unshare"])
def test_namespace_flags_are_denied_and_thread_and_fork_flags_are_allowed(
    arch: str, call: str
) -> None:
    program = seccomp.build(arch)
    nr = nums(arch)[call]
    for bit in CLONE_NEW_BITS:
        assert run_filter(program, nr, ARCH_FIELD[arch], (bit,)) == errno_ret(EPERM), hex(bit)
        assert run_filter(program, nr, ARCH_FIELD[arch], (bit | 0x11,)) == errno_ret(EPERM)
        assert run_filter(program, nr, ARCH_FIELD[arch], (0x100 | bit,)) == errno_ret(EPERM)
    assert run_filter(program, nr, ARCH_FIELD[arch], (0x7E020000,)) == errno_ret(EPERM)
    thread = 0x100 | 0x200 | 0x400 | 0x800 | 0x10000 | 0x40000 | 0x80000 | 0x200000 | 0x400000
    assert run_filter(program, nr, ARCH_FIELD[arch], (thread,)) == ALLOW  # pthread_create
    assert (
        run_filter(program, nr, ARCH_FIELD[arch], (0x01200011,)) == ALLOW
    )  # fork: SIGCHLD|CHILD_SETTID|CLEARTID
    assert run_filter(program, nr, ARCH_FIELD[arch], (0x4111,)) == ALLOW  # vfork-like
    # every exit signal (the low byte of clone's flags) up to SIGRTMAX stays allowed; 0x80 is
    # CLONE_NEWTIME for unshare and never a valid signal for clone
    for sig in range(0, 65):
        assert run_filter(program, nr, ARCH_FIELD[arch], (0x01200000 | sig,)) == ALLOW, sig
    assert run_filter(program, nr, ARCH_FIELD[arch], (0,)) == ALLOW
    # the flag word is the low 32 bits only; nothing in the high half matters
    assert run_filter(program, nr, ARCH_FIELD[arch], (1 << 40 | 0x11,)) == ALLOW


@pytest.mark.parametrize("arch", ARCHES)
def test_personality_allows_only_the_container_values(arch: str) -> None:
    program = seccomp.build(arch)
    nr = nums(arch)["personality"]
    for value in (0, 0x8, 0x20000, 0x20008, 0xFFFFFFFF):
        assert run_filter(program, nr, ARCH_FIELD[arch], (value,)) == ALLOW, hex(value)
    for value in (0x0400000, 0x00400000, 0x1, 0x40000, 0x20001, 0x100, 0x2, 0xFFFFFFFE):
        assert run_filter(program, nr, ARCH_FIELD[arch], (value,)) == errno_ret(EPERM), hex(value)


def test_the_arg_blocks_do_not_leak_into_other_calls() -> None:
    program = seccomp.build("x86_64")
    t = nums("x86_64")
    # a call that is allowed whatever its first argument holds
    for value in (0, 0x40000000, 0x20000, 0xFFFFFFFF):
        for nr in (0, 1, 2, 9, 39, 202, 257):  # read write open mmap getpid futex openat
            assert nr not in t.values()
            assert run_filter(program, nr, ARCH_FIELD["x86_64"], (value,)) == ALLOW


# -- deterministic bytes ----------------------------------------------------------------------------


@pytest.mark.parametrize("arch", ARCHES)
def test_the_program_is_deterministic(arch: str) -> None:
    assert seccomp.build(arch) == seccomp.build(arch)


@pytest.mark.parametrize("arch", ARCHES)
def test_golden_bytes(arch: str) -> None:
    golden = Path(__file__).parent / "golden" / f"seccomp-{arch}.bpf"
    assert golden.read_bytes() == seccomp.build(arch), f"regenerate {golden.name} on purpose"


@pytest.mark.parametrize("arch", ARCHES)
def test_the_golden_files_are_whole_valid_instruction_lists(arch: str) -> None:
    data = (Path(__file__).parent / "golden" / f"seccomp-{arch}.bpf").read_bytes()
    assert data and len(data) % 8 == 0
    ins = decode(data)
    for i, (code, jt, jf, _k) in enumerate(ins):
        assert code in (0x20, 0x15, 0x45, 0x06), (i, hex(code))  # LD|W|ABS, JEQ, JSET, RET
        if code in (0x15, 0x45):
            assert i + 1 + jt < len(ins) and i + 1 + jf < len(ins), i
    assert ins[-1][0] == 0x06


# -- architectures --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("machine", "arch"),
    [("x86_64", "x86_64"), ("amd64", "x86_64"), ("aarch64", "aarch64"), ("arm64", "aarch64")],
)
def test_machines_map_to_a_table(machine: str, arch: str) -> None:
    assert seccomp.arch_of(machine) == arch
    assert seccomp.build(machine) == seccomp.build(arch)


@pytest.mark.parametrize(
    "machine",
    ["", "i686", "armv7l", "ppc64le", "s390x", "riscv64", "X86_64", "x86_64 ", "mips", "unknown"],
)
def test_an_unsupported_machine_has_no_filter_and_never_a_fallback(machine: str) -> None:
    assert seccomp.arch_of(machine) is None
    with pytest.raises(seccomp.UnsupportedArch):
        seccomp.build(machine)
    with pytest.raises(seccomp.UnsupportedArch):
        seccomp.open_fd(machine)


# -- numbers against the kernel headers -------------------------------------------------------------


def _header_numbers(path: str) -> dict[str, int] | None:
    p = Path(path)
    if not p.is_file():
        return None
    return {
        m.group(1): int(m.group(2))
        for m in re.finditer(r"#define __NR_(\w+)\s+(\d+)\s*$", p.read_text(), re.M)
    }


@pytest.mark.parametrize(
    ("arch", "header"),
    [("x86_64", "/usr/include/asm/unistd_64.h"), ("aarch64", "/usr/include/asm-generic/unistd.h")],
)
def test_the_numbers_are_the_headers_numbers(arch: str, header: str) -> None:
    found = _header_numbers(header)
    if found is None:
        pytest.skip(f"{header} is not installed")
    for name, nr in nums(arch).items():
        assert found.get(name) == nr, (arch, name)
    # a name the header knows must not be missing from a table that is meant to cover it
    wanted = {*seccomp.DENIED, "clone", "clone3", "unshare", "personality"}
    missing = {n for n in wanted if n in found} - set(nums(arch))
    assert not missing, (arch, sorted(missing))


def _header_define(path: Path, name: str) -> str | None:
    found = re.search(rf"^#define\s+{name}\s+(.+?)\s*$", path.read_text(), re.M)
    return re.sub(r"/\*.*?\*/", "", found.group(1)).strip() if found else None


def _header_value(path: Path, name: str) -> int:
    """A header ``#define`` that is a number, a name defined in the same headers or an ``|`` of
    those (the forms ``linux/audit.h`` uses for ``AUDIT_ARCH_*``)."""
    audit = Path("/usr/include/linux/audit.h")
    em = Path("/usr/include/linux/elf-em.h")
    text = _header_define(path, name)
    assert text is not None, name
    total = 0
    for part in re.sub(r"[()]", "", text).split("|"):
        part = part.strip()
        if re.fullmatch(r"(0x[0-9a-fA-F]+|\d+)[uU]?[lL]*", part):
            total |= int(part.rstrip("uUlL"), 0)
            continue
        for source in (audit, em):
            if _header_define(source, part) is not None:
                total |= _header_value(source, part)
                break
        else:
            raise AssertionError(f"{part} is not defined in the headers")
    return total


def test_the_audit_arch_constants_match_the_header() -> None:
    audit = Path("/usr/include/linux/audit.h")
    em = Path("/usr/include/linux/elf-em.h")
    if not (audit.is_file() and em.is_file()):
        pytest.skip("kernel headers (linux/audit.h, linux/elf-em.h) are not installed")
    assert seccomp.AUDIT_ARCH["x86_64"] == _header_value(audit, "AUDIT_ARCH_X86_64")
    assert seccomp.AUDIT_ARCH["aarch64"] == _header_value(audit, "AUDIT_ARCH_AARCH64")


# -- the descriptor ---------------------------------------------------------------------------------


def test_the_descriptor_holds_the_program_and_is_for_bwrap_to_read_to_the_end() -> None:
    fd = seccomp.open_fd("x86_64")
    try:
        assert fd >= 3
        os.set_blocking(fd, False)
        data = b""
        while True:
            block = os.read(fd, 65536)
            if not block:
                break  # EOF: the write end is closed
            data += block
        assert data == seccomp.build("x86_64")
        assert not os.get_inheritable(fd)  # inherited only through pass_fds
    finally:
        os.close(fd)


def test_the_program_fits_one_atomic_pipe_write() -> None:
    for arch in ARCHES:
        assert len(seccomp.build(arch)) <= 4096  # PIPE_BUF: the write cannot block

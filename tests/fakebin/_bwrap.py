"""Fake ``bwrap`` (bubblewrap): a strict argv grammar and a recorded call, nothing is sandboxed.

Compared with a real bubblewrap 0.13.1 by the live suite (``tests/live``, issue #36): the
status-line format and timing were corrected there; the mount, descriptor and limit semantics
of the profile were verified. Otherwise the option table and the checks below follow the C source
of bubblewrap 0.10.0 (``parse_args_recurse`` and ``main``), the release the profile needs as a
minimum because ``--ro-bind-fd`` first appears there (0.9.0's source has no ``bind-fd``). Which of
the other flags are older than 0.10.0 was not checked. Modeled as in the source: an unknown flag,
a missing argument, ``--size`` and ``--perms``
that no following ``--tmpfs`` (``--size``) or file-creating option (``--perms``) consumes,
modifiers given twice, ``--perms`` that is not octal up to 07777, ``--size`` that is not a
non-zero number, a capability that is neither ``ALL`` nor a ``CAP_*`` name, ``--disable-userns``
without ``--unshare-user`` (real: refused, verified) and ``--hostname`` without ``--unshare-uts``
(both checked after all options, in any order) and a missing command (usage on stderr, exit 1)
all exit 1. ``--help`` and ``--version`` act when they are parsed (later options are not read,
earlier ones are checked).
Stricter than the real program: a relative source or destination and an fd that is not 1 to 9
digits are refused at parse time. Mounts are not modeled (a path alias such as ``/lib`` for
``/usr/lib`` is invisible here; see ``tests/live``).

``--version`` prints ``bubblewrap <version>``; ``--help`` prints the golden usage text
``bwrap-help.txt`` (upstream's ``usage()``, not derived from this table). A run never executes the
command: it exits 0 for ``true`` and with the scenario's ``exit`` (default 0) otherwise. The
scenario (``scenario["bwrap"]``, set with ``FakeBin.install_bwrap``) knows:

* ``version``: the version text (default ``0.10.0``),
* ``usable``: ``false`` makes every run fail like a kernel without unprivileged user namespaces,
* ``hide_flags``: flags left out of ``--help`` (an older bubblewrap),
* ``exit``: the exit code of a command that is not ``true``,
* ``execute``: really run the command (see ``_execute``; ``ignore_term`` too). Without it the
  command is never run. Either way ``--json-status-fd`` gets ``{ "child-pid": n, ... }`` first
  and ``{ "exit-code": n }`` last, when the command has ended (real 0.13.1: written when the child
  ends, with its status, so a long command's line comes at its end; never written when exec
  fails, when the process dies by a signal or for ``fail_after_pid``),
* ``fail_after_pid``: a message; after the child-pid line the run prints ``bwrap: <message>`` on
  stderr and exits 1, with no exit-code line (a mount, ``chdir`` or ``exec`` failure after the
  clone).

SIGTERM, SIGINT and SIGHUP end the fake by that signal (as a real ``bwrap`` without a
handler dies), not by an exit code; ``ignore_term`` still ignores SIGTERM.

``check_fds`` (the default for a run) makes ``--*-fd`` flags fail with EBADF when the descriptor
is not open in the fake, as the real program does.
"""

from __future__ import annotations

import json
import os
import re
import signal
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from tests.fakebin._common import EXIT_FAKE_BUG, Call, Out, scenario

TOOL: Final = "bwrap"

# flag -> number of arguments
FLAGS: Final[dict[str, int]] = {
    "--help": 0, "--version": 0, "--level-prefix": 0, "--unshare-all": 0, "--share-net": 0,
    "--unshare-user": 0, "--unshare-user-try": 0, "--unshare-ipc": 0, "--unshare-pid": 0,
    "--unshare-net": 0, "--unshare-uts": 0, "--unshare-cgroup": 0, "--unshare-cgroup-try": 0,
    "--clearenv": 0, "--new-session": 0, "--die-with-parent": 0, "--as-pid-1": 0,
    "--disable-userns": 0, "--assert-userns-disabled": 0,
    "--args": 1, "--argv0": 1, "--userns": 1, "--userns2": 1, "--pidns": 1, "--uid": 1,
    "--gid": 1, "--hostname": 1, "--chdir": 1, "--unsetenv": 1, "--lock-file": 1,
    "--sync-fd": 1, "--remount-ro": 1, "--exec-label": 1, "--file-label": 1, "--proc": 1,
    "--dev": 1, "--tmpfs": 1, "--mqueue": 1, "--dir": 1, "--seccomp": 1, "--add-seccomp-fd": 1,
    "--block-fd": 1, "--userns-block-fd": 1, "--info-fd": 1, "--json-status-fd": 1,
    "--cap-add": 1, "--cap-drop": 1, "--perms": 1, "--size": 1,
    "--bind": 2, "--bind-try": 2, "--dev-bind": 2, "--dev-bind-try": 2, "--ro-bind": 2,
    "--ro-bind-try": 2, "--bind-fd": 2, "--ro-bind-fd": 2, "--file": 2, "--bind-data": 2,
    "--ro-bind-data": 2, "--symlink": 2, "--setenv": 2, "--chmod": 2,
}  # fmt: skip
FD_FLAGS: Final = frozenset(
    {"--args", "--userns", "--userns2", "--pidns", "--sync-fd", "--seccomp", "--add-seccomp-fd",
     "--block-fd", "--userns-block-fd", "--info-fd", "--json-status-fd"}
)  # fmt: skip
FD_FIRST_OF_TWO: Final = frozenset({"--bind-fd", "--ro-bind-fd", "--file", "--bind-data",
                                    "--ro-bind-data"})  # fmt: skip
# the destination is the last argument of these and must be absolute
DEST_LAST: Final = frozenset(
    {"--bind", "--bind-try", "--dev-bind", "--dev-bind-try", "--ro-bind", "--ro-bind-try",
     "--bind-fd", "--ro-bind-fd", "--file", "--bind-data", "--ro-bind-data", "--symlink",
     "--proc", "--dev", "--tmpfs", "--mqueue", "--dir", "--remount-ro", "--chdir"}
)  # fmt: skip
SOURCE_FIRST: Final = frozenset(
    {"--bind", "--bind-try", "--dev-bind", "--dev-bind-try", "--ro-bind", "--ro-bind-try"}
)
#: the options that take over a pending ``--perms`` (a ``--size`` only ``--tmpfs``)
PERMS_OPS: Final = frozenset({"--tmpfs", "--dir", "--file", "--bind-data", "--ro-bind-data"})
_CAPS: Final = re.compile(r"^(ALL|CAP_[A-Z0-9_]+)$", re.IGNORECASE)


class BwrapUsage(Exception):
    """What the real program reports as ``bwrap: <message>`` and exit 1."""


@dataclass
class Parsed:
    ops: list[tuple[str, tuple[str, ...]]] = field(default_factory=lambda: [])
    command: list[str] = field(default_factory=lambda: [])

    def flags(self) -> list[str]:
        return [name for name, _ in self.ops]

    def args_of(self, name: str) -> list[tuple[str, ...]]:
        return [args for flag, args in self.ops if flag == name]


def _int(text: str, what: str) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", text):
        raise BwrapUsage(f"Invalid {what}: {text}")
    return int(text)


def _octal(text: str, option: str) -> int:
    """``strtoul(text, 8)`` up to 07777 (stricter: digits only)."""
    if not re.fullmatch(r"[0-7]+", text) or int(text, 8) > 0o7777:
        raise BwrapUsage(f"{option} takes an octal argument <= 07777")
    return int(text, 8)


def _size(text: str) -> int:
    """``strtoull(text, 0)``: decimal, ``0x`` hex or leading-zero octal, non-zero, <= SSIZE_MAX."""
    try:
        if re.fullmatch(r"0[xX][0-9a-fA-F]+", text):
            value = int(text, 16)
        elif re.fullmatch(r"0[0-7]*", text):
            value = int(text, 8)
        elif re.fullmatch(r"[1-9][0-9]*", text):
            value = int(text)
        else:
            value = 0
    except ValueError:
        value = 0
    if value == 0:
        raise BwrapUsage("--size takes a non-zero number of bytes")
    if value > 2**63 - 1:
        raise BwrapUsage("--size (for tmpfs) is limited to 9223372036854775807")
    return value


class NoCommand(BwrapUsage):
    """The real program prints its usage on stderr and exits 1."""


def parse(argv: list[str], *, check_fds: bool = False) -> Parsed:
    """The profile in ``argv`` (without argv[0]) or ``BwrapUsage``."""
    out = Parsed()
    i = 0
    while i < len(argv):
        token = argv[i]
        i += 1
        if "\0" in token:
            raise BwrapUsage("argument contains NUL")
        if token == "--":
            break
        if not token.startswith("-"):
            i -= 1  # the command starts here
            break
        if token not in FLAGS:
            raise BwrapUsage(f"Unknown option {token}")
        n = FLAGS[token]
        if i + n > len(argv):
            raise BwrapUsage(f"{token} takes {n} argument{'s' if n != 1 else ''}")
        args = tuple(argv[i : i + n])
        i += n
        out.ops.append((token, args))
        if token in ("--help", "--version"):  # acts when parsed: nothing after it is read
            return _check(out, check_fds, stopped=True)
    out.command = argv[i:]
    return _check(out, check_fds, stopped=False)


def _check(out: Parsed, check_fds: bool, *, stopped: bool) -> Parsed:
    """The per-option checks (each option as the source meets it), then, unless a ``--help`` or
    ``--version`` ended the parse, the checks of ``main`` after all options."""
    seen: set[str] = set()
    perms_set = False  # a --perms waiting for the option that creates a file
    size_set = False  # a --size waiting for its --tmpfs
    for name, args in out.ops:
        if name in ("--help", "--version"):
            return out
        if name == "--perms":
            if perms_set:
                raise BwrapUsage("--perms given twice for the same action")
            _octal(args[0], "--perms")
            perms_set = True
        elif name == "--size":
            if size_set:
                raise BwrapUsage("--size given twice for the same action")
            _size(args[0])
            size_set = True
        elif name == "--chmod":
            _octal(args[0], "--chmod")
        elif name in PERMS_OPS:
            perms_set = False
            if name == "--tmpfs":
                size_set = False
        seen.add(name)
        if name in ("--cap-add", "--cap-drop") and not _CAPS.match(args[0]):
            raise BwrapUsage(f"unknown cap: {args[0]}")
        if name in FD_FLAGS:
            _check_fd(args[0], check_fds)
        if name in FD_FIRST_OF_TWO:
            _check_fd(args[0], check_fds)
        if name in DEST_LAST and not args[-1].startswith("/"):
            raise BwrapUsage(f"{name}: destination must be an absolute path: {args[-1]}")
        if name in SOURCE_FIRST and not args[0].startswith("/"):
            raise BwrapUsage(f"{name}: source must be an absolute path: {args[0]}")
        if name == "--setenv" and ("=" in args[0] or not args[0]):
            raise BwrapUsage("--setenv: invalid variable name")
        if name not in ("--perms", "--size"):  # the end of the loop body in the source
            if perms_set:
                raise BwrapUsage("--perms must be followed by an option that creates a file")
            if size_set:
                raise BwrapUsage("--size must be followed by --tmpfs")
    if stopped:
        return out
    if "--disable-userns" in seen and "--unshare-user" not in seen:
        raise BwrapUsage("--disable-userns requires --unshare-user")
    if "--hostname" in seen and "--unshare-uts" not in seen:
        raise BwrapUsage("Specifying --hostname requires --unshare-uts")
    if not out.command:
        raise NoCommand("usage")
    return out


def _check_fd(text: str, check: bool) -> None:
    fd = _int(text, "file descriptor")
    if check:
        try:
            os.fstat(fd)
        except OSError:
            raise BwrapUsage(f"Bad file descriptor {fd}") from None


HELP_TEXT: Final = Path(__file__).with_name("bwrap-help.txt")


def _help_text(hidden: set[str]) -> str:
    """The golden usage text of upstream, minus the lines of ``hidden`` flags."""
    lines = HELP_TEXT.read_text(encoding="utf-8").splitlines(keepends=True)
    return "".join(line for line in lines if not any(line.startswith(f"    {h} ") for h in hidden))


def _status(fd: int, doc: dict[str, int]) -> None:
    """One line as the real program writes it (verified against 0.13.1, issue #36): braces with
    inner spaces, ``child-pid`` followed by the namespace ids, ``exit-code`` alone."""
    if "child-pid" in doc:
        doc = {**doc, "mnt-namespace": 4026531841, "pid-namespace": 4026531842}
    body = ", ".join(f"{json.dumps(k)}: {v}" for k, v in doc.items())
    try:
        os.write(fd, f"{{ {body} }}\n".encode())
    except OSError:
        pass


def _die_by_signal(call: Call, ignored: bool) -> Callable[[int], Out | None]:
    """The handler of the fake: log the end, then die by the signal itself (default action)."""

    def handler(signum: int) -> Out | None:
        if ignored and signum == signal.SIGTERM:
            return None
        call.done = True
        call._log(  # pyright: ignore[reportPrivateUsage]
            {"ev": "end", "id": call.id, "exit": 128 + signum, "stdout": "", "stderr": "",
             "stdin": call.stdin_text, "schema": None, "signal": signum}
        )  # fmt: skip
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
        signal.pause()
        return None

    return handler


def _execute(parsed: Parsed, status_fd: int | None, config: dict[str, object]) -> int:
    """The ``execute`` scenario: really run the command (the host's, nothing is mounted), in
    the ``--chdir`` directory, as a child that dies with this process (``--die-with-parent``);
    ``bwrap`` exits with the command's code, or 128 plus its signal. ``ignore_term`` keeps this
    outer process alive on SIGTERM (only SIGKILL ends it). No pid namespace is modeled: a
    descendant that left the child's group outlives it (the real program ends it)."""
    import ctypes

    chdir = [args[0] for flag, args in parsed.ops if flag == "--chdir"]
    pid = os.fork()
    if pid == 0:
        try:
            ctypes.CDLL(None).prctl(1, int(signal.SIGKILL), 0, 0, 0)
            if chdir:
                os.chdir(chdir[-1])
            os.execvp(parsed.command[0], parsed.command)
        finally:
            os._exit(127)
    if config.get("ignore_term"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if status_fd is not None:
        _status(status_fd, {"child-pid": pid})
    _, st = os.waitpid(pid, 0)
    code = 128 + os.WTERMSIG(st) if os.WIFSIGNALED(st) else os.WEXITSTATUS(st)
    if status_fd is not None:
        _status(status_fd, {"exit-code": code})
    return code


def main(argv: list[str]) -> None:
    call = Call(TOOL, argv)
    config = scenario(TOOL)
    call.on_signal = _die_by_signal(call, bool(config.get("ignore_term")))
    if config.get("ignore_term"):
        call.ignored.add(signal.SIGTERM)
    call.arm()
    try:
        try:
            parsed = parse(argv, check_fds=True)
        except NoCommand:
            call.finish(Out(exit=1, stderr=_help_text(set())))
        except BwrapUsage as exc:
            call.finish(Out(exit=1, stderr=f"bwrap: {exc}"))
        flags = parsed.flags()
        if "--help" in flags:
            hidden = set(config.get("hide_flags", []))
            call.finish(Out(text=_help_text(hidden)))
        if "--version" in flags:
            call.finish(Out(text=f"bubblewrap {config.get('version', '0.10.0')}\n"))
        if config.get("usable", True) is False:
            call.finish(
                Out(
                    exit=1,
                    stderr="bwrap: No permissions to create new namespace, likely because the "
                    "kernel does not allow non-privileged user namespaces.",
                )
            )
        if parsed.command == ["true"]:
            call.finish(Out(exit=0))
        status = [int(args[0]) for flag, args in parsed.ops if flag == "--json-status-fd"]
        fd = status[-1] if status else None
        if config.get("execute"):
            call.finish(Out(exit=_execute(parsed, fd, config)))
        if fd is not None:  # the real program reports its child before the command runs
            _status(fd, {"child-pid": os.getpid()})
        code = int(config.get("exit", 0))
        message = config.get("fail_after_pid")
        if message is not None:
            code = 1
        elif fd is not None:  # the command was launched: upstream reports its exit just then
            _status(fd, {"exit-code": code})
        call.finish(Out(exit=code, stderr=f"bwrap: {message}" if message is not None else ""))
    except SystemExit:
        raise
    except BaseException as exc:  # a bug in the fake must be loud
        call.finish(Out(exit=EXIT_FAKE_BUG, stderr=f"fake bwrap: bug: {type(exc).__name__}: {exc}"))

"""Fake ``bwrap`` (bubblewrap): a strict argv grammar and a recorded call, nothing is sandboxed.

UNVERIFIED AGAINST THE REAL BINARY. The option table below is bubblewrap 0.9.0's, written from its
documentation (bwrap(1)) and the spike's findings, not checked against a real ``bwrap`` (none is
installed where this was written). Issue #36's process suite and #42's matrix must run the same
argv under the real program; until then this fake only proves that the profile is well formed by
the grammar as recalled: an unknown flag, a missing or surplus argument, a relative destination, a
``--disable-userns`` without ``--unshare-user``, a ``--size`` that is not followed by ``--tmpfs``
or a missing command all exit 1 the way the real program does (``bwrap: ...`` on stderr).

``--version`` prints ``bubblewrap <version>``; ``--help`` lists the flags. A run never executes the
command: it exits 0 for ``true`` and with the scenario's ``exit`` (default 0) otherwise. The
scenario (``scenario["bwrap"]``, set with ``FakeBin.install_bwrap``) knows:

* ``version``: the version text (default ``0.9.0``),
* ``usable``: ``false`` makes every run fail like a kernel without unprivileged user namespaces,
* ``hide_flags``: flags left out of ``--help`` (an older bubblewrap),
* ``exit``: the exit code of a command that is not ``true``.

``check_fds`` (the default for a run) makes ``--*-fd`` flags fail with EBADF when the descriptor
is not open in the fake, as the real program does.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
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
MOUNT_OPS: Final = frozenset(
    {"--bind", "--bind-try", "--dev-bind", "--dev-bind-try", "--ro-bind", "--ro-bind-try",
     "--bind-fd", "--ro-bind-fd", "--file", "--bind-data", "--ro-bind-data", "--symlink",
     "--proc", "--dev", "--tmpfs", "--mqueue", "--dir"}
)  # fmt: skip
_CAPS: Final = re.compile(r"^(ALL|CAP_[A-Z_]+)$")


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
    out.command = argv[i:]
    seen: set[str] = set()
    pending: str | None = None  # a --size / --perms waiting for the mount it applies to
    for name, args in out.ops:
        if pending is not None:
            if pending == "--size" and name != "--tmpfs":
                raise BwrapUsage("--size must be followed by --tmpfs")
            if pending == "--perms" and name not in MOUNT_OPS:
                raise BwrapUsage("--perms must be followed by a mount operation")
            pending = None
        if name in ("--size", "--perms"):
            _int(args[0], "size" if name == "--size" else "permissions")
            pending = name
        if name == "--disable-userns" and "--unshare-user" not in seen:
            raise BwrapUsage("--disable-userns requires --unshare-user")
        if name == "--assert-userns-disabled" and "--disable-userns" not in seen:
            raise BwrapUsage("--assert-userns-disabled requires --disable-userns")
        seen.add(name)
        if name in ("--cap-add", "--cap-drop") and not _CAPS.match(args[0]):
            raise BwrapUsage(f"unknown capability {args[0]}")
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
        if name == "--hostname" and "--unshare-uts" not in seen:
            raise BwrapUsage("--hostname requires --unshare-uts")
    if pending is not None:
        raise BwrapUsage(f"{pending} is not followed by the mount it applies to")
    if not out.command and not (
        {"--help", "--version"} & set(out.flags())
    ):  # the real program: "No command specified"
        raise BwrapUsage("No command specified")
    return out


def _check_fd(text: str, check: bool) -> None:
    fd = _int(text, "file descriptor")
    if check:
        try:
            os.fstat(fd)
        except OSError:
            raise BwrapUsage(f"Bad file descriptor {fd}") from None


def _help_text(hidden: set[str]) -> str:
    lines = ["Usage: bwrap [OPTION...] [--] COMMAND [ARGS...]", ""]
    lines += [f"  {name}" for name in sorted(FLAGS) if name not in hidden]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> None:
    call = Call(TOOL, argv)
    call.arm()
    config = scenario(TOOL)
    try:
        try:
            parsed = parse(argv, check_fds=True)
        except BwrapUsage as exc:
            call.finish(Out(exit=1, stderr=f"bwrap: {exc}"))
        flags = parsed.flags()
        if "--help" in flags:
            hidden = set(config.get("hide_flags", []))
            call.finish(Out(text=_help_text(hidden)))
        if "--version" in flags:
            call.finish(Out(text=f"bubblewrap {config.get('version', '0.9.0')}\n"))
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
        call.finish(Out(exit=int(config.get("exit", 0))))
    except SystemExit:
        raise
    except BaseException as exc:  # a bug in the fake must be loud
        call.finish(Out(exit=EXIT_FAKE_BUG, stderr=f"fake bwrap: bug: {type(exc).__name__}: {exc}"))

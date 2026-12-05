"""The macOS code-run sandbox (issue #48, D-52): a Seatbelt profile run by ``sandbox-exec``.

Everything here is a pure function of its arguments (the probe aside, which goes through the
gateway), so the profile can be tested on any host; whether the kernel enforces it was observed
only on GitHub-hosted macOS runners (docs/live-tests.md, "macOS Seatbelt attack table").

The profile is ``(deny default)`` followed by explicit allows:

* No network operation is allowed at all (no ``network*``, so no TCP, no UDP, no local-socket
  connect), no ``mach-lookup`` beyond the few services a libc ``getpwuid`` and logging need, no
  ``process-info*`` about other processes, no ``iokit-open``, no ``task_for_pid``-like operation,
  no ``user-preference-*`` and no ``file-read*`` outside the paths below, which makes the user's
  home, keychains and ``~/Library`` unreadable without naming them.
* Read, map and execute: fixed system directories (``SYSTEM_READ``), the toolchain directory
  ``xcode-select`` points at, every ``ro_binds`` entry and the throwaway. Write: the throwaway only
  (and the ``/dev`` null devices). Metadata (``stat``) only of the parents of those paths, so path
  resolution works and nothing else is listed or read.
* ``signal`` only to processes in the same sandbox; ``sysctl-read`` except the process table.

User-controlled text never becomes profile text: the throwaway, every ``ro_binds`` entry and every
parent directory reach the profile as ``-D KEY=value`` parameters read with ``(param "KEY")``;
the profile text only holds fixed strings and parameter names, and the paths are also refused
when they hold a control character, a double quote or a backslash (the same style of check as the
``bwrap`` path checks).
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable, Sequence
from typing import Final

from . import gateway
from .config_semantic import has_control_char

SANDBOX_EXEC: Final = "/usr/bin/sandbox-exec"
#: ``PATH`` of the command: the system directories only (a user's tool directory is reached with
#: ``ro_binds`` and an ``env_allow`` ``PATH``).
SANDBOX_PATH: Final = "/usr/bin:/bin:/usr/sbin:/sbin"
MAX_PARENTS: Final = 512
_PROBE_TIMEOUT: Final = 20.0
#: Where the xcode-select selection is recorded (a link to the active developer directory).
XCODE_SELECT_LINK: Final = "/var/db/xcode_select_link"

#: Read, ``file-map-executable`` and ``process-exec`` for the whole tree. ``/System`` holds the
#: frameworks and the dyld shared cache, ``/Library/Developer/CommandLineTools`` the compiler and
#: tools behind the ``/usr/bin`` shims. Never ``/Users``, ``/Library`` as a whole, ``/opt``,
#: ``/usr/local`` or ``/Applications`` (a toolchain there is added with ``ro_binds``).
SYSTEM_READ: Final = (
    "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/libexec", "/usr/share", "/bin", "/sbin", "/System",
    "/Library/Apple", "/Library/Developer/CommandLineTools", "/private/var/db/dyld",
    "/private/var/db/timezone", "/private/etc/ssl",
)  # fmt: skip
#: Read only (no execute, no mapping): single files that name the system.
SYSTEM_FILES: Final = (
    "/", "/private/var/select/sh", "/private/var/select/developer_dir", "/private/etc/passwd",
    "/private/etc/group", "/private/etc/localtime", "/private/etc/gitconfig", "/private/etc/shells",
    "/private/etc/paths", XCODE_SELECT_LINK, "/Library/Preferences/com.apple.dt.Xcode.plist",
    "/Library/Preferences/.GlobalPreferences.plist",
)  # fmt: skip
#: ``stat`` only: the parts of the system paths above and the links that lead to them.
SYSTEM_METADATA: Final = (
    "/", "/usr", "/var", "/etc", "/tmp", "/private", "/private/etc", "/private/var",
    "/private/var/db", "/private/var/select", "/var/db", "/Library", "/Library/Developer", "/dev",
    "/Applications", "/Volumes", "/System/Volumes", "/System/Volumes/Data",
)  # fmt: skip
#: Services every libc program may look up (user database, logging, notifications).
MACH_SERVICES: Final = (
    "com.apple.system.opendirectoryd.libinfo",
    "com.apple.system.opendirectoryd.membership",
    "com.apple.bsd.dirhelper",
    "com.apple.logd",
    "com.apple.system.notification_center",
)
#: ``sysctl-read`` is allowed, then these are denied: the process table (command lines and
#: environments of the user's other processes). The host name stays readable: ``os.uname()``,
#: so ``platform.system()``, fails without it.
#: ``kern.procargs`` (``KERN_PROCARGS2``, the arguments and environment of a process) is named
#: besides ``kern.proc`` because a hosted-runner run showed the broader prefix did not stop it.
SYSCTL_DENY_PREFIXES: Final = ("kern.proc", "kern.procargs", "kern.nisdomainname")
#: Last rule of the profile (a later rule wins): no process-info operation (``proc_listpids``,
#: ``proc_pidpath``, ``proc_pidinfo``, rusage, ...) about another process. Nothing allows
#: ``process-info*`` for the process itself: ``(deny default)`` already covers it, and no workload
#: needed it (add ``(allow process-info* (target self))`` only on evidence).
PROCESS_INFO_DENY: Final = "(deny process-info* (target others))"
PROCESS_INFO_COMMENT: Final = ";; last: no process-info about other processes (later rules win)"
#: Python's ``multiprocessing`` names its semaphores ``/mp-...``; named semaphores are global, so
#: only that prefix is allowed.
SEM_PREFIX: Final = "/mp-"
DEV_NULLS: Final = ("/dev/null", "/dev/dtracehelper")
DEV_RANDOM: Final = ("/dev/random", "/dev/urandom", "/dev/zero")

_REFUSED_CHARS: Final = frozenset('"\\')


class SeatbeltRefused(ValueError):
    """A path or command the profile cannot be built for (the message is a fixed phrase)."""


def check_path(path: object) -> str:
    """A path that may reach a ``-D`` parameter: absolute, normalized, no control character, no
    double quote and no backslash, not ``/``. Returns it, or raises ``SeatbeltRefused``."""
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path == "/"
        or has_control_char(path)
        or any(c in _REFUSED_CHARS for c in path)
        or os.path.normpath(path) != path
        or path.startswith("//")
    ):
        raise SeatbeltRefused("unusable path")
    return path


#: Top-level locations a throwaway is never in (system files, other users' homes, the shared
#: temp areas and the volumes).
_FORBIDDEN_WORKDIRS: Final = (
    "/System", "/usr", "/bin", "/sbin", "/etc", "/private/etc", "/dev", "/Library", "/Applications",
    "/cores", "/opt", "/Network", "/private/var/db", "/private/var/root", "/var/root", "/var/db",
)  # fmt: skip
#: Directories that are never a throwaway themselves (a child is fine): a throwaway that is a
#: user's home or a directory that holds homes would make every file of it writable.
_FORBIDDEN_EXACT_WORKDIRS: Final = (
    "/Users", "/Volumes", "/private", "/private/var", "/private/tmp", "/var", "/tmp", "/home",
    "/Users/Shared",
)  # fmt: skip


def check_workdir(path: object) -> str:
    """The throwaway path: ``check_path`` plus the reserved places. A user's home directory itself
    (``/Users/<name>``) is refused, a directory below it is fine."""
    work = check_path(path)
    for forbidden in _FORBIDDEN_WORKDIRS:
        if work == forbidden or work.startswith(forbidden + "/"):
            raise SeatbeltRefused("throwaway path in a reserved location")
    parts = work.split("/")
    if work in _FORBIDDEN_EXACT_WORKDIRS or (parts[1] == "Users" and len(parts) <= 3):
        raise SeatbeltRefused("throwaway path in a reserved location")
    return work


def parents(paths: Sequence[str]) -> list[str]:
    """Every proper ancestor of ``paths`` below ``/`` (``stat`` of them is allowed so that path
    resolution works), sorted, without duplicates."""
    out: set[str] = set()
    for path in paths:
        parent = os.path.dirname(path)
        while parent not in ("/", ""):
            out.add(parent)
            parent = os.path.dirname(parent)
    return sorted(out)


def toolchain_dir(readlink: Callable[[str], str] = os.readlink) -> str | None:
    """The developer directory ``xcode-select`` points at when it is outside ``SYSTEM_READ`` and
    under ``/Applications`` or ``/Library/Developer`` (the ``/usr/bin`` shims of ``git``, ``make``
    and ``cc`` run the tool found there), else None. Never a path that fails ``check_path``."""
    try:
        target = readlink(XCODE_SELECT_LINK)
    except (OSError, ValueError):
        return None
    try:
        check_path(target)
    except SeatbeltRefused:
        return None
    if not (target.startswith("/Applications/") or target.startswith("/Library/Developer/")):
        return None
    if target == "/Library/Developer/CommandLineTools" or target.startswith(
        "/Library/Developer/CommandLineTools/"
    ):
        return None  # already in SYSTEM_READ
    parts = target.split("/")
    for i, part in enumerate(parts):
        if part.endswith(".app") and i >= 2:
            # the tools load frameworks from elsewhere in the bundle (Contents/SharedFrameworks)
            return "/".join(parts[: i + 1])
    return target


# -- the profile --------------------------------------------------------------------------------


def _literals(paths: Sequence[str]) -> str:
    return " ".join(f'(literal "{p}")' for p in paths)


def _subpaths(paths: Sequence[str]) -> str:
    return " ".join(f'(subpath "{p}")' for p in paths)


def _param_subpaths(prefix: str, count: int) -> str:
    return " ".join(f'(subpath (param "{prefix}{i}"))' for i in range(count))


def _param_literals(prefix: str, count: int) -> str:
    return " ".join(f'(literal (param "{prefix}{i}"))' for i in range(count))


def build_profile(ro_count: int = 0, parent_count: int = 0, toolchain: bool = False) -> str:
    """The SBPL text for ``ro_count`` read-only trees, ``parent_count`` parent directories and an
    optional toolchain directory. The text holds fixed strings and parameter names only: the
    values (``WORKDIR``, ``RO0``..., ``PARENT0``..., ``TOOLCHAIN``) travel as ``-D`` arguments."""
    if not 0 <= ro_count <= 64 or not 0 <= parent_count <= MAX_PARENTS:
        raise SeatbeltRefused("too many paths")
    trees = [_subpaths(SYSTEM_READ), '(subpath (param "WORKDIR"))']
    if ro_count:
        trees.append(_param_subpaths("RO", ro_count))
    if toolchain:
        trees.append('(subpath (param "TOOLCHAIN"))')
    tree_list = "\n    ".join(trees)
    metadata = _literals(SYSTEM_METADATA)
    if parent_count:
        metadata += " " + _param_literals("PARENT", parent_count)
    sysctl = " ".join(f'(sysctl-name-prefix "{p}")' for p in SYSCTL_DENY_PREFIXES)
    lines = [
        "(version 1)",
        "(deny default)",
        ";; processes: fork and exec inside the trees, signal only the sandbox's own processes",
        "(allow process-fork)",
        f"(allow process-exec*\n    {tree_list})",
        "(allow signal (target same-sandbox))",
        ";; files: read, map and execute the trees; write the throwaway; stat the parents",
        f"(allow file-read*\n    {tree_list}\n    {_literals(SYSTEM_FILES)}\n"
        f"    {_literals(DEV_RANDOM)} {_literals(DEV_NULLS)})",
        f"(allow file-map-executable\n    {tree_list})",
        f"(allow file-read-metadata\n    {metadata})",
        '(allow file-write* (subpath (param "WORKDIR")))',
        f"(allow file-write-data {_literals(DEV_NULLS)})",
        ";; the kernel: sysctl reads except the process table; no network, no iokit, no ptrace",
        '(allow ipc-posix-shm-read-data (ipc-posix-name "apple.shm.notification_center"))',
        f'(allow ipc-posix-sem* (ipc-posix-name-prefix "{SEM_PREFIX}"))',
        "(allow sysctl-read)",
        f"(deny sysctl-read {sysctl})",
        "(allow mach-lookup " + " ".join(f'(global-name "{s}")' for s in MACH_SERVICES) + ")",
        PROCESS_INFO_COMMENT,
        PROCESS_INFO_DENY,
        "",
    ]
    return "\n".join(lines)


def build_params(
    workdir: str, ro_paths: Sequence[str] = (), toolchain: str | None = None
) -> list[tuple[str, str]]:
    """The ``-D`` parameters for a profile built with ``build_profile(len(ro_paths),
    len(parents), toolchain is not None)``, where ``parents`` is ``parent_dirs`` of the same
    arguments. Every value passes ``check_path`` (``workdir``: ``check_workdir``)."""
    params = [("WORKDIR", check_workdir(workdir))]
    for i, path in enumerate(ro_paths):
        params.append((f"RO{i}", check_path(path)))
    if toolchain is not None:
        params.append(("TOOLCHAIN", check_path(toolchain)))
    for i, path in enumerate(parent_dirs(workdir, ro_paths, toolchain)):
        params.append((f"PARENT{i}", check_path(path)))
    return params


def parent_dirs(
    workdir: str, ro_paths: Sequence[str] = (), toolchain: str | None = None
) -> list[str]:
    """The parents of the throwaway, the ``ro_binds`` trees and the toolchain directory."""
    return parents([workdir, *ro_paths, *([toolchain] if toolchain else [])])


def build_argv(
    sandbox_exec: str,
    workdir: str,
    command: Sequence[str],
    ro_paths: Sequence[str] = (),
    toolchain: str | None = None,
) -> list[str]:
    """The complete ``sandbox-exec`` argv (pure): ``-D`` parameters, ``-p`` profile text, then the
    command. The command is the only user-supplied argv text; its first word is refused when it
    starts with ``-`` (it would be read as a ``sandbox-exec`` option)."""
    if not os.path.isabs(sandbox_exec):
        raise SeatbeltRefused("sandbox-exec must be an absolute path")
    if (
        not isinstance(command, (list, tuple))
        or not command
        or not all(isinstance(c, str) and "\0" not in c for c in command)  # pyright: ignore[reportUnnecessaryIsInstance]
        or not command[0]
        or command[0].startswith("-")
    ):
        raise SeatbeltRefused("the command must be a non-empty argv list")
    params = build_params(workdir, ro_paths, toolchain)
    parent_count = len(parent_dirs(workdir, ro_paths, toolchain))
    profile = build_profile(len(ro_paths), parent_count, toolchain is not None)
    argv = [sandbox_exec]
    for key, value in params:
        argv += ["-D", f"{key}={value}"]
    return [*argv, "-p", profile, *command]


# -- the probe ----------------------------------------------------------------------------------


def probe_state(
    exists: Callable[[str], bool] = os.path.exists,
    machine_ok: bool = True,
) -> tuple[str, str | None]:
    """``("ok" | "unavailable" | "unsupported", path)`` of the pieces that need no process: no
    ``sandbox-exec`` at its fixed path is ``unsupported`` (a macOS without it, as a host that has
    no sandbox at all)."""
    if not exists(SANDBOX_EXEC):
        return "unsupported", None
    return "ok", SANDBOX_EXEC if machine_ok else None


def probe(
    run: Callable[..., gateway.CompletedRun] | None = None,
    exists: Callable[[str], bool] = os.path.exists,
) -> tuple[str, str | None]:
    """Whether the profile can run here: ``/usr/bin/sandbox-exec`` exists; a trial of the system
    profile around ``/usr/bin/true`` exits 0 (``sandbox_apply`` is refused inside another sandbox
    and under some policies); and a second trial, which reads a file the profile does not allow
    (a private temporary file this call made), fails: a ``sandbox-exec`` that does not enforce
    the profile is ``unavailable``. All calls go through the gateway with a clean environment.
    Returns ``(state, path)``."""
    call = gateway.run if run is None else run
    state, path = probe_state(exists)
    if path is None:
        return state, None
    clean = {"PATH": SANDBOX_PATH, "LANG": "C"}
    scratch = tempfile.mkdtemp(prefix="review-run-seatbelt-probe-")
    try:
        real = os.path.realpath(scratch)
        canary = os.path.join(real, "canary")
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write("canary\n")
        work = "/private/var/empty"
        argv = build_argv(path, work, ["/usr/bin/true"])
        try:
            trial = call(argv, timeout=_PROBE_TIMEOUT, env=clean)
            if trial.returncode != 0:
                return "unavailable", path
            denied = call(
                [*argv[: argv.index("/usr/bin/true")], "/bin/cat", canary],
                timeout=_PROBE_TIMEOUT,
                env=clean,
            )
        except (gateway.GatewayError, ValueError, OSError):
            return "unavailable", path
        if denied.returncode == 0 or "canary" in denied.stdout:
            return "unavailable", path
        return "ok", path
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

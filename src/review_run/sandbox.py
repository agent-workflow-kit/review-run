"""The code-run sandbox (interface.md, Code run steps 2 and 3; issue #33): the availability probe,
the ``required`` / ``preferred`` / ``off`` decision, the ``ro_binds`` opened by descriptor, the
from-scratch environment and the bubblewrap argument list.

Containment of attacker code, so everything here is default-deny:

* ``build_argv`` is a pure function. Nothing of the host is visible except the fixed read-only
  system list, the user's ``ro_binds`` and the throwaway (the only writable path besides two
  64 MiB tmpfs). No network, new pid/ipc/uts/user namespaces, no nested user namespaces, no
  capabilities, a new session, ``--die-with-parent``. The configured command is the only
  user-supplied argv text, after ``--``; no review output ever reaches argv or the environment.
* ``build_env`` starts empty. Only ``PATH``, ``LANG``, ``TERM``, ``HOME`` and the two empty
  config directories are fixed; ``env_allow`` names are copied from review-run's environment when
  they pass the same checks as at config load, never ``GIT_*`` and never a fixed name (except
  ``PATH`` and ``LANG``).
* ``open_ro_binds`` opens each entry once with ``O_PATH|O_DIRECTORY|O_NOFOLLOW``, validates the
  path of the opened object (``/proc/self/fd/<n>``) and returns the descriptors; the argv binds
  the descriptor (``--ro-bind-fd``), so a swap after the check cannot redirect the bind.
* Every process is started through ``gateway`` (the probe here, the runner in #34).

TODO(#34): the runner must pass ``SandboxPlan.pass_fds`` to the child at the same numbers
(``gateway`` has no ``pass_fds`` yet), set the ``RLIMIT_*`` values from inside the sandbox, and run
``SandboxPlan.argv`` with ``SandboxPlan.env`` as the child's complete environment.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Final

from . import gateway
from .config_semantic import env_name_refusal, has_control_char, ro_bind_refusal

SANDBOX_PATH: Final = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SANDBOX_HOME: Final = "/home/sandbox"
GH_CONFIG_DIR: Final = SANDBOX_HOME + "/.gh-empty"
GLAB_CONFIG_DIR: Final = SANDBOX_HOME + "/.glab-empty"
TMPFS_BYTES: Final = 64 * 1024 * 1024
WSL_DIR: Final = "/usr/lib/wsl"
MAX_RO_BINDS: Final = 64
MAX_ENV_VALUE: Final = 4096

#: Read-only host paths, in this order (``--ro-bind-try``: a missing one is skipped). Never all of
#: ``/usr``; no home, no ``/etc`` beyond these entries, no ``/run``, ``/var``, ``/mnt``, ``/sys``.
SYSTEM_BINDS: Final = (
    "/usr/bin", "/usr/lib", "/usr/lib64", "/usr/libexec", "/usr/share", "/usr/include",
    "/usr/local", "/bin", "/sbin", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/ssl",
    "/etc/ca-certificates", "/etc/alternatives", "/etc/passwd", "/etc/group",
)  # fmt: skip

#: Where a throwaway can never be bound (it would shadow or sit inside system or pseudo mounts).
_FORBIDDEN_WORKDIRS: Final = (
    "/proc", "/sys", "/dev", "/run", "/var/run", "/usr", "/bin", "/sbin", "/lib", "/lib64",
    "/etc", "/boot", SANDBOX_HOME,
)  # fmt: skip

#: Flags the profile uses that the probe checks ``--help`` for (the trial run covers the others).
REQUIRED_HELP_FLAGS: Final = ("--ro-bind-fd", "--disable-userns", "--size", "--cap-drop")

_VERSION_RE: Final = re.compile(r"bubblewrap ([0-9]+\.[0-9]+\.[0-9]+)\s*\Z")
_PROBE_TIMEOUT: Final = 20.0
_NAME_RE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)
_FIXED_ENV: Final = ("HOME", "TERM", "GH_CONFIG_DIR", "GLAB_CONFIG_DIR")


class SandboxSkip(Exception):
    """The step is skipped with this closed reason (never any text from the host)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class RoBindRefused(Exception):
    """An ``ro_binds`` entry failed its run-time checks; the message is a fixed phrase."""


# -- the probe ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Probe:
    """``state`` is the dry-run enum: ``ok``, ``unavailable`` or ``unsupported`` (not Linux)."""

    state: str
    path: str | None = None  # the absolute path of bwrap, when found
    version: str | None = None


def _system_flags(wsl_dir: bool) -> list[str]:
    """The profile before ``ro_binds`` and the throwaway: namespaces, system binds, tmpfs."""
    flags = [
        "--unshare-user", "--disable-userns", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
        "--unshare-net", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
        "--proc", "/proc", "--dev", "/dev",
    ]  # fmt: skip
    for path in SYSTEM_BINDS:
        flags += ["--ro-bind-try", path, path]
    if wsl_dir:  # WSL's driver store sits under /usr/lib; bwrap cannot create the mount point
        flags += ["--tmpfs", WSL_DIR]
    flags += ["--size", str(TMPFS_BYTES), "--tmpfs", SANDBOX_HOME]
    flags += ["--size", str(TMPFS_BYTES), "--tmpfs", "/tmp"]
    flags += ["--dir", GH_CONFIG_DIR, "--dir", GLAB_CONFIG_DIR]
    return flags


def _which(name: str, search: str) -> str | None:
    return shutil.which(name, path=search)


def probe(
    platform: str | None = None, host_env: Mapping[str, str] | None = None
) -> Probe:
    """Whether the profile can run here: ``bwrap`` on ``PATH`` (of ``host_env``, default ours),
    a parsable version, the flags the profile needs in ``--help``, and a trial run of the system
    part of the profile around ``true`` (user namespaces usable, ``--disable-userns`` accepted,
    not blocked by policy). Calls go through the gateway; any failure is ``unavailable``. Reusable
    by the dry run (TODO(#41))."""
    if not (sys.platform if platform is None else platform).startswith("linux"):
        return Probe("unsupported")
    env = os.environ if host_env is None else host_env
    path = _which("bwrap", env.get("PATH", ""))
    if path is None or not os.path.isabs(path):
        return Probe("unavailable")
    clean = {"PATH": SANDBOX_PATH, "LANG": "C"}
    try:
        version = gateway.run([path, "--version"], timeout=_PROBE_TIMEOUT, env=clean)
        match = _VERSION_RE.match(version.stdout) if version.returncode == 0 else None
        if match is None:
            return Probe("unavailable", path)
        helped = gateway.run([path, "--help"], timeout=_PROBE_TIMEOUT, env=clean)
        text = helped.stdout + helped.stderr
        if helped.returncode != 0 or not all(f in text for f in REQUIRED_HELP_FLAGS):
            return Probe("unavailable", path, match.group(1))
        argv = [path, *_system_flags(os.path.isdir(WSL_DIR)), "--", "true"]
        trial = gateway.run(argv, timeout=_PROBE_TIMEOUT, env=clean)
    except (gateway.GatewayError, ValueError):
        return Probe("unavailable", path)
    if trial.returncode != 0:
        return Probe("unavailable", path, match.group(1))
    return Probe("ok", path, match.group(1))


# -- the decision -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """``sandboxed``: the command runs under bwrap. ``lowered``: ``preferred`` fell back to an
    unsandboxed run (the run warning ``sandbox_lowered``). ``mode`` is the configured value."""

    mode: str
    sandboxed: bool
    lowered: bool = False
    bwrap: str | None = None

    @property
    def audit_sandbox(self) -> str:
        """The audit ``code_run`` input: ``required`` (ran sandboxed), ``preferred_fallback``
        or ``off``."""
        if self.mode == "off":
            return "off"
        return "required" if self.sandboxed else "preferred_fallback"


def would_skip(mode: str, found: Probe) -> str | None:
    """The sandbox-derived skip reason for ``mode`` and a probe result (step 2), or None."""
    if mode == "off" or found.state == "ok":
        return None
    if mode == "preferred":
        return None  # runs unsandboxed with a warning
    return "sandbox_unsupported" if found.state == "unsupported" else "sandbox_unavailable"


def decide(mode: str, probe_fn: Callable[[], Probe] = probe) -> Decision:
    """Step 2. ``off`` never probes. ``required`` without a usable sandbox raises ``SandboxSkip``;
    ``preferred`` lowers. An unknown mode is refused as unavailable (never an unsandboxed run)."""
    if mode == "off":
        return Decision("off", sandboxed=False)
    if mode not in ("required", "preferred"):
        raise SandboxSkip("sandbox_unavailable")
    found = probe_fn()
    if found.state == "ok" and found.path is not None:
        return Decision(mode, sandboxed=True, bwrap=found.path)
    if mode == "preferred":
        return Decision(mode, sandboxed=False, lowered=True)
    raise SandboxSkip(would_skip(mode, found) or "sandbox_unavailable")


# -- paths and environment ----------------------------------------------------------------------


def check_workdir(path: str) -> None:
    """Lexical checks of the throwaway path (raises ``ValueError``): absolute, normalized, no
    control character, not ``/``, not in or over a system, pseudo or sandbox-owned location."""
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or path == "/"
        or has_control_char(path)
        or os.path.normpath(path) != path
        or path.startswith("//")
    ):
        raise ValueError("unusable throwaway path")
    for forbidden in _FORBIDDEN_WORKDIRS:
        if path == forbidden or path.startswith(forbidden + "/"):
            raise ValueError("throwaway path in a reserved location")


def build_env(
    host_env: Mapping[str, str], env_allow: Sequence[str] = ()
) -> dict[str, str]:
    """The command's complete environment, built from scratch."""
    env = {
        "PATH": SANDBOX_PATH,
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "HOME": SANDBOX_HOME,
        "GH_CONFIG_DIR": GH_CONFIG_DIR,
        "GLAB_CONFIG_DIR": GLAB_CONFIG_DIR,
    }
    for name in env_allow:
        if (
            not isinstance(name, str)
            or _NAME_RE.fullmatch(name) is None
            or env_name_refusal(name) is not None
            or name in _FIXED_ENV
            or name.upper().startswith("GIT_")
        ):
            continue
        value = host_env.get(name)
        if value is None or len(value) > MAX_ENV_VALUE or "\0" in value:
            continue
        env[name] = value
    return env


# -- ro_binds -----------------------------------------------------------------------------------


@dataclass
class OpenedBinds:
    """Descriptors of validated ``ro_binds``: ``(fd, destination)`` pairs. Close when done."""

    binds: list[tuple[int, str]] = field(default_factory=lambda: [])

    def close(self) -> None:
        for fd, _ in self.binds:
            try:
                os.close(fd)
            except OSError:
                pass
        self.binds = []


def open_ro_binds(
    entries: Sequence[str], host_env: Mapping[str, str] | None = None
) -> OpenedBinds:
    """Open and validate every entry or raise ``RoBindRefused`` (everything opened is closed).

    The final component is never followed (``O_NOFOLLOW``); the object that was opened is checked
    through ``/proc/self/fd/<n>`` (so a link in an earlier component is resolved by the kernel and
    judged by where it led), and a directory that is already deleted is refused."""
    if len(entries) > MAX_RO_BINDS:
        raise RoBindRefused("too many ro_binds")
    opened = OpenedBinds()
    try:
        for entry in entries:
            if not isinstance(entry, str) or not entry.startswith("/") or has_control_char(entry):
                raise RoBindRefused("not an absolute path")
            try:
                fd = os.open(entry, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            except OSError:
                raise RoBindRefused("cannot be opened as a directory") from None
            opened.binds.append((fd, ""))
            try:
                real = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                raise RoBindRefused("cannot be resolved") from None
            if (
                not real.startswith("/")
                or real.endswith(" (deleted)")
                or has_control_char(real)
                or os.path.normpath(real) != real
            ):
                raise RoBindRefused("resolves to an unusable path")
            if ro_bind_refusal(entry, real, host_env) is not None:
                raise RoBindRefused("refused location")
            if any(real == dest for _, dest in opened.binds):
                os.close(fd)
                opened.binds.pop()  # a duplicate: bound once
                continue
            opened.binds[-1] = (fd, real)
    except BaseException:
        opened.close()
        raise
    return opened


# -- the argument list --------------------------------------------------------------------------


def build_argv(
    bwrap: str,
    workdir: str,
    command: Sequence[str],
    ro_bind_fds: Sequence[tuple[int, str]] = (),
    *,
    wsl_dir: bool = False,
) -> list[str]:
    """The complete bubblewrap argv (pure). ``ro_bind_fds`` are ``(fd, destination)``; the
    throwaway is bound read-write at its own path and is the working directory."""
    check_workdir(workdir)
    if (
        not isinstance(command, (list, tuple))
        or not command
        or not all(isinstance(c, str) and "\0" not in c for c in command)
        or not command[0]
    ):
        raise ValueError("the command must be a non-empty argv list")
    if not os.path.isabs(bwrap):
        raise ValueError("bwrap must be an absolute path")
    argv = [bwrap, *_system_flags(wsl_dir)]
    for fd, dest in ro_bind_fds:
        if isinstance(fd, bool) or not isinstance(fd, int) or fd < 3:
            raise ValueError("a bind descriptor is a number from 3")
        if not dest.startswith("/") or has_control_char(dest):
            raise ValueError("unusable ro_binds destination")
        argv += ["--ro-bind-fd", str(fd), dest]
    argv += ["--bind", workdir, workdir, "--chdir", workdir, "--", *command]
    return argv


# -- the step -----------------------------------------------------------------------------------


@dataclass
class SandboxPlan:
    """What the runner (#34) executes: ``argv`` run with ``env`` as the complete environment and
    ``pass_fds`` inherited at the same numbers. ``argv`` is None for an unsandboxed run
    (TODO(#34): its own environment and process handling)."""

    decision: Decision
    workdir: str
    command: tuple[str, ...]
    argv: list[str] | None
    env: dict[str, str]
    pass_fds: tuple[int, ...] = ()


@contextmanager
def prepare(
    config: Mapping[str, Any],
    workdir: str,
    *,
    probe_fn: Callable[[], Probe] = probe,
    host_env: Mapping[str, str] | None = None,
) -> Iterator[SandboxPlan]:
    """Steps 2 and 3 up to the start of the command: decide, check the throwaway path (a bad one
    is ``throwaway_failed``), open ``ro_binds`` (``ro_bind_refused``), build env and argv. The
    descriptors stay open for the ``with`` block. Raises ``SandboxSkip``."""
    environ = os.environ if host_env is None else host_env
    decision = decide(str(config.get("sandbox", "required")), probe_fn)
    command = config.get("command")
    try:
        check_workdir(workdir)
        if os.path.realpath(workdir) != workdir or not os.path.isdir(workdir):
            raise ValueError("throwaway path is not a plain directory")
        if not isinstance(command, list) or not command:
            raise ValueError("no command")
    except ValueError:
        raise SandboxSkip("throwaway_failed") from None
    env = build_env(environ, [n for n in config.get("env_allow") or [] if isinstance(n, str)])
    if not decision.sandboxed:
        yield SandboxPlan(decision, workdir, tuple(command), None, env)
        return
    assert decision.bwrap is not None
    try:
        opened = open_ro_binds([str(e) for e in config.get("ro_binds") or []], environ)
    except RoBindRefused:
        raise SandboxSkip("ro_bind_refused") from None
    try:
        argv = build_argv(
            decision.bwrap, workdir, command, opened.binds, wsl_dir=os.path.isdir(WSL_DIR)
        )
        yield SandboxPlan(
            decision, workdir, tuple(command), argv, env, tuple(fd for fd, _ in opened.binds)
        )
    finally:
        opened.close()

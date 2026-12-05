"""The code-run sandbox (interface.md, Code run steps 2 and 3; issue #33): the availability probe,
the ``required`` / ``preferred`` / ``off`` decision, the ``ro_binds`` opened by descriptor, the
from-scratch environment and the bubblewrap argument list. Needs bubblewrap 0.10.0 or later
(``--ro-bind-fd`` first appears there).

Containment of attacker code, so everything here is default-deny:

* ``build_argv`` is a pure function. Nothing of the host is visible except the fixed read-only
  system list, the three synthetic ``/etc`` files (``hosts``, ``nsswitch.conf``, ``host.conf``;
  D-54), the user's ``ro_binds`` and the throwaway (the only writable path besides three
  64 MiB tmpfs: ``/home/sandbox``, ``/tmp`` and ``/dev/shm``; the root and ``/dev`` are remounted
  read-only). No network, new pid/ipc/uts/user namespaces, no nested user namespaces, no
  capabilities, a new session, ``--die-with-parent``. The configured command is the only
  user-supplied argv text, after ``--``; no review output ever reaches argv or the environment.
* ``build_env`` starts empty. Only ``PATH``, ``LANG``, ``TERM``, ``HOME`` and the two empty
  config directories are fixed; ``env_allow`` names are copied from review-run's environment when
  they pass the same checks as at config load, never ``GIT_*``, never a loader or temp-directory
  name (``ENV_DENY_*``) and never a fixed name (except ``PATH`` and ``LANG``).
* The seccomp filter (``seccomp.py``, issue #46, D-47) is loaded with ``--seccomp``; ``build_argv``
  cannot be called without its descriptor, and a filter that cannot be built means nothing runs.
* ``open_ro_binds`` opens each entry once with ``O_PATH|O_DIRECTORY|O_NOFOLLOW``, validates the
  path of the opened object (``/proc/self/fd/<n>``) and returns the descriptors; the argv binds
  the descriptor (``--ro-bind-fd``), so a swap after the check cannot redirect the bind.
* Every process is started through ``gateway`` (the probe here, the runner in #34).

The runner (``codeexec``, #34) passes ``SandboxPlan.pass_fds`` to the child at the same numbers
(``gateway.start_command``), sets the ``RLIMIT_*`` values from inside the sandbox and runs
``SandboxPlan.argv`` with ``SandboxPlan.env`` as the child's complete environment.
"""

from __future__ import annotations

import fcntl
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Final

from . import gateway, seatbelt, seccomp, signals
from .config_semantic import env_name_refusal, has_control_char, ro_bind_refusal

SANDBOX_PATH: Final = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SANDBOX_HOME: Final = "/home/sandbox"
GH_CONFIG_DIR: Final = SANDBOX_HOME + "/.gh-empty"
GLAB_CONFIG_DIR: Final = SANDBOX_HOME + "/.glab-empty"
TMPFS_BYTES: Final = 64 * 1024 * 1024
WSL_DIR: Final = "/usr/lib/wsl"
MAX_RO_BINDS: Final = 64
MAX_ENV_VALUE: Final = 4096  # bytes

#: ``env_allow`` names never passed (compared upper-cased): dynamic-loader and locale search paths,
#: shell start-up files, bubblewrap's own variables and the runtime and temp directories.
ENV_DENY_PREFIXES: Final = ("GIT_", "LD_", "BWRAP")
ENV_DENY_NAMES: Final = frozenset(
    {"GCONV_PATH", "LOCPATH", "NLSPATH", "HOSTALIASES", "BASH_ENV", "ENV", "TMPDIR",
     "XDG_RUNTIME_DIR"}
)  # fmt: skip

#: Read-only host paths, in this order (``--ro-bind-try``: a missing one is skipped). Never all of
#: ``/usr``; no home, no ``/etc`` beyond these entries and the synthetic files below, no ``/run``,
#: ``/var``, ``/mnt``, ``/sys``.
SYSTEM_BINDS: Final = (
    "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/lib64", "/usr/libexec", "/usr/share",
    "/usr/include", "/usr/local", "/bin", "/sbin", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/ssl",
    "/etc/ca-certificates", "/etc/alternatives", "/etc/passwd", "/etc/group",
)  # fmt: skip

#: The synthetic ``/etc/hosts``, ``/etc/nsswitch.conf`` and ``/etc/host.conf`` (issue #166, D-54).
#: The host's own are never bound (they can name internal hosts and addresses, and the host's
#: nsswitch can load NSS plugins). Without them ``localhost`` fails with ``EAI_AGAIN``: glibc's
#: default is ``hosts: dns [!UNAVAIL=return] files``, the lookup stops at the failing resolver and
#: never reads a hosts file. ``multi on`` (glibc reads ``host.conf`` only for ``multi``, ``order``
#: and ``trim``) makes a family-less lookup of ``localhost`` return both loopback addresses, as on
#: a stock Debian host. A user ``ro_binds`` of ``/etc`` or an ancestor is bound later and shadows
#: these files: user-trusted configuration.
HOSTS_TEXT: Final = "127.0.0.1 localhost\n::1 localhost ip6-localhost ip6-loopback\n"
NSSWITCH_TEXT: Final = "passwd: files\ngroup: files\nhosts: files\n"
HOST_CONF_TEXT: Final = "multi on\n"
SYNTHETIC_ETC: Final = (
    ("/etc/hosts", HOSTS_TEXT),
    ("/etc/nsswitch.conf", NSSWITCH_TEXT),
    ("/etc/host.conf", HOST_CONF_TEXT),
)

#: Where a throwaway can never be bound (it would shadow or sit inside system or pseudo mounts).
_FORBIDDEN_WORKDIRS: Final = (
    "/proc", "/sys", "/dev", "/run", "/var/run", "/usr", "/bin", "/sbin", "/etc", "/boot",
    SANDBOX_HOME,
)  # fmt: skip
#: Top-level directories that are never a throwaway themselves (a child is fine).
_FORBIDDEN_EXACT_WORKDIRS: Final = (
    "/home", "/root", "/tmp", "/var", "/mnt", "/media", "/opt", "/srv",  # noqa: S108
)  # fmt: skip

#: Flags the profile uses that the probe checks ``--help`` for (the trial run covers the others).
REQUIRED_HELP_FLAGS: Final = (
    "--ro-bind-fd",
    "--disable-userns",
    "--size",
    "--cap-drop",
    "--seccomp",
)

_VERSION_RE: Final = re.compile(r"bubblewrap ([0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9})\s*\Z")
_PROBE_TIMEOUT: Final = 20.0
#: The last mount option: the root is read-only (the throwaway and the tmpfs stay writable).
ROOT_REMOUNT: Final = ("--remount-ro", "/")
_NAME_RE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)
_FIXED_ENV: Final = ("HOME", "TERM", "GH_CONFIG_DIR", "GLAB_CONFIG_DIR")
_SEATBELT_DIRS: Final = ("home", "tmp", "gh-empty", "glab-empty")


class SandboxSkip(Exception):
    """The step is skipped with this closed reason (never any text from the host).
    ``filter_missing``: bwrap is usable but the seccomp filter is not (the skip is never a
    lowering, whatever the mode)."""

    def __init__(self, reason: str, filter_missing: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.filter_missing = filter_missing


def host_tool() -> str:
    """The name of the sandbox program of this host, for messages."""
    return "sandbox-exec" if sys.platform.startswith("darwin") else "bwrap"


def required_unsupported() -> bool:
    """True where ``sandbox: required`` cannot be met whatever the probe says: macOS, whose only
    mechanism (Seatbelt) is weaker than the bwrap profile ``required`` means (D-52)."""
    return sys.platform.startswith("darwin")


def filter_missing_text(reason: str) -> str:
    """The plain warning for a skip caused by a missing filter (a fixed phrase)."""
    why = (
        "this host's architecture has no seccomp filter"
        if reason == "sandbox_unsupported"
        else "the filter could not be built or loaded"
    )
    return (
        "code run skipped: bwrap is usable but the seccomp filter cannot be loaded on this host "
        f"({why}); not running unsandboxed"
    )


class RoBindRefused(Exception):
    """An ``ro_binds`` entry failed its run-time checks; the message is a fixed phrase."""


# -- the probe ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Probe:
    """``state`` is the dry-run enum: ``ok``, ``unavailable`` or ``unsupported``.

    ``filter_missing`` is set only when bwrap itself is usable (the profile ran without the
    filter) but the seccomp filter cannot be made or loaded: ``state`` is then ``unsupported`` (no
    table for this architecture) or ``unavailable`` (build or load failure). ``preferred`` never
    lowers then: the code run is skipped. Without it, a state other than ``ok`` means no usable
    bwrap (or not Linux)."""

    state: str
    path: str | None = None  # the absolute path of bwrap, when found
    version: str | None = None
    filter_missing: bool = False
    mechanism: str = (
        "bwrap"  # "seatbelt" on macOS (``seatbelt.py``, D-52); ``path`` is then sandbox-exec
    )


def _exists(path: str) -> bool:
    return os.path.exists(path)


def _host_readlink(path: str) -> str:
    return os.readlink(path)


def _system_flags(wsl_dir: bool, readlink: Callable[[str], str] | None = None) -> list[str]:
    """The profile before ``ro_binds`` and the throwaway: namespaces, system binds, tmpfs.

    A merged-``/usr`` host has ``/lib`` and the like as links into ``/usr``; binding such a link
    would bind ``/usr/lib`` a second time, under the name ``/lib``, and re-expose what the
    ``/usr/lib/wsl`` tmpfs hides. A link that resolves inside ``/usr`` is recreated as a link
    (``--symlink``, after ``/usr/...`` is bound) instead.

    Verified against bubblewrap 0.13.1 (``tests/live``, issue #36): the ``/dev/shm`` tmpfs over
    the ``--dev`` one, ``--remount-ro /dev`` and ``--remount-ro /`` (every tmpfs and the throwaway
    stay writable), ``--size`` before each ``--tmpfs``, and the ``--symlink`` aliases. A
    ``--tmpfs /usr/lib/wsl`` where the directory does not exist fails (hence the ``wsl_dir``
    gate); not verified on a real WSL ``/usr/lib/wsl``."""
    read = _host_readlink if readlink is None else readlink
    size = ["--size", str(TMPFS_BYTES)]
    flags = [
        "--unshare-user", "--disable-userns", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
        "--unshare-net", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
        "--proc", "/proc", "--dev", "/dev", *size, "--tmpfs", "/dev/shm", "--remount-ro", "/dev",
    ]  # fmt: skip
    for path in SYSTEM_BINDS:
        link = _usr_link(path, read)
        if link is None:
            flags += ["--ro-bind-try", path, path]
        elif link:
            flags += ["--symlink", link, path]
    if wsl_dir:  # WSL's driver store sits under /usr/lib; bwrap cannot create the mount point
        flags += [*size, "--tmpfs", WSL_DIR]
    flags += ["--size", str(TMPFS_BYTES), "--tmpfs", SANDBOX_HOME]
    flags += ["--size", str(TMPFS_BYTES), "--tmpfs", "/tmp"]
    flags += ["--dir", GH_CONFIG_DIR, "--dir", GLAB_CONFIG_DIR]
    return flags


def _usr_link(path: str, read: Callable[[str], str]) -> str | None:
    """The link text when ``path`` is a host link that resolves inside ``/usr`` (``""`` when the
    text is unusable: the entry is left out), else None (not a link, or one leading elsewhere)."""
    try:
        target = read(path)
    except (OSError, ValueError):
        return None
    if not isinstance(target, str) or not target:
        return None
    resolved = os.path.normpath(os.path.join(os.path.dirname(path), target))
    if resolved != "/usr" and not resolved.startswith("/usr/"):
        return None
    return "" if has_control_char(target) else target


def _which(name: str, search: str) -> str | None:
    return gateway.resolve_program(name, search)


def probe(
    platform: str | None = None,
    host_env: Mapping[str, str] | None = None,
    machine: str | None = None,
) -> Probe:
    """Whether the profile can run here: ``bwrap`` on ``PATH`` (of ``host_env``, default ours),
    a parsable version, the flags the profile needs in ``--help``, and a trial run of the system
    part of the profile and the seccomp filter around ``true`` (user namespaces usable,
    ``--disable-userns`` accepted, the filter loads, not blocked by policy). Calls go through the
    gateway; any failure is ``unavailable``. A platform other than Linux is ``unsupported``.

    A bwrap that works but whose filter cannot be made (a machine other than x86_64 and aarch64:
    ``unsupported``; a build failure) or loaded (the trial with the filter fails while the same
    trial without it passes: ``unavailable``) is reported with ``filter_missing``: the profile is
    never run without its filter, and ``preferred`` skips instead of lowering. The trial without
    the filter only runs when the filter is missing or its trial failed, so a working host pays
    for one trial."""
    where = sys.platform if platform is None else platform
    if where.startswith("darwin"):
        state, found_path = seatbelt.probe(exists=_exists)
        return Probe(state, found_path, mechanism="seatbelt")
    if not where.startswith("linux"):
        return Probe("unsupported")
    env = os.environ if host_env is None else host_env
    path = _which("bwrap", env.get("PATH", ""))
    if path is None or not os.path.isabs(path):
        return Probe("unavailable")
    clean = {"PATH": SANDBOX_PATH, "LANG": "C"}
    system = [path, *_system_flags(os.path.isdir(WSL_DIR)), *ROOT_REMOUNT]
    try:
        version = gateway.run([path, "--version"], timeout=_PROBE_TIMEOUT, env=clean)
        match = _VERSION_RE.match(version.stdout) if version.returncode == 0 else None
        if match is None:
            return Probe("unavailable", path)
        helped = gateway.run([path, "--help"], timeout=_PROBE_TIMEOUT, env=clean)
        text = helped.stdout + helped.stderr
        if helped.returncode != 0 or not all(f in text for f in REQUIRED_HELP_FLAGS):
            return Probe("unavailable", path, match.group(1))
        found = match.group(1)
        missing = "unavailable"
        program: bytes | None = None
        try:
            program = seccomp.build(machine)
        except seccomp.UnsupportedArch:
            missing = "unsupported"
        except Exception:  # noqa: BLE001 - whatever the builder raises, no filter means no run
            pass
        if program is not None:
            # The filter is read from the trial's stdin (a pipe, read to EOF), so no descriptor
            # has to reach a gateway call; the bytes survive the gateway's UTF-8
            # surrogateescape encoding.
            try:
                trial = gateway.run(
                    [*system, "--seccomp", "0", "--", "true"],
                    timeout=_PROBE_TIMEOUT,
                    stdin=program.decode("utf-8", "surrogateescape"),
                    env=clean,
                )
            except (gateway.GatewayError, ValueError):  # the bare trial below tells which it is
                pass
            else:
                if trial.returncode == 0:
                    return Probe("ok", path, found)
        bare = gateway.run([*system, "--", "true"], timeout=_PROBE_TIMEOUT, env=clean)
        if bare.returncode != 0:
            return Probe("unavailable", path, found)
    except (gateway.GatewayError, ValueError):
        return Probe("unavailable", path)
    return Probe(missing, path, found, filter_missing=True)


# -- the decision -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """``sandboxed``: the command runs under bwrap. ``lowered``: ``preferred`` fell back to an
    unsandboxed run (the run warning ``sandbox_lowered``). ``mode`` is the configured value."""

    mode: str
    sandboxed: bool
    lowered: bool = False
    bwrap: str | None = None  # the sandbox program: bwrap, or sandbox-exec for ``seatbelt``
    mechanism: str = "bwrap"

    @property
    def audit_sandbox(self) -> str:
        """The audit ``code_run`` input: ``required`` (ran sandboxed), ``preferred_fallback``
        or ``off``."""
        if self.mode == "off":
            return "off"
        return "required" if self.sandboxed else "preferred_fallback"


def would_skip(mode: str, found: Probe) -> str | None:
    """The sandbox-derived skip reason for ``mode`` and a probe result (step 2), or None."""
    if mode == "required" and found.mechanism == "seatbelt":
        return "sandbox_unsupported"  # Seatbelt is never what ``required`` means (D-52)
    if mode == "off" or found.state == "ok":
        return None
    if mode == "preferred" and not found.filter_missing:
        return None  # no usable bwrap: runs unsandboxed with a warning
    return "sandbox_unsupported" if found.state == "unsupported" else "sandbox_unavailable"


def decide(mode: str, probe_fn: Callable[[], Probe] = probe) -> Decision:
    """Step 2. ``off`` never probes. ``required`` without a usable sandbox raises ``SandboxSkip``,
    always on macOS (``sandbox_unsupported``, no probe: Seatbelt is weaker than bwrap, so only
    ``preferred`` uses it);
    ``preferred`` lowers only when there is no usable bwrap, and skips (never lowers) when bwrap
    works but its seccomp filter is missing (``Probe.filter_missing``). An unknown mode is
    refused as unavailable (never an unsandboxed run)."""
    if mode == "off":
        return Decision("off", sandboxed=False)
    if mode not in ("required", "preferred"):
        raise SandboxSkip("sandbox_unavailable")
    if mode == "required" and required_unsupported():
        raise SandboxSkip("sandbox_unsupported")  # no probe: the answer does not depend on it
    found = probe_fn()
    if mode == "required" and found.mechanism == "seatbelt":
        raise SandboxSkip("sandbox_unsupported")
    if found.state == "ok" and found.path is not None:
        return Decision(mode, sandboxed=True, bwrap=found.path, mechanism=found.mechanism)
    reason = would_skip(mode, found)
    if mode == "preferred" and reason is None:
        return Decision(mode, sandboxed=False, lowered=True)
    raise SandboxSkip(reason or "sandbox_unavailable", found.filter_missing)


# -- paths and environment ----------------------------------------------------------------------


def check_workdir(path: str) -> None:
    """Lexical checks of the throwaway path (raises ``ValueError``): absolute, normalized, no
    control character, not ``/``, not in or over a system, pseudo or sandbox-owned location (a
    first component starting with ``lib`` counts as system, and so do the top-level directories
    that only hold others)."""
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
    if path in _FORBIDDEN_EXACT_WORKDIRS or path.split("/")[1].startswith("lib"):
        raise ValueError("throwaway path in a reserved location")


def check_command(command: object) -> None:
    """The command is a non-empty argv list of strings without NUL, the first one not empty
    (raises ``ValueError``); the same for a sandboxed and an unsandboxed run."""
    if (
        not isinstance(command, (list, tuple))
        or not command
        or not all(isinstance(c, str) and "\0" not in c for c in command)  # pyright: ignore[reportUnknownVariableType]
        or not command[0]
    ):
        raise ValueError("the command must be a non-empty argv list")


def build_env(
    host_env: Mapping[str, str],
    env_allow: Sequence[str] = (),
    *,
    private: str | None = None,
) -> dict[str, str]:
    """The command's complete environment, built from scratch. ``private`` (macOS, D-52) is a
    directory that holds empty ``home``, ``tmp``, ``gh`` and ``glab`` directories: ``HOME``,
    ``TMPDIR`` and the two config directories point there and ``PATH`` is the system one."""
    env = {
        "PATH": SANDBOX_PATH,
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "HOME": SANDBOX_HOME,
        "GH_CONFIG_DIR": GH_CONFIG_DIR,
        "GLAB_CONFIG_DIR": GLAB_CONFIG_DIR,
    }
    if private is not None:
        env.update(
            {
                "PATH": seatbelt.SANDBOX_PATH,
                "HOME": f"{private}/home",
                "TMPDIR": f"{private}/tmp",
                "GH_CONFIG_DIR": f"{private}/gh-empty",
                "GLAB_CONFIG_DIR": f"{private}/glab-empty",
            }
        )
    for name in env_allow:
        if (
            not isinstance(name, str)
            or _NAME_RE.fullmatch(name) is None
            or env_name_refusal(name) is not None
            or name in _FIXED_ENV
            or name.upper().startswith(ENV_DENY_PREFIXES)
            or name.upper() in ENV_DENY_NAMES
        ):
            continue
        value = host_env.get(name)
        if not isinstance(value, str) or "\0" in value:
            continue
        try:
            size = len(value.encode("utf-8", "surrogateescape"))
        except UnicodeEncodeError:
            continue
        if size > MAX_ENV_VALUE:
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


def open_synthetic_etc() -> OpenedBinds:
    """One pipe per ``SYNTHETIC_ETC`` entry, as ``(read fd, destination)`` pairs: the text is
    written whole and the write end closed (EOF after it), like the seccomp program. No path on
    any file system, nothing to clean up or to swap. Each descriptor is at least 3 and
    close-on-exec (the runner passes them to bubblewrap, which copies the data into its own
    read-only file). Close when done."""
    opened = OpenedBinds()
    try:
        for dest, text in SYNTHETIC_ETC:
            data = text.encode("ascii")
            read_fd, write_fd = os.pipe()
            try:
                if os.write(write_fd, data) != len(data):  # far below the pipe capacity
                    raise OSError("short write of a synthetic file")
            except BaseException:
                os.close(read_fd)
                raise
            finally:
                os.close(write_fd)
            try:
                opened.binds.append((fcntl.fcntl(read_fd, fcntl.F_DUPFD_CLOEXEC, 3), dest))
            finally:
                os.close(read_fd)
    except BaseException:
        opened.close()
        raise
    return opened


def open_ro_binds(
    entries: Sequence[str],
    host_env: Mapping[str, str] | None = None,
    workdir: str | None = None,
) -> OpenedBinds:
    """Open and validate every entry or raise ``RoBindRefused`` (everything opened is closed).

    The final component is never followed (``O_NOFOLLOW``); the object that was opened is checked
    through ``/proc/self/fd/<n>`` (so a link in an earlier component is resolved by the kernel and
    judged by where it led), and a directory that is already deleted is refused. With ``workdir``
    an entry that equals, contains or lies inside the throwaway is refused too."""
    if len(entries) > MAX_RO_BINDS:
        raise RoBindRefused("too many ro_binds")
    if entries and not sys.platform.startswith("linux"):
        # bwrap (the only user of these descriptors) exists on Linux only, and ``decide`` never
        # picks a sandbox elsewhere; with no ``O_PATH`` and no ``/proc`` nothing can be bound
        raise RoBindRefused("cannot be opened as a directory")
    opened = OpenedBinds()
    try:
        for entry in entries:
            if not isinstance(entry, str) or not entry.startswith("/") or has_control_char(entry):
                raise RoBindRefused("not an absolute path")
            try:
                with signals.deferred(raise_on_exit=False):  # no descriptor is lost to a signal
                    fd = os.open(entry, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                    opened.binds.append((fd, ""))
            except OSError:
                raise RoBindRefused("cannot be opened as a directory") from None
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
            if ro_bind_refusal(entry, real, host_env, workdir) is not None:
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


def resolve_ro_binds_darwin(
    entries: Sequence[str],
    host_env: Mapping[str, str] | None = None,
    workdir: str | None = None,
    *,
    getpath: Callable[[int], str] | None = None,
) -> list[str]:
    """macOS (D-52): the real paths of the ``ro_binds`` entries, or ``RoBindRefused``. Each entry
    is opened once (``O_DIRECTORY|O_NOFOLLOW``), its real path is asked of the descriptor
    (``F_GETPATH``) and judged by the same refusals as on Linux; the profile then allows reading
    that path. The profile matches the resolved path of every access, so a link swapped in
    afterwards grants nothing (fail closed), but unlike ``--ro-bind-fd`` a directory renamed away
    and another put in its place is read: residual risk, documented."""
    import fcntl

    if len(entries) > MAX_RO_BINDS:
        raise RoBindRefused("too many ro_binds")
    out: list[str] = []
    for entry in entries:
        if not isinstance(entry, str) or not entry.startswith("/") or has_control_char(entry):
            raise RoBindRefused("not an absolute path")
        try:
            fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise RoBindRefused("cannot be opened as a directory") from None
        try:
            try:
                real = (
                    getpath(fd)
                    if getpath is not None
                    else os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)).split("\0")[0]  # type: ignore[attr-defined]
                )
            except (OSError, AttributeError):
                raise RoBindRefused("cannot be resolved") from None
        finally:
            os.close(fd)
        try:
            seatbelt.check_path(real)
        except seatbelt.SeatbeltRefused:
            raise RoBindRefused("resolves to an unusable path") from None
        if ro_bind_refusal(entry, real, host_env, workdir) is not None:
            raise RoBindRefused("refused location")
        if real not in out:
            out.append(real)
    return out


def check_ro_binds_for(
    decision: Decision,
    entries: Sequence[str],
    host_env: Mapping[str, str] | None = None,
    workdir: str | None = None,
) -> None:
    """The run-time ``ro_binds`` checks of the sandbox the decision chose, with nothing kept open
    (the dry run). Raises ``RoBindRefused``."""
    if decision.mechanism == "seatbelt":
        resolve_ro_binds_darwin(entries, host_env, workdir)
    else:
        open_ro_binds(entries, host_env, workdir).close()


# -- the argument list --------------------------------------------------------------------------


def build_argv(
    bwrap: str,
    workdir: str,
    command: Sequence[str],
    ro_bind_fds: Sequence[tuple[int, str]] = (),
    *,
    seccomp_fd: int,
    wsl_dir: bool = False,
    readlink: Callable[[str], str] | None = None,
    etc_fds: Sequence[tuple[int, str]] = (),
    extra_flags: Sequence[str] = (),
) -> list[str]:
    """The complete bubblewrap argv (pure). ``ro_bind_fds`` are ``(fd, destination)``; the
    throwaway is bound read-write at its own path and is the working directory. ``seccomp_fd`` (a
    number from 3, required: an argv without the filter cannot be built) holds the program
    (``seccomp.open_fd``) and is loaded with ``--seccomp``. ``etc_fds`` are ``(fd, destination)``
    of the synthetic files (``open_synthetic_etc``), bound read-only with ``--ro-bind-data``.
    ``extra_flags`` (the install phase, D-55: its two files) go after the ``ro_binds`` and before
    the throwaway."""
    check_workdir(workdir)
    if isinstance(seccomp_fd, bool) or not isinstance(seccomp_fd, int) or seccomp_fd < 3:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ValueError("the seccomp descriptor is a number from 3")
    if any(fd == seccomp_fd for fd, _ in ro_bind_fds):
        raise ValueError("the seccomp descriptor is also a bind descriptor")
    check_command(command)
    if not os.path.isabs(bwrap):
        raise ValueError("bwrap must be an absolute path")
    argv = [bwrap, *_system_flags(wsl_dir, readlink)]
    taken = {seccomp_fd, *(fd for fd, _ in ro_bind_fds)}
    for fd, dest in etc_fds:
        if isinstance(fd, bool) or not isinstance(fd, int) or fd < 3 or fd in taken:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("a synthetic file descriptor is a number from 3, used once")
        if not dest.startswith("/") or has_control_char(dest):
            raise ValueError("unusable synthetic file destination")
        taken.add(fd)
        argv += ["--perms", "0444", "--ro-bind-data", str(fd), dest]
    for fd, dest in ro_bind_fds:
        if isinstance(fd, bool) or not isinstance(fd, int) or fd < 3:
            raise ValueError("a bind descriptor is a number from 3")
        if not dest.startswith("/") or has_control_char(dest):
            raise ValueError("unusable ro_binds destination")
        argv += ["--ro-bind-fd", str(fd), dest]
    if not all(isinstance(f, str) and "\0" not in f for f in extra_flags):
        raise ValueError("unusable extra flag")
    argv += [*extra_flags]
    argv += ["--bind", workdir, workdir, *ROOT_REMOUNT, "--chdir", workdir]
    argv += ["--seccomp", str(seccomp_fd), "--", *command]
    return argv


# -- the step -----------------------------------------------------------------------------------


@dataclass
class SandboxPlan:
    """What the runner (#34) executes: ``argv`` run with ``env`` as the complete environment and
    ``pass_fds`` inherited at the same numbers. ``argv`` is None for an unsandboxed run
    (``codeexec`` gives it its own environment and process handling)."""

    decision: Decision
    workdir: str
    command: tuple[str, ...]
    argv: list[str] | None
    env: dict[str, str]
    pass_fds: tuple[int, ...] = ()


def _seatbelt_plan(
    decision: Decision,
    config: Mapping[str, Any],
    workdir: str,
    command: tuple[str, ...],
    environ: Mapping[str, str],
    allow: Sequence[str],
) -> SandboxPlan:
    """The macOS plan (D-52): ``ro_binds`` resolved, a private ``home``/``tmp`` made inside the
    throwaway (so the workspace limits cover them), the ``sandbox-exec`` argv."""
    assert decision.bwrap is not None
    try:
        seatbelt.check_workdir(workdir)
        ro = resolve_ro_binds_darwin(
            [str(e) for e in config.get("ro_binds") or []], environ, workdir
        )
    except RoBindRefused:
        raise SandboxSkip("ro_bind_refused") from None
    except seatbelt.SeatbeltRefused:
        raise SandboxSkip("throwaway_failed") from None
    try:
        # a random name: a path the repository under review cannot have made
        private = tempfile.mkdtemp(prefix=".rr-sandbox-", dir=workdir)
        for name in _SEATBELT_DIRS:
            os.mkdir(os.path.join(private, name), 0o700)
    except OSError:
        raise SandboxSkip("throwaway_failed") from None
    try:
        argv = seatbelt.build_argv(decision.bwrap, workdir, command, ro, seatbelt.toolchain_dir())
    except seatbelt.SeatbeltRefused:
        raise SandboxSkip("throwaway_failed") from None
    return SandboxPlan(
        decision, workdir, command, argv, build_env(environ, allow, private=private), ()
    )


@contextmanager
def prepare(
    config: Mapping[str, Any],
    workdir: str,
    *,
    probe_fn: Callable[[], Probe] = probe,
    host_env: Mapping[str, str] | None = None,
    extra_flags: Sequence[str] = (),
    extra_fds: Sequence[int] = (),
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
        if not isinstance(command, list):
            raise ValueError("no command")
        check_command(command)
    except ValueError:
        raise SandboxSkip("throwaway_failed") from None
    allow = [n for n in config.get("env_allow") or [] if isinstance(n, str)]
    if decision.sandboxed and decision.mechanism == "seatbelt":
        yield _seatbelt_plan(decision, config, workdir, tuple(command), environ, allow)
        return
    env = build_env(environ, allow)
    if not decision.sandboxed:
        yield SandboxPlan(decision, workdir, tuple(command), None, env)
        return
    assert decision.bwrap is not None
    try:
        with signals.deferred(raise_on_exit=False):  # the descriptors reach the try below
            opened = open_ro_binds([str(e) for e in config.get("ro_binds") or []], environ, workdir)
    except RoBindRefused:
        raise SandboxSkip("ro_bind_refused") from None
    filter_fd = -1
    etc = OpenedBinds()
    try:
        try:
            with signals.deferred(raise_on_exit=False):  # the descriptors reach the finally below
                etc = open_synthetic_etc()
        except OSError:
            raise SandboxSkip("throwaway_failed") from None
        try:
            with signals.deferred(raise_on_exit=False):  # the descriptor reaches the finally below
                filter_fd = seccomp.open_fd()
        except seccomp.UnsupportedArch:
            # never a run without the filter, in any mode
            raise SandboxSkip("sandbox_unsupported", filter_missing=True) from None
        except OSError:
            raise SandboxSkip("sandbox_unavailable", filter_missing=True) from None
        argv = build_argv(
            decision.bwrap,
            workdir,
            command,
            opened.binds,
            seccomp_fd=filter_fd,
            wsl_dir=os.path.isdir(WSL_DIR),
            etc_fds=etc.binds,
            extra_flags=extra_flags,
        )
        yield SandboxPlan(
            decision,
            workdir,
            tuple(command),
            argv,
            env,
            (
                *(fd for fd, _ in opened.binds),
                *(fd for fd, _ in etc.binds),
                filter_fd,
                *extra_fds,
            ),
        )
    finally:
        opened.close()
        etc.close()
        if filter_fd >= 0:
            try:
                os.close(filter_fd)
            except OSError:
                pass

"""The code-run runner (interface.md, Code run steps 3 to 5; issue #34): executes the configured
argv in the throwaway, enforces the limits and ends the whole process tree.

This executes untrusted code, so every path fails closed:

* No ready ``SandboxPlan`` means nothing runs (``skipped(sandbox_unavailable)``). A sandboxed plan
  runs only ``SandboxPlan.argv`` (bubblewrap, no network, new pid namespace); an unsandboxed plan
  exists only when the decision said ``preferred`` fell back or the user's own config said ``off``.
* The command is wrapped, inside the sandbox, by util-linux ``prlimit`` (a program of the bound
  ``/usr/bin``; no shell is involved): ``RLIMIT_CORE`` 0, ``RLIMIT_FSIZE`` 256 MiB,
  ``RLIMIT_NOFILE`` 1024 and ``RLIMIT_NPROC`` 2000, then ``exec`` of the configured argv after
  ``--``. The limits are set there, in the sandbox's user namespace, never on review-run's own
  process. Without ``prlimit`` on the host nothing runs (``skipped(sandbox_unavailable)``). An
  unsandboxed run gets no ``RLIMIT_NPROC`` (it would count the user's own processes) but its
  supervisor (``gateway``) lowers the other three.
* stdin is ``/dev/null``; stdout and stderr are one file opened here before the child starts, in
  the run directory (outside the throwaway), read back only through that descriptor and unlinked
  at once. A monitor polls (several times a second) for the output cap, the loss of free space and
  free inodes on the throwaway's file system, and the wall-clock timeout, and ends the command:
  SIGTERM, SIGKILL after 5 s (the sandbox's pid namespace ends every process with the outer
  ``bwrap``; an unsandboxed command runs under a subreaper supervisor that ends exactly its own
  descendants). The free-space baseline is taken before the command starts (no baseline: nothing
  runs); a later poll whose ``statvfs`` fails is skipped.
* ``bwrap --json-status-fd`` tells whether the command ever started: a ``bwrap`` that ends without
  reporting a child is ``skipped(sandbox_failed)`` and its output is dropped (it holds host text).
  The child's pid line (written right after the clone) only means the clone happened; bwrap writes
  ``{ "exit-code": n }`` when the command ends, with its status (verified against bubblewrap
  0.13.1, issue #36: a ``sleep 1`` command's line arrives after one second), and never when a
  mount, ``chdir`` or ``exec`` failure kept the command from running, so that line is what proves
  the command ran. A sandboxed run with the child but neither that line nor a stop of ours
  (timeout, output cap, free-space or inode loss) is the same ``skipped(sandbox_failed)``; with a
  stop the pid line alone counts as started. bwrap closes the status descriptor in the cloned
  child, so the command cannot forge either line. A stop of ours ends the outer ``bwrap`` with
  SIGTERM, which it does not handle: the pid namespace ends at once with it, so the 5 s grace
  before SIGKILL matters only to an unsandboxed command (a SIGTERM-ignoring sandboxed command is
  gone within the poll interval).
* A non-zero exit, a signal, a timeout or truncation is a result, never an error. A signal or an
  error in the monitor ends the command first (SIGTERM, SIGKILL after the same grace, as on a
  timeout) and then propagates; the start of the command and the entry into the monitor are one
  section a signal cannot cut, so the command is never left running.
* A supervisor that ended without its final status, or left descendants it could not end, is a
  ``failed`` result with neither an exit code nor a signal (the supervisor's own end is not the
  command's) and one log record; the private home is then kept (descendants may still run).

The output is sanitized and redacted here (``sanitizer``) and stored as ``code-run.txt`` with
``code-run.json`` (formats: ``coderun.write_code_run_file`` and interface.md, Code run step 5).
The output is read only through the descriptor opened before the child (``_open_output``,
``_read_output``); its path is unlinked at once.
"""

from __future__ import annotations

import errno
import hashlib
import os
import resource
import shutil
import signal
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import gateway, sandbox, signals
from .coderun import RunContext, run_ok, write_code_run_file
from .durations import DurationError, parse_duration
from .errors import ReviewRunError
from .fsmodes import write_private_file
from .prompt import CodeRunInput
from .sanitizer import REDACT_MIN_LENGTH, REDACTED, _marker_span, redact, sanitize

CODE_RUN_TEXT_NAME: Final = "code-run.txt"
RAW_NAME: Final = ".code-run.raw"  # unlinked as soon as it is open
GRACE: Final = 5.0  # seconds from SIGTERM to SIGKILL
POLL: Final = 0.2
SANDBOX_EXEC_FAILED: Final = 71  # EX_OSERR: sandbox-exec's exit when it cannot apply the profile
DEFAULT_TIMEOUT: Final = 300.0
DEFAULT_MAX_OUTPUT: Final = 1024 * 1024
DEFAULT_MAX_WORKSPACE: Final = 2 * 1024**3
MAX_INODES_LOST: Final = 1_000_000
_STATUS_MAX: Final = 4096

#: ``prlimit`` limits: option name, resource, value (soft and hard both set).
LIMITS: Final = (
    ("core", resource.RLIMIT_CORE, 0),
    ("fsize", resource.RLIMIT_FSIZE, 256 * 1024 * 1024),
    ("nofile", resource.RLIMIT_NOFILE, 1024),
    ("nproc", resource.RLIMIT_NPROC, 2000),
)
PRLIMIT_PATHS: Final = ("/usr/bin/prlimit", "/bin/prlimit")
#: The most output the runner sanitizes in memory, whatever ``max_output_bytes`` says: the
#: sanitizer expands output up to 11 times and the pipeline peaks at about 150 times the output.
#: Smaller than ``RLIMIT_FSIZE`` (a per-file overshoot bound).
MAX_OUTPUT_CEILING: Final = 4 * 1024 * 1024


def limit_options(
    getrlimit: Callable[[int], tuple[int, int]] = resource.getrlimit,
) -> tuple[str, ...]:
    """The ``prlimit`` options: each limit clamped to the hard limit review-run itself runs
    under (``prlimit`` cannot raise a hard limit, and a request above it fails)."""
    options: list[str] = []
    for name, res, want in LIMITS:
        hard = getrlimit(res)[1]
        if hard != resource.RLIM_INFINITY:
            want = min(want, hard)
        options.append(f"--{name}={want}")
    return (*options, "--")


def limit_wrapper(exists: Callable[[str], bool] = os.path.exists) -> tuple[str, ...] | None:
    """The command that sets the limits and runs the rest of the argv, or None without prlimit."""
    for path in PRLIMIT_PATHS:
        if exists(path):
            return (path, *limit_options())
    return None


@dataclass(frozen=True)
class Limits:
    timeout: float = DEFAULT_TIMEOUT
    max_output_bytes: int = DEFAULT_MAX_OUTPUT
    max_workspace_bytes: int = DEFAULT_MAX_WORKSPACE
    max_inodes_lost: int = MAX_INODES_LOST
    poll: float = POLL
    grace: float = GRACE


def limits_of(config: Mapping[str, Any]) -> Limits:
    """The limits of a ``run_pr_code`` config (validated at load; a bad value falls back to its
    default, never to no limit)."""
    timeout = DEFAULT_TIMEOUT
    raw = config.get("timeout")
    if isinstance(raw, str):
        try:
            seconds = parse_duration(raw, positive=True).total_seconds()
            timeout = seconds if seconds > 0 else DEFAULT_TIMEOUT
        except DurationError:
            pass

    def number(key: str, default: int) -> int:
        value = config.get(key)
        ok = isinstance(value, int) and not isinstance(value, bool) and value > 0
        return value if ok else default  # pyright: ignore[reportReturnType]

    return Limits(
        timeout,
        min(number("max_output_bytes", DEFAULT_MAX_OUTPUT), MAX_OUTPUT_CEILING),
        number("max_workspace_bytes", DEFAULT_MAX_WORKSPACE),
        poll=POLL,
        grace=GRACE,
    )


@dataclass
class Outcome:
    started: bool  # the command was started (always true unsandboxed)
    ran: bool  # bwrap reported the exec (its exit-code line; always true unsandboxed)
    exit: gateway.CommandExit | None
    stop_reason: str | None  # "timeout", "output", "workspace" or "inodes": why we ended it
    size: int  # bytes in the output file at the end
    duration_ms: int


def _free(path: str) -> tuple[int, int] | None:
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize, st.f_favail


def _read_status(fd: int, buf: bytes) -> bytes:
    """Take what the status pipe holds (at most ``_STATUS_MAX`` bytes kept)."""
    try:
        while len(buf) < _STATUS_MAX:
            block = os.read(fd, _STATUS_MAX - len(buf))
            if not block:
                break
            buf += block
    except OSError:  # nothing more to read now (BlockingIOError) or a closed pipe
        pass
    return buf


def _child_seen(buf: bytes) -> bool:
    return b'"child-pid"' in buf


def _exit_seen(buf: bytes) -> bool:
    """bwrap's ``{ "exit-code": n }`` line: written when the command ends, never when it could not
    be started (see the module docstring)."""
    return b'"exit-code"' in buf


def monitor(
    start: Callable[[], gateway.CommandHandle],
    out_fd: int,
    workdir: str,
    limits: Limits,
    *,
    base: tuple[int, int],
    status_fd: int | None = None,
    on_started: Callable[[], None] = lambda: None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Outcome:
    """Start the command with ``start`` and poll it until it ends or a limit does; end it then.
    ``base`` is the (free bytes, free inodes) of the throwaway's file system taken before the
    command exists; a poll whose ``statvfs`` fails is skipped. A signal or any error ends the
    command (SIGTERM, SIGKILL after ``limits.grace``) before it propagates; the start and the
    entry into the ``try`` form one deferred section, so a signal cannot leave the command running.
    ``status_fd`` is the read end of bwrap's ``--json-status-fd`` pipe; ``on_started`` is called
    once, when the command is known to run."""
    section = ExitStack()
    section.enter_context(signals.deferred(raise_on_exit=False))
    handle: gateway.CommandHandle | None = None
    began = 0.0
    started = status_fd is None
    seen = b""
    reason: str | None = None
    result: gateway.CommandExit | None = None
    try:
        handle = start()
        began = clock()
        section.close()
        signals.checkpoint()  # a signal that came during the start is raised here, inside the try
        if started:
            on_started()
        while True:
            if status_fd is not None and not started:
                seen = _read_status(status_fd, seen)
                if _child_seen(seen):
                    started = True
                    on_started()
            result = handle.poll()
            if result is not None:
                break
            now = clock()
            if now - began >= limits.timeout:
                reason = "timeout"
            elif os.fstat(out_fd).st_size > limits.max_output_bytes:
                reason = "output"
            elif (cur := _free(workdir)) is not None:
                if base[0] - cur[0] > limits.max_workspace_bytes:
                    reason = "workspace"
                elif base[1] - cur[1] > limits.max_inodes_lost:
                    reason = "inodes"
            if reason is not None:
                result = handle.stop(limits.grace)
                break
            sleep(limits.poll)
        if status_fd is not None:  # the last words of bwrap
            seen = _read_status(status_fd, seen)
            if not started and _child_seen(seen):
                started = True
                on_started()
    except BaseException as exc:
        section.close()
        with signals.deferred(raise_on_exit=False):
            if isinstance(exc, signals.SignalExit):
                signals.notify(exc)
            if handle is not None:
                handle.stop(limits.grace)
        raise
    return Outcome(
        started,
        status_fd is None or _exit_seen(seen),
        result,
        reason,
        os.fstat(out_fd).st_size,
        int((clock() - began) * 1000),
    )


# -- the files and the command ------------------------------------------------------------------


def _open_output(run_dir: Path) -> int:
    """The output file, created in the run directory before the child starts and unlinked at
    once: the descriptor is the only way to it. ``O_APPEND`` keeps the two streams' writes whole."""
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_APPEND
    path = run_dir / RAW_NAME
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.EEXIST:  # a leftover of a killed run: ours, replace it
            try:
                path.unlink()
                fd = os.open(path, flags, 0o600)
            except OSError:
                raise ReviewRunError(
                    "internal", "the code-run output file cannot be created"
                ) from None
        else:
            raise ReviewRunError("internal", "the code-run output file cannot be created") from None
    try:
        path.unlink()
    except OSError:
        pass
    return fd


def _read_output(fd: int, size: int, want: int) -> bytes:
    """The first ``min(size, want)`` bytes, through the descriptor only."""
    want = min(size, want)
    data = bytearray()
    while len(data) < want:
        block = os.pread(fd, want - len(data), len(data))
        if not block:
            break
        data += block
    return bytes(data)


def sandboxed_argv(
    plan: sandbox.SandboxPlan, status_fd: int, wrapper: tuple[str, ...]
) -> list[str]:
    """``plan.argv`` with the status descriptor and the limit wrapper in front of the command.
    Raises ``ValueError`` when the argv does not end with ``-- <command>`` (never guessed)."""
    argv = plan.argv
    cmd = list(plan.command)
    if argv is None:
        raise ValueError("not a sandboxed plan")
    split = len(argv) - len(cmd) - 1
    if split < 1 or argv[split] != "--" or argv[split + 1 :] != cmd:
        raise ValueError("unexpected sandbox argv")
    # Never start the sandbox without its seccomp filter (issue #46): exactly one ``--seccomp``
    # inside the profile, naming a descriptor that is passed to the child.
    flags = argv[1:split]
    if (
        flags.count("--seccomp") != 1
        or flags.index("--seccomp") + 1 >= len(flags)
        or not flags[flags.index("--seccomp") + 1].isdecimal()
        or int(flags[flags.index("--seccomp") + 1]) not in plan.pass_fds
    ):
        raise ValueError("the sandbox argv has no seccomp filter")
    return [argv[0], "--json-status-fd", str(status_fd), *argv[1:split], "--", *wrapper, *cmd]


def _unsandboxed_env(plan: sandbox.SandboxPlan, home: Path) -> dict[str, str]:
    """``plan.env`` with the sandbox-only paths replaced by an empty private directory."""
    env = dict(plan.env)
    gh, glab = home / ".gh-empty", home / ".glab-empty"
    gh.mkdir(mode=0o700)
    glab.mkdir(mode=0o700)
    env.update({"HOME": str(home), "GH_CONFIG_DIR": str(gh), "GLAB_CONFIG_DIR": str(glab)})
    return env


def signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"SIG{number}"


class _StartFailed(Exception):
    """The command could not be started: ``reason`` is the skip reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _slack(values: list[str]) -> int:
    """The longest value the redaction looks for, in bytes: the output is read this far past its
    cap so that a secret that straddles the cap is found whole. Each newline of a value counts
    once more: the output may hold it as CRLF, which the sanitizer folds to LF."""
    sizes = [
        len(v.encode("utf-8", "surrogateescape")) + v.count("\n")
        for v in values
        if len(v) >= REDACT_MIN_LENGTH
    ]
    return max(sizes, default=0)


def run_in_throwaway(ctx: RunContext) -> CodeRunInput:
    """The ``CodeRunner`` of the flow. Returns ``ran`` (output sanitized and redacted, files
    written) or ``skipped``; never raises for what the command does. A gateway that cannot start
    a command is an internal error (``ReviewRunError``), not a skip."""
    plan = ctx.sandbox
    if plan is None:  # no profile was prepared: never run anything unsandboxed by accident
        return CodeRunInput.skipped("sandbox_unavailable")
    sandboxed = plan.argv is not None
    seatbelt = sandboxed and plan.decision.mechanism == "seatbelt"  # macOS (D-52)
    if not sandboxed and plan.decision.mode not in ("off", "preferred"):
        # an unsandboxed plan exists only for a decision that allows it: fail closed
        return CodeRunInput.skipped("sandbox_unavailable")
    wrapper = None if seatbelt else limit_wrapper()
    if sandboxed and not seatbelt and wrapper is None:  # the limits cannot be set: nothing runs
        return CodeRunInput.skipped("sandbox_unavailable")
    limits = limits_of(ctx.config)
    base = _free(plan.workdir)
    if base is None:  # the workspace limits cannot be enforced: nothing runs
        return CodeRunInput.skipped("throwaway_failed")
    host = os.environ if ctx.host_env is None else ctx.host_env
    values = list(host.values())
    out_fd = _open_output(ctx.run_dir)
    status_r = status_w = -1
    home: list[Path] = []
    kept = False  # an incomplete end leaves the private home for retention

    def start() -> gateway.CommandHandle:
        nonlocal status_w
        try:
            try:
                if seatbelt:
                    # sandbox-exec under the same supervisor as an unsandboxed command: it
                    # tracks and ends the descendants and lowers FSIZE, NOFILE and CORE
                    assert plan.argv is not None
                    return gateway.start_command(
                        plan.argv,
                        env=plan.env,
                        out_fd=out_fd,
                        cwd=plan.workdir,
                        supervised=True,
                        limits=True,
                        grace=limits.grace,
                        # a session of its own: for the profile's ``(target others)`` the
                        # supervisor and the runner are then other processes (a process of the
                        # command's own session or group is not)
                        own_session=True,
                    )
                if plan.argv is not None:
                    assert wrapper is not None
                    return gateway.start_command(
                        sandboxed_argv(plan, status_w, wrapper),
                        env=plan.env,
                        out_fd=out_fd,
                        pass_fds=(*plan.pass_fds, status_w),
                        grace=limits.grace,
                    )
                home.append(Path(tempfile.mkdtemp(prefix=".code-run-home-", dir=ctx.run_dir)))
                return gateway.start_command(
                    list(plan.command),
                    env=_unsandboxed_env(plan, home[0]),
                    out_fd=out_fd,
                    cwd=plan.workdir,
                    supervised=True,
                    limits=True,
                    grace=limits.grace,
                )
            except gateway.CommandUnsupported:
                raise ReviewRunError("internal", "the gateway cannot start a command") from None
            except (gateway.GatewayError, ValueError, OSError):
                raise _StartFailed("sandbox_failed" if sandboxed else "throwaway_failed") from None
        finally:
            if status_w >= 0:
                os.close(status_w)
                status_w = -1

    try:
        if sandboxed and not seatbelt:
            status_r, status_w = os.pipe()
            os.set_blocking(status_r, False)
        try:
            outcome = monitor(
                start,
                out_fd,
                plan.workdir,
                limits,
                base=base,
                status_fd=status_r if sandboxed and not seatbelt else None,
                on_started=ctx.started,
            )
        except _StartFailed as failed:
            return CodeRunInput.skipped(failed.reason)
        if not outcome.started or outcome.exit is None:
            return CodeRunInput.skipped("sandbox_failed")  # bwrap ended before the command
        if not outcome.ran and outcome.stop_reason is None:
            # the child was made but bwrap never reached the exec (a mount, chdir or exec failure)
            return CodeRunInput.skipped("sandbox_failed")
        raw = _read_output(out_fd, outcome.size, limits.max_output_bytes + _slack(values))
        kept = outcome.exit.incomplete is not None
        if (
            seatbelt
            and not kept  # an incomplete end is reported as such, whatever the command printed
            and outcome.exit.code == SANDBOX_EXEC_FAILED
            and raw.startswith(b"sandbox-exec:")
        ):
            # the profile was not applied (exit 71, its own message): the command never ran. A
            # command can forge this, which only turns its own result into a skip.
            return CodeRunInput.skipped("sandbox_failed")
        return _finish(ctx, plan, limits, outcome, raw, values)
    finally:
        for fd in (out_fd, status_r, status_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if not kept:
            for path in home:
                shutil.rmtree(path, ignore_errors=True)


def _common_prefix(a: str, b: str) -> int:
    """The length of the longest common prefix, compared in blocks (linear, no per-char loop over
    equal text)."""
    block, n = 65536, min(len(a), len(b))
    i = 0
    while i < n and a[i : i + block] == b[i : i + block]:
        i += block
    i = min(i, n)
    if i >= n:
        return n
    while i < n and a[i] == b[i]:
        i += 1
    return i


def _cut_to_cap(text: str, cap: int) -> str:
    """``text`` cut to at most ``cap`` UTF-8 bytes, on a character boundary and never inside a
    ``<U+XXXX>`` marker or a ``<redacted>`` token (the cut backs up to its start)."""
    raw = text.encode("utf-8", "surrogatepass")
    if len(raw) <= cap:
        return text
    n = len(raw[:cap].decode("utf-8", "ignore"))
    span = _marker_span(text, n)
    if span is not None:
        n = span[0]
    token = text.rfind(REDACTED, max(0, n - len(REDACTED) + 1), n + len(REDACTED) - 1)
    if token != -1 and token < n < token + len(REDACTED):
        n = token
    return text[:n]


def _stored(raw: bytes, cap: int, values: list[str]) -> tuple[str, bool]:
    """The stored text and whether any cut shortened it (``output_text`` explains the cuts)."""
    full = redact(sanitize(raw), values)
    cut = False
    if len(raw) > cap:
        head = redact(sanitize(raw[:cap]), values)
        n = _common_prefix(full, head)
        token = full.rfind(REDACTED, max(0, n - len(REDACTED) + 1), n + len(REDACTED) - 1)
        if token != -1 and token < n < token + len(REDACTED):
            n = token
        full = full[:n]
        cut = True
    bounded = _cut_to_cap(full, cap)
    return bounded, cut or len(bounded) < len(full)


def output_text(raw: bytes, cap: int, values: list[str]) -> str:
    """The sanitized, redacted text of ``raw`` (which may hold bytes past ``cap``, see
    ``_slack``). Past the cap the text is cut where it equals the text of the first ``cap``
    bytes alone: the redaction saw the bytes after the cap, so a secret that straddles it is
    gone whole, and the cut is never inside a character or a ``<redacted>`` token. Last, the
    text is cut to at most ``cap`` UTF-8 bytes (the sanitizer expands control bytes up to 11
    times), on a character boundary and never inside a ``<U+XXXX>`` marker or a ``<redacted>``
    token; redaction is final by then, so that cut cannot split a secret."""
    return _stored(raw, cap, values)[0]


def _finish(
    ctx: RunContext,
    plan: sandbox.SandboxPlan,
    limits: Limits,
    outcome: Outcome,
    raw: bytes,
    values: list[str],
) -> CodeRunInput:
    assert outcome.exit is not None
    cap = limits.max_output_bytes
    # An incomplete end (supervisor lost, descendants leaked) is no clean command result: neither
    # an exit code nor a signal (a lost supervisor's own signal is not the command's). It is
    # recorded as the closed ``incomplete`` field of code-run.json and as a trusted prompt line.
    incomplete = outcome.exit.incomplete
    if incomplete is not None:
        ctx.log(incomplete, f"the code run ended incomplete: {incomplete}")
    exit_code = None if incomplete else outcome.exit.code
    sig = None if incomplete or outcome.exit.signal is None else signal_name(outcome.exit.signal)
    timed_out = outcome.stop_reason == "timeout"
    text, cut = _stored(raw, cap, values)
    truncated = outcome.size > cap or cut
    sha = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    ok = outcome.exit.incomplete is None and run_ok(exit_code, sig, timed_out)
    doc: dict[str, Any] = {
        "status": "ok" if ok else "failed",
        "reason": None,
        "exit_code": exit_code,
        "signal": sig,
        "timed_out": timed_out,
        "truncated": truncated,
        "bytes": min(len(raw), cap),
        "duration_ms": outcome.duration_ms,
        "sandbox": plan.decision.mode,
        "output_sha256": sha,
    }
    if incomplete is not None:
        doc["incomplete"] = incomplete
    write_private_file(ctx.run_dir / CODE_RUN_TEXT_NAME, text.encode("utf-8", "surrogatepass"))
    write_code_run_file(ctx.run_dir, doc)
    return CodeRunInput.ran(
        output=text,
        exit_code=exit_code,
        signal=sig,
        timed_out=timed_out,
        truncated=truncated,
        duration_ms=outcome.duration_ms,
        incomplete=incomplete,
    )


__all__ = [
    "LIMITS",
    "Limits",
    "Outcome",
    "limit_options",
    "limits_of",
    "monitor",
    "output_text",
    "run_in_throwaway",
]

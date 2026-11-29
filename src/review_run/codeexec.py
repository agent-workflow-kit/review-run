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
  descendants).
* ``bwrap --json-status-fd`` tells whether the command ever started: a ``bwrap`` that ends without
  reporting a child is ``skipped(sandbox_failed)`` and its output is dropped (it holds host text).
  The status is a hint only; the command can reach the descriptor but gains nothing by forging it.
* A non-zero exit, a signal, a timeout or truncation is a result, never an error. A signal or an
  error in the monitor ends the command first (SIGKILL, no grace) and then propagates.

The output is sanitized and redacted here (``sanitizer``) and stored as ``code-run.txt`` with
``code-run.json``. TODO(#35): the output descriptor and the final file formats.
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import signal
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import gateway, sandbox, signals
from .coderun import RunContext, skipped_doc, write_code_run_file
from .durations import DurationError, parse_duration
from .errors import ReviewRunError
from .fsmodes import write_private_file
from .prompt import CodeRunInput
from .sanitizer import redact, sanitize

CODE_RUN_TEXT_NAME: Final = "code-run.txt"
RAW_NAME: Final = ".code-run.raw"  # unlinked as soon as it is open
GRACE: Final = 5.0  # seconds from SIGTERM to SIGKILL
POLL: Final = 0.2
DEFAULT_TIMEOUT: Final = 300.0
DEFAULT_MAX_OUTPUT: Final = 1024 * 1024
DEFAULT_MAX_WORKSPACE: Final = 2 * 1024**3
MAX_INODES_LOST: Final = 1_000_000
_STATUS_MAX: Final = 4096

#: ``prlimit`` options, in front of ``--`` and the command (soft and hard value both set).
LIMIT_OPTIONS: Final = (
    "--core=0",
    f"--fsize={256 * 1024 * 1024}",
    "--nofile=1024",
    "--nproc=2000",
    "--",
)
PRLIMIT_PATHS: Final = ("/usr/bin/prlimit", "/bin/prlimit")


def limit_wrapper(exists: Callable[[str], bool] = os.path.exists) -> tuple[str, ...] | None:
    """The command that sets the limits and runs the rest of the argv, or None without prlimit."""
    for path in PRLIMIT_PATHS:
        if exists(path):
            return (path, *LIMIT_OPTIONS)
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
        number("max_output_bytes", DEFAULT_MAX_OUTPUT),
        number("max_workspace_bytes", DEFAULT_MAX_WORKSPACE),
        poll=POLL,
        grace=GRACE,
    )


@dataclass
class Outcome:
    started: bool  # the command was started (always true unsandboxed)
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
    except (BlockingIOError, InterruptedError):
        pass
    except OSError:
        pass
    return buf


def _child_seen(buf: bytes) -> bool:
    return b'"child-pid"' in buf


def monitor(
    handle: gateway.CommandHandle,
    out_fd: int,
    workdir: str,
    limits: Limits,
    *,
    status_fd: int | None = None,
    on_started: Callable[[], None] = lambda: None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Outcome:
    """Poll ``handle`` until it ends or a limit does; end it then. A signal or any error ends the
    command at once (SIGKILL) before it propagates. ``status_fd`` is the read end of bwrap's
    ``--json-status-fd`` pipe; ``on_started`` is called once, when the command is known to run."""
    began = clock()
    base = _free(workdir)
    started = status_fd is None
    seen = b""
    reason: str | None = None
    result: gateway.CommandExit | None = None
    try:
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
            elif base is not None and (cur := _free(workdir)) is not None:
                if base[0] - cur[0] > limits.max_workspace_bytes:
                    reason = "workspace"
                elif base[1] - cur[1] > limits.max_inodes_lost:
                    reason = "inodes"
            if reason is not None:
                result = handle.stop(limits.grace)
                break
            sleep(limits.poll)
        if status_fd is not None and not started:  # the last words of bwrap
            seen = _read_status(status_fd, seen)
            started = _child_seen(seen)
            if started:
                on_started()
    except BaseException as exc:
        with signals.deferred(raise_on_exit=False):
            if isinstance(exc, signals.SignalExit):
                signals.notify(exc)
            handle.stop(0.0)
        raise
    return Outcome(
        started,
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


def _read_output(fd: int, size: int, cap: int) -> bytes:
    """The first ``min(size, cap)`` bytes, through the descriptor only."""
    want = min(size, cap)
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


def run_in_throwaway(ctx: RunContext) -> CodeRunInput:
    """The ``CodeRunner`` of the flow. Returns ``ran`` (output sanitized and redacted, files
    written) or ``skipped``; never raises for what the command does."""
    plan = ctx.sandbox
    if plan is None:  # no profile was prepared: never run anything unsandboxed by accident
        return CodeRunInput.skipped("sandbox_unavailable")
    wrapper = limit_wrapper()
    if plan.argv is not None and wrapper is None:  # the limits cannot be set: nothing runs
        return CodeRunInput.skipped("sandbox_unavailable")
    limits = limits_of(ctx.config)
    out_fd = _open_output(ctx.run_dir)
    status_r = status_w = -1
    home: Path | None = None
    try:
        try:
            if plan.argv is not None:
                status_r, status_w = os.pipe()
                os.set_blocking(status_r, False)
                assert wrapper is not None
                handle = gateway.start_command(
                    sandboxed_argv(plan, status_w, wrapper),
                    env=plan.env,
                    out_fd=out_fd,
                    pass_fds=(*plan.pass_fds, status_w),
                )
                monitor_status: int | None = status_r
            else:
                home = Path(tempfile.mkdtemp(prefix=".code-run-home-", dir=ctx.run_dir))
                handle = gateway.start_command(
                    list(plan.command),
                    env=_unsandboxed_env(plan, home),
                    out_fd=out_fd,
                    cwd=plan.workdir,
                    supervised=True,
                    limits=True,
                )
                monitor_status = None
        except (gateway.GatewayError, ValueError, OSError):
            return CodeRunInput.skipped(
                "sandbox_failed" if plan.argv is not None else "throwaway_failed"
            )
        finally:
            if status_w >= 0:
                os.close(status_w)
                status_w = -1
        outcome = monitor(
            handle,
            out_fd,
            plan.workdir,
            limits,
            status_fd=monitor_status,
            on_started=ctx.started,
        )
        if not outcome.started or outcome.exit is None:
            return CodeRunInput.skipped("sandbox_failed")  # bwrap ended before the command
        raw = _read_output(out_fd, outcome.size, limits.max_output_bytes)
        return _finish(ctx, plan, limits, outcome, raw)
    finally:
        for fd in (out_fd, status_r, status_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if home is not None:
            shutil.rmtree(home, ignore_errors=True)


def _finish(
    ctx: RunContext,
    plan: sandbox.SandboxPlan,
    limits: Limits,
    outcome: Outcome,
    raw: bytes,
) -> CodeRunInput:
    assert outcome.exit is not None
    exit_code = outcome.exit.code
    sig = None if outcome.exit.signal is None else signal_name(outcome.exit.signal)
    timed_out = outcome.stop_reason == "timeout"
    truncated = outcome.size > limits.max_output_bytes
    host = os.environ if ctx.host_env is None else ctx.host_env
    text = redact(sanitize(raw, budget=limits.max_output_bytes), list(host.values()))
    sha = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    ok = exit_code == 0 and sig is None and not timed_out
    doc: dict[str, Any] = {
        **skipped_doc("sandbox_unavailable"),
        "status": "ok" if ok else "failed",
        "reason": None,
        "exit_code": exit_code,
        "signal": sig,
        "timed_out": timed_out,
        "truncated": truncated,
        "bytes": len(raw),
        "duration_ms": outcome.duration_ms,
        "sandbox": plan.decision.mode,
        "output_sha256": sha,
    }
    write_private_file(ctx.run_dir / CODE_RUN_TEXT_NAME, text.encode("utf-8", "surrogatepass"))
    write_code_run_file(ctx.run_dir, doc)
    return CodeRunInput.ran(
        output=text,
        exit_code=exit_code,
        signal=sig,
        timed_out=timed_out,
        truncated=truncated,
        duration_ms=outcome.duration_ms,
    )


__all__ = ["LIMIT_OPTIONS", "Limits", "Outcome", "limits_of", "monitor", "run_in_throwaway"]

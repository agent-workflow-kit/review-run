"""Gateway for review-run: the single boundary for subprocess and HTTP calls.

Every call to an external program (sibling awkit tools, git, gh, glab, claude, bwrap, ...) goes
through this module, so tests can substitute fakes. No other module imports ``subprocess`` or
starts a process (``tests/test_import_boundary.py`` enforces it).

Rules:

* Commands are argv lists, never a shell. Untrusted or agent-generated text goes through
  ``stdin`` or files, never through argv or env.
* Every call has a required, finite, positive ``timeout`` (seconds); a call without one raises.
* The child runs in its own session and process group. When it times out, or prints more than
  ``MAX_OUTPUT`` bytes on one stream, exactly that process group (created here, its id captured
  at launch while the leader is still unreaped) gets SIGKILL and the call raises. Nothing is ever
  killed by name or pattern.
* ``term_grace`` (default 0: none) adds a SIGTERM to the group first; the group gets SIGKILL when
  the leader has exited or the grace has passed, whichever comes first.
* ``spawn_detached`` starts a child that is not waited for: no output pipes, its stdin an unlinked
  private file, its own session and group. A small supervisor process (``sys.executable -I``, no
  dependency) leads that group and runs the program in it, so the timeout is enforced after this
  process has exited: SIGTERM to the group, ``term_grace``, SIGKILL. A program that exits leaving
  background descendants gives those no timeout once the supervisor has seen it exit.
* While ``run`` waits in the main thread, SIGTERM and SIGHUP (when still at their default action)
  end the child's group and then exit this process (143, 130), so a signalled review-run does not
  orphan a running hook; the previous handlers are restored afterwards. Under the command's own
  guard (``signals``, installed by ``cli`` for ``run``, ``resume`` and ``wait``) that fallback is
  not installed: the guard's handler raises ``SignalExit``, the group is ended in the same
  ``BaseException`` path, and ``Popen`` and the group's cleanup are deferred sections (a signal
  between ``fork`` and the return of ``Popen`` ends the child's group too). Before the child is
  ended the guard's ``on_exit`` callback runs (the runner records the cancellation first). A call
  with ``signal_stop`` stops the child differently on that path: its sig to the exact PID of the
  leader, never the group; after SIGTERM at most ``grace`` is waited and a child still alive is
  left running (no SIGKILL). A timeout or an overflow keeps the group kill and ignores it.
* Output is decoded explicitly as UTF-8 with ``surrogateescape``, never through the locale;
  ``stdin`` is encoded the same way (unencodable or over ``MAX_OUTPUT`` bytes: ``GatewayError``).
* A normal exit kills nothing: group members that outlive the leader keep running, and their later
  output is dropped (what is buffered when the leader exits is kept, up to the cap). A member that
  calls ``setsid`` leaves the group and escapes the timeout kill.
* A bare program name is looked up on the ``PATH`` of the ``env`` argument when one is given, else
  on ours.

* ``start_command`` (the code run, issue #34) starts one long-running command whose stdout and
  stderr are one descriptor the caller opened, and hands back a ``CommandHandle`` the caller polls
  and stops. Two kinds: a sandboxed one (``bwrap`` is the leader, with no session or group of
  its own: its ``--new-session`` ``setsid`` runs in the cloned child; stopped by its exact PID,
  its pid namespace ends the rest) and a supervised one (a small supervisor, a subreaper in its
  own session and group, runs the command and ends exactly its descendants, verified by PID and
  start time).
  Descriptors in ``pass_fds`` reach the child at the same numbers.

Seam for fakes: ``Gateway`` is a ``Protocol``. Code calls ``gateway.run(...)`` (the module
function, which uses the current gateway) or takes a ``Gateway`` argument. Tests install a fake
with ``set_gateway``; ``tests/fake_gateway.py`` has the recording ``FakeGateway``.
"""

from __future__ import annotations

import json
import math
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

from . import signals

#: At most this many bytes are kept per stream; one more byte kills the child.
MAX_OUTPUT = 8 * 1024 * 1024
#: The most a call may raise its per-stream cap to (``max_output_bytes``); above it is a
#: programming error (``ValueError``).
MAX_OUTPUT_HARD = 64 * 1024 * 1024
_CHUNK = 64 * 1024
_DRAIN_BUDGET = 1024 * 1024  # most bytes taken per stream after the leader exited
_POLL = 0.2  # seconds between checks whether the child exited while its pipes stay open


class GatewayError(Exception):
    """A call failed before or while running. ``lower_code`` is a closed code for envelopes
    (``failure.lower_code``); the exception text is trusted (argv0 and numbers only)."""

    lower_code = "failed"


class CommandUnsupported(GatewayError):
    """The installed gateway has no ``start_command``: an internal error, never a skip."""


class CallTimeout(GatewayError):
    """The call exceeded its timeout and its process group was killed."""

    lower_code = "timeout"


class ToolMissing(GatewayError):
    """The program is not on ``PATH`` or not executable."""

    lower_code = "tool_missing"


class OutputTooLarge(GatewayError):
    """The program printed more than the call's per-stream cap (default ``MAX_OUTPUT``) on one
    stream and was killed. ``stream`` names it (``stdout`` or ``stderr``) when known."""

    lower_code = "output_too_large"

    def __init__(self, message: str = "", stream: str | None = None) -> None:
        super().__init__(message)
        self.stream = stream


@dataclass(frozen=True)
class CompletedRun:
    """The result of one call. A negative ``returncode`` is a signal number."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


def decode(data: bytes) -> str:
    """Decode subprocess output explicitly; never through the locale."""
    return data.decode("utf-8", errors="surrogateescape")


def _check_text(value: object, what: str) -> str:
    if not isinstance(value, str) or "\0" in value:
        raise ValueError(f"{what} must be a string without NUL")
    return value


def output_cap(max_output_bytes: int | None) -> int:
    """The per-stream cap of one call: ``MAX_OUTPUT`` unless a valid ``max_output_bytes`` is
    given (``ValueError`` below 1, above ``MAX_OUTPUT_HARD`` or not an integer)."""
    if max_output_bytes is None:
        return MAX_OUTPUT
    if isinstance(max_output_bytes, bool) or not isinstance(max_output_bytes, int):
        raise ValueError("max_output_bytes must be an integer")
    if not 1 <= max_output_bytes <= MAX_OUTPUT_HARD:
        raise ValueError(f"max_output_bytes must be from 1 to {MAX_OUTPUT_HARD}")
    return max_output_bytes


def check_call(
    argv: Sequence[str],
    timeout: float,
    *,
    stdin: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    term_grace: float = 0.0,
    max_output_bytes: int | None = None,
) -> bytes | None:
    """Validate one call's arguments (shared by every gateway implementation, run first).

    Programming errors raise ``ValueError``. ``stdin`` that cannot be encoded (``surrogateescape``
    UTF-8) or is longer than ``MAX_OUTPUT`` bytes raises ``GatewayError`` without the text. Returns
    the encoded ``stdin`` (``None`` when there is none). ``max_output_bytes`` (``None`` for
    ``MAX_OUTPUT``) must be an integer from 1 to ``MAX_OUTPUT_HARD``.
    """
    output_cap(max_output_bytes)
    if not isinstance(argv, (list, tuple)) or not argv:
        raise ValueError("argv must be a non-empty list of strings")
    if not all(isinstance(a, str) and "\0" not in a for a in argv) or not argv[0]:
        raise ValueError("argv items must be strings without NUL and argv[0] must not be empty")
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("timeout must be a finite number of seconds above zero")
    if (
        isinstance(term_grace, bool)
        or not isinstance(term_grace, (int, float))
        or not math.isfinite(term_grace)
        or term_grace < 0
    ):
        raise ValueError("term_grace must be a finite number of seconds, zero or more")
    if cwd is not None:
        _check_text(cwd, "cwd")
    if env is not None:
        if not isinstance(env, Mapping):
            raise ValueError("env must be a mapping of strings")
        for name, value in env.items():
            _check_text(name, "an env name")
            if not name or "=" in name:
                raise ValueError("an env name must not be empty or contain '='")
            _check_text(value, "an env value")
    if stdin is None:
        return None
    if not isinstance(stdin, str):
        raise ValueError("stdin must be a string or None")
    try:
        data = stdin.encode("utf-8", errors="surrogateescape")
    except UnicodeEncodeError:
        raise GatewayError("stdin cannot be encoded as UTF-8") from None
    if len(data) > MAX_OUTPUT:
        raise GatewayError(f"stdin is longer than {MAX_OUTPUT} bytes")
    return data


@dataclass(frozen=True)
class SignalStop:
    """How a call's child is stopped when the command itself is signaled (``signals.SignalExit``
    unwinds through the call), instead of the group kill of a failure or timeout: ``sig`` goes to
    the child's exact PID, never its group. For SIGTERM the call waits at most ``grace`` seconds
    for the child to exit; a child that is still alive after it is left alone (no SIGKILL)."""

    sig: int = signal.SIGKILL
    grace: float = 0.0


class Gateway(Protocol):
    """Everything review-run needs from the operating system."""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        term_grace: float = 0.0,
        on_start: Callable[[int], None] | None = None,
        max_output_bytes: int | None = None,
    ) -> CompletedRun:
        """Run ``argv`` without a shell and capture its output.

        ``max_output_bytes`` replaces the per-stream cap ``MAX_OUTPUT`` for this call (1 to
        ``MAX_OUTPUT_HARD``); one byte more on a stream raises ``OutputTooLarge``.

        ``env`` is the child's complete environment (``None`` inherits ours). ``on_start`` is
        called with the child's PID as soon as the process exists (before any output is read);
        an exception from it ends the child's group like any other failure. Raises
        ``CallTimeout``, ``ToolMissing``, ``OutputTooLarge`` or ``GatewayError``; a non-zero
        exit is returned, not raised.
        """
        ...

    def spawn_detached(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        term_grace: float = 0.0,
    ) -> DetachedHandle:
        """Start ``argv`` without waiting; a supervisor process ends its group at ``timeout``."""
        ...


@dataclass(frozen=True)
class CommandExit:
    """How a started command ended: ``code`` (its exit status) or ``signal`` (the signal that
    ended it), never both. ``incomplete`` is set when the end is not a clean command result:
    ``supervisor_lost`` (the supervisor ended without its final status, so ``code`` and ``signal``
    are the supervisor's, never the command's; the command dies with its supervisor) or
    ``leaked`` (the supervisor could not end every descendant of the command)."""

    code: int | None = None
    signal: int | None = None
    incomplete: str | None = None


@runtime_checkable
class CommandGateway(Protocol):
    """The part of a gateway that starts the code run's command (a gateway written before it
    need not have it: ``start_command`` raises ``CommandUnsupported`` for one that has not)."""

    def start_command(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        out_fd: int,
        cwd: str | None = None,
        pass_fds: Sequence[int] = (),
        supervised: bool = False,
        limits: bool = False,
        grace: float = 5.0,
        own_session: bool = False,
    ) -> CommandHandle:
        """Start ``argv`` with ``env`` as its complete environment, stdin ``/dev/null`` and
        stdout and stderr ``out_fd``. ``supervised`` runs it under the subreaper supervisor (the
        unsandboxed code run; ``limits`` lowers its ``RLIMIT_FSIZE``, ``RLIMIT_NOFILE`` and
        ``RLIMIT_CORE`` there; ``grace`` is the supervisor's SIGTERM-to-SIGKILL time;
        ``own_session`` (the macOS supervisor only; the Linux one ignores it) starts the command
        in a session of its own, so that the supervisor and the runner are processes "other" than
        its own);
        otherwise ``argv[0]`` leads and is stopped by its exact PID."""
        ...


class CommandHandle(Protocol):
    """A command started by ``start_command``. The leader stays unreaped until ``poll`` returns
    its end (or ``stop`` returns), so its PID cannot be reused while the handle is in use."""

    pid: int

    def poll(self) -> CommandExit | None:
        """``None`` while running; else how it ended (the leader is reaped, and for a supervised
        command every process it left behind is gone)."""
        ...

    def stop(self, grace: float) -> CommandExit:
        """End the command: SIGTERM, then SIGKILL after ``grace`` seconds (SIGKILL at once for
        ``0``); returns when the leader is reaped."""
        ...


class DetachedHandle(Protocol):
    """A detached child: the PID (group id) of its supervisor and a way to wait for it."""

    pid: int

    def join(self, timeout: float | None = None) -> bool:
        """Wait until the supervisor has exited (the child exited or was ended); ``False`` when
        still running."""
        ...


def _stop_pid(proc: subprocess.Popen[bytes], stop: SignalStop) -> None:
    """The signal path of a call: ``stop.sig`` to the leader's exact PID (unreaped, so the PID
    cannot be reused). SIGKILL is followed by the reap; SIGTERM by a wait of at most ``stop.grace``
    for the leader, which is reaped when it exited and left alone (alive, unreaped) otherwise."""
    if proc.returncode is not None:
        return
    try:
        os.kill(proc.pid, stop.sig)
    except ProcessLookupError:
        pass
    if stop.sig == signal.SIGKILL:
        proc.wait()
        return
    end = time.monotonic() + stop.grace
    while not _leader_exited(proc):
        if time.monotonic() >= end:
            return
        time.sleep(0.02)
    proc.wait()


_PLATFORM = sys.platform


def _killpg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        # macOS answers EPERM, not ESRCH, for a group whose only member is the unreaped zombie
        # leader: nothing is left to signal. Anywhere else EPERM is a real refusal and propagates.
        if _PLATFORM != "darwin":
            raise


def _kill_group(pgid: int) -> None:
    _killpg(pgid, signal.SIGKILL)


def _end_group(proc: subprocess.Popen[bytes], pgid: int, grace: float) -> None:
    """End the group this module created (leader unreaped, so ``pgid`` cannot be reused): SIGTERM
    and a wait of at most ``grace`` for the leader when ``grace`` is set, then SIGKILL for every
    member, then reap the leader."""
    if proc.returncode is None:
        if grace > 0:
            _killpg(pgid, signal.SIGTERM)
            end = time.monotonic() + grace
            while time.monotonic() < end and not _leader_exited(proc):
                time.sleep(0.02)
        _kill_group(pgid)
        proc.kill()
    proc.wait()


class _Detached:
    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self.pid = proc.pid
        self._proc = proc

    def join(self, timeout: float | None = None) -> bool:
        try:
            self._proc.wait(timeout)
        except subprocess.TimeoutExpired:
            return False
        return True


# The supervisor of a detached child. It leads the group (the caller starts it with a new
# session), runs the program in that group and, at the timeout, ends the whole group: SIGTERM, a
# grace, SIGKILL. Its own SIGTERM handler does nothing, so the group-wide SIGTERM does not stop
# it (a handler, unlike SIG_IGN, is reset by exec in the program). Arguments: timeout, grace, argv.
_SUPERVISOR = """
import os, signal, subprocess, sys
timeout, grace = float(sys.argv[1]), float(sys.argv[2])
signal.signal(signal.SIGTERM, lambda *_: None)
try:
    child = subprocess.Popen(sys.argv[3:])
except OSError:
    os._exit(127)
try:
    code = child.wait(timeout=timeout)
except subprocess.TimeoutExpired:
    group = os.getpgrp()
    if grace > 0:
        os.killpg(group, signal.SIGTERM)
        try:
            child.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
    os.killpg(group, signal.SIGKILL)
    os._exit(1)
os._exit(code if 0 <= code < 256 else 1)
"""


def resolve_program(name: str, path: str | None) -> str | None:
    """The absolute path of the bare program ``name`` on ``path`` (``None``: ``os.defpath``), or
    ``None``. The one lookup of every tool (issue #99): empty, ``.`` and every other
    non-absolute component is skipped, so the current directory is never searched; the first
    directory holding an executable regular file wins. The directory entry is returned as found
    (a symlink is not resolved). A name with a ``/`` or a NUL is not a bare name: ``None``."""
    if not name or "/" in name or "\0" in name:
        return None
    for directory in (os.defpath if path is None else path).split(os.pathsep):
        if not os.path.isabs(directory):
            continue
        candidate = os.path.join(directory, name)
        try:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        except ValueError:
            continue
    return None


def _clean_env(env: Mapping[str, str] | None) -> Mapping[str, str] | None:
    """``env`` for a child, with the non-absolute components of its ``PATH`` dropped (``os.defpath``
    when none is left: an empty ``PATH`` would mean the current directory to the child). ``None``
    (inherit ours) becomes our environment when our ``PATH`` needs that. Otherwise unchanged."""
    source = os.environ if env is None else env
    path = source.get("PATH")
    if path is None or all(os.path.isabs(p) for p in path.split(os.pathsep)):
        return env
    kept = [p for p in path.split(os.pathsep) if os.path.isabs(p)]
    cleaned = dict(source)
    cleaned["PATH"] = os.pathsep.join(kept) if kept else os.defpath
    return cleaned


def _program_path(env: Mapping[str, str] | None) -> str | None:
    return (os.environ if env is None else env).get("PATH")


def _find_program(argv0: str, env: Mapping[str, str] | None, cwd: str | None = None) -> str | None:
    """The program to start: a bare name resolved on the ``PATH`` of ``env`` (else ours) to an
    absolute path; a name with a ``/`` is the caller's explicit path (a relative one is
    resolved by the child against its working directory). ``None``: not found."""
    if "/" in argv0:
        path = os.path.join(cwd, argv0) if cwd is not None else argv0
        return argv0 if os.path.isfile(path) and os.access(path, os.X_OK) else None
    return resolve_program(argv0, _program_path(env))


@contextmanager
def _ending_signals() -> Iterator[Callable[[], None]]:
    """While a child is awaited in the main thread, SIGTERM and SIGHUP (still at their default
    action) raise ``SystemExit`` (143, 130), so the ``BaseException`` path of ``run`` ends the
    child's group. The yielded callable turns the handlers into no-ops, so a further signal cannot
    interrupt the cleanup that ends the group. Previous handlers come back afterwards; off the
    main thread this does nothing."""
    installed: dict[int, object] = {}
    if threading.current_thread() is threading.main_thread():

        def make(code: int) -> object:
            def handler(_signum: int, _frame: object) -> None:
                raise SystemExit(code)

            return handler

        for sig, code in ((signal.SIGTERM, 143), (signal.SIGHUP, 130)):
            try:
                if signal.getsignal(sig) == signal.SIG_DFL:
                    installed[sig] = signal.signal(sig, make(code))  # type: ignore[arg-type]
            except (ValueError, OSError):
                pass

    def quiesce() -> None:
        for sig in installed:
            try:
                signal.signal(sig, lambda _signum, _frame: None)
            except (ValueError, OSError):
                pass

    try:
        yield quiesce
    finally:
        for sig, previous in installed.items():
            try:
                signal.signal(sig, previous)  # type: ignore[arg-type]
            except (ValueError, OSError):
                pass


def _leader_exited(proc: subprocess.Popen[bytes]) -> bool:
    """Whether the leader has exited, without reaping it where the OS allows (it stays a zombie,
    so its PID, our group id, cannot be reused until ``proc.wait()``)."""
    if hasattr(os, "waitid"):
        try:
            return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
        except ChildProcessError:
            return True
    return proc.poll() is not None  # no waitid (macOS): reaped at detection; nothing raises later


class SystemGateway:
    """The real implementation."""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        term_grace: float = 0.0,
        on_start: Callable[[int], None] | None = None,
        signal_stop: SignalStop | None = None,
        max_output_bytes: int | None = None,
    ) -> CompletedRun:
        data = check_call(
            argv,
            timeout,
            stdin=stdin,
            env=env,
            cwd=cwd,
            term_grace=term_grace,
            max_output_bytes=max_output_bytes,
        )
        cap = output_cap(max_output_bytes)
        args = list(argv)
        if cwd is not None and not os.path.isdir(cwd):
            raise GatewayError("working directory missing")
        found = _find_program(args[0], env, cwd)
        if found is None:
            raise ToolMissing(f"cannot execute {os.path.basename(args[0])!r}")
        args[0] = found
        env = _clean_env(env)
        proc: subprocess.Popen[bytes] | None = None
        started = False
        # The handlers stay installed from before the start until the group has been ended.
        with _ending_signals() as quiesce:
            try:
                try:
                    # A signal between fork and the return of Popen would lose the child's group:
                    # it waits for the end of the section and is raised with ``proc`` set.
                    with signals.deferred():
                        proc = subprocess.Popen(
                            args,
                            # Without input the child gets /dev/null, never our own stdin.
                            stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            env=None if env is None else dict(env),
                            cwd=cwd,
                            start_new_session=True,
                        )
                except OSError as exc:
                    if cwd is not None and exc.filename == cwd:  # the directory, not the program
                        raise GatewayError("working directory unusable") from exc
                    if isinstance(exc, (FileNotFoundError, PermissionError, NotADirectoryError)):
                        raise ToolMissing(f"cannot execute {os.path.basename(args[0])!r}") from exc
                    raise GatewayError(
                        f"cannot start {os.path.basename(args[0])!r}: errno {exc.errno}"
                    ) from exc
                if on_start is not None:
                    started = True
                    on_start(proc.pid)
                out, err = _communicate(proc, data, timeout, cap)
                result = proc
            except BaseException as exc:
                # Timeout, overflow, interrupt or any failure: end exactly the group we created,
                # first, and reap after, so a member alive when the leader exits is still killed.
                # The leader is unreaped here (the success path never raises after reaping), so
                # its PID, our group id, cannot have been reused. Further signals are ignored
                # until the group is gone.
                quiesce()
                if proc is not None:
                    with signals.deferred():  # a signal during the cleanup waits for its end
                        if isinstance(exc, signals.SignalExit):
                            if on_start is not None and not started:  # the signal came first
                                try:
                                    on_start(proc.pid)
                                except Exception:  # noqa: BLE001 - the child is ended anyway
                                    pass
                            # The owner records the cancellation before the child is stopped.
                            signals.notify(exc)
                            if signal_stop is not None:
                                _stop_pid(proc, signal_stop)
                            else:
                                _end_group(proc, proc.pid, term_grace)
                        else:
                            _end_group(proc, proc.pid, term_grace)
                raise
            finally:
                if proc is not None:
                    for stream in (proc.stdin, proc.stdout, proc.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except OSError:
                                pass
        return CompletedRun(tuple(args), result.returncode, decode(out), decode(err))

    def spawn_detached(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        term_grace: float = 0.0,
    ) -> DetachedHandle:
        data = check_call(argv, timeout, stdin=stdin, env=env, cwd=cwd, term_grace=term_grace)
        args = list(argv)
        if cwd is not None and not os.path.isdir(cwd):
            raise GatewayError("working directory missing")
        found = _find_program(args[0], env, cwd)
        if found is None:
            raise ToolMissing(f"cannot execute {os.path.basename(args[0])!r}")
        args[0] = found
        env = _clean_env(env)
        supervisor = [sys.executable, "-I", "-c", _SUPERVISOR, repr(float(timeout)),
                      repr(float(term_grace)), *args]  # fmt: skip
        # The child's stdin: an unlinked private file (no pipe to feed, nothing to clean up).
        try:
            feed = tempfile.TemporaryFile()
        except OSError as exc:
            raise GatewayError(f"cannot create the stdin file: errno {exc.errno}") from exc
        with feed:
            try:
                if data:
                    feed.write(data)
                    feed.flush()
                feed.seek(0)
            except OSError as exc:
                raise GatewayError(f"cannot write the stdin file: errno {exc.errno}") from exc
            try:
                proc = subprocess.Popen(
                    supervisor,
                    stdin=feed,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=None if env is None else dict(env),
                    cwd=cwd,
                    start_new_session=True,
                )
            except OSError as exc:
                if cwd is not None and exc.filename == cwd:
                    raise GatewayError("working directory unusable") from exc
                raise GatewayError(
                    f"cannot start {os.path.basename(args[0])!r}: errno {exc.errno}"
                ) from exc
        return _Detached(proc)

    def start_command(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        out_fd: int,
        cwd: str | None = None,
        pass_fds: Sequence[int] = (),
        supervised: bool = False,
        limits: bool = False,
        grace: float = 5.0,
        own_session: bool = False,
    ) -> CommandHandle:
        return _start_command(
            argv,
            env=env,
            out_fd=out_fd,
            cwd=cwd,
            pass_fds=pass_fds,
            supervised=supervised,
            limits=limits,
            grace=grace,
            own_session=own_session,
        )


def _communicate(
    proc: subprocess.Popen[bytes], data: bytes | None, timeout: float, cap: int = MAX_OUTPUT
) -> tuple[bytes, bytes]:
    """Feed ``data``; collect stdout and stderr with a per-stream cap and a deadline.

    When the leader exits, what is already buffered in the pipes is drained once (bounded by
    _DRAIN_BUDGET; more than the cap raises OutputTooLarge, as it does while the leader runs) and
    no EOF is awaited, so a group member that inherited the pipes cannot hold the call past the
    leader's exit.
    """
    deadline = time.monotonic() + timeout
    assert proc.stdout is not None and proc.stderr is not None
    chunks: dict[int, list[bytes]] = {proc.stdout.fileno(): [], proc.stderr.fileno(): []}
    sizes = {fd: 0 for fd in chunks}
    selector = selectors.DefaultSelector()
    view = memoryview(data or b"")
    offset = 0
    exited = False
    try:
        if proc.stdin is not None:
            if len(view):
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE)
            else:
                proc.stdin.close()
        for stream in (proc.stdout, proc.stderr):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ)
        while selector.get_map():
            if _leader_exited(proc):
                exited = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CallTimeout(f"call exceeded its {timeout:g} s timeout")
            for key, _ in selector.select(min(remaining, _POLL)):
                fd = key.fd
                if proc.stdin is not None and key.fileobj is proc.stdin:
                    try:
                        offset += os.write(fd, view[offset : offset + _CHUNK])
                    except BlockingIOError:
                        continue
                    except OSError:  # the child closed its stdin: stop feeding it
                        offset = len(view)
                    if offset >= len(view):
                        selector.unregister(proc.stdin)
                        proc.stdin.close()
                    continue
                try:
                    block = os.read(fd, _CHUNK)
                except BlockingIOError:
                    continue
                if not block:
                    selector.unregister(key.fileobj)
                    continue
                sizes[fd] += len(block)
                if sizes[fd] > cap:
                    raise OutputTooLarge(
                        f"a call printed more than {cap} bytes", _stream_name(proc, fd)
                    )
                chunks[fd].append(block)
        if exited:
            for stream in (proc.stdout, proc.stderr):
                if stream.fileno() in {k.fd for k in selector.get_map().values()}:
                    _drain(
                        stream.fileno(),
                        chunks[stream.fileno()],
                        sizes,
                        cap,
                        _stream_name(proc, stream.fileno()),
                    )
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise CallTimeout(f"call exceeded its {timeout:g} s timeout") from None
    finally:
        selector.close()
    return b"".join(chunks[proc.stdout.fileno()]), b"".join(chunks[proc.stderr.fileno()])


def _stream_name(proc: subprocess.Popen[bytes], fd: int) -> str:
    return "stdout" if proc.stdout is not None and proc.stdout.fileno() == fd else "stderr"


def _drain(
    fd: int,
    chunks: list[bytes],
    sizes: dict[int, int],
    cap: int = MAX_OUTPUT,
    stream: str | None = None,
) -> None:
    """Read what is already buffered (up to ``_DRAIN_BUDGET`` bytes); more than ``cap`` bytes in
    all raises ``OutputTooLarge``, as it does while the leader runs."""
    budget = _DRAIN_BUDGET
    while budget > 0:
        try:
            block = os.read(fd, _CHUNK)
        except OSError:  # nothing more buffered (EAGAIN) or a broken pipe
            return
        if not block:
            return
        budget -= len(block)
        if len(block) > cap - sizes[fd]:
            raise OutputTooLarge(f"a call printed more than {cap} bytes", stream)
        chunks.append(block)
        sizes[fd] += len(block)


# The supervisor of a supervised command (the unsandboxed code run). It is the leader of its own
# session and group and a child subreaper, so every process the command leaves behind (a double
# fork, a ``setsid``) is re-parented to it, not to init, and stays its descendant. Arguments:
# status fd, SIGTERM grace, the parent's PID, "limits" or "-", then the command. SIGTERM: SIGTERM to
# the group, SIGKILL for every descendant after the grace; SIGUSR1 (also the parent's death):
# SIGKILL at once. The command itself gets PR_SET_PDEATHSIG SIGKILL, so it dies with its
# supervisor even when that is killed. Descendants are found by walking ``ppid`` in /proc and are
# signaled through a pidfd after their start time was re-read, so a reused PID is never hit (a
# platform without pidfds signals nothing and the leftovers are reported). When the command is
# gone, the leftovers are killed and reaped until no child is left, and the status is written:
# {"code": n} or {"signal": n}, plus "leaked": true when descendants remained after the bound.
_COMMAND_SUPERVISOR = r"""
import ctypes, json, os, resource, signal, subprocess, sys, time
fd, grace, parent, lim = int(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
argv = sys.argv[5:]
mode = [None]
def on_term(*_):
    mode[0] = mode[0] or "term"
def on_kill(*_):
    mode[0] = "kill"
signal.signal(signal.SIGTERM, on_term)
signal.signal(signal.SIGUSR1, on_kill)
# SIG_IGN survives exec and makes the kernel reap children, so waitpid would lose their status.
signal.signal(signal.SIGCHLD, signal.SIG_DFL)
libc = None
if sys.platform.startswith("linux"):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl(36, 1, 0, 0, 0)
    libc.prctl(1, int(signal.SIGUSR1), 0, 0, 0)
if os.getppid() != parent:
    mode[0] = "kill"
if lim == "limits":
    for res, want in ((resource.RLIMIT_FSIZE, 256 << 20), (resource.RLIMIT_CORE, 0),
                      (resource.RLIMIT_NOFILE, 1024)):
        _, hard = resource.getrlimit(res)
        new = want if hard == resource.RLIM_INFINITY else min(hard, want)
        resource.setrlimit(res, (new, new))
me = os.getpid()
def stat(pid):
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            rest = f.read().rsplit(b")", 1)[1].split()
        return int(rest[1]), rest[19]
    except (OSError, IndexError, ValueError):
        return None
def tree():
    kids = {}
    info = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return []
    for name in names:
        if name.isdigit():
            s = stat(int(name))
            if s:
                info[int(name)] = s
                kids.setdefault(s[0], []).append(int(name))
    out, todo = [], [me]
    while todo:
        for c in kids.get(todo.pop(), []):
            out.append((c, info[c][1]))
            todo.append(c)
    return out
def hit(pid, start):
    # A pidfd pins the process: the start time is re-read after it was opened, and the signal goes
    # through the descriptor. Without a working pidfd nothing is signaled (never os.kill: the PID
    # could have been reused), so the scan simply finds the process again.
    pfd = -1
    try:
        if hasattr(os, "pidfd_open"):
            pfd = os.pidfd_open(pid)
        elif libc is not None:
            pfd = libc.syscall(434, pid, 0)
    except OSError:
        return
    if pfd < 0:
        return
    try:
        s = stat(pid)
        if s and s[1] == start:
            if hasattr(signal, "pidfd_send_signal"):
                signal.pidfd_send_signal(pfd, signal.SIGKILL)
            elif libc is not None:
                libc.syscall(424, pfd, int(signal.SIGKILL), None, 0)
    except OSError:
        pass
    finally:
        os.close(pfd)
def kill_all():
    if child:
        try:
            os.killpg(child, signal.SIGKILL)
        except OSError:
            pass
    for pid, start in tree():
        hit(pid, start)
def die_with_supervisor():
    if libc is not None:
        libc.prctl(1, int(signal.SIGKILL), 0, 0, 0)
        if os.getppid() != me:
            os._exit(127)
child = 0
if mode[0] == "kill":
    os._exit(1)
try:
    # Keep the Popen object alive: a dropped one reaps an already ended command in __del__, and
    # the status below would never be seen (the loop would spin on "no children" forever).
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, close_fds=True, process_group=0,
                            preexec_fn=die_with_supervisor)
    child = proc.pid
except OSError:
    os.write(fd, b'{"code": 127}')
    os._exit(0)
result = None
def reap():
    global result
    while True:
        try:
            pid, st = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if pid == 0:
            return False
        if pid == child and result is None:
            if os.WIFSIGNALED(st):
                result = {"signal": os.WTERMSIG(st)}
            else:
                result = {"code": os.WEXITSTATUS(st)}
term_at = None
while True:
    gone = reap()
    if result is None and gone:
        result = {"code": 127}  # no child is left and none was seen to end: never spin on it
    if result is not None:
        break
    if mode[0] == "term" and term_at is None:
        term_at = time.monotonic()
        os.killpg(child, signal.SIGTERM)
    if term_at is not None and time.monotonic() - term_at >= grace:
        mode[0] = "kill"
    if mode[0] == "kill":
        kill_all()
    time.sleep(0.02)
child = 0
leaked = True
for _ in range(500):
    kill_all()
    if reap():
        leaked = False
        break
    time.sleep(0.02)
if leaked:
    result["leaked"] = True
os.write(fd, json.dumps(result).encode())
os._exit(0)
"""


#: The macOS supervisor is a script of this package (issue #156); Linux keeps the program above.
_DARWIN_SUPERVISOR: Final = Path(__file__).with_name("supervisor_darwin.py")


def _supervisor_program(platform: str) -> list[str]:
    """The interpreter and program of the supervisor for ``platform`` (before its arguments)."""
    if platform == "darwin":
        return [sys.executable, "-I", str(_DARWIN_SUPERVISOR)]
    return [sys.executable, "-I", "-c", _COMMAND_SUPERVISOR]


def _supervisor_flags(limits: bool, own_session: bool) -> str:
    """The macOS supervisor's flag argument; without ``own_session`` it is the old ``limits``/``-``
    (the Linux supervisor only ever gets those two)."""
    flags = [name for name, on in (("limits", limits), ("session", own_session)) if on]
    return ",".join(flags) or "-"


def _wait_exited(proc: subprocess.Popen[bytes], seconds: float) -> bool:
    """Wait until the leader exited (not reaped) for at most ``seconds``."""
    end = time.monotonic() + seconds
    while not _leader_exited(proc):
        if time.monotonic() >= end:
            return False
        time.sleep(0.02)
    return True


def _decode_exit(returncode: int) -> CommandExit:
    return CommandExit(signal=-returncode) if returncode < 0 else CommandExit(code=returncode)


class _SandboxedCommand:
    """The leader is ``bwrap``; it has no group of its own, so only its exact PID is signaled
    (it is unreaped until ``poll`` or ``stop`` sees its end). Its pid namespace ends every other
    process of the command with it."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self.pid = proc.pid
        self._proc = proc
        self._done: CommandExit | None = None

    def poll(self) -> CommandExit | None:
        if self._done is None and _leader_exited(self._proc):
            self._done = _decode_exit(self._proc.wait())
        return self._done

    def stop(self, grace: float) -> CommandExit:
        if self.poll() is None:
            try:
                os.kill(self.pid, signal.SIGTERM if grace > 0 else signal.SIGKILL)
            except ProcessLookupError:
                pass
            if grace > 0 and not _wait_exited(self._proc, grace):
                try:
                    os.kill(self.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self._done = _decode_exit(self._proc.wait())
        assert self._done is not None
        return self._done


class _SupervisedCommand:
    """The leader is the supervisor (session and group leader, unreaped until its end is seen).
    It reports how the command ended through a pipe and has ended every descendant by then."""

    _CLEANUP = 15.0  # the supervisor's own bound for ending leftovers, plus a margin

    def __init__(self, proc: subprocess.Popen[bytes], status_fd: int) -> None:
        self.pid = proc.pid
        self._proc = proc
        self._status_fd = status_fd
        self._done: CommandExit | None = None

    def _finish(self) -> CommandExit:
        _kill_group(self.pid)  # the group we created, leader still unreaped
        code = self._proc.wait()
        data = b""
        try:
            data = os.read(self._status_fd, 4096)
        except OSError:
            pass
        finally:
            try:
                os.close(self._status_fd)
            except OSError:
                pass
        try:
            doc = json.loads(data)
            if isinstance(doc, dict):
                sig, status = doc.get("signal"), doc.get("code")  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
                leaked = "leaked" if doc.get("leaked") is True else None  # pyright: ignore[reportUnknownMemberType]
                if isinstance(sig, int) and not isinstance(sig, bool) and sig > 0:
                    return CommandExit(signal=sig, incomplete=leaked)
                if isinstance(status, int) and not isinstance(status, bool):
                    return CommandExit(code=status, incomplete=leaked)
        except ValueError:
            pass
        # No final status: the supervisor itself was ended (killed, out of memory). What it
        # reports is its own end, never the command's; the command died with it.
        return replace(_decode_exit(code), incomplete="supervisor_lost")

    def poll(self) -> CommandExit | None:
        if self._done is None and _leader_exited(self._proc):
            self._done = self._finish()
        return self._done

    def stop(self, grace: float) -> CommandExit:
        if self.poll() is None:
            try:
                os.kill(self.pid, signal.SIGTERM if grace > 0 else signal.SIGUSR1)
            except ProcessLookupError:
                pass
            if not _wait_exited(self._proc, max(grace, 0.0) + self._CLEANUP):
                _kill_group(self.pid)
                try:
                    self._proc.kill()
                except ProcessLookupError:
                    pass
            self._done = self._finish()
        assert self._done is not None
        return self._done


def _start_command(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    out_fd: int,
    cwd: str | None,
    pass_fds: Sequence[int],
    supervised: bool,
    limits: bool,
    grace: float,
    own_session: bool = False,
) -> CommandHandle:
    check_call(argv, 1.0, env=env, cwd=cwd)
    args = list(argv)
    if isinstance(out_fd, bool) or not isinstance(out_fd, int) or out_fd < 3:
        raise ValueError("out_fd must be an open descriptor from 3")
    fds = tuple(pass_fds)
    if cwd is not None and not os.path.isdir(cwd):
        raise GatewayError("working directory missing")
    # A found program starts by its absolute path. One that is not found stays as given: the
    # supervised command then ends 127 as before (its child's PATH has no relative component).
    found = _find_program(args[0], env, cwd)
    if found is not None:
        args[0] = found
    env = _clean_env(env) or env
    read_end = write_end = -1
    proc: subprocess.Popen[bytes] | None = None
    handle: CommandHandle | None = None
    try:
        if supervised:
            read_end, write_end = os.pipe()
            session = own_session and _PLATFORM == "darwin"
            args = [
                *_supervisor_program(_PLATFORM), str(write_end), repr(float(grace)),
                str(os.getpid()), _supervisor_flags(limits, session), *args,
            ]  # fmt: skip
            fds += (write_end,)
        try:
            with signals.deferred():  # a signal between fork and the return leaves no orphan
                proc = subprocess.Popen(
                    args,
                    stdin=subprocess.DEVNULL,
                    stdout=out_fd,
                    stderr=out_fd,
                    env=dict(env),
                    cwd=cwd if supervised else (cwd or os.sep),
                    pass_fds=fds,
                    start_new_session=supervised,
                )
        except OSError as exc:
            if isinstance(exc, (FileNotFoundError, PermissionError, NotADirectoryError)):
                raise ToolMissing(f"cannot execute {os.path.basename(args[0])!r}") from exc
            raise GatewayError(
                f"cannot start {os.path.basename(args[0])!r}: errno {exc.errno}"
            ) from exc
        if write_end >= 0:
            os.close(write_end)
            write_end = -1
        if supervised:
            handle = _SupervisedCommand(proc, read_end)
            read_end = -1
        else:
            handle = _SandboxedCommand(proc)
        return handle
    except BaseException:
        if handle is not None:
            with signals.deferred(raise_on_exit=False):
                handle.stop(0.0)
        elif proc is not None:  # a signal came at the end of the start section
            with signals.deferred(raise_on_exit=False):
                if supervised:
                    _kill_group(proc.pid)
                else:
                    try:
                        os.kill(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                proc.wait()
        raise
    finally:
        for fd in (read_end, write_end):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


_current: Gateway = SystemGateway()


def get_gateway() -> Gateway:
    """The gateway in use (the real one unless a test installed a fake)."""
    return _current


def set_gateway(gateway: Gateway) -> Gateway:
    """Install ``gateway`` and return the previous one (tests restore it in a fixture)."""
    global _current
    previous = _current
    _current = gateway
    return previous


def run(
    argv: Sequence[str],
    *,
    timeout: float,
    stdin: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    term_grace: float = 0.0,
    on_start: Callable[[int], None] | None = None,
    signal_stop: SignalStop | None = None,
    max_output_bytes: int | None = None,
) -> CompletedRun:
    """``get_gateway().run(...)``: the entry point other modules call. ``on_start``,
    ``signal_stop`` and ``max_output_bytes`` are passed on only when given, so a gateway
    written before them keeps working."""
    extra: dict[str, Any] = {}
    if on_start is not None:
        extra["on_start"] = on_start
    if signal_stop is not None:
        extra["signal_stop"] = signal_stop
    if max_output_bytes is not None:
        extra["max_output_bytes"] = max_output_bytes
    return get_gateway().run(
        argv, timeout=timeout, stdin=stdin, env=env, cwd=cwd, term_grace=term_grace, **extra
    )


def spawn_detached(
    argv: Sequence[str],
    *,
    timeout: float,
    stdin: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    term_grace: float = 0.0,
) -> DetachedHandle:
    """``get_gateway().spawn_detached(...)``."""
    return get_gateway().spawn_detached(
        argv, timeout=timeout, stdin=stdin, env=env, cwd=cwd, term_grace=term_grace
    )


def start_command(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    out_fd: int,
    cwd: str | None = None,
    pass_fds: Sequence[int] = (),
    supervised: bool = False,
    limits: bool = False,
    grace: float = 5.0,
    own_session: bool = False,
) -> CommandHandle:
    """``get_gateway().start_command(...)`` (the code run's one entry point to a process)."""
    current = get_gateway()
    if not isinstance(current, CommandGateway):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise CommandUnsupported("this gateway cannot start a command")
    return current.start_command(
        argv,
        env=env,
        out_fd=out_fd,
        cwd=cwd,
        pass_fds=pass_fds,
        supervised=supervised,
        limits=limits,
        grace=grace,
        own_session=own_session,
    )

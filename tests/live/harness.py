"""Shared pieces of the real-bubblewrap suite (issue #36): the driver that runs one command
through the product's real code path (``sandbox.prepare`` then ``codeexec.run_in_throwaway``, the
real gateway, the real ``bwrap``) in a private directory, and small process helpers.

Every command here is harmless and runs only inside the sandbox, on files under the test's own
temporary directory.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import os
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from review_run import codeexec, sandbox
from review_run.coderun import RunContext
from review_run.prompt import CodeRunInput


@dataclass
class Result:
    """What one code run left: the returned input, the stored files and the callbacks."""

    run: CodeRunInput
    doc: dict[str, Any]
    text: str  # code-run.txt as stored
    started: int
    logged: list[tuple[str, str]] = field(default_factory=lambda: [])

    @property
    def out(self) -> str:
        return self.run.output


@dataclass
class Lab:
    """A private directory tree: ``work`` (the throwaway), ``run`` (review-run's run directory,
    outside it), ``outside`` (canaries the sandbox must never reach)."""

    root: Path
    work: Path
    run_dir: Path
    outside: Path
    mode: str = "required"  # the sandbox mode ``run`` uses (macOS Seatbelt tests: ``preferred``)

    @classmethod
    def make(cls, root: Path, mode: str = "required") -> Lab:
        work = root / "wt-aaaaaaaa"
        run_dir = root / "run"
        outside = root / "outside"
        for path in (work, run_dir, outside):
            path.mkdir(mode=0o700, parents=True)
        return cls(root.resolve(), work.resolve(), run_dir.resolve(), outside.resolve(), mode)

    def run(
        self,
        command: list[str],
        config: dict[str, Any] | None = None,
        host_env: dict[str, str] | None = None,
        limits: codeexec.Limits | None = None,
        between: Callable[[], None] | None = None,
        sandbox_mode: str | None = None,
    ) -> Result:
        """Prepare the real profile and run ``command`` once. ``config`` holds the other
        ``run_pr_code`` keys (``timeout``, ``max_output_bytes``, ``ro_binds``, ``env_allow``)."""
        sandbox_mode = self.mode if sandbox_mode is None else sandbox_mode
        cfg: dict[str, Any] = {"command": command, "sandbox": sandbox_mode, **(config or {})}
        env = {"PATH": os.environ.get("PATH", ""), **(host_env or {})}
        started: list[int] = []
        logged: list[tuple[str, str]] = []

        def note() -> None:
            started.append(1)

        real_limits = codeexec.limits_of
        if limits is not None:
            codeexec.limits_of = lambda _config: limits  # type: ignore[assignment]
        try:
            with sandbox.prepare(cfg, str(self.work), host_env=env) as plan:
                assert (plan.argv is not None) == (sandbox_mode != "off"), plan.decision
                if between is not None:
                    between()
                ctx = RunContext(
                    None,  # pyright: ignore[reportArgumentType]
                    cfg,
                    self.run_dir,
                    "run-live",
                    plan,
                    env,
                    note,
                    lambda code, message: logged.append((code, message)),
                )
                result = codeexec.run_in_throwaway(ctx)
        finally:
            codeexec.limits_of = real_limits
        doc_path = self.run_dir / "code-run.json"  # a skip writes none (the lifecycle does)
        doc: dict[str, Any] = json.loads(doc_path.read_text()) if doc_path.exists() else {}
        text_path = self.run_dir / codeexec.CODE_RUN_TEXT_NAME
        text = text_path.read_text(encoding="utf-8") if text_path.exists() else ""
        return Result(result, doc, text, len(started), logged)

    def sh(self, script: str, **kw: Any) -> Result:
        """Run ``/bin/sh -c script`` inside the sandbox."""
        return self.run(["/bin/sh", "-c", script], **kw)


def alive(pid: int) -> bool:
    """The process exists and is not a zombie."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def gone(pid: int, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while alive(pid):
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)
    return True


def lines(result: Result) -> list[str]:
    return result.out.splitlines()


#: argv[0] basenames of the processes the tests start with a marker in their arguments.
MARKED_PROGRAMS = frozenset({"bwrap", "sleep", "sh", "prlimit", "setsid", "nohup"})


def _cmdline(pid: int) -> list[bytes]:
    with open(f"/proc/{pid}/cmdline", "rb") as f:
        return f.read().split(b"\0")


def verified(pid: int, marker: str) -> bool:
    """The process still exists, its command line still holds ``marker`` and its argv[0] is one
    of the programs the tests start (bwrap, sleep, sh, python and the few wrappers): a PID that
    was reused by something else fails this check."""
    try:
        argv = _cmdline(pid)
    except OSError:
        return False
    base = os.path.basename(argv[0].decode(errors="replace"))
    named = base in MARKED_PROGRAMS or base.startswith("python")
    return named and any(marker.encode() in arg for arg in argv) and alive(pid)


def marked(marker: str) -> list[int]:
    """PIDs of host processes whose command line holds ``marker`` (a unique string the test put
    in a harmless command's arguments; this process excluded) and that pass ``verified``."""
    return [
        int(entry)
        for entry in os.listdir("/proc")
        if entry.isdigit() and int(entry) != os.getpid() and verified(int(entry), marker)
    ]


def reap(pids: list[int], marker: str) -> None:
    """Signal only the PIDs in ``pids`` (the survivors list a test captured from ``marked`` or
    ``wait_gone``), each re-verified against ``marker`` just before the signal; only to clean up
    after a failed test."""
    for pid in pids:
        if not verified(pid, marker):
            continue
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def with_argv(*argv: str) -> list[int]:
    """PIDs of host processes whose whole argument vector is exactly ``argv`` (not a substring
    match: argv[0] is the program name as the shell started it)."""
    want = [a.encode() for a in argv]
    found: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            got = _cmdline(int(entry))
        except OSError:
            continue
        if got[:-1] == want and alive(int(entry)):
            found.append(int(entry))
    return found


def wait_gone(marker: str, seconds: float = 3.0) -> list[int]:
    """Poll up to ``seconds`` for no marked process; returns what is left."""
    end = time.monotonic() + seconds
    left = marked(marker)
    while left and time.monotonic() < end:
        time.sleep(0.05)
        left = marked(marker)
    return left


def holding(path: Path) -> list[int]:
    """PIDs whose working directory or an open descriptor is under ``path`` (what would make a
    ``wtctl remove`` report ``in_use``)."""
    root = str(path)
    found: list[int] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            targets = [os.readlink(f"/proc/{entry}/cwd")]
            for fd in os.listdir(f"/proc/{entry}/fd"):
                targets.append(os.readlink(f"/proc/{entry}/fd/{fd}"))
        except OSError:
            continue
        if any(t == root or t.startswith(root + "/") for t in targets):
            found.append(int(entry))
    return found


#: The rows of the plan's attack table (docs/plan.md, Conventions) mapped to the tests that hold
#: them; ``tests/test_live_attack_table.py`` fails when a row has no test or a test names no row.
ATTACKS: dict[str, str] = {}


def attack(row: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        if row in ATTACKS:
            raise AssertionError(f"two tests for the attack row {row!r}")
        ATTACKS[row] = fn.__name__
        return fn

    return register

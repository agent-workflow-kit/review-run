"""Harness of the headless round-trip live suite (issue #25): real forgectl, pr-comment,
agent-spawn, claude-session, wtctl and Claude Code against one throwaway pull request.

Nothing here touches the user's real review-run state, config or HOME: every run gets a private
HOME and XDG tree. Two credentials are the exception and are COPIED (never read in place, never
written back) into that private tree for the duration of the suite and deleted at the end: the
``gh`` host file (so ``forgectl`` can read the fixture pull request) and Claude Code's login file
(so the session can call the model). Run ``cli`` children are recorded by PID; the only signal
ever sent goes to such a recorded PID.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import os
import pwd
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
SIBLINGS = ("forgectl", "pr-comment", "agent-spawn", "claude-session", "wtctl", "claude")
#: The model every live run uses (the cheapest the interface allows).
MODEL = "haiku"
#: Tools Claude Code 2.1.333 lists in the init object under the bundled profile besides the
#: pinned set (observed 2026-11-30: ``NotebookEdit`` always, ``McpTaskCheck`` on this account).
#: A name outside the pinned set and this set fails the live test.
OBSERVED_EXTRAS = frozenset({"NotebookEdit", "McpTaskCheck"})

#: Cost of each live session, filled by ``session_of`` and printed by the conftest summary.
COSTS: dict[str, float] = {}


def real_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def skip_reason() -> str | None:
    """Why the suite cannot run here (None when it can)."""
    if not os.environ.get("REVIEW_RUN_LIVE_PR"):
        return (
            "REVIEW_RUN_LIVE_PR is not set (the URL of the throwaway fixture pull request; "
            "docs/live-tests.md)"
        )
    for name in SIBLINGS:
        if shutil.which(name) is None:
            return f"{name} is not on PATH (make live LIVE_ENV=<file that sets PATH>)"
    for what, path in (("gh hosts file", gh_hosts()), ("Claude Code login", claude_login())):
        if not path.is_file():
            return f"{what} not found at {path} (set REVIEW_RUN_LIVE_GH_CONFIG_DIR or ..._CLAUDE_LOGIN)"
    plugin = REPO / "plugin"
    if any((p.stat().st_mode & 0o022) for p in (plugin, *plugin.rglob("*"))):
        return "the bundled plugin tree is group/other-writable (chmod -R g-w,o-w plugin)"
    return None


def gh_hosts() -> Path:
    base = os.environ.get("REVIEW_RUN_LIVE_GH_CONFIG_DIR")
    return (Path(base) if base else real_home() / ".config" / "gh") / "hosts.yml"


def claude_login() -> Path:
    given = os.environ.get("REVIEW_RUN_LIVE_CLAUDE_LOGIN")
    return Path(given) if given else real_home() / ".claude" / ".credentials.json"


@dataclass
class Cli:
    argv: list[str]
    pid: int
    rc: int
    out: str
    err: str

    @property
    def doc(self) -> dict[str, Any]:
        return json.loads(self.out)


@dataclass
class Live:
    root: Path
    pr: str
    env: dict[str, str]
    pids: list[int] = field(default_factory=lambda: [])

    @property
    def state_root(self) -> Path:
        return Path(self.env["XDG_STATE_HOME"]) / "review-run"

    def start(self, *argv: str, env: dict[str, str] | None = None) -> subprocess.Popen[str]:
        proc = subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "review_run", *argv],
            env={**self.env, **(env or {})},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(self.root),
        )
        self.pids.append(proc.pid)
        return proc

    def cli(self, *argv: str, timeout: float = 900.0) -> Cli:
        proc = self.start(*argv)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:  # end exactly the child we recorded, then fail
            proc.send_signal(signal.SIGTERM)
            try:
                proc.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                raise AssertionError(f"review-run pid {proc.pid} ignored SIGTERM") from None
            raise AssertionError(f"review-run {argv[0]} exceeded {timeout}s") from None
        return Cli(list(argv), proc.pid, proc.returncode, out, err)

    def tool(self, *argv: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(  # noqa: S603
            list(argv), input=stdin, capture_output=True, env=self.env, timeout=120, check=False
        )

    def run(self, *extra: str, timeout: float = 900.0) -> Cli:
        return self.cli("run", "--json", "--model", MODEL, *extra, self.pr, timeout=timeout)

    def session_of(self, doc: dict[str, Any], label: str) -> dict[str, Any]:
        """The init object of the run's session (its last result file); the cost is recorded.
        ``claude-session status`` no longer knows the session once the run's teardown forgot it,
        so the private result file is read in place."""
        base = Path(self.env["XDG_STATE_HOME"]) / "claude-session" / "private" / doc["csession_id"]
        files = sorted((base / "runs").glob("*/result.json"), key=lambda p: int(p.parent.name))
        assert files, f"no result file under {base}"
        init: dict[str, Any] | None = None
        for line in files[-1].read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if item.get("type") == "system" and item.get("subtype") == "init" and init is None:
                init = item
            if item.get("type") == "result" and isinstance(item.get("total_cost_usd"), float):
                COSTS[label] = COSTS.get(label, 0.0) + item["total_cost_usd"]
        assert init is not None, "no init object in the result file"
        return init


def make_live(root: Path) -> Live:
    """Build the private tree and the environment of the child processes."""
    home = root / "home"
    dirs = {
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_STATE_HOME": home / ".local" / "state",
        "XDG_DATA_HOME": home / ".local" / "share",
        "XDG_CACHE_HOME": home / ".cache",
    }
    for path in (home, *dirs.values()):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    gh = root / "gh"
    gh.mkdir(mode=0o700)
    shutil.copyfile(gh_hosts(), gh / "hosts.yml")
    (gh / "hosts.yml").chmod(0o600)
    claude = home / ".claude"
    claude.mkdir(mode=0o700)
    shutil.copyfile(claude_login(), claude / ".credentials.json")
    (claude / ".credentials.json").chmod(0o600)
    path = os.pathsep.join(p for p in os.environ["PATH"].split(os.pathsep) if os.path.isabs(p))
    env = {
        "PATH": path,
        "HOME": str(home),
        "GH_CONFIG_DIR": str(gh),
        "LANG": "C.UTF-8",
        **{name: str(p) for name, p in dirs.items()},
    }  # no LD_LIBRARY_PATH: a Homebrew binary on PATH must not load the system libc
    return Live(root, os.environ["REVIEW_RUN_LIVE_PR"], env)


def wipe(live: Live) -> None:
    """Delete the credential copies and the private tree (exact paths created here)."""
    shutil.rmtree(live.root, ignore_errors=True)


def wait_for(predicate: Any, seconds: float, step: float = 0.5) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(step)
    return False

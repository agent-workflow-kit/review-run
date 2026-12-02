"""Harness of the headless round-trip live suite (issue #25): real forgectl, pr-comment,
agent-spawn, claude-session, wtctl and Claude Code against one throwaway pull request.

Nothing here touches the user's real review-run state, config or HOME: every run gets a private
HOME and XDG tree. Two credentials are the exception and are COPIED (never read in place, never
written back) into that private tree for the duration of the suite and deleted at the end: the
``gh`` host file (so ``forgectl`` can read the fixture pull request) and Claude Code's login file
(so the session can call the model). Run ``cli`` children are recorded by PID; the only signals
ever sent go to such a recorded PID (after its command line is confirmed) and the only agents
stopped are those ``agent-spawn list`` shows in the private state, by exact id.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

REPO = Path(__file__).resolve().parents[2]
SIBLINGS = ("forgectl", "pr-comment", "agent-spawn", "claude-session", "wtctl", "claude")
#: The model every live run uses (the cheapest the interface allows).
MODEL = "haiku"
#: The tools the review session cannot work without (the skill, its file tools, the shell).
REQUIRED_TOOLS = frozenset({"Read", "Write", "Bash", "Skill", "ToolSearch"})
#: A copied login must stay valid at least this long (ms) or the suite skips.
MIN_LOGIN_LIFE_MS = 30 * 60 * 1000

#: Cost of each live session, filled by ``session_of`` and printed by the conftest summary.
COSTS: dict[str, float] = {}


def profile_denied_names() -> frozenset[str]:
    """The bare tool names the bundled permission profile denies (no ``Bash(...)`` rule, no ``*``)."""
    doc = json.loads((REPO / "plugin" / "permission_profile.json").read_text(encoding="utf-8"))
    names = frozenset(n for n in doc["permissions"]["deny"] if "(" not in n and "*" not in n)
    assert names, "the bundled profile denies no bare tool name"
    return names


def repo_id_of(pr_url: str) -> str:
    """``github.com/<owner>/<repo>`` of a pull request URL (``https://github.com/o/r/pull/N``,
    optionally followed by ``/...``, ``?...`` or ``#...``)."""
    match = re.fullmatch(
        r"https://github\.com/([^/\s]+)/([^/\s]+)/pull/[0-9]+(?:[/?#]\S*)?", pr_url
    )
    if match is None:
        raise ValueError(f"not a GitHub pull request URL: {pr_url!r}")
    return f"github.com/{match.group(1)}/{match.group(2)}"


def same_repo_pr(candidate: str | None, pr_url: str) -> bool:
    """Whether ``candidate`` is a pull request URL of the same repository as ``pr_url`` (compared
    case-insensitively); anything else, including a value that could read as an option, is not."""
    if not candidate or not candidate.startswith("https://github.com/"):
        return False
    try:
        return repo_id_of(candidate).lower() == repo_id_of(pr_url).lower()
    except ValueError:
        return False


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
    expired = login_expiry_reason(claude_login(), time.time())
    if expired is not None:
        return expired
    plugin = REPO / "plugin"
    if any((p.stat().st_mode & 0o022) for p in (plugin, *plugin.rglob("*"))):
        return "the bundled plugin tree is group/other-writable (chmod -R g-w,o-w plugin)"
    return None


def login_expiry_reason(path: Path, now: float) -> str | None:
    """Why the login file's OAuth access token is unusable (None when fine or when it cannot be
    told). ``claudeAiOauth.expiresAt`` is a millisecond epoch; an absent field never skips. Only
    the number is read: nothing of the file is ever reported. A refresh under the private HOME
    could rotate the refresh token and invalidate the real login, so an expiring token skips."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        expires = data["claudeAiOauth"]["expiresAt"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if isinstance(expires, bool) or not isinstance(expires, int | float):
        return None
    if expires < now * 1000 + MIN_LOGIN_LIFE_MS:
        return (
            "the Claude Code access token is expired or expires within 30 minutes (run claude "
            "once to refresh the real login first; a refresh under the private HOME could rotate "
            "the refresh token and invalidate it)"
        )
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
    counted: set[Path] = field(default_factory=lambda: set())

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

    def forget(self, proc: subprocess.Popen[str]) -> None:
        """Drop a reaped child's pid so that pid reuse cannot make ``stop_leftovers`` signal
        another ``review_run`` process. Call only once ``proc`` has been waited for."""
        if proc.returncode is not None and proc.pid in self.pids:
            self.pids.remove(proc.pid)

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
            self.forget(proc)
            raise AssertionError(f"review-run {argv[0]} exceeded {timeout}s") from None
        self.forget(proc)
        return Cli(list(argv), proc.pid, proc.returncode, out, err)

    def tool(self, *argv: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(  # noqa: S603
            list(argv), input=stdin, capture_output=True, env=self.env, timeout=120, check=False
        )

    def run(self, *extra: str, timeout: float = 900.0) -> Cli:
        return self.cli("run", "--json", "--model", MODEL, *extra, self.pr, timeout=timeout)

    def record_costs(self, label: str, *results: Path) -> None:
        """Add ``total_cost_usd`` of every result file not yet counted (all private sessions when
        none is named) to ``COSTS[label]``. A file with no result line yet is retried later, so
        the printed total is a lower bound when something is uncounted."""
        if not results:
            base = Path(self.env["XDG_STATE_HOME"]) / "claude-session" / "private"
            results = tuple(sorted(base.glob("*/runs/*/result.json")))
        for path in results:
            if path in self.counted:
                continue
            last: float | None = None
            for item in read_stream(path):
                cost = item.get("total_cost_usd")
                if item.get("type") == "result" and isinstance(cost, float):
                    last = cost  # one result line per file: the last one, never a sum
            if last is not None:
                COSTS[label] = COSTS.get(label, 0.0) + last
                self.counted.add(path)

    def session_of(self, doc: dict[str, Any], label: str) -> dict[str, Any]:
        """The init object of the run's session (its last result file); the cost of every run of
        the session is recorded. ``claude-session status`` no longer knows the session once the
        run's teardown forgot it, so the private result files are read in place."""
        base = Path(self.env["XDG_STATE_HOME"]) / "claude-session" / "private" / doc["csession_id"]
        files = sorted((base / "runs").glob("*/result.json"), key=lambda p: int(p.parent.name))
        assert files, f"no result file under {base}"
        self.record_costs(label, *files)
        init = next(
            (
                i
                for i in read_stream(files[-1])
                if i.get("type") == "system" and i.get("subtype") == "init"
            ),
            None,
        )
        assert init is not None, "no init object in the result file"
        return init


def read_stream(path: Path) -> list[dict[str, Any]]:
    """The JSON objects of a stream-json file (lines that are not objects are skipped)."""
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            out.append(cast("dict[str, Any]", item))
    return out


def make_live(root: Path) -> Live:
    """Build the private tree and the environment of the child processes. Any failure while the
    credentials are copied wipes the whole tree before it propagates."""
    try:
        return _build(root)
    except BaseException:
        wipe_root(root)
        raise


def _build(root: Path) -> Live:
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
    wt = dirs["XDG_CONFIG_HOME"] / "wtctl"  # wtctl never uses git credential helpers: a private
    wt.mkdir(mode=0o700)  # repository needs a token source (the copied gh login, read at use)
    (wt / "config.yaml").write_text(
        'hosts:\n  github.com:\n    token_command: [gh, auth, token, --hostname, "{host}"]\n',
        encoding="utf-8",
    )
    (wt / "config.yaml").chmod(0o600)
    path = os.pathsep.join(p for p in os.environ["PATH"].split(os.pathsep) if os.path.isabs(p))
    env = {
        "PATH": path,
        "HOME": str(home),
        "GH_CONFIG_DIR": str(gh),
        "LANG": "C.UTF-8",
        **{name: str(p) for name, p in dirs.items()},
    }  # no LD_LIBRARY_PATH: a Homebrew binary on PATH must not load the system libc
    return Live(root, os.environ["REVIEW_RUN_LIVE_PR"], env)


def wipe_root(root: Path) -> None:
    """Delete the credential copies, then the private tree; fail if anything remains. A SIGKILL or
    SIGTERM of pytest bypasses this (docs/live-tests.md)."""
    if not root.exists():
        return
    for name in (("gh", "hosts.yml"), ("home", ".claude", ".credentials.json")):
        (root.joinpath(*name)).unlink(missing_ok=True)
    for dirpath, dirnames, _ in os.walk(root):
        for name in (".", *dirnames):
            target = Path(dirpath) / name
            try:
                if not target.is_symlink():  # never chmod through a link
                    target.chmod(0o700)
            except OSError:
                pass  # rmtree reports what it cannot delete
    shutil.rmtree(root)
    assert not root.exists(), f"private tree {root} was not deleted"


def pid_is_review_run(pid: int) -> bool:
    """Whether ``pid`` is (still) a ``python -m review_run`` process, by its command line."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return b"review_run" in argv


def stop_leftovers(live: Live) -> list[str]:
    """Stop what a test left running: recorded ``review-run`` children (SIGTERM to the exact pid
    whose command line is confirmed) and the launching and live agents of the private state (by exact id).
    Returns what could not be stopped."""
    problems: list[str] = []
    for pid in live.pids:
        if not pid_is_review_run(pid):
            continue
        os.kill(pid, signal.SIGTERM)
        if not wait_for(lambda pid=pid: not pid_is_review_run(pid), 60):
            problems.append(f"review-run pid {pid} still running after SIGTERM")
    try:
        listed = live.tool("agent-spawn", "list", "--json")
        if listed.returncode != 0:
            problems.append(f"agent-spawn list failed (rc {listed.returncode})")
            return problems
        for agent in json.loads(listed.stdout)["agents"]:
            if agent.get("status") not in ("launching", "live"):
                continue
            stopped = live.tool("agent-spawn", "stop", "--json", str(agent["agent_id"]))
            if stopped.returncode != 0:
                problems.append(f"agent {agent['agent_id']} not stopped (rc {stopped.returncode})")
    except (ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired) as exc:
        problems.append(f"agent cleanup failed: {type(exc).__name__}: {exc}")
    return problems


def shutdown(live: Live) -> None:
    """End of the suite: stop leftovers, always wipe, then report any problem."""
    problems: list[str] = []
    try:
        problems = stop_leftovers(live)
    finally:
        wipe_root(live.root)
    assert not problems, "; ".join(problems)


def wait_for(predicate: Any, seconds: float, step: float = 0.5) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(step)
    return False

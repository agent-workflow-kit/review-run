"""The code-run runner (issue #34): the process tree, the limits and the result mapping.

Real processes run here, but only this test's own scripts (under ``tmp_path``) and the fake
``bwrap``; nothing untrusted is executed. A sandboxed run goes through the fake ``bwrap`` in its
``execute`` mode (it runs the command on the host, models no namespace), so what these tests prove
about the sandbox is the argv, the status descriptor, the wrapper's limits and the kill order, not
the isolation: that is issue #36's suite against the real program.
"""

# ruff: noqa: E501

from __future__ import annotations

import hashlib
import json
import os
import resource
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import pytest

from review_run import codeexec, coderun, gateway, prompt, sandbox, signals, supervisor_darwin
from review_run.coderun import RunContext
from review_run.errors import ReviewRunError
from review_run.meta import code_run_of
from review_run.prompt import CodeRunInput
from tests.fakes import FakeBin
from tests.proc_guard import process_state


def script(tmp_path: Path, body: str, name: str = "cmd.py") -> list[str]:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return [sys.executable, str(path)]


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.work = tmp_path / "wt-aaaaaaaa"
        self.work.mkdir()
        self.run_dir = tmp_path / "run"
        self.run_dir.mkdir(mode=0o700)
        self.started = 0
        self.logged: list[tuple[str, str]] = []
        self.plans = ExitStack()  # keeps the descriptors of a ``sandboxed`` plan open for the test

    def plan_off(self, command: list[str], mode: str = "off") -> sandbox.SandboxPlan:
        env = sandbox.build_env({}, [])
        decision = sandbox.Decision(mode, sandboxed=False, lowered=mode == "preferred")
        return sandbox.SandboxPlan(decision, str(self.work), tuple(command), None, env)

    def ctx(
        self,
        plan: sandbox.SandboxPlan | None,
        config: dict[str, Any] | None = None,
        host_env: dict[str, str] | None = None,
    ) -> RunContext:
        def started() -> None:
            self.started += 1

        return RunContext(
            None,  # pyright: ignore[reportArgumentType]
            config or {},
            self.run_dir,
            "run-1",
            plan,
            host_env or {},
            started,
            lambda code, message: self.logged.append((code, message)),
        )

    def doc(self) -> dict[str, Any]:
        return json.loads((self.run_dir / "code-run.json").read_text())


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    e = Env(tmp_path)
    with e.plans:
        yield e


def wait_for(path: Path, seconds: float = 10.0) -> str:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if path.exists() and path.read_text().endswith("\n"):
            return path.read_text().strip()
        time.sleep(0.02)
    raise AssertionError(f"{path.name} never appeared")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return process_state(pid) not in (None, "Z")


def gone(pid: int, seconds: float = 5.0) -> bool:
    """The process ends (the kernel delivers a parent-death signal a moment later)."""
    end = time.monotonic() + seconds
    while alive(pid):
        if time.monotonic() >= end:
            return False
        time.sleep(0.02)
    return True


def pid_of(path: Path) -> int:
    return int(wait_for(path))


def expected_limit(res: int, want: int) -> tuple[int, int]:
    """What a limit of ``want`` becomes under the hard limit this process runs under."""
    hard = resource.getrlimit(res)[1]
    value = want if hard == resource.RLIM_INFINITY else min(want, hard)
    return (value, value)


def base_of(env: Env) -> tuple[int, int]:
    base = codeexec._free(str(env.work))  # pyright: ignore[reportPrivateUsage]
    assert base is not None
    return base


def supervised(env: Env, cmd: list[str], out_fd: int) -> gateway.CommandHandle:
    return gateway.start_command(
        cmd, env={"PATH": "/usr/bin"}, out_fd=out_fd, cwd=str(env.work), supervised=True
    )


@pytest.fixture(params=["native"] if sys.platform == "darwin" else ["native", "portable"])
def supervisor(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """The supervisor program in use: the platform's own, and on Linux also the portable one macOS
    uses (issue #156: ``supervisor_darwin.py``, which needs only ``ps``), so Linux runs both."""
    if request.param == "portable":  # only parametrized off macOS, where native is portable
        monkeypatch.setattr(gateway, "_PLATFORM", "darwin")
    return str(request.param)


def run(env: Env, plan: sandbox.SandboxPlan | None, **kw: Any) -> CodeRunInput:
    return codeexec.run_in_throwaway(env.ctx(plan, **kw))


# -- the result of a command that ran (unsandboxed) -----------------------------------------------


def test_a_command_that_ran_is_summarized_and_its_files_written(env: Env) -> None:
    cmd = script(env.tmp, 'import sys; print("out"); print("err", file=sys.stderr)')
    result = run(env, env.plan_off(cmd))
    assert result.kind == "ran" and result.exit_code == 0 and result.signal is None
    assert sorted(result.output.split()) == ["err", "out"]
    doc = env.doc()
    meta = code_run_of(doc)
    assert (
        meta["status"] == "ok" and meta["sandbox"] == "off" and meta["bytes"] == len(result.output)
    )
    assert (env.run_dir / "code-run.txt").read_text() == result.output
    assert not list(env.run_dir.glob(".code-run.raw")), "the raw capture is unlinked at once"
    assert not list(env.run_dir.glob(".code-run-home-*")), "the private HOME is removed"


def test_a_non_zero_exit_is_a_result_not_an_error(env: Env) -> None:
    result = run(env, env.plan_off(script(env.tmp, "import sys; print('x'); sys.exit(3)")))
    assert result.kind == "ran" and result.exit_code == 3 and not result.timed_out
    assert code_run_of(env.doc())["status"] == "failed"


def test_a_signal_death_is_mapped_to_its_name(env: Env) -> None:
    cmd = script(env.tmp, "import os, signal; os.kill(os.getpid(), signal.SIGABRT)")
    result = run(env, env.plan_off(cmd))
    assert result.signal == "SIGABRT" and result.exit_code is None
    assert code_run_of(env.doc())["status"] == "failed"


def test_a_missing_program_is_exit_127_not_a_crash(env: Env) -> None:
    result = run(env, env.plan_off(["definitely-not-a-program-xyz"]))
    assert result.kind == "ran" and result.exit_code == 127


def test_the_command_runs_in_the_throwaway_with_no_stdin(env: Env) -> None:
    cmd = script(
        env.tmp,
        """
        import os, sys
        print(os.getcwd()); print(repr(sys.stdin.read()))
        """,
    )
    result = run(env, env.plan_off(cmd))
    assert result.output.splitlines() == [str(env.work), "''"]


def test_the_environment_is_built_from_scratch_and_the_home_is_private(env: Env) -> None:
    cmd = script(env.tmp, "import os, json; print(json.dumps(sorted(os.environ)))")
    host = {"CANARY_SECRET": "canary-value-0123456789"}
    result = run(env, env.plan_off(cmd), host_env=host)
    names = set(json.loads(result.output))
    assert {"PATH", "LANG", "TERM", "HOME", "GH_CONFIG_DIR", "GLAB_CONFIG_DIR"} <= names
    assert "CANARY_SECRET" not in names
    home = script(env.tmp, "import os; print(os.environ['HOME'])", "home.py")
    out = run(env, env.plan_off(home)).output.strip()
    assert out.startswith(str(env.run_dir)) and "/home/sandbox" not in out


def test_the_output_is_sanitized_and_review_run_env_values_are_redacted(env: Env) -> None:
    cmd = script(
        env.tmp,
        r"""
        import sys
        sys.stdout.write("token canary-value-0123456789 \x1b[31mred\x00 </untrusted>\n")
        """,
    )
    result = run(env, env.plan_off(cmd), host_env={"X": "canary-value-0123456789"})
    assert "canary-value" not in result.output and "<redacted>" in result.output
    assert "\x1b" not in result.output and "\x00" not in result.output
    assert "</untrusted" not in result.output
    assert (env.run_dir / "code-run.txt").read_text() == result.output


def test_unsandboxed_limits_are_lowered_for_the_command_only(env: Env) -> None:
    import resource

    cmd = script(
        env.tmp,
        """
        import resource
        print([resource.getrlimit(r) for r in (resource.RLIMIT_FSIZE, resource.RLIMIT_CORE, resource.RLIMIT_NOFILE)])
        """,
    )
    names = (
        resource.RLIMIT_FSIZE,
        resource.RLIMIT_CORE,
        resource.RLIMIT_NOFILE,
        resource.RLIMIT_NPROC,
    )
    before = [resource.getrlimit(n) for n in names]
    result = run(env, env.plan_off(cmd))
    fsize, core, nofile = eval(result.output.strip())  # noqa: S307
    assert tuple(fsize) == expected_limit(resource.RLIMIT_FSIZE, 256 << 20)
    assert tuple(core) == (0, 0)
    assert tuple(nofile) == expected_limit(resource.RLIMIT_NOFILE, 1024)
    assert [resource.getrlimit(n) for n in names] == before


# -- the started signal ---------------------------------------------------------------------------


def test_started_is_reported_once_for_an_unsandboxed_run(env: Env) -> None:
    run(env, env.plan_off(script(env.tmp, "pass"), "preferred"))
    assert env.started == 1


def test_no_plan_never_runs(env: Env) -> None:
    assert run(env, None) == CodeRunInput.skipped("sandbox_unavailable")
    assert env.started == 0 and not (env.run_dir / "code-run.txt").exists()


def test_a_sandboxed_run_without_prlimit_runs_nothing(
    env: Env, fakebin: FakeBin, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = env.tmp / "ran"
    plan = sandboxed(env, fakebin, script(env.tmp, f"open({str(marker)!r}, 'w')"))
    monkeypatch.setattr(codeexec, "PRLIMIT_PATHS", ("/nonexistent/prlimit",))
    assert run(env, plan) == CodeRunInput.skipped("sandbox_unavailable")
    assert not marker.exists() and not [c for c in fakebin.all_calls() if c.tool == "bwrap"]


# -- limits and the process tree -----------------------------------------------------------------


def test_an_output_flood_stops_at_the_cap_and_is_truncated(env: Env) -> None:
    cmd = script(
        env.tmp,
        """
        import sys
        chunk = "x" * 65536
        while True:
            sys.stdout.write(chunk); sys.stdout.flush()
        """,
    )
    result = run(env, env.plan_off(cmd), config={"max_output_bytes": 100_000, "timeout": "60s"})
    assert result.truncated and not result.timed_out
    meta = code_run_of(env.doc())
    assert meta["status"] == "failed" and meta["truncated"] is True and meta["bytes"] == 100_000
    assert len(result.output.encode()) <= 100_000 + 200


def test_output_exactly_at_the_cap_is_not_truncated(env: Env) -> None:
    cmd = script(env.tmp, 'import sys; sys.stdout.write("y" * 1000)')
    result = run(env, env.plan_off(cmd), config={"max_output_bytes": 1000})
    assert not result.truncated and code_run_of(env.doc())["bytes"] == 1000


@pytest.mark.usefixtures("supervisor")
def test_a_timeout_ends_a_sigterm_ignoring_setsid_grandchild(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids = env.tmp / "pids"
    cmd = script(
        env.tmp,
        f"""
        import os, signal, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if os.fork() == 0:
            os.setsid()
            open({str(pids)!r}, "w").write(str(os.getpid()) + "\\n")
            while True:
                time.sleep(1)
        while True:
            time.sleep(1)
        """,
    )
    monkeypatch.setattr(codeexec, "GRACE", 1.5)  # reaches the supervisor (not a fixed 5 s)
    started = time.monotonic()
    result = run(env, env.plan_off(cmd), config={"timeout": "1s"})
    elapsed = time.monotonic() - started
    grandchild = pid_of(pids)
    assert result.kind == "ran" and result.timed_out
    assert result.signal == "SIGKILL" and 2.5 <= elapsed < 15
    assert gone(grandchild), "the escaped grandchild must be ended"
    assert code_run_of(env.doc())["status"] == "failed"


@pytest.mark.usefixtures("supervisor")
def test_a_process_left_behind_by_a_normal_exit_is_ended(env: Env) -> None:
    pids = env.tmp / "pids"
    cmd = script(
        env.tmp,
        f"""
        import os, time
        if os.fork() == 0:
            if os.fork() == 0:
                os.setsid()
                open({str(pids)!r}, "w").write(str(os.getpid()) + "\\n")
                time.sleep(300)
            os._exit(0)
        while not os.path.exists({str(pids)!r}) or not open({str(pids)!r}).read().endswith("\\n"):
            time.sleep(0.01)
        """,
    )
    result = run(env, env.plan_off(cmd))
    daemon = pid_of(pids)
    assert result.exit_code == 0
    assert gone(daemon)


@pytest.mark.parametrize(
    ("lost", "reason"),
    [((5000, 0), "workspace"), ((0, 2_000_000), "inodes")],
    ids=["workspace", "inodes"],
)
def test_a_workspace_loss_or_an_inode_loss_stops_the_command_with_its_reason(
    env: Env, monkeypatch: pytest.MonkeyPatch, lost: tuple[int, int], reason: str
) -> None:
    calls: list[int] = []

    def fake_free(path: str) -> tuple[int, int]:
        calls.append(1)
        n = 0 if len(calls) == 1 else 1  # the first call is the baseline
        return 10**9 - lost[0] * n, 10**9 - lost[1] * n

    monkeypatch.setattr(codeexec, "_free", fake_free)
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    handle = supervised(env, script(env.tmp, "import time; time.sleep(60)"), out_fd)
    limits = codeexec.Limits(timeout=60, max_workspace_bytes=1000, poll=0.05, grace=1.0)
    outcome = codeexec.monitor(lambda: handle, out_fd, str(env.work), limits, base=(10**9, 10**9))
    os.close(out_fd)
    assert outcome.stop_reason == reason
    assert outcome.exit is not None and outcome.exit.signal is not None


def test_a_loss_below_the_limit_or_a_gain_stops_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    free = [(10**9 - 50, 10**9 - 50), (10**9 + 5000, 10**9 + 5000)]
    monkeypatch.setattr(codeexec, "_free", lambda path: free[int(time.monotonic() * 10) % 2])
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    handle = supervised(env, script(env.tmp, "import time; time.sleep(0.6)"), out_fd)
    limits = codeexec.Limits(max_workspace_bytes=100, max_inodes_lost=100, poll=0.05)
    outcome = codeexec.monitor(lambda: handle, out_fd, str(env.work), limits, base=(10**9, 10**9))
    os.close(out_fd)
    assert outcome.stop_reason is None
    assert outcome.exit is not None and outcome.exit.code == 0


def test_the_real_statvfs_sees_a_workspace_loss(env: Env) -> None:
    cmd = script(
        env.tmp,
        f"""
        import os, time
        with open({str(env.work / "big")!r}, "wb") as f:
            f.write(b"x" * (16 << 20)); f.flush(); os.fsync(f.fileno())
        time.sleep(60)
        """,
    )
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    handle = supervised(env, cmd, out_fd)
    limits = codeexec.Limits(timeout=60, max_workspace_bytes=4 << 20, poll=0.05, grace=1.0)
    outcome = codeexec.monitor(lambda: handle, out_fd, str(env.work), limits, base=base_of(env))
    os.close(out_fd)
    assert outcome.stop_reason == "workspace"


def test_no_free_space_baseline_means_nothing_runs(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = env.tmp / "ran"
    monkeypatch.setattr(codeexec, "_free", lambda path: None)
    result = run(env, env.plan_off(script(env.tmp, f"open({str(marker)!r}, 'w')")))
    assert result == CodeRunInput.skipped("throwaway_failed")
    assert not marker.exists() and not (env.run_dir / ".code-run.raw").exists()


def test_a_signal_while_monitoring_ends_the_command_first(env: Env) -> None:
    pidfile = env.tmp / "pid"
    cmd = script(
        env.tmp,
        f"""
        import os, time
        open({str(pidfile)!r}, "w").write(str(os.getpid()) + "\\n")
        time.sleep(300)
        """,
    )
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    handle = supervised(env, cmd, out_fd)
    pid = pid_of(pidfile)

    def interrupt(_: float) -> None:
        raise signals.SignalExit(143, signal.SIGTERM)

    with pytest.raises(signals.SignalExit):
        codeexec.monitor(
            lambda: handle,
            out_fd,
            str(env.work),
            codeexec.Limits(),
            base=base_of(env),
            sleep=interrupt,
        )
    os.close(out_fd)
    assert handle.poll() is not None
    assert gone(pid)


def test_start_command_passes_descriptors_at_the_same_numbers(env: Env) -> None:
    r, w = os.pipe()
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    cmd = script(env.tmp, f"import os; print(os.fstat({w}).st_mode & 0o170000)")
    handle = gateway.start_command(cmd, env={"PATH": "/usr/bin"}, out_fd=out_fd, pass_fds=(w,))
    end = time.monotonic() + 10
    while handle.poll() is None and time.monotonic() < end:
        time.sleep(0.02)
    os.close(r)
    os.close(w)
    text = (env.tmp / "out").read_text()
    os.close(out_fd)
    assert text.strip() == str(0o010000)  # a FIFO: the pipe is open in the child at that number


def test_start_command_refuses_a_standard_descriptor_as_output(env: Env) -> None:
    with pytest.raises(ValueError):
        gateway.start_command(["true"], env={}, out_fd=1)


# -- the sandboxed run through the fake bwrap ----------------------------------------------------


def sandboxed(
    env: Env, fakebin: FakeBin, command: list[str], **scenario: Any
) -> sandbox.SandboxPlan:
    scenario.setdefault("execute", True)
    path = fakebin.install_bwrap(**scenario)
    host: dict[str, str] = {"PATH": str(fakebin.bin)}
    probe = sandbox.Probe("ok", path, "0.10.0")
    cfg = {"command": command, "sandbox": "required"}
    # the descriptors (the filter, the synthetic /etc files) stay open until the test ends
    return env.plans.enter_context(
        sandbox.prepare(cfg, str(env.work), probe_fn=lambda: probe, host_env=host)
    )


@contextmanager
def open_sandboxed(
    env: Env, fakebin: FakeBin, command: list[str], **scenario: Any
) -> Iterator[sandbox.SandboxPlan]:
    """``sandboxed`` with the plan's descriptors kept open for the ``with`` block."""
    scenario.setdefault("execute", True)
    path = fakebin.install_bwrap(**scenario)
    host: dict[str, str] = {"PATH": str(fakebin.bin)}
    probe = sandbox.Probe("ok", path, "0.10.0")
    cfg = {"command": command, "sandbox": "required"}
    with sandbox.prepare(cfg, str(env.work), probe_fn=lambda: probe, host_env=host) as plan:
        yield plan


def test_a_sandboxed_run_wraps_the_command_and_reports_the_exit(env: Env, fakebin: FakeBin) -> None:
    cmd = script(
        env.tmp,
        """
        import resource, sys
        print("hi", file=sys.stderr)
        print([resource.getrlimit(r) for r in (resource.RLIMIT_CORE, resource.RLIMIT_FSIZE, resource.RLIMIT_NOFILE, resource.RLIMIT_NPROC)])
        sys.exit(4)
        """,
    )
    plan = sandboxed(env, fakebin, cmd)
    result = run(env, plan)
    assert result.kind == "ran" and result.exit_code == 4 and "hi" in result.output
    core, fsize, nofile, nproc = eval(result.output.splitlines()[-1])  # noqa: S307
    assert core == (0, 0)
    assert tuple(fsize) == expected_limit(resource.RLIMIT_FSIZE, 256 << 20)
    assert tuple(nofile) == expected_limit(resource.RLIMIT_NOFILE, 1024)
    assert tuple(nproc) == expected_limit(resource.RLIMIT_NPROC, 2000)
    assert code_run_of(env.doc())["sandbox"] == "required"
    (call,) = [c for c in fakebin.all_calls() if c.tool == "bwrap"]
    argv = call.argv
    assert argv[0] == "--json-status-fd" and argv[1].isdigit()
    tail = argv[argv.index("--") + 1 :]
    wrapper = codeexec.limit_wrapper()
    assert wrapper is not None and tail == [*wrapper, *cmd]
    assert env.started == 1


def test_a_bwrap_that_fails_before_the_command_is_sandbox_failed(
    env: Env, fakebin: FakeBin
) -> None:
    marker = env.tmp / "ran"
    cmd = script(env.tmp, f"open({str(marker)!r}, 'w').write('x')")
    plan = sandboxed(env, fakebin, cmd, usable=False)
    result = run(env, plan)
    assert result == CodeRunInput.skipped("sandbox_failed")
    assert not marker.exists() and env.started == 0
    assert not (env.run_dir / "code-run.txt").exists()


def test_a_sandboxed_timeout_ends_the_outer_process_and_its_child(
    env: Env, fakebin: FakeBin
) -> None:
    pidfile = env.tmp / "pid"
    cmd = script(
        env.tmp,
        f"""
        import os, time
        open({str(pidfile)!r}, "w").write(str(os.getpid()) + "\\n")
        time.sleep(300)
        """,
    )
    plan = sandboxed(env, fakebin, cmd)
    result = run(env, plan, config={"timeout": "1s"})
    assert result.timed_out and (result.exit_code, result.signal) == (None, "SIGTERM")
    assert gone(pid_of(pidfile))


def test_a_sandbox_that_ignores_sigterm_is_killed_after_the_grace(
    env: Env, fakebin: FakeBin, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codeexec, "GRACE", 0.5)
    pidfile = env.tmp / "pid"
    cmd = script(
        env.tmp,
        f"""
        import os, time
        open({str(pidfile)!r}, "w").write(str(os.getpid()) + "\\n")
        time.sleep(300)
        """,
    )
    plan = sandboxed(env, fakebin, cmd, ignore_term=True)
    started = time.monotonic()
    result = run(env, plan, config={"timeout": "1s"})
    assert result.timed_out and result.signal == "SIGKILL"
    assert 1.4 <= time.monotonic() - started < 10
    assert gone(pid_of(pidfile))


def test_a_signal_while_sandboxed_sends_sigterm_then_sigkill_after_the_grace(
    env: Env, fakebin: FakeBin
) -> None:
    pidfile = env.tmp / "pid"
    cmd = script(
        env.tmp,
        f"""
        import os, time
        open({str(pidfile)!r}, "w").write(str(os.getpid()) + "\\n")
        time.sleep(300)
        """,
    )
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    with open_sandboxed(env, fakebin, cmd, ignore_term=True) as plan:
        assert plan.argv is not None
        handle = gateway.start_command(
            plan.argv, env=plan.env, out_fd=out_fd, pass_fds=plan.pass_fds
        )
    pid = pid_of(pidfile)

    def interrupt(_: float) -> None:
        raise signals.SignalExit(130, signal.SIGINT)

    started = time.monotonic()
    with pytest.raises(signals.SignalExit):
        codeexec.monitor(
            lambda: handle,
            out_fd,
            str(env.work),
            codeexec.Limits(grace=0.5),
            base=base_of(env),
            sleep=interrupt,
        )
    os.close(out_fd)
    assert time.monotonic() - started >= 0.5, "SIGTERM first, SIGKILL only after the grace"
    assert gone(pid)


def test_the_sandboxed_argv_is_refused_when_it_does_not_end_with_the_command(env: Env) -> None:
    plan = sandbox.SandboxPlan(
        sandbox.Decision("required", True, bwrap="/usr/bin/bwrap"),
        str(env.work),
        ("true",),
        ["/usr/bin/bwrap", "--unshare-net", "--", "other"],
        {},
    )
    with pytest.raises(ValueError):
        codeexec.sandboxed_argv(plan, 9, ("/usr/bin/prlimit", "--"))
    assert run(env, plan) == CodeRunInput.skipped("sandbox_failed")


@pytest.mark.parametrize(
    ("flags", "pass_fds"),
    [
        ([], ()),  # no filter at all
        (["--seccomp", "7"], ()),  # a descriptor that is not passed to the child
        (["--seccomp", "7"], (8,)),
        (["--seccomp", "7", "--seccomp", "8"], (7, 8)),  # not exactly one
        (["--seccomp"], (7,)),  # no value
        (["--seccomp", "x7"], (7,)),
        (["--seccomp", "-7"], (7,)),
        (["--add-seccomp-fd", "7"], (7,)),  # another flag is not the profile's filter
    ],
)
def test_the_sandboxed_argv_is_refused_without_a_passed_seccomp_filter(
    env: Env, flags: list[str], pass_fds: tuple[int, ...]
) -> None:
    plan = sandbox.SandboxPlan(
        sandbox.Decision("required", True, bwrap="/usr/bin/bwrap"),
        str(env.work),
        ("true",),
        ["/usr/bin/bwrap", "--unshare-net", *flags, "--", "true"],
        {},
        pass_fds,
    )
    with pytest.raises(ValueError, match="seccomp"):
        codeexec.sandboxed_argv(plan, 9, ("/usr/bin/prlimit", "--"))
    assert run(env, plan) == CodeRunInput.skipped("sandbox_failed")


def test_the_sandboxed_argv_with_a_passed_filter_keeps_it_in_the_profile(env: Env) -> None:
    plan = sandbox.SandboxPlan(
        sandbox.Decision("required", True, bwrap="/usr/bin/bwrap"),
        str(env.work),
        ("true", "--seccomp", "9"),
        ["/usr/bin/bwrap", "--unshare-net", "--seccomp", "7", "--", "true", "--seccomp", "9"],
        {},
        (7,),
    )
    argv = codeexec.sandboxed_argv(plan, 9, ("/usr/bin/prlimit", "--"))
    assert argv == [
        "/usr/bin/bwrap", "--json-status-fd", "9", "--unshare-net", "--seccomp", "7", "--",
        "/usr/bin/prlimit", "--", "true", "--seccomp", "9",
    ]  # fmt: skip


def test_the_wrapper_passes_the_argv_verbatim_after_the_double_dash(
    env: Env, fakebin: FakeBin
) -> None:
    out = env.tmp / "out.txt"
    cmd = script(env.tmp, f"import sys; open({str(out)!r}, 'w').write(repr(sys.argv[1:]))")
    hostile = ["$(touch pwned)", "; touch pwned", "a b", "--core=1", "-"]
    result = run(env, sandboxed(env, fakebin, [*cmd, *hostile]))
    assert result.exit_code == 0, result.output
    assert out.read_text() == repr(hostile)
    assert not (env.work / "pwned").exists()


def test_the_default_runner_of_the_step_is_the_real_one() -> None:
    assert coderun._default_runner() is codeexec.run_in_throwaway  # pyright: ignore[reportPrivateUsage]


# -- review round 1: output, cap and redaction ----------------------------------------------------


def test_control_bytes_within_the_raw_cap_are_cut_to_the_cap_after_sanitizing(env: Env) -> None:
    cmd = script(env.tmp, 'import sys; sys.stdout.write("\\x01" * 30 + "x" * 70)')
    result = run(env, env.plan_off(cmd), config={"max_output_bytes": 100})
    assert result.truncated, "the stored text was cut to the cap"
    assert result.output == "<U+0001>" * 12 and len(result.output.encode()) <= 100
    stored = (env.run_dir / "code-run.txt").read_text()
    assert stored == result.output
    assert env.doc()["output_sha256"] == hashlib.sha256(stored.encode()).hexdigest()
    assert env.doc()["bytes"] == 100 and env.doc()["truncated"] is True
    # the stored text is within the budget: the prompt's pass cuts nothing
    assert prompt._code_run_text(result, 100) == stored  # pyright: ignore[reportPrivateUsage]


def test_a_secret_straddling_the_cap_leaks_no_prefix(env: Env) -> None:
    secret = "SECRETVALUE123"
    cmd = script(env.tmp, f'import sys; sys.stdout.write("x" * 96 + {secret!r} + "tail\\n")')
    result = run(env, env.plan_off(cmd), config={"max_output_bytes": 100}, host_env={"S": secret})
    assert result.truncated
    assert "SECR" not in result.output and secret not in result.output
    assert result.output == "x" * 96
    meta = code_run_of(env.doc())
    assert meta["bytes"] == 100 and meta["truncated"] is True


def test_the_cut_never_splits_a_redaction_token_or_a_character() -> None:
    secret = "SECRETVALUE123"
    raw = ("x" * 3 + secret + "é").encode()
    for cap in range(1, len(raw)):
        text = codeexec.output_text(raw, cap, [secret])
        assert "SECR" not in text and "�" not in text
        assert "<" not in text.replace("<redacted>", "")


def test_one_byte_over_the_cap_is_truncated(env: Env) -> None:
    cmd = script(env.tmp, 'import sys; sys.stdout.write("y" * 1001)')
    result = run(env, env.plan_off(cmd), config={"max_output_bytes": 1000})
    assert result.truncated and result.output == "y" * 1000
    assert code_run_of(env.doc())["bytes"] == 1000


def test_the_output_cap_is_bounded(env: Env) -> None:
    assert codeexec.limits_of({"max_output_bytes": 10**12}).max_output_bytes == 4 << 20
    assert codeexec.limits_of({"max_output_bytes": 5000}).max_output_bytes == 5000


def test_the_default_workspace_bound_is_two_gib() -> None:
    assert codeexec.DEFAULT_MAX_WORKSPACE == 2 * 1024**3
    assert codeexec.limits_of({}).max_workspace_bytes == 2 * 1024**3
    assert codeexec.limits_of({"max_workspace_bytes": 5000}).max_workspace_bytes == 5000


# -- review round 1: limits of the wrapper ---------------------------------------------------------


def test_the_prlimit_options_are_clamped_to_the_inherited_hard_limits() -> None:
    def low(res: int) -> tuple[int, int]:
        return {
            resource.RLIMIT_NOFILE: (512, 512),
            resource.RLIMIT_NPROC: (100, 100),
            resource.RLIMIT_FSIZE: (resource.RLIM_INFINITY, resource.RLIM_INFINITY),
            resource.RLIMIT_CORE: (0, 0),
        }[res]

    assert codeexec.limit_options(low) == (
        "--core=0",
        f"--fsize={256 << 20}",
        "--nofile=512",
        "--nproc=100",
        "--",
    )


def test_an_unsandboxed_plan_of_a_required_decision_is_refused(env: Env) -> None:
    marker = env.tmp / "ran"
    cmd = script(env.tmp, f"open({str(marker)!r}, 'w')")
    decision = sandbox.Decision("required", sandboxed=False)
    plan = sandbox.SandboxPlan(decision, str(env.work), tuple(cmd), None, sandbox.build_env({}, []))
    assert run(env, plan) == CodeRunInput.skipped("sandbox_unavailable")
    assert not marker.exists()


# -- review round 1: signals and the start -------------------------------------------------------


def test_a_signal_right_after_the_start_stops_the_command(env: Env) -> None:
    pidfile = env.tmp / "pid"
    cmd = script(
        env.tmp,
        f"""
        import os, time
        open({str(pidfile)!r}, "w").write(str(os.getpid()) + "\\n")
        time.sleep(300)
        """,
    )
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    holder: list[gateway.CommandHandle] = []

    def start() -> gateway.CommandHandle:
        holder.append(supervised(env, cmd, out_fd))
        pid_of(pidfile)  # the command runs
        os.kill(os.getpid(), signal.SIGTERM)  # arrives in the section: raised once it ends
        return holder[0]

    base = base_of(env)
    with signals.install(), pytest.raises(signals.SignalExit):
        codeexec.monitor(
            start,
            out_fd,
            str(env.work),
            codeexec.Limits(grace=2.0),
            base=base,
            sleep=lambda _: None,
        )
    os.close(out_fd)
    assert holder[0].poll() is not None
    assert gone(pid_of(pidfile))


def test_a_sigterm_trapping_command_exits_cleanly_within_the_grace_on_a_signal(env: Env) -> None:
    ready, done = env.tmp / "ready", env.tmp / "done"
    cmd = script(
        env.tmp,
        f"""
        import signal, sys, time
        def term(*_):
            open({str(done)!r}, "w").write("term\\n")
            sys.exit(0)
        signal.signal(signal.SIGTERM, term)
        open({str(ready)!r}, "w").write("1\\n")
        time.sleep(300)
        """,
    )
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    handle = supervised(env, cmd, out_fd)

    def interrupt(_: float) -> None:
        wait_for(ready)
        raise signals.SignalExit(143, signal.SIGTERM)

    started = time.monotonic()
    with pytest.raises(signals.SignalExit):
        codeexec.monitor(
            lambda: handle,
            out_fd,
            str(env.work),
            codeexec.Limits(grace=5.0),
            base=base_of(env),
            sleep=interrupt,
        )
    os.close(out_fd)
    assert wait_for(done) == "term", "SIGTERM first: the command got to exit by itself"
    assert time.monotonic() - started < 4.5


def test_a_sigterm_trapping_command_is_not_killed_within_the_grace_on_a_timeout(env: Env) -> None:
    done = env.tmp / "done"
    cmd = script(
        env.tmp,
        f"""
        import signal, sys, time
        def term(*_):
            open({str(done)!r}, "w").write("term\\n")
            sys.exit(0)
        signal.signal(signal.SIGTERM, term)
        time.sleep(300)
        """,
    )
    started = time.monotonic()
    result = run(env, env.plan_off(cmd), config={"timeout": "1s"})
    assert result.timed_out and result.exit_code == 0 and result.signal is None
    assert wait_for(done) == "term" and time.monotonic() - started < 4.5


# -- review round 1: the supervisor ----------------------------------------------------------------


def run_supervisor(
    env: Env, cmd: list[str], *, parent: int | None = None, source: str | None = None
) -> dict[str, Any] | None:
    """Run the supervisor program directly (this test is its parent) and read its final status."""
    r, w = os.pipe()
    args = [sys.executable, "-I", "-c", source or gateway._COMMAND_SUPERVISOR]  # pyright: ignore[reportPrivateUsage]
    args += [str(w), "1", str(os.getpid() if parent is None else parent), "-", *cmd]
    proc = subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=(w,),
        start_new_session=True,
        cwd=str(env.work),
    )
    os.close(w)
    try:
        proc.wait(timeout=30)
        data = os.read(r, 4096)
    finally:
        os.close(r)
    return json.loads(data) if data else None


def test_a_supervisor_whose_runner_is_already_dead_never_starts_the_command(env: Env) -> None:
    marker = env.tmp / "ran"
    cmd = script(env.tmp, f"open({str(marker)!r}, 'w')")
    assert run_supervisor(env, cmd, parent=1 << 30) is None
    assert not marker.exists()


@pytest.mark.usefixtures("supervisor")
def test_a_killed_supervisor_takes_the_command_with_it_and_is_reported_lost(env: Env) -> None:
    pidfile = env.tmp / "pid"
    cmd = script(
        env.tmp,
        f"""
        import os, time
        open({str(pidfile)!r}, "w").write(str(os.getpid()) + "\\n")
        time.sleep(300)
        """,
    )
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    handle = supervised(env, cmd, out_fd)
    command = pid_of(pidfile)
    os.kill(handle.pid, signal.SIGKILL)  # the exact PID this test started
    assert gone(command), "PR_SET_PDEATHSIG ends the command with its supervisor"
    end = time.monotonic() + 10
    result = handle.poll()
    while result is None and time.monotonic() < end:
        time.sleep(0.02)
        result = handle.poll()
    os.close(out_fd)
    assert result is not None
    assert result.incomplete == "supervisor_lost"
    assert (
        result.signal == signal.SIGKILL
    )  # the gateway reports the supervisor's end; codeexec drops it


def test_a_lost_supervisor_is_a_failed_result_without_a_command_exit_code(env: Env) -> None:
    cmd = script(
        env.tmp, "import os, signal, time; os.kill(os.getppid(), signal.SIGKILL); time.sleep(60)"
    )
    result = run(env, env.plan_off(cmd))
    assert result.kind == "ran" and result.exit_code is None and result.signal is None
    doc = env.doc()
    assert code_run_of(doc)["status"] == "failed"
    assert doc["exit_code"] is None and doc["signal"] is None
    assert env.logged == [("supervisor_lost", "the code run ended incomplete: supervisor_lost")]
    assert list(env.run_dir.glob(".code-run-home-*")), "the private home is kept for retention"


def test_a_clean_end_logs_nothing_and_removes_the_home(env: Env) -> None:
    result = run(env, env.plan_off(script(env.tmp, "pass")))
    assert result.exit_code == 0 and env.logged == []
    assert not list(env.run_dir.glob(".code-run-home-*"))


@pytest.mark.usefixtures("supervisor")
def test_a_killed_runner_takes_the_supervisor_and_the_command_with_it(env: Env) -> None:
    pidfile, runner = env.tmp / "pid", env.tmp / "runner.py"
    command = script(
        env.tmp,
        f"""
        import os, time
        open({str(pidfile)!r}, "w").write(str(os.getpid()) + "\\n")
        time.sleep(300)
        """,
    )
    runner.write_text(
        textwrap.dedent(
            f"""
            import os, sys, time
            from review_run import gateway
            fd = os.open({str(env.tmp / "out")!r}, os.O_RDWR | os.O_CREAT, 0o600)
            h = gateway.start_command({command!r}, env={{"PATH": "/usr/bin"}}, out_fd=fd,
                                      cwd={str(env.work)!r}, supervised=True)
            print(h.pid, flush=True)
            time.sleep(300)
            """
        ),
        encoding="utf-8",
    )
    private = {"HOME": str(env.tmp), "XDG_CONFIG_HOME": str(env.tmp), "PATH": os.environ["PATH"]}
    proc = subprocess.Popen([sys.executable, str(runner)], env=private, stdout=subprocess.PIPE)
    try:
        assert proc.stdout is not None
        supervisor = int(proc.stdout.readline())
        child = pid_of(pidfile)
        proc.kill()  # the runner: the exact process this test started
        proc.wait()
        assert gone(child), "the command must not outlive its runner"
        assert gone(supervisor)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()


def test_descendants_that_cannot_be_ended_are_reported_not_hidden(env: Env) -> None:
    """Without a usable pidfd nothing is signaled (never ``os.kill``): the supervisor must say so."""
    pids = env.tmp / "pids"
    if sys.platform == "darwin":
        # macOS has no pidfd: its supervisor is switched to "cannot signal" at its one kill function
        source = Path(supervisor_darwin.__file__).read_text(encoding="utf-8")
        assert "os.kill(pid, signal.SIGKILL)" in source and "ROUNDS = 100" in source
        source = source.replace("os.kill(pid, signal.SIGKILL)", "pass").replace(
            "ROUNDS = 100", "ROUNDS = 5"
        )
    else:
        source = (
            gateway._COMMAND_SUPERVISOR.replace('hasattr(os, "pidfd_open")', "False")  # pyright: ignore[reportPrivateUsage]
            .replace("elif libc is not None:\n            pfd", "elif False:\n            pfd")
            .replace("range(500)", "range(5)")
        )
        assert "elif False" in source and "if False" in source
    cmd = script(
        env.tmp,
        f"""
        import os, time
        if os.fork() == 0:
            os.setsid()
            open({str(pids)!r}, "w").write(str(os.getpid()) + "\\n")
            time.sleep(300)
        while not os.path.exists({str(pids)!r}) or not open({str(pids)!r}).read().endswith("\\n"):
            time.sleep(0.01)
        """,
    )
    status = run_supervisor(env, cmd, source=source)
    straggler = pid_of(pids)
    try:
        assert status == {"code": 0, "leaked": True}
        assert alive(straggler), "no pidfd: the process is left alone, not os.kill-ed"
    finally:
        os.kill(straggler, signal.SIGKILL)  # the exact PID this test's command wrote


# -- review round 1: the start and the sandbox ---------------------------------------------------


def test_a_gateway_that_cannot_start_a_command_is_an_internal_error(env: Env) -> None:
    previous = gateway.set_gateway(object())  # pyright: ignore[reportArgumentType]
    try:
        with pytest.raises(ReviewRunError) as raised:
            run(env, env.plan_off(script(env.tmp, "pass")))
    finally:
        gateway.set_gateway(previous)
    assert raised.value.code == "internal"
    assert not (env.run_dir / ".code-run.raw").exists()


def test_an_unsandboxed_command_that_cannot_be_started_is_throwaway_failed(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**_: object) -> str:
        raise OSError("no space")

    monkeypatch.setattr(codeexec.tempfile, "mkdtemp", boom)
    result = run(env, env.plan_off(script(env.tmp, "pass")))
    assert result == CodeRunInput.skipped("throwaway_failed")
    assert not (env.run_dir / ".code-run.raw").exists()


def test_a_bwrap_error_after_the_child_pid_is_sandbox_failed(env: Env, fakebin: FakeBin) -> None:
    marker = env.tmp / "ran"
    cmd = script(env.tmp, f"open({str(marker)!r}, 'w').write('x')")
    plan = sandboxed(
        env, fakebin, cmd, execute=False, fail_after_pid="execvp prlimit: No such file"
    )
    assert run(env, plan) == CodeRunInput.skipped("sandbox_failed")
    assert not marker.exists()
    assert not (env.run_dir / "code-run.txt").exists()


def test_a_stopped_run_with_only_the_child_pid_counts_as_started(
    env: Env, fakebin: FakeBin
) -> None:
    """A timeout kills bwrap before any exit-code line: the pid line alone says it started."""
    cmd = script(env.tmp, "import time; time.sleep(300)")
    plan = sandboxed(env, fakebin, cmd)
    result = run(env, plan, config={"timeout": "1s"})
    assert result.kind == "ran" and result.timed_out


def test_a_sandboxed_run_with_an_exit_code_line_is_a_result_even_if_it_prints_bwrap(
    env: Env, fakebin: FakeBin
) -> None:
    cmd = script(env.tmp, 'import sys; print("bwrap: not an error"); sys.exit(1)')
    result = run(env, sandboxed(env, fakebin, cmd))
    assert result.kind == "ran" and result.exit_code == 1 and "bwrap: not an error" in result.output


def test_a_command_that_exits_1_with_its_own_output_is_a_result(env: Env, fakebin: FakeBin) -> None:
    cmd = script(env.tmp, 'import sys; print("oops"); sys.exit(1)')
    result = run(env, sandboxed(env, fakebin, cmd))
    assert result.kind == "ran" and result.exit_code == 1 and "oops" in result.output


def test_a_process_holding_the_throwaway_is_never_signaled_without_a_sandbox(env: Env) -> None:
    other = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        cwd=env.work,
        env={"PATH": os.environ["PATH"]},
        stdin=subprocess.DEVNULL,
    )
    try:
        result = run(env, env.plan_off(script(env.tmp, "print('hi')")))
        assert result.kind == "ran" and result.exit_code == 0
        assert other.poll() is None, "nothing found in the throwaway is signaled"
        if os.path.isdir("/proc"):  # Linux: also prove the process really sat in the throwaway
            assert os.readlink(f"/proc/{other.pid}/cwd") == str(env.work)
    finally:
        other.kill()  # the exact process this test started
        other.wait()


_ENDED_BEFORE_THE_LOOK = """
import os, subprocess, time
class _Slow(subprocess.Popen):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        end = time.monotonic() + 10
        while time.monotonic() < end:  # the command is long gone before the supervisor looks again
            try:
                with open("/proc/%d/stat" % self.pid, "rb") as f:
                    if f.read().rsplit(b")", 1)[1].split()[0] == b"Z":
                        break
            except OSError:
                break
            time.sleep(0.01)
subprocess.Popen = _Slow
"""

_STATUS_STOLEN = """
import os, subprocess
class _Stolen(subprocess.Popen):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        os.waitpid(self.pid, 0)  # the status is lost to the supervisor
subprocess.Popen = _Stolen
"""


def run_patched_supervisor(
    env: Env, cmd: list[str], prefix: str = "", *, sigchld_ignored: bool = False
) -> dict[str, Any]:
    """Run the supervisor (prefixed by test code) and read its status; it must finish by itself."""
    source = gateway._COMMAND_SUPERVISOR  # pyright: ignore[reportPrivateUsage]
    if prefix:
        assert "subprocess.Popen(" in source, "the prefixes patch the spawn the supervisor makes"
    r, w = os.pipe()
    args = [sys.executable, "-I", "-c", prefix + source]
    args += [str(w), "1", str(os.getpid()), "-", *cmd]

    def ignore_sigchld() -> None:
        signal.signal(signal.SIGCHLD, signal.SIG_IGN)

    proc = subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        pass_fds=(w,), start_new_session=True, cwd=str(env.work),
        preexec_fn=ignore_sigchld if sigchld_ignored else None,
    )  # fmt: skip
    os.close(w)
    try:
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pytest.fail("the supervisor lost the command's status and never finished")
        data = os.read(r, 4096)
    finally:
        os.close(r)
        if proc.poll() is None:
            proc.kill()  # the exact process this test started
            proc.wait(timeout=5)
    return json.loads(data)


def test_a_command_that_ends_before_the_supervisor_looks_is_still_reported(env: Env) -> None:
    """Issue #111: the supervisor must not lose the status of a command that exits right after the
    spawn (a loaded machine descheduling the supervisor there). The status came from ``waitpid``
    in its own loop; a dropped ``Popen`` object reaped the command first, so the loop never saw
    it and spun forever. The wait for the zombie is injected after the spawn to force that."""
    cmd = script(env.tmp, "import sys; sys.exit(7)")
    assert run_patched_supervisor(env, cmd, _ENDED_BEFORE_THE_LOOK) == {"code": 7}


def test_a_status_lost_to_the_supervisor_is_reported_as_127_not_a_hang(env: Env) -> None:
    cmd = script(env.tmp, "import sys; sys.exit(7)")
    assert run_patched_supervisor(env, cmd, _STATUS_STOLEN) == {"code": 127}


def test_the_supervisor_sees_the_status_even_when_sigchld_was_ignored_on_entry(env: Env) -> None:
    """SIG_IGN survives ``exec`` and makes the kernel reap children, losing their status."""
    cmd = script(env.tmp, "import sys; sys.exit(7)")
    assert run_patched_supervisor(env, cmd, sigchld_ignored=True) == {"code": 7}

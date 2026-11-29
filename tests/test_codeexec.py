"""The code-run runner (issue #34): the process tree, the limits and the result mapping.

Real processes run here, but only this test's own scripts (under ``tmp_path``) and the fake
``bwrap``; nothing untrusted is executed. A sandboxed run goes through the fake ``bwrap`` in its
``execute`` mode (it runs the command on the host, models no namespace), so what these tests prove
about the sandbox is the argv, the status descriptor, the wrapper's limits and the kill order, not
the isolation: that is issue #36's suite against the real program.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import os
import signal
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from review_run import codeexec, coderun, gateway, sandbox, signals
from review_run.coderun import RunContext
from review_run.meta import code_run_of
from review_run.prompt import CodeRunInput
from tests.fakes import FakeBin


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
        )

    def doc(self) -> dict[str, Any]:
        return json.loads((self.run_dir / "code-run.json").read_text())


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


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
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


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
    assert fsize[1] <= 256 << 20 and core == (0, 0) and nofile[1] <= 1024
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


def test_a_timeout_ends_a_sigterm_ignoring_setsid_grandchild(env: Env) -> None:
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
    started = time.monotonic()
    result = run(env, env.plan_off(cmd), config={"timeout": "1s"})
    grandchild = pid_of(pids)
    assert result.kind == "ran" and result.timed_out
    assert result.signal == "SIGKILL" and time.monotonic() - started < 15
    assert gone(grandchild), "the escaped grandchild must be ended"
    assert code_run_of(env.doc())["status"] == "failed"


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


@pytest.mark.parametrize("lost", [(5000, 0), (0, 2_000_000)], ids=["workspace", "inodes"])
def test_a_workspace_loss_or_an_inode_loss_stops_the_command(
    env: Env, monkeypatch: pytest.MonkeyPatch, lost: tuple[int, int]
) -> None:
    calls: list[int] = []

    def fake_free(path: str) -> tuple[int, int]:
        calls.append(1)
        n = 0 if len(calls) == 1 else 1  # the first call is the baseline
        return 10**9 - lost[0] * n, 10**9 - lost[1] * n

    monkeypatch.setattr(codeexec, "_free", fake_free)
    cmd = script(env.tmp, "import time; time.sleep(60)")
    result = run(env, env.plan_off(cmd), config={"max_workspace_bytes": 1000, "timeout": "60s"})
    assert result.kind == "ran" and result.signal is not None and not result.timed_out
    assert not result.truncated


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
    handle = gateway.start_command(
        cmd, env={"PATH": "/usr/bin"}, out_fd=out_fd, cwd=str(env.work), supervised=True
    )
    pid = pid_of(pidfile)

    def interrupt(_: float) -> None:
        raise signals.SignalExit(143, signal.SIGTERM)

    with pytest.raises(signals.SignalExit):
        codeexec.monitor(handle, out_fd, str(env.work), codeexec.Limits(), sleep=interrupt)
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
    path = fakebin.install_bwrap(execute=True, **scenario)
    host: dict[str, str] = {"PATH": str(fakebin.bin)}
    probe = sandbox.Probe("ok", path, "0.10.0")
    cfg = {"command": command, "sandbox": "required"}
    # the plan is used after the ``with`` ends; the tests have no ``ro_binds``, so no descriptors
    with sandbox.prepare(cfg, str(env.work), probe_fn=lambda: probe, host_env=host) as plan:
        return plan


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
    assert fsize[1] <= 256 << 20 and nofile[1] <= 1024 and nproc[1] <= 2000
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
    # the fake ends with 143 (its call recorder handles SIGTERM); the real bwrap dies by the signal
    assert result.timed_out and (result.exit_code, result.signal) in {
        (143, None),
        (None, "SIGTERM"),
    }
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


def test_a_signal_while_sandboxed_kills_without_grace(env: Env, fakebin: FakeBin) -> None:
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
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    assert plan.argv is not None
    handle = gateway.start_command(plan.argv, env=plan.env, out_fd=out_fd, pass_fds=plan.pass_fds)
    pid = pid_of(pidfile)

    def interrupt(_: float) -> None:
        raise signals.SignalExit(130, signal.SIGINT)

    with pytest.raises(signals.SignalExit):
        codeexec.monitor(handle, out_fd, str(env.work), codeexec.Limits(), sleep=interrupt)
    os.close(out_fd)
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

"""The portable (macOS) supervisor of the unsandboxed code run (issue #156).

The first half tests its parts with fake process tables, on every OS. The second half runs the
real program against real processes. It needs only ``ps``, so Linux runs it too (the gateway is
told the platform is macOS); on macOS it is the supervisor the code run really uses.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from review_run import gateway
from review_run import supervisor_darwin as sd
from tests.test_codeexec import Env, alive, gone, pid_of, run, script

# -- parts, with fake tables ---------------------------------------------------------------------

TABLE = """\
  10     1    10 Ss   Thu Dec  4 10:00:00 2026
  11    10    10 S    Thu Dec  4 10:00:01 2026
  12    11    12 S    Thu Dec  4 10:00:02 2026
  13     1    13 S    Thu Dec  4 10:00:03 2026
  14    13    13 Z    Thu Dec  4 10:00:04 2026
 garbage
  x     1     1 S    Thu Dec  4 10:00:05 2026
"""


def table(text: str = TABLE) -> sd.Table:
    return sd.parse_table(text)


def test_the_table_is_parsed_with_its_start_time_and_zombies_marked() -> None:
    parsed = table()
    assert sorted(parsed) == [10, 11, 12, 13, 14]
    assert parsed[12] == sd.Proc(11, 12, "Thu Dec 4 10:00:02 2026", False)
    assert parsed[14].dead and not parsed[13].dead


def test_the_marker_is_found_only_as_a_whole_variable_with_the_runs_token() -> None:
    text = "\n".join(
        [
            "  21 /usr/bin/python3 x.py HOME=/h RR_CODE_RUN=abc123 PATH=/bin",
            "  22 /usr/bin/python3 x.py RR_CODE_RUN=abc1234",
            "  23 /usr/bin/python3 x.py XRR_CODE_RUN=abc123",
            "  24 sleep 1 RR_CODE_RUN=abc123",
            "  not-a-pid RR_CODE_RUN=abc123",
            "",
        ]
    )
    assert sd.marked_pids(text, "abc123") == {21, 24}


def tracker(**kw: Any) -> sd.Tracker:
    return sd.Tracker(10, 10, **kw)


def test_the_children_of_the_supervisor_are_walked_down() -> None:
    t = tracker()
    t.update(table())
    assert sorted(t.known) == [11, 12]  # 13 is not below 10; 10 itself is never its own target


def test_a_recorded_process_stays_ours_after_it_was_reparented() -> None:
    t = tracker()
    t.update(table())
    after = table(
        "  10     1    10 Ss   Thu Dec  4 10:00:00 2026\n"
        "  12     1    12 S    Thu Dec  4 10:00:02 2026\n"  # its parent (11) ended
    )
    t.update(after)
    assert list(t.known) == [12]


def test_a_reused_pid_is_dropped_because_its_start_time_differs() -> None:
    t = tracker()
    t.update(table())
    reused = table(
        "  10     1    10 Ss   Thu Dec  4 10:00:00 2026\n"
        "  12     1    12 S    Thu Dec  4 11:11:11 2026\n"
    )
    t.update(reused)
    assert t.known == {}


def test_a_process_never_seen_below_the_supervisor_is_found_by_the_marker() -> None:
    t = tracker()
    t.update(table(), marked={13})
    assert 13 in t.known


def test_a_marked_pid_that_is_gone_or_excluded_is_ignored() -> None:
    t = tracker(exclude={13})
    t.update(table(), marked={13, 999})
    assert 13 not in t.known and 999 not in t.known


def test_the_members_of_the_group_are_found_even_when_nothing_links_them_to_the_supervisor() -> (
    None
):
    t = tracker()
    t.update(
        table(
            "  10 1 10 Ss x\n".replace("x", "Thu Dec 4 10:00:00 2026")
            + "  30 1 10 S Thu Dec 4 10:00:09 2026\n"
        )
    )
    assert list(t.known) == [30]


def test_a_zombie_is_not_a_target() -> None:
    t = tracker()
    t.update(table("  10 1 10 Ss Thu Dec 4 10:00:00 2026\n  11 10 10 Z Thu Dec 4 10:00:01 2026\n"))
    assert t.known == {}


def test_end_all_kills_until_the_table_is_empty() -> None:
    t = tracker()
    live = {11, 12}
    killed: list[int] = []

    def read() -> sd.Table:
        return {p: v for p, v in table().items() if p in live | {10}}

    def kill(pid: int) -> None:
        killed.append(pid)
        live.discard(pid)

    assert sd.end_all(
        t, "tok", read_table=read, read_marked=lambda _t: set(), kill=kill, sleep=lambda _s: None
    )
    assert sorted(killed) == [11, 12]


def test_end_all_reports_what_it_cannot_end() -> None:
    t = tracker()
    assert not sd.end_all(
        t,
        "tok",
        rounds=3,
        read_table=table,
        read_marked=lambda _t: set(),
        kill=lambda _p: None,
        sleep=lambda _s: None,
    )
    assert sorted(t.known) == [11, 12]


def test_end_all_cannot_say_it_is_clean_without_a_table() -> None:
    assert not sd.end_all(
        tracker(),
        "tok",
        rounds=2,
        read_table=lambda: None,
        read_marked=lambda _t: set(),
        sleep=lambda _s: None,
    )


def test_an_unreadable_environment_scan_does_not_make_a_clean_run_leaked() -> None:
    t = tracker()
    assert sd.end_all(
        t,
        "tok",
        read_table=lambda: {10: table()[10]},
        read_marked=lambda _t: None,
        sleep=lambda _s: None,
    )


def test_pid_one_and_zero_are_never_signaled(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append(pid))
    for pid in (0, 1, -5):
        sd.kill_pid(pid)
    assert sent == []


def test_the_program_is_chosen_by_platform() -> None:
    assert gateway._supervisor_program("linux")[-2:] == ["-c", gateway._COMMAND_SUPERVISOR]  # pyright: ignore[reportPrivateUsage]
    assert gateway._supervisor_program("darwin")[-1] == str(gateway._DARWIN_SUPERVISOR)  # pyright: ignore[reportPrivateUsage]
    assert Path(gateway._DARWIN_SUPERVISOR).is_file()  # pyright: ignore[reportPrivateUsage]


# -- the real program ----------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


@pytest.fixture
def portable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway, "_PLATFORM", "darwin")


def lines(path: Path) -> list[int]:
    return [int(x) for x in path.read_text().split()]


def wait_lines(path: Path, count: int, seconds: float = 10.0) -> list[int]:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if path.exists() and len(path.read_text().split()) >= count:
            return lines(path)
        time.sleep(0.02)
    raise AssertionError(f"{path.name} has fewer than {count} lines")


@pytest.mark.usefixtures("portable")
def test_a_background_child_that_ignores_sigterm_is_ended_by_a_timeout(env: Env) -> None:
    pids = env.tmp / "pids"
    cmd = script(
        env.tmp,
        f"""
        import os, signal, time
        if os.fork() == 0:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            open({str(pids)!r}, "w").write(str(os.getpid()) + "\\n")
            while True:
                time.sleep(1)
        while True:
            time.sleep(1)
        """,
    )
    result = run(env, env.plan_off(cmd), config={"timeout": "1s"})
    child = pid_of(pids)
    assert result.kind == "ran" and result.timed_out, result
    assert gone(child), "the SIGTERM-ignoring background child must be ended"


@pytest.mark.usefixtures("portable")
def test_a_double_forked_setsid_daemon_is_ended_or_reported(env: Env) -> None:
    """The case the process table alone can miss (the daemon is re-parented before a sample): the
    marker in its inherited environment finds it. Either it is gone, or the run is ``leaked``."""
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
    try:
        assert result.kind == "ran"
        assert gone(daemon) or result.incomplete == "leaked", result
        assert gone(daemon), (
            "the marker finds an escaped daemon: it must be ended, not just reported"
        )
    finally:
        if alive(daemon):
            os.kill(daemon, signal.SIGKILL)  # the exact PID this test's command wrote


@pytest.mark.usefixtures("portable")
def test_a_timeout_reports_the_timeout_and_the_kill_signal(env: Env) -> None:
    cmd = script(env.tmp, "import time\nwhile True:\n    time.sleep(1)\n")
    result = run(env, env.plan_off(cmd), config={"timeout": "1s"})
    assert result.kind == "ran" and result.timed_out, result
    assert result.signal in ("SIGTERM", "SIGKILL"), result
    assert env.doc()["timed_out"] is True and env.doc()["status"] == "failed"


def run_source(env: Env, source: str, cmd: list[str]) -> dict[str, Any]:
    """Run a (modified) copy of the supervisor directly; this test is its parent."""
    program = env.tmp / "supervisor_copy.py"
    program.write_text(source, encoding="utf-8")
    r, w = os.pipe()
    proc = subprocess.Popen(
        [sys.executable, "-I", str(program), str(w), "1", str(os.getpid()), "-", *cmd],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=(w,),
        start_new_session=True,
        cwd=str(env.work),
    )
    os.close(w)
    try:
        proc.wait(timeout=60)
        data = os.read(r, 4096)
    finally:
        os.close(r)
        if proc.poll() is None:
            proc.kill()  # the exact process this test started
            proc.wait(timeout=5)
    return json.loads(data)


def test_a_process_that_cannot_be_ended_is_reported_leaked_not_hidden(env: Env) -> None:
    """Signals disabled in a copy of the supervisor: what it finds but cannot end is reported."""
    source = Path(sd.__file__).read_text(encoding="utf-8")
    assert "os.kill(pid, signal.SIGKILL)" in source and "ROUNDS = 100" in source
    source = source.replace("os.kill(pid, signal.SIGKILL)", "pass").replace(
        "ROUNDS = 100", "ROUNDS = 5"
    )
    pids = env.tmp / "pids"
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
    status = run_source(env, source, cmd)
    straggler = pid_of(pids)
    try:
        assert status == {"code": 0, "leaked": True}
        assert alive(straggler), "the copy never signals: the process is still there"
    finally:
        os.kill(straggler, signal.SIGKILL)  # the exact PID this test's command wrote


def test_the_status_of_a_plain_command_is_its_exit_code(env: Env) -> None:
    source = Path(sd.__file__).read_text(encoding="utf-8")
    assert run_source(env, source, script(env.tmp, "import sys; sys.exit(7)")) == {"code": 7}


def test_the_guardian_ends_the_group_of_a_supervisor_that_was_killed(
    env: Env, portable: None
) -> None:
    pids = env.tmp / "pids"
    cmd = script(
        env.tmp,
        f"""
        import os, time
        if os.fork() == 0:
            open({str(pids)!r}, "a").write(str(os.getpid()) + "\\n")
            time.sleep(300)
        open({str(pids)!r}, "a").write(str(os.getpid()) + "\\n")
        time.sleep(300)
        """,
    )
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    handle = gateway.start_command(
        cmd, env={"PATH": "/usr/bin"}, out_fd=out_fd, cwd=str(env.work), supervised=True
    )
    members = wait_lines(pids, 2)
    os.kill(handle.pid, signal.SIGKILL)  # the exact PID this test started
    try:
        assert all(gone(m) for m in members), "the guardian ends every member of the group"
    finally:
        handle.stop(0.0)
        os.close(out_fd)


def test_a_daemon_that_was_never_sampled_is_found_by_the_marker(env: Env) -> None:
    """Sampling switched off (a copy of the supervisor that reads the table once, before the command
    forks anything): only the marker in the inherited environment can find the re-parented daemon."""
    source = Path(sd.__file__).read_text(encoding="utf-8")
    assert "SAMPLE = 0.1" in source
    source = source.replace("SAMPLE = 0.1", "SAMPLE = 100000.0")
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
    status = run_source(env, source, cmd)
    daemon = pid_of(pids)
    try:
        assert status == {"code": 0}, status
        assert gone(daemon), "the marker must find it"
    finally:
        if alive(daemon):
            os.kill(daemon, signal.SIGKILL)  # the exact PID this test's command wrote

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

    def read(_left: float) -> sd.Table:
        return {p: v for p, v in table().items() if p in live | {10}}

    def kill(pid: int) -> None:
        killed.append(pid)
        live.discard(pid)

    assert sd.end_all(
        t,
        "tok",
        read_table=read,
        read_marked=lambda _t, _s: set(),
        kill=kill,
        sleep=lambda _s: None,
    )
    assert sorted(killed) == [11, 12]


def test_end_all_reports_what_it_cannot_end() -> None:
    t = tracker()
    assert not sd.end_all(
        t,
        "tok",
        rounds=3,
        read_table=lambda _s: table(),
        read_marked=lambda _t, _s: set(),
        kill=lambda _p: None,
        sleep=lambda _s: None,
    )
    assert sorted(t.known) == [11, 12]


def test_end_all_cannot_say_it_is_clean_without_a_table() -> None:
    assert not sd.end_all(
        tracker(),
        "tok",
        rounds=2,
        read_table=lambda _s: None,
        read_marked=lambda _t, _s: set(),
        sleep=lambda _s: None,
    )


def test_a_final_clean_up_whose_environment_scan_never_succeeds_is_reported_leaked() -> None:
    assert not sd.end_all(
        tracker(),
        "tok",
        rounds=5,
        read_table=lambda _s: {10: table()[10]},
        read_marked=lambda _t, _s: None,
        sleep=lambda _s: None,
    )


def test_one_failed_environment_scan_followed_by_a_good_one_is_a_clean_run() -> None:
    scans = iter([None, set()])
    assert sd.end_all(
        tracker(),
        "tok",
        read_table=lambda _s: {10: table()[10]},
        read_marked=lambda _t, _s: next(scans),
        sleep=lambda _s: None,
    )


def test_end_all_reads_the_environment_before_the_table() -> None:
    order: list[str] = []

    def read_table(_s: float) -> sd.Table:
        order.append("table")
        return {10: table()[10]}

    def read_marked(_t: str, _s: float) -> set[int]:
        order.append("scan")
        return set()

    assert sd.end_all(
        tracker(), "tok", read_table=read_table, read_marked=read_marked, sleep=lambda _s: None
    )
    assert order == ["scan", "table"]


def test_end_all_is_bounded_by_a_deadline_that_counts_slow_reads() -> None:
    now = [0.0]
    given: list[float] = []

    def slow(*args: Any) -> None:
        timeout = args[-1]
        given.append(timeout)
        now[0] += min(timeout, 4.0)  # a ps that takes 4 s, or all it is given

    def read_marked(token: str, timeout: float) -> None:
        slow(token, timeout)

    def read_table(timeout: float) -> None:
        slow(timeout)

    def sleep(seconds: float) -> None:
        now[0] += seconds

    assert not sd.end_all(
        tracker(),
        "tok",
        bound=10.0,
        read_table=read_table,
        read_marked=read_marked,
        sleep=sleep,
        clock=lambda: now[0],
    )
    assert now[0] <= 10.0 + 1e-9, now[0]
    assert all(g <= 10.0 for g in given)
    assert given[-1] < 4.0, "the last read got only what was left"


def test_a_hanging_environment_scan_does_not_starve_the_table_read_and_the_kill() -> None:
    now = [0.0]
    killed: list[int] = []

    def hang(_t: str, timeout: float) -> None:
        now[0] += timeout  # the scan uses everything it is given, then fails
        return None

    def read_table(timeout: float) -> sd.Table | None:
        return table() if timeout > 0 else None

    assert not sd.end_all(
        tracker(),
        "tok",
        bound=10.0,
        read_table=read_table,
        read_marked=hang,
        kill=killed.append,
        sleep=lambda s: now.__setitem__(0, now[0] + s),
        clock=lambda: now[0],
    )
    assert 11 in killed and 12 in killed


def test_a_hanging_scan_in_the_running_loop_still_leaves_time_for_the_table() -> None:
    now = [0.0]

    def hang(_t: str, timeout: float) -> None:
        now[0] += timeout
        return None

    def read_table(timeout: float) -> sd.Table | None:
        return table() if timeout > 0 else None

    got, found, _started = sd.read_both(
        "tok", marked=True, read_table=read_table, read_marked=hang, clock=lambda: now[0]
    )
    assert got is not None and found is None


def test_the_scan_is_given_at_most_half_of_what_is_left() -> None:
    given: list[float] = []

    def read_marked(_t: str, timeout: float) -> set[int]:
        given.append(timeout)
        return set()

    sd.read_both(
        "tok",
        marked=True,
        read_table=lambda _s: table(),
        read_marked=read_marked,
        clock=lambda: 0.0,
    )
    assert given == [sd.PS_TIMEOUT / 2]


NEWER = (
    "  10     1    10 Ss   Thu Dec  4 10:00:00 2026\n"
    "  40     1    40 S    Thu Dec  4 10:00:30 2026\n"  # started after the scan began
)
SCAN_AT = 1796378420.0  # 10:00:20 UTC on that day


def test_a_marked_pid_that_started_after_the_scan_began_is_not_recorded() -> None:
    t = tracker()
    t.update(table(NEWER), marked={40}, scan_start=SCAN_AT)
    assert t.known == {}


def test_a_marked_pid_that_started_before_the_scan_began_is_recorded() -> None:
    for start in ("10:00:05", "10:00:20"):
        t = tracker()
        t.update(table(NEWER.replace("10:00:30", start)), marked={40}, scan_start=SCAN_AT)
        assert list(t.known) == [40]


def test_a_hanging_ps_is_cut_off_at_the_timeout_it_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "ps"
    fake.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    fake.chmod(0o700)
    monkeypatch.setattr(sd, "PS", str(fake))
    start = time.monotonic()
    assert sd.snapshot(0.3) is None
    assert sd.scan("tok", 0.3) is None
    assert sd.snapshot(0.0) is None
    assert time.monotonic() - start < 5


def test_a_record_is_written_whole_even_when_a_write_takes_part_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    got = bytearray()
    calls = {"n": 0}

    def fake_write(fd: int, data: bytes | memoryview) -> int:
        calls["n"] += 1
        if calls["n"] == 2:
            raise InterruptedError
        part = bytes(data[:7])
        got.extend(part)
        return len(part)

    monkeypatch.setattr(os, "write", fake_write)
    sd._tell(99, "x" * 100)  # pyright: ignore[reportPrivateUsage]
    assert bytes(got) == b"x" * 100 + b"\n"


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
    try:
        assert result.kind == "ran" and result.timed_out, result
        assert gone(child), "the SIGTERM-ignoring background child must be ended"
    finally:
        if alive(child):
            os.kill(child, signal.SIGKILL)  # the exact PID this test's command wrote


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
    pids = env.tmp / "pids"
    cmd = script(
        env.tmp,
        f"""
        import os, time
        open({str(pids)!r}, "w").write(str(os.getpid()) + "\\n")
        while True:
            time.sleep(1)
        """,
    )
    result = run(env, env.plan_off(cmd), config={"timeout": "1s"})
    command = pid_of(pids)
    try:
        assert result.kind == "ran" and result.timed_out, result
        assert result.signal in ("SIGTERM", "SIGKILL"), result
        assert env.doc()["timed_out"] is True and env.doc()["status"] == "failed"
    finally:
        if alive(command):
            os.kill(command, signal.SIGKILL)  # the exact PID this test's command wrote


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
    members: list[int] = []
    try:
        members = wait_lines(pids, 2)
        os.kill(handle.pid, signal.SIGKILL)  # the exact PID this test started
        assert all(gone(m) for m in members), "the guardian ends every member of the group"
    finally:
        handle.stop(0.0)
        os.close(out_fd)
        for m in lines(pids) if pids.exists() else members:
            if alive(m):
                os.kill(m, signal.SIGKILL)  # the exact PIDs this test's command wrote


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


def test_the_guardian_has_the_token_even_when_the_supervisor_dies_before_its_first_record(
    env: Env,
) -> None:
    """A copy that starts a marked daemon and kills itself before any record of known processes:
    only the token sent first lets the guardian find the daemon by its marker."""
    source = Path(sd.__file__).read_text(encoding="utf-8")
    anchor = "    env[MARKER] = token\n"
    assert source.count(anchor) == 1
    pids = env.tmp / "pids"
    source = source.replace(
        anchor,
        anchor
        + "    daemon = subprocess.Popen(['/bin/sleep', '300'], env=env, start_new_session=True,"
        + " stdin=subprocess.DEVNULL)\n"
        + f"    open({str(pids)!r}, 'w').write(str(daemon.pid) + '\\n')\n"
        + "    os.kill(me, signal.SIGKILL)\n",
    )
    program = env.tmp / "supervisor_copy.py"
    program.write_text(source, encoding="utf-8")
    r, w = os.pipe()
    daemon = 0
    proc = subprocess.Popen(
        [sys.executable, "-I", str(program), str(w), "1", str(os.getpid()), "-", "/bin/true"],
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
        daemon = pid_of(pids)
        assert gone(daemon, 15.0), "the guardian must find the daemon by the marker it was sent"
    finally:
        os.close(r)
        if proc.poll() is None:
            proc.kill()  # the exact process this test started
            proc.wait(timeout=5)
        if daemon and alive(daemon):
            os.kill(daemon, signal.SIGKILL)  # the exact PID the copy wrote


# -- the command in a session of its own (the Seatbelt run) --------------------------------------


def test_a_second_group_is_tracked_when_one_is_added() -> None:
    t = tracker()
    t.groups.add(40)
    t.update(
        table(
            "  10 1 10 Ss Thu Dec 4 10:00:00 2026\n"
            "  40 1 40 Ss Thu Dec 4 10:00:09 2026\n"
            "  41 1 40 S Thu Dec 4 10:00:10 2026\n"
        )
    )
    assert sorted(t.known) == [40, 41]


def test_the_flags_of_the_supervisor_are_limits_and_session_or_a_dash() -> None:
    assert gateway._supervisor_flags(False, False) == "-"  # pyright: ignore[reportPrivateUsage]
    assert gateway._supervisor_flags(True, False) == "limits"  # pyright: ignore[reportPrivateUsage]
    assert gateway._supervisor_flags(True, True) == "limits,session"  # pyright: ignore[reportPrivateUsage]


def _session_probe(env: Env, own_session: bool, portable: None) -> tuple[int, int, int, int]:
    """Run a command that writes its pid, its session and its parent; the supervisor's session."""
    out = env.tmp / "ids"
    cmd = script(
        env.tmp,
        f"""
        import os
        open({str(out)!r}, "w").write(f"{{os.getpid()}} {{os.getsid(0)}} {{os.getppid()}} {{os.getsid(os.getppid())}}\\n")
        """,
    )
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    handle = gateway.start_command(
        cmd,
        env={"PATH": "/usr/bin"},
        out_fd=out_fd,
        cwd=str(env.work),
        supervised=True,
        own_session=own_session,
    )
    try:
        done = None
        end = time.monotonic() + 30
        while done is None and time.monotonic() < end:
            done = handle.poll()
            time.sleep(0.05)
        assert done is not None and done.code == 0, done
        pid, sid, ppid, supervisor_sid = (int(x) for x in out.read_text().split())
        return pid, sid, ppid, supervisor_sid
    finally:
        handle.stop(0.0)
        os.close(out_fd)


def test_the_command_leads_a_session_of_its_own_with_the_session_flag(
    env: Env, portable: None
) -> None:
    pid, sid, ppid, supervisor_sid = _session_probe(env, True, portable)
    assert sid == pid != supervisor_sid and supervisor_sid == ppid


def test_the_command_stays_in_the_session_of_the_supervisor_without_it(
    env: Env, portable: None
) -> None:
    pid, sid, ppid, supervisor_sid = _session_probe(env, False, portable)
    assert sid == supervisor_sid == ppid and sid != pid


def test_the_supervisor_ends_the_group_of_a_command_in_a_session_of_its_own(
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
        cmd,
        env={"PATH": "/usr/bin"},
        out_fd=out_fd,
        cwd=str(env.work),
        supervised=True,
        own_session=True,
        grace=0.5,
    )
    members: list[int] = []
    try:
        members = wait_lines(pids, 2)
        done = handle.stop(0.5)
        assert done is not None
        assert all(gone(m) for m in members), "the stop reaches the command's own group"
    finally:
        os.close(out_fd)
        for m in lines(pids) if pids.exists() else members:
            if alive(m):
                os.kill(m, signal.SIGKILL)  # the exact PIDs this test's command wrote


def test_the_guardian_ends_a_command_in_a_session_of_its_own_when_the_supervisor_is_killed(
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
        cmd,
        env={"PATH": "/usr/bin"},
        out_fd=out_fd,
        cwd=str(env.work),
        supervised=True,
        own_session=True,
    )
    members: list[int] = []
    try:
        members = wait_lines(pids, 2)
        os.kill(handle.pid, signal.SIGKILL)  # the exact PID this test started
        assert all(gone(m) for m in members), "the guardian ends the command's own group"
    finally:
        handle.stop(0.0)
        os.close(out_fd)
        for m in lines(pids) if pids.exists() else members:
            if alive(m):
                os.kill(m, signal.SIGKILL)  # the exact PIDs this test's command wrote


def test_the_guardian_ends_an_unrecorded_unmarked_member_of_the_commands_own_group(
    env: Env,
) -> None:
    """Sampling switched off and the supervisor killed: a forked, non-setsid member of the command
    that cleared its environment, re-parented to init, is known neither by the table nor by the marker; only the group of
    the command, sent to the guardian, reaches it."""
    source = Path(sd.__file__).read_text(encoding="utf-8")
    assert "SAMPLE = 0.1" in source
    source = source.replace("SAMPLE = 0.1", "SAMPLE = 100000.0")
    program = env.tmp / "supervisor_copy.py"
    program.write_text(source, encoding="utf-8")
    pids = env.tmp / "pids"
    cmd = script(
        env.tmp,
        f"""
        import os, time
        if os.fork() == 0:
            if os.fork() == 0:
                open({str(pids)!r}, "a").write(str(os.getpid()) + "\\n")
                os.execve("/bin/sleep", ["sleep", "300"], {{}})
            os._exit(0)
        open({str(pids)!r}, "a").write(str(os.getpid()) + "\\n")
        time.sleep(300)
        """,
    )
    r, w = os.pipe()
    proc = subprocess.Popen(
        [sys.executable, "-I", str(program), str(w), "1", str(os.getpid()), "session", *cmd],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=(w,),
        start_new_session=True,
        cwd=str(env.work),
    )
    os.close(w)
    members: list[int] = []
    try:
        members = wait_lines(pids, 2)
        proc.kill()  # the exact process this test started (the supervisor)
        proc.wait(timeout=5)
        assert all(gone(m, 15.0) for m in members), "the guardian ends the command's own group"
    finally:
        os.close(r)
        if proc.poll() is None:
            proc.kill()  # the exact process this test started
            proc.wait(timeout=5)
        for m in lines(pids) if pids.exists() else members:
            if alive(m):
                os.kill(m, signal.SIGKILL)  # the exact PIDs this test's command wrote


def test_the_record_names_the_commands_group_only_when_there_is_one() -> None:
    assert json.loads(sd.record("t", {}, [])) == {"token": "t", "known": {}}
    assert json.loads(sd.record("t", {5: "x"}, [77])) == {
        "token": "t",
        "known": {"5": "x"},
        "groups": [77],
    }


def test_only_real_foreign_group_ids_are_accepted_from_a_record() -> None:
    assert sd.valid_groups([77, 1, 0, -3, "9", True, 10, 11, None], {10, 11}) == [77]
    assert sd.valid_groups("nope", set()) == []


def test_the_linux_supervisor_never_gets_the_session_flag(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []

    class Fake:
        pid = 1
        returncode = 0

        def poll(self) -> int:
            return 0

        def wait(self, *_a: Any, **_k: Any) -> int:
            return 0

    def spy(args: Any, *_a: Any, **_kw: Any) -> Any:
        seen.append(list(args))
        return Fake()

    monkeypatch.setattr(gateway.subprocess, "Popen", spy)
    monkeypatch.setattr(gateway, "_PLATFORM", "linux")  # the Linux supervisor, on any host
    out_fd = os.open(env.tmp / "out", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        gateway.start_command(
            ["/bin/true"], env={"PATH": "/usr/bin"}, out_fd=out_fd, supervised=True,
            limits=True, own_session=True,
        )  # fmt: skip
    finally:
        os.close(out_fd)
    assert any("limits" in a for a in seen)
    assert not any("session" in a or "limits,session" in a for a in seen)

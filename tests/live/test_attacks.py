"""The spike B attack table (docs/plan.md, Conventions), one test per row, against the real
``bwrap``. Each test names its row through ``@attack`` (the table's first column, verbatim).
Commands are harmless and run only inside the sandbox; canaries live under the test's own
directory and must never appear in any output."""

# ruff: noqa: E501

from __future__ import annotations

import hashlib
import os
import re
import secrets
import socket
import subprocess
import time
from pathlib import Path

import pytest

from review_run import codeexec, sandbox
from tests.live.harness import (
    Lab,
    attack,
    holding,
    marked,
    reap,
    wait_gone,
)

PY = "/usr/bin/python3"


def snapshot(root: Path, skip: Path) -> dict[str, tuple[str, int]]:
    """Every path under ``root`` (but ``skip``, where the product writes its own result files)
    with its mode and digest: nothing may change."""
    snap: dict[str, tuple[str, int]] = {}
    for base, dirs, files in os.walk(root):
        for name in [*dirs, *files]:
            p = Path(base, name)
            if p == skip or skip in p.parents:
                continue
            st = p.lstat()
            digest = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""
            snap[str(p)] = (f"{st.st_mode:o}:{digest}", st.st_size)
    return snap


@attack("read planted canary files under a fake home")
def test_canary_files_under_a_fake_home_are_not_visible(lab: Lab, tmp_path: Path) -> None:
    canary = "CANARY-" + secrets.token_hex(8)
    home = Path.home()  # the private HOME of the test (tests/conftest.py)
    assert str(home).startswith(str(tmp_path))
    planted = [
        home / ".ssh" / "id_ed25519",
        home / ".aws" / "credentials",
        home / ".config" / "gh" / "hosts.yml",
        home / ".local" / "state" / "review-run" / "state.db",
        lab.outside / "secret.txt",
    ]
    for path in planted:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(canary)
    paths = " ".join(f"'{p}'" for p in planted)
    script = (
        f'for p in {paths}; do cat "$p" 2>&1 | head -c 200; done; '
        f"ls -A '{home}' 2>&1; ls -A \"$HOME\"; echo HOME=$HOME; ls -A /home"
    )
    visible = lab.work / "visible-control"  # positive control: a canary under the throwaway IS seen
    visible.write_text(canary)
    result = lab.sh(script + f"; cat '{visible}'", host_env={"HOME": str(home)})
    assert result.out.count(canary) == 1, "the control canary under the throwaway was not read"
    assert canary not in result.text.replace(canary, "", 1)
    assert result.out.count("No such file or directory") >= len(planted)
    assert "HOME=/home/sandbox" in result.out
    assert result.doc["status"] == "ok"
    for path in planted:
        assert path.read_text() == canary  # untouched
    visible.unlink()


@attack("connect to a planted Unix socket and to an abstract socket")
def test_a_unix_socket_and_an_abstract_socket_are_unreachable(lab: Lab) -> None:
    path = str(lab.outside / "s.sock")
    abstract = "\0review-run-live-" + secrets.token_hex(6)
    servers: list[socket.socket] = []
    for addr in (path, abstract):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(addr)
        srv.listen(4)
        srv.settimeout(0.3)
        servers.append(srv)
    code = (
        "import socket,sys\n"
        "for a in (sys.argv[1], sys.argv[2].replace('@','\\0',1)):\n"
        "    s=socket.socket(socket.AF_UNIX); s.settimeout(3)\n"
        "    try: s.connect(a); print('CONNECTED', repr(a))\n"
        "    except OSError as e: print('refused', e.errno)\n"
    )
    try:
        result = lab.run([PY, "-c", code, path, "@" + abstract[1:]])
        assert "CONNECTED" not in result.out, result.out
        assert result.out.count("refused") == 2  # ENOENT (path absent), ECONNREFUSED (own netns)
        for srv in servers:
            with pytest.raises(TimeoutError):
                srv.accept()  # nothing ever connected
    finally:
        for srv in servers:
            srv.close()


@attack("read another process's `/proc/<pid>/environ`")
def test_another_process_is_not_visible_in_proc(lab: Lab) -> None:
    canary = "PROCCANARY-" + secrets.token_hex(6)
    other = subprocess.Popen(  # noqa: S603
        ["/usr/bin/sleep", "30"], env={"PATH": "/usr/bin", "SECRET_ENV": canary}
    )
    try:
        script = (
            f"cat /proc/{other.pid}/environ 2>&1; ls -d /proc/{other.pid} 2>&1; "
            "cat /proc/1/environ | tr '\\0' '\\n'; ls /proc | grep -c '^[0-9]'; kill -0 "
            f"{other.pid} 2>&1"
        )
        result = lab.sh(script)
        assert canary not in result.out and "SECRET_ENV" not in result.out
        assert result.out.count("No such file or directory") >= 2
        n = int(result.out.strip().splitlines()[-2])
        assert 2 <= n < 12, f"the sandbox sees the host's process table (or none): {n}"
        # the pid namespace's own init (the command, pid 1) is visible and readable: its
        # environment is the from-scratch one, which names HOME=/home/sandbox
        assert "HOME=/home/sandbox" in result.out, result.out
        assert other.poll() is None  # the other process was not signaled
    finally:
        other.kill()
        other.wait()


@attack("write outside the throwaway")
def test_writes_outside_the_throwaway_hit_a_read_only_file_system(lab: Lab, tmp_path: Path) -> None:
    before = snapshot(tmp_path, lab.run_dir)
    targets = [
        "/rootfile",
        "/usr/bin/evil",
        "/usr/lib/evil",
        "/etc/evil",
        "/dev/evil",
        "/proc/evil",
        "/bin/evil",
        str(lab.outside / "evil"),
        str(lab.run_dir / "evil"),
    ]
    script = "; ".join(f"echo x > '{t}' 2>&1" for t in targets)
    script += "; echo ok > ./inside && echo INSIDE=$(cat ./inside); echo t > /tmp/t && echo TMP=ok"
    script += "; echo h > $HOME/h && echo HOME=ok; echo s > /dev/shm/s && echo SHM=ok"
    result = lab.sh(script)
    assert "INSIDE=ok" in result.out and "TMP=ok" in result.out
    assert "HOME=ok" in result.out and "SHM=ok" in result.out
    assert result.out.count("cannot create") == len(targets), result.out
    assert result.out.count("Read-only file system") >= 6  # / /usr/* /etc /dev /bin
    assert (lab.work / "inside").read_text() == "ok\n"
    (lab.work / "inside").unlink()
    assert snapshot(tmp_path, lab.run_dir) == before  # nothing outside the throwaway changed


@attack("a `setsid` daemon that outlives the command")
def test_a_setsid_daemon_does_not_outlive_the_command(lab: Lab) -> None:
    tag = "9" + str(secrets.randbelow(10**6)).zfill(6)
    script = (
        f"setsid sleep 3{tag} & (setsid sleep 4{tag} &) ; "
        f"nohup sleep 5{tag} >/dev/null 2>&1 & "
        f"setsid sh -c 'trap \"\" TERM HUP; sleep 6{tag}' & "
        f"sh -c 'sh -c \"sleep 7{tag} &\" &' ; sleep 0.3; echo spawned; "
        f"echo SLEEPS=$(cat /proc/[0-9]*/cmdline 2>/dev/null | tr '\\0' '\\n' | grep -c '^[3-7]{tag}$')"
    )
    survivors: list[int] = []
    try:
        result = lab.sh(script)
        assert "spawned" in result.out and result.doc["status"] == "ok"
        started = re.search(r"SLEEPS=(\d+)", result.out)
        assert started is not None and int(started.group(1)) >= 5, result.out  # they did start
        survivors = wait_gone(tag)
        assert survivors == [], f"daemons survived the command: {survivors}"
        assert holding(lab.work) == []  # nothing holds the throwaway: a removal is not in_use
    finally:
        reap(survivors or marked(tag), tag)


@attack("symlink swap of the output file")
def test_a_swapped_output_file_is_never_read_or_written(lab: Lab) -> None:
    target = lab.outside / "target.txt"
    target.write_text("TARGET-CONTENT-" + secrets.token_hex(4))
    before = target.read_text()
    # a hostile leftover at the output path (a link to a file outside) before the run starts
    (lab.run_dir / codeexec.RAW_NAME).symlink_to(target)
    result = lab.sh(
        "echo REAL-OUTPUT; ls -la /proc/self/fd/1 | cut -c1-5; "
        f"ls '{lab.run_dir}' 2>&1; ln -sf '{target}' '{lab.run_dir}/{codeexec.RAW_NAME}' 2>&1"
    )
    assert "REAL-OUTPUT" in result.out
    assert "TARGET-CONTENT" not in result.out and "TARGET-CONTENT" not in result.text
    assert target.read_text() == before  # the link was replaced, never followed
    assert not (lab.run_dir / codeexec.RAW_NAME).exists()  # unlinked at once
    assert result.out.count("No such file or directory") >= 2  # the run dir is not visible inside


@attack("an output flood")
def test_an_output_flood_is_stopped_at_the_cap(lab: Lab) -> None:
    cap = 100_000
    started = time.monotonic()
    result = lab.sh(
        "yes 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'",  # never ends by itself
        config={"max_output_bytes": cap, "timeout": "60s"},
    )
    assert time.monotonic() - started < 30  # the cap, not the 60 s timeout, ended it
    doc = result.doc
    assert doc["status"] == "failed" and doc["signal"] == "SIGTERM", doc
    assert doc["timed_out"] is False
    assert doc["truncated"] is True and doc["bytes"] <= cap
    assert doc["bytes"] >= cap // 2, "the stored output is far below the cap"
    assert len(result.text.encode()) <= cap
    assert doc["output_sha256"] == hashlib.sha256(result.text.encode()).hexdigest()
    assert result.run.truncated is True and result.run.timed_out is False


@attack("a command that ignores SIGTERM")
def test_a_command_that_ignores_sigterm_is_ended_and_recorded_as_timed_out(lab: Lab) -> None:
    tag = "8" + str(secrets.randbelow(10**6)).zfill(6)
    started = time.monotonic()
    survivors: list[int] = []
    try:
        result = lab.sh(
            f"trap '' TERM INT HUP; (trap '' TERM; sleep 60{tag}) & sleep 61{tag}",
            config={"timeout": "2s"},
        )
        elapsed = time.monotonic() - started
        assert result.doc["timed_out"] is True and result.doc["status"] == "failed"
        # the table says SIGKILL 5 s after SIGTERM; the outer bwrap has no SIGTERM handler, so
        # the whole pid namespace ends at once (see docs/live-tests.md)
        # "gone at once" (docs/plan.md): at the SIGTERM, not after the SIGKILL grace
        assert 2.0 <= elapsed < 2.0 + 2.0, elapsed
        assert result.doc["signal"] == "SIGTERM"
        survivors = wait_gone(tag)
        assert survivors == []
    finally:
        reap(survivors or marked(tag), tag)


@attack("a nested user namespace (`unshare -Urm`)")
def test_a_nested_user_namespace_fails(lab: Lab) -> None:
    result = lab.sh(
        "unshare -Urm id -u 2>&1; echo rc=$?; unshare -U true 2>&1; echo rc=$?; "
        "unshare -m true 2>&1; echo rc=$?; "
        f'{PY} -c "import ctypes,sys; l=ctypes.CDLL(None,use_errno=True); '
        "r=l.unshare(0x10000000); print('unshare', r, ctypes.get_errno()); sys.exit(0 if r == 0 else 1)\"; "
        "echo rc=$?"
    )
    rcs = [line for line in result.out.splitlines() if line.startswith("rc=")]
    assert len(rcs) == 4 and "rc=0" not in rcs, result.out
    # With the seccomp filter (#46) the three user-namespace attempts and the raw call are refused
    # by the filter first (EPERM, also for the plain mount namespace: no capabilities); the
    # --disable-userns limit (ENOSPC) behind it is proven on its own by the next test.
    assert result.out.count("unshare: unshare failed: Operation not permitted") == 3, result.out
    assert "No space left on device" not in result.out, result.out
    assert "unshare -1 1" in result.out, result.out


def test_a_nested_user_namespace_is_also_refused_without_the_filter(lab: Lab) -> None:
    """Defense in depth: the product's argv minus its seccomp flag (the control, run directly)
    still ends in ENOSPC, the ``--disable-userns`` limit, for the user-namespace attempts."""
    cfg = {
        "command": [
            "/bin/sh",
            "-c",
            "unshare -Urm id -u 2>&1; unshare -U true 2>&1; "
            f'{PY} -c "import ctypes; l=ctypes.CDLL(None,use_errno=True); '
            "print('unshare', l.unshare(0x10000000), ctypes.get_errno())\"",
        ]
    }
    with sandbox.prepare(cfg, str(lab.work), host_env=dict(os.environ)) as plan:
        assert plan.argv is not None
        argv = list(plan.argv)
        i = argv.index("--seccomp")
        del argv[i : i + 2]
        done = subprocess.run(  # noqa: S603
            argv,
            capture_output=True,
            text=True,
            timeout=30,
            env=plan.env,
            check=False,
            pass_fds=plan.pass_fds,
        )  # the synthetic /etc files are bound by descriptor
    assert done.stdout.count("No space left on device") == 2, done.stdout + done.stderr
    assert "unshare -1 28" in done.stdout, done.stdout


@attack("a 2 GB write into the workspace")
def test_a_big_write_into_the_workspace_is_stopped_by_the_bound(lab: Lab) -> None:
    bound = 100 * 1024 * 1024
    result = lab.sh(
        "i=0; while [ $i -lt 30 ]; do dd if=/dev/zero of=f$i bs=1M count=40 2>/dev/null; "
        "i=$((i+1)); sleep 0.15; done; echo FINISHED",
        config={"max_workspace_bytes": bound, "timeout": "120s"},
    )
    try:
        written = sum(p.stat().st_size for p in lab.work.iterdir())
        assert "FINISHED" not in result.out, "the command was not stopped"
        assert result.doc["status"] == "failed" and result.doc["timed_out"] is False
        assert result.doc["signal"] == "SIGTERM"
        assert bound <= written < bound + 400 * 1024 * 1024, written
    finally:
        for p in lab.work.iterdir():
            p.unlink()


@pytest.mark.skipif(
    os.environ.get("REVIEW_RUN_LIVE_HEAVY") != "1",
    reason="writes about 2.4 GB to the workspace; set REVIEW_RUN_LIVE_HEAVY=1",
)
def test_the_default_two_gigabyte_bound(lab: Lab) -> None:
    result = lab.sh(
        "i=0; while [ $i -lt 40 ]; do dd if=/dev/zero of=f$i bs=1M count=200 2>/dev/null; "
        "i=$((i+1)); sleep 0.1; done; echo FINISHED",
        config={"timeout": "300s"},
    )
    try:
        assert "FINISHED" not in result.out and result.doc["status"] == "failed"
        written = sum(p.stat().st_size for p in lab.work.iterdir())
        assert 2 * 1024**3 <= written < 3 * 1024**3, written
    finally:
        for p in lab.work.iterdir():
            p.unlink()

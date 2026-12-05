"""The bubblewrap profile and runner behaviors that the fake ``tests/fakebin/_bwrap.py`` only
assumes (issues #33, #34, #35 and #42 list them): argument semantics, descriptors, mounts,
limits, process ends and the status descriptor. Real ``bwrap``, harmless commands."""

# ruff: noqa: E501

from __future__ import annotations

import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from review_run import codeexec, sandbox, seccomp
from tests.live.harness import Lab, alive, gone, holding, marked, reap, wait_gone, with_argv

PY = "/usr/bin/python3"
BASE = ["--ro-bind", "/", "/", "--unshare-user"]


def bwrap_path() -> str:
    found = sandbox.probe().path
    assert found is not None
    return found


def clean_env() -> dict[str, str]:
    return {"PATH": sandbox.SANDBOX_PATH, "LANG": "C"}


def raw(
    args: list[str], *, timeout: float = 20.0, pass_fds: tuple[int, ...] = ()
) -> subprocess.CompletedProcess[str]:
    """Run the real ``bwrap`` directly with ``args`` (a flag-semantics probe, no product code)."""
    return subprocess.run(  # noqa: S603
        [bwrap_path(), *args], capture_output=True, text=True, timeout=timeout,
        env=clean_env(), pass_fds=pass_fds, check=False,
    )  # fmt: skip


def need_free(path: Path, minimum: int = 1024**3) -> None:
    """Skip, saying why, when the file system under ``path`` has less than ``minimum`` bytes free
    (the tests that fill the throwaway must not fill a small disk)."""
    stat = os.statvfs(path)
    free = stat.f_bavail * stat.f_frsize
    if free < minimum:
        pytest.skip(f"only {free >> 20} MiB free under {path}, this test needs {minimum >> 20} MiB")


# -- the probe and the flags the profile uses --------------------------------------------------


def test_the_probe_accepts_this_bubblewrap(bwrap_ok: None) -> None:
    found = sandbox.probe()
    assert found.state == "ok" and found.path is not None and os.path.isabs(found.path)
    assert found.version is not None
    parts = tuple(int(x) for x in found.version.split("."))
    assert parts >= (0, 10, 0), found.version
    helped = raw(["--help"])
    text = helped.stdout + helped.stderr
    for flag in sandbox.REQUIRED_HELP_FLAGS:
        assert flag in text, flag


def test_a_missing_bwrap_is_unavailable_and_preferred_lowers(
    bwrap_ok: None, tmp_path: Path
) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    absent = sandbox.probe(host_env={"PATH": str(empty)})
    assert absent.state == "unavailable"
    with pytest.raises(sandbox.SandboxSkip) as skip:
        sandbox.decide("required", lambda: absent)
    assert skip.value.reason == "sandbox_unavailable"
    lowered = sandbox.decide("preferred", lambda: absent)
    assert lowered.lowered and not lowered.sandboxed


# -- argument semantics ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "order",
    [
        ["--unshare-user", "--disable-userns", "--cap-drop", "ALL"],
        ["--unshare-user", "--cap-drop", "ALL", "--disable-userns"],
        ["--cap-drop", "ALL", "--unshare-user", "--disable-userns"],
        ["--cap-drop", "ALL", "--disable-userns", "--unshare-user"],
        ["--disable-userns", "--unshare-user", "--cap-drop", "ALL"],
        ["--disable-userns", "--cap-drop", "ALL", "--unshare-user"],
    ],
    ids=lambda o: " ".join(o).replace("--", ""),
)
def test_disable_userns_with_cap_drop_works_in_any_order(bwrap_ok: None, order: list[str]) -> None:
    nested = ["--unshare-pid", "--", "/usr/bin/unshare", "-U", "true"]
    done = raw(["--ro-bind", "/", "/", *order, *nested])
    # bwrap itself started (the failure, if any, is the nested unshare: that must fail)
    assert "Unknown option" not in done.stderr and "requires" not in done.stderr, done.stderr
    assert done.returncode != 0 and "unshare failed" in done.stderr, done.stderr
    # the control: the same flags minus --disable-userns let the nested namespace be created
    free = [a for a in order if a != "--disable-userns"]
    control = raw(["--ro-bind", "/", "/", *free, *nested])
    assert control.returncode == 0, control.stderr
    ok = raw(["--ro-bind", "/", "/", *order, "--", "true"])
    assert ok.returncode == 0, ok.stderr


def test_disable_userns_without_unshare_user_is_refused(bwrap_ok: None) -> None:
    done = raw(["--ro-bind", "/", "/", "--disable-userns", "--", "true"])
    # recorded in docs/live-tests.md; the profile always passes --unshare-user
    assert done.returncode != 0 and "unshare-user" in done.stderr, done.stderr


def test_ro_bind_try_skips_a_missing_source_silently(bwrap_ok: None, tmp_path: Path) -> None:
    done = raw([*BASE, "--ro-bind-try", str(tmp_path / "nope"), "/nope", "--", "true"])
    assert done.returncode == 0 and done.stderr == "", done.stderr


def test_a_leading_dash_command_is_not_read_as_an_option(bwrap_ok: None) -> None:
    done = raw([*BASE, "--", "-weird-name"])
    assert "Unknown option" not in done.stderr
    assert done.returncode != 0 and "-weird-name" in done.stderr  # execvp failed on that name


def test_the_json_status_fd_format(bwrap_ok: None) -> None:
    r, w = os.pipe()
    try:
        done = raw([*BASE, "--json-status-fd", str(w), "--", "true"], pass_fds=(w,))
        os.close(w)
        w = -1
        text = os.read(r, 4096).decode()
    finally:
        os.close(r)
        if w >= 0:
            os.close(w)
    assert done.returncode == 0
    docs = [json.loads(line) for line in text.splitlines()]
    # bwrap 0.13 also reports the namespace ids with the child pid (one JSON object per line,
    # with spaces inside the braces): the product only looks for the two key names
    assert "child-pid" in docs[0] and set(docs[0]) <= {
        "child-pid",
        "mnt-namespace",
        "pid-namespace",
        "ipc-namespace",
        "uts-namespace",
        "net-namespace",
        "cgroup-namespace",
    }, text
    assert isinstance(docs[0]["child-pid"], int) and docs[1] == {"exit-code": 0} and len(docs) == 2
    assert text.endswith("\n")


def test_an_exec_failure_reports_the_child_but_no_exit_code(bwrap_ok: None) -> None:
    r, w = os.pipe()
    try:
        done = raw([*BASE, "--json-status-fd", str(w), "--", "/nonexistent-command"], pass_fds=(w,))
        os.close(w)
        w = -1
        text = os.read(r, 4096).decode()
    finally:
        os.close(r)
        if w >= 0:
            os.close(w)
    assert done.returncode != 0
    assert '"child-pid"' in text and '"exit-code"' not in text, text


def test_the_exit_code_line_comes_when_the_command_ends(bwrap_ok: None) -> None:
    """Not "just before the exec" as the interface once said: a command that runs for a while
    has only its child-pid line until it ends."""
    r, w = os.pipe()
    os.set_blocking(r, False)
    proc = subprocess.Popen(  # noqa: S603
        [bwrap_path(), *BASE, "--json-status-fd", str(w), "--", "/bin/sh", "-c", "sleep 3"],
        pass_fds=(w,), env=clean_env(),
    )  # fmt: skip
    os.close(w)
    try:
        early = ""
        end = time.monotonic() + 10
        while '"child-pid"' not in early and time.monotonic() < end:
            time.sleep(0.05)
            try:
                early += os.read(r, 4096).decode()
            except BlockingIOError:
                pass
        assert '"child-pid"' in early, "no child-pid line within 10 s"
        assert proc.poll() is None, "the command ended early"
        assert '"exit-code"' not in early, early
        proc.wait(timeout=10)
        assert '"exit-code": 0' in os.read(r, 4096).decode()
    finally:
        os.close(r)
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_a_start_failure_after_the_clone_is_sandbox_failed(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codeexec, "limit_wrapper", lambda: ("/nonexistent/prlimit",))
    result = lab.run(["/usr/bin/true"])
    assert result.run.kind == "skipped" and result.run.reason == "sandbox_failed"
    # the start callback fires on the child report (the clone); it only matters for an unsandboxed
    # fallback, so a sandboxed skip is unaffected


# -- the descriptors -----------------------------------------------------------------------------


def test_ro_bind_fd_binds_an_inherited_directory_descriptor_read_only(lab: Lab) -> None:
    ro = lab.root / "ro-lib"
    ro.mkdir()
    (ro / "data.txt").write_text("from-the-ro-bind\n")
    result = lab.sh(
        f"cat '{ro}/data.txt'; echo x > '{ro}/new' 2>&1; ls -A '{ro}'; pwd",
        config={"ro_binds": [str(ro)]},
    )
    assert result.out.startswith("from-the-ro-bind\n")
    assert "Read-only file system" in result.out
    assert not (ro / "new").exists()
    assert result.doc["status"] == "ok"


def test_a_swap_after_validation_still_binds_the_original(lab: Lab) -> None:
    ro = lab.root / "ro-lib"
    ro.mkdir()
    (ro / "data.txt").write_text("ORIGINAL\n")
    secret = lab.outside / "creds"
    secret.mkdir()
    (secret / "data.txt").write_text("CREDENTIALS\n")

    def swap() -> None:
        ro.rename(lab.root / "ro-lib-moved")
        ro.symlink_to(secret)

    result = lab.sh(f"cat '{ro}/data.txt'", config={"ro_binds": [str(ro)]}, between=swap)
    assert result.out == "ORIGINAL\n" and "CREDENTIALS" not in result.text


def test_only_descriptors_0_1_2_are_visible_inside(lab: Lab) -> None:
    ro = lab.root / "ro-lib"
    ro.mkdir()
    other = lab.root / "ro-two"
    other.mkdir()
    code = (
        "import os\n"
        "names = sorted(os.listdir('/proc/self/fd'), key=int)\n"
        "for fd in names:\n"
        "    try: print(fd, os.readlink('/proc/self/fd/' + fd))\n"
        "    except OSError: print(fd, 'LISTING-DESCRIPTOR')\n"
    )
    result = lab.run([PY, "-c", code], config={"ro_binds": [str(ro), str(other)]})
    fds = [line.split()[0] for line in result.out.splitlines()]
    # 0, 1, 2 and the descriptor python itself opened to list the directory
    assert fds == ["0", "1", "2", "3"], result.out
    assert result.out.splitlines()[0].endswith("/dev/null")
    assert "ro-" not in result.out
    # no process of the sandbox holds a descriptor into the bound directories either
    count = "for p in /proc/[0-9]*; do ls -l $p/fd 2>/dev/null; done | grep -c 'ro-' || true"
    probe = lab.sh(
        f"echo C1=$({count}); : > /tmp/ro-control; exec 9</tmp/ro-control; echo C2=$({count})",
        config={"ro_binds": [str(ro)]},
    )
    # the control: a descriptor held on a file named like the binds is counted (by every process
    # that inherited it)
    c1, c2 = probe.out.split()
    assert c1 == "C1=0" and int(c2.removeprefix("C2=")) >= 1, probe.out


def test_the_status_pipe_cannot_be_written_by_the_command(lab: Lab) -> None:
    # any descriptor but 0-2 is closed; a write to a guessed one fails and the run is unaffected
    result = lab.sh(
        "echo '{\"exit-code\": 99}' >&1 && echo WROTE1; "  # the control: a real descriptor works
        "for n in 3 4 5 6 7 8 9; do echo '{\"exit-code\": 99}' >&$n 2>/dev/null && echo WROTE$n; done; echo end"
    )
    assert "WROTE1" in result.out and not re.search(r"WROTE[3-9]", result.out), result.out
    assert result.out.endswith("end\n")
    assert result.doc["exit_code"] == 0


# -- the mounts ----------------------------------------------------------------------------------


def mounts(lab: Lab) -> dict[str, list[str]]:
    result = lab.sh("cat /proc/self/mountinfo")
    table: dict[str, list[str]] = {}
    for line in result.out.splitlines():
        fields = line.split()
        table[fields[4]] = fields[5].split(",")
    return table


def test_the_remounts_leave_the_writable_places_writable(lab: Lab) -> None:
    table = mounts(lab)
    assert "ro" in table["/"] and "ro" in table["/dev"]
    for writable in (str(lab.work), "/tmp", "/home/sandbox", "/dev/shm"):
        assert "rw" in table[writable], (writable, table.get(writable))
    for system in ("/usr/bin", "/usr/lib", "/etc/passwd", "/etc/ssl"):
        assert "ro" in table[system], system
    result = lab.sh(
        "W=$PWD; cd /tmp && echo a > a && cd $HOME && echo b > b && cd /dev/shm && echo c > c && "
        'cd "$W" && echo d > d && echo ALL-WRITABLE'
    )
    assert "ALL-WRITABLE" in result.out
    (lab.work / "d").unlink()


def test_only_the_documented_paths_exist(lab: Lab) -> None:
    result = lab.sh(
        "ls -A /; echo ---; ls -A /home; echo ---; ls -A /etc; echo ---; ls -A /run /var /mnt /srv /root /opt /media /sys /boot 2>&1"
    )
    top, home, etc, absent = result.out.split("---\n")
    assert set(top.split()) == {
        "bin",
        "dev",
        "etc",
        "home",
        "lib",
        "lib64",
        "proc",
        "sbin",
        "tmp",
        "usr",
    } - ({name for name in ("lib64",) if not os.path.exists("/lib64")})
    assert home.split() == ["sandbox"]
    assert set(etc.split()) <= {
        "hosts",
        "nsswitch.conf",
        "host.conf",
        "ld.so.cache",
        "ssl",
        "ca-certificates",
        "alternatives",
        "passwd",
        "group",
    }
    assert absent.count("No such file or directory") == 9


def test_the_merged_usr_links_resolve_and_usr_sbin_is_bound(lab: Lab) -> None:
    merged = {p: os.readlink(p) for p in ("/bin", "/sbin", "/lib", "/lib64") if os.path.islink(p)}
    if not merged:
        pytest.skip("this host has no merged-/usr links to recreate")
    shown = lab.sh(
        "for p in /bin /sbin /lib /lib64; do echo $p $(readlink $p); done; "
        "ls /usr/sbin | head -3; /lib64/ld-linux-x86-64.so.2 --version | head -1; "
        "/sbin/ldconfig --version | head -1; /bin/true && echo true-ok"
    )
    for path, target in merged.items():
        assert f"{path} {target}" in shown.out, shown.out
    assert "true-ok" in shown.out
    assert "ld.so" in shown.out or "GNU" in shown.out
    assert shown.doc["status"] == "ok"


def test_the_tmpfs_sizes_apply_and_a_300_mb_write_fails(lab: Lab) -> None:
    result = lab.sh(
        "df -k /tmp /home/sandbox /dev/shm | tail -n +2 | tr -s ' ' | cut -d' ' -f2; "
        "for d in /tmp $HOME /dev/shm; do "
        "dd if=/dev/zero of=$d/big bs=1M count=300 2>&1 | grep -c 'No space left'; "
        "rm -f $d/big; dd if=/dev/zero of=$d/ok bs=1M count=40 2>&1 | grep -c 'No space left'; "
        "rm -f $d/ok; done"
    )
    *sizes, counts = (result.out.split()[:3], result.out.split()[3:])
    assert sizes == [["65536"] * 3], result.out
    assert counts == ["1", "0", "1", "0", "1", "0"], result.out


def test_a_tmp_bind_is_refused_as_documented(lab: Lab, strict_temp_roots: None) -> None:
    with pytest.raises(sandbox.SandboxSkip) as skip:
        with sandbox.prepare(
            {"command": ["/usr/bin/true"], "ro_binds": ["/tmp"]},  # noqa: S108
            str(lab.work),
        ):
            pass
    assert skip.value.reason == "ro_bind_refused"


def test_a_wsl_tmpfs_over_a_missing_directory_fails_which_is_why_it_is_gated(lab: Lab) -> None:
    if os.path.isdir(sandbox.WSL_DIR):
        pytest.skip("this host is WSL with /usr/lib/wsl: the gated case is the real one")
    fd = seccomp.open_fd()
    try:
        argv = sandbox.build_argv(
            bwrap_path(), str(lab.work), ["/usr/bin/true"], wsl_dir=True, seccomp_fd=fd
        )
        done = subprocess.run(  # noqa: S603
            argv, capture_output=True, text=True, env=clean_env(), check=False, pass_fds=(fd,)
        )
    finally:
        os.close(fd)
    assert done.returncode != 0, "bwrap created the missing mount point: the gate is unneeded"
    assert "wsl" in done.stderr


# -- isolation facts -------------------------------------------------------------------------------


def test_no_network_beyond_a_private_loopback(lab: Lab) -> None:
    servers: list[socket.socket] = []
    ports: dict[str, int] = {}
    for host, family in (("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6)):
        server = socket.socket(family)
        try:
            server.bind((host, 0))
        except OSError:
            server.close()
            continue  # no IPv6 loopback on this host: that half is skipped
        server.listen(4)
        server.settimeout(0.3)
        servers.append(server)
        ports[host] = server.getsockname()[1]
    assert "127.0.0.1" in ports
    code = (
        "import fcntl, socket, struct, sys\n"
        "for host, port in zip(sys.argv[1::2], sys.argv[2::2]):\n"
        "    s = socket.socket(socket.AF_INET if '.' in host else socket.AF_INET6); s.settimeout(3)\n"
        "    try: s.connect((host, int(port))); print('CONNECTED', host)\n"
        "    except OSError as e: print('no', host, e.errno)\n"
        "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
        "flags = struct.unpack('16sH14x', fcntl.ioctl(s, 0x8913, struct.pack('16sH14x', b'lo', 0)))[1]\n"
        "print('LOFLAGS', flags, 'UP' if flags & 1 else 'DOWN')\n"  # SIOCGIFFLAGS, IFF_UP
        "print(open('/proc/net/dev').read())\n"
    )
    args = [x for host, port in ports.items() for x in (host, str(port))]
    try:
        result = lab.run([PY, "-c", code, *args])
        assert "CONNECTED" not in result.out, result.out
        assert result.out.count("\nno ") + result.out.startswith("no ") == len(ports), result.out
        # bwrap brings the new namespace's own loopback up (flags 73 = UP|LOOPBACK|RUNNING): a
        # connect there reaches nothing (111, refused: the host's listeners are in another
        # namespace), it is not "unreachable"
        assert "LOFLAGS" in result.out and " UP" in result.out, result.out
        assert result.out.count(" 111\n") == len(ports), result.out
        names = re.findall(r"^\s*(\S+):", result.out, re.M)
        assert names == ["lo"], names  # no other interface exists in the sandbox
        for server in servers:
            with pytest.raises(TimeoutError):
                server.accept()
    finally:
        for server in servers:
            server.close()


def test_no_host_environment_reaches_the_command_and_an_allowed_one_is_redacted(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    canary = "ENVCANARY-" + secrets.token_hex(8)
    allowed = "ALLOWED-" + secrets.token_hex(8)
    monkeypatch.setenv("LIVE_HOST_SECRET", canary)
    result = lab.sh(
        "env; cat /proc/1/environ | tr '\\0' '\\n'; cat /proc/self/environ | tr '\\0' '\\n'; "
        "echo ALLOWED=$LIVE_ALLOWED",
        host_env={"LIVE_HOST_SECRET": canary, "LIVE_ALLOWED": allowed},
        config={"env_allow": ["LIVE_ALLOWED"]},
    )
    assert canary not in result.out and canary not in result.text
    assert allowed not in result.out and allowed not in result.text  # redacted in the output
    assert "ALLOWED=<redacted>" in result.out
    assert "GIT_" not in result.out and "HOME=/home/sandbox" in result.out


def test_the_environment_is_built_from_scratch_by_name_and_value(lab: Lab) -> None:
    """Names only and a reversed value, so that the output redaction cannot hide a leak."""
    canary = "ENVLEAK" + secrets.token_hex(8)
    result = lab.sh(
        "env | cut -d= -f1 | sort; echo ---; env | cut -d= -f2- | rev; echo ---; echo PATH=$PATH; "
        "cat /proc/1/environ | tr '\\0' '\\n' | cut -d= -f1; "
        'test -d "$GH_CONFIG_DIR" && echo GH-DIR-OK; test -d "$GLAB_CONFIG_DIR" && echo GLAB-DIR-OK',
        host_env={"LIVE_HOST_SECRET": canary, "AWS_SECRET_ACCESS_KEY": canary},
    )
    names, values, rest = result.out.split("---\n")
    fixed = {"PATH", "LANG", "TERM", "HOME", "GH_CONFIG_DIR", "GLAB_CONFIG_DIR"}
    assert fixed <= set(names.split()) <= fixed | {"PWD", "SHLVL", "_", "OLDPWD"}, names
    assert canary not in result.out and canary[::-1] not in values, values
    assert f"PATH={sandbox.SANDBOX_PATH}\n" in rest
    assert "GH-DIR-OK" in rest and "GLAB-DIR-OK" in rest  # the empty config directories exist


def test_env_allow_never_passes_loader_git_bubblewrap_home_or_oversized_values(lab: Lab) -> None:
    big = "B" * 5000  # over MAX_ENV_VALUE (4096 bytes): omitted, per docs/interface.md
    host = {
        "GIT_DIR": "/nonexistent-git-dir",
        "LD_PRELOAD": "/nonexistent-preload.so",
        "BWRAP_X": "1",
        "HOME": "/root",
        "LIVE_BIG": big,
        "LIVE_FINE": "fine-value",
    }
    result = lab.sh(
        "env | cut -d= -f1 | sort; echo ---; echo HOME=$HOME; echo FINE=$LIVE_FINE; "
        "echo BIGLEN=${#LIVE_BIG}",
        host_env=host,
        config={"env_allow": [*host]},
    )
    names, rest = result.out.split("---\n")
    for forbidden in ("GIT_DIR", "LD_PRELOAD", "BWRAP_X", "LIVE_BIG"):
        assert forbidden not in names.split(), (forbidden, names)
    assert "LIVE_FINE" in names.split()  # the control: an ordinary allowed name does arrive
    assert "HOME=/home/sandbox\n" in rest and "BIGLEN=0" in rest, rest
    assert "FINE=<redacted>" in rest


def test_ipc_uts_net_pid_user_and_mount_namespaces_are_new(lab: Lab) -> None:
    kinds = ("ipc", "uts", "net", "pid", "user", "mnt")
    result = lab.sh(
        "for k in " + " ".join(kinds) + "; do echo $k $(readlink /proc/self/ns/$k); done"
    )
    inside = dict(line.split(" ", 1) for line in result.out.splitlines())
    assert set(inside) == set(kinds), result.out
    for kind in kinds:
        assert inside[kind] != os.readlink(f"/proc/self/ns/{kind}"), kind


def test_only_the_bound_usr_entries_exist_not_the_whole_usr(lab: Lab) -> None:
    """``/usr`` itself is a tmpfs-like directory holding just the mount points of the binds."""
    bound = {
        name.split("/")[2]
        for name in sandbox.SYSTEM_BINDS
        if name.startswith("/usr/") and os.path.lexists(name)
    }
    result = lab.sh("ls -A /usr; echo ---; ls -d /usr/games /usr/src /usr/lib32 /usr/libx32 2>&1")
    listing, absent = result.out.split("---\n")
    assert set(listing.split()) == bound, (listing, bound)
    assert absent.count("No such file or directory") == 4, absent


PTY_HELPER = """
import fcntl, os, pty, subprocess, sys, termios
bwrap, flags = sys.argv[1], sys.argv[2:]
master, slave = pty.openpty()
os.setsid()
fcntl.ioctl(slave, termios.TIOCSCTTY, 0)  # this process now has a controlling terminal
for extra in ([], ["--new-session"]):
    done = subprocess.run(
        [bwrap, *flags, *extra, "--", "/bin/sh", "-c", "cut -d' ' -f7 /proc/self/stat"],
        stdin=slave, capture_output=True, text=True,
    )
    print(" ".join(extra) or "plain", done.stdout.strip(), done.returncode)
"""


def test_new_session_detaches_the_controlling_terminal(bwrap_ok: None) -> None:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", PTY_HELPER, bwrap_path(), *BASE],
        capture_output=True, text=True, timeout=30, env=clean_env(), check=False,
    )  # fmt: skip
    plain, fresh = done.stdout.strip().splitlines()
    assert plain.split()[1] != "0", done.stdout  # the control: without the flag the tty is there
    assert fresh == "--new-session 0 0", done.stdout  # with it the command has none (TIOCSTI)


PRODUCT_PTY_HELPER = """
import fcntl, json, os, pty, subprocess, sys, termios
argv, env = json.loads(sys.argv[1]), json.loads(sys.argv[2])
keep = tuple(json.loads(sys.argv[3]))  # the seccomp and bind descriptors reach bwrap
program, sfd = bytes.fromhex(sys.argv[4]), int(argv[argv.index("--seccomp") + 1])
master, slave = pty.openpty()
os.setsid()
fcntl.ioctl(slave, termios.TIOCSCTTY, 0)  # this process now has a controlling terminal
for name, args in (("product", argv), ("control", [a for a in argv if a != "--new-session"])):
    r, w = os.pipe()  # the filter descriptor is read to its end by one bwrap: a fresh one each
    os.write(w, program); os.close(w); os.dup2(r, sfd); os.set_inheritable(sfd, True)
    if r != sfd: os.close(r)
    done = subprocess.run(args, stdin=slave, capture_output=True, text=True, env=env, pass_fds=keep)
    print(name, done.returncode, done.stdout.strip().replace("\\n", " "))
"""

TTY_PROBE = (
    "import fcntl, termios\n"
    "tty = open('/proc/self/stat').read().rsplit(')', 1)[1].split()[4]\n"
    "try: fcntl.ioctl(0, termios.TIOCSTI, b'x'); sti = 'injected'\n"
    "except OSError as e: sti = 'refused-%d' % e.errno\n"
    "print('tty', tty, sti)\n"
)


def test_the_product_argv_detaches_the_controlling_terminal(lab: Lab) -> None:
    """The profile's own argv (not bare flags): with ``--new-session`` the command has no
    controlling terminal and a TIOCSTI keystroke injection is refused; the same argv without the
    flag (the control) has the terminal and the injection works."""
    cfg = {"command": [PY, "-c", TTY_PROBE]}
    with sandbox.prepare(cfg, str(lab.work), host_env=dict(os.environ)) as plan:
        assert plan.argv is not None and "--new-session" in plan.argv
        done = subprocess.run(  # noqa: S603
            [
                sys.executable, "-c", PRODUCT_PTY_HELPER, json.dumps(plan.argv),
                json.dumps(plan.env), json.dumps(list(plan.pass_fds)),
                seccomp.build().hex(),
            ],
            capture_output=True, text=True, timeout=30, env=clean_env(),
            pass_fds=plan.pass_fds, check=False,
        )  # fmt: skip
    lines = {line.split()[0]: line.split()[1:] for line in done.stdout.splitlines()}
    assert lines["control"][0] == "0" and lines["control"][2] != "0", done.stdout + done.stderr
    assert lines["control"][3] == "injected", done.stdout  # the control: the attack works
    assert lines["product"][:4] == ["0", "tty", "0", "refused-1"] or (
        lines["product"][:3] == ["0", "tty", "0"] and lines["product"][3].startswith("refused-")
    ), done.stdout + done.stderr


# -- limits --------------------------------------------------------------------------------------


def test_limits_are_set_inherited_and_cannot_be_raised(lab: Lab) -> None:
    code = textwrap.dedent(
        """
        import resource as r, subprocess, sys
        names = {'core': r.RLIMIT_CORE, 'fsize': r.RLIMIT_FSIZE, 'nofile': r.RLIMIT_NOFILE,
                 'nproc': r.RLIMIT_NPROC}
        child = subprocess.run([sys.executable, '-c',
            'import resource as r; print([r.getrlimit(x) for x in '
            '(r.RLIMIT_CORE, r.RLIMIT_FSIZE, r.RLIMIT_NOFILE, r.RLIMIT_NPROC)])'],
            capture_output=True, text=True).stdout.strip()
        print('child', child)
        for name, res in names.items():
            soft, hard = r.getrlimit(res)
            print(name, soft, hard)
            try: r.setrlimit(res, (hard, hard + 1)); print('RAISED', name)
            except (ValueError, OSError): print('refused', name)
            try: r.setrlimit(res, (r.RLIM_INFINITY, r.RLIM_INFINITY)); print('RAISED', name)
            except (ValueError, OSError): print('refused', name)
        """
    )
    result = lab.run([PY, "-c", code])
    out = result.out
    assert "RAISED" not in out and out.count("refused") == 8, out
    want = {"core": 0, "fsize": 256 * 1024 * 1024, "nofile": 1024, "nproc": 2000}
    for name, value in want.items():
        assert f"{name} {value} {value}\n" in out, out
    assert f"child [(0, 0), ({want['fsize']}, {want['fsize']}), (1024, 1024), (2000, 2000)]" in out


def test_nofile_is_enforced(lab: Lab) -> None:
    code = (
        "import os\n"
        "n = 0\n"
        "try:\n"
        "    while n < 5000: os.open('/dev/null', os.O_RDONLY); n += 1\n"
        "except OSError as e: print('stopped', n, e.errno)\n"
    )
    result = lab.run([PY, "-c", code])
    m = re.search(r"stopped (\d+) 24", result.out)
    assert m is not None and 1000 <= int(m.group(1)) <= 1024, result.out


def test_nproc_is_enforced_per_user_namespace(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    release = tuple(int(x) for x in os.uname().release.split(".")[:2])
    if release < (5, 14):
        pytest.skip("RLIMIT_NPROC counts per user namespace only on Linux 5.14 and later")
    small = tuple((n, r, 25 if n == "nproc" else v) for n, r, v in codeexec.LIMITS)
    monkeypatch.setattr(codeexec, "LIMITS", small)
    code = textwrap.dedent(
        """
        import subprocess
        kept, failed = [], 0
        for i in range(60):
            try: kept.append(subprocess.Popen(['/usr/bin/sleep', '2']))
            except OSError: failed += 1
        print('started', len(kept), 'failed', failed)
        for p in kept: p.kill(); p.wait()
        """
    )
    result = lab.run([PY, "-c", code], config={"timeout": "30s"})
    m = re.search(r"started (\d+) failed (\d+)", result.out)
    assert m is not None, result.out
    assert 1 <= int(m.group(1)) <= 25 and int(m.group(2)) >= 30, result.out
    assert holding(lab.work) == []


def test_fsize_stops_a_single_big_file_and_a_legitimate_one_passes(lab: Lab) -> None:
    need_free(lab.work)
    result = lab.sh(
        "dd if=/dev/zero of=ok.bin bs=1M count=200 2>/dev/null; echo ok-rc=$?; "
        "dd if=/dev/zero of=big.bin bs=1M count=300 2>&1 | tail -1; echo big-done"
    )
    try:
        assert "ok-rc=0" in result.out
        assert (lab.work / "ok.bin").stat().st_size == 200 * 1024 * 1024
        assert (lab.work / "big.bin").stat().st_size == 256 * 1024 * 1024
        assert result.doc["status"] == "ok"  # dd died on SIGXFSZ, the shell went on
    finally:
        for name in ("ok.bin", "big.bin"):
            (lab.work / name).unlink(missing_ok=True)


def test_a_crash_leaves_no_core_file(lab: Lab, tmp_path: Path) -> None:
    """Meaningful only where a core file would land in the working directory: the limits test
    holds ``RLIMIT_CORE`` 0 everywhere, this one holds the effect. A positive control (the same
    crash without the limit, on the host side) proves a core would appear."""
    pattern = Path("/proc/sys/kernel/core_pattern").read_text().strip()
    if pattern.startswith(("|", "/")):
        pytest.skip(f"core_pattern {pattern!r} does not write into the working directory")
    ctl = tmp_path / "core-control"
    ctl.mkdir()
    subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", "ulimit -c unlimited 2>/dev/null; kill -SEGV $$"],
        cwd=ctl, env=clean_env(), check=False, timeout=20, capture_output=True,
    )  # fmt: skip
    if not list(ctl.iterdir()):
        pytest.skip("the control crash left no core file here either (hard core limit?)")
    result = lab.sh("kill -SEGV $$")
    assert not list(lab.work.iterdir()) and result.doc["exit_code"] == 139


def test_many_empty_files_stop_the_command_by_the_inode_bound(lab: Lab) -> None:
    need_free(lab.work)
    before = os.statvfs(lab.work)
    if before.f_favail == 0:
        pytest.skip("this file system reports no free inode count (the check is a no-op there)")
    limits = codeexec.Limits(timeout=60.0, max_inodes_lost=3000)
    # paced (at most about 10000 files a second, 400000 files take 40 s at best) so that the
    # monitor, which polls once a second, always stops it long before the loop could end, even
    # when the machine is loaded and the monitor is late
    code = (
        "import os, time\n"
        "for i in range(400000):\n"
        "    os.close(os.open('f%d' % i, os.O_CREAT | os.O_WRONLY))\n"
        "    if i % 500 == 0: time.sleep(0.05)\n"
        "print('FINISHED')\n"
    )
    result = lab.run([PY, "-c", code], limits=limits)
    try:
        made = len(list(lab.work.iterdir()))
        # the bound counts every inode the file system lost, ours and other processes' (a build
        # on the same disk, the cause of the one failure seen under load: made fell below 3000):
        # allow only a small capped share of other processes' churn in the lower bound, and
        # require that the bound (not the 60 s timeout) stopped the command
        ambient = max(0, before.f_favail - os.statvfs(lab.work).f_favail - made)
        allowance = min(ambient, 200)
        assert result.doc["timed_out"] is False, result.doc
        assert "FINISHED" not in result.out, result.out
        assert 3000 - allowance <= made < 390000, (made, ambient)
        assert result.doc["status"] == "failed" and result.doc["signal"] == "SIGTERM"
    finally:
        for entry in lab.work.iterdir():
            entry.unlink()


# -- process ends ---------------------------------------------------------------------------------


def test_exit_codes_and_signals_are_mapped(lab: Lab) -> None:
    killed = lab.sh("kill -9 $$")
    assert killed.doc["exit_code"] == 137 and killed.doc["signal"] is None
    plain = lab.sh("exit 7")
    assert plain.doc["exit_code"] == 7 and plain.doc["status"] == "failed"
    missing = lab.run(["/nonexistent-program"])
    assert missing.doc["status"] == "failed" and missing.doc["exit_code"] in (126, 127)


def test_a_timeout_ends_the_namespace_with_sigterm(lab: Lab) -> None:
    tag = "7" + str(secrets.randbelow(10**6)).zfill(6)
    started = time.monotonic()
    survivors: list[int] = []
    try:
        result = lab.sh(f"sleep 100{tag}", config={"timeout": "1s"})
        elapsed = time.monotonic() - started
        assert result.doc["timed_out"] is True and result.doc["signal"] == "SIGTERM"
        assert elapsed < 4.0
        survivors = wait_gone(tag)
        assert survivors == []
    finally:
        reap(survivors or marked(tag), tag)


def test_die_with_parent_ends_the_whole_namespace(lab: Lab) -> None:
    tag = "6" + str(secrets.randbelow(10**6)).zfill(6)
    cfg = {"command": ["/bin/sh", "-c", f"setsid sleep 200{tag} & sleep 201{tag}"]}
    launcher: subprocess.Popen[bytes] | None = None
    survivors: list[int] = []
    try:
        with sandbox.prepare(cfg, str(lab.work), host_env=dict(os.environ)) as plan:
            assert plan.argv is not None
            helper = (
                "import subprocess,sys,json;"
                "subprocess.Popen(json.loads(sys.argv[1]), pass_fds=json.loads(sys.argv[2])).wait()"
            )
            launcher = subprocess.Popen(  # noqa: S603
                [sys.executable, "-c", helper, json.dumps(plan.argv), json.dumps(list(plan.pass_fds))],
                env=plan.env, pass_fds=plan.pass_fds, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )  # fmt: skip
            end = time.monotonic() + 10
            while time.monotonic() < end and not (
                with_argv("sleep", f"200{tag}") and with_argv("sleep", f"201{tag}")
            ):  # the two sleeps, matched by argv (not by substring)
                time.sleep(0.05)
            assert with_argv("sleep", f"200{tag}"), "the setsid sleep never started"
            assert with_argv("sleep", f"201{tag}"), "the foreground sleep never started"
            os.kill(launcher.pid, signal.SIGKILL)  # the parent of bwrap dies without a word
            launcher.wait()
        survivors = wait_gone(tag, 5.0)
        assert survivors == [], f"the sandbox outlived its parent: {survivors}"
    finally:
        reap(survivors or marked(tag), tag)
        if launcher is not None and launcher.poll() is None:
            launcher.kill()
            launcher.wait()
        assert not alive(launcher.pid) if launcher is not None else True
        _ = gone


def test_no_capabilities_and_no_new_privileges(lab: Lab) -> None:
    result = lab.sh(
        "grep -E '^(Cap[A-Za-z]+|NoNewPrivs):' /proc/self/status; id -u; ls -ld /root /etc/shadow 2>&1"
    )
    for line in ("CapInh:\t0000000000000000", "CapPrm:\t0000000000000000",
                 "CapEff:\t0000000000000000", "CapBnd:\t0000000000000000",
                 "CapAmb:\t0000000000000000", "NoNewPrivs:\t1"):  # fmt: skip
        assert line in result.out, result.out
    assert f"\n{os.getuid()}\n" in result.out  # the user's own uid, not 0 (no mapping to root)
    assert result.out.count("No such file or directory") == 2


def test_nothing_of_the_runner_is_left_behind(lab: Lab) -> None:
    lab.sh("echo done > ./made; sleep 0.1")
    assert holding(lab.work) == []
    assert sorted(p.name for p in lab.work.iterdir()) == ["made"]
    assert sorted(p.name for p in lab.run_dir.iterdir()) == ["code-run.json", "code-run.txt"]


# -- name resolution: the synthetic /etc/hosts, nsswitch.conf, host.conf (issue #166, D-54) --------

RESOLVE = (
    "import ctypes, ctypes.util, json, socket, time\n"
    "out = {}\n"
    "def go(label, fn):\n"
    "    t = time.monotonic()\n"
    "    try: r = fn()\n"
    "    except socket.gaierror as e: r = ['gaierror', e.errno]\n"
    "    out[label] = [r, round(time.monotonic() - t, 3)]\n"
    "def addrs(host, family=0, flags=0):\n"
    "    return sorted({a[4][0] for a in socket.getaddrinfo(host, 80, family, socket.SOCK_STREAM, 0, flags)})\n"
    "go('localhost', lambda: addrs('localhost'))\n"
    "go('localhost4', lambda: addrs('localhost', socket.AF_INET))\n"
    "go('localhost6', lambda: addrs('localhost', socket.AF_INET6))\n"
    "go('localhost_addrconfig', lambda: addrs('localhost', 0, socket.AI_ADDRCONFIG))\n"
    "go('gethostbyname', lambda: socket.gethostbyname('localhost'))\n"
    "go('numeric', lambda: addrs('127.0.0.1'))\n"
    "go('ip6_localhost', lambda: addrs('ip6-localhost', socket.AF_INET6))\n"
    "libc = ctypes.CDLL(ctypes.util.find_library('c') or 'libc.so.6')\n"
    "for name in ('localhost', 'example.com'):\n"
    "    res = ctypes.c_void_p()\n"
    "    t = time.monotonic()\n"
    "    rc = libc.getaddrinfo(name.encode(), None, None, ctypes.byref(res))\n"
    "    out['c_' + name] = [rc, round(time.monotonic() - t, 3)]\n"
    "go('external', lambda: addrs('example.com'))\n"
    "go('external_addrconfig', lambda: addrs('example.com', 0, socket.AI_ADDRCONFIG))\n"
    "go('external_ghbn', lambda: socket.gethostbyname('example.com'))\n"
    "out['gethostname'] = socket.gethostname()\n"
    "print(json.dumps(out))\n"
)


def resolve(lab: Lab, extra: str = "") -> dict[str, Any]:
    result = lab.run([PY, "-c", RESOLVE + extra])
    return json.loads(result.out.strip().splitlines()[-1])


def test_localhost_resolves_to_loopback_in_python_and_c(lab: Lab) -> None:
    out = resolve(lab)
    # the synthetic host.conf has ``multi on``: a family-less lookup returns both loopback
    # addresses (as on a stock Debian host); each family on its own gets its loopback address
    assert out["localhost"][0] == ["127.0.0.1", "::1"], out
    assert out["localhost4"][0] == ["127.0.0.1"], out
    assert out["localhost6"][0] == ["::1"], out
    assert out["localhost_addrconfig"][0] == ["127.0.0.1", "::1"], out
    assert out["gethostbyname"][0] == "127.0.0.1", out
    assert out["numeric"][0] == ["127.0.0.1"], out
    assert out["ip6_localhost"][0] == ["::1"], out
    assert out["c_localhost"][0] == 0, out  # the C getaddrinfo, rc 0


def test_a_loopback_tcp_connection_by_the_name_localhost_works(lab: Lab) -> None:
    code = (
        "import socket, threading\n"
        "srv = socket.socket(); srv.bind(('127.0.0.1', 0)); srv.listen(1)\n"
        "port = srv.getsockname()[1]\n"
        "def serve():\n"
        "    c, _ = srv.accept(); c.sendall(c.recv(16).upper()); c.close()\n"
        "threading.Thread(target=serve, daemon=True).start()\n"
        "c = socket.create_connection(('localhost', port), timeout=5)\n"
        "c.sendall(b'ping'); print('GOT', c.recv(16).decode())\n"
        "import http.client\n"
        "srv2 = socket.socket(); srv2.bind(('localhost', 0)); print('BOUND', srv2.getsockname()[0])\n"
    )
    result = lab.run([PY, "-c", code])
    assert "GOT PING" in result.out and "BOUND 127.0.0.1" in result.out, result.out


def test_a_server_bound_only_to_ipv6_loopback_is_reachable_by_the_name_localhost(lab: Lab) -> None:
    code = (
        "import socket, threading\n"
        "srv = socket.socket(socket.AF_INET6); srv.bind(('::1', 0)); srv.listen(1)\n"
        "port = srv.getsockname()[1]\n"
        "def serve():\n"
        "    c, _ = srv.accept(); c.sendall(c.recv(16).upper()); c.close()\n"
        "threading.Thread(target=serve, daemon=True).start()\n"
        "c = socket.create_connection(('localhost', port), timeout=5)\n"
        "c.sendall(b'ping'); print('GOT6', c.recv(16).decode())\n"
    )
    result = lab.run([PY, "-c", code])
    assert "GOT6 PING" in result.out, result.out


def test_gethostname_still_works(lab: Lab) -> None:
    assert resolve(lab)["gethostname"] == socket.gethostname()


def test_the_synthetic_files_are_exactly_what_is_documented_and_read_only(lab: Lab) -> None:
    code = (
        "import os, stat\n"
        "for p in ('/etc/hosts', '/etc/nsswitch.conf', '/etc/host.conf'):\n"
        "    print('FILE', p, oct(stat.S_IMODE(os.stat(p).st_mode)), repr(open(p).read()))\n"
        "    try: open(p, 'a'); print('WRITABLE', p)\n"
        "    except OSError as e: print('RO', p, e.errno)\n"
        "for p in ('/etc/resolv.conf', '/etc/gai.conf', '/etc/hostname', '/etc/services'):\n"
        "    print('EXISTS' if os.path.exists(p) else 'ABSENT', p)\n"
        "print(sorted(os.listdir('/etc')))\n"
    )
    result = lab.run([PY, "-c", code])
    # literal expected texts, so the test pins the content independently of the constants
    hosts = "'127.0.0.1 localhost\\n::1 localhost ip6-localhost ip6-loopback\\n'"
    nsswitch = "'passwd: files\\ngroup: files\\nhosts: files\\n'"
    host_conf = "'multi on\\n'"
    assert f"FILE /etc/hosts 0o444 {hosts}" in result.out, result.out
    assert f"FILE /etc/nsswitch.conf 0o444 {nsswitch}" in result.out, result.out
    assert f"FILE /etc/host.conf 0o444 {host_conf}" in result.out, result.out
    assert "WRITABLE" not in result.out and result.out.count("RO /etc/") == 3, result.out
    for name in ("resolv.conf", "gai.conf", "hostname", "services"):
        assert f"ABSENT /etc/{name}" in result.out, result.out


def test_no_host_hosts_content_is_visible_and_a_host_only_name_does_not_resolve(lab: Lab) -> None:
    names: set[str] = set()
    try:
        with open("/etc/hosts", encoding="utf-8", errors="replace") as f:
            for line in f:
                names.update(line.split("#")[0].split()[1:])
    except OSError:
        pass
    names -= {"localhost", "ip6-localhost", "ip6-loopback"}
    names.add(socket.gethostname())
    names = {n for n in names if n and n != "localhost"}
    code = (
        "import socket, sys\n"
        "for name in sys.argv[1:]:\n"
        "    try: print('RESOLVED', name, socket.gethostbyname(name))\n"
        "    except socket.gaierror as e: print('NO', name, e.errno)\n"
        "print('HOSTS<<' + open('/etc/hosts').read())\n"
    )
    result = lab.run([PY, "-c", code, *sorted(names)])
    assert "RESOLVED" not in result.out, result.out
    assert result.out.count("\nNO ") + result.out.startswith("NO ") == len(names), result.out
    shown = result.out.split("HOSTS<<", 1)[1]
    assert shown == "127.0.0.1 localhost\n::1 localhost ip6-localhost ip6-loopback\n\n", shown
    assert not any(name in shown for name in names), shown


def test_external_names_fail_fast_without_a_resolver(lab: Lab) -> None:
    out = resolve(lab)
    for key in ("external", "external_addrconfig", "external_ghbn"):
        value, seconds = out[key]
        assert value[0] == "gaierror" and value[1] == -2, out  # EAI_NONAME
        assert seconds < 1.0, out  # measured 0.000 s: no timeout loop, no resolver address needed
    code, seconds = out["c_example.com"]
    assert code == -2 and seconds < 1.0, out  # EAI_NONAME

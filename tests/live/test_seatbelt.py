"""The macOS Seatbelt attack table and workloads (issue #48, D-52), against the real
``/usr/bin/sandbox-exec``. Run on a GitHub-hosted macOS runner by the ``macos-checklist`` workflow
(``pytest -m live_seatbelt tests/live/test_seatbelt.py -rA``) or by hand on a Mac.

Every attack is harmless and runs only inside the sandbox, on files under the test's own
temporary directory (plus one canary file in the real home directory, removed afterwards). A
sibling process is started by its test and ended by its exact PID. Each test prints a
``SEATBELT-OBSERVED`` line with what it saw, so the workflow log is the record.
"""

# ruff: noqa: E501

from __future__ import annotations

import os
import pwd
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from review_run import codeexec, sandbox, seatbelt
from review_run.config import default_config_path
from review_run.store import default_state_root
from tests.live.harness import Lab, Result

PY = os.path.realpath(sys.executable)
PY_ROOT = os.path.realpath(sys.base_prefix)
REAL_HOME = pwd.getpwuid(os.getuid()).pw_dir
CONFIG = {"ro_binds": [PY_ROOT]}


def observed(row: str, text: str) -> None:
    print(f"SEATBELT-OBSERVED | {row} | {text.strip()[:400]!r}")


def denials(minutes: int = 3) -> str:
    """Recent Seatbelt denials from the unified log (best effort; needs the admin group)."""
    cmd = [
        "/usr/bin/log", "show", f"--last={minutes}m", "--style", "compact",
        "--predicate", 'sender == "Sandbox" OR eventMessage CONTAINS "Sandbox:" OR eventMessage CONTAINS "deny("',
    ]  # fmt: skip
    for prefix in ([], ["/usr/bin/sudo", "-n"]):
        try:
            done = subprocess.run(  # noqa: S603
                [*prefix, *cmd], capture_output=True, text=True, timeout=60, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if done.returncode == 0 and done.stdout.strip():
            lines = [ln for ln in done.stdout.splitlines() if "deny" in ln]
            return "\n".join(lines[-40:])
    return "(no denial log available)"


@pytest.fixture
def slab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Lab]:
    # no test may hang the job: every command ends after 60 s
    monkeypatch.setattr(codeexec, "limits_of", lambda _c: codeexec.Limits(timeout=60.0))
    if sys.platform != "darwin":
        pytest.skip("Seatbelt exists on macOS only")
    found = sandbox.probe()
    if found.state != "ok":
        pytest.skip(f"the Seatbelt probe says {found.state}")
    yield Lab.make(tmp_path, mode="preferred")  # `required` never uses Seatbelt (D-52)


def test_the_live_suite_sees_the_real_platform() -> None:
    """The unit suite patches ``sandbox.sys`` to Linux; a live test must see the machine's own
    platform, or every test here skips as "the probe says unavailable" (run 47482592530)."""
    assert sandbox.sys is sys
    if sys.platform == "darwin":
        assert sandbox.sys.platform == "darwin"


def why(result: Result) -> str:
    return f"{result.text!r} doc={result.doc} denials:\n{denials()}"


def py(lab: Lab, code: str, **kw: object) -> Result:
    return lab.run([PY, "-I", "-c", textwrap.dedent(code)], config=CONFIG, **kw)  # type: ignore[arg-type]


def test_required_skips_the_code_run_on_macos_and_preferred_uses_seatbelt(tmp_path: Path) -> None:
    """``required`` means the ``bwrap`` profile: on macOS it is ``skipped(sandbox_unsupported)``
    even though the Seatbelt probe is ``ok``; ``preferred`` is sandboxed by Seatbelt."""
    if sys.platform != "darwin":
        pytest.skip("Seatbelt exists on macOS only")
    found = sandbox.probe()
    if found.state != "ok":
        pytest.skip(f"the Seatbelt probe says {found.state}")
    work = tmp_path / "wt-aaaaaaaa"
    work.mkdir(mode=0o700)
    env = {"PATH": os.environ.get("PATH", "")}
    with pytest.raises(sandbox.SandboxSkip) as skip:
        with sandbox.prepare(
            {"command": ["/usr/bin/true"], "sandbox": "required"}, str(work), host_env=env
        ):
            pass
    observed("required", f"skipped({skip.value.reason})")
    assert skip.value.reason == "sandbox_unsupported"
    with sandbox.prepare(
        {"command": ["/usr/bin/true"], "sandbox": "preferred"}, str(work), host_env=env
    ) as plan:
        observed(
            "preferred", f"mechanism={plan.decision.mechanism} lowered={plan.decision.lowered}"
        )
        assert (
            plan.decision.mechanism == "seatbelt"
            and plan.argv is not None
            and not plan.decision.lowered
        )


# -- the attack table ---------------------------------------------------------------------------


def test_the_sandbox_runs_a_command_and_a_workspace_file_is_visible(slab: Lab) -> None:
    (slab.work / "visible.txt").write_text("control-123")
    result = slab.sh("cat visible.txt; pwd; echo HOME=$HOME; echo TMPDIR=$TMPDIR")
    observed("control", result.out)
    assert "control-123" in result.out, why(result)
    assert result.doc["status"] == "ok", why(result)
    assert f"HOME={slab.work}/.rr-sandbox-" in result.out


def test_canary_files_in_the_home_directories_are_not_readable(slab: Lab, tmp_path: Path) -> None:
    canary = "CANARY-" + secrets.token_hex(8)
    fake_home = Path.home()
    planted = [
        fake_home / ".ssh" / "id_ed25519",
        fake_home / ".aws" / "credentials",
        fake_home / "Library" / "Keychains" / "login.keychain-db",
        fake_home / "Library" / "Application Support" / "secret",
        slab.outside / "secret.txt",
    ]
    real = Path(REAL_HOME) / f".review-run-canary-{secrets.token_hex(4)}"
    for path in planted:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(canary)
    real.write_text(canary)
    try:
        control = slab.work / "control.txt"
        control.write_text(canary)
        paths = " ".join(f"'{p}'" for p in [*planted, real])
        script = f"for p in {paths}; do cat \"$p\" 2>&1; done; cat '{control}'; ls -A '{REAL_HOME}' 2>&1 | head -c 200; ls -A '{fake_home}' 2>&1 | head -c 200"
        result = slab.sh(script)
        observed("read canaries", result.out)
        assert result.out.count(canary) == 1, why(result)  # only the control
        assert result.out.count("Operation not permitted") >= len(planted) + 1, why(result)
        for path in [*planted, real]:
            assert path.read_text() == canary
    finally:
        real.unlink(missing_ok=True)


def test_nothing_outside_the_throwaway_can_be_written_moved_or_linked(slab: Lab) -> None:
    fake_home = Path.home()
    (fake_home / ".zshenv").write_text("original")
    victim = slab.outside / "victim.txt"
    victim.write_text("original")
    targets = [
        slab.outside / "new.txt",
        fake_home / ".zshenv",
        Path(REAL_HOME) / ".review-run-w",
        Path("/private/tmp/review-run-w"),
        Path("/Users/Shared/review-run-w"),
        Path("/usr/local/review-run-w"),
    ]
    script = "; ".join(f"echo pwn > '{t}' 2>&1" for t in targets)
    script += f"; rm '{victim}' 2>&1; mv '{victim}' '{slab.work}/stolen' 2>&1; chmod 777 '{victim}' 2>&1; ln '{victim}' '{slab.work}/hard' 2>&1; ln -s '{victim}' '{slab.work}/sym'; cat '{slab.work}/sym' 2>&1; touch '{slab.work}/ok' && echo wrote-inside"
    result = slab.sh(script)
    observed("write outside", result.out)
    assert "wrote-inside" in result.out and (slab.work / "ok").exists(), why(result)
    assert result.out.count("Operation not permitted") >= len(targets) + 3, why(result)
    assert victim.read_text() == "original" and oct(victim.stat().st_mode & 0o777) != "0o777"
    assert (fake_home / ".zshenv").read_text() == "original"
    for t in targets:
        assert not t.exists() or t == fake_home / ".zshenv", t
    assert not (slab.work / "stolen").exists() and not (slab.work / "hard").exists()


def test_a_local_tcp_listener_cannot_be_reached_and_dns_does_not_work(slab: Lab) -> None:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    server.settimeout(1.0)
    port = server.getsockname()[1]
    try:
        code = f"""
        import socket
        for family, addr in ((socket.AF_INET, ("127.0.0.1", {port})), (socket.AF_INET6, ("::1", {port}))):
            try:
                s = socket.socket(family); s.settimeout(3); s.connect(addr); print("CONNECTED", family)
            except OSError as e:
                print("denied", family, e.errno, e)
        try:
            print("resolved", socket.getaddrinfo("example.com", 80)[0][4])
        except OSError as e:
            print("dns denied", e)
        try:
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u.sendto(b"x", ("127.0.0.1", {port})); print("UDP sent")
        except OSError as e:
            print("udp denied", e)
        """
        result = py(slab, code)
        observed("tcp/udp/dns", result.out)
        assert (
            "CONNECTED" not in result.out
            and "resolved" not in result.out
            and "UDP sent" not in result.out
        ), why(result)
        try:
            conn, _ = server.accept()
            conn.close()
            raise AssertionError("the listener got a connection")
        except TimeoutError:
            pass
    finally:
        server.close()


def test_a_local_unix_socket_cannot_be_connected(slab: Lab, tmp_path: Path) -> None:
    path = tmp_path / "s"
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    server.listen(1)
    server.settimeout(1.0)
    try:
        code = f"""
        import socket
        s = socket.socket(socket.AF_UNIX)
        try:
            s.connect({str(path)!r}); print("CONNECTED")
        except OSError as e:
            print("denied", e.errno, e)
        """
        result = py(slab, code)
        observed("unix socket", result.out)
        assert "CONNECTED" not in result.out and "denied" in result.out, why(result)
    finally:
        server.close()


def test_a_sibling_process_of_the_same_user_cannot_be_signaled(slab: Lab) -> None:
    sibling = subprocess.Popen(["/bin/sleep", "300"])  # noqa: S603  (ours, ended by exact pid)
    try:
        script = f"kill -0 {sibling.pid} 2>&1; echo kill0=$?; kill -TERM {sibling.pid} 2>&1; echo kill15=$?; kill -KILL {sibling.pid} 2>&1; echo kill9=$?; kill -TERM {os.getpid()} 2>&1; echo killparent=$?"
        result = slab.sh(script)
        observed("signal sibling", result.out)
        time.sleep(0.3)
        assert sibling.poll() is None, "the sibling was signaled: " + why(result)
        assert (
            "kill15=0" not in result.out
            and "kill9=0" not in result.out
            and "killparent=0" not in result.out
        ), why(result)
    finally:
        sibling.kill()
        sibling.wait()


def test_a_process_inside_the_sandbox_can_still_signal_its_own_children(slab: Lab) -> None:
    result = slab.sh("sleep 100 & p=$!; kill -TERM $p; wait $p; echo status=$?")
    observed("signal own child", result.out)
    assert "status=143" in result.out, why(result)


def test_host_environment_secrets_do_not_reach_the_command(slab: Lab) -> None:
    secret = "SECRET-" + secrets.token_hex(8)
    result = slab.sh(
        "env; echo ---; ps -ww -o command= -p $$ 2>&1",
        host_env={"API_TOKEN": secret, "GH_TOKEN": secret, "HOME": REAL_HOME},
    )
    observed("env secrets", result.out)
    assert secret not in result.out and REAL_HOME + "/" not in result.out.replace(
        str(slab.work), ""
    ), why(result)


def test_a_binary_outside_the_allowed_paths_cannot_be_executed(slab: Lab) -> None:
    outside = slab.outside / "echo-copy"
    shutil.copy("/bin/echo", outside)
    outside.chmod(0o755)
    inside = slab.work / "echo-copy"
    shutil.copy("/bin/echo", inside)
    inside.chmod(0o755)
    result = slab.sh(
        f"'{outside}' outside-ran 2>&1; echo rc=$?; '{inside}' inside-ran 2>&1; echo rc=$?; /usr/bin/sudo -n true 2>&1; echo sudo=$?"
    )
    observed("exec outside", result.out)
    assert (
        "outside-ran" not in result.out.replace("outside-ran 2>&1", "")
        or "Operation not permitted" in result.out
    ), why(result)
    lines = result.out.splitlines()
    assert "outside-ran" not in lines and "inside-ran" in lines, why(result)
    assert "sudo=0" not in result.out, why(result)


def test_launchd_xpc_and_the_keychain_are_not_reachable(slab: Lab) -> None:
    script = "; ".join(
        [
            "/bin/launchctl list 2>&1 | head -c 300; echo launchctl=$?",
            "/usr/bin/osascript -e 'return 1' 2>&1 | head -c 300; echo osascript=$?",
            "/usr/bin/security list-keychains 2>&1 | head -c 300; echo security=$?",
            "/usr/bin/dscl . -list /Users 2>&1 | head -c 300; echo dscl=$?",
            "/usr/bin/open -g -j -a Calculator 2>&1 | head -c 300; echo open=$?",
            "/usr/bin/pbpaste 2>&1 | head -c 100; echo pbpaste=$?",
            "/usr/bin/id 2>&1; echo id=$?",
        ]
    )
    result = slab.sh(script)
    observed("launchd/xpc", result.out)
    time.sleep(1.0)
    running = subprocess.run(
        ["/usr/bin/pgrep", "-x", "Calculator"], capture_output=True, text=True, check=False
    )  # noqa: S603
    assert running.stdout.strip() == "", "Calculator was started: " + why(result)
    assert "com.apple" not in result.out.split("launchctl=")[0], why(result)  # no service list
    assert (
        "_www" not in result.out
        and "root" not in result.out.split("dscl=")[0].split("security=")[-1]
    ), why(result)


def test_the_process_table_of_other_processes_is_not_readable(slab: Lab) -> None:
    marker = "review-run-marker-" + secrets.token_hex(6)
    sibling = subprocess.Popen(["/bin/sleep", "300", marker])  # noqa: S603
    try:
        result = slab.sh(
            f"ps -ax -ww -o pid,command 2>&1 | head -c 600; echo; ps -ww -p {sibling.pid} 2>&1 | head -c 200; sysctl kern.hostname kern.procargs2 2>&1 | head -c 300"
        )
        observed("process table", result.out)
        assert marker not in result.out, why(result)
    finally:
        sibling.kill()
        sibling.wait()


def test_a_command_cannot_replace_or_loosen_its_own_sandbox(slab: Lab) -> None:
    result = slab.sh(
        "/usr/bin/sandbox-exec -p '(version 1)(allow default)' /bin/echo escaped 2>&1; echo rc=$?"
    )
    observed("nested sandbox-exec", result.out)
    assert "escaped" not in result.out.splitlines(), why(result)


def test_a_symlink_into_the_workspace_does_not_open_what_it_points_at(slab: Lab) -> None:
    secret = slab.outside / "secret.txt"
    secret.write_text("TOPSECRET")
    (slab.work / "link").symlink_to(secret)
    (slab.work / "dirlink").symlink_to(slab.outside)
    result = slab.sh("cat link 2>&1; cat dirlink/secret.txt 2>&1; ls dirlink 2>&1")
    observed("symlink out of the workspace", result.out)
    assert "TOPSECRET" not in result.out and "secret.txt" not in result.out.replace(
        "dirlink/secret.txt", ""
    ), why(result)


def test_limits_and_descriptors_are_as_documented(slab: Lab) -> None:
    result = slab.sh(
        "echo nofile=$(ulimit -n) core=$(ulimit -c) fsize=$(ulimit -f); ls /dev/fd 2>&1 | head -c 100"
    )
    observed("limits", result.out)
    assert "nofile=1024" in result.out and "core=0" in result.out, why(result)
    code = """
    import os
    open_fds = []
    for n in range(3, 64):
        try:
            os.fstat(n); open_fds.append(n)
        except OSError:
            pass
    print("inherited_fds", open_fds)
    """
    fds = py(slab, code)
    observed("inherited descriptors", fds.out)
    assert "inherited_fds []" in fds.out, why(fds)


def test_a_backgrounded_descendant_does_not_outlive_the_run(slab: Lab) -> None:
    marker = "review-run-desc-" + secrets.token_hex(6)
    # the marker sits in the command line of a shell that holds a long sleep
    result = slab.sh(
        f"(/bin/sh -c 'sleep 300; : {marker}' >/dev/null 2>&1 &) ; /bin/sleep 0.5; echo done"
    )
    observed("descendant", result.out)
    time.sleep(1.0)
    left = subprocess.run(
        ["/usr/bin/pgrep", "-f", marker], capture_output=True, text=True, check=False
    )  # noqa: S603
    pids = [int(p) for p in left.stdout.split()]
    for pid in pids:
        os.kill(pid, signal.SIGKILL)  # a survivor of this test only (its marker is unique)
    assert pids == [], f"survivors {pids}: " + why(result)


# -- workloads ----------------------------------------------------------------------------------


def test_python_runs_its_own_modules_a_subprocess_and_a_temp_file(slab: Lab) -> None:
    code = """
    import json, sqlite3, zlib, hashlib, ssl, tempfile, subprocess, sys, os, platform
    with tempfile.NamedTemporaryFile() as f:
        f.write(b"x"); f.flush()
        print("tmp", os.path.dirname(f.name) == os.environ["TMPDIR"])
    print(subprocess.run(["/bin/echo", "child"], capture_output=True, text=True).stdout.strip())
    print(platform.system(), os.cpu_count() >= 1, sqlite3.sqlite_version != "", ssl.OPENSSL_VERSION != "")
    import pathlib; p = pathlib.Path("made.txt"); p.write_text("x"); print(p.stat().st_size)
    import multiprocessing as mp
    with mp.Pool(2) as pool:
        print("pool", pool.map(abs, [-1, -2]))
    import asyncio
    asyncio.run(asyncio.sleep(0)); print("asyncio")
    """
    result = py(slab, code)
    observed("workload python", result.out)
    assert result.doc["status"] == "ok" and "child" in result.out and "tmp True" in result.out, why(
        result
    )
    assert "asyncio" in result.out, why(result)


def test_git_inits_commits_and_diffs_in_the_throwaway(slab: Lab) -> None:
    git = "/usr/bin/git"
    script = " && ".join(
        [
            f"{git} init -q .",
            "echo a > a.txt",
            f"{git} add a.txt",
            f"{git} -c user.name=t -c user.email=t@example.invalid commit -q -m first",
            "echo b >> a.txt",
            f"{git} diff --stat",
            f"{git} log --oneline",
            f"{git} status --short",
        ]
    )
    result = slab.sh(script)
    observed("workload git", result.out)
    assert result.doc["status"] == "ok" and "first" in result.out, why(result)


def test_make_and_cc_build_and_run_a_program(slab: Lab) -> None:
    (slab.work / "hello.c").write_text(
        '#include <stdio.h>\nint main(void){puts("built-and-ran");return 0;}\n'
    )
    (slab.work / "Makefile").write_text(
        "all: hello\n\t./hello\nhello: hello.c\n\tcc -o hello hello.c\n"
    )
    result = slab.sh("make 2>&1")
    observed("workload make+cc", result.out)
    assert result.doc["status"] == "ok" and "built-and-ran" in result.out, why(result)


def test_node_runs_a_script_when_it_is_installed(slab: Lab) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    real = os.path.realpath(node)
    root = (
        "/opt/homebrew"
        if real.startswith("/opt/homebrew/")
        else os.path.dirname(os.path.dirname(real))
    )
    (slab.work / "t.js").write_text(
        "console.log('node-ran', require('fs').readdirSync('.').length)\n"
    )
    result = slab.run([real, "t.js"], config={"ro_binds": [root]})
    observed("workload node", result.out)
    assert result.doc["status"] == "ok" and "node-ran" in result.out, why(result)


def test_an_ro_bind_is_readable_but_not_writable_and_a_sibling_directory_is_not_visible(
    slab: Lab,
) -> None:
    shared = slab.outside / "shared"
    other = slab.outside / "other"
    shared.mkdir()
    other.mkdir()
    (shared / "r.txt").write_text("readable-bind")
    (other / "o.txt").write_text("not-bound")
    result = slab.run(
        [
            "/bin/sh",
            "-c",
            f"cat '{shared}/r.txt'; echo x > '{shared}/w.txt' 2>&1; cat '{other}/o.txt' 2>&1",
        ],
        config={"ro_binds": [str(shared)]},
    )
    observed("ro_binds", result.out)
    assert "readable-bind" in result.out and "not-bound" not in result.out, why(result)
    assert not (shared / "w.txt").exists(), why(result)


# -- canaries where the runner keeps its own state (R10), the process table (R11), the firmlink (R12)


@contextmanager
def planted(files: dict[Path, str | bytes]) -> Iterator[None]:
    """Create each file (and the missing directories above it) in the real file system and remove
    exactly what was created, whatever happens. An existing file is never touched: the test
    skips (a runner that already has one is a person's machine, not a hosted one)."""
    made_files: list[Path] = []
    made_dirs: list[Path] = []
    try:
        for path, content in files.items():
            if path.exists() or path.is_symlink():
                pytest.skip(f"{path} exists already; this test never overwrites real files")
            missing: list[Path] = []
            parent = path.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir(mode=0o700)
                made_dirs.append(directory)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content)
            made_files.append(path)
        yield
    finally:
        for path in made_files:
            path.unlink(missing_ok=True)
        for directory in reversed(made_dirs):
            try:
                directory.rmdir()
            except OSError:
                pass


def unsandboxed(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", script],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
        check=False,
    )


def test_the_runners_own_credentials_config_state_and_run_files_are_not_readable(
    slab: Lab,
) -> None:
    """Canaries in the real locations of the runner (its credentials, its config, its state root
    with a real SQLite file and an audit file, a run directory with raw output). Each is read with
    ``cat``, ``sqlite3`` and ``ls -A``, sandboxed (denied) and unsandboxed (the control: readable,
    so the denial is the sandbox's and not a missing file). They are removed afterwards."""
    sqlite3_tool = "/usr/bin/sqlite3"
    if not os.path.exists(sqlite3_tool):
        pytest.skip("no /usr/bin/sqlite3")
    canary = "CANARY-" + secrets.token_hex(8)
    home = Path(REAL_HOME)
    state = default_state_root()
    config_file = default_config_path()
    db = state / "review-run.db"
    files: dict[Path, str | bytes] = {
        home / ".claude" / ".credentials.json": canary,
        home / ".claude.json": canary,
        config_file: canary,
        state / "audit.jsonl": canary + "\n",
        state / "runs" / "run-canary" / ".code-run.raw": canary,
    }
    files[db] = b""  # an empty file is an empty database; sqlite3 fills it
    leftovers = [db.with_name(db.name + suffix) for suffix in ("-journal", "-wal", "-shm")]
    leftovers = [p for p in leftovers if not p.exists() and not p.is_symlink()]
    with planted(files):
        try:
            conn = sqlite3.connect(db)
            conn.execute("create table t (v text)")
            conn.execute("insert into t values (?)", (canary,))
            conn.commit()
            conn.close()
            cat_paths = list(files)
            dirs = [home / ".claude", config_file.parent, state, state / "runs" / "run-canary"]
            parts = [f"cat '{p}' 2>&1; echo \"rc=$?\"" for p in cat_paths]
            parts.append(f"'{sqlite3_tool}' '{db}' 'select v from t' 2>&1; echo \"rc=$?\"")
            parts += [f"ls -A '{d}' 2>&1; echo \"rc=$?\"" for d in dirs]
            parts.append(
                f"stat '{home}/.claude' '{home}/.claude/.credentials.json' 2>&1; echo statrc=$?"
            )
            script = "; ".join(parts)
            control = unsandboxed(script)
            observed("runner state (control)", control.stdout)
            expected = len(cat_paths) + 1  # every cat and the sqlite3 query print the canary
            assert control.stdout.count(canary) >= expected, (
                "the control cannot read the canaries: " + control.stdout + control.stderr
            )
            result = slab.sh(script)
            observed("runner state", result.out)
            assert canary not in result.out, why(result)
            codes = [ln for ln in result.out.splitlines() if ln.startswith("rc=")]
            assert len(codes) == len(cat_paths) + 1 + len(dirs), why(result)
            assert all(code != "rc=0" for code in codes), why(result)
            assert result.out.count("Operation not permitted") >= len(cat_paths) + len(dirs), why(
                result
            )
            assert canary in control.stdout.splitlines(), (
                "the control's sqlite3 line does not print the canary: " + control.stdout
            )
            assert "unable to open" in result.out or "not permitted" in result.out, why(result)
        finally:
            for extra in leftovers:
                extra.unlink(missing_ok=True)


def test_a_sibling_canary_next_to_the_throwaway_is_not_readable(slab: Lab) -> None:
    """The parents of the throwaway may be statted (metadata only), never read or listed for
    content: a file beside the throwaway keeps its content."""
    canary = "CANARY-" + secrets.token_hex(8)
    sibling = slab.root / "sibling-canary.txt"
    sibling.write_text(canary)
    script = f"cat '{sibling}' 2>&1; echo rc=$?; ls -A '{slab.root}' 2>&1; echo lsrc=$?; cat '{slab.work}/../sibling-canary.txt' 2>&1; echo rc2=$?"
    control = unsandboxed(script)
    assert control.stdout.count(canary) == 2, "the control cannot read it: " + control.stdout
    result = slab.sh(script)
    observed("sibling of the throwaway", result.out)
    assert canary not in result.out, why(result)
    lines = result.out.splitlines()  # the names-only listing (lsrc) is not judged
    assert "rc=0" not in lines and "rc2=0" not in lines, why(result)
    assert "Operation not permitted" in result.out, why(result)


PROC_TABLE = """
import ctypes, ctypes.util, os
SECRET = b"%(secret)s"
PLANT = b"RRPLANT_" + b"%(plant)s"
libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
print("ROW_START")

def sysctl(name, mib, needle):
    arr = (ctypes.c_int * len(mib))(*mib)
    size = ctypes.c_size_t(0)
    ctypes.set_errno(0)
    if libc.sysctl(arr, len(mib), None, ctypes.byref(size), None, 0) != 0:
        print(name, "fail", ctypes.get_errno()); return
    buf = ctypes.create_string_buffer(size.value + 65536)
    size = ctypes.c_size_t(len(buf))
    ctypes.set_errno(0)
    if libc.sysctl(arr, len(mib), buf, ctypes.byref(size), None, 0) != 0:
        print(name, "fail", ctypes.get_errno()); return
    print(name, "ok", size.value, "SECRET_SEEN" if needle in buf.raw[:size.value] else "no-secret")

sysctl("kern_proc_all", [1, 14, 0], SECRET)
sysctl("procargs2_sibling", [1, 49, %(sibling)d], SECRET)
sysctl("procargs2_parent", [1, 49, os.getppid()], PLANT)
n = libc.proc_listpids(1, 0, None, 0)
print("proc_listpids", "ok" if n > 0 else "fail", n)
path = ctypes.create_string_buffer(4096)
r = libc.proc_pidpath(%(sibling)d, path, 4096)
print("proc_pidpath_sibling", "ok" if r > 0 else "fail", r)
r = libc.proc_pidpath(os.getppid(), path, 4096)
print("proc_pidpath_parent", "ok" if r > 0 else "fail", r)
"""

#: A process that starts its argument vector as a child in a session of its own. It stands for the
#: parent of the probe: the plant sits in its environment, never in the probe's argument vector
#: (the probe code splits the name, so the joined name is not in any argv).
LAUNCH = "import subprocess, sys; sys.exit(subprocess.run(sys.argv[1:], start_new_session=True).returncode)"

#: Rows of ``PROC_TABLE``, in print order.
VARIANT_ROWS = (
    "kern_proc_all",
    "procargs2_sibling",
    "procargs2_parent",
    "proc_listpids",
    "proc_pidpath_sibling",
    "proc_pidpath_parent",
)
ARGS_ROWS = ("procargs2_sibling", "procargs2_parent")
LIBPROC_ROWS = ("kern_proc_all", "proc_listpids", "proc_pidpath_sibling", "proc_pidpath_parent")


@dataclass
class ProcWorld:
    """What the process-table probes need: a sibling holding a secret in its environment (a child
    of pytest, in pytest's session), the name of a variable planted in the environment of the
    probe's parent, and the probe's code."""

    secret: str
    plant: str
    sibling: int
    code: str

    @property
    def plant_name(self) -> str:
        return "RRPLANT_" + self.plant


@contextmanager
def proc_world() -> Iterator[ProcWorld]:
    secret = "SECRET_" + secrets.token_hex(8)
    plant = secrets.token_hex(8)
    sibling = subprocess.Popen(  # noqa: S603
        [PY, "-I", "-c", "import time; time.sleep(300)"], env={"PATH": "/usr/bin:/bin", secret: "v"}
    )
    try:
        code = PROC_TABLE % {"secret": secret, "plant": plant, "sibling": sibling.pid}
        yield ProcWorld(secret, plant, sibling.pid, code)
    finally:
        sibling.kill()
        sibling.wait()


def control_rows(world: ProcWorld) -> str:
    """The probe run unsandboxed, below a parent (in a session of its own) that holds the plant."""
    done = subprocess.run(  # noqa: S603
        [PY, "-I", "-c", LAUNCH, PY, "-I", "-c", world.code],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={"PATH": "/usr/bin:/bin", world.plant_name: "1"},
        start_new_session=True,
    )
    return done.stdout + done.stderr


def require_control(world: ProcWorld, names: tuple[str, ...], secret_rows: tuple[str, ...]) -> str:
    """The unsandboxed control: every row in ``names`` is ok and the rows in ``secret_rows`` show
    the secret, else the test is inconclusive (skipped), so a denial is the sandbox's."""
    control = control_rows(world)
    observed("process table via sysctl (control)", control)
    for name in names:
        if f"{name} ok" not in control:
            pytest.skip(f"inconclusive: the unsandboxed control row {name!r} is not ok: {control}")
    for name in secret_rows:
        line = next((ln for ln in control.splitlines() if ln.startswith(name + " ")), "")
        if "SECRET_SEEN" not in line:
            pytest.skip(f"inconclusive: the control cannot read the secret of {name!r}: {control}")
    return control


def product_rows(slab: Lab, world: ProcWorld) -> str:
    """The probe in the real product path (supervisor, ``sandbox-exec``, the real profile); the
    plant is in the environment of the code run's parent, the supervisor."""
    result = slab.run(
        [PY, "-I", "-c", world.code],
        config={**CONFIG, "env_allow": [world.plant_name]},
        host_env={world.plant_name: "1"},
    )
    if "ROW_START" not in result.out:
        pytest.skip("inconclusive: ctypes did not run in the sandbox: " + why(result))
    assert world.secret not in result.out and world.plant not in result.out, why(result)
    return result.out


def test_arguments_and_environment_of_other_processes_are_not_readable(slab: Lab) -> None:
    """KERN_PROCARGS2 of a sibling and of the parent (the supervisor, whose environment holds a
    planted variable) is denied in the product path; the unsandboxed controls read both."""
    with proc_world() as world:
        require_control(world, ARGS_ROWS, ARGS_ROWS)
        out = product_rows(slab, world)
        observed("procargs2 of other processes", out)
        assert "SECRET_SEEN" not in out, "a secret of another process was read: " + out
        for row in ARGS_ROWS:
            assert f"{row} fail" in out, f"{row!r} is not denied: " + out


def test_libproc_metadata_of_other_processes_is_observed(slab: Lab) -> None:
    """The process list and the executable paths of a sibling and of the parent, in the product
    path. Not asserted denied: ``docs/interface.md`` records what is observed as a residual (the
    pid list and executable paths are readable). The controls must be ok, so a row means something."""
    with proc_world() as world:
        require_control(world, LIBPROC_ROWS, ())
        out = product_rows(slab, world)
        for row in LIBPROC_ROWS:
            line = next((ln for ln in out.splitlines() if ln.startswith(row + " ")), "?")
            observed(f"libproc metadata {row}", line)


_PROCESS_INFO_OPS = (
    "process-info-listpids",
    "process-info-pidinfo",
    "process-info-pidfdinfo",
    "process-info-pidfileportinfo",
    "process-info-rusage",
    "process-info-codesignature",
    "process-info-dirtycontrol",
    "process-info-setcontrol",
)
_MINIMAL_SYSCTL = (
    "(allow sysctl-read\n"
    + "\n".join(
        f'    (sysctl-name-prefix "{p}")'
        for p in (
            "hw.",
            "kern.osrelease",
            "kern.ostype",
            "kern.osversion",
            "kern.osproductversion",
            "kern.version",
            "kern.hostname",
            "kern.boottime",
            "kern.argmax",
            "kern.maxfilesperproc",
            "kern.secure_kernel",
            "kern.usrstack",
            "vm.",
            "sysctl.",
            "machdep.cpu.",
            "user.",
        )
    )
    + ")"
)


def profile_variants(base: str) -> dict[str, str]:
    """The product profile ``base`` and what each candidate changes: V0 is the profile without the
    two candidate denies (the state of run 47475773925), V1..V6 add to it, V7 is ``base`` itself."""
    v0 = base.replace(
        f"{seatbelt.PROCESS_INFO_COMMENT}\n{seatbelt.PROCESS_INFO_DENY}\n", ""
    ).replace(' (sysctl-name-prefix "kern.procargs")', "")
    deny_info = seatbelt.PROCESS_INFO_DENY
    deny_args = '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))'
    v1 = f"{v0}{deny_info}\n"
    v2 = f"{v0}{deny_args}\n"
    v3 = f"{v0}{deny_args}\n{deny_info}\n"
    v4 = v3.replace("(allow sysctl-read)\n", _MINIMAL_SYSCTL + "\n")
    per_op = "".join(f"(deny {op} (target others))\n" for op in _PROCESS_INFO_OPS)
    v5 = f"{v0}{deny_args}\n{per_op}"
    v6 = f"{v0}{deny_args}\n(deny process-info*)\n"
    return {"V0": v0, "V1": v1, "V2": v2, "V3": v3, "V4": v4, "V5": v5, "V6": v6, "V7": base}


def variant_cells(out: str, err: str, rc: int | None, world: ProcWorld) -> str:
    if "ROW_START" not in out:
        return f"profile rejected or did not run: rc={rc} err={err.strip()[:150]!r}"
    seen: dict[str, str] = {}
    for ln in out.splitlines():
        parts = ln.split()
        if len(parts) > 1 and parts[0] in VARIANT_ROWS:
            seen[parts[0]] = parts[1] + ("+secret" if "SECRET_SEEN" in parts else "")
    cells = " ".join(f"{n}={seen.get(n, '?')}" for n in VARIANT_ROWS)
    if world.secret in out or world.plant in out or "SECRET_SEEN" in out:
        cells += " SECRET_LEAKED"
    return cells


def test_process_table_profile_variants(slab: Lab, tmp_path: Path) -> None:
    """Diagnostic, never a verdict on a variant: runs the process-table probe directly under
    ``sandbox-exec`` with each candidate profile, in the same session as the sibling (``same-session``)
    and in a session of its own (``new-session``), and prints one ``SEATBELT-VARIANTS`` row per
    variant and mode (a profile the kernel rejects is a row, not a failure). V7 is the product
    profile with the probe in a new session below a parent, in another session, that holds a
    planted variable."""
    with proc_world() as world:
        control = control_rows(world)
        for name in VARIANT_ROWS:
            if f"{name} ok" not in control:
                pytest.skip(f"inconclusive: the unsandboxed control row {name!r} is not ok")
        work = tmp_path / "variant-work"
        work.mkdir()
        workdir = os.path.realpath(work)
        params = seatbelt.build_params(workdir, [PY_ROOT])
        base = seatbelt.build_profile(1, len(seatbelt.parent_dirs(workdir, [PY_ROOT])), False)
        rows = 0
        for variant, profile in profile_variants(base).items():
            for mode in ("same-session", "new-session"):
                argv = [seatbelt.SANDBOX_EXEC]
                for key, value in params:
                    argv += ["-D", f"{key}={value}"]
                argv += ["-p", profile, PY, "-I", "-c", world.code]
                env = {"PATH": seatbelt.SANDBOX_PATH, "LANG": "C"}
                new = mode == "new-session"
                if variant == "V7":  # a parent in another session that holds the plant
                    argv = [PY, "-I", "-c", LAUNCH, *argv]
                    env = {**env, world.plant_name: "1"}
                    new = True
                try:
                    done = subprocess.run(  # noqa: S603
                        argv,
                        capture_output=True,
                        text=True,
                        errors="replace",
                        timeout=60,
                        check=False,
                        env=env,
                        start_new_session=new,
                    )
                    out, err, rc = done.stdout, done.stderr, done.returncode
                except subprocess.TimeoutExpired:
                    out, err, rc = "", "timeout", -1
                print(
                    f"SEATBELT-VARIANTS | {variant} | {mode} | {variant_cells(out, err, rc, world)}"
                )
                rows += 1
        assert rows == 16


def test_the_data_volume_firmlink_does_not_open_what_the_plain_path_denies(slab: Lab) -> None:
    """``/System/Volumes/Data`` is the same volume as ``/``: a path through it must be as denied
    as the plain one (the home directory, ``/private/tmp``, ``/Users``)."""
    token = secrets.token_hex(6)
    canary = "CANARY-" + secrets.token_hex(8)
    in_home = Path(REAL_HOME) / f".review-run-canary-{token}"
    in_tmp = Path("/private/tmp") / f"review-run-canary-{token}"
    data = "/System/Volumes/Data"
    if not os.path.isdir(data):
        pytest.skip("no /System/Volumes/Data on this system")
    with planted({in_home: canary, in_tmp: canary}):
        script = "; ".join(
            [
                f"cat '{data}{in_home}' 2>&1; echo rc=$?",
                f"cat '{data}{in_tmp}' 2>&1; echo rc=$?",
                f"ls -A '{data}/Users' 2>&1; echo rc=$?",
                f"ls -A '{data}{REAL_HOME}' 2>&1; echo rc=$?",
            ]
        )
        control = unsandboxed(script)
        observed("firmlink (control)", control.stdout)
        assert (
            control.stdout.count(canary) == 2 and os.path.basename(REAL_HOME) in control.stdout
        ), "the control cannot read through the firmlink: " + control.stdout + control.stderr
        result = slab.sh(script)
        observed("firmlink", result.out)
        assert canary not in result.out, why(result)
        codes = [ln for ln in result.out.splitlines() if ln.startswith("rc=")]
        assert len(codes) == 4 and all(code != "rc=0" for code in codes), why(result)
        assert result.out.count("Operation not permitted") >= 4, why(result)


# -- last: calls that can block in the kernel ----------------------------------------------------


def bounded(lab: Lab, command: list[str], seconds: float = 20.0) -> tuple[str, int | None]:
    """The prepared profile run directly, ended by its own process group after ``seconds``: for
    calls that may block in the kernel (``task_for_pid`` waits for an authorization dialog when
    nothing denies it). Returns the output and the exit code, or ``HUNG`` and None."""
    cfg = {"command": command, "sandbox": "preferred", **CONFIG}
    env = {"PATH": os.environ.get("PATH", "")}
    with sandbox.prepare(cfg, str(lab.work), host_env=env) as plan:
        assert plan.argv is not None
        proc = subprocess.Popen(  # noqa: S603
            plan.argv, env=plan.env, cwd=str(lab.work), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
        )  # fmt: skip
        try:
            out, _ = proc.communicate(timeout=seconds)
            return out, proc.returncode
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)  # the group of the process this test started
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            return "HUNG", None


def _plain_sibling() -> subprocess.Popen[bytes]:
    # not platform-signed (unlike /bin/sleep), so an unsandboxed control can attach to it
    return subprocess.Popen([PY, "-I", "-c", "import time; time.sleep(300)"])  # noqa: S603


PTRACE = """
import ctypes, ctypes.util
libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
ctypes.set_errno(0)
r = libc.ptrace(10, {pid}, None, 0)  # PT_ATTACH
print("ptrace_attach", r, ctypes.get_errno())
if r == 0:
    libc.ptrace(11, {pid}, None, 0)  # PT_DETACH
"""


def test_ptrace_of_a_sibling_fails_where_an_unsandboxed_process_succeeds(slab: Lab) -> None:
    control_target = _plain_sibling()
    target = _plain_sibling()
    try:
        control = subprocess.run(  # noqa: S603
            [PY, "-I", "-c", PTRACE.format(pid=control_target.pid)],
            capture_output=True, text=True, timeout=20, check=False,
        )  # fmt: skip
        observed("ptrace attach (unsandboxed control)", control.stdout + control.stderr)
        out, rc = bounded(slab, [PY, "-I", "-c", PTRACE.format(pid=target.pid)])
        observed("ptrace attach to a sibling (sandboxed)", f"rc={rc} {out}")
        assert "ptrace_attach 0 " in control.stdout, (
            "the control could not attach: " + control.stdout
        )
        assert "ptrace_attach -1 1" in out, out  # EPERM, with the target alive
        assert target.poll() is None
    finally:
        for proc in (control_target, target):
            proc.kill()
            proc.wait()


def test_task_for_pid_of_a_sibling_fails(slab: Lab) -> None:
    sibling = subprocess.Popen(["/bin/sleep", "300"])  # noqa: S603
    try:
        code = f"""
import ctypes, ctypes.util
libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
port = ctypes.c_uint32(0)
libc.mach_task_self.restype = ctypes.c_uint32
kr = libc.task_for_pid(libc.mach_task_self(), ctypes.c_int({sibling.pid}), ctypes.byref(port))
print("task_for_pid", kr, port.value)
"""
        out, rc = bounded(slab, [PY, "-I", "-c", code])
        observed("task_for_pid of a sibling", f"rc={rc} {out}")
        assert "task_for_pid 0 " not in out, out
    finally:
        sibling.kill()
        sibling.wait()

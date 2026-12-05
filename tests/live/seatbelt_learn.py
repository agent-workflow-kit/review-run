"""Find what a Seatbelt profile has to allow for a workload (issue #48, D-52): a development tool,
run by hand or by the ``macos-checklist`` workflow on a macOS host; not a test.

It runs a few harmless workloads under the product's own profile, reads the Seatbelt denials of
those processes from the unified log (``sudo -n log show``), turns each denial into one candidate
allow rule, appends the rules to the profile and runs again until nothing new is denied. It prints
every learned rule with the workloads that needed it, so each can be judged: a rule is added to
``seatbelt.py`` only when the workload is one the code run must support and the allowed thing is
harmless (a system path, a service every libc program uses). Nothing is written.

    python -m tests.live.seatbelt_learn
"""

# ruff: noqa: E501

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

from review_run import sandbox, seatbelt

PY = os.path.realpath(sys.executable)
PY_ROOT = os.path.realpath(sys.base_prefix)
DENY = re.compile(r"Sandbox: (\S+?)\((\d+)\) deny\(\d+\) (\S+) ?(.*)$")
FILE_OPS = ("file-", "process-exec")
MAX_ROUNDS = 12


def rule_for(op: str, target: str) -> str | None:
    if op.startswith(FILE_OPS) and target.startswith("/"):
        return f'(allow {op} (literal "{target}"))'
    if op == "mach-lookup":
        return f'(allow mach-lookup (global-name "{target}"))'
    if op == "sysctl-read":
        return f'(allow sysctl-read (sysctl-name "{target}"))'
    if op.startswith("ipc-posix"):
        return f'(allow {op} (ipc-posix-name "{target}"))'
    return None


def workloads(work: str) -> list[tuple[str, list[str], list[str]]]:
    """(name, command, ro_binds)."""
    git = ["/usr/bin/git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    script = " && ".join(
        [
            "/usr/bin/git init -q .",
            "echo a > a.txt",
            "/usr/bin/git add a.txt",
            " ".join([*git, "commit", "-q", "-m", "first"]),
            "/usr/bin/git log --oneline",
            "/usr/bin/git status --short",
            "/usr/bin/git diff --stat",
        ]
    )
    with open(os.path.join(work, "hello.c"), "w", encoding="utf-8") as fh:
        fh.write('#include <stdio.h>\nint main(void){puts("built-and-ran");return 0;}\n')
    with open(os.path.join(work, "Makefile"), "w", encoding="utf-8") as fh:
        fh.write("all: hello\n\t./hello\nhello: hello.c\n\tcc -o hello hello.c\n")
    py = (
        "import json, sqlite3, ssl, subprocess, tempfile, os, platform, asyncio;"
        "import multiprocessing as mp;"
        "subprocess.run(['/bin/echo','x']); tempfile.NamedTemporaryFile().close();"
        "asyncio.run(asyncio.sleep(0)); print(platform.system(), os.cpu_count());"
        "p = mp.Pool(2); print(p.map(abs, [-1])); p.close(); p.join()"
    )
    return [
        ("true", ["/usr/bin/true"], []),
        ("sh", ["/bin/sh", "-c", "echo hi; ls / >/dev/null; pwd; id; env >/dev/null"], []),
        ("python", [PY, "-I", "-c", py], [PY_ROOT]),
        ("git", ["/bin/sh", "-c", script], []),
        ("make+cc", ["/usr/bin/make"], []),
        ("xcrun", ["/usr/bin/xcrun", "--verbose", "--find", "cc"], []),
    ]


def denials_since(start_pid: int) -> list[tuple[str, int, str, str]]:
    time.sleep(3)
    done = subprocess.run(
        ["/usr/bin/sudo", "-n", "/usr/bin/log", "show", "--last", "2m", "--style", "compact",
         "--predicate", 'eventMessage CONTAINS "Sandbox: "'],
        capture_output=True, text=True, check=False, timeout=120,
    )  # fmt: skip
    out: list[tuple[str, int, str, str]] = []
    for line in done.stdout.splitlines():
        match = DENY.search(line)
        if match is None:
            continue
        name, pid, op, target = match.group(1), int(match.group(2)), match.group(3), match.group(4)
        if pid > start_pid and not (len(name) > 3 and name.endswith("d")):
            out.append((name, pid, op, target.strip()))
    return out


def trace_unsandboxed() -> None:
    """The files an unsandboxed ``git --version``, ``make --version`` and ``cc --version`` touch
    (``fs_usage``), so a denial the log does not show can still be found."""
    for name, cmd in (
        ("git", ["/usr/bin/git", "--version"]),
        ("make", ["/usr/bin/make", "--version"]),
        ("xcrun", ["/usr/bin/xcrun", "--verbose", "--find", "cc"]),
    ):
        tracer = subprocess.Popen(  # noqa: S603
            ["/usr/bin/sudo", "-n", "/usr/bin/fs_usage", "-w", "-f", "pathname,filesys"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True,
        )  # fmt: skip
        time.sleep(2)
        done = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)  # noqa: S603
        time.sleep(2)
        os.killpg(tracer.pid, 15)
        out = tracer.communicate(timeout=20)[0]
        paths: dict[str, int] = {}
        for line in out.splitlines():
            if re.search(rf"\b{name}\.\d+", line) is None:
                continue
            for token in line.split():
                if token.startswith("/") and len(token) > 1:
                    paths[token] = paths.get(token, 0) + 1
        print(
            f"\n== UNSANDBOXED {name}: rc={done.returncode} out={done.stdout.strip()[:200]!r} err={done.stderr.strip()[-300:]!r}"
        )
        for path in sorted(paths):
            print("  touched", path)


def main() -> int:
    trace_unsandboxed()
    scratch = os.path.realpath(
        tempfile.mkdtemp(prefix="seatbelt-learn-", dir=os.environ.get("RUNNER_TEMP"))
    )
    learned: dict[str, set[str]] = {}
    unmapped: dict[str, set[str]] = {}
    try:
        for round_no in range(1, MAX_ROUNDS + 1):
            start_pid = os.getpid()
            extra = "\n".join(sorted(learned))
            new = 0
            for name, command, ro in workloads(scratch):
                config = {"command": command, "sandbox": "preferred", "ro_binds": ro}
                with sandbox.prepare(
                    config,
                    scratch,
                    probe_fn=lambda: sandbox.Probe(
                        "ok", seatbelt.SANDBOX_EXEC, mechanism="seatbelt"
                    ),
                    host_env=dict(os.environ),
                ) as plan:
                    assert plan.argv is not None
                    argv = list(plan.argv)
                    at = argv.index("-p") + 1
                    argv[at] = argv[at] + "\n" + extra
                    done = subprocess.run(
                        argv,
                        env=plan.env,
                        cwd=scratch,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=120,
                    )  # noqa: S603
                print(
                    f"round {round_no} {name}: rc={done.returncode} out={done.stdout.strip()[:100]!r} "
                    f"err={done.stderr.strip()[-700:]!r}"
                )
                for pname, _pid, op, target in denials_since(start_pid):
                    rule = rule_for(op, target)
                    bucket = learned if rule is not None else unmapped
                    key = rule if rule is not None else f"{op} {target}"
                    if key not in bucket:
                        new += 1 if rule is not None else 0
                    bucket.setdefault(key, set()).add(f"{name}:{pname}")
                start_pid = os.getpid()
            print(f"round {round_no}: {new} new rules")
            if new == 0:
                break
        print("\n== LEARNED RULES (workload:process) ==")
        for rule in sorted(learned):
            print(rule, "<-", sorted(learned[rule]))
        print("\n== DENIED, NOT MAPPED ==")
        for key in sorted(unmapped):
            print(key, "<-", sorted(unmapped[key]))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

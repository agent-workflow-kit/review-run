"""Run review-run in an interpreter that looks like macOS (issue #152).

Not a test module: ``tests/test_non_linux_import.py`` starts it in a fresh interpreter, as
``python -I tests/non_linux_harness.py import`` or ``... cli <args>``. The standard library that
picks its implementation from the platform at import is loaded first (so it keeps working on this
host); then ``sys.platform`` becomes ``darwin`` and every Linux-only name macOS lacks is deleted,
and only then are review-run's modules imported. Anything that touches such a name at import, or
while a read-only command runs, fails here the way it would on a Mac.
"""

from __future__ import annotations

import fcntl
import importlib
import os
import pkgutil
import select
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import time  # (loaded before the platform changes)

import sqlite3  # noqa: F401  # isort: skip

LINUX_ONLY = {
    os: [
        "O_PATH", "O_TMPFILE", "O_NOATIME", "O_DIRECT", "pidfd_open", "P_PIDFD", "memfd_create",
        "posix_fadvise", "posix_fallocate", "sched_getaffinity", "sched_setaffinity",
        "sched_getscheduler", "sched_setscheduler", "waitid", "eventfd",
        "copy_file_range", "splice", "pipe2", "getresuid", "getresgid", "setresuid", "setresgid",
        "getxattr", "setxattr", "listxattr", "removexattr",
    ],
    signal: ["pidfd_send_signal", "SIGPWR", "SIGSTKFLT", "SIGRTMIN", "SIGRTMAX", "SIGPOLL"],
    select: ["epoll", "EPOLLIN", "EPOLLOUT"],
    socket: ["SO_PEERCRED", "AF_NETLINK", "AF_PACKET"],
    time: ["CLOCK_BOOTTIME"],
}  # fmt: skip


def look_like_macos() -> None:
    selectors.DefaultSelector  # noqa: B018  (the class is chosen when first used, keep the host's)
    for module, names in LINUX_ONLY.items():
        for name in names:
            if hasattr(module, name):
                delattr(module, name)
    for name in [n for n in dir(fcntl) if n.startswith("F_OFD")]:
        delattr(fcntl, name)
    sys.platform = "darwin"


def import_everything() -> list[str]:
    import review_run

    names = [
        m.name
        for m in pkgutil.walk_packages(review_run.__path__, "review_run.")
        if m.name != "review_run.__main__"  # runs the CLI at import
    ]
    for name in names:
        importlib.import_module(name)
    return names


def main(argv: list[str]) -> int:
    assert subprocess and tempfile  # imported before the platform changed
    look_like_macos()
    assert not hasattr(os, "O_PATH") and sys.platform == "darwin"
    if argv[0] == "import":
        print(len(import_everything()))
        return 0
    import_everything()
    from review_run.cli import main as cli_main

    return cli_main(argv[1:])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

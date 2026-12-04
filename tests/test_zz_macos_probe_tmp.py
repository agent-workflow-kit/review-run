"""TEMPORARY diagnostics for the hosted macOS run (removed before the PR)."""

from __future__ import annotations

import errno
import os
import stat
import sys

import pytest


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_probe_mode_000_directory_calls(tmp_path) -> None:  # type: ignore[no-untyped-def]
    out: list[str] = []
    parent = tmp_path / "p"
    (parent / "d" / "inputs").mkdir(parents=True, mode=0o700)
    (parent / "d" / "inputs" / "f").write_text("x")
    (parent / "d").chmod(0)
    pfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    base = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    out.append(f"python os.O_EVTONLY={getattr(os, 'O_EVTONLY', None)}")

    def step(label, fn):  # type: ignore[no-untyped-def]
        try:
            r = fn()
            out.append(f"{label}: ok {r}")
            return r
        except OSError as exc:
            out.append(
                f"{label}: errno {exc.errno} {errno.errorcode.get(exc.errno)} {exc.strerror}"
            )
            return None

    step("open O_RDONLY", lambda: os.close(os.open("d", os.O_RDONLY | base, dir_fd=pfd)))
    fd = step("open 0x8000 EVTONLY", lambda: os.open("d", 0x8000 | base, dir_fd=pfd))
    if fd is not None:
        step("fstat", lambda: oct(stat.S_IMODE(os.fstat(fd).st_mode)))
        step("fchmod 0o700", lambda: os.fchmod(fd, 0o700))
        step("mode after", lambda: oct(stat.S_IMODE(os.stat("d", dir_fd=pfd).st_mode)))
        os.close(fd)
    step("chmod dir_fd nofollow", lambda: os.chmod("d", 0o700, dir_fd=pfd, follow_symlinks=False))
    step("mode after2", lambda: oct(stat.S_IMODE(os.stat("d", dir_fd=pfd).st_mode)))
    os.close(pfd)
    pytest.fail("PROBE " + " | ".join(out), pytrace=False)

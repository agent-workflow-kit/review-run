"""Temporary diagnostics for issue #156 on the hosted macOS runner (removed before the PR)."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from review_run import codeexec, supervisor_darwin as sd


def test_diag_free_space_reading_while_idle(tmp_path: Path) -> None:
    base = codeexec._free(str(tmp_path))  # pyright: ignore[reportPrivateUsage]
    assert base is not None
    worst = (0, 0)
    for i in range(30):
        (tmp_path / f"f{i}").write_bytes(b"x" * 100_000)
        time.sleep(0.1)
        cur = codeexec._free(str(tmp_path))  # pyright: ignore[reportPrivateUsage]
        assert cur is not None
        worst = (max(worst[0], base[0] - cur[0]), max(worst[1], base[1] - cur[1]))
    pytest.skip(f"DIAG max drop in free bytes {worst[0]}, in free inodes {worst[1]}, base {base}")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS diagnostic")
@pytest.mark.real_process_table
def test_diag_environment_scan_finds_the_marker(tmp_path: Path) -> None:
    script = tmp_path / "s.py"
    script.write_text("import time; time.sleep(8)\n")
    env = dict(os.environ)
    env[sd.MARKER] = "diagtoken1"
    proc = subprocess.Popen([sys.executable, str(script)], env=env)
    try:
        time.sleep(0.5)
        found = sd.scan("diagtoken1")
        table = sd.snapshot()
        sample = None if table is None else table.get(proc.pid)
        pytest.skip(f"DIAG scan found {found} (child {proc.pid}); table entry {sample}")
    finally:
        proc.kill()
        proc.wait()

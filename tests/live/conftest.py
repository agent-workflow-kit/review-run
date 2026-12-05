"""The real-bubblewrap suite (issue #36).

Every test under tests/live carries ``live`` (so the default ``-m 'not live'`` leaves them out);
only the bubblewrap files (``BWRAP_FILES``) also carry ``live_bwrap``. The bubblewrap tests run
the product against the machine's real ``bwrap``. They skip, naming the reason, where
``bwrap`` is missing or unusable (no user namespaces, an AppArmor policy block, no
``prlimit``). Run with ``make live-bwrap`` (docs/live-tests.md).

The unit-test guards of ``tests/conftest.py`` that stand between a test and a real program
(``proc_tracker`` refuses any real binary, ``no_real_bwrap`` hides the machine's ``bwrap``) are
replaced here: this suite exists to run the real one. The private HOME and the state-root guard
stay. Only children that a test itself records (``Lab``-driven runs are ended by the product, a
helper process by its test) are ever signaled, by exact PID.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_run import sandbox
from tests.live.harness import Lab

HERE = Path(__file__).resolve().parent


# The files that need the real bubblewrap (they use the ``lab`` fixture). Every other file under
# tests/live is billed or mutating and carries ``live`` only, so ``make live-bwrap`` never runs it.
BWRAP_FILES = frozenset(
    {"test_attacks.py", "test_profile.py", "test_output.py", "test_seccomp.py", "test_install.py"}
)
#: The macOS Seatbelt suite (issue #48): ``live_seatbelt``, run on macOS only (it skips elsewhere).
SEATBELT_FILES = frozenset({"test_seatbelt.py"})


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if Path(str(item.fspath)).resolve().is_relative_to(HERE):
            item.add_marker(pytest.mark.live)
            if Path(str(item.fspath)).name in BWRAP_FILES:
                item.add_marker(pytest.mark.live_bwrap)
            if Path(str(item.fspath)).name in SEATBELT_FILES:
                item.add_marker(pytest.mark.live_seatbelt)


def pytest_terminal_summary(terminalreporter: Any) -> None:
    from tests.live.rt_harness import COSTS

    if COSTS:
        terminalreporter.write_sep("-", "live model spend (USD, from the session result files)")
        for label, cost in sorted(COSTS.items()):
            terminalreporter.write_line(f"{label}: {cost:.4f}")
        terminalreporter.write_line(f"total: {sum(COSTS.values()):.4f}")


@pytest.fixture(autouse=True)
def proc_tracker() -> Iterator[None]:  # replaces tests/proc_guard.py's
    yield


@pytest.fixture(autouse=True)
def no_real_bwrap() -> None:  # replaces tests/conftest.py's: the real bwrap is the subject
    return None


@pytest.fixture(autouse=True)
def linux_sandbox_platform() -> None:  # replaces the unit suite's: the real platform
    """The unit suite's seam that says Linux on every host must not reach a live test: the macOS
    Seatbelt probe would never see ``darwin`` and every Seatbelt test would skip."""
    return None


def unusable_reason() -> str | None:
    """Why the real profile cannot run here (None when it can)."""
    if not os.environ.get("PATH"):
        return "PATH is empty"
    if shutil.which("bwrap") is None:
        return (
            "bwrap is not on PATH (install bubblewrap >= 0.10.0 and put it on PATH, e.g. "
            "make live-bwrap LIVE_ENV=<file that sets PATH>; see docs/live-tests.md)"
        )
    if shutil.which("prlimit") is None and not os.path.exists("/usr/bin/prlimit"):
        return "util-linux prlimit is missing"
    found = sandbox.probe()
    if found.state != "ok":
        version = subprocess.run(  # noqa: S603
            [found.path or "bwrap", "--version"], capture_output=True, text=True, check=False
        ).stdout.strip()
        return (
            f"the sandbox probe says {found.state} ({version or 'no version'}): user namespaces "
            "are disabled or blocked (AppArmor?), or bubblewrap is older than 0.10.0"
        )
    return None


_REASON: list[str | None] = []


@pytest.fixture
def bwrap_ok() -> None:
    if not _REASON:
        _REASON.append(unusable_reason())
    if _REASON[0] is not None:
        pytest.skip(_REASON[0])


@pytest.fixture
def lab(bwrap_ok: None, tmp_path: Path) -> Lab:
    return Lab.make(tmp_path)

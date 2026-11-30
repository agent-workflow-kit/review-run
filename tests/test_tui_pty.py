"""``review-run tui`` in a real pseudo-terminal (interface.md, TUI; design D-43).

The child is started with ``Popen`` on a pty slave (``pty.fork`` is refused under test), with
``TERM=xterm``, a UTF-8 locale and the test's private HOME and XDG directories. Its output is
captured by the minimal terminal emulator in ``term_capture``. Processes are the guard's
children (killed by exact PID at teardown). Skipped, with the reason, only where a pty, curses
or the xterm terminfo entry is missing.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import select
import signal
import sqlite3
import struct
import subprocess
import sys
import termios
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from review_run.store import NewRun, Store, default_state_root
from review_run.store_schema import MIGRATIONS
from tests.term_capture import Screen
from tests.test_list_read_only import populate, snapshot

SRC = str(Path(__file__).resolve().parents[1] / "src")


def _unavailable() -> str | None:
    try:
        import curses
    except ImportError:
        return "the curses module is not available"
    try:
        master, slave = os.openpty()
    except OSError:
        return "no pseudo-terminal can be opened"
    try:
        curses.setupterm("xterm", slave)
    except curses.error:
        return "no terminfo entry for xterm"
    finally:
        os.close(master)
        os.close(slave)
    return None


_REASON = _unavailable()
pytestmark = pytest.mark.skipif(_REASON is not None, reason=_REASON or "")

HEAD = "a" * 40


class Session:
    def __init__(self, argv: list[str], rows: int = 24, cols: int = 80, **env: str) -> None:
        self.master, slave = os.openpty()
        self.rows, self.cols = rows, cols
        self.set_size(rows, cols, fd=slave)
        child_env = {
            k: v for k, v in os.environ.items() if k not in ("LINES", "COLUMNS", "NO_COLOR")
        }
        child_env.update(
            TERM="xterm", LC_ALL="C.UTF-8", LANG="C.UTF-8", PYTHONPATH=SRC, PYTHONUNBUFFERED="1"
        )
        child_env.update(env)
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "review_run", *argv],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=child_env,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            os.close(slave)
        self.screen = Screen(rows, cols)

    def set_size(self, rows: int, cols: int, fd: int | None = None) -> None:
        fcntl.ioctl(
            self.master if fd is None else fd,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", rows, cols, 0, 0),
        )
        self.rows, self.cols = rows, cols

    def pump(self, timeout: float) -> bool:
        """Read what is available; ``False`` at end of file."""
        ready, _, _ = select.select([self.master], [], [], timeout)
        if not ready:
            return True
        try:
            data = os.read(self.master, 65536)
        except OSError:
            return False
        if not data:
            return False
        self.screen.feed(data)
        return True

    def wait_for(self, text: str, timeout: float = 15.0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if text in self.screen.text():
                return self.screen.text()
            if not self.pump(0.1) and self.proc.poll() is not None:
                break
        raise AssertionError(f"{text!r} never appeared; screen:\n{self.screen.text()}")

    def wait_until(self, check: Callable[[Screen], bool], timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check(self.screen):
                return
            if not self.pump(0.1) and self.proc.poll() is not None:
                break
        raise AssertionError(f"the screen never matched; screen:\n{self.screen.text()}")

    def send(self, data: bytes) -> None:
        os.write(self.master, data)

    def finish(self, timeout: float = 15.0) -> int:
        """Drain the output until the child exits; its exit code."""
        deadline = time.monotonic() + timeout
        while self.proc.poll() is None and time.monotonic() < deadline:
            self.pump(0.1)
        code = self.proc.poll()
        assert code is not None, f"the child did not exit; screen:\n{self.screen.text()}"
        for _ in range(20):  # what is left in the pty
            if not self.pump(0.02):
                break
        return code

    def close(self) -> None:
        with contextlib.suppress(OSError):
            os.close(self.master)


@pytest.fixture
def session() -> Iterator[type[Session]]:
    opened: list[Session] = []

    class Tracked(Session):
        def __init__(self, *a: object, **kw: object) -> None:
            super().__init__(*a, **kw)  # type: ignore[arg-type]
            opened.append(self)

    try:
        yield Tracked
    finally:
        for s in opened:
            if s.proc.poll() is None:  # a failed wait must not leave the child spinning
                s.proc.kill()  # the exact Popen pid
                with contextlib.suppress(subprocess.TimeoutExpired):
                    s.proc.wait(timeout=10)
            s.close()


@pytest.fixture
def root() -> Path:
    return default_state_root()


def add_run(root: Path, n: int, label: str | None = None) -> str:
    with Store.open(root) as s:
        run_id = s.reserve_id()
        s.create_run(
            NewRun(
                run_id,
                f"host/o/r#{n}",
                "host/o/r",
                HEAD,
                "headless",
                "s",
                labels=() if label is None else (label,),
            )
        )
    return run_id


def test_start_navigate_open_back_and_quit(root: Path, session: type[Session]) -> None:
    populate(root)
    before = snapshot(root)
    s = session(["tui", "--refresh", "0"])
    s.wait_for("review-run  page 1  3 runs")
    text = s.wait_for("q quit")  # the footer is drawn last
    assert "ID" in text and "STATE" in text and "running" in text
    assert text.count("rr-") == 3
    assert s.screen.lines()[2].startswith("> rr-")
    s.send(b"j")
    s.wait_until(lambda sc: sc.lines()[3].startswith("> rr-"))  # the marker moved down
    assert s.screen.lines()[2].startswith("  rr-")
    s.send(b"\r")
    s.wait_for("run detail")
    text = s.wait_for("esc back")  # the footer is drawn last
    assert "state:        running" in text and "repo:         host/o/r" in text
    s.send(b"\x1b")  # Esc: back to the list
    s.wait_until(lambda sc: "run detail" not in sc.text() and "n/p page" in sc.text())
    s.send(b"q")
    assert s.finish() == 0
    assert b"\x1b[?1049l" in s.screen.raw  # the alternate screen was left again
    assert snapshot(root) == before
    assert not list(root.glob("state.db-*"))


def test_paging(root: Path, session: type[Session]) -> None:
    populate(root)
    s = session(["tui", "--refresh", "0", "--page-size", "2"])
    s.wait_for("page 1  2 runs+")
    s.send(b"n")
    s.wait_for("page 2  1 run")
    s.send(b"n")  # last page: nothing
    s.send(b"p")
    s.wait_for("page 1  2 runs+")
    s.send(b"q")
    assert s.finish() == 0


def test_automatic_refresh_shows_a_run_created_while_it_runs(
    root: Path, session: type[Session]
) -> None:
    add_run(root, 1)
    s = session(["tui", "--refresh", "1s"])
    s.wait_for("page 1  1 run")
    add_run(root, 2)
    s.wait_for("page 1  2 runs", timeout=20)
    s.send(b"q")
    assert s.finish() == 0


def test_manual_refresh(root: Path, session: type[Session]) -> None:
    add_run(root, 1)
    s = session(["tui", "--refresh", "0"])
    s.wait_for("page 1  1 run")
    add_run(root, 2)
    s.send(b"r")
    s.wait_for("page 1  2 runs")
    s.send(b"q")
    assert s.finish() == 0


def test_resize_redraws_with_fewer_columns(root: Path, session: type[Session]) -> None:
    populate(root)
    s = session(["tui", "--refresh", "0"], rows=24, cols=100)
    text = s.wait_for("q quit")
    assert "UPD" in text
    assert "PR" in text
    s.set_size(10, 32)
    s.proc.send_signal(signal.SIGWINCH)  # the child's exact PID, from its Popen handle
    # the redraw is not atomic (a blank screen comes first): wait for the narrow layout itself
    s.wait_until(
        lambda sc: "AGE" in sc.text() and "UPD" not in sc.text() and "n/p page" in sc.text()
    )
    s.set_size(2, 10)
    s.proc.send_signal(signal.SIGWINCH)
    s.wait_for("terminal")
    s.send(b"q")
    assert s.finish() == 0


def test_a_hostile_stored_label_never_reaches_the_terminal(
    root: Path, session: type[Session]
) -> None:
    run_id = add_run(root, 1)
    with Store.open(root) as store, store.transaction() as conn:
        conn.execute(
            "INSERT INTO labels (run_id, position, key, value) VALUES (?, 5, 'x', ?)",
            (run_id, "\x1b]0;PWNED\x07\x1b[31m‮"),
        )
    s = session(["tui", "--refresh", "0"])
    s.wait_for("page 1  1 run")
    s.send(b"\r")
    s.wait_for("run detail")
    s.send(b"q")
    assert s.finish() == 0
    raw = s.screen.raw
    assert b"\x1b]" not in raw  # no OSC sequence, in particular no title change
    assert b"\x07" not in raw
    assert "‮".encode() not in raw
    assert b"\x1b[31m" not in raw


def test_sigterm_restores_the_terminal_and_exits_143(root: Path, session: type[Session]) -> None:
    populate(root)
    s = session(["tui", "--refresh", "0"])
    s.wait_for("page 1")
    s.proc.send_signal(signal.SIGTERM)
    assert s.finish() == 143
    assert b"\x1b[?1049l" in s.screen.raw


def test_sighup_and_sigint_restore_the_terminal_and_exit_130(
    root: Path, session: type[Session]
) -> None:
    populate(root)
    for sig in (signal.SIGHUP, signal.SIGINT):
        s = session(["tui", "--refresh", "0"])
        s.wait_for("page 1")
        s.proc.send_signal(sig)
        assert s.finish() == 130
        assert b"\x1b[?1049l" in s.screen.raw


def test_alt_j_in_the_detail_is_ignored_not_back(root: Path, session: type[Session]) -> None:
    populate(root)
    s = session(["tui", "--refresh", "0"])
    s.wait_for("page 1")
    s.send(b"\r")
    s.wait_for("esc back")
    s.send(b"\x1bj")  # Alt+j arrives as ESC j
    time.sleep(0.5)
    s.pump(0.2)
    assert "run detail" in s.screen.text()
    s.send(b"\x1b")  # a lone Esc is still back
    s.wait_until(lambda sc: "run detail" not in sc.text())
    s.send(b"q")
    assert s.finish() == 0


def test_a_terminal_that_goes_away_ends_the_view_with_130(
    root: Path, session: type[Session]
) -> None:
    populate(root)
    s = session(["tui", "--refresh", "0"])
    s.wait_for("page 1")
    s.close()  # the master side goes away
    assert s.proc.wait(timeout=15) == 130


def test_a_missing_store_exits_23_without_drawing_or_creating_anything(
    root: Path, session: type[Session]
) -> None:
    s = session(["tui"])
    assert s.finish() == 23
    assert b"\x1b[?1049h" not in s.screen.raw  # the screen was never taken over
    assert "unavailable" in s.screen.text()
    assert not root.exists()


def test_an_older_store_exits_23_and_is_not_migrated(root: Path, session: type[Session]) -> None:
    populate(root, MIGRATIONS[:2])
    before = snapshot(root)
    s = session(["tui"])
    assert s.finish() == 23
    assert snapshot(root) == before
    conn = sqlite3.connect(f"file:{root / 'state.db'}?mode=ro", uri=True)
    assert conn.execute("SELECT version FROM schema_version").fetchone() == (2,)
    conn.close()


def test_a_dumb_terminal_is_a_usage_error(root: Path, session: type[Session]) -> None:
    populate(root)
    s = session(["tui"], TERM="dumb")
    assert s.finish() == 2
    assert "usage" in s.screen.text()


def test_without_a_terminal_it_refuses_with_a_usage_error(root: Path) -> None:
    populate(root)
    before = snapshot(root)
    env = {**os.environ, "PYTHONPATH": SRC}
    done = subprocess.run(
        [sys.executable, "-m", "review_run", "tui"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert done.returncode == 2
    assert b"needs a terminal" in done.stderr
    assert done.stdout == b""
    assert snapshot(root) == before

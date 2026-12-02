"""``review-run tui`` on a real terminal emulator: a private tmux server (issue #49 note on #42).

No model, no network. The state root is the test's private one, seeded through the store API.
Each test drives the view with ``send-keys`` and reads it with ``capture-pane``. Observed results:
docs/live-tests.md, "TUI in tmux".
"""

# ruff: noqa: E501

from __future__ import annotations

import os
import shlex
import signal
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from review_run import store
from review_run.store import NewRun, Store
from tests.live.tmux_driver import Tmux, tmux_path
from tests.test_list_read_only import snapshot

SRC = str(Path(__file__).resolve().parents[2] / "src")
HEAD = "a" * 40

pytestmark = pytest.mark.skipif(tmux_path() is None, reason="tmux is not on PATH")


def seed(root: Path, n: int, *, label: str | None = None, skill: str = "s") -> list[str]:
    ids: list[str] = []
    with Store.open(root) as s:
        for i in range(n):
            run_id = s.reserve_id()
            s.create_run(
                NewRun(
                    run_id,
                    f"host/o/r#{i + 1}",
                    "host/o/r",
                    HEAD,
                    "headless",
                    skill,
                    labels=() if label is None or i != 0 else (label,),
                )
            )
            ids.append(run_id)
    return ids


@pytest.fixture
def term(tmp_path: Path) -> Iterator[Tmux]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ["HOME"],
        "XDG_CONFIG_HOME": os.environ["XDG_CONFIG_HOME"],
        "XDG_STATE_HOME": os.environ["XDG_STATE_HOME"],
        "XDG_DATA_HOME": os.environ["XDG_DATA_HOME"],
        "XDG_CACHE_HOME": os.environ["XDG_CACHE_HOME"],
        "LANG": "C.UTF-8",
        "PYTHONPATH": SRC,
        "PYTHONUNBUFFERED": "1",
    }
    t = Tmux(tmp_path, env)
    try:
        yield t
    finally:
        t.close()


def tui_command(*args: str, env: str = "", codefile: Path | None = None) -> str:
    """``echo BEFORE; <env> python -m review_run tui ...; echo EXIT=$?`` (exit code on the screen)."""
    py = shlex.quote(sys.executable)
    trap = "trap : INT; "  # the wrapper shell survives Ctrl-C; the child resets the trap on exec
    rest = " ".join(shlex.quote(a) for a in args)
    pidline = f"echo $$ > {shlex.quote(str(codefile))}; " if codefile else ""
    return (
        f"echo BEFORE; {trap}{pidline}{env} {py} -m review_run tui {rest}; echo EXIT=$?; sleep 120"
    )


def run_exit(screen: str) -> str:
    return next(line for line in screen.split("\n") if line.startswith("EXIT="))


def test_draws_the_list_on_the_alternate_screen_and_restores_on_quit(
    term: Tmux, tmp_path: Path
) -> None:
    root = store.default_state_root()
    seed(root, 3)
    term.start(tui_command("--refresh", "0"))
    screen = term.wait_for("q quit")
    assert "ID" in screen and "STATE" in screen and screen.count("rr-") == 3
    assert "review-run  page 1  3 runs" in screen
    assert term.format("#{alternate_on}") == "1"
    assert "BEFORE" not in screen  # the main screen is hidden behind the alternate one
    term.send("q")
    after = term.wait_for("EXIT=0")
    assert term.format("#{alternate_on}") == "0"
    assert "BEFORE" in after and "review-run  page 1" not in after  # restored, nothing left behind


def test_keys_detail_paging_and_refresh(term: Tmux) -> None:
    root = store.default_state_root()
    ids = seed(root, 3, label="topic=live")
    term.start(tui_command("--refresh", "0", "--page-size", "2"))
    screen = term.wait_for("q quit")
    assert "2 runs" in screen
    assert term.lines()[2].startswith("> rr-")
    term.send("j")
    term.wait_until(lambda s: s.split("\n")[3].startswith("> rr-"), what="selection moved down")
    term.send("k")
    term.wait_until(lambda s: s.split("\n")[2].startswith("> rr-"), what="selection moved up")
    term.send("n")  # next page: one run
    page2 = term.wait_for("page 2")
    assert page2.count("rr-") == 1, page2  # 3 runs at 2 per page: page 2 holds one
    term.send("p")
    term.wait_for("page 1")
    term.send("n", "p")
    term.wait_for("page 1")
    term.send("p")  # p on page 1 does nothing
    time.sleep(0.3)
    assert "page 1" in term.capture()
    term.send("G")
    term.send("g")
    term.send("Enter")
    detail = term.wait_for("run detail")
    assert any(rid in detail for rid in ids), detail
    assert "state" in detail and "running" in detail
    assert (
        "sha256" not in detail and "artifact" not in detail.lower()
    )  # never content (none seeded)
    term.send("Escape")  # back to the list, not quit
    term.wait_for("enter open")
    assert term.alive()
    term.send("Right")
    term.wait_for("run detail")
    term.send("h")
    term.wait_for("enter open")
    term.send("r")
    term.wait_for("enter open")
    term.send("Escape")  # a lone Esc in the list quits
    assert run_exit(term.wait_for("EXIT=")) == "EXIT=0"


def test_alt_key_and_unknown_keys_are_ignored(term: Tmux) -> None:
    seed(store.default_state_root(), 2)
    term.start(tui_command("--refresh", "0"))
    term.wait_for("q quit")
    term.send("M-x")  # Esc followed by x: ignored as a whole
    term.send("F5", "z", "?")
    time.sleep(0.5)
    assert term.alive() and "q quit" in term.capture()
    assert "EXIT=" not in term.capture()
    term.send("q")
    assert run_exit(term.wait_for("EXIT=")) == "EXIT=0"


def test_resize_redraws_drops_columns_and_shows_too_small(term: Tmux) -> None:
    seed(store.default_state_root(), 3, label="topic=a-fairly-long-label-value")
    term.start(tui_command("--refresh", "0"), cols=100, rows=30)
    term.wait_for("topic=a-fairly-long-label-value")
    term.resize(40, 12)
    narrow = term.wait_until(
        lambda s: "topic=a-fairly-long-label-value" not in s, what="a column dropped"
    )
    assert narrow.count("rr-") == 3, narrow  # every row is still drawn
    term.resize(15, 2)
    term.wait_for("terminal too ~")  # "terminal too small" cut to 14 columns, ending with "~"
    term.resize(100, 30)
    term.wait_for("topic=a-fairly-long-label-value")
    term.send("Enter")
    term.wait_for("run detail")
    term.resize(50, 14)  # a resize while the detail is open
    term.wait_for("run detail")
    term.send("q")
    assert run_exit(term.wait_for("EXIT=")) == "EXIT=0"


def test_the_view_changes_nothing_on_disk(term: Tmux) -> None:
    root = store.default_state_root()
    seed(root, 3)
    before = snapshot(root)
    leftovers = sorted(p.name for p in root.iterdir())
    term.start(tui_command("--refresh", "1s"))
    term.wait_for("q quit")
    term.send("j", "Enter")
    term.wait_for("run detail")
    time.sleep(2.2)  # at least two automatic refreshes
    term.send("Escape")
    term.wait_for("enter open")
    term.send("n", "p", "r", "q")
    term.wait_for("EXIT=0")
    assert snapshot(root) == before
    assert sorted(p.name for p in root.iterdir()) == leftovers  # no -wal/-shm, no audit, no log


def test_ctrl_c_through_the_controlling_tty_exits_130_and_restores(term: Tmux) -> None:
    seed(store.default_state_root(), 2)
    term.start(tui_command("--refresh", "0"))
    term.wait_for("q quit")
    term.send("C-c")
    after = term.wait_for("EXIT=")
    assert run_exit(after) == "EXIT=130"
    assert term.format("#{alternate_on}") == "0"
    assert "BEFORE" in after


def test_killing_the_window_ends_the_view_without_spinning(term: Tmux, tmp_path: Path) -> None:
    seed(store.default_state_root(), 2)
    pidfile = tmp_path / "tui.pid"
    command = f"echo $$ > {shlex.quote(str(pidfile))}; exec {shlex.quote(sys.executable)} -m review_run tui --refresh 0"
    term.start(command)
    term.wait_for("q quit")
    pid = int(pidfile.read_text())
    try:
        assert b"review_run" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        pytest.fail("the pane process is not running")
    term.tmux(
        "kill-session", "-t", "s"
    )  # the terminal goes away: SIGHUP to the pane's process group
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and Path(f"/proc/{pid}").exists():
        time.sleep(0.1)
    assert not Path(f"/proc/{pid}").exists(), "tui is still running after its terminal went away"


def test_sigterm_restores_the_terminal_and_exits_143(term: Tmux, tmp_path: Path) -> None:
    seed(store.default_state_root(), 1)
    pidfile = tmp_path / "pid"
    # the shell runs python as a child so that EXIT= is printed; the pid is python's own via $!
    py = shlex.quote(sys.executable)
    command = (
        f"echo BEFORE; {py} -m review_run tui --refresh 0 & echo $! > {shlex.quote(str(pidfile))}; "
        "fg; echo EXIT=$?; sleep 120"
    )
    term.start(f"set -m; {command}")
    term.wait_for("q quit")
    pid = int(pidfile.read_text())
    assert b"review_run" in Path(f"/proc/{pid}/cmdline").read_bytes()
    os.kill(pid, signal.SIGTERM)  # the exact pid, just verified
    after = term.wait_for("EXIT=")
    assert run_exit(after) == "EXIT=143"
    assert term.format("#{alternate_on}") == "0"


def test_hostile_run_rows_are_skipped_and_never_reach_the_terminal(term: Tmux) -> None:
    # Labels, PR and repo are grammar-checked and a row whose skill is not plain text cannot be
    # read at all (list reports it as unreadable): the view must skip it and draw nothing of it.
    root = store.default_state_root()
    seed(root, 1)
    seed(root, 1, skill="evil\x1b[31m\x1b]0;title\x07\u202ebidi")
    seed(root, 1, skill="日本語🙂e\u0301x")
    term.start(tui_command("--refresh", "0"))
    screen = term.wait_for("enter open")
    assert screen.count("rr-") == 1
    assert "2 unreadable run(s) skipped" in screen
    assert "evil" not in screen and "日本語" not in screen  # nothing of a skipped row is drawn
    # capture-pane -p strips escapes: ask for them with -e to see what was really emitted
    raw = term.tmux("capture-pane", "-p", "-e", "-t", "s")
    assert "\x1b]" not in raw and "\x07" not in raw and "\x1b[31m" not in raw
    assert term.format("#{pane_title}") != "title"  # the OSC title was not interpreted
    term.send("q")
    term.wait_for("EXIT=0")


@pytest.mark.parametrize("locale", ["C", "POSIX", "C.UTF-8"])
def test_each_locale_draws_the_list_and_the_detail(term: Tmux, locale: str) -> None:
    seed(store.default_state_root(), 2, label="topic=ok")
    term.start(tui_command("--refresh", "0", env=f"LC_ALL={locale} LANG={locale}"))
    screen = term.wait_for("enter open")
    assert screen.count("rr-") == 2 and "review-run  page 1  2 runs" in screen
    term.send("Enter")
    detail = term.wait_for("run detail")
    assert all(len(line) <= 100 for line in detail.split("\n"))
    term.send("q")
    term.wait_for("EXIT=0")


def test_missing_store_refusal(term: Tmux, tmp_path: Path) -> None:
    # no store: exit 23, nothing drawn, nothing created
    term.start(tui_command("--refresh", "0"))
    after = term.wait_for("EXIT=")
    assert run_exit(after) == "EXIT=23"
    assert "unavailable" in after
    assert not (store.default_state_root() / "state.db").exists()

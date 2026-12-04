"""``review-run tui``: the state machine over a fake window and the curses driver over a fake
curses module (interface.md, TUI; design D-43). The live terminal is covered by
``test_tui_pty.py``."""

from __future__ import annotations

import curses
import datetime as dt
import os
import signal
from typing import Any

import pytest

from review_run import tui
from review_run.errors import ReviewRunError
from tests.test_tui_model import HOSTILE, run

NOW = dt.datetime(2026, 11, 30, 12, 0, 0, tzinfo=dt.UTC)


def rid(i: int) -> str:
    return f"rr-{'abcdefgh'[i % 8] * 8}"


class FakeLoader:
    def __init__(self, total: int = 7, page_size: int = 3) -> None:
        self.total, self.page_size = total, page_size
        self.calls: list[Any] = []
        self.fail: ReviewRunError | Exception | None = None
        self.gone: set[str] = set()
        self.front = 0  # runs inserted in front of the list (ids continue downward)
        self.fail_run: ReviewRunError | Exception | None = None
        self.fail_page_at: str | None = None

    def page(self, cursor: str | None) -> tui.Page:
        self.calls.append(("page", cursor))
        if self.fail or (self.fail_page_at is not None and cursor == self.fail_page_at):
            raise self.fail or ReviewRunError("unavailable", "x", reason="store_absent")
        start = 0 if cursor is None else int(cursor)
        stop = min(start + self.page_size, self.total)
        ids = [rid(i) for i in range(start, stop)]
        if self.front and cursor is None:
            ids = [f"rr-new{k:05d}" for k in range(self.front)] + ids[: self.page_size - self.front]
        runs = [run(run_id=i, pr=f"h/o/r#{n}") for n, i in enumerate(ids)]
        return tui.Page(runs, str(stop) if stop < self.total else None)

    def run(self, run_id: str) -> dict[str, Any] | None:
        self.calls.append(("run", run_id))
        if self.fail_run:
            raise self.fail_run
        if self.fail:
            raise self.fail
        return None if run_id in self.gone else run(run_id=run_id, state="done")


class FakeWin:
    def __init__(self, rows: int = 12, cols: int = 80) -> None:
        self.rows, self.cols = rows, cols
        self.cells: dict[int, tuple[str, int]] = {}
        self.refreshes = 0

    def getmaxyx(self) -> tuple[int, int]:
        return self.rows, self.cols

    def erase(self) -> None:
        self.cells = {}

    def addstr(self, y: int, x: int, text: str, attr: int = 0) -> None:
        assert x + len(text) <= self.cols - 1 or "　" <= text[:1], "wrote the last column"
        self.cells[y] = (text, attr)

    def refresh(self) -> None:
        self.refreshes += 1

    def text(self) -> list[str]:
        return [self.cells.get(y, ("", 0))[0] for y in range(self.rows)]


def make(total: int = 7, page_size: int = 3) -> tuple[tui.Tui, FakeLoader, FakeWin]:
    loader = FakeLoader(total, page_size)
    t = tui.Tui(loader, filters_text="state=done", clock=lambda: NOW, reverse=7, bold=1)
    t.load()
    return t, loader, FakeWin()


def keys(t: tui.Tui, *tokens: str) -> bool:
    alive = True
    for k in tokens:
        alive = t.handle(k)
    return alive


# ---- list ---------------------------------------------------------------------------------


def test_first_render_shows_header_rows_footer_and_marks_the_selection() -> None:
    t, _, win = make()
    t.render(win)
    text = win.text()
    assert text[0] == "review-run  page 1  3 runs+  state=done"
    assert text[1].lstrip().startswith("ID")
    assert text[2].startswith("> rr-aaaaaaaa")
    assert win.cells[2][1] == 7  # reverse video on the selection
    assert win.cells[3][1] == 0
    assert text[11] == tui.model.FOOTER_LIST


def test_selection_moves_and_is_clamped() -> None:
    t, _, _ = make()
    keys(t, tui.UP)
    assert t.selected == 0
    keys(t, tui.DOWN, tui.DOWN, tui.DOWN, tui.DOWN)
    assert t.selected == 2
    keys(t, tui.TOP)
    assert t.selected == 0
    keys(t, tui.BOTTOM)
    assert t.selected == 2


def test_the_view_scrolls_to_keep_the_selection_visible() -> None:
    t, _, _ = make(total=20, page_size=20)
    win = FakeWin(rows=6)  # body of 3 rows
    keys(t, *[tui.DOWN] * 10)
    t.render(win)
    assert any(line.startswith("> rr-") for line in win.text())
    assert t.top == 8


def test_paging_uses_the_cursor_and_remembers_each_page() -> None:
    t, loader, win = make()
    keys(t, tui.NEXT)
    assert loader.calls[-1] == ("page", "3")
    t.render(win)
    assert win.text()[0].startswith("review-run  page 2  3 runs+")
    keys(t, tui.NEXT)
    assert loader.calls[-1] == ("page", "6")
    t.render(win)
    assert win.text()[0].startswith("review-run  page 3  1 run ") or "1 run" in win.text()[0]
    n = len(loader.calls)
    keys(t, tui.NEXT)  # last page: nothing
    assert len(loader.calls) == n
    keys(t, tui.PREV)
    assert loader.calls[-1] == ("page", "3")
    keys(t, tui.PREV)
    assert loader.calls[-1] == ("page", None)
    n = len(loader.calls)
    keys(t, tui.PREV)  # first page: nothing
    assert len(loader.calls) == n


def test_a_failed_page_turn_stays_on_the_page_and_reports_a_closed_code() -> None:
    t, loader, win = make()
    loader.fail = ReviewRunError("unavailable", "x", reason="store_absent")
    keys(t, tui.NEXT)
    assert t.cursors == [None]
    t.render(win)
    assert "refresh failed (unavailable)" in win.text()[11]
    assert win.text()[2].startswith("> rr-aaaaaaaa")  # the last good page stays
    loader.fail = None
    keys(t, tui.REFRESH)
    t.render(win)
    assert "refresh failed" not in win.text()[11]


def test_an_unexpected_read_failure_never_ends_the_view_and_shows_no_text() -> None:
    t, loader, win = make()
    loader.fail = RuntimeError("secret \x1b[31m detail")
    assert keys(t, tui.REFRESH)
    t.render(win)
    footer = win.text()[11]
    assert "refresh failed (internal)" in footer
    assert "secret" not in "".join(win.text())


def test_refresh_keeps_the_selection_on_the_same_run() -> None:
    t, loader, _ = make(total=3, page_size=3)
    keys(t, tui.DOWN)
    assert t.page.runs[t.selected]["run_id"] == rid(1)
    loader.total = 4
    loader.front = 1  # a new run sorts in front: the selection follows the id, not the index
    keys(t, tui.REFRESH)
    assert t.page.runs[t.selected]["run_id"] == rid(1)
    assert t.selected == 2


def test_a_failed_detail_read_still_reanchors_the_selection_on_the_new_page() -> None:
    t, loader, win = make(total=3, page_size=3)
    keys(t, tui.DOWN, tui.OPEN)
    assert t.detail_id == rid(1)
    keys(t, tui.BACK)
    keys(t, tui.OPEN)
    loader.front = 1
    loader.fail_run = ReviewRunError("unavailable", "x", reason="store_absent")
    keys(t, tui.REFRESH)
    assert t.error == "unavailable"
    assert t.page.runs[0]["run_id"] == "rr-new00000"
    assert t.page.runs[t.selected]["run_id"] == rid(1)


def test_a_failed_refresh_of_page_two_keeps_the_last_good_page() -> None:
    t, loader, win = make()
    keys(t, tui.NEXT)
    good = [r["run_id"] for r in t.page.runs]
    loader.fail_page_at = t.cursors[-1]
    keys(t, tui.REFRESH)
    assert t.error == "unavailable"
    assert [r["run_id"] for r in t.page.runs] == good
    assert len(t.cursors) == 2
    t.render(win)
    assert "refresh failed (unavailable)" in win.text()[11]


def test_a_relative_since_is_re_evaluated_on_every_read() -> None:
    from review_run.store import NewRun, Store, default_state_root

    root = default_state_root()
    with Store.open(root) as s:
        run_id = s.reserve_id()
        s.create_run(NewRun(run_id, "h/o/r#1", "h/o/r", "a" * 40, "headless", "s"))
        created = s.get_run(run_id).created_at  # type: ignore[union-attr]
    base = dt.datetime.fromisoformat(created.replace("Z", "+00:00"))
    now = [base + dt.timedelta(minutes=30)]
    f = tui.Filters(since=dt.timedelta(hours=1))
    loader = tui.StoreLoader(root, f, 10, clock=lambda: now[0])
    assert len(loader.page(None).runs) == 1
    now[0] = base + dt.timedelta(hours=3)
    assert loader.page(None).runs == []


def test_corrupt_rows_are_counted_and_noted_in_the_footer() -> None:
    from review_run.store import NewRun, Store, default_state_root

    root = default_state_root()
    with Store.open(root) as s:
        good = s.reserve_id()
        s.create_run(NewRun(good, "h/o/r#1", "h/o/r", "a" * 40, "headless", "s"))
        bad = s.reserve_id()
        s.create_run(NewRun(bad, "h/o/r#2", "h/o/r", "a" * 40, "headless", "s"))
        s._conn.execute("PRAGMA ignore_check_constraints = ON")
        s._conn.execute("UPDATE runs SET created_at = ? WHERE run_id = ?", ("not a time", bad))
        s._conn.execute("PRAGMA ignore_check_constraints = OFF")
    page = tui.StoreLoader(root, tui.Filters(), 10).page(None)
    assert [r["run_id"] for r in page.runs] == [good]
    assert page.skipped == 1
    t = tui.Tui(tui.StoreLoader(root, tui.Filters(), 10), clock=lambda: NOW)
    t.load()
    win = FakeWin()
    t.render(win)
    assert "1 unreadable run(s) skipped" in win.text()[11]
    clean = tui.Tui(FakeLoader(), clock=lambda: NOW)
    clean.load()
    clean.render(win)
    assert "unreadable" not in win.text()[11]


def test_refresh_clamps_when_the_page_shrinks() -> None:
    t, loader, _ = make()
    keys(t, tui.BOTTOM)
    loader.total = 1
    keys(t, tui.REFRESH)
    assert t.selected == 0


def test_an_empty_store_shows_no_runs_and_keys_do_nothing_harmful() -> None:
    t, _, win = make(total=0)
    t.render(win)
    assert win.text()[1] == "no runs"
    assert keys(t, tui.DOWN, tui.OPEN, tui.NEXT, tui.PREV, tui.TOP, tui.BOTTOM)
    assert t.detail_id is None


def test_quit_keys() -> None:
    t, _, _ = make()
    assert keys(t, tui.QUIT) is False
    t, _, _ = make()
    assert keys(t, tui.BACK) is False  # esc in the list quits
    t, _, _ = make()
    keys(t, tui.OPEN)
    assert keys(t, tui.BACK) is True  # esc in the detail goes back
    assert t.detail_id is None
    keys(t, tui.OPEN)
    assert keys(t, tui.QUIT) is False


def test_the_window_too_small_message() -> None:
    t, _, _ = make()
    win = FakeWin(rows=2, cols=80)
    t.render(win)
    assert win.text()[0] == "terminal too small"
    win = FakeWin(rows=10, cols=12)
    t.render(win)
    assert win.text()[0] == "terminal too sm~" or win.text()[0].startswith("terminal")


@pytest.mark.parametrize("size", [(3, 20), (4, 21), (5, 30), (24, 80), (60, 300), (10, 1)])
def test_render_never_writes_the_last_column_or_outside(size: tuple[int, int]) -> None:
    t, _, _ = make()
    win = FakeWin(*size)
    t.render(win)
    for y, (text, _) in win.cells.items():
        assert 0 <= y < win.rows
        assert tui.model.text_width(text) <= max(win.cols - 1, 0)


# ---- detail -------------------------------------------------------------------------------


def test_enter_opens_the_detail_which_reads_the_run() -> None:
    t, loader, win = make()
    keys(t, tui.DOWN, tui.OPEN)
    assert t.detail_id == rid(1)
    assert loader.calls[-1] == ("run", rid(1))
    t.render(win)
    text = win.text()
    assert text[0] == "review-run  run detail"
    assert text[1].startswith("run:")
    assert rid(1) in text[1]
    assert text[11] == tui.model.FOOTER_DETAIL


def test_detail_scrolls_and_clamps() -> None:
    t, _, _ = make()
    win = FakeWin(rows=8)
    keys(t, tui.OPEN)
    t.render(win)
    keys(t, tui.DOWN, tui.DOWN)
    t.render(win)
    assert t.scroll == 2
    assert win.text()[1].startswith("repo:")  # "run:" and "pr:" scrolled off
    keys(t, tui.BOTTOM)
    t.render(win)
    last = t.scroll
    keys(t, tui.DOWN)
    t.render(win)
    assert t.scroll == last
    keys(t, tui.TOP)
    assert t.scroll == 0
    keys(t, tui.UP)
    assert t.scroll == 0
    keys(t, tui.NEXT)
    assert t.scroll > 0
    keys(t, tui.PREV)
    assert t.scroll == 0


def test_detail_of_a_pruned_run() -> None:
    t, loader, win = make()
    keys(t, tui.OPEN)
    loader.gone.add(rid(0))
    keys(t, tui.REFRESH)
    t.render(win)
    assert win.text()[1] == "run no longer exists"
    keys(t, tui.BACK)
    assert t.detail_id is None


def test_detail_refresh_failure_keeps_the_last_data() -> None:
    t, loader, win = make()
    keys(t, tui.OPEN)
    loader.fail = ReviewRunError("failed", "x")
    keys(t, tui.REFRESH)
    t.render(win)
    assert "refresh failed (failed)" in win.text()[11]
    assert win.text()[1].startswith("run:")


def test_hostile_run_text_never_reaches_the_window_as_control_characters() -> None:
    import unicodedata

    t, loader, win = make(total=0)
    runs = [
        run(run_id=rid(i), pr=h, labels=[h], warnings=[h], skill=h, repo=h)
        for i, h in enumerate(HOSTILE)
    ]
    loader.page = lambda cursor: tui.Page(runs, None)  # type: ignore[method-assign]
    loader.run = lambda run_id: runs[int(run_id[3] == "b")]  # type: ignore[method-assign]
    t.load()
    t.render(win)
    keys(t, tui.OPEN)
    t.render(win)
    for text, _ in win.cells.values():
        assert not any(unicodedata.category(c)[0] == "C" for c in text)


# ---- the driver over a fake curses module -------------------------------------------------


class FakeCurses:
    error = curses.error
    A_REVERSE, A_BOLD = 1 << 18, 1 << 21
    KEY_DOWN, KEY_UP, KEY_RIGHT, KEY_LEFT = (
        curses.KEY_DOWN,
        curses.KEY_UP,
        curses.KEY_RIGHT,
        curses.KEY_LEFT,
    )
    KEY_NPAGE, KEY_PPAGE, KEY_RESIZE = curses.KEY_NPAGE, curses.KEY_PPAGE, curses.KEY_RESIZE
    KEY_ENTER, KEY_HOME, KEY_END = curses.KEY_ENTER, curses.KEY_HOME, curses.KEY_END

    def __init__(self, script: list[Any], init_error: bool = False) -> None:
        self.script = script
        self.init_error = init_error
        self.log: list[str] = []
        self.win = _ScriptWin(self)

    def initscr(self) -> _ScriptWin:
        self.log.append("initscr")
        if self.init_error:
            raise curses.error("no terminal")
        return self.win

    def noecho(self) -> None:
        self.log.append("noecho")

    def cbreak(self) -> None:
        self.log.append("cbreak")

    def curs_set(self, n: int) -> None:
        self.log.append(f"curs_set {n}")

    def endwin(self) -> None:
        self.log.append("endwin")


class _ScriptWin(FakeWin):
    def __init__(self, owner: FakeCurses) -> None:
        super().__init__()
        self.owner = owner
        self.timeouts: list[int] = []

    def keypad(self, flag: bool) -> None:
        pass

    def timeout(self, ms: int) -> None:
        self.timeouts.append(ms)

    def getch(self) -> int:
        item: Any = self.owner.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        result: Any = item() if callable(item) else item
        return int(result)


def drive(
    script: list[Any], refresh_s: float = 0, *, monotonic: Any = None, **kw: Any
) -> tuple[int, FakeCurses, tui.Tui]:
    fake = FakeCurses(script, **kw)
    t, _, _ = make()
    extra = {} if monotonic is None else {"monotonic": monotonic}
    code = tui.run_curses(t, refresh_s, curses_mod=fake, **extra)
    return code, fake, t


def test_driver_quits_with_q_and_restores_the_terminal() -> None:
    code, fake, t = drive([ord("j"), ord("\n"), ord("q")])
    assert code == 0
    assert fake.log[-1] == "endwin"
    assert t.detail_id == rid(1)  # j then enter opened the second run
    assert fake.win.timeouts == [tui.RESIZE_POLL_MS] * 3  # never an unbounded wait


def _clocked(*steps: tuple[float, int]) -> tuple[list[Any], Any]:
    """A script whose reads advance a fake clock: (seconds the read took, the code it returns)."""
    now = [0.0]

    def after(seconds: float, code: int) -> Any:
        def step() -> int:
            now[0] += seconds
            return code

        return step

    return [after(sec, code) for sec, code in steps], lambda: now[0]


def test_driver_refresh_interval_and_timeout_refreshes() -> None:
    first = [(0.5, -1)] * 4 + [(0.25, -1), (0.25, -1)]  # refreshes at 2.5s
    second = [(0.5, -1)] * 5  # and again at 5s
    script, clock = _clocked(*first, *second)
    code, fake, t = drive([*script, ord("q")], refresh_s=2.5, monotonic=clock)
    assert code == 0
    # ticks of at most RESIZE_POLL_MS, one shortened to end exactly at the interval
    assert fake.win.timeouts == [500] * 5 + [250] + [500] * 6
    pages = [c for c in t.loader.calls if c[0] == "page"]  # type: ignore[attr-defined]
    assert len(pages) == 1 + 2


def test_a_terminal_that_went_away_ends_the_loop_with_130_instead_of_spinning() -> None:
    code, fake, _ = drive([-1] * 50, refresh_s=5.0, monotonic=lambda: 0.0)
    assert code == 130
    assert fake.log[-1] == "endwin"
    assert len(fake.script) > 40  # a few reads, not a spin


def test_a_terminal_that_went_away_with_refresh_off_ends_with_130() -> None:
    code, _, _ = drive([-1] * 50, refresh_s=0)
    assert code == 130


def test_a_real_timeout_after_the_interval_refreshes_and_keeps_going() -> None:
    ticks = iter(range(0, 1000, 10))
    script = [-1, -1, -1, -1, -1, -1, ord("q")]
    code, _, t = drive(script, refresh_s=5.0, monotonic=lambda: next(ticks))
    assert code == 0
    assert len([c for c in t.loader.calls if c[0] == "page"]) == 1 + 6  # type: ignore[attr-defined]


def test_the_wait_for_a_key_is_bounded_so_a_missed_resize_is_still_seen() -> None:
    # ncurses only notices a SIGWINCH that lands outside its read() when getch() next returns:
    # an unbounded wait would keep the old layout on screen until a key is pressed.
    ticks = iter(range(10_000))  # a second per call: every -1 is a real timeout, not end of input
    script = [-1, -1, curses.KEY_RESIZE, ord("q")]
    code, fake, t = drive(script, refresh_s=0, monotonic=lambda: next(ticks))
    assert code == 0
    assert fake.win.timeouts
    assert all(0 <= ms <= tui.RESIZE_POLL_MS for ms in fake.win.timeouts)
    assert fake.win.refreshes == 2  # the first draw and the resize; a plain tick draws nothing
    assert len([c for c in t.loader.calls if c[0] == "page"]) == 1  # type: ignore[attr-defined]


@pytest.mark.parametrize(("second_read_s", "pages"), [(4.9, 1), (5.0, 2)])
def test_a_key_restarts_the_refresh_interval(second_read_s: float, pages: int) -> None:
    # j at 4s restarts the interval: 4.9s later (8.9s) nothing is due yet; at 5.0s later it is
    script, clock = _clocked((4, ord("j")), (second_read_s, -1))
    _, _, t = drive([*script, ord("q")], refresh_s=5.0, monotonic=clock)
    assert len([c for c in t.loader.calls if c[0] == "page"]) == pages  # type: ignore[attr-defined]


def test_the_wait_never_rounds_down_to_zero_before_the_deadline() -> None:
    # 0.5 ms remain at 0.9995s: the wait must be 1 ms, not a 0 ms spin
    script, clock = _clocked((0.9995, -1), (0.001, -1))
    _, fake, t = drive([*script, ord("q")], refresh_s=1.0, monotonic=clock)
    assert fake.win.timeouts == [500, 1, 500]
    assert len([c for c in t.loader.calls if c[0] == "page"]) == 2  # type: ignore[attr-defined]


def _detail_script(*burst: Any) -> list[Any]:
    return [ord("\n"), *burst, ord("q")]


def test_a_lone_escape_is_back() -> None:
    _, _, t = drive(_detail_script(27, -1))
    assert t.detail_id is None


def test_alt_j_is_ignored_not_back() -> None:
    _, _, t = drive(_detail_script(27, ord("j"), -1))
    assert t.detail_id is not None


def test_a_bracketed_paste_is_ignored_whole() -> None:
    paste = [27, *map(ord, "[200~hi"), 27, *map(ord, "[201~"), -1]
    _, _, t = drive(_detail_script(*paste))
    assert t.detail_id is not None
    assert t.scroll == 0


def test_escape_burst_restores_the_blocking_timeout() -> None:
    class Win:
        def __init__(self) -> None:
            self.timeouts: list[int] = []
            self.keys = [ord("j"), -1]

        def timeout(self, ms: int) -> None:
            self.timeouts.append(ms)

        def getch(self) -> int:
            return self.keys.pop(0)

    win = Win()
    assert tui._escape_burst(win, 321) is True
    assert win.timeouts == [tui.ESC_GRACE_MS, 321]


def test_driver_ignores_unknown_keys_and_handles_resize() -> None:
    code, fake, _ = drive([ord("z"), 300, curses.KEY_RESIZE, curses.KEY_MOUSE, ord("q")])
    assert code == 0
    assert fake.win.refreshes == 5  # one draw before each key, the last included


def test_driver_restores_the_terminal_when_the_view_raises() -> None:
    fake = FakeCurses([RuntimeError("boom")])
    t, _, _ = make()
    with pytest.raises(RuntimeError):
        tui.run_curses(t, 0, curses_mod=fake)
    assert fake.log[-1] == "endwin"


def test_driver_ctrl_c_exits_130_and_restores() -> None:
    code, fake, _ = drive([KeyboardInterrupt()])
    assert code == 130
    assert fake.log[-1] == "endwin"


@pytest.mark.parametrize(("sig", "code"), [(signal.SIGTERM, 143), (signal.SIGHUP, 130)])
def test_driver_signals_restore_the_terminal_and_the_handlers(sig: int, code: int) -> None:
    before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP))
    got, fake, _ = drive([lambda: os.kill(os.getpid(), sig) or 0])
    assert got == code
    assert fake.log[-1] == "endwin"
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)) == before


def test_driver_init_failure_is_a_usage_error_and_nothing_to_restore() -> None:
    fake = FakeCurses([], init_error=True)
    t, _, _ = make()
    with pytest.raises(ReviewRunError) as info:
        tui.run_curses(t, 0, curses_mod=fake)
    assert info.value.exit_code == 2
    assert "endwin" not in fake.log


def test_driver_hides_the_cursor_and_sets_cbreak_noecho() -> None:
    _, fake, _ = drive([ord("q")])
    assert fake.log[:4] == ["initscr", "noecho", "cbreak", "curs_set 0"]


# ---- key map ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "token"),
    [
        (ord("j"), tui.DOWN),
        (curses.KEY_DOWN, tui.DOWN),
        (ord("k"), tui.UP),
        (curses.KEY_UP, tui.UP),
        (10, tui.OPEN),
        (13, tui.OPEN),
        (curses.KEY_ENTER, tui.OPEN),
        (curses.KEY_RIGHT, tui.OPEN),
        (ord("l"), tui.OPEN),
        (27, tui.BACK),
        (ord("h"), tui.BACK),
        (curses.KEY_LEFT, tui.BACK),
        (ord("n"), tui.NEXT),
        (curses.KEY_NPAGE, tui.NEXT),
        (ord("p"), tui.PREV),
        (curses.KEY_PPAGE, tui.PREV),
        (ord("g"), tui.TOP),
        (ord("G"), tui.BOTTOM),
        (ord("r"), tui.REFRESH),
        (ord("q"), tui.QUIT),
        (ord("x"), None),
        (0, None),
        (1000, None),
        (-1, None),
    ],
)
def test_key_token(code: int, token: str | None) -> None:
    assert tui.key_token(code, curses) == token


# ---- terminal checks ----------------------------------------------------------------------


class Stream:
    def __init__(self, tty: bool, boom: bool = False) -> None:
        self.tty, self.boom = tty, boom

    def isatty(self) -> bool:
        if self.boom:
            raise ValueError("closed")
        return self.tty


@pytest.mark.parametrize(
    ("stdin", "stdout", "env"),
    [
        (Stream(False), Stream(True), {"TERM": "xterm"}),
        (Stream(True), Stream(False), {"TERM": "xterm"}),
        (Stream(True, boom=True), Stream(True), {"TERM": "xterm"}),
        (None, Stream(True), {"TERM": "xterm"}),
        (Stream(True), Stream(True), {}),
        (Stream(True), Stream(True), {"TERM": ""}),
        (Stream(True), Stream(True), {"TERM": "dumb"}),
    ],
)
def test_check_terminal_refuses_with_a_usage_error(
    stdin: Any, stdout: Any, env: dict[str, str]
) -> None:
    with pytest.raises(ReviewRunError) as info:
        tui.check_terminal(stdin, stdout, env)
    assert info.value.exit_code == 2


def test_check_terminal_accepts_a_terminal() -> None:
    tui.check_terminal(Stream(True), Stream(True), {"TERM": "xterm-256color"})


def test_filters_text_is_sanitized() -> None:
    f = tui.Filters(states=("done",), repo="a\x1b[31mb", labels=("k=v",), since_text="1h")
    text = f.text()
    assert text == "state=done repo=a<U+001B>[31mb label=k=v since=1h"


def test_the_tui_modules_load_nothing_that_can_change_a_run(tmp_path: Any) -> None:
    """Read-only (interface.md, TUI): importing the view pulls in no module that recovers,
    finalizes, waits, resumes, cancels or launches, so it cannot expire or repair a run."""
    import subprocess
    import sys

    code = (
        "import sys, review_run.tui, review_run.tui_model\n"
        "bad = {'recovery', 'waiting', 'reconcile', 'finalize', 'ending', 'resume', 'cancel',\n"
        "       'runner', 'launch'}\n"
        "print(sorted(m for m in sys.modules if m.removeprefix('review_run.') in bad))\n"
    )
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "config")}
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert out.stdout.strip() == "[]", out.stdout


def test_the_tui_sources_import_nothing_that_can_change_a_run_at_any_depth() -> None:
    """AST scan: also catches function-local imports that a sys.modules check misses."""
    import ast
    from pathlib import Path

    banned = {
        "recovery", "waiting", "reconcile", "finalize", "ending", "resume", "cancel",
        "runner", "launch",
    }  # fmt: skip
    for name in ("tui", "tui_model"):
        path = Path(tui.__file__).with_name(f"{name}.py")
        found: list[str] = []
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                found += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # relative: resolve against review_run
                    base = ["review_run", *(node.module.split(".") if node.module else [])]
                    found.append(".".join(base))
                    found += [f"{'.'.join(base)}.{a.name}" for a in node.names]
                else:
                    found.append(node.module or "")
                    found += [f"{node.module}.{a.name}" for a in node.names]
        hits = sorted(m for m in found if m.startswith("review_run.") and m.split(".")[1] in banned)
        assert hits == [], f"{name}.py imports {hits}"

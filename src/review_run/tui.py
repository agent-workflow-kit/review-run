"""``review-run tui``: a read-only terminal view of ``list`` and ``show --no-refresh``
(interface.md, TUI; design D-43).

Layers: ``StoreLoader`` reads through ``Store.open_read_only`` (the path of ``list --read-only``,
one short-lived connection per read); ``Tui`` is the state machine over a minimal window
protocol (tested with a fake window); ``run_curses`` is the thin curses driver that owns the
terminal, restores it on every exit and maps signals. All text layout is in ``tui_model``.
"""

from __future__ import annotations

import datetime as dt
import locale
import math
import os
import signal
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from review_run import runs as runs_mod
from review_run import tui_model as model
from review_run.errors import ExitCode, ReviewRunError
from review_run.store import Store

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 500
DEFAULT_REFRESH_S = 5.0
MIN_REFRESH_S = 1.0
MAX_REFRESH_S = 86400.0  # one day: the largest interval the CLI accepts
ESC_GRACE_MS = 25  # how long a lone Esc waits for a following byte (the ESCDELAY default)
ESC_BURST_MAX = 1 << 16  # bytes of one Esc burst that are drained (a bound, never reached)
SPURIOUS_MAX = 3  # consecutive early end-of-input reads before the terminal counts as gone
# The longest single wait for a key. ncurses sees a SIGWINCH that arrives outside its read()
# (while drawing, say) only when getch() next returns, so getch() never blocks without a bound:
# a resize is redrawn within this time even when its signal did not interrupt the wait.
RESIZE_POLL_MS = 500

# Key tokens: the only interface between the keyboard and the state machine.
UP, DOWN, OPEN, BACK, NEXT, PREV, TOP, BOTTOM, REFRESH, QUIT, RESIZE = (
    "up",
    "down",
    "open",
    "back",
    "next",
    "prev",
    "top",
    "bottom",
    "refresh",
    "quit",
    "resize",
)


@dataclass(frozen=True)
class Filters:
    states: tuple[str, ...] = ()
    repo: str | None = None
    labels: tuple[str, ...] = ()
    since: dt.timedelta | dt.datetime | None = None
    since_text: str | None = None

    def text(self) -> str:
        """The filters as shown in the header (every part is passed through ``safe``)."""
        parts = [f"state={s}" for s in self.states]
        if self.repo:
            parts.append(f"repo={self.repo}")
        parts += [f"label={x}" for x in self.labels]
        if self.since_text:
            parts.append(f"since={self.since_text}")
        return model.safe(" ".join(parts), 120)


@dataclass(frozen=True)
class Page:
    runs: list[dict[str, Any]]
    next_cursor: str | None
    skipped: int = 0  # unreadable (corrupt) rows left out of this page


class Loader(Protocol):
    def page(self, cursor: str | None) -> Page: ...

    def run(self, run_id: str) -> dict[str, Any] | None: ...


class StoreLoader:
    """Reads the store only through ``Store.open_read_only``; nothing is created or migrated."""

    def __init__(
        self,
        root: Any,
        filters: Filters,
        page_size: int,
        clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        self._clock = clock
        self._root = root
        self._filters = filters
        self._page_size = page_size

    def page(self, cursor: str | None) -> Page:
        f = self._filters
        after = None if cursor is None else runs_mod.parse_cursor(cursor)
        skipped: list[int] = []
        with Store.open_read_only(self._root) as store:
            result = runs_mod.list_runs(
                store,
                states=f.states,
                repo=f.repo,
                labels=f.labels,
                since=f.since,
                after=after,
                limit=self._page_size,
                now=self._clock(),  # a relative --since is re-evaluated on every read
                on_corrupt=skipped.append,
            )
        return Page(list(result["runs"]), result["next_cursor"], sum(skipped))

    def run(self, run_id: str) -> dict[str, Any] | None:
        with Store.open_read_only(self._root) as store:
            try:
                return runs_mod.show_run(store, run_id)
            except ReviewRunError as err:
                if err.code in ("not_found", "ambiguous"):
                    return None
                raise


class Window(Protocol):
    """What the state machine needs of a curses window (``curses.window`` provides it)."""

    def getmaxyx(self) -> tuple[int, int]: ...

    def erase(self) -> object: ...

    def addstr(self, y: int, x: int, text: str, attr: int = 0) -> object: ...

    def refresh(self) -> object: ...


@dataclass
class Tui:
    loader: Loader
    filters_text: str = ""
    clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC)
    reverse: int = 0
    bold: int = 0
    # state
    cursors: list[str | None] = field(default_factory=lambda: [None])
    page: Page = field(default_factory=lambda: Page([], None))
    selected: int = 0
    top: int = 0
    detail_id: str | None = None
    detail: dict[str, Any] | None = None
    scroll: int = 0
    error: str | None = None
    detail_height: int = 0

    # -- data -------------------------------------------------------------------------------

    def load(self) -> None:
        """First read: errors propagate (the screen is not up yet)."""
        self.page = self.loader.page(self.cursors[-1])
        self._clamp()

    def refresh(self) -> None:
        """Re-read the current page (and the open run); a failure shows its closed code only.

        The page and the run are read into locals; the page is applied and the selection
        re-anchored by run id even when the run's read fails (the failure is then shown)."""
        keep = self._selected_id()
        try:
            page = self.loader.page(self.cursors[-1])
        except ReviewRunError as err:
            self.error = err.code
            return
        except Exception:  # an unexpected read failure never ends the view
            self.error = "internal"
            return
        self.page = page
        self.error = None
        if self.detail_id is not None:
            try:
                self.detail = self.loader.run(self.detail_id)
            except ReviewRunError as err:
                self.error = err.code
            except Exception:
                self.error = "internal"
        if keep is not None:
            for i, obj in enumerate(self.page.runs):
                if obj.get("run_id") == keep:
                    self.selected = i
                    break
        self._clamp()

    def _selected_id(self) -> str | None:
        if 0 <= self.selected < len(self.page.runs):
            rid = self.page.runs[self.selected].get("run_id")
            return rid if isinstance(rid, str) else None
        return None

    def _clamp(self) -> None:
        self.selected = max(0, min(self.selected, len(self.page.runs) - 1))

    def _turn(self, cursors: list[str | None]) -> None:
        old = self.cursors
        self.cursors = cursors
        try:
            page = self.loader.page(cursors[-1])
        except ReviewRunError as err:
            self.cursors, self.error = old, err.code
            return
        except Exception:
            self.cursors, self.error = old, "internal"
            return
        self.error = None
        self.page, self.selected, self.top = page, 0, 0

    # -- keys -------------------------------------------------------------------------------

    def handle(self, key: str) -> bool:
        """Apply one key token; ``False`` means quit."""
        if key == QUIT:
            return False
        if key == REFRESH:
            self.refresh()
        elif self.detail_id is not None:
            return self._detail_key(key)
        else:
            return self._list_key(key)
        return True

    def _list_key(self, key: str) -> bool:
        n = len(self.page.runs)
        if key == BACK:
            return False
        if key == DOWN:
            self.selected = min(self.selected + 1, max(n - 1, 0))
        elif key == UP:
            self.selected = max(self.selected - 1, 0)
        elif key == TOP:
            self.selected = 0
        elif key == BOTTOM:
            self.selected = max(n - 1, 0)
        elif key == OPEN and n:
            rid = self._selected_id()
            if rid is not None:
                self.detail_id, self.scroll = rid, 0
                self.detail = self.page.runs[self.selected]
                self.refresh()
        elif key == NEXT and self.page.next_cursor:
            self._turn([*self.cursors, self.page.next_cursor])
        elif key == PREV and len(self.cursors) > 1:
            self._turn(self.cursors[:-1])
        return True

    def _detail_key(self, key: str) -> bool:
        if key == BACK:
            self.detail_id, self.detail, self.scroll = None, None, 0
        elif key in (DOWN, NEXT):
            self.scroll += max(self.detail_height, 1) if key == NEXT else 1
        elif key in (UP, PREV):
            self.scroll -= max(self.detail_height, 1) if key == PREV else 1
        elif key == TOP:
            self.scroll = 0
        elif key == BOTTOM:
            self.scroll = 10**9
        self.scroll = max(self.scroll, 0)
        return True

    # -- drawing ----------------------------------------------------------------------------

    def render(self, win: Window) -> None:
        rows, cols = win.getmaxyx()
        width = cols - 1  # never the last column: a write there fails at the corner
        win.erase()
        if rows < model.MIN_LINES or cols < model.MIN_COLS:
            _put(win, 0, 0, model.clip("terminal too small", max(width, 0)), 0)
            win.refresh()
            return
        body = rows - 2
        now = self.clock()
        if self.detail_id is None:
            more = self.page.next_cursor is not None
            head = model.header_text(
                self.filters_text, len(self.cursors), len(self.page.runs), more
            )
            _put(win, 0, 0, model.clip(head, width), self.bold)
            self._render_list(win, width, body - 1, now)
            footer = model.FOOTER_LIST
            if self.page.skipped:
                footer = f"{self.page.skipped} unreadable run(s) skipped  {footer}"
        else:
            _put(win, 0, 0, model.clip("review-run  run detail", width), self.bold)
            self._render_detail(win, width, body)
            footer = model.FOOTER_DETAIL
        if self.error:
            footer = f"refresh failed ({model.safe(self.error, 20)})  {footer}"
        _put(win, rows - 1, 0, model.clip(footer, width), 0)
        win.refresh()

    def _render_list(self, win: Window, width: int, height: int, now: dt.datetime) -> None:
        if not self.page.runs:
            _put(win, 1, 0, "no runs", 0)
            return
        header, lines = model.list_lines(self.page.runs, width, now, self.selected)
        _put(win, 1, 0, header, self.bold)
        height = max(height, 1)
        if self.selected < self.top:
            self.top = self.selected
        elif self.selected >= self.top + height:
            self.top = self.selected - height + 1
        for i, line in enumerate(lines[self.top : self.top + height]):
            attr = self.reverse if self.top + i == self.selected else 0
            _put(win, 2 + i, 0, line, attr)

    def _render_detail(self, win: Window, width: int, height: int) -> None:
        self.detail_height = max(height, 1)
        lines = model.detail_lines(self.detail, width)
        self.scroll = min(self.scroll, max(len(lines) - self.detail_height, 0))
        for i, line in enumerate(lines[self.scroll : self.scroll + self.detail_height]):
            _put(win, 1 + i, 0, line, 0)


def _put(win: Window, y: int, x: int, text: str, attr: int) -> None:
    """Draw one already-safe line. An encoding the terminal cannot show is replaced, and a draw
    error (a window resized under us) never ends the view."""
    encoding = getattr(win, "encoding", None) or "utf-8"
    try:
        text = text.encode(encoding, "replace").decode(encoding)
    except LookupError:
        text = text.encode("ascii", "replace").decode("ascii")
    try:
        win.addstr(y, x, text, attr)
    except Exception:  # curses.error: the window changed size under the draw
        pass


# ---------------------------------------------------------------- the curses driver


class _Signalled(BaseException):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _on_signal(signum: int, _frame: object) -> None:
    raise _Signalled(int(ExitCode.SIGTERM) if signum == signal.SIGTERM else int(ExitCode.SIGINT))


def key_token(code: int, curses_mod: Any) -> str | None:
    """Map a ``getch`` code to a key token; ``None`` for a key that does nothing."""
    k = curses_mod
    table: dict[int, str] = {
        k.KEY_DOWN: DOWN,
        k.KEY_UP: UP,
        k.KEY_RIGHT: OPEN,
        k.KEY_LEFT: BACK,
        k.KEY_NPAGE: NEXT,
        k.KEY_PPAGE: PREV,
        k.KEY_RESIZE: RESIZE,
        27: BACK,
        10: OPEN,
        13: OPEN,
        k.KEY_ENTER: OPEN,
        k.KEY_HOME: TOP,
        k.KEY_END: BOTTOM,
    }
    if code in table:
        return table[code]
    if 0 <= code < 256:
        return {
            "j": DOWN,
            "k": UP,
            "l": OPEN,
            "h": BACK,
            "n": NEXT,
            "p": PREV,
            "g": TOP,
            "G": BOTTOM,
            "r": REFRESH,
            "q": QUIT,
        }.get(chr(code))
    return None


def _usage(message: str) -> ReviewRunError:
    return ReviewRunError("usage", message, human_detail=message)


def check_terminal(stdin: Any, stdout: Any, env: Mapping[str, str]) -> None:
    """Refuse before anything is read or drawn: both ends must be terminals and TERM usable."""
    for stream in (stdin, stdout):
        try:
            ok = stream is not None and stream.isatty()
        except (ValueError, OSError):
            ok = False
        if not ok:
            raise _usage("tui needs a terminal on stdin and stdout")
    term = env.get("TERM", "")
    if term in ("", "dumb"):
        raise _usage("tui needs a terminal type that curses can use (TERM is unset or dumb)")


def _stdin_is_tty() -> bool:
    try:
        return os.isatty(sys.stdin.fileno())
    except (ValueError, OSError, AttributeError):
        return False


def _escape_burst(stdscr: Any, interval_ms: int) -> bool:
    """After an Esc: wait the short grace once and drain every byte that follows. ``True`` when
    anything followed (the whole burst is dropped); ``False`` for a lone Esc. The blocking
    timeout is restored either way."""
    followed = False
    try:
        stdscr.timeout(ESC_GRACE_MS)
        for _ in range(ESC_BURST_MAX):
            if stdscr.getch() == -1:
                break
            followed = True
    finally:
        stdscr.timeout(interval_ms)
    return followed


def run_curses(
    tui: Tui,
    refresh_s: float,
    *,
    curses_mod: Any | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> int:
    """Own the terminal until the user quits. The terminal is restored on every way out."""
    if curses_mod is None:
        import curses as curses_mod  # the only import of curses in the package
    curses = curses_mod
    os.environ.setdefault("ESCDELAY", "25")
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    old = {s: signal.signal(s, _on_signal) for s in (signal.SIGTERM, signal.SIGHUP)}
    stdscr = None
    code = int(ExitCode.OK)
    try:
        try:
            stdscr = curses.initscr()
        except curses.error:
            raise _usage("tui could not initialise the terminal") from None
        curses.noecho()
        curses.cbreak()
        stdscr.keypad(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        tui.reverse, tui.bold = curses.A_REVERSE, curses.A_BOLD
        running = True
        spurious = 0
        draw = True
        idle_since = monotonic()  # the last key, or the last refresh
        while running:
            if draw:
                tui.render(stdscr)
            draw = True
            wait_ms = RESIZE_POLL_MS
            if refresh_s > 0:
                # round up: a sub-millisecond remainder must not become a 0 ms spin
                due_ms = math.ceil((idle_since + refresh_s - monotonic()) * 1000)
                wait_ms = max(min(wait_ms, due_ms), 0)
            stdscr.timeout(wait_ms)
            started = monotonic()
            got = stdscr.getch()
            if got == -1:
                now = monotonic()
                # A real timeout: the wait elapsed. A -1 well before that is end of input: the
                # terminal is going away.
                if now - started >= wait_ms / 2000:
                    spurious = 0
                    if refresh_s > 0 and now - idle_since >= refresh_s:
                        tui.refresh()
                        idle_since = now
                    else:
                        draw = False  # only a tick: nothing changed
                    continue
                spurious += 1
                if spurious >= SPURIOUS_MAX or not _stdin_is_tty():
                    code = int(ExitCode.SIGINT)  # as for SIGHUP: exit 130
                    break
                continue
            spurious = 0
            idle_since = monotonic()
            if got == 27:
                if _escape_burst(stdscr, wait_ms):
                    continue  # Esc followed by bytes (Alt+key, a paste, a slow arrow): ignored
            token = key_token(got, curses)
            if token is not None and token != RESIZE:
                running = tui.handle(token)
    except KeyboardInterrupt:
        code = int(ExitCode.SIGINT)
    except _Signalled as stop:
        code = stop.code
    finally:
        if stdscr is not None:
            try:
                curses.endwin()
            except curses.error:
                pass
        for s, handler in old.items():
            signal.signal(s, handler)
    return code


def main_tui(
    *,
    loader: Loader,
    filters: Filters,
    refresh_s: float,
    stdin: Any = None,
    stdout: Any = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """The command: terminal checks, the first read (errors print normally), then the view."""
    check_terminal(
        sys.stdin if stdin is None else stdin,
        sys.stdout if stdout is None else stdout,
        os.environ if env is None else env,
    )
    tui = Tui(loader, filters_text=filters.text())
    tui.load()
    return run_curses(tui, refresh_s)
